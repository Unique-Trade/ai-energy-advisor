import asyncio
from datetime import datetime, timedelta, timezone
import json
import sys
import types
import unittest
from types import SimpleNamespace
from zoneinfo import ZoneInfo

ROOT = __import__("pathlib").Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def install_home_assistant_stubs():
    core = types.ModuleType("homeassistant.core")
    class SupportsResponse:
        ONLY = "only"
    core.SupportsResponse = SupportsResponse
    core.callback = lambda fn: fn

    helpers = types.ModuleType("homeassistant.helpers")
    client = types.ModuleType("homeassistant.helpers.aiohttp_client")
    client.async_get_clientsession = lambda hass: object()
    events = types.ModuleType("homeassistant.helpers.event")
    events.async_track_time_change = lambda *args, **kwargs: (lambda: None)
    storage = types.ModuleType("homeassistant.helpers.storage")
    class Store:
        def __init__(self, *args, **kwargs):
            pass
        async def async_load(self):
            return {}
        async def async_save(self, value):
            self.saved = value
    storage.Store = Store
    dispatcher = types.ModuleType("homeassistant.helpers.dispatcher")
    dispatcher.async_dispatcher_send = lambda *args, **kwargs: None

    homeassistant = types.ModuleType("homeassistant")
    homeassistant.__path__ = []
    helpers.__path__ = []
    sys.modules.update({
        "homeassistant": homeassistant,
        "homeassistant.core": core,
        "homeassistant.helpers": helpers,
        "homeassistant.helpers.aiohttp_client": client,
        "homeassistant.helpers.event": events,
        "homeassistant.helpers.storage": storage,
        "homeassistant.helpers.dispatcher": dispatcher,
    })


install_home_assistant_stubs()

from custom_components.aea_passiv.advisor import (
    build_analysis_input, build_fallback_analysis_input, cheapest_charge_examples,
    heatmap_hourly_prices,
)
from custom_components.aea_passiv.openai_client import OpenAIRequestError, request_analysis
from custom_components.aea_passiv.advisor_runtime import (
    AdvisorRuntime, BRIEFING_HOURS, briefing_text, compact_briefing_input,
)
import custom_components.aea_passiv.advisor_runtime as runtime_module

UTC = timezone.utc
NOW = datetime(2026, 12, 28, 20, 0, tzinfo=UTC)


def diagnostic():
    slots = []
    for index in range(96):
        start = NOW + timedelta(minutes=15 * index)
        slots.append({
            "start": start.isoformat(),
            "end": (start + timedelta(minutes=15)).isoformat(),
            "recommendation": "batteries_charge_grid" if index == 4 else "batteries_wait_mode",
            "avg_house_consumption_kwh": 0.2,
            "solcast_pv_estimate_kwh": 0.1 if index > 35 else 0,
            "grid_import_kwh": 0.12,
            "grid_export_kwh": 0,
            "batteries_charged_kwh": 0.2 if index == 4 else 0,
            "batteries_discharged_kwh": 0,
            "estimated_battery_soc_pct": 60,
            "import_price": 0.8 if index < 24 else 1.2,
            "ev_total_planned_load_kwh": 0,
        })
    return {
        "hsem_version": "7.2.0",
        "dump_timestamp": NOW.isoformat(),
        "planner_input": {
            "now_iso": NOW.isoformat(),
            "price_published_until": (NOW + timedelta(hours=24)).isoformat(),
        },
        "planner_output": {
            "slots": slots,
            "charge_windows": [{
                "start": (NOW + timedelta(hours=1)).isoformat(),
                "end": (NOW + timedelta(hours=2)).isoformat(),
                "recommendation": "batteries_charge_grid",
                "total_energy_kwh": 2.0,
                "avg_import_price": 0.8,
            }],
            "discharge_windows": [],
            "data_quality": {"is_complete": True, "tomorrow_price_missing_hours": []},
            "missing_inputs": [],
            "warnings": [],
            "explanation": {
                "summary": "HSEM flytter opladningen til timer med lavere priser.",
                "selected_strategy": "charge_grid_discharge_peak",
                "estimated_total_cost": 12.5,
                "battery_soc_at_end_pct": 58,
            },
        },
    }


class FakeResponse:
    def __init__(self, status, payload):
        self.status = status
        self.payload = payload
    async def __aenter__(self):
        return self
    async def __aexit__(self, *args):
        return False
    async def json(self, content_type=None):
        return self.payload


class FakeSession:
    def __init__(self, status=200, payload=None):
        self.status = status
        self.payload = payload or {
            "id": "resp-test",
            "model": "gpt-6.2-sol",
            "status": "completed",
            "output": [{"type": "message", "content": [{
                "type": "output_text",
                "text": "Solprognosen stiger i morgen. HSEM gemmer strøm til de dyre timer.",
            }]}],
            "usage": {"input_tokens": 800, "output_tokens": 60},
        }
        self.aea_timeout = object()
        self.calls = []
    def post(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return FakeResponse(self.status, self.payload)


class BriefingTests(unittest.TestCase):
    def test_five_daily_slots_remain_at_local_hours(self):
        self.assertEqual(BRIEFING_HOURS, (6, 10, 14, 18, 22))

    def test_snapshot_contains_plan_and_drops_internal_fact_ids_and_cost_sum(self):
        analysis = build_analysis_input(diagnostic(), lambda entity_id: None, now=NOW,
                                        timezone_name="Europe/Copenhagen")
        compact = compact_briefing_input(analysis, {"status": "local", "days": {}})
        plan = compact["hsem_plan_next_24h"]
        self.assertEqual(len(plan["intervals"]), 96)
        self.assertIn("charge_windows", plan)
        self.assertNotIn("estimated_total_cost_dkk", plan)
        self.assertNotIn("facts", compact)
        self.assertNotIn("fact_ids", str(compact))
        self.assertIn("heatmap_hourly_prices", compact)
        self.assertIn("charge_price_examples", compact)
        self.assertLess(len(json.dumps(compact, ensure_ascii=False).encode()), 48 * 1024)

    def test_missing_hsem_uses_other_current_data(self):
        analysis = build_fallback_analysis_input(lambda entity_id: None, now=NOW,
                                                 timezone_name="Europe/Copenhagen")
        self.assertEqual(analysis["hsem_plan"]["quality"], "unavailable")
        self.assertEqual(analysis["quality"]["overall"], "partial")
        self.assertIn("hsem_plan_unavailable", analysis["quality"]["issues"])

    def test_heatmap_prices_and_charge_windows_use_only_complete_future_hours(self):
        zone = ZoneInfo("Europe/Copenhagen")
        now = datetime(2026, 12, 28, 20, 45, tzinfo=UTC)
        local_start = datetime(2026, 12, 28, 22, 0, tzinfo=zone)
        rows = []
        cursor = local_start
        while cursor < datetime(2026, 12, 30, 4, 0, tzinfo=zone):
            hour_price = {
                (2026, 12, 28, 22): 0.10,
                (2026, 12, 28, 23): 0.20,
                (2026, 12, 29, 0): 0.30,
                (2026, 12, 29, 1): 0.40,
            }.get((cursor.year, cursor.month, cursor.day, cursor.hour), 0.80)
            if not (cursor.day == 28 and cursor.hour == 23 and cursor.minute == 45):
                rows.append({"start": cursor.isoformat(), "price": hour_price})
            cursor += timedelta(minutes=15)

        states = {
            "sensor.open_spot_forecast_dk2_price_forecast_ml": SimpleNamespace(
                state="unknown", attributes={}),
            "sensor.stromligning_current_price_vat": SimpleNamespace(
                state="2.0", attributes={"prices": rows}),
            "binary_sensor.stromligning_tomorrow_available_vat": SimpleNamespace(
                state="off", attributes={}),
        }
        hourly = heatmap_hourly_prices(states.get, now, "Europe/Copenhagen")
        today = hourly["days"][0]
        today_hours = {row["hour"]: row for row in today["hours"]}
        self.assertNotIn(21, today_hours)
        self.assertNotIn(23, today_hours)

        rows.append({"start": datetime(2026, 12, 28, 23, 45, tzinfo=zone).isoformat(), "price": 0.20})
        hourly = heatmap_hourly_prices(states.get, now, "Europe/Copenhagen")
        examples = cheapest_charge_examples(hourly)
        today_examples = examples["days"][0]["windows"]
        four_hour = next(row for row in today_examples if row["duration_hours"] == 4)
        self.assertEqual(four_hour["start"], "2026-12-28T22:00:00+01:00")
        self.assertEqual(four_hour["end"], "2026-12-29T02:00:00+01:00")
        self.assertEqual(four_hour["price_status"], "official")
        self.assertAlmostEqual(four_hour["average_price_dkk_kwh"], 0.25, places=6)
        self.assertAlmostEqual(four_hour["estimated_cost_dkk"], 11.0, places=2)

    def test_missing_prices_leave_ev_examples_empty_without_losing_snapshot(self):
        no_prices = diagnostic()
        for slot in no_prices["planner_output"]["slots"]:
            slot["import_price"] = None
        analysis = build_analysis_input(no_prices, lambda entity_id: None, now=NOW,
                                        timezone_name="Europe/Copenhagen")
        self.assertEqual(analysis["ev_advice"]["quality"], "no_complete_published_window")
        self.assertEqual(analysis["hsem_plan"]["intervals"][0].get("import_price_dkk_kwh"), None)

    def test_plain_text_response_uses_no_schema_and_makes_one_http_call(self):
        async def run():
            session = FakeSession()
            result = await request_analysis(session, "test-key", "gpt-6.2-sol", {"x": 1})
            self.assertEqual(result["text"], "Solprognosen stiger i morgen. HSEM gemmer strøm til de dyre timer.")
            self.assertEqual(len(session.calls), 1)
            body = session.calls[0][1]["json"]
            self.assertNotIn("text", body)
            self.assertNotIn("json_schema", str(body))
            self.assertIn('"x":1', body["input"])
        asyncio.run(run())

    def test_request_analysis_accepts_independent_plain_text_instructions(self):
        async def run():
            session = FakeSession()
            await request_analysis(session, "test-key", "gpt-6.2-sol", {"history": {"days": 7}},
                                   instructions="Svar i fire korte afsnit.", max_output_tokens=1400)
            body = session.calls[0][1]["json"]
            self.assertEqual(body["instructions"], "Svar i fire korte afsnit.")
            self.assertEqual(body["max_output_tokens"], 1400)
            self.assertEqual(len(session.calls), 1)
        asyncio.run(run())

    def test_http_failure_does_not_retry(self):
        async def run():
            session = FakeSession(status=503)
            with self.assertRaises(OpenAIRequestError) as raised:
                await request_analysis(session, "test-key", "gpt-6.2-sol", {})
            self.assertEqual(raised.exception.code, "api_server_error")
            self.assertEqual(len(session.calls), 1)
        asyncio.run(run())

    def test_legacy_and_plain_text_results_remain_readable(self):
        self.assertEqual(briefing_text({"result": "Ny briefing"}), "Ny briefing")
        old = {"result": {"narrative": {"text": "Tidligere briefing"}}}
        self.assertEqual(briefing_text(old), "Tidligere briefing")

    def test_api_error_keeps_last_success(self):
        async def run():
            old_utc_now = runtime_module.utc_now
            runtime_module.utc_now = lambda: NOW
            self.addCleanup(setattr, runtime_module, "utc_now", old_utc_now)
            previous = {"result": "Seneste gyldige briefing", "generated_at": NOW.isoformat()}
            runtime = AdvisorRuntime.__new__(AdvisorRuntime)
            runtime.hass = SimpleNamespace(
                services=SimpleNamespace(async_call=lambda *args, **kwargs: None),
                states=SimpleNamespace(get=lambda entity_id: None),
                config=SimpleNamespace(time_zone="Europe/Copenhagen"),
                async_create_task=lambda coro: asyncio.create_task(coro),
            )
            async def export(*args, **kwargs):
                return diagnostic()
            runtime.hass.services.async_call = export
            runtime.entry = SimpleNamespace(options={"api_key": "test-key"}, data={})
            runtime.store = SimpleNamespace(async_save=lambda value: asyncio.sleep(0))
            runtime.http = FakeSession(status=503)
            runtime.zone = ZoneInfo("Europe/Copenhagen")
            runtime.solar_history = SimpleNamespace(get=lambda now: asyncio.sleep(0, result={"status": "none", "days": {}}))
            runtime.last_success = previous
            runtime.status = "fresh"
            runtime.last_error = None
            runtime.scheduled_attempts = {}
            runtime.unsubscribers = []
            runtime.call_lock = asyncio.Lock()
            await runtime.async_generate("manual")
            self.assertIs(runtime.last_success, previous)
            self.assertEqual(runtime.status, "api_server_error")
            self.assertIn("Seneste briefing", runtime.last_error)
        asyncio.run(run())

    def test_missing_hsem_does_not_prevent_one_briefing_call(self):
        async def run():
            old_utc_now = runtime_module.utc_now
            old_request = runtime_module.request_analysis
            runtime_module.utc_now = lambda: NOW
            calls = []
            async def request(*args):
                calls.append(args)
                return {"text": "Solprognosen er tilgængelig; HSEM-planen mangler lige nu."}
            runtime_module.request_analysis = request
            self.addCleanup(setattr, runtime_module, "utc_now", old_utc_now)
            self.addCleanup(setattr, runtime_module, "request_analysis", old_request)
            runtime = AdvisorRuntime.__new__(AdvisorRuntime)
            async def missing_hsem(*args, **kwargs):
                raise RuntimeError("HSEM diagnostics unavailable")
            runtime.hass = SimpleNamespace(
                services=SimpleNamespace(async_call=missing_hsem),
                states=SimpleNamespace(get=lambda entity_id: None),
                config=SimpleNamespace(time_zone="Europe/Copenhagen"),
            )
            runtime.entry = SimpleNamespace(options={"api_key": "test-key"}, data={})
            runtime.store = SimpleNamespace(async_save=lambda value: asyncio.sleep(0))
            runtime.http = FakeSession()
            runtime.zone = ZoneInfo("Europe/Copenhagen")
            runtime.solar_history = SimpleNamespace(
                get=lambda now: asyncio.sleep(0, result={"status": "none", "days": {}}))
            runtime.last_success = None
            runtime.status = "ready"
            runtime.last_error = None
            runtime.scheduled_attempts = {}
            runtime.unsubscribers = []
            runtime.call_lock = asyncio.Lock()
            await runtime.async_generate("manual")
            self.assertEqual(len(calls), 1)
            self.assertIn("heatmap_hourly_prices", calls[0][3])
            self.assertEqual(runtime.last_success["result"],
                             "Solprognosen er tilgængelig; HSEM-planen mangler lige nu.")
        asyncio.run(run())

    def test_runtime_registers_all_five_local_schedule_times(self):
        async def run():
            registered = []
            old_track = runtime_module.async_track_time_change
            runtime_module.async_track_time_change = lambda hass, callback, **kwargs: (
                registered.append((callback, kwargs)) or (lambda: None))
            self.addCleanup(setattr, runtime_module, "async_track_time_change", old_track)
            services = SimpleNamespace(async_register=lambda *args, **kwargs: None)
            runtime = AdvisorRuntime.__new__(AdvisorRuntime)
            runtime.hass = SimpleNamespace(
                config=SimpleNamespace(time_zone="Europe/Copenhagen"), services=services)
            runtime.store = SimpleNamespace(async_load=lambda: asyncio.sleep(0, result={}),
                                            async_save=lambda value: asyncio.sleep(0))
            runtime.last_success = None
            runtime.status = "starting"
            runtime.last_error = None
            runtime.scheduled_attempts = {}
            runtime.unsubscribers = []
            await runtime.async_start()
            self.assertEqual([call[1]["hour"] for call in registered], [6, 10, 14, 18, 22])
            self.assertTrue(all(call[1]["minute"] == 0 and call[1]["second"] == 0
                                for call in registered))
        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
