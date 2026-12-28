import asyncio
from collections import Counter
import io
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import sys
import tarfile
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

from custom_components.aea_passiv import archive
from custom_components.aea_passiv.collector import Collector, MAX_PENDING, material_change, normalize_json
from custom_components.aea_passiv.const import APPLIER, DOMAIN, HEARTBEAT, SITE
from custom_components.aea_passiv.quality import Measurements, expected_prices, price_state, reading
from custom_components.aea_passiv.store import Store
from verify_aea_backup import backup_check

UTC = timezone.utc
T = datetime(2026, 12, 16, 9, tzinfo=UTC)
ZONE = ZoneInfo("Europe/Copenhagen")


def state(key, value="1", at=T, attributes=None, reported=None, context="ctx"):
    return SimpleNamespace(
        entity_id=key, state=value, attributes=attributes or {}, last_updated=at,
        last_reported=reported or at, context=SimpleNamespace(id=context, parent_id=None),
    )


def native(now=T):
    return {"hsem_version": "test", "dump_timestamp": now.isoformat(),
            "planner_input": {"now_iso": (now - timedelta(seconds=3)).isoformat(), "battery_limit": 8},
            "planner_output": {"slots": [{"recommendation": "wait"}]},
            "apply_result": {"overall_status": "skipped"}}


def read_db(store, query, args=()):
    with store.connect(write=False) as db:
        return db.execute(query, args).fetchall()


class DbCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(Path(self.temp.name) / "aea_passiv" / "archive.sqlite3", min_free=0)
        self.store.initialize()

    def test_native_dedup_without_raw_diagnostic_copy(self):
        record = native()
        self.store.record([("plan", T.isoformat(), {"trigger": "quarter", "diagnostic": record})])
        record["dump_timestamp"] = (T + timedelta(seconds=1)).isoformat()
        self.store.record([("plan", T.isoformat(), {"trigger": "applier", "diagnostic": record})])
        plan, = read_db(self.store, "SELECT id FROM plan")
        with self.store.connect(write=False) as db:
            detailed = archive.describe_plan(db, plan[0])
            self.assertEqual(detailed["native_input"], record["planner_input"])
            self.assertEqual(detailed["native_output"], record["planner_output"])
        self.assertEqual(read_db(self.store, "SELECT count(*) FROM observation"), [(1,)])

    def test_source_data_dedup_and_no_causal_fill(self):
        src = {"source": "synthetic", "topic": "published_buy_today",
               "observed_at": T.isoformat(), "values": [{"price": 0}],
               "availability": "available", "unit": "DKK/kWh"}
        self.store.record([("source", T.isoformat(), src)])
        src["observed_at"] = (T + timedelta(seconds=10)).isoformat()
        self.store.record([("source", src["observed_at"], src)])
        self.assertEqual(read_db(self.store, "SELECT count(*) FROM source_version"), [(1,)])
        self.assertEqual(read_db(self.store, "SELECT count(*) FROM observation"), [(1,)])
        self.assertEqual(read_db(self.store, "SELECT count(*) FROM blob"), [(3,)])
        with self.store.connect(write=False) as db:
            self.assertEqual(archive.plan_sources(db, SITE, archive.utc((T - timedelta(seconds=1)).isoformat())), {})

    def test_source_rejects_non_finite_values_and_reports_bounded_reason(self):
        from math import nan

        record = {"source": "forecast", "values": [{"price": nan}]}
        problem = Collector.source_problem(record)
        self.assertEqual(problem["reason"], "non_finite")
        self.assertEqual(problem["field"], "$.values[0].price")
        problem = Collector.source_problem({"source": "forecast", "values": [object()]})
        self.assertEqual(problem["reason"], "unsupported_type")
        self.assertEqual(problem["field"], "$.values[0]")
        self.assertEqual(Collector.source_problem({"source": "forecast", "values": [1]}), None)

    def test_collector_normalizes_safe_ha_values_without_exposing_values(self):
        from decimal import Decimal
        captured = datetime(2026, 12, 16, 9, 15, tzinfo=UTC)
        clean, issue = normalize_json({"start": captured, "price": Decimal("0.1234"), "values": (1, 2)})
        self.assertIsNone(issue)
        self.assertEqual(clean, {"start": captured.isoformat(), "price": "0.1234", "values": [1, 2]})
        clean, issue = normalize_json({"secret_like": object()})
        self.assertIsNone(clean)
        self.assertEqual(issue[0], "$.secret_like")
        self.assertEqual(issue[1], "unsupported_type")
        self.assertNotIn("object at", str(issue))

    def test_collector_log_has_source_field_and_cause_but_no_value(self):
        c = Collector(self.store, asyncio.to_thread, lambda _: None, None, ZONE.key, lambda: T)
        with self.assertLogs("custom_components.aea_passiv.collector", level="WARNING") as captured:
            c.issue("source_non_json_value", source="sensor.forecast", field="$.values[0].start",
                    detail="reason=unsupported_type;type=object")
        line = captured.output[0]
        self.assertIn("source=sensor.forecast", line)
        self.assertIn("field=$.values[0].start", line)
        self.assertIn("reason=unsupported_type", line)
        self.assertNotIn("secret_payload", line)

    def test_returning_source_version_as_of(self):
        src = {"source": "synthetic", "topic": "published_buy_today",
               "availability": "available", "unit": "DKK/kWh"}
        for i, price in enumerate((0, 1, 0)):
            when = (T + timedelta(minutes=i)).isoformat()
            self.store.record([("source", when, {**src, "observed_at": when,
                                                 "values": [{"price": price}]})])
        self.assertEqual(read_db(self.store, "SELECT count(*) FROM source_version"), [(2,)])
        with self.store.connect(write=False) as db:
            latest = archive.plan_sources(db, SITE, archive.utc(when))["published_buy_today"]
            meta = archive.get(db, latest["version_id"])
            self.assertEqual(archive.get(db, meta["series_id"]), [{"price": 0}])
            self.assertEqual(latest["matched_observed_at"], archive.utc(when))

    def test_persistent_distinct_quarter_and_extra_budget(self):
        day = "2026-12-16"
        self.assertTrue(self.store.reserve_capture(T, "quarter", day))
        self.assertTrue(self.store.reserve_capture(T, "event", day))
        self.assertFalse(Store(self.store.path, min_free=0).reserve_capture(T, "event", day))
        for i in range(1, 12):
            self.assertTrue(self.store.reserve_capture(T + i * timedelta(minutes=15), "event", day))
        self.assertFalse(self.store.reserve_capture(T + timedelta(hours=4), "event", day))
        self.assertTrue(self.store.reserve_capture(T + timedelta(days=1), "event", "2026-12-17"))

    def test_refuses_unknown_schema_and_small_disk(self):
        with sqlite3.connect(self.store.path) as db:
            db.execute("PRAGMA user_version=9")
        with self.assertRaisesRegex(ValueError, "schema"):
            self.store.initialize()
        with self.assertRaisesRegex(OSError, "free"):
            Store(self.store.path, min_free=10**30).initialize()

    def test_backup_verifier_exact_member_and_real_sqlite(self):
        record = native()
        self.store.record([("plan", T.isoformat(), {"trigger": "quarter", "diagnostic": record})])
        plan_id = read_db(self.store, "SELECT id FROM plan")[0][0]
        inner = io.BytesIO()
        with tarfile.open(fileobj=inner, mode="w:gz") as config:
            config.add(self.store.path, arcname="./data/aea_passiv/archive.sqlite3")
        p = Path(self.temp.name) / "test.tar"
        with tarfile.open(p, "w") as outer:
            data = inner.getvalue()
            member = tarfile.TarInfo("./homeassistant.tar.gz")
            member.size = len(data)
            outer.addfile(member, io.BytesIO(data))
        verified = backup_check(p, plan_id)
        self.assertEqual(verified["integrity"], "ok")
        self.assertEqual(verified["plan_count"], 1)
        self.assertTrue(verified["expected_plan_found"])


class QualityCase(unittest.TestCase):
    def test_measurement_distinctions(self):
        self.assertEqual(reading(None, T)[1], "entity_missing")
        self.assertEqual(reading(state("a", "unavailable"), T)[1], "source_unavailable")
        self.assertEqual(reading(state("a", "unknown"), T)[1], "value_unknown")
        self.assertEqual(reading(state("a", "nonsense"), T)[1], "invalid_value")
        before = T - timedelta(minutes=8)
        self.assertEqual(reading(state("a", "0", at=before, reported=T), T)[1], "fresh_unchanged_report")
        self.assertEqual(reading(state("a", "0", at=before), T)[1], "stale_report")
        self.assertEqual(reading(state("a"), T)[1], "fresh_report")
        no_report = state("a")
        no_report.last_reported = None
        self.assertEqual(reading(no_report, T)[1], "report_time_unknown")

    def test_price_release_errors_and_dst(self):
        topic = "published_buy_tomorrow"
        self.assertEqual(price_state(topic, "off", [], T, ZONE.key), "not_yet_published")
        self.assertEqual(price_state(topic, "off", [], T + timedelta(hours=5), ZONE.key),
                         "publication_unconfirmed_after_window")
        self.assertEqual(price_state(topic, "on", [], T, ZONE.key), "data_error")
        self.assertEqual(price_state(topic, "off", [], T, ZONE.key, malformed=True), "data_error")
        self.assertEqual(price_state(topic, "unavailable", [], T, ZONE.key), "source_unavailable")
        for day, size in (("2026-03-29", 92), ("2026-10-25", 100), ("2026-12-16", 96)):
            with self.subTest(day=day):
                at = datetime.fromisoformat(day + "T12:00:00+00:00")
                expected = expected_prices(at.date(), ZONE)
                self.assertEqual(len(expected), size)
                items = [{"start": s.isoformat(), "end": (s + timedelta(minutes=15)).isoformat(),
                          "price": -0.02} for s in expected]
                self.assertEqual(price_state("published_buy_today", "1", items, at, ZONE.key), "available")
                self.assertEqual(price_state("published_buy_today", "1", items[:-1], at, ZONE.key), "data_error")

    def test_measurements_do_not_invent_missing_ticks(self):
        w = Measurements()
        self.assertIsNone(w.sample(T + timedelta(minutes=13), lambda _: None))
        result = w.sample(T + timedelta(minutes=15), lambda _: None)
        self.assertEqual(len(result["rows"]), 1)
        self.assertEqual(result["rows"][0][0], 780)
        self.assertEqual(result["rows"][0][1][0][1], "entity_missing")

    def test_material_uses_only_shared_utc_slots(self):
        def old_values(count):
            return [{"start": (T + timedelta(minutes=15*i)).isoformat(), "recommendation": "wait",
                     "batteries_charged_kwh": 0, "batteries_discharged_kwh": 0} for i in range(count)]
        series = old_values(8)
        changed = old_values(8)
        changed[2]["recommendation"] = changed[3]["recommendation"] = "discharge"
        x = lambda s: state("mode", attributes={"hourly_recommendations": s})
        self.assertFalse(material_change(x(series), x(series[1:]), T))
        self.assertTrue(material_change(x(series), x(changed), T))


class AsyncCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(Path(self.temp.name) / "archive.sqlite3", min_free=0)
        self.store.initialize()

    async def test_applier_snapshot_and_backup_gate(self):
        async def diag():
            return native()

        c = Collector(self.store, asyncio.to_thread, lambda k: None, diag, ZONE.key, lambda: T)
        worker = asyncio.create_task(c.run())
        await c.pause_backup()
        row = state(APPLIER, "ok", attributes={
            "last_apply_details": [{"entity_id": "number.master_maximum_discharging_power",
                                    "status": "ok", "attempts": 1, "desired": 0, "actual": 0}],
        })
        c.applier(None, row, T)
        await asyncio.sleep(.02)
        self.assertEqual(read_db(self.store, "SELECT count(*) FROM observation"), [(0,)])
        self.assertFalse(self.store.path.with_name(self.store.path.name + "-journal").exists())
        c.resume_backup()
        c.stop()
        await asyncio.wait_for(worker, 3)
        with self.store.connect(write=False) as db:
            point_id, = db.execute("SELECT point_id FROM observation WHERE kind='applier_detail'").fetchone()
            observed = archive.get(db, point_id)
        self.assertEqual(observed["confirmation"], "confirmed_by_applier_readback")
        self.assertIsNone(observed["plan_id"])
        self.assertEqual(observed["plan_link_status"], "unconfirmed")

    async def test_oversubscribed_queue_prioritizes_applier(self):
        c = Collector(self.store, asyncio.to_thread, lambda k: None, None, ZONE.key, lambda: T)
        for i in range(MAX_PENDING):
            self.assertTrue(c.enqueue("source", T, {"i": i}))
        self.assertTrue(c.enqueue("applier", T, {}, priority=True))
        self.assertEqual(len(c.queue), MAX_PENDING)
        self.assertEqual(c.queue[-1][0], "applier")
        self.assertEqual(c.losses, Counter({"queue_evicted": 1}))

    async def test_retry_transient_sqlite_lock(self):
        c = Collector(self.store, asyncio.to_thread, lambda k: None, None, ZONE.key, lambda: T)
        attempts = 0
        record = self.store.record

        def busy_once(items):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise sqlite3.OperationalError("database is locked")
            record(items)

        with patch.object(self.store, "record", busy_once):
            await c.flush([("probe", T.isoformat(), {"case": 1})])
        self.assertEqual(attempts, 2)
        self.assertEqual(read_db(self.store, "SELECT count(*) FROM observation"), [(1,)])


class AdapterCase(unittest.IsolatedAsyncioTestCase):
    async def test_options_flow_uses_current_home_assistant_constructor_and_preserves_key(self):
        """HA 2026.12 constructs options flows with no config_entry argument."""
        class FakeConfigFlow:
            def __init_subclass__(cls, **kwargs):
                return super().__init_subclass__()

            def async_create_entry(self, **kwargs):
                return kwargs

            def async_show_form(self, **kwargs):
                return kwargs

        class FakeOptionsFlowWithReload:
            def __init__(self):
                pass

            def async_create_entry(self, **kwargs):
                return kwargs

            def async_show_form(self, **kwargs):
                return kwargs

        config_entries = SimpleNamespace(ConfigFlow=FakeConfigFlow,
                                         OptionsFlowWithReload=FakeOptionsFlowWithReload)
        module_stub = {
            "voluptuous": SimpleNamespace(Optional=lambda key, **kw: key,
                                           Required=lambda key, **kw: key,
                                           Schema=lambda schema: schema),
            "homeassistant": SimpleNamespace(config_entries=config_entries),
            "homeassistant.config_entries": config_entries,
            "homeassistant.core": SimpleNamespace(callback=lambda fn: fn),
            "homeassistant.helpers.selector": SimpleNamespace(selector=lambda item: item),
        }
        with patch.dict(sys.modules, module_stub):
            from custom_components.aea_passiv.config_flow import AeaPassivConfigFlow, AeaPassivOptionsFlow

            entry = SimpleNamespace(options={
                "api_key": "stored-test-key", "model": "gpt-6.2-sol",
                "monthly_budget_usd": 5.0, "analysis_enabled": False,
            })
            flow = AeaPassivConfigFlow.async_get_options_flow(entry)
            self.assertIsInstance(flow, AeaPassivOptionsFlow)
            flow.config_entry = entry  # Set by Home Assistant before the first step.
            result = await flow.async_step_init()
            self.assertEqual(result["step_id"], "init")

            result = await flow.async_step_init({
                "model": "gpt-6-luna", "monthly_budget_usd": 4.0,
                "analysis_enabled": False, "api_key": "", "clear_api_key": False,
            })
            self.assertEqual(result["data"]["api_key"], "stored-test-key")
            self.assertEqual(result["data"]["model"], "gpt-6-luna")
            self.assertEqual(result["data"]["monthly_budget_usd"], 4.0)
            self.assertFalse(result["data"]["analysis_enabled"])

    async def test_config_entry_and_backup_platform_lifecycle_without_ha_runtime(self):
        """Contract double for HA APIs. No live-HA claim is made by this test."""
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        hooks, calls = [], []

        def subscribe(hass, fn_or_entities, fn=None, **kw):
            callback = fn if callable(fn) else fn_or_entities
            token = [callback, False]
            hooks.append(token)
            return lambda: token.__setitem__(1, True)

        class FakeStore:
            def __init__(self, *args):
                pass

            async def async_load(self):
                return {}

            async def async_save(self, _):
                pass

        async def call(domain, action, data, **flags):
            calls.append((domain, action, data, flags))
            return native(datetime.now(UTC))

        module_stub = {
            "homeassistant.core": SimpleNamespace(callback=lambda f: f, SupportsResponse=SimpleNamespace(ONLY="only")),
            "homeassistant.exceptions": SimpleNamespace(ConfigEntryNotReady=ValueError),
            "homeassistant.helpers.event": SimpleNamespace(
                async_track_state_change_event=subscribe, async_track_time_interval=subscribe,
                async_track_utc_time_change=subscribe, async_track_time_change=subscribe,
            ),
            "homeassistant.helpers.aiohttp_client": SimpleNamespace(async_get_clientsession=lambda _: object()),
            "homeassistant.helpers.storage": SimpleNamespace(Store=FakeStore),
        }
        with patch.dict(sys.modules, module_stub):
            registered = {}
            from custom_components.aea_passiv import async_setup_entry, async_unload_entry
            from custom_components.aea_passiv import backup
            hass = SimpleNamespace(
                data={}, config=SimpleNamespace(path=lambda *p: str(Path(temp.name).joinpath(*p)),
                                               time_zone=ZONE.key),
                services=SimpleNamespace(has_service=lambda *p: True, async_call=call,
                                         async_register=lambda d, a, fn, **k: registered.update({(d,a):(fn,k)}),
                                         async_remove=lambda d,a: registered.pop((d,a),None)),
                states=SimpleNamespace(get=lambda k: None), async_add_executor_job=asyncio.to_thread,
                config_entries=SimpleNamespace(
                    async_forward_entry_setups=lambda *a: asyncio.sleep(0),
                    async_unload_platforms=lambda *a: asyncio.sleep(0, result=True),
                ),
            )
            entry = SimpleNamespace(async_create_background_task=lambda h, c, n: asyncio.create_task(c),
                                    async_on_unload=lambda fn: None,
                                    add_update_listener=lambda fn: (lambda: None),
                                    options={}, data={}, entry_id="test")
            self.assertTrue(await async_setup_entry(hass, entry))
            runtime = hass.data[DOMAIN]
            self.assertEqual(runtime.advisor._options()["monthly_budget_usd"], 9.0)
            self.assertEqual(runtime.advisor._options()["model"], "gpt-6.2-sol")
            action, kwargs = registered[(DOMAIN,"solar_history")]
            self.assertEqual(kwargs["supports_response"],"only")
            async def canned_history(now):
                return {"days":{},"status":"fixture"}
            runtime.advisor.solar_history.get = canned_history
            self.assertEqual(await action(SimpleNamespace(data={})),{"days":{},"status":"fixture"})
            for _ in range(100):
                if calls:
                    break
                await asyncio.sleep(.01)
            self.assertEqual(calls, [
                ("hsem", "export_diagnostics", {"write_file": False},
                 {"blocking": True, "return_response": True}),
            ])
            # Exercise the actual runtime status/validation/accounting path with
            # deterministic clock, saved state and a fake API, never a real call.
            from custom_components.aea_passiv import advisor_runtime as ar
            from datetime import timedelta
            advisor=runtime.advisor
            clock=[datetime(2026,12,20,11,tzinfo=UTC)]
            events=[]; persisted=[]
            advisor._notify=lambda: events.append(advisor.status)
            async def save(value):
                persisted.append(value)
            advisor.store.async_save=save
            advisor._options=lambda: {"analysis_enabled":True,"model":"gpt-6-luna","api_key":"test-only","monthly_budget_usd":5.0}
            claim={"text":"Faktabaseret råd","fact_ids":["test"]}
            valid={"status":"ok","headline":claim,"narrative":claim.copy(),"ev_advice":claim,"next_24h":[],"attention":[],"uncertainty":[]}
            invalid={**valid,"narrative":{"text":"Ugyldigt svar","fact_ids":["falsk"]}}
            responses=[valid,invalid,invalid,valid]
            async def fake_request(*args,**kwargs):
                return {"result":responses.pop(0),"usage":{"input_tokens":100,"output_tokens":20},"response_id":"fake"}
            def fake_input(*args,**kwargs):
                return {"generated_at":clock[0].isoformat(),"quality":{},"facts":[{"id":"test"}]}
            with patch.object(ar,"utc_now",lambda:clock[0]),patch.object(ar,"build_analysis_input",fake_input),patch.object(ar,"request_analysis",fake_request):
                await advisor.async_generate("manual")
                self.assertEqual(advisor.status,"fresh")
                self.assertIn("running",events)
                old=advisor.last_success
                clock[0]+=timedelta(minutes=15)
                await advisor.async_generate("manual")
                self.assertEqual(advisor.status,"response_rejected")
                self.assertEqual(advisor.last_success,old)
                self.assertTrue(advisor.view()["previous_analysis"])
                self.assertEqual(advisor.view()["budget"]["successful_analyses_today"],1)
                rejected = [item for item in advisor.view()["budget"]["recent_api_attempts"]
                            if item.get("status") == "rejected"]
                self.assertEqual(len(rejected), 2)
                self.assertTrue(all(item["usage_known"] and item["input_tokens"] == 100
                                    for item in rejected))
                self.assertEqual(advisor.last_validation_diagnostics[-1]["field"], "narrative")
                clock[0]+=timedelta(minutes=14)
                await advisor.async_generate("manual")
                self.assertEqual(advisor.status,"minimum_interval")
                clock[0]+=timedelta(minutes=1)
                await advisor.async_generate("manual")
                self.assertEqual(advisor.status,"fresh")
                self.assertEqual(advisor.view()["budget"]["successful_analyses_today"],2)
                self.assertEqual(advisor.view()["budget"]["calls_today"],3)
                self.assertEqual(len(responses),0)
                self.assertEqual(persisted[-1]["status"],"fresh")
                self.assertGreater(advisor.view()["budget"]["spent_usd"],0)
            # Actual runtime: exactly five named local slots run once each. Missing
            # next-day publication and unchanged HSEM state do not suppress a briefing.
            from custom_components.aea_passiv.budget import UsageLedger
            from test_advisor import diagnostic as full_diagnostic
            advisor.ledger=UsageLedger()
            advisor.last_success=None
            advisor.scheduled_success={}
            advisor.auto_last_at=None
            clock[0]=datetime(2026,12,21,5,tzinfo=UTC) # 06 local
            stable_origin=clock[0]
            plan=[*full_diagnostic(stable_origin)["planner_output"]["slots"]]
            async def diag(*args,**kwargs):
                return {"planner_output":{"slots":plan}}
            hass.services.async_call=diag
            def current_state(key):
                if key==ar.WORK_MODE:return state(key,"ok",at=clock[0],attributes={"hourly_recommendations":plan})
                if key=="sensor.hsem_degraded_mode_sensor":return state(key,"ok",at=clock[0])
                return None
            hass.states.get=current_state
            responses[:]=[valid,valid,valid,valid,valid]
            with patch.object(ar,"utc_now",lambda:clock[0]),patch.object(ar,"build_analysis_input",fake_input),patch.object(ar,"request_analysis",fake_request):
                for local_hour, reason in zip(ar.BRIEFING_HOURS, ar.SCHEDULED_REASONS):
                    clock[0]=datetime(2026,12,21,local_hour-1,tzinfo=UTC)
                    self.assertTrue(advisor._auto_allowed(reason))
                    await advisor.async_generate(reason)
                    self.assertEqual(advisor.status,"fresh")
                    self.assertFalse(advisor._auto_allowed(reason))
                self.assertEqual(len(responses),0)
                self.assertEqual(advisor.view()["budget"]["successful_analyses_today"],5)
                self.assertEqual(set(persisted[-1]["scheduled_success"]),set(ar.SCHEDULED_REASONS))
            await backup.async_pre_backup(hass)
            self.assertFalse(runtime.collector.writable.is_set())
            self.assertFalse(await async_unload_entry(hass, entry))
            await backup.async_post_backup(hass)
            self.assertTrue(await async_unload_entry(hass, entry))
            self.assertNotIn(DOMAIN, hass.data)
            self.assertNotIn((DOMAIN,"solar_history"),registered)
            self.assertEqual(sum(getattr(fn, "__name__", "") == "_scheduled_briefing"
                                 for fn, _ in hooks), 5)
            self.assertTrue(all(cancelled for _, cancelled in hooks))


if __name__ == "__main__":
    unittest.main()
