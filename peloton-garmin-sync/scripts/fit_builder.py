#!/usr/bin/env python3
"""Merge Peloton 1s cycling telemetry with Garmin 1s watch HR into a Garmin-spoofed FIT file.

Features:
  - Timestamp-aligns Garmin watch 1s HR samples onto Peloton's 1s timeline (linear
    interpolation across short <=10s gaps; leaves None across sensor dropouts >10s).
  - Computes Coggan Normalized Power (30s rolling average 4th-power root), total mechanical
    work (Joules), average/max power, cadence, speed, and heart rate.
  - Writes a Garmin-compatible indoor cycling `.fit` file using `fit-tool` with Garmin
    device metadata (`Manufacturer.GARMIN` + Edge 1040 product ID by default) so Garmin
    Connect computes Training Load/Effect and forwards cleanly to TrainingPeaks via AutoSync.
"""

from __future__ import annotations

import bisect
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, List, Optional, Tuple

from peloton_client import PelotonCyclingWorkout

# Garmin Edge 1040 (Garmin FIT Profile product ID = 3843)
DEFAULT_GARMIN_PRODUCT_ID = 3843
DEFAULT_GARMIN_SERIAL = 3412345678


@dataclass
class MergedRecord:
    timestamp: int  # UTC epoch seconds
    offset_sec: int
    power_watts: Optional[int] = None
    cadence_rpm: Optional[int] = None
    heart_rate_bpm: Optional[int] = None
    speed_mps: Optional[float] = None
    distance_m: Optional[float] = None


@dataclass
class MergedRideSummary:
    workout_id: str
    title: str
    start_time: int
    end_time: int
    duration_sec: int
    record_count: int
    hr_matched_count: int
    hr_coverage_pct: float
    avg_power_watts: Optional[int]
    max_power_watts: Optional[int]
    normalized_power_watts: Optional[int]
    total_work_j: Optional[int]
    avg_cadence_rpm: Optional[int]
    max_cadence_rpm: Optional[int]
    avg_hr_bpm: Optional[int]
    max_hr_bpm: Optional[int]
    avg_speed_mps: Optional[float]
    max_speed_mps: Optional[float]
    total_distance_m: Optional[float]
    total_calories: Optional[int]
    records: List[MergedRecord] = field(default_factory=list)


def _lookup_hr_at_timestamp(
    hr_times: List[float],
    hr_vals: List[int],
    target_ts: float,
    max_interp_gap_sec: float = 10.0,
    max_nearest_sec: float = 5.0,
) -> Optional[int]:
    """Interpolate or match a Garmin 1s HR value at `target_ts` without fabricating dropouts."""
    if not hr_times:
        return None

    idx = bisect.bisect_left(hr_times, target_ts)

    # Exact match
    if idx < len(hr_times) and abs(hr_times[idx] - target_ts) <= 0.5:
        return hr_vals[idx]

    # Bracketed between idx-1 and idx -> linear interpolation if gap <= max_interp_gap_sec
    if 0 < idx < len(hr_times):
        t0, v0 = hr_times[idx - 1], hr_vals[idx - 1]
        t1, v1 = hr_times[idx], hr_vals[idx]
        gap = t1 - t0
        if 0 < gap <= max_interp_gap_sec:
            frac = (target_ts - t0) / gap
            return int(round(v0 + frac * (v1 - v0)))

    # Fallback: nearest neighbor within max_nearest_sec (edges or right beside a gap)
    best_dist = float("inf")
    best_val: Optional[int] = None
    for cand_idx in (idx - 1, idx):
        if 0 <= cand_idx < len(hr_times):
            dist = abs(hr_times[cand_idx] - target_ts)
            if dist < best_dist:
                best_dist = dist
                best_val = hr_vals[cand_idx]
    if best_dist <= max_nearest_sec:
        return best_val
    return None


def compute_normalized_power(records: List[MergedRecord]) -> Optional[int]:
    """Compute Coggan Normalized Power (30-second rolling average ^4 mean ^0.25)."""
    # Build uniform 1-second power series from start to end
    power_points = [(r.offset_sec, r.power_watts) for r in records if r.power_watts is not None]
    if len(power_points) < 30:
        return None

    # Use rolling 30-sample window (records are 1s Peloton samples)
    powers = [float(p) for _, p in power_points]
    window = 30
    rolling_sum = sum(powers[:window])
    fourth_powers: List[float] = [(rolling_sum / window) ** 4]
    for i in range(window, len(powers)):
        rolling_sum += powers[i] - powers[i - window]
        fourth_powers.append((rolling_sum / window) ** 4)

    if not fourth_powers:
        return None
    mean_fourth = sum(fourth_powers) / len(fourth_powers)
    return int(round(math.pow(mean_fourth, 0.25)))


def merge_peloton_and_garmin_hr(
    workout: PelotonCyclingWorkout,
    garmin_hr_series: List[Tuple[float, int]],
    max_interp_gap_sec: float = 10.0,
) -> MergedRideSummary:
    """Align Garmin watch 1s HR stream onto Peloton's 1s cycling records and compute summary stats."""
    sorted_hr = sorted(garmin_hr_series, key=lambda x: x[0])
    hr_times = [t for t, _ in sorted_hr]
    hr_vals = [v for _, v in sorted_hr]

    merged: List[MergedRecord] = []
    hr_matched = 0

    for rec in workout.records:
        hr = _lookup_hr_at_timestamp(
            hr_times,
            hr_vals,
            float(rec.timestamp),
            max_interp_gap_sec=max_interp_gap_sec,
        )
        if hr is not None:
            hr_matched += 1
        merged.append(
            MergedRecord(
                timestamp=rec.timestamp,
                offset_sec=rec.offset_sec,
                power_watts=int(round(rec.power_watts)) if rec.power_watts is not None else None,
                cadence_rpm=rec.cadence_rpm,
                heart_rate_bpm=hr,
                speed_mps=rec.speed_mps,
                distance_m=rec.distance_m,
            )
        )

    powers = [r.power_watts for r in merged if r.power_watts is not None]
    cadences = [r.cadence_rpm for r in merged if r.cadence_rpm is not None and r.cadence_rpm > 0]
    hrs = [r.heart_rate_bpm for r in merged if r.heart_rate_bpm is not None]
    speeds = [r.speed_mps for r in merged if r.speed_mps is not None]

    avg_pwr = int(round(sum(powers) / len(powers))) if powers else (
        int(round(workout.avg_power_watts)) if workout.avg_power_watts is not None else None
    )
    max_pwr = max(powers) if powers else (
        int(round(workout.max_power_watts)) if workout.max_power_watts is not None else None
    )
    np_watts = compute_normalized_power(merged)

    if workout.total_output_kj is not None and workout.total_output_kj > 0:
        total_work_j = int(round(workout.total_output_kj * 1000.0))
    elif powers and len(merged) >= 2:
        total_work_j = int(round(sum(powers)))
    else:
        total_work_j = None

    avg_cad = int(round(sum(cadences) / len(cadences))) if cadences else (
        int(round(workout.avg_cadence_rpm)) if workout.avg_cadence_rpm is not None else None
    )
    max_cad = max(cadences) if cadences else workout.max_cadence_rpm

    avg_hr = int(round(sum(hrs) / len(hrs))) if hrs else None
    max_hr = max(hrs) if hrs else None

    avg_spd = (sum(speeds) / len(speeds)) if speeds else workout.avg_speed_mps
    max_spd = max(speeds) if speeds else None

    total_dist = workout.total_distance_m
    if total_dist is None and merged and merged[-1].distance_m is not None:
        total_dist = merged[-1].distance_m

    start_ts = merged[0].timestamp if merged else workout.start_time
    end_ts = merged[-1].timestamp if merged else workout.end_time
    duration = max(workout.duration_sec, max(1, end_ts - start_ts))
    hr_cov = round(100.0 * hr_matched / len(merged), 1) if merged else 0.0

    return MergedRideSummary(
        workout_id=workout.workout_id,
        title=workout.display_title,
        start_time=start_ts,
        end_time=end_ts,
        duration_sec=duration,
        record_count=len(merged),
        hr_matched_count=hr_matched,
        hr_coverage_pct=hr_cov,
        avg_power_watts=avg_pwr,
        max_power_watts=max_pwr,
        normalized_power_watts=np_watts,
        total_work_j=total_work_j,
        avg_cadence_rpm=avg_cad,
        max_cadence_rpm=max_cad,
        avg_hr_bpm=avg_hr,
        max_hr_bpm=max_hr,
        avg_speed_mps=avg_spd,
        max_speed_mps=max_spd,
        total_distance_m=total_dist,
        total_calories=workout.total_calories,
        records=merged,
    )


def _set_attr_safe(obj: Any, attr: str, value: Any) -> None:
    """Set a fit_tool message attribute safely, handling Enum vs int property differences."""
    if value is None or not hasattr(obj, attr):
        return
    try:
        setattr(obj, attr, value)
    except (TypeError, ValueError):
        if hasattr(value, "value"):
            setattr(obj, attr, value.value)
        else:
            raise


def write_garmin_cycling_fit(
    summary: MergedRideSummary,
    output_path: Path,
    garmin_product_id: int = DEFAULT_GARMIN_PRODUCT_ID,
    serial_number: int = DEFAULT_GARMIN_SERIAL,
) -> Path:
    """Serialize a merged cycling ride into a Garmin-spoofed indoor cycling `.fit` file."""
    from fit_tool.fit_file_builder import FitFileBuilder
    from fit_tool.profile.messages.activity_message import ActivityMessage
    from fit_tool.profile.messages.device_info_message import DeviceInfoMessage
    from fit_tool.profile.messages.event_message import EventMessage
    from fit_tool.profile.messages.file_id_message import FileIdMessage
    from fit_tool.profile.messages.lap_message import LapMessage
    from fit_tool.profile.messages.record_message import RecordMessage
    from fit_tool.profile.messages.session_message import SessionMessage
    from fit_tool.profile.profile_type import (
        Activity,
        Event,
        EventType,
        FileType,
        Manufacturer,
        Sport,
        SubSport,
    )

    if not summary.records:
        raise ValueError("Cannot build FIT file with 0 merged records")

    start_ms = int(summary.start_time) * 1000
    end_ms = int(summary.end_time) * 1000
    dur_s = float(summary.duration_sec)

    builder = FitFileBuilder(auto_define=True, min_string_size=50)

    # 1. File ID (spoofed as Garmin device so Garmin Connect computes Training Load & forwards to TP)
    file_id = FileIdMessage()
    _set_attr_safe(file_id, "type", FileType.ACTIVITY)
    _set_attr_safe(file_id, "manufacturer", Manufacturer.GARMIN.value)
    _set_attr_safe(file_id, "product", int(garmin_product_id))
    _set_attr_safe(file_id, "serial_number", int(serial_number))
    _set_attr_safe(file_id, "time_created", start_ms)
    builder.add(file_id)

    # 2. Device Info
    dev = DeviceInfoMessage()
    _set_attr_safe(dev, "timestamp", start_ms)
    _set_attr_safe(dev, "device_index", 0)
    _set_attr_safe(dev, "manufacturer", Manufacturer.GARMIN.value)
    _set_attr_safe(dev, "product", int(garmin_product_id))
    _set_attr_safe(dev, "serial_number", int(serial_number))
    _set_attr_safe(dev, "software_version", 24.19)
    builder.add(dev)

    # 3. Timer Start Event
    ev_start = EventMessage()
    _set_attr_safe(ev_start, "timestamp", start_ms)
    _set_attr_safe(ev_start, "event", Event.TIMER)
    _set_attr_safe(ev_start, "event_type", EventType.START)
    builder.add(ev_start)

    # 4. 1-Second Record Messages
    for r in summary.records:
        rec = RecordMessage()
        _set_attr_safe(rec, "timestamp", int(r.timestamp) * 1000)
        if r.power_watts is not None:
            _set_attr_safe(rec, "power", max(0, min(65534, int(r.power_watts))))
        if r.cadence_rpm is not None:
            _set_attr_safe(rec, "cadence", max(0, min(254, int(r.cadence_rpm))))
        if r.heart_rate_bpm is not None:
            _set_attr_safe(rec, "heart_rate", max(1, min(254, int(r.heart_rate_bpm))))
        if r.speed_mps is not None:
            spd = max(0.0, float(r.speed_mps))
            _set_attr_safe(rec, "enhanced_speed", spd)
            _set_attr_safe(rec, "speed", spd)
        if r.distance_m is not None:
            _set_attr_safe(rec, "distance", max(0.0, float(r.distance_m)))
        builder.add(rec)

    # 5. Timer Stop Event
    ev_stop = EventMessage()
    _set_attr_safe(ev_stop, "timestamp", end_ms)
    _set_attr_safe(ev_stop, "event", Event.TIMER)
    _set_attr_safe(ev_stop, "event_type", EventType.STOP_ALL)
    builder.add(ev_stop)

    # 6. Lap Message
    lap = LapMessage()
    _set_attr_safe(lap, "message_index", 0)
    _set_attr_safe(lap, "timestamp", end_ms)
    _set_attr_safe(lap, "start_time", start_ms)
    _set_attr_safe(lap, "total_elapsed_time", dur_s)
    _set_attr_safe(lap, "total_timer_time", dur_s)
    _set_attr_safe(lap, "sport", Sport.CYCLING)
    _set_attr_safe(lap, "sub_sport", SubSport.INDOOR_CYCLING)
    if summary.total_distance_m is not None:
        _set_attr_safe(lap, "total_distance", float(summary.total_distance_m))
    if summary.total_calories is not None:
        _set_attr_safe(lap, "total_calories", int(summary.total_calories))
    if summary.avg_power_watts is not None:
        _set_attr_safe(lap, "avg_power", int(summary.avg_power_watts))
    if summary.max_power_watts is not None:
        _set_attr_safe(lap, "max_power", int(summary.max_power_watts))
    if summary.normalized_power_watts is not None:
        _set_attr_safe(lap, "normalized_power", int(summary.normalized_power_watts))
    if summary.total_work_j is not None:
        _set_attr_safe(lap, "total_work", int(summary.total_work_j))
    if summary.avg_cadence_rpm is not None:
        _set_attr_safe(lap, "avg_cadence", int(summary.avg_cadence_rpm))
    if summary.max_cadence_rpm is not None:
        _set_attr_safe(lap, "max_cadence", int(summary.max_cadence_rpm))
    if summary.avg_hr_bpm is not None:
        _set_attr_safe(lap, "avg_heart_rate", int(summary.avg_hr_bpm))
    if summary.max_hr_bpm is not None:
        _set_attr_safe(lap, "max_heart_rate", int(summary.max_hr_bpm))
    if summary.avg_speed_mps is not None:
        _set_attr_safe(lap, "enhanced_avg_speed", float(summary.avg_speed_mps))
        _set_attr_safe(lap, "avg_speed", float(summary.avg_speed_mps))
    if summary.max_speed_mps is not None:
        _set_attr_safe(lap, "enhanced_max_speed", float(summary.max_speed_mps))
        _set_attr_safe(lap, "max_speed", float(summary.max_speed_mps))
    builder.add(lap)

    # 7. Session Message
    session = SessionMessage()
    _set_attr_safe(session, "message_index", 0)
    _set_attr_safe(session, "timestamp", end_ms)
    _set_attr_safe(session, "start_time", start_ms)
    _set_attr_safe(session, "total_elapsed_time", dur_s)
    _set_attr_safe(session, "total_timer_time", dur_s)
    _set_attr_safe(session, "sport", Sport.CYCLING)
    _set_attr_safe(session, "sub_sport", SubSport.INDOOR_CYCLING)
    _set_attr_safe(session, "first_lap_index", 0)
    _set_attr_safe(session, "num_laps", 1)
    if summary.total_distance_m is not None:
        _set_attr_safe(session, "total_distance", float(summary.total_distance_m))
    if summary.total_calories is not None:
        _set_attr_safe(session, "total_calories", int(summary.total_calories))
    if summary.avg_power_watts is not None:
        _set_attr_safe(session, "avg_power", int(summary.avg_power_watts))
    if summary.max_power_watts is not None:
        _set_attr_safe(session, "max_power", int(summary.max_power_watts))
    if summary.normalized_power_watts is not None:
        _set_attr_safe(session, "normalized_power", int(summary.normalized_power_watts))
    if summary.total_work_j is not None:
        _set_attr_safe(session, "total_work", int(summary.total_work_j))
    if summary.avg_cadence_rpm is not None:
        _set_attr_safe(session, "avg_cadence", int(summary.avg_cadence_rpm))
    if summary.max_cadence_rpm is not None:
        _set_attr_safe(session, "max_cadence", int(summary.max_cadence_rpm))
    if summary.avg_hr_bpm is not None:
        _set_attr_safe(session, "avg_heart_rate", int(summary.avg_hr_bpm))
    if summary.max_hr_bpm is not None:
        _set_attr_safe(session, "max_heart_rate", int(summary.max_hr_bpm))
    if summary.avg_speed_mps is not None:
        _set_attr_safe(session, "enhanced_avg_speed", float(summary.avg_speed_mps))
        _set_attr_safe(session, "avg_speed", float(summary.avg_speed_mps))
    if summary.max_speed_mps is not None:
        _set_attr_safe(session, "enhanced_max_speed", float(summary.max_speed_mps))
        _set_attr_safe(session, "max_speed", float(summary.max_speed_mps))
    builder.add(session)

    # 8. Activity Message
    activity = ActivityMessage()
    _set_attr_safe(activity, "timestamp", end_ms)
    _set_attr_safe(activity, "total_timer_time", dur_s)
    _set_attr_safe(activity, "num_sessions", 1)
    _set_attr_safe(activity, "type", Activity.MANUAL)
    _set_attr_safe(activity, "event", Event.ACTIVITY)
    _set_attr_safe(activity, "event_type", EventType.STOP)
    builder.add(activity)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    fit_file = builder.build()
    fit_file.to_file(str(output_path))
    return output_path
