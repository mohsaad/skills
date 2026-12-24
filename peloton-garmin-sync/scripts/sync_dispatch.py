#!/usr/bin/env python3
"""Host-side Peloton -> Garmin (1s Watch HR Merge) -> TrainingPeaks Cron Dispatcher.

Runs directly on the Beelink host via `hermes cron create --no-agent --script` ($0 LLM cost):
  1. Acquires an exclusive lock (`sync.lock`) so overlapping cron runs never double-upload.
  2. Polls completed Peloton cycling workouts within the lookback window (default 48h).
  3. Finds the overlapping Garmin watch activity carrying 1-second HR data (waits gracefully
     up to `--max-wait-hours` if the watch hasn't synced to Garmin Connect yet).
  4. Merges Peloton 1s power/cadence/speed/distance with Garmin 1s watch HR into a
     Garmin-spoofed indoor cycling `.fit` file (so Garmin computes Training Load/Effect
     and forwards cleanly to TrainingPeaks via Garmin <-> TP AutoSync).
  5. Uploads the merged `.fit` to Garmin Connect, renames the activity to the Peloton ride
     title, optionally deletes the HR-only Garmin watch stub, records state in SQLite,
     and sends a concise Discord summary via `hermes send` (leaving stdout empty).
"""

from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

HERMES_HOME = Path(os.environ.get("HERMES_HOME", str(Path.home() / ".hermes"))).expanduser()
DEFAULT_SKILL_DIR = HERMES_HOME / "skills" / "peloton-garmin-sync"
LOCAL_SKILL_DIR = Path(__file__).resolve().parent.parent
SKILL_DIR = (
    DEFAULT_SKILL_DIR
    if (DEFAULT_SKILL_DIR / "scripts" / "peloton_client.py").exists()
    else LOCAL_SKILL_DIR
)

sys.path.insert(0, str(SKILL_DIR / "scripts"))

from fit_builder import (
    DEFAULT_GARMIN_PRODUCT_ID,
    DEFAULT_GARMIN_SERIAL,
    MergedRideSummary,
    merge_peloton_and_garmin_hr,
    write_garmin_cycling_fit,
)
from garmin_client import (
    GarminActivityMatch,
    GarminAuthError,
    GarminClient,
    match_garmin_watch_activity,
)
from peloton_client import PelotonAuthError, PelotonClient

DEFAULT_STATE_DIR = HERMES_HOME / "state" / "peloton-garmin-sync"
DEFAULT_TARGET_ENV = "PELOTON_SYNC_DISCORD_TARGET"
DEFAULT_HERMES_BIN = str(Path.home() / ".local" / "bin" / "hermes")
METERS_TO_MILES = 1.0 / 1609.344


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


def env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on")


def init_db(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS synced_workouts (
            peloton_workout_id TEXT PRIMARY KEY,
            title TEXT,
            start_time INTEGER,
            status TEXT NOT NULL,
            garmin_stub_id INTEGER,
            garmin_uploaded_id INTEGER,
            stub_deleted INTEGER DEFAULT 0,
            hr_coverage_pct REAL,
            avg_power INTEGER,
            normalized_power INTEGER,
            avg_hr INTEGER,
            fit_path TEXT,
            first_seen_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL,
            last_error TEXT
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS alerts (
            alert_key TEXT PRIMARY KEY,
            last_sent_at INTEGER NOT NULL
        )
        """
    )
    conn.commit()
    return conn


def get_workout_row(conn: sqlite3.Connection, workout_id: str) -> Optional[sqlite3.Row]:
    cur = conn.execute(
        "SELECT * FROM synced_workouts WHERE peloton_workout_id = ?",
        (workout_id,),
    )
    return cur.fetchone()


def get_uploaded_garmin_ids(conn: sqlite3.Connection) -> Set[int]:
    cur = conn.execute(
        "SELECT garmin_uploaded_id FROM synced_workouts WHERE garmin_uploaded_id IS NOT NULL"
    )
    return {int(row[0]) for row in cur.fetchall() if row[0] is not None}


def upsert_workout_state(
    conn: sqlite3.Connection,
    workout_id: str,
    title: str,
    start_time: int,
    status: str,
    *,
    garmin_stub_id: Optional[int] = None,
    garmin_uploaded_id: Optional[int] = None,
    stub_deleted: bool = False,
    hr_coverage_pct: Optional[float] = None,
    avg_power: Optional[int] = None,
    normalized_power: Optional[int] = None,
    avg_hr: Optional[int] = None,
    fit_path: Optional[str] = None,
    last_error: Optional[str] = None,
) -> None:
    now = int(time.time())
    existing = get_workout_row(conn, workout_id)
    first_seen = int(existing["first_seen_at"]) if existing else now
    conn.execute(
        """
        INSERT INTO synced_workouts (
            peloton_workout_id, title, start_time, status,
            garmin_stub_id, garmin_uploaded_id, stub_deleted,
            hr_coverage_pct, avg_power, normalized_power, avg_hr,
            fit_path, first_seen_at, updated_at, last_error
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(peloton_workout_id) DO UPDATE SET
            title = excluded.title,
            start_time = excluded.start_time,
            status = excluded.status,
            garmin_stub_id = COALESCE(excluded.garmin_stub_id, synced_workouts.garmin_stub_id),
            garmin_uploaded_id = COALESCE(excluded.garmin_uploaded_id, synced_workouts.garmin_uploaded_id),
            stub_deleted = excluded.stub_deleted,
            hr_coverage_pct = COALESCE(excluded.hr_coverage_pct, synced_workouts.hr_coverage_pct),
            avg_power = COALESCE(excluded.avg_power, synced_workouts.avg_power),
            normalized_power = COALESCE(excluded.normalized_power, synced_workouts.normalized_power),
            avg_hr = COALESCE(excluded.avg_hr, synced_workouts.avg_hr),
            fit_path = COALESCE(excluded.fit_path, synced_workouts.fit_path),
            updated_at = excluded.updated_at,
            last_error = excluded.last_error
        """,
        (
            workout_id,
            title,
            start_time,
            status,
            garmin_stub_id,
            garmin_uploaded_id,
            1 if stub_deleted else 0,
            hr_coverage_pct,
            avg_power,
            normalized_power,
            avg_hr,
            fit_path,
            first_seen,
            now,
            last_error,
        ),
    )
    conn.commit()


def should_send_rate_limited_alert(
    conn: sqlite3.Connection,
    alert_key: str,
    cooldown_sec: int = 24 * 3600,
) -> bool:
    now = int(time.time())
    cur = conn.execute("SELECT last_sent_at FROM alerts WHERE alert_key = ?", (alert_key,))
    row = cur.fetchone()
    if row and (now - int(row["last_sent_at"])) < cooldown_sec:
        return False
    conn.execute(
        "INSERT INTO alerts (alert_key, last_sent_at) VALUES (?, ?) "
        "ON CONFLICT(alert_key) DO UPDATE SET last_sent_at = excluded.last_sent_at",
        (alert_key, now),
    )
    conn.commit()
    return True


def format_duration(seconds: int) -> str:
    mins, secs = divmod(max(0, int(seconds)), 60)
    hours, mins = divmod(mins, 60)
    if hours > 0:
        return f"{hours}h {mins:02d}m"
    if secs >= 30:
        mins += 1
    return f"{mins}m"


def format_discord_sync_card(
    summary: MergedRideSummary,
    garmin_match: GarminActivityMatch,
    uploaded_id: Optional[int],
    stub_deleted: bool,
) -> str:
    dur = format_duration(summary.duration_sec)
    title_clean = summary.title.removeprefix("Peloton: ").strip()

    pwr_parts: List[str] = []
    if summary.avg_power_watts is not None:
        pwr_parts.append(f"⚡ **{summary.avg_power_watts} W** avg")
    if summary.normalized_power_watts is not None:
        pwr_parts.append(f"**{summary.normalized_power_watts} W** NP")
    if summary.total_work_j is not None:
        pwr_parts.append(f"**{int(round(summary.total_work_j / 1000.0))} kJ**")
    if summary.avg_cadence_rpm is not None:
        pwr_parts.append(f"🔁 **{summary.avg_cadence_rpm} rpm**")

    hr_parts: List[str] = []
    if summary.avg_hr_bpm is not None:
        hr_str = f"❤️ **{summary.avg_hr_bpm} bpm** avg"
        if summary.max_hr_bpm is not None:
            hr_str += f" / **{summary.max_hr_bpm}** max"
        hr_str += f" (`{summary.hr_coverage_pct:.0f}%` 1s HR)"
        hr_parts.append(hr_str)
    if summary.total_distance_m is not None and summary.total_distance_m > 0:
        miles = summary.total_distance_m * METERS_TO_MILES
        hr_parts.append(f"📏 **{miles:.1f} mi**")

    footer_parts: List[str] = []
    if uploaded_id:
        footer_parts.append(f"Garmin `#{uploaded_id}`")
    else:
        footer_parts.append("Uploaded to Garmin")
    if stub_deleted:
        footer_parts.append(f"replaced watch stub `#{garmin_match.activity_id}`")
    else:
        footer_parts.append(f"HR from watch `#{garmin_match.activity_id}`")

    lines = [
        "🚴 **Synced Peloton → Garmin → TP**",
        f"**{title_clean}** (`{dur}`)",
    ]
    if pwr_parts:
        lines.append(" · ".join(pwr_parts))
    if hr_parts:
        lines.append(" · ".join(hr_parts))
    lines.append(f"_{' · '.join(footer_parts)}_")
    return "\n".join(lines)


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


def append_audit_log(log_path: Path, entry: Dict[str, Any]) -> None:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("a") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def run_sync(args: argparse.Namespace) -> Dict[str, Any]:
    state_dir: Path = args.state_dir
    state_dir.mkdir(parents=True, exist_ok=True)
    db_path = state_dir / "synced.db"
    fit_dir = state_dir / "fits"
    log_path = state_dir / "sync_log.jsonl"

    target = args.target or os.environ.get(DEFAULT_TARGET_ENV, "").strip()
    delete_stub = args.delete_garmin_stub or env_bool("PELOTON_DELETE_GARMIN_STUB", default=False)
    garmin_product_id = int(
        os.environ.get("PELOTON_FIT_PRODUCT_ID", str(DEFAULT_GARMIN_PRODUCT_ID))
    )
    garmin_serial = int(
        os.environ.get("PELOTON_FIT_SERIAL", str(DEFAULT_GARMIN_SERIAL))
    )

    conn = init_db(db_path)
    stats: Dict[str, Any] = {
        "checked_workouts": 0,
        "synced": 0,
        "waiting_for_garmin_hr": 0,
        "expired_no_hr": 0,
        "skipped_already_done": 0,
        "errors": [],
    }

    def notify(msg: str) -> None:
        if args.dry_run:
            print(f"=== DISCORD MESSAGE ===\n{msg}\n", file=sys.stderr)
            return
        if target:
            send_discord_message(args.hermes_bin, target, msg)

    try:
        peloton = PelotonClient(state_dir / "peloton_tokens.json")
        garmin = GarminClient(state_dir / "garmin_tokens")

        try:
            recent_peloton = peloton.get_recent_cycling_workouts(
                limit=args.limit,
                lookback_hours=args.lookback_hours,
            )
        except PelotonAuthError as exc:
            stats["errors"].append(str(exc))
            if not args.dry_run and should_send_rate_limited_alert(conn, "peloton_auth"):
                notify(
                    "⚠️ **Peloton → Garmin Sync: Peloton Auth Needed**\n"
                    f"_{exc}_\n"
                    "Run on Beelink: `python3 ~/.hermes/skills/peloton-garmin-sync/scripts/auth_setup.py --peloton`"
                )
            return stats

        # Filter to workouts that still need processing before calling Garmin API
        pending: List[Dict[str, Any]] = []
        for raw_w in recent_peloton:
            wid = str(raw_w["id"])
            if args.force_workout and wid != args.force_workout:
                continue
            row = get_workout_row(conn, wid)
            if not args.force_workout and row and row["status"] in ("synced", "expired_no_hr"):
                stats["skipped_already_done"] += 1
                continue
            pending.append(raw_w)

        stats["checked_workouts"] = len(pending)
        if not pending:
            return stats

        try:
            garmin_activities = garmin.get_recent_activities(limit=30)
        except GarminAuthError as exc:
            stats["errors"].append(str(exc))
            if not args.dry_run and should_send_rate_limited_alert(conn, "garmin_auth"):
                notify(
                    "⚠️ **Peloton → Garmin Sync: Garmin Auth Needed**\n"
                    f"_{exc}_\n"
                    "Run on Beelink: `python3 ~/.hermes/skills/peloton-garmin-sync/scripts/auth_setup.py --garmin`"
                )
            return stats

        uploaded_ids = get_uploaded_garmin_ids(conn)
        now = int(time.time())

        for raw_w in pending:
            wid = str(raw_w["id"])
            ride_title = str((raw_w.get("ride") or {}).get("title") or raw_w.get("name") or "Peloton Cycling")
            p_start = int(raw_w.get("start_time") or raw_w.get("created_at") or 0)
            p_end = int(raw_w.get("end_time") or (p_start + int((raw_w.get("ride") or {}).get("duration") or 1800)))

            try:
                match = match_garmin_watch_activity(
                    garmin_activities,
                    peloton_start_utc=p_start,
                    peloton_end_utc=p_end,
                    exclude_ids=uploaded_ids,
                    ignore_with_power=True,
                )

                if not match:
                    existing = get_workout_row(conn, wid)
                    first_seen = int(existing["first_seen_at"]) if existing else now
                    waited_h = (now - first_seen) / 3600.0
                    if waited_h >= args.max_wait_hours:
                        if not args.dry_run:
                            upsert_workout_state(
                                conn,
                                wid,
                                ride_title,
                                p_start,
                                "expired_no_hr",
                                last_error=f"No matching Garmin watch HR activity found within {args.max_wait_hours}h",
                            )
                            notify(
                                "⏱️ **Peloton → Garmin Sync Skipped (No Watch HR)**\n"
                                f"**{ride_title}** had no matching Garmin watch activity after {int(args.max_wait_hours)}h.\n"
                                f"_Sync your watch and run with `--force-workout {wid}` if you still want to upload it._"
                            )
                        stats["expired_no_hr"] += 1
                    else:
                        if not args.dry_run:
                            upsert_workout_state(
                                conn,
                                wid,
                                ride_title,
                                p_start,
                                "waiting_for_garmin_hr",
                            )
                        stats["waiting_for_garmin_hr"] += 1
                    continue

                workout = peloton.fetch_cycling_workout(raw_w)
                hr_series = garmin.fetch_activity_hr_series(match.activity_id)
                summary = merge_peloton_and_garmin_hr(workout, hr_series)

                if summary.hr_coverage_pct < args.min_hr_coverage:
                    existing = get_workout_row(conn, wid)
                    first_seen = int(existing["first_seen_at"]) if existing else now
                    if (now - first_seen) / 3600.0 < args.max_wait_hours:
                        if not args.dry_run:
                            upsert_workout_state(
                                conn,
                                wid,
                                workout.display_title,
                                workout.start_time,
                                "waiting_for_garmin_hr",
                                garmin_stub_id=match.activity_id,
                                hr_coverage_pct=summary.hr_coverage_pct,
                                last_error=f"HR coverage {summary.hr_coverage_pct:.1f}% < {args.min_hr_coverage:.1f}%",
                            )
                        stats["waiting_for_garmin_hr"] += 1
                        continue
                    raise RuntimeError(
                        f"Garmin activity #{match.activity_id} HR coverage too low ({summary.hr_coverage_pct:.1f}%)"
                    )

                date_tag = dt.datetime.fromtimestamp(
                    summary.start_time, tz=dt.timezone.utc
                ).strftime("%Y%m%d_%H%M")
                fit_path = fit_dir / f"peloton_{date_tag}_{wid}.fit"
                write_garmin_cycling_fit(
                    summary,
                    fit_path,
                    garmin_product_id=garmin_product_id,
                    serial_number=garmin_serial,
                )

                if args.dry_run:
                    card = format_discord_sync_card(
                        summary,
                        match,
                        uploaded_id=None,
                        stub_deleted=delete_stub,
                    )
                    notify(card)
                    stats["synced"] += 1
                    continue

                known_ids = {int(a["activityId"]) for a in garmin_activities if a.get("activityId")} | uploaded_ids
                new_id, _upload_resp = garmin.upload_fit_and_resolve_id(
                    fit_path,
                    expected_start_utc=summary.start_time,
                    exclude_ids=known_ids,
                )

                if new_id:
                    uploaded_ids.add(new_id)
                    try:
                        garmin.set_activity_name(new_id, summary.title)
                    except Exception:
                        pass

                stub_deleted = False
                if delete_stub:
                    try:
                        garmin.delete_activity(match.activity_id)
                        stub_deleted = True
                    except Exception as del_exc:
                        stats["errors"].append(
                            f"Uploaded {wid} (Garmin #{new_id}), but failed to delete stub #{match.activity_id}: {del_exc}"
                        )

                upsert_workout_state(
                    conn,
                    wid,
                    summary.title,
                    summary.start_time,
                    "synced",
                    garmin_stub_id=match.activity_id,
                    garmin_uploaded_id=new_id,
                    stub_deleted=stub_deleted,
                    hr_coverage_pct=summary.hr_coverage_pct,
                    avg_power=summary.avg_power_watts,
                    normalized_power=summary.normalized_power_watts,
                    avg_hr=summary.avg_hr_bpm,
                    fit_path=str(fit_path),
                )

                card = format_discord_sync_card(summary, match, new_id, stub_deleted)
                notify(card)

                append_audit_log(
                    log_path,
                    {
                        "ts": dt.datetime.now(dt.timezone.utc).isoformat(),
                        "peloton_workout_id": wid,
                        "title": summary.title,
                        "garmin_stub_id": match.activity_id,
                        "garmin_uploaded_id": new_id,
                        "stub_deleted": stub_deleted,
                        "hr_coverage_pct": summary.hr_coverage_pct,
                        "avg_power": summary.avg_power_watts,
                        "normalized_power": summary.normalized_power_watts,
                        "avg_hr": summary.avg_hr_bpm,
                        "fit_path": str(fit_path),
                    },
                )
                stats["synced"] += 1

            except Exception as exc:
                err_msg = f"Workout {wid} ({ride_title}): {exc}"
                stats["errors"].append(err_msg)
                if not args.dry_run:
                    upsert_workout_state(
                        conn,
                        wid,
                        ride_title,
                        p_start,
                        "error",
                        last_error=str(exc)[:500],
                    )
                    if should_send_rate_limited_alert(conn, f"err_{wid}", cooldown_sec=6 * 3600):
                        notify(f"⚠️ **Peloton → Garmin Sync Error**\n**{ride_title}**\n`{str(exc)[:240]}`")

        return stats
    finally:
        conn.close()


def main() -> None:
    load_dotenv_into_env(HERMES_HOME / ".env")

    p = argparse.ArgumentParser(description="Peloton -> Garmin (1s Watch HR Merge) -> TP Host Cron Dispatcher")
    p.add_argument("--state-dir", type=Path, default=DEFAULT_STATE_DIR)
    p.add_argument("--target", default="", help=f"Hermes send target (defaults to ${DEFAULT_TARGET_ENV})")
    p.add_argument("--hermes-bin", default=shutil.which("hermes") or DEFAULT_HERMES_BIN)
    p.add_argument("--lookback-hours", type=float, default=48.0, help="Only check Peloton rides within N hours")
    p.add_argument("--max-wait-hours", type=float, default=12.0, help="Wait up to N hours for Garmin watch HR sync")
    p.add_argument("--min-hr-coverage", type=float, default=20.0, help="Minimum % of Peloton seconds with Garmin HR")
    p.add_argument("--limit", type=int, default=15, help="Max recent Peloton workouts to inspect")
    p.add_argument(
        "--delete-garmin-stub",
        action="store_true",
        help="Delete the HR-only Garmin watch activity after merged FIT upload succeeds (or set PELOTON_DELETE_GARMIN_STUB=true)",
    )
    p.add_argument("--force-workout", default="", help="Force sync a specific Peloton workout ID")
    p.add_argument("--dry-run", action="store_true", help="Build FIT & preview Discord card without uploading or mutating SQLite")
    p.add_argument("--verbose", action="store_true", help="Print JSON stats to stderr")
    args = p.parse_args()

    args.state_dir.mkdir(parents=True, exist_ok=True)
    lock_path = args.state_dir / "sync.lock"
    with lock_path.open("w") as lock_fh:
        try:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            if args.verbose:
                print("Another peloton-garmin-sync instance is already running; exiting.", file=sys.stderr)
            return

        stats = run_sync(args)

    if args.verbose or args.dry_run:
        print(json.dumps(stats, indent=2), file=sys.stderr)


if __name__ == "__main__":
    main()
