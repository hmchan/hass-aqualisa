"""Unit tests for Aqualisa v2 cloud usage synchronisation logic."""

from __future__ import annotations

from datetime import datetime, timezone
import importlib.util
from pathlib import Path
import sys
import types
import unittest

# Load usage_stats and const cleanly without requiring full Home Assistant runtime.
ROOT = Path(__file__).resolve().parents[1]
PKG_DIR = ROOT / "custom_components" / "aqualisa"

pkg = types.ModuleType("custom_components.aqualisa")
pkg.__path__ = [str(PKG_DIR)]
sys.modules.setdefault("custom_components", types.ModuleType("custom_components"))
sys.modules["custom_components.aqualisa"] = pkg

for mod_name in ("const", "usage_stats"):
    spec = importlib.util.spec_from_file_location(
        f"custom_components.aqualisa.{mod_name}", PKG_DIR / f"{mod_name}.py"
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules[f"custom_components.aqualisa.{mod_name}"] = mod
    spec.loader.exec_module(mod)

usage_stats = sys.modules["custom_components.aqualisa.usage_stats"]


class TestUsageStats(unittest.TestCase):
    """Tests for bucket parsing, anchor selection, and cumulative series math."""

    def test_statistic_ids_single_vs_multi_shower(self) -> None:
        single = usage_stats.statistic_ids_for_shower(4815, 1)
        self.assertEqual(single["water_usage"], "aqualisa:water_usage")
        self.assertEqual(single["shower_duration"], "aqualisa:shower_duration")
        self.assertEqual(single["shower_count"], "aqualisa:shower_count")

        multi = usage_stats.statistic_ids_for_shower(4815, 2)
        self.assertEqual(multi["water_usage"], "aqualisa:shower_4815_water_usage")
        self.assertEqual(multi["shower_duration"], "aqualisa:shower_4815_shower_duration")
        self.assertEqual(multi["shower_count"], "aqualisa:shower_4815_shower_count")

    def test_parse_filters_empty_and_deduplicates_sorted(self) -> None:
        raw = [
            {"startDate": "2026-12-20T14:00:00+00:00", "totalVolume": 11.8667, "totalDuration": 78.0, "numberUses": 1.0},
            {"startDate": "2026-12-20T13:00:00+00:00", "totalVolume": 0.0, "totalDuration": 0.0, "numberUses": 0.0},
            {"startDate": "2026-12-20T12:00:00+00:00", "totalVolume": 22.5, "totalDuration": 145.0, "numberUses": 2.0},
            # Duplicate 14:00 with updated total after a second shower in same hour
            {"startDate": "2026-12-20T14:00:00Z", "totalVolume": 25.0, "totalDuration": 150.0, "numberUses": 2.0},
        ]
        buckets = usage_stats.parse_usage_intervals(raw)
        self.assertEqual(len(buckets), 2)
        self.assertEqual(buckets[0].start, datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc))
        self.assertEqual(buckets[0].volume_litres, 22.5)
        self.assertEqual(buckets[0].duration_minutes, 2.417)
        self.assertEqual(buckets[1].start, datetime(2026, 12, 20, 14, 0, tzinfo=timezone.utc))
        self.assertEqual(buckets[1].volume_litres, 25.0)
        self.assertEqual(buckets[1].uses, 2.0)

    def test_initial_backfill_adds_zero_anchor(self) -> None:
        buckets = usage_stats.parse_usage_intervals([
            {"startDate": "2026-12-20T12:00:00+00:00", "totalVolume": 22.5, "totalDuration": 120.0, "numberUses": 1.0},
            {"startDate": "2026-12-20T14:00:00+00:00", "totalVolume": 10.0, "totalDuration": 60.0, "numberUses": 1.0},
        ])
        series = usage_stats.build_cumulative_series(buckets, None, 0.0, lambda b: b.volume_litres)
        self.assertEqual(len(series), 3)
        self.assertEqual(series[0], {
            "start": datetime(2026, 12, 20, 11, 0, tzinfo=timezone.utc),
            "state": 0.0,
            "sum": 0.0,
        })
        self.assertEqual(series[1]["sum"], 22.5)
        self.assertEqual(series[2]["sum"], 32.5)

    def test_incremental_sync_continues_without_double_counting_and_updates_same_hour(self) -> None:
        # Matches the last 2 imported rows from Ben's real backfill (12:00 and 14:00 UTC)
        t12 = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc).timestamp()
        t14 = datetime(2026, 12, 20, 14, 0, tzinfo=timezone.utc).timestamp()

        # Pass newest-first (as HA's get_last_statistics returns) — anchor must pick t12!
        anchor_start, anchor_sum = usage_stats.select_anchor([
            {"start": t14, "sum": 51461.98},
            {"start": t12, "sum": 51450.113},
        ])
        self.assertEqual(anchor_start, datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc))
        self.assertAlmostEqual(anchor_sum, 51450.113, places=3)

        # Case A: No second shower in 14:00; new shower at 16:00 (30.0 L)
        buckets_a = usage_stats.parse_usage_intervals([
            {"startDate": "2026-12-20T14:00:00+00:00", "totalVolume": 11.867, "totalDuration": 78.0, "numberUses": 1.0},
            {"startDate": "2026-12-20T16:00:00+00:00", "totalVolume": 30.0, "totalDuration": 180.0, "numberUses": 1.0},
        ])
        rows_a = usage_stats.build_cumulative_series(buckets_a, anchor_start, anchor_sum, lambda b: b.volume_litres)
        self.assertEqual(len(rows_a), 2)
        self.assertAlmostEqual(rows_a[0]["sum"], 51461.98, places=3)  # exact match, zero drift!
        self.assertAlmostEqual(rows_a[1]["sum"], 51491.98, places=3)

        # Case B: Second shower happened in 14:00, bringing 14:00 from 11.867 L to 25.0 L
        buckets_b = usage_stats.parse_usage_intervals([
            {"startDate": "2026-12-20T14:00:00+00:00", "totalVolume": 25.0, "totalDuration": 150.0, "numberUses": 2.0},
        ])
        rows_b = usage_stats.build_cumulative_series(buckets_b, anchor_start, anchor_sum, lambda b: b.volume_litres)
        self.assertEqual(len(rows_b), 1)
        self.assertAlmostEqual(rows_b[0]["sum"], 51475.113, places=3)  # cleanly overwrites 14:00!

    def test_fractional_uses_detection(self) -> None:
        self.assertTrue(usage_stats.has_fractional_uses([{"numberUses": 2.043751}]))
        self.assertFalse(usage_stats.has_fractional_uses([{"numberUses": 2.0}, {"numberUses": 0.0}]))

    def test_chunk_windows_splits_long_gap(self) -> None:
        start = datetime(2026, 10, 1, 0, 0, tzinfo=timezone.utc)
        end = datetime(2026, 12, 20, 15, 0, tzinfo=timezone.utc)
        chunks = usage_stats.iter_chunk_windows(start, end, max_days=31)
        self.assertEqual(len(chunks), 3)
        self.assertEqual(chunks[0][0], start)
        self.assertEqual(chunks[-1][1], end)

    def test_iter_month_windows_order_and_bounds(self) -> None:
        now = datetime(2026, 12, 20, 15, 30, 0, tzinfo=timezone.utc)
        windows = usage_stats.iter_month_windows(now, 3)
        self.assertEqual(len(windows), 3)
        self.assertEqual(windows[0], (datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc), now))
        self.assertEqual(windows[1][0], datetime(2026, 11, 1, 0, 0, tzinfo=timezone.utc))
        self.assertEqual(windows[1][1].month, 11)
        self.assertEqual(windows[1][1].day, 30)
        self.assertEqual(windows[2][0], datetime(2026, 10, 1, 0, 0, tzinfo=timezone.utc))
        self.assertEqual(windows[2][1].month, 10)
        self.assertEqual(windows[2][1].day, 31)

    def test_sync_end_to_end_with_mock_recorder(self) -> None:
        import asyncio

        added_calls: list[tuple[dict, list]] = []

        # Minimal fake homeassistant recorder modules
        ha_mod = types.ModuleType("homeassistant")
        ha_comp = types.ModuleType("homeassistant.components")
        ha_rec = types.ModuleType("homeassistant.components.recorder")
        ha_rec_models = types.ModuleType("homeassistant.components.recorder.models")
        ha_rec_stats = types.ModuleType("homeassistant.components.recorder.statistics")
        ha_const = types.ModuleType("homeassistant.const")
        ha_util = types.ModuleType("homeassistant.util")
        ha_dt = types.ModuleType("homeassistant.util.dt")
        ha_uc = types.ModuleType("homeassistant.util.unit_conversion")

        class FakeRecorder:
            async def async_add_executor_job(self, func, *args):
                return func(*args)

        class FakeStatisticMeanType:
            NONE = 0

        ha_rec.get_instance = lambda hass: FakeRecorder()
        ha_rec_models.StatisticData = lambda **kw: kw
        ha_rec_models.StatisticMetaData = lambda **kw: kw
        ha_rec_models.StatisticMeanType = FakeStatisticMeanType
        ha_const.UnitOfTime = types.SimpleNamespace(MINUTES="min")
        ha_const.UnitOfVolume = types.SimpleNamespace(LITERS="L")
        ha_dt.now = lambda: datetime(2026, 12, 20, 16, 0, tzinfo=timezone.utc)
        ha_uc.VolumeConverter = types.SimpleNamespace(UNIT_CLASS="volume")
        ha_uc.DurationConverter = types.SimpleNamespace(UNIT_CLASS="duration")

        t12 = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc).timestamp()
        t14 = datetime(2026, 12, 20, 14, 0, tzinfo=timezone.utc).timestamp()

        def fake_get_last(hass, num, stat_id, convert, types_set):
            if stat_id == "aqualisa:water_usage":
                return {stat_id: [{"start": t14, "sum": 51461.98}, {"start": t12, "sum": 51450.113}]}
            if stat_id == "aqualisa:shower_duration":
                return {stat_id: [{"start": t14, "sum": 4783.258}, {"start": t12, "sum": 4781.958}]}
            if stat_id == "aqualisa:shower_count":
                return {stat_id: [{"start": t14, "sum": 1055.705}, {"start": t12, "sum": 1054.705}]}
            return {}

        def fake_add_ext(hass, metadata, stats):
            added_calls.append((metadata, stats))

        ha_rec_stats.get_last_statistics = fake_get_last
        ha_rec_stats.async_add_external_statistics = fake_add_ext

        fake_modules = {
            "homeassistant": ha_mod,
            "homeassistant.components": ha_comp,
            "homeassistant.components.recorder": ha_rec,
            "homeassistant.components.recorder.models": ha_rec_models,
            "homeassistant.components.recorder.statistics": ha_rec_stats,
            "homeassistant.const": ha_const,
            "homeassistant.util": ha_util,
            "homeassistant.util.dt": ha_dt,
            "homeassistant.util.unit_conversion": ha_uc,
        }

        class FakeApi:
            async def get_usage(self, shower_id, period_type, start_time, end_time):
                if period_type == "Individual":
                    return {
                        "intervals": [
                            {"startDate": "2026-12-20T14:00:00+00:00", "totalVolume": 11.867, "totalDuration": 78.0, "numberUses": 1.0},
                            {"startDate": "2026-12-20T15:00:00+00:00", "totalVolume": 45.0, "totalDuration": 300.0, "numberUses": 1.0},
                        ]
                    }
                return {
                    "aggregates": {
                        "totalVolume": 82.43,
                        "totalDuration": 539.0,
                        "numberUses": 5.0,
                        "averageTemperature": 38.5,
                    }
                }

        fake_hass = types.SimpleNamespace(data={"recorder": True})
        saved = {k: sys.modules.get(k) for k in fake_modules}
        try:
            sys.modules.update(fake_modules)
            summary = asyncio.run(
                usage_stats.async_sync_shower_usage(fake_hass, FakeApi(), 4815, "Aqualisa Shower", 1)
            )
        finally:
            for k, old in saved.items():
                if old is None:
                    sys.modules.pop(k, None)
                else:
                    sys.modules[k] = old

        self.assertEqual(summary, {
            "water_litres": 82.43,
            "duration_minutes": 8.98,
            "showers": 5,
            "avg_temp_c": 38.5,
        })
        self.assertEqual(len(added_calls), 3)
        water_meta, water_rows = added_calls[0]
        self.assertEqual(water_meta["statistic_id"], "aqualisa:water_usage")
        self.assertEqual(len(water_rows), 2)
        self.assertAlmostEqual(water_rows[0]["sum"], 51461.98, places=3)
        self.assertAlmostEqual(water_rows[1]["sum"], 51506.98, places=3)


if __name__ == "__main__":
    unittest.main()
