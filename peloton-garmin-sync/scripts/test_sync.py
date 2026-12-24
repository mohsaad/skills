#!/usr/bin/env python3
"""Unit & integration tests for peloton-garmin-sync (zero network / external pip deps required)."""

from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import tempfile
import types
import unittest
from enum import Enum
from pathlib import Path
from unittest import mock

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))

import fit_builder
import garmin_client
import peloton_client
import sync_dispatch


def _make_fake_peloton_payload(start_ts: int = 1_760_000_000, duration_s: int = 60):
    raw_workout = {
        "id": "pelo_abc123",
        "status": "COMPLETE",
        "fitness_discipline": "cycling",
        "start_time": start_ts,
        "end_time": start_ts + duration_s,
        "ride": {
            "title": "30 min Power Zone Endurance Ride",
            "fitness_discipline": "cycling",
            "duration": duration_s,
            "instructor": {"name": "Matt Wilpers"},
        },
    }
    offsets = list(range(duration_s))
    # Alternate 180W / 220W so NP > Avg Power
    outputs = [180.0 if i < duration_s // 2 else 220.0 for i in offsets]
    cadences = [85 for _ in offsets]
    resistances = [45.0 for _ in offsets]
    speeds_mph = [20.0 for _ in offsets]
    graph = {
        "duration": duration_s,
        "seconds_since_pedaling_start": offsets,
        "metrics": [
            {"slug": "output", "display_unit": "watts", "average_value": 200.0, "max_value": 220.0, "values": outputs},
            {"slug": "cadence", "display_unit": "rpm", "average_value": 85.0, "max_value": 90.0, "values": cadences},
            {"slug": "resistance", "display_unit": "%", "average_value": 45.0, "max_value": 50.0, "values": resistances},
            {"slug": "speed", "display_unit": "mph", "average_value": 20.0, "max_value": 22.0, "values": speeds_mph},
        ],
        "summaries": [
            {"slug": "total_output", "display_unit": "kj", "value": 12.0},
            {"slug": "distance", "display_unit": "mi", "value": 0.35},
            {"slug": "calories", "display_unit": "kcal", "value": 18.0},
        ],
        "segment_list": [
            {"name": "Warm Up", "start_time_offset": 0, "length": 30},
            {"name": "Cycling", "start_time_offset": 30, "length": 30},
        ],
    }
    return raw_workout, graph


def _install_mock_fit_tool():
    """Install a lightweight in-memory mock of `fit_tool` to validate FIT builder calls."""
    recorded_messages = []

    class DummyMsg:
        def __init__(self):
            self._fields = {}

        def __setattr__(self, name, value):
            if name == "_fields":
                super().__setattr__(name, value)
            else:
                self._fields[name] = value

        def __getattr__(self, name):
            if name in self._fields:
                return self._fields[name]
            return None

        def __hasattr__(self, name):
            return True

    # Ensure hasattr(msg, field) returns True for any FIT field name
    class FitMsg(DummyMsg):
        pass

    class FileIdMessage(FitMsg): pass
    class DeviceInfoMessage(FitMsg): pass
    class EventMessage(FitMsg): pass
    class RecordMessage(FitMsg): pass
    class LapMessage(FitMsg): pass
    class SessionMessage(FitMsg): pass
    class ActivityMessage(FitMsg): pass

    class FileType(Enum):
        ACTIVITY = 4

    class Manufacturer(Enum):
        GARMIN = 1

    class Sport(Enum):
        CYCLING = 2

    class SubSport(Enum):
        INDOOR_CYCLING = 6

    class Event(Enum):
        TIMER = 0
        ACTIVITY = 26

    class EventType(Enum):
        START = 0
        STOP = 1
        STOP_ALL = 4

    class Activity(Enum):
        MANUAL = 0

    class MockFitFile:
        def __init__(self, msgs):
            self.msgs = msgs

        def to_file(self, path):
            Path(path).write_bytes(b".FIT_MOCK:" + str(len(self.msgs)).encode("ascii"))

    class FitFileBuilder:
        def __init__(self, auto_define=True, min_string_size=50):
            self.auto_define = auto_define
            self.msgs = []

        def add(self, msg):
            self.msgs.append(msg)
            recorded_messages.append(msg)

        def build(self):
            return MockFitFile(self.msgs)

    # Register stub modules in sys.modules
    mod_fit = types.ModuleType("fit_tool")
    mod_builder = types.ModuleType("fit_tool.fit_file_builder")
    mod_builder.FitFileBuilder = FitFileBuilder
    mod_prof = types.ModuleType("fit_tool.profile")
    mod_msgs = types.ModuleType("fit_tool.profile.messages")
    mod_ptype = types.ModuleType("fit_tool.profile.profile_type")
    mod_ptype.Activity = Activity
    mod_ptype.Event = Event
    mod_ptype.EventType = EventType
    mod_ptype.FileType = FileType
    mod_ptype.Manufacturer = Manufacturer
    mod_ptype.Sport = Sport
    mod_ptype.SubSport = SubSport

    msg_map = {
        "file_id_message": ("FileIdMessage", FileIdMessage),
        "device_info_message": ("DeviceInfoMessage", DeviceInfoMessage),
        "event_message": ("EventMessage", EventMessage),
        "record_message": ("RecordMessage", RecordMessage),
        "lap_message": ("LapMessage", LapMessage),
        "session_message": ("SessionMessage", SessionMessage),
        "activity_message": ("ActivityMessage", ActivityMessage),
    }
    patch_dict = {
        "fit_tool": mod_fit,
        "fit_tool.fit_file_builder": mod_builder,
        "fit_tool.profile": mod_prof,
        "fit_tool.profile.messages": mod_msgs,
        "fit_tool.profile.profile_type": mod_ptype,
    }
    for mod_name, (cls_name, cls) in msg_map.items():
        m = types.ModuleType(f"fit_tool.profile.messages.{mod_name}")
        setattr(m, cls_name, cls)
        patch_dict[f"fit_tool.profile.messages.{mod_name}"] = m

    return patch_dict, recorded_messages


class TestPelotonClient(unittest.TestCase):
    def test_parse_cycling_workout_units_and_distance_scaling(self):
        raw, graph = _make_fake_peloton_payload(start_ts=1_760_000_000, duration_s=60)
        w = peloton_client.parse_peloton_cycling_workout(raw, graph)
        self.assertEqual(w.workout_id, "pelo_abc123")
        self.assertEqual(w.display_title, "Peloton: 30 min Power Zone Endurance Ride — Matt Wilpers")
        self.assertEqual(len(w.records), 60)
        self.assertAlmostEqual(w.total_distance_m, 0.35 * peloton_client.MI_TO_METERS, places=1)
        # Final record cumulative distance should match summary distance
        self.assertAlmostEqual(w.records[-1].distance_m, w.total_distance_m, places=1)
        self.assertAlmostEqual(w.records[0].speed_mps, 20.0 * peloton_client.MPH_TO_MPS, places=3)
        self.assertEqual(w.total_calories, 18)
        self.assertEqual(len(w.segments), 2)

    def test_jwt_exp_and_secret_file_permissions(self):
        with tempfile.TemporaryDirectory() as td:
            tok_path = Path(td) / "peloton_tokens.json"
            payload = base64.urlsafe_b64encode(json.dumps({"exp": 2_000_000_000}).encode()).decode().rstrip("=")
            fake_jwt = f"hdr.{payload}.sig"
            pc = peloton_client.PelotonClient(tok_path)
            saved = pc.save_manual_tokens(fake_jwt, refresh_token="ref123", user_id="u_99")
            self.assertEqual(saved["expires_at"], 2_000_000_000)
            self.assertEqual(saved["user_id"], "u_99")
            mode = os.stat(tok_path).st_mode & 0o777
            self.assertEqual(mode, 0o600)


class TestGarminClient(unittest.TestCase):
    def test_match_watch_activity_ignores_power_and_picks_best_overlap(self):
        # 2025-10-09 08:53:20 UTC == 1760000000
        p_start = 1_760_000_000
        p_end = p_start + 1800
        activities = [
            # Already has power (e.g. previously uploaded Peloton FIT) -> MUST ignore
            {
                "activityId": 1001,
                "activityName": "Peloton: Ride",
                "activityType": {"typeKey": "indoor_cycling"},
                "startTimeGMT": "2025-10-09 08:53:20",
                "duration": 1800.0,
                "averageHR": 152.0,
                "avgPower": 205.0,
            },
            # Real Garmin watch stub (started 15s early, HR only, no power)
            {
                "activityId": 2002,
                "activityName": "Indoor Cycling",
                "activityType": {"typeKey": "indoor_cycling"},
                "startTimeGMT": "2025-10-09 08:53:05",
                "duration": 1830.0,
                "averageHR": 152.0,
                "avgPower": None,
            },
            # Unrelated walk earlier in the day
            {
                "activityId": 3003,
                "activityName": "Walking",
                "activityType": {"typeKey": "walking"},
                "startTimeGMT": "2025-10-09 06:00:00",
                "duration": 1800.0,
                "averageHR": 102.0,
            },
        ]
        m = garmin_client.match_garmin_watch_activity(activities, p_start, p_end)
        self.assertIsNotNone(m)
        self.assertEqual(m.activity_id, 2002)
        self.assertGreater(m.overlap_ratio, 0.99)

    def test_extract_hr_series_from_details_dynamic_columns(self):
        details = {
            "metricDescriptors": [
                {"metricsIndex": 0, "key": "directCadence"},
                {"metricsIndex": 1, "key": "directHeartRate"},
                {"metricsIndex": 2, "key": "directTimestamp"},
            ],
            "activityDetailMetrics": [
                {"metrics": [85, 140, 1_760_000_000_000]},
                {"metrics": [86, None, 1_760_000_001_000]},
                {"metrics": [87, 144, 1_760_000_002_000]},
                {"metrics": [88, 0, 1_760_000_003_000]},  # invalid 0 bpm skipped
            ],
        }
        series = garmin_client.extract_hr_series_from_details(details)
        self.assertEqual(series, [(1_760_000_000.0, 140), (1_760_000_002.0, 144)])


class TestFitBuilder(unittest.TestCase):
    def test_merge_interpolation_dropout_and_np(self):
        start = 1_760_000_000
        raw, graph = _make_fake_peloton_payload(start_ts=start, duration_s=60)
        w = peloton_client.parse_peloton_cycling_workout(raw, graph)

        # Provide HR for 0..30s (with a 2s gap at t=10 to test interpolation),
        # and drop out completely after t=30s (leave >10s dropout as None)
        hr_series = [(float(start + i), 130 + i) for i in range(31) if i != 10]
        summary = fit_builder.merge_peloton_and_garmin_hr(w, hr_series)

        # t=10 interpolated between t=9 (139) and t=11 (141) -> 140
        self.assertEqual(summary.records[10].heart_rate_bpm, 140)
        # t=35 is within 5s of t=30 (nearest edge), t=50 is >10s dropout -> None
        self.assertIsNotNone(summary.records[35].heart_rate_bpm)
        self.assertIsNone(summary.records[50].heart_rate_bpm)
        self.assertEqual(summary.avg_power_watts, 200)
        # Half at 180W, half at 220W -> NP should be > 200W
        self.assertIsNotNone(summary.normalized_power_watts)
        self.assertGreaterEqual(summary.normalized_power_watts, 200)
        self.assertEqual(summary.total_work_j, 12000)

    def test_write_garmin_cycling_fit_messages(self):
        start = 1_760_000_000
        raw, graph = _make_fake_peloton_payload(start_ts=start, duration_s=40)
        w = peloton_client.parse_peloton_cycling_workout(raw, graph)
        hr_series = [(float(start + i), 150) for i in range(40)]
        summary = fit_builder.merge_peloton_and_garmin_hr(w, hr_series)

        patch_dict, recorded = _install_mock_fit_tool()
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(sys.modules, patch_dict):
            out = Path(td) / "ride.fit"
            fit_builder.write_garmin_cycling_fit(summary, out, garmin_product_id=3843)
            self.assertTrue(out.is_file())

        # FileId + DeviceInfo + Start + 40 Records + Stop + Lap + Session + Activity = 47 messages
        self.assertEqual(len(recorded), 47)
        file_id = recorded[0]
        self.assertEqual(file_id.manufacturer, 1)  # Manufacturer.GARMIN
        self.assertEqual(file_id.product, 3843)    # Edge 1040
        session = recorded[-2]
        self.assertEqual(session.avg_power, 200)
        self.assertEqual(session.avg_heart_rate, 150)
        self.assertEqual(session.total_work, 12000)
        self.assertEqual(session.sport.value, 2)       # Sport.CYCLING
        self.assertEqual(session.sub_sport.value, 6)   # SubSport.INDOOR_CYCLING


class TestSyncDispatchLifecycle(unittest.TestCase):
    def test_wait_then_sync_then_dedup_and_stub_delete(self):
        start = 1_760_000_000
        raw, graph = _make_fake_peloton_payload(start_ts=start, duration_s=60)
        parsed_w = peloton_client.parse_peloton_cycling_workout(raw, graph)
        hr_series = [(float(start + i), 145 + (i % 10)) for i in range(60)]

        watch_activity = {
            "activityId": 555001,
            "activityName": "Indoor Cycling",
            "activityType": {"typeKey": "indoor_cycling"},
            "startTimeGMT": "2025-10-09 08:53:20",
            "duration": 62.0,
            "averageHR": 149.0,
            "avgPower": None,
        }

        patch_dict, _ = _install_mock_fit_tool()
        sent_messages = []

        with tempfile.TemporaryDirectory() as td, mock.patch.dict(sys.modules, patch_dict):
            state_dir = Path(td)
            args = argparse.Namespace(
                state_dir=state_dir,
                target="discord:123456",
                hermes_bin="/usr/bin/hermes",
                lookback_hours=48.0,
                max_wait_hours=12.0,
                min_hr_coverage=20.0,
                limit=15,
                delete_garmin_stub=True,
                force_workout="",
                dry_run=False,
                verbose=False,
            )

            mock_pelo = mock.MagicMock()
            mock_pelo.get_recent_cycling_workouts.return_value = [raw]
            mock_pelo.fetch_cycling_workout.return_value = parsed_w

            mock_garm = mock.MagicMock()
            # Tick 1: watch has NOT synced yet
            mock_garm.get_recent_activities.return_value = []
            mock_garm.fetch_activity_hr_series.return_value = hr_series
            mock_garm.upload_fit_and_resolve_id.return_value = (999001, {"ok": True})

            with (
                mock.patch.object(sync_dispatch, "PelotonClient", return_value=mock_pelo),
                mock.patch.object(sync_dispatch, "GarminClient", return_value=mock_garm),
                mock.patch.object(
                    sync_dispatch,
                    "send_discord_message",
                    side_effect=lambda _b, _t, m: sent_messages.append(m),
                ),
            ):
                # Tick 1: waits silently for Garmin watch HR
                s1 = sync_dispatch.run_sync(args)
                self.assertEqual(s1["waiting_for_garmin_hr"], 1)
                self.assertEqual(s1["synced"], 0)
                self.assertEqual(len(sent_messages), 0)

                # Tick 2: watch activity arrives -> merges, uploads, renames, deletes stub, notifies Discord
                mock_garm.get_recent_activities.return_value = [watch_activity]
                s2 = sync_dispatch.run_sync(args)
                self.assertEqual(s2["synced"], 1)
                self.assertEqual(len(sent_messages), 1)
                self.assertIn("Synced Peloton → Garmin → TP", sent_messages[0])
                self.assertIn("replaced watch stub `#555001`", sent_messages[0])
                mock_garm.set_activity_name.assert_called_once_with(
                    999001, "Peloton: 30 min Power Zone Endurance Ride — Matt Wilpers"
                )
                mock_garm.delete_activity.assert_called_once_with(555001)

                # Tick 3: already synced -> skipped cleanly, zero extra uploads or Discord spam
                s3 = sync_dispatch.run_sync(args)
                self.assertEqual(s3["skipped_already_done"], 1)
                self.assertEqual(s3["synced"], 0)
                self.assertEqual(len(sent_messages), 1)

    def test_auth_alert_rate_limited(self):
        with tempfile.TemporaryDirectory() as td:
            conn = sync_dispatch.init_db(Path(td) / "synced.db")
            self.assertTrue(sync_dispatch.should_send_rate_limited_alert(conn, "garmin_auth"))
            self.assertFalse(sync_dispatch.should_send_rate_limited_alert(conn, "garmin_auth"))
            conn.close()


if __name__ == "__main__":
    unittest.main()
