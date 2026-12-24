#!/usr/bin/env python3
"""Host-side Monthly Robotics Startup Discovery Dispatcher for Hermes (--no-agent --script).

Zero LLM cost ($0.00/mo): runs discover_companies.py on the host to find newly hiring
robotics startups (YC OSS + HN Who's Hiring + TechCrunch Robotics RSS), verifies their
keyless ATS endpoints, appends verified boards to companies.json, checks existing board
health, and posts a concise summary directly to #jobs via `hermes send` (only if
something changed).
"""

import argparse
import datetime as dt
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

HERMES_HOME = Path(os.environ.get("HERMES_HOME", str(Path.home() / ".hermes"))).expanduser()
DEFAULT_SKILL_DIR = HERMES_HOME / "skills" / "job-scout"
LOCAL_SKILL_DIR = Path(__file__).resolve().parent.parent
SKILL_DIR = DEFAULT_SKILL_DIR if (DEFAULT_SKILL_DIR / "companies.json").exists() else LOCAL_SKILL_DIR

DEFAULT_TARGET_ENV = "JOB_SCOUT_DISCORD_TARGET"
DEFAULT_HERMES_BIN = str(Path.home() / ".local" / "bin" / "hermes")


def load_dotenv_into_env(env_path: Path) -> None:
    """Load simple KEY=VALUE lines from ~/.hermes/.env without clobbering existing env."""
    if not env_path.is_file():
        return
    for raw in env_path.read_text(errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        if k and k not in os.environ:
            os.environ[k] = v


def main() -> None:
    p = argparse.ArgumentParser(description="Host-side Monthly Robotics Discovery Dispatcher ($0 LLM)")
    p.add_argument("--target", default="", help=f"Hermes send target (defaults to ${DEFAULT_TARGET_ENV} from ~/.hermes/.env)")
    p.add_argument("--focus", choices=["robotics", "both"], default="robotics")
    p.add_argument("--max-add", type=int, default=15)
    p.add_argument("--hermes-bin", default=shutil.which("hermes") or DEFAULT_HERMES_BIN)
    p.add_argument("--dry-run", action="store_true")
    args = p.parse_args()

    load_dotenv_into_env(HERMES_HOME / ".env")
    target = args.target or os.environ.get(DEFAULT_TARGET_ENV, "").strip()
    if not target and not args.dry_run:
        raise RuntimeError(
            f"Missing Discord target: set {DEFAULT_TARGET_ENV} in ~/.hermes/.env or pass --target"
        )

    cmd = [
        sys.executable,
        "-B",
        str(SKILL_DIR / "scripts" / "discover_companies.py"),
        "--companies", str(SKILL_DIR / "companies.json"),
        "--db", str(HERMES_HOME / "state" / "job-scout" / "seen_jobs.db"),
        "--focus", args.focus,
        "--max-add", str(args.max_add),
        "--check-health",
    ]
    if not args.dry_run:
        cmd.append("--auto-add")

    proc = subprocess.run(cmd, text=True, capture_output=True, timeout=240, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"discover_companies.py failed: {(proc.stderr or proc.stdout).strip()}")

    report = json.loads(proc.stdout)
    new_cos = report.get("new_companies") or []
    stale = report.get("stale_boards") or []
    stats = report.get("stats") or {}

    if not new_cos and not stale:
        return

    month_label = dt.datetime.now().strftime("%b %Y")
    lines = [
        f"**🧭 Monthly Watchlist Refresh — {month_label}**",
        f"_Probed {stats.get('candidates_probed', 0)} startups (YC + HN + TechCrunch) · Watchlist now **{stats.get('total_watchlist_size', 0)}** companies_",
    ]

    if new_cos:
        lines.append(f"\n**Added ({len(new_cos)} verified keyless ATS boards):**")
        for c in new_cos:
            sample = (c.get("sample_titles") or [""])[0]
            sample_part = f" · _e.g. {sample}_" if sample else ""
            lines.append(f"- **{c['name']}** (`{c['ats']}:{c['slug']}`) — {c.get('matching_jobs', 0)} matching roles{sample_part}")

    if stale:
        lines.append(f"\n**⚠️ Stale Boards (empty 2+ months):**")
        for s in stale[:8]:
            lines.append(f"- **{s['name']}** (`{s['ats']}:{s['slug']}`) — may have migrated ATS")

    lines.append("\n_Reply `mute <company>` to remove any newly added startup._")
    msg = "\n".join(lines)

    if args.dry_run:
        print(msg, file=sys.stderr)
        return

    send_proc = subprocess.run(
        [args.hermes_bin, "send", "--to", target, "--quiet", "--file", "-"],
        input=msg,
        text=True,
        capture_output=True,
        timeout=30,
        check=False,
    )
    if send_proc.returncode != 0:
        raise RuntimeError(f"hermes send failed: {(send_proc.stderr or send_proc.stdout).strip()}")


if __name__ == "__main__":
    main()
