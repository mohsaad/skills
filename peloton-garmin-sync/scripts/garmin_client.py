#!/usr/bin/env python3
"""Garmin Connect client for matching watch HR activities, pulling 1s HR, and uploading FITs.

Uses `garminconnect` (backed by `garth`) with persisted OAuth tokens stored under
~/.hermes/state/peloton-garmin-sync/garmin_tokens/ for headless Beelink cron runs.
"""

from __future__ import annotations

import datetime as dt
import io
import time
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple


class GarminAuthError(RuntimeError):
    """Raised when Garmin Connect tokens are missing or expired."""


@dataclass
class GarminActivityMatch:
    activity_id: int
    activity_name: str
    activity_type: str
    start_time_utc: int  # epoch seconds
    duration_sec: float
    overlap_sec: float
    overlap_ratio: float
    average_hr: Optional[float]
    average_power: Optional[float]


def parse_garmin_gmt_timestamp(ts_str: Optional[str]) -> Optional[int]:
    """Parse Garmin `startTimeGMT` (e.g. '2026-12-24 18:05:00') into UTC epoch seconds."""
    if not ts_str:
        return None
    s = str(ts_str).strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M:%S.%f"):
        try:
            parsed = dt.datetime.strptime(s[:26], fmt).replace(tzinfo=dt.timezone.utc)
            return int(parsed.timestamp())
        except ValueError:
            continue
    try:
        parsed = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return int(parsed.timestamp())
    except ValueError:
        return None


def match_garmin_watch_activity(
    activities: List[Dict[str, Any]],
    peloton_start_utc: int,
    peloton_end_utc: int,
    exclude_ids: Optional[Set[int]] = None,
    ignore_with_power: bool = True,
    max_start_delta_sec: int = 900,
    min_overlap_ratio: float = 0.45,
) -> Optional[GarminActivityMatch]:
    """Find the best overlapping Garmin watch activity carrying HR for a Peloton ride.

    Ranking priority:
      1. Must have HR (`averageHR > 0` or `hasHeartRate` not False).
      2. If `ignore_with_power` is True, skips activities that already have cycling power
         (prevents matching a previously uploaded merged Peloton FIT).
      3. Must overlap at least `min_overlap_ratio` of Peloton duration (or >= 180s for short rides)
         and start within `max_start_delta_sec` of Peloton start.
      4. Prefers highest overlap ratio, then indoor cycling / cycling / cardio activity types,
         then closest start time.
    """
    exclude = exclude_ids or set()
    p_dur = max(1, peloton_end_utc - peloton_start_utc)
    preferred_types = {
        "indoor_cycling",
        "virtual_ride",
        "cycling",
        "indoor_cardio",
        "cardio",
        "fitness_equipment",
    }

    candidates: List[Tuple[Tuple[int, float, int, float], GarminActivityMatch]] = []

    for act in activities:
        if not isinstance(act, dict):
            continue
        act_id_raw = act.get("activityId")
        if act_id_raw is None:
            continue
        act_id = int(act_id_raw)
        if act_id in exclude:
            continue

        avg_hr = act.get("averageHR")
        if avg_hr is not None and float(avg_hr) <= 0:
            continue

        avg_pwr = act.get("avgPower")
        if avg_pwr is None:
            avg_pwr = act.get("averagePower")
        if ignore_with_power and avg_pwr is not None and float(avg_pwr) > 0:
            continue

        g_start = parse_garmin_gmt_timestamp(act.get("startTimeGMT"))
        if g_start is None:
            begin_ms = act.get("beginTimestamp")
            if begin_ms:
                g_start = int(float(begin_ms) / 1000.0)
        if g_start is None:
            continue

        g_dur = float(act.get("duration") or act.get("elapsedDuration") or 0.0)
        if g_dur <= 0:
            continue
        g_end = int(round(g_start + g_dur))

        overlap = max(0, min(peloton_end_utc, g_end) - max(peloton_start_utc, g_start))
        if overlap <= 0:
            continue

        overlap_ratio = overlap / float(p_dur)
        start_delta = abs(g_start - peloton_start_utc)
        min_required_overlap = min(p_dur * min_overlap_ratio, 180.0) if p_dur <= 420 else p_dur * min_overlap_ratio

        if overlap < min_required_overlap:
            continue
        if start_delta > max_start_delta_sec:
            continue

        type_key = str(((act.get("activityType") or {}).get("typeKey")) or "").lower()
        has_hr_bonus = 1 if (avg_hr is not None and float(avg_hr) > 0) else 0
        type_bonus = 1 if type_key in preferred_types else 0

        match = GarminActivityMatch(
            activity_id=act_id,
            activity_name=str(act.get("activityName") or type_key or "Garmin Activity"),
            activity_type=type_key or "unknown",
            start_time_utc=g_start,
            duration_sec=g_dur,
            overlap_sec=float(overlap),
            overlap_ratio=round(overlap_ratio, 4),
            average_hr=float(avg_hr) if avg_hr is not None else None,
            average_power=float(avg_pwr) if avg_pwr is not None else None,
        )
        # Higher tuple sorts better
        score = (has_hr_bonus, round(overlap_ratio, 3), type_bonus, -float(start_delta))
        candidates.append((score, match))

    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]


def extract_hr_series_from_details(details: Dict[str, Any]) -> List[Tuple[float, int]]:
    """Parse `get_activity_details()` JSON into sorted `(utc_epoch_sec, hr_bpm)` samples."""
    descriptors = details.get("metricDescriptors") or []
    index_by_key: Dict[str, int] = {}
    for d in descriptors:
        if isinstance(d, dict) and d.get("key") is not None and d.get("metricsIndex") is not None:
            index_by_key[str(d["key"])] = int(d["metricsIndex"])

    ts_idx = index_by_key.get("directTimestamp")
    hr_idx = index_by_key.get("directHeartRate")
    if ts_idx is None or hr_idx is None:
        return []

    samples: List[Tuple[float, int]] = []
    for row in details.get("activityDetailMetrics") or []:
        metrics = row.get("metrics") if isinstance(row, dict) else None
        if not isinstance(metrics, list):
            continue
        if ts_idx >= len(metrics) or hr_idx >= len(metrics):
            continue
        ts_raw = metrics[ts_idx]
        hr_raw = metrics[hr_idx]
        if ts_raw is None or hr_raw is None:
            continue
        try:
            ts_val = float(ts_raw)
            hr_val = int(round(float(hr_raw)))
        except (TypeError, ValueError):
            continue
        if hr_val <= 25 or hr_val > 240:
            continue
        # Garmin timestamps in details are epoch milliseconds
        ts_sec = ts_val / 1000.0 if ts_val > 1e11 else ts_val
        samples.append((ts_sec, hr_val))

    samples.sort(key=lambda x: x[0])
    return samples


def extract_hr_series_from_fit_zip(zip_bytes: bytes) -> List[Tuple[float, int]]:
    """Fallback: extract 1s `(utc_epoch_sec, hr_bpm)` from Garmin's ORIGINAL `.zip` `.fit` download."""
    from garmin_fit_sdk import Decoder, Stream

    fit_bytes: Optional[bytes] = None
    if zip_bytes[:2] == b"PK":
        with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
            for name in zf.namelist():
                if name.lower().endswith(".fit"):
                    fit_bytes = zf.read(name)
                    break
    else:
        fit_bytes = zip_bytes

    if not fit_bytes:
        return []

    stream = Stream.from_byte_array(bytearray(fit_bytes))
    decoder = Decoder(stream)
    messages, _errors = decoder.read()

    samples: List[Tuple[float, int]] = []
    for rec in messages.get("record_mesgs", []):
        ts = rec.get("timestamp")
        hr = rec.get("heart_rate")
        if ts is None or hr is None:
            continue
        if isinstance(ts, dt.datetime):
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=dt.timezone.utc)
            ts_sec = ts.timestamp()
        else:
            ts_sec = float(ts)
        hr_val = int(round(float(hr)))
        if 25 < hr_val <= 240:
            samples.append((ts_sec, hr_val))

    samples.sort(key=lambda x: x[0])
    return samples


def _extract_uploaded_activity_id(upload_resp: Any) -> Optional[int]:
    """Extract Garmin activity ID from `upload_activity()` response if immediately present."""
    if not isinstance(upload_resp, dict):
        return None
    detailed = upload_resp.get("detailedImportResult") or upload_resp
    if isinstance(detailed, dict):
        successes = detailed.get("successes") or []
        if isinstance(successes, list) and successes:
            first = successes[0]
            if isinstance(first, dict) and first.get("internalId"):
                return int(first["internalId"])
        if detailed.get("activityId"):
            return int(detailed["activityId"])
    return None


class GarminClient:
    """Headless-capable Garmin Connect wrapper using persisted `garth` tokens."""

    def __init__(self, token_dir: Path) -> None:
        self.token_dir = token_dir
        self._api: Any = None

    def connect(self) -> Any:
        if self._api is not None:
            return self._api
        from garminconnect import Garmin

        if not self.token_dir.is_dir() or not any(self.token_dir.iterdir()):
            raise GarminAuthError(
                f"No Garmin tokens found in {self.token_dir}. "
                "Run auth_setup.py --garmin on the Beelink to authenticate."
            )
        try:
            api = Garmin()
            api.login(str(self.token_dir))
            # Persist any refreshed tokens back to disk
            try:
                api.garth.dump(str(self.token_dir))
            except Exception:
                pass
            self._api = api
            return api
        except Exception as exc:
            raise GarminAuthError(
                f"Garmin token login failed ({exc}). Re-run auth_setup.py --garmin."
            ) from exc

    def get_recent_activities(self, limit: int = 30) -> List[Dict[str, Any]]:
        api = self.connect()
        return api.get_activities(0, limit) or []

    def fetch_activity_hr_series(self, activity_id: int) -> List[Tuple[float, int]]:
        """Pull 1-second HR from a Garmin watch activity (details JSON primary, FIT zip fallback)."""
        api = self.connect()
        try:
            details = api.get_activity_details(activity_id)
            series = extract_hr_series_from_details(details or {})
            if series:
                return series
        except Exception:
            pass

        # Fallback: download original FIT zip and decode with official garmin_fit_sdk
        from garminconnect import Garmin

        raw_zip = api.download_activity(
            activity_id,
            dl_fmt=Garmin.ActivityDownloadFormat.ORIGINAL,
        )
        return extract_hr_series_from_fit_zip(raw_zip)

    def upload_fit_and_resolve_id(
        self,
        fit_path: Path,
        expected_start_utc: int,
        exclude_ids: Optional[Set[int]] = None,
        wait_sec: int = 12,
    ) -> Tuple[Optional[int], Any]:
        """Upload a .fit file to Garmin Connect and resolve the created Garmin activity ID."""
        api = self.connect()
        resp = api.upload_activity(str(fit_path))
        act_id = _extract_uploaded_activity_id(resp)
        if act_id:
            return act_id, resp

        # Garmin sometimes processes uploads asynchronously (202 Accepted)
        exclude = set(exclude_ids or set())
        deadline = time.time() + wait_sec
        while time.time() < deadline:
            time.sleep(3)
            recent = api.get_activities(0, 10) or []
            for act in recent:
                aid = act.get("activityId")
                if aid is None or int(aid) in exclude:
                    continue
                g_start = parse_garmin_gmt_timestamp(act.get("startTimeGMT"))
                avg_pwr = act.get("avgPower") or act.get("averagePower") or 0
                if g_start is not None and abs(g_start - expected_start_utc) <= 120 and float(avg_pwr) > 0:
                    return int(aid), resp
        return None, resp

    def set_activity_name(self, activity_id: int, title: str) -> None:
        api = self.connect()
        api.set_activity_name(activity_id, title[:190])

    def delete_activity(self, activity_id: int) -> None:
        api = self.connect()
        api.delete_activity(activity_id)
