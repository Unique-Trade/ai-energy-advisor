import sys
import asyncio
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

ROOT = __import__("pathlib").Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from custom_components.aea_passiv.deep_analysis import (
    BASE_STATISTICS,
    DAILY_ANALYSIS_HOUR,
    DeepAnalysisRuntime,
    HOUSE_PROFILE_STATISTICS,
    historical_summary,
    hsem_summary,
    _state_summary,
)
import custom_components.aea_passiv.deep_analysis as deep_module
from custom_components.aea_passiv.openai_client import OpenAIRequestError

ZONE = ZoneInfo("Europe/Copenhagen")
UTC = timezone.utc


class DeepAnalysisTests(unittest.TestCase):
    def test_non_json_state_attributes_are_omitted_without_blocking_snapshot(self):
        now = datetime(2026, 12, 29, 21, 0, tzinfo=UTC)
        state = SimpleNamespace(state="ok", last_reported=now,
                                attributes={"data_quality": {"valid": True, "bad": object()}})
        self.assertEqual(_state_summary(lambda _entity: state, "sensor.test", now),
                         {"state": "ok", "age_seconds": 0})

    def test_daily_run_is_registered_at_local_seven(self):
        async def run():
            original = deep_module.async_track_time_change
            captured = []
            deep_module.async_track_time_change = lambda *args, **kwargs: captured.append(kwargs) or (lambda: None)
            self.addCleanup(setattr, deep_module, "async_track_time_change", original)

            class Services:
                def __init__(self):
                    self.registered = set()
                def async_register(self, domain, name, handler):
                    self.registered.add((domain, name))
                def has_service(self, domain, name):
                    return (domain, name) in self.registered
                def async_remove(self, domain, name):
                    self.registered.discard((domain, name))

            hass = SimpleNamespace(services=Services(), config=SimpleNamespace(time_zone="Europe/Copenhagen"))
            entry = SimpleNamespace(options={}, data={})
            runtime = DeepAnalysisRuntime(hass, entry)
            await runtime.async_start()
            self.assertEqual(DAILY_ANALYSIS_HOUR, 7)
            self.assertEqual(captured, [{"hour": 7, "minute": 0, "second": 0}])
            self.assertIn(("aea_passiv", "generate_deep_analysis"), hass.services.registered)
            await runtime.async_stop()
            self.assertFalse(hass.services.registered)
        asyncio.run(run())

    def test_incomplete_recorder_bins_remain_partial(self):
        now = datetime(2026, 12, 29, 21, 20, tzinfo=UTC)
        hour_end = now.replace(minute=0)
        hour_start = hour_end - timedelta(hours=24)
        hourly = {entity_id: [] for ids in BASE_STATISTICS.values() for entity_id in ids}
        hourly.update({entity_id: [] for entity_id in HOUSE_PROFILE_STATISTICS})
        for index in range(24):
            stamp = (hour_start + timedelta(hours=index)).isoformat()
            hourly[BASE_STATISTICS["grid_import"][0]].append({"start": stamp, "change": 1.0})
            if index < 23:
                hourly[BASE_STATISTICS["grid_export"][0]].append({"start": stamp, "change": 0.1})
        summary = historical_summary(hourly, {}, now, ZONE)
        self.assertEqual(summary["last_24h"]["metrics"]["grid_import"]["status"], "complete")
        self.assertEqual(summary["last_24h"]["metrics"]["grid_import"]["observed_kwh"], 24.0)
        self.assertEqual(summary["last_24h"]["metrics"]["grid_export"]["status"], "partial")
        self.assertEqual(summary["last_24h"]["metrics"]["solar_dc"]["observed_kwh"], None)
        self.assertEqual(summary["last_30d"]["metrics"]["house_consumption"]["status"], "unavailable")

    def test_two_inverter_dc_sources_have_correct_daily_coverage(self):
        now = datetime(2026, 12, 29, 22, 0, tzinfo=ZONE)
        daily = {entity_id: [] for ids in BASE_STATISTICS.values() for entity_id in ids}
        for day_offset in range(6, 29):
            stamp = datetime(2026, 12, day_offset, 0, 0, tzinfo=ZONE).astimezone(UTC).isoformat()
            for entity_id in BASE_STATISTICS["solar_dc"]:
                daily[entity_id].append({"start": stamp, "change": 1.0})
        summary = historical_summary({}, daily, now, ZONE)
        solar_7d = summary["last_7d"]["metrics"]["solar_dc"]
        solar_30d = summary["last_30d"]["metrics"]["solar_dc"]
        self.assertEqual(solar_7d["status"], "complete")
        self.assertEqual(solar_7d["coverage"]["observed_bins"], 14)
        self.assertEqual(solar_7d["coverage"]["expected_bins"], 14)
        self.assertEqual(solar_30d["status"], "partial")
        self.assertEqual(solar_30d["coverage"]["observed_bins"], 46)
        self.assertEqual(solar_30d["coverage"]["expected_bins"], 60)

    def test_hsem_plan_summarizes_available_future_slots_and_only_supported_costs(self):
        now = datetime(2026, 12, 29, 21, 0, tzinfo=UTC)
        slots = []
        for index in range(8):
            start = now + timedelta(minutes=15 * index)
            slots.append({
                "start": start.isoformat(), "end": (start + timedelta(minutes=15)).isoformat(),
                "recommendation": "batteries_charge_grid" if index < 4 else "batteries_wait_mode",
                "avg_house_consumption_kwh": 0.2, "solcast_pv_estimate_kwh": 0.1,
                "grid_import_kwh": 0.25, "grid_export_kwh": 0.0,
                "batteries_charged_kwh": 0.1, "batteries_discharged_kwh": 0.05,
                "ev_total_planned_load_kwh": 0.0, "estimated_battery_soc_pct": 50 + index,
                "import_price": 0.8, "export_price": 0.2,
            })
        diagnostic = {
            "hsem_version": "7.2.0", "dump_timestamp": now.isoformat(),
            "planner_input": {"now_iso": now.isoformat(), "interval_length_hours": 48,
                              "battery_cycle_cost_per_kwh": 0.115},
            "planner_output": {"slots": slots, "data_quality": {"is_complete": True},
                               "missing_inputs": [], "warnings": [],
                               "explanation": {"summary": "Oplader i lave prisperioder."}},
        }
        result = hsem_summary(diagnostic, now, ZONE)
        self.assertEqual(result["future_interval_count"], 8)
        self.assertEqual(result["future_coverage_hours"], 2.0)
        self.assertEqual(result["planned_import_cost_kr_estimate"], 1.6)
        self.assertEqual(result["battery_throughput_kwh"], 1.2)
        self.assertEqual(result["battery_cycle_cost_kr_estimate"], 0.14)
        self.assertIsNone(result["sale_revenue_estimate"])

    def test_missing_hsem_does_not_create_plan_or_cost(self):
        result = hsem_summary(None, datetime(2026, 12, 29, 21, 0, tzinfo=UTC), ZONE)
        self.assertEqual(result["status"], "unavailable")
        self.assertNotIn("planned_import_cost_kr_estimate", result)

    def test_api_error_keeps_latest_deep_analysis(self):
        async def run():
            original = deep_module.request_analysis
            async def fail(*args, **kwargs):
                raise OpenAIRequestError("api_server_error")
            deep_module.request_analysis = fail
            self.addCleanup(setattr, deep_module, "request_analysis", original)

            class Store:
                async def async_save(self, value):
                    self.saved = value

            hass = SimpleNamespace(services=SimpleNamespace(), config=SimpleNamespace(time_zone="Europe/Copenhagen"))
            entry = SimpleNamespace(options={"api_key": "synthetic-test"}, data={})
            runtime = DeepAnalysisRuntime(hass, entry)
            runtime.store = Store()
            runtime.last_success = {"analysis": "Seneste gyldige analyse", "generated_at": "2026-12-29T06:00:00+00:00"}
            runtime._snapshot = lambda now: asyncio.sleep(0, result={"snapshot": "synthetic"})
            await runtime.async_generate("manual")
            self.assertEqual(runtime.last_success["analysis"], "Seneste gyldige analyse")
            self.assertEqual(runtime.status, "api_server_error")
            self.assertIn("Seneste analyse", runtime.last_error)
        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
