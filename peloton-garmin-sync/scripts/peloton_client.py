#!/usr/bin/env python3
"""Peloton Auth0 OAuth2 client & cycling telemetry fetcher.

Supports:
  1. Persisted Auth0 OAuth2 tokens (`access_token` + `refresh_token`) stored in
     ~/.hermes/state/peloton-garmin-sync/peloton_tokens.json (chmod 600).
  2. Automatic headless token refresh via Auth0 `grant_type=refresh_token`.
  3. Optional password-grant bootstrap (or manual bearer/refresh token import
     via auth_setup.py if Peloton requires interactive browser login).
  4. Fetching completed cycling workouts + 1-second performance_graph streams
     (power/output, cadence, resistance, speed, cumulative distance, calories).
"""

from __future__ import annotations

import base64
import json
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

import requests

PELOTON_API_BASE = "https://api.onepeloton.com"
PELOTON_AUTH0_URL = "https://auth.onepeloton.com/oauth/token"
PELOTON_AUTH0_AUDIENCE = "https://api.onepeloton.com/"
# Public Peloton web/mobile Auth0 client ID (overridable via PELOTON_AUTH0_CLIENT_ID)
DEFAULT_AUTH0_CLIENT_ID = "mgsmWCD0A8Qn6uz6mmqI6qeBNHH9IPwS"

MPH_TO_MPS = 0.44704
KPH_TO_MPS = 1.0 / 3.6
MI_TO_METERS = 1609.344


class PelotonAuthError(RuntimeError):
    """Raised when Peloton authentication or token refresh fails."""


@dataclass
class PelotonRecord:
    timestamp: int  # UTC epoch seconds
    offset_sec: int
    power_watts: Optional[float] = None
    cadence_rpm: Optional[int] = None
    resistance_pct: Optional[float] = None
    speed_mps: Optional[float] = None
    distance_m: Optional[float] = None
    peloton_hr_bpm: Optional[int] = None


@dataclass
class PelotonSegment:
    name: str
    start_offset_sec: int
    length_sec: int


@dataclass
class PelotonCyclingWorkout:
    workout_id: str
    title: str
    instructor: str
    start_time: int  # UTC epoch seconds
    end_time: int    # UTC epoch seconds
    duration_sec: int
    total_output_kj: Optional[float]
    total_distance_m: Optional[float]
    total_calories: Optional[int]
    avg_power_watts: Optional[float]
    max_power_watts: Optional[float]
    avg_cadence_rpm: Optional[float]
    max_cadence_rpm: Optional[int]
    avg_resistance_pct: Optional[float]
    avg_speed_mps: Optional[float]
    records: List[PelotonRecord] = field(default_factory=list)
    segments: List[PelotonSegment] = field(default_factory=list)

    @property
    def display_title(self) -> str:
        if self.instructor:
            return f"Peloton: {self.title} — {self.instructor}"
        return f"Peloton: {self.title}"


def _decode_jwt_exp(token: str) -> Optional[int]:
    """Decode JWT `exp` claim without external JWT dependencies."""
    parts = token.split(".")
    if len(parts) < 2:
        return None
    payload_b64 = parts[1] + "=" * (-len(parts[1]) % 4)
    try:
        payload = json.loads(base64.urlsafe_b64decode(payload_b64).decode("utf-8"))
        exp = payload.get("exp")
        return int(exp) if exp is not None else None
    except Exception:
        return None


def _write_secret_json(path: Path, data: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n")
    os.chmod(tmp, 0o600)
    tmp.replace(path)


class PelotonClient:
    """Headless-capable Peloton REST API client with persisted Auth0 tokens."""

    def __init__(
        self,
        token_path: Path,
        client_id: Optional[str] = None,
        timeout: int = 30,
    ) -> None:
        self.token_path = token_path
        self.client_id = (
            client_id
            or os.environ.get("PELOTON_AUTH0_CLIENT_ID", "").strip()
            or DEFAULT_AUTH0_CLIENT_ID
        )
        self.timeout = timeout
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": "peloton-garmin-sync/1.0",
            "Peloton-Platform": "web",
            "Accept": "application/json",
        })
        self._tokens: Dict[str, Any] = {}
        self._load_tokens()

    def _load_tokens(self) -> None:
        if self.token_path.is_file():
            try:
                self._tokens = json.loads(self.token_path.read_text())
            except Exception:
                self._tokens = {}

    def _save_tokens(self) -> None:
        _write_secret_json(self.token_path, self._tokens)

    def save_manual_tokens(
        self,
        access_token: str,
        refresh_token: Optional[str] = None,
        user_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Persist externally acquired Auth0 tokens (e.g. from browser DevTools or PKCE)."""
        access_token = access_token.strip()
        if access_token.lower().startswith("bearer "):
            access_token = access_token[7:].strip()

        expires_at = _decode_jwt_exp(access_token) or (int(time.time()) + 3600 * 24)
        self._tokens = {
            "access_token": access_token,
            "refresh_token": (refresh_token or "").strip() or None,
            "expires_at": expires_at,
            "user_id": user_id or self._tokens.get("user_id"),
            "updated_at": int(time.time()),
        }
        if not self._tokens.get("user_id"):
            me = self.get_me()
            self._tokens["user_id"] = me.get("id")
        self._save_tokens()
        return self._tokens

    def login_with_password(self, username: str, password: str) -> Dict[str, Any]:
        """Authenticate via Peloton Auth0 password grant and persist tokens."""
        payload = {
            "grant_type": "password",
            "client_id": self.client_id,
            "audience": PELOTON_AUTH0_AUDIENCE,
            "scope": "openid profile email offline_access",
            "username": username,
            "password": password,
        }
        resp = self.session.post(PELOTON_AUTH0_URL, json=payload, timeout=self.timeout)
        if resp.status_code != 200:
            raise PelotonAuthError(
                f"Peloton Auth0 login failed (HTTP {resp.status_code}): {resp.text[:300]}"
            )
        data = resp.json()
        access_token = data.get("access_token")
        if not access_token:
            raise PelotonAuthError("Peloton Auth0 response missing access_token")

        expires_in = int(data.get("expires_in", 48 * 3600))
        expires_at = _decode_jwt_exp(access_token) or (int(time.time()) + expires_in)
        self._tokens = {
            "access_token": access_token,
            "refresh_token": data.get("refresh_token"),
            "expires_at": expires_at,
            "user_id": data.get("user_id"),
            "updated_at": int(time.time()),
        }
        if not self._tokens.get("user_id"):
            me = self.get_me()
            self._tokens["user_id"] = me.get("id")
        self._save_tokens()
        return self._tokens

    def refresh_access_token(self) -> Dict[str, Any]:
        """Refresh Peloton Auth0 access token using persisted refresh_token."""
        refresh_token = self._tokens.get("refresh_token")
        if not refresh_token:
            raise PelotonAuthError(
                "Peloton access token expired and no refresh_token is saved. "
                "Re-run auth_setup.py --peloton to re-authenticate."
            )
        payload = {
            "grant_type": "refresh_token",
            "client_id": self.client_id,
            "refresh_token": refresh_token,
        }
        resp = self.session.post(PELOTON_AUTH0_URL, json=payload, timeout=self.timeout)
        if resp.status_code != 200:
            raise PelotonAuthError(
                f"Peloton Auth0 refresh failed (HTTP {resp.status_code}): {resp.text[:300]}"
            )
        data = resp.json()
        access_token = data.get("access_token")
        if not access_token:
            raise PelotonAuthError("Peloton Auth0 refresh response missing access_token")

        expires_in = int(data.get("expires_in", 48 * 3600))
        expires_at = _decode_jwt_exp(access_token) or (int(time.time()) + expires_in)
        self._tokens["access_token"] = access_token
        if data.get("refresh_token"):
            self._tokens["refresh_token"] = data["refresh_token"]
        self._tokens["expires_at"] = expires_at
        self._tokens["updated_at"] = int(time.time())
        self._save_tokens()
        return self._tokens

    def ensure_authenticated(self) -> str:
        """Return a valid Bearer access token, refreshing or re-authenticating if needed."""
        now = int(time.time())
        access_token = self._tokens.get("access_token")
        expires_at = int(self._tokens.get("expires_at") or 0)

        if access_token and expires_at > now + 300:
            return access_token

        if self._tokens.get("refresh_token"):
            try:
                self.refresh_access_token()
                return self._tokens["access_token"]
            except PelotonAuthError:
                pass

        env_user = os.environ.get("PELOTON_USERNAME", "").strip()
        env_pass = os.environ.get("PELOTON_PASSWORD", "").strip()
        if env_user and env_pass:
            self.login_with_password(env_user, env_pass)
            return self._tokens["access_token"]

        if access_token:
            # Might still be accepted if expires_at wasn't known; caller handles 401
            return access_token

        raise PelotonAuthError(
            f"No valid Peloton token found at {self.token_path}. "
            "Run auth_setup.py --peloton on the Beelink to authenticate."
        )

    def _get(self, path: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        token = self.ensure_authenticated()
        url = f"{PELOTON_API_BASE}{path}"
        headers = {"Authorization": f"Bearer {token}"}
        resp = self.session.get(url, headers=headers, params=params, timeout=self.timeout)

        if resp.status_code == 401:
            # Attempt one refresh / password re-login on 401
            if self._tokens.get("refresh_token"):
                self.refresh_access_token()
            else:
                env_user = os.environ.get("PELOTON_USERNAME", "").strip()
                env_pass = os.environ.get("PELOTON_PASSWORD", "").strip()
                if env_user and env_pass:
                    self.login_with_password(env_user, env_pass)
                else:
                    raise PelotonAuthError(
                        "Peloton API returned 401 Unauthorized. Re-run auth_setup.py --peloton."
                    )
            headers = {"Authorization": f"Bearer {self._tokens['access_token']}"}
            resp = self.session.get(url, headers=headers, params=params, timeout=self.timeout)

        if resp.status_code == 401:
            raise PelotonAuthError(
                "Peloton API returned 401 after token refresh. Re-run auth_setup.py --peloton."
            )
        resp.raise_for_status()
        return resp.json()

    def get_me(self) -> Dict[str, Any]:
        return self._get("/api/me")

    def get_user_id(self) -> str:
        uid = self._tokens.get("user_id")
        if uid:
            return str(uid)
        me = self.get_me()
        uid = me.get("id")
        if not uid:
            raise PelotonAuthError("Could not resolve Peloton user ID from /api/me")
        self._tokens["user_id"] = str(uid)
        self._save_tokens()
        return str(uid)

    def get_recent_cycling_workouts(
        self,
        limit: int = 15,
        lookback_hours: float = 48.0,
    ) -> List[Dict[str, Any]]:
        """Return completed Peloton cycling workouts within the lookback window (oldest first)."""
        user_id = self.get_user_id()
        data = self._get(
            f"/api/user/{user_id}/workouts",
            params={"joins": "ride,ride.instructor", "limit": limit, "page": 0},
        )
        cutoff = int(time.time() - lookback_hours * 3600) if lookback_hours > 0 else 0
        workouts: List[Dict[str, Any]] = []
        for w in data.get("data", []):
            if str(w.get("status") or "").upper() != "COMPLETE":
                continue
            discipline = str(
                w.get("fitness_discipline")
                or (w.get("ride") or {}).get("fitness_discipline")
                or ""
            ).lower()
            if discipline != "cycling":
                continue
            start_time = int(w.get("start_time") or w.get("created_at") or 0)
            if cutoff and start_time < cutoff:
                continue
            workouts.append(w)

        workouts.sort(key=lambda x: int(x.get("start_time") or x.get("created_at") or 0))
        return workouts

    def get_workout_performance_graph(self, workout_id: str, every_n: int = 1) -> Dict[str, Any]:
        return self._get(
            f"/api/workout/{workout_id}/performance_graph",
            params={"every_n": every_n},
        )

    def fetch_cycling_workout(self, raw_workout: Dict[str, Any]) -> PelotonCyclingWorkout:
        """Fetch 1-second telemetry and parse a Peloton cycling workout."""
        workout_id = str(raw_workout["id"])
        graph = self.get_workout_performance_graph(workout_id, every_n=1)
        return parse_peloton_cycling_workout(raw_workout, graph)


def _metric_by_slug(items: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    return {
        str(item.get("slug") or "").lower(): item
        for item in (items or [])
        if isinstance(item, dict) and item.get("slug")
    }


def _to_float(val: Any) -> Optional[float]:
    if val is None:
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _speed_to_mps(val: Optional[float], unit: str) -> Optional[float]:
    if val is None:
        return None
    u = unit.lower().strip()
    if "mph" in u or "mi" in u:
        return val * MPH_TO_MPS
    if "kph" in u or "km" in u:
        return val * KPH_TO_MPS
    if "m/s" in u:
        return val
    # Peloton defaults to mph when unspecified in US accounts
    return val * MPH_TO_MPS


def _distance_to_meters(val: Optional[float], unit: str) -> Optional[float]:
    if val is None:
        return None
    u = unit.lower().strip()
    if "mi" in u:
        return val * MI_TO_METERS
    if "km" in u:
        return val * 1000.0
    if u in ("m", "meters", "metres"):
        return val
    return val * MI_TO_METERS


def parse_peloton_cycling_workout(
    raw_workout: Dict[str, Any],
    graph: Dict[str, Any],
) -> PelotonCyclingWorkout:
    """Parse raw Peloton workout metadata + performance_graph JSON into structured 1s telemetry."""
    workout_id = str(raw_workout["id"])
    ride = raw_workout.get("ride") or {}
    instructor_obj = ride.get("instructor") or {}
    title = str(ride.get("title") or raw_workout.get("name") or "Peloton Indoor Cycling").strip()
    instructor = str(instructor_obj.get("name") or "").strip()

    start_time = int(raw_workout.get("start_time") or raw_workout.get("created_at") or 0)
    end_time = int(raw_workout.get("end_time") or 0)

    offsets = [int(s) for s in (graph.get("seconds_since_pedaling_start") or [])]
    metrics = _metric_by_slug(graph.get("metrics") or [])
    summaries = _metric_by_slug(graph.get("summaries") or [])

    output_m = metrics.get("output") or {}
    cadence_m = metrics.get("cadence") or {}
    resistance_m = metrics.get("resistance") or {}
    speed_m = metrics.get("speed") or {}
    hr_m = metrics.get("heart_rate") or {}

    output_vals = output_m.get("values") or []
    cadence_vals = cadence_m.get("values") or []
    resistance_vals = resistance_m.get("values") or []
    speed_vals = speed_m.get("values") or []
    speed_unit = str(speed_m.get("display_unit") or "mph")
    hr_vals = hr_m.get("values") or []

    # Summary values
    dist_s = summaries.get("distance") or {}
    total_distance_m = _distance_to_meters(
        _to_float(dist_s.get("value")),
        str(dist_s.get("display_unit") or "mi"),
    )

    out_s = summaries.get("total_output") or {}
    out_val = _to_float(out_s.get("value"))
    out_unit = str(out_s.get("display_unit") or "kj").lower()
    if out_val is not None and out_unit == "j":
        total_output_kj = out_val / 1000.0
    else:
        total_output_kj = out_val

    cal_s = summaries.get("calories") or {}
    cal_val = _to_float(cal_s.get("value"))
    total_calories = int(round(cal_val)) if cal_val is not None else None

    # Build 1-second records & integrate speed -> cumulative distance
    records: List[PelotonRecord] = []
    cum_dist = 0.0
    prev_offset: Optional[int] = None

    for idx, off in enumerate(offsets):
        ts = start_time + off
        pwr = _to_float(output_vals[idx]) if idx < len(output_vals) else None
        cad_f = _to_float(cadence_vals[idx]) if idx < len(cadence_vals) else None
        cad = int(round(cad_f)) if cad_f is not None and cad_f >= 0 else None
        res = _to_float(resistance_vals[idx]) if idx < len(resistance_vals) else None
        spd = _speed_to_mps(
            _to_float(speed_vals[idx]) if idx < len(speed_vals) else None,
            speed_unit,
        )
        phr_f = _to_float(hr_vals[idx]) if idx < len(hr_vals) else None
        phr = int(round(phr_f)) if phr_f is not None and phr_f > 0 else None

        if prev_offset is not None and spd is not None and spd >= 0:
            dt_sec = max(0, off - prev_offset)
            cum_dist += spd * dt_sec
        prev_offset = off

        records.append(
            PelotonRecord(
                timestamp=ts,
                offset_sec=off,
                power_watts=pwr if (pwr is not None and pwr >= 0) else None,
                cadence_rpm=cad,
                resistance_pct=res,
                speed_mps=spd if (spd is not None and spd >= 0) else None,
                distance_m=cum_dist,
                peloton_hr_bpm=phr,
            )
        )

    # Scale integrated cumulative distance to match Peloton's official summary distance
    if records and total_distance_m is not None and total_distance_m > 0:
        if cum_dist > 0:
            scale = total_distance_m / cum_dist
            for r in records:
                if r.distance_m is not None:
                    r.distance_m = round(r.distance_m * scale, 2)
        else:
            # Fallback if speed array was absent: linear distance progression
            n = max(1, len(records) - 1)
            for i, r in enumerate(records):
                r.distance_m = round(total_distance_m * (i / n), 2)
    elif total_distance_m is None and cum_dist > 0:
        total_distance_m = round(cum_dist, 2)

    duration_sec = int(graph.get("duration") or 0)
    if duration_sec <= 0 and offsets:
        duration_sec = max(1, offsets[-1] - offsets[0] + 1)
    if duration_sec <= 0 and end_time > start_time:
        duration_sec = end_time - start_time
    if end_time <= start_time:
        end_time = start_time + duration_sec

    segments: List[PelotonSegment] = []
    for seg in graph.get("segment_list") or []:
        if not isinstance(seg, dict):
            continue
        seg_len = int(seg.get("length") or 0)
        seg_off = int(seg.get("start_time_offset") or 0)
        if seg_len > 0:
            segments.append(
                PelotonSegment(
                    name=str(seg.get("name") or "Segment"),
                    start_offset_sec=seg_off,
                    length_sec=seg_len,
                )
            )

    avg_cad = _to_float(cadence_m.get("average_value"))
    max_cad_f = _to_float(cadence_m.get("max_value"))

    return PelotonCyclingWorkout(
        workout_id=workout_id,
        title=title,
        instructor=instructor,
        start_time=start_time,
        end_time=end_time,
        duration_sec=duration_sec,
        total_output_kj=total_output_kj,
        total_distance_m=total_distance_m,
        total_calories=total_calories,
        avg_power_watts=_to_float(output_m.get("average_value")),
        max_power_watts=_to_float(output_m.get("max_value")),
        avg_cadence_rpm=avg_cad,
        max_cadence_rpm=int(round(max_cad_f)) if max_cad_f is not None else None,
        avg_resistance_pct=_to_float(resistance_m.get("average_value")),
        avg_speed_mps=_speed_to_mps(_to_float(speed_m.get("average_value")), speed_unit),
        records=records,
        segments=segments,
    )
