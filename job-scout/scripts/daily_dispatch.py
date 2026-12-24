#!/usr/bin/env python3
"""Host-side Daily Top-5 Job Scout Dispatcher for Hermes (--no-agent --script).

Runs directly on the Beelink host (outside Docker):
  1. Fetches all 100+ keyless startup ATS boards (+ keyless discovery feeds on Mondays)
     and filters to unseen Senior-through-Staff SWE/ML/Robotics/Infra roles in
     Seattle / Bay Area / Chicago / US Remote.
  2. Exits immediately with $0 LLM cost if 0 unseen candidates qualify.
  3. Makes ONE single AWS Bedrock Converse call (using the Haiku model configured in
     ~/.hermes/config.yaml) to score Fit (0-100), pick strictly the Top 5 (Fit >= 75)
     ranked by Pay -> Equity -> Level, and write a 1-sentence "Why it fits" per role.
  4. Validates every selected job ID against the real fetched ATS payload (preventing
     hallucinated URLs/titles/comp) and sends 1 separate Discord message per role to
     #jobs (via JOB_SCOUT_DISCORD_TARGET in ~/.hermes/.env) using `hermes send` — no header message.
  5. Persists seen job IDs to ~/.hermes/state/job-scout/seen_jobs.db ONLY after dispatch.
"""

import argparse
import concurrent.futures
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

HERMES_HOME = Path(os.environ.get("HERMES_HOME", str(Path.home() / ".hermes"))).expanduser()
DEFAULT_SKILL_DIR = HERMES_HOME / "skills" / "job-scout"
# Support running either from repo/job-scout/scripts/ or from ~/.hermes/scripts/
LOCAL_SKILL_DIR = Path(__file__).resolve().parent.parent
SKILL_DIR = DEFAULT_SKILL_DIR if (DEFAULT_SKILL_DIR / "companies.json").exists() else LOCAL_SKILL_DIR

sys.path.insert(0, str(SKILL_DIR / "scripts"))
import fetch_jobs as fj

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


def read_hermes_bedrock_model(config_path: Path) -> str:
    """Read model.default from ~/.hermes/config.yaml without requiring PyYAML."""
    if not config_path.is_file():
        return ""
    in_model = False
    for raw in config_path.read_text(errors="replace").splitlines():
        if re.match(r"^model:\s*$", raw):
            in_model = True
            continue
        if in_model and re.match(r"^[a-zA-Z0-9_-]+:", raw):
            break
        if in_model:
            m = re.match(r'^\s+default:\s*["\']?([^"\'#\s]+)["\']?', raw)
            if m:
                return m.group(1).strip()
    return ""


def call_bedrock_ranker(
    profile_text: str,
    candidates: List[Dict[str, Any]],
    model_id: str,
    max_picks: int = 5,
    min_fit: int = 75,
) -> Tuple[List[Dict[str, Any]], Dict[str, int]]:
    """Single-turn Bedrock Converse call returning ranked job picks + token usage."""
    import boto3
    from botocore.config import Config

    region = (
        os.environ.get("AWS_REGION")
        or os.environ.get("AWS_DEFAULT_REGION")
        or "us-east-1"
    )
    client = boto3.client(
        "bedrock-runtime",
        region_name=region,
        config=Config(read_timeout=90, retries={"max_attempts": 2, "mode": "standard"}),
    )

    compact_jobs = [
        {
            "id": j["id"],
            "company": j["company"],
            "category": j["category"],
            "title": j["title"],
            "level": j["level_label"],
            "level_tier": j["level_tier"],
            "location": j["location"],
            "compensation": j["compensation"] or "Unlisted",
            "base_max_usd": j.get("base_max_usd"),
            "has_equity": j.get("has_equity", False),
            "posted_at": (j.get("posted_at") or "")[:10],
            "description": (j.get("description") or "")[:700],
        }
        for j in candidates
    ]

    system_prompt = (
        "You are a strict robotics, Physical AI, robotics deployment & Big Tech career scout ranking job postings for Mohammad Saad. "
        "Respond ONLY with valid JSON (no markdown fences, no commentary). "
        "Follow every rule strictly: "
        f"1) Only select jobs that genuinely fit his Physical AI / Robotics / Robotics Deployment (FDE, field/fleet deployment) / ML / Infra / Big Tech SWE background (fit_score >= {min_fit}) "
        "and are strictly Senior through Staff (reject Junior, Mid/un-leveled, Senior Staff, Principal, Manager-only, Hardware-only, Field Technician, RTL, Sales/PM/TPM, or Zoox). "
        f"2) Pick at most {max_picks} jobs (fewer if fewer than {max_picks} qualify, or [] if none qualify). "
        "3) Rank selected jobs strictly by PAY -> EQUITY/RSUs -> LEVEL (Staff/Tech Lead > Senior/MTS), using fit_score as tie-breaker. "
        "4) Keep at most 2 roles from the same company. "
        "5) For each pick, write ONE sharp sentence (<= 24 words) explaining why it fits his specific background "
        "(e.g. Zoox fleet mapping, Amazon Robotics pre-live robotic deployments & point-cloud/vision QC tech lead, TRI sensor fusion/calibration, Iris drone CV/ROS, or AKASA distributed AWS/K8s infra). "
        'Output schema: {"picks": [{"id": "<exact job id>", "fit_score": 92, "why": "<one sentence>"}]}'
    )

    user_prompt = (
        f"CANDIDATE PROFILE:\n{profile_text.strip()}\n\n"
        f"CANDIDATE JOBS ({len(compact_jobs)}):\n{json.dumps(compact_jobs, ensure_ascii=False)}"
    )

    resp = client.converse(
        modelId=model_id,
        system=[{"text": system_prompt}],
        messages=[{"role": "user", "content": [{"text": user_prompt}]}],
        inferenceConfig={"maxTokens": 1200, "temperature": 0.1},
    )

    usage = resp.get("usage") or {}
    tokens = {
        "input_tokens": int(usage.get("inputTokens", 0)),
        "output_tokens": int(usage.get("outputTokens", 0)),
        "total_tokens": int(usage.get("totalTokens", 0)),
    }

    text_parts = [
        blk.get("text", "")
        for blk in ((resp.get("output") or {}).get("message") or {}).get("content", [])
        if isinstance(blk, dict) and blk.get("text")
    ]
    raw_text = "\n".join(text_parts).strip()

    # Extract JSON object cleanly even if wrapped in fences
    m = re.search(r"\{.*\}", raw_text, re.DOTALL)
    if not m:
        raise ValueError(f"Bedrock returned non-JSON output: {raw_text[:200]}")
    parsed = json.loads(m.group(0))
    picks = parsed.get("picks") if isinstance(parsed, dict) else []
    if not isinstance(picks, list):
        picks = []
    return picks, tokens


def format_date_short(iso_str: Optional[str]) -> str:
    parsed = fj.parse_iso_date(iso_str)
    if not parsed:
        return ""
    return parsed.strftime("%b %-d")


def format_discord_card(rank: int, job: Dict[str, Any], fit_score: int, why: str) -> str:
    comp = (job.get("compensation") or "").strip()
    if not comp:
        comp = "Comp unlisted · Equity" if job.get("has_equity") else "Comp unlisted"
    elif comp.startswith("(") and comp.endswith(")"):
        comp = f"Comp unlisted · {comp[1:-1]}"

    loc = (job.get("location") or "Remote").strip()
    if len(loc) > 65:
        loc = loc[:62].rsplit(" ", 1)[0] + "..."

    date_s = format_date_short(job.get("posted_at"))
    meta_parts = [f"💰 **{comp}**", f"📍 {loc}"]
    if date_s:
        meta_parts.append(f"🗓 {date_s}")

    why_clean = re.sub(r"\s+", " ", (why or "").strip())
    return (
        f"**#{rank} · {job['company']} — {job['title']}** · `{job['level_label']}` · `Fit {fit_score}`\n"
        f"{' · '.join(meta_parts)}\n"
        f"_Why:_ {why_clean}\n"
        f"<{job['url']}>"
    )


def send_discord_message(hermes_bin: str, target: str, message: str) -> None:
    proc = subprocess.run(
        [hermes_bin, "send", "--to", target, "--quiet", "--file", "-"],
        input=message,
        text=True,
        capture_output=True,
        timeout=30,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"hermes send failed (rc={proc.returncode}): {(proc.stderr or proc.stdout).strip()}"
        )


def fetch_candidates(
    companies_path: Path,
    db_path: Path,
    include_feeds: bool,
    since_days: int,
    min_score: int,
    min_level: int,
    max_level: int,
    max_per_company: int,
    limit: int,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], Dict[str, Any]]:
    cfg = json.loads(companies_path.read_text())
    companies = [c for c in cfg.get("companies", []) if c.get("enabled", True)]

    all_raw: List[Dict[str, Any]] = []
    failed = 0

    def run_co(c: Dict[str, Any]) -> List[Dict[str, Any]]:
        fn = fj.ATS_FETCHERS.get(c["ats"])
        return fn(c) if fn else []

    with concurrent.futures.ThreadPoolExecutor(max_workers=20) as pool:
        futs = [pool.submit(run_co, c) for c in companies]
        feed_futs = []
        if include_feeds:
            for fn in fj.DISCOVERY_FETCHERS.values():
                feed_futs.append(pool.submit(fn))
        for fut in concurrent.futures.as_completed(futs):
            jobs = fut.result()
            if not jobs:
                failed += 1
            else:
                all_raw.extend(jobs)
        for fut in concurrent.futures.as_completed(feed_futs):
            try:
                all_raw.extend(fut.result())
            except Exception:
                pass

    filtered = [j for j in all_raw if fj.passes_location(j) and fj.passes_role(j)]
    if since_days > 0:
        cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=since_days)
        filtered = [
            j for j in filtered
            if fj.parse_iso_date(j.get("posted_at")) is None
            or fj.parse_iso_date(j.get("posted_at")) >= cutoff
        ]

    deduped = list({j["id"]: j for j in filtered}.values())

    conn = fj.init_db(db_path)
    unseen = fj.filter_unseen(conn, deduped)
    conn.close()

    for j in unseen:
        if "level_tier" not in j:
            t, lbl = fj.extract_level(j.get("title") or "")
            j["level_tier"], j["level_label"] = t, lbl
        if "base_max_usd" not in j:
            j.update(fj.extract_comp_and_equity(j.get("description") or "", j.get("compensation") or ""))
        j["heuristic_score"] = fj.heuristic_score(j)
        j["comp_level_score"] = fj.comp_level_score(j)
        j["combined_score"] = int(round(0.55 * j["comp_level_score"] + 0.45 * j["heuristic_score"]))

    unseen.sort(
        key=lambda j: (
            -j["combined_score"],
            -(j.get("base_max_usd") or 0),
            -(j.get("level_tier") or 0),
            -j["heuristic_score"],
        )
    )

    qualified = [
        j for j in unseen
        if j["heuristic_score"] >= min_score
        and min_level <= (j.get("level_tier") or 2) <= max_level
    ]

    selected: List[Dict[str, Any]] = []
    per_co: Dict[str, int] = {}
    for j in qualified:
        co = j.get("company", "")
        if max_per_company > 0 and per_co.get(co, 0) >= max_per_company:
            continue
        per_co[co] = per_co.get(co, 0) + 1
        selected.append(j)
        if len(selected) >= limit:
            break

    stats = {
        "companies_queried": len(companies),
        "companies_failed": failed,
        "total_raw": len(all_raw),
        "unseen_filtered": len(unseen),
        "qualified": len(qualified),
        "sent_to_ranker": len(selected),
    }
    return unseen, selected, stats


def main() -> None:
    p = argparse.ArgumentParser(description="Host-side Daily Job Scout Dispatcher")
    p.add_argument("--target", default="", help=f"Hermes send target (defaults to ${DEFAULT_TARGET_ENV} from ~/.hermes/.env)")
    p.add_argument("--companies", type=Path, default=SKILL_DIR / "companies.json")
    p.add_argument("--profile", type=Path, default=SKILL_DIR / "profile.md")
    p.add_argument("--db", type=Path, default=HERMES_HOME / "state" / "job-scout" / "seen_jobs.db")
    p.add_argument("--hermes-bin", default=shutil.which("hermes") or DEFAULT_HERMES_BIN)
    p.add_argument("--model", default="", help="Override Bedrock model ID/ARN (defaults to ~/.hermes/config.yaml)")
    p.add_argument("--include-feeds", action="store_true", help="Force-include keyless discovery feeds (auto-enabled on Mondays)")
    p.add_argument("--since-days", type=int, default=0, help="Optional recency filter in days")
    p.add_argument("--max-posts", type=int, default=5, help="Max Discord cards per day")
    p.add_argument("--min-fit", type=int, default=75, help="Minimum LLM fit score (0-100)")
    p.add_argument("--dry-run", action="store_true", help="Print cards & stats to stderr without sending to Discord or updating SQLite")
    p.add_argument("--verbose", action="store_true", help="Print run summary to stderr")
    args = p.parse_args()

    load_dotenv_into_env(HERMES_HOME / ".env")
    target = args.target or os.environ.get(DEFAULT_TARGET_ENV, "").strip()
    if not target and not args.dry_run:
        raise RuntimeError(
            f"Missing Discord target: set {DEFAULT_TARGET_ENV} in ~/.hermes/.env or pass --target"
        )
    model_id = args.model or read_hermes_bedrock_model(HERMES_HOME / "config.yaml")
    if not model_id:
        raise RuntimeError("Could not determine Bedrock model ID from ~/.hermes/config.yaml")

    # Auto-include broader keyless feeds on Mondays (weekday == 0)
    include_feeds = args.include_feeds or (dt.datetime.now().weekday() == 0)

    unseen, shortlist, stats = fetch_candidates(
        companies_path=args.companies,
        db_path=args.db,
        include_feeds=include_feeds,
        since_days=args.since_days,
        min_score=55,
        min_level=3,
        max_level=4,
        max_per_company=2,
        limit=15,
    )

    if not shortlist:
        if not args.dry_run and unseen:
            conn = fj.init_db(args.db)
            fj.mark_seen(conn, unseen)
            conn.close()
        if args.verbose or args.dry_run:
            print(json.dumps({"stats": stats, "posted": 0, "tokens": None}), file=sys.stderr)
        return

    profile_text = args.profile.read_text()
    picks, tokens = call_bedrock_ranker(
        profile_text=profile_text,
        candidates=shortlist,
        model_id=model_id,
        max_picks=args.max_posts,
        min_fit=args.min_fit,
    )

    by_id = {j["id"]: j for j in shortlist}
    cards: List[str] = []
    used_ids = set()
    per_co_posted: Dict[str, int] = {}

    for item in picks:
        if not isinstance(item, dict):
            continue
        jid = str(item.get("id") or "")
        if jid not in by_id or jid in used_ids:
            continue
        fit = int(item.get("fit_score") or 0)
        if fit < args.min_fit:
            continue
        job = by_id[jid]
        if per_co_posted.get(job["company"], 0) >= 2:
            continue
        used_ids.add(jid)
        per_co_posted[job["company"]] = per_co_posted.get(job["company"], 0) + 1
        cards.append(format_discord_card(len(cards) + 1, job, fit, str(item.get("why") or "")))
        if len(cards) >= args.max_posts:
            break

    if args.dry_run:
        for idx, card in enumerate(cards, 1):
            print(f"=== CARD {idx} ===\n{card}\n", file=sys.stderr)
        print(json.dumps({"stats": stats, "posted": len(cards), "tokens": tokens}, indent=2), file=sys.stderr)
        return

    for card in cards:
        send_discord_message(args.hermes_bin, target, card)

    # Persist all unseen jobs from this sweep ONLY after successful send
    conn = fj.init_db(args.db)
    fj.mark_seen(conn, unseen)
    conn.close()

    # Write compact audit log on host (stdout stays EMPTY so --no-agent cron sends nothing extra)
    log_path = HERMES_HOME / "state" / "job-scout" / "dispatch_log.jsonl"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("a") as f:
        f.write(json.dumps({
            "ts": dt.datetime.now(dt.timezone.utc).isoformat(),
            "stats": stats,
            "posted": len(cards),
            "tokens": tokens,
            "model": model_id,
        }) + "\n")

    if args.verbose:
        print(json.dumps({"stats": stats, "posted": len(cards), "tokens": tokens}), file=sys.stderr)


if __name__ == "__main__":
    main()
