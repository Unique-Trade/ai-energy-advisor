import asyncio
from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace
import unittest

from custom_components.aea_passiv.advisor import (
    build_analysis_input, maximum_call_reserve, three_hour_ev_windows,
    response_retryable, retry_failure_summary, retry_instruction, retry_output_limit, safe_response_error,
    schema_for_input, transient_api_error, usage_cost, validate_response,
)
from custom_components.aea_passiv.budget import BudgetError, UsageLedger
from custom_components.aea_passiv.openai_client import OpenAIRequestError, request_analysis

UTC = timezone.utc
NOW = datetime(2026, 12, 17, 15, 0, tzinfo=UTC)


def state(entity_id, value, now=NOW, attributes=None):
    return SimpleNamespace(
        entity_id=entity_id, state=value, attributes=attributes or {}, last_updated=now,
        last_reported=now, context=SimpleNamespace(id="ctx", parent_id=None),
    )


def diagnostic(now=NOW, *, publish_hours=24, include_prices=True):
    slots = []
    for index in range(96):
        start = now + timedelta(minutes=15 * index)
        price = 0.8 if 8 <= index < 20 else 2.0
        slots.append({
            "start": start.isoformat(), "end": (start + timedelta(minutes=15)).isoformat(),
            "recommendation": "batteries_charge_grid" if index == 8 else "batteries_wait_mode",
            "avg_house_consumption_kwh": 0.22, "solcast_pv_estimate_kwh": 0.03,
            "grid_import_kwh": 0.1, "grid_export_kwh": 0,
            "batteries_charged_kwh": 0.25 if index == 8 else 0,
            "batteries_discharged_kwh": 0, "estimated_battery_soc_pct": 62,
            "import_price": price if include_prices else None,
            "ev_total_planned_load_kwh": 0,
        })
    published = now + timedelta(hours=publish_hours)
    return {
        "hsem_version": "7.2.0",
        "dump_timestamp": now.isoformat(),
        "planner_input": {"now_iso": now.isoformat(), "price_published_until": published.isoformat()},
        "planner_output": {
            "slots": slots,
            "charge_windows": [{"start": (now + timedelta(hours=3)).isoformat(),
                                "end": (now + timedelta(hours=4)).isoformat(),
                                "recommendation": "batteries_charge_grid", "total_energy_kwh": 4}],
            "discharge_windows": [{"start": (now + timedelta(hours=17)).isoformat(),
                                   "end": (now + timedelta(hours=20)).isoformat(),
                                   "recommendation": "batteries_discharge", "total_energy_kwh": 8}],
            "data_quality": {"is_complete": True, "tomorrow_price_missing_hours": []},
            "missing_inputs": [], "warnings": [],
            "explanation": {"summary": "HSEM flytter opladning til billigere timer.",
                            "selected_strategy": "charge_grid_discharge_peak",
                            "estimated_total_cost": 12.5, "battery_soc_at_end_pct": 52},
        },
    }


class AdvisorInputTests(unittest.TestCase):
    def test_master_and_slave_dc_sensors_are_labeled_from_ha_entity_metadata(self):
        states = {
            "sensor.inverter_input_power": state("slave_dc", "431", attributes={"unit_of_measurement": "W"}),
            "sensor.inverter_input_power_2": state("master_dc", "1147", attributes={"unit_of_measurement": "W"}),
        }
        result = build_analysis_input(diagnostic(), states.get, now=NOW,
                                      timezone_name="Europe/Copenhagen")
        self.assertEqual(result["measured"]["slave_dc_power"]["value"], 431)
        self.assertEqual(result["measured"]["master_dc_power"]["value"], 1147)
        facts = {row["id"]: row["value"] for row in result["facts"]}
        self.assertEqual(facts["slave_dc_power"], "431 W")
        self.assertEqual(facts["master_dc_power"], "1147 W")

    def test_builds_fresh_bounded_input_and_known_ev_window(self):
        states = {
            "sensor.batteries_state_of_capacity": state("soc", "63"),
            "sensor.hsem_house_load_power": state("load", "1200"),
            "sensor.batteries_charge_discharge_power": state("battery", "-500"),
            "sensor.power_meter_active_power": state("grid", "800"),
            "binary_sensor.ev_hsem_charging_status": state("ev", "off"),
        }
        result = build_analysis_input(diagnostic(), states.get, now=NOW,
                                      timezone_name="Europe/Copenhagen")
        self.assertEqual(result["schema_version"], "aea_analysis/1")
        self.assertEqual(result["local_time"], "2026-12-17T16:00:00+01:00")
        self.assertEqual(result["timezone"], "Europe/Copenhagen")
        self.assertLessEqual(len(json.dumps(result, ensure_ascii=False).encode()), 48 * 1024)
        self.assertEqual(result["measured"]["battery_soc"]["quality"], "fresh_report")
        self.assertEqual(result["ev"]["state"], "off")
        self.assertEqual(result["ev_advice"]["quality"], "illustrative_price_window")
        self.assertEqual(result["ev_advice"]["windows"][0]["energy_from_grid_kwh"], 33)
        self.assertEqual(result["ev_advice"]["windows"][0]["price_basis"], "published_hsem_input")
        self.assertIn("house_24h", {fact["id"] for fact in result["facts"]})

    def test_192_slot_plan_selects_rolling_horizon_before_bounding(self):
        midnight = datetime(2026, 12, 18, 0, 0, tzinfo=UTC)
        for offset in (timedelta(0), timedelta(hours=7, minutes=7),
                       timedelta(hours=23, minutes=52)):
            at = midnight + offset
            data = diagnostic(at)
            data["planner_output"]["slots"] = []
            for index in range(192):
                start = midnight + timedelta(minutes=15 * index)
                data["planner_output"]["slots"].append({
                    "start": start.isoformat(),
                    "end": (start + timedelta(minutes=15)).isoformat(),
                    "avg_house_consumption_kwh": 0.25,
                    "solcast_pv_estimate_kwh": 0.05,
                    "grid_import_kwh": 0.1,
                    "grid_export_kwh": 0,
                    "batteries_charged_kwh": 0,
                    "batteries_discharged_kwh": 0,
                    "estimated_battery_soc_pct": 60,
                    "import_price": 1.0,
                })
            result = build_analysis_input(data, lambda _: None, now=at,
                                          timezone_name="Europe/Copenhagen")
            self.assertTrue(result["quality"]["hsem_plan_coverage"]["complete"], offset)
            self.assertAlmostEqual(result["forecasts"]["house_kwh_24h"], 24, places=2)
            self.assertAlmostEqual(result["forecasts"]["pv_kwh_24h"], 4.8, places=2)
            self.assertNotIn("slots", result["hsem_plan"])
            self.assertEqual(result["hsem_plan"]["energy_totals_kwh"]["house_kwh"], 24)
            self.assertEqual(result["known_prices"]["from_hsem_plan"]["slot_count"],
                             96 if offset == timedelta(0) else 97)
            self.assertIn("house_24h", {fact["id"] for fact in result["facts"]})

    def test_compact_snapshot_keeps_operational_summary_and_quality_without_raw_rows(self):
        data = diagnostic()
        result = build_analysis_input(data, lambda _: None, now=NOW,
                                      timezone_name="Europe/Copenhagen")
        encoded = json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode()
        # A compact model input retains HSEM totals, extrema, the best EV window,
        # and coverage while omitting both 96-row source arrays.
        self.assertNotIn('"slots"', encoded.decode())
        self.assertLess(len(encoded), 16_000)
        self.assertTrue(result["known_prices"]["from_hsem_plan"]["coverage"]["complete"])
        self.assertIsNotNone(result["known_prices"]["from_hsem_plan"]["cheapest_period"])
        self.assertIsNotNone(result["known_prices"]["from_hsem_plan"]["most_expensive_period"])
        self.assertEqual(result["known_prices"]["from_hsem_plan"]["cheapest_period"]["average_price_dkk_kwh"], 0.8)
        self.assertEqual(result["known_prices"]["from_hsem_plan"]["most_expensive_period"]["average_price_dkk_kwh"], 2.0)
        self.assertEqual(result["ev_advice"]["quality"], "illustrative_price_window")
        self.assertTrue(result["quality"]["hsem_plan_coverage"]["complete"])
        self.assertEqual(len(result["hsem_plan"]["discharge_windows"]), 1)
        self.assertIn("discharge_window_1", {fact["id"] for fact in result["facts"]})

    def test_gap_remains_explicit_after_compaction(self):
        data = diagnostic()
        del data["planner_output"]["slots"][40]
        result = build_analysis_input(data, lambda _: None, now=NOW,
                                      timezone_name="Europe/Copenhagen")
        self.assertFalse(result["hsem_plan"]["coverage"]["complete"])
        self.assertIsNone(result["hsem_plan"]["energy_totals_kwh"]["grid_import_kwh"])
        self.assertNotIn("grid_import_24h", {fact["id"] for fact in result["facts"]})

    def test_partial_hsem_period_never_emits_full_day_energy_totals(self):
        data = diagnostic()
        del data["planner_output"]["slots"][40]
        result = build_analysis_input(data, lambda _: None, now=NOW,
                                      timezone_name="Europe/Copenhagen")
        self.assertFalse(result["quality"]["hsem_plan_coverage"]["complete"])
        self.assertIsNone(result["forecasts"]["house_kwh_24h"])
        self.assertIsNone(result["forecasts"]["pv_kwh_24h"])
        ids = {fact["id"] for fact in result["facts"]}
        self.assertNotIn("house_24h", ids)
        self.assertNotIn("pv_24h", ids)

    def test_partial_solar_and_price_coverage_are_not_full_horizon_facts(self):
        rows = diagnostic()["planner_output"]["slots"]
        price_rows = [{"start": row["start"], "end": row["end"], "price": 1.0}
                      for row in rows[:48]]
        solar_rows = [{"period_start": (NOW + timedelta(minutes=30 * i)).isoformat(),
                       "pv_estimate": 2.0} for i in range(24)]
        states = {
            "sensor.stromligning_current_price_vat": state(
                "price", "1.1", attributes={"prices": price_rows}),
            "binary_sensor.stromligning_tomorrow_available_vat": state(
                "tomorrow", "on", attributes={"prices": []}),
            "sensor.solcast_pv_forecast_forecast_today": state(
                "solcast", "1", attributes={"last_poll": NOW.isoformat(),
                                               "detailedForecast": solar_rows}),
            "sensor.solcast_pv_forecast_forecast_tomorrow": state(
                "solcast2", "1", attributes={"last_poll": NOW.isoformat(),
                                                "detailedForecast": []}),
        }
        result = build_analysis_input(diagnostic(), states.get, now=NOW,
                                      timezone_name="Europe/Copenhagen")
        self.assertEqual(result["forecasts"]["solcast"]["quality"], "partial")
        self.assertIsNone(result["forecasts"]["solcast"]["pv_kwh_24h"])
        self.assertEqual(result["known_prices"]["stromligning"]["quality"], "partial")
        self.assertIsNone(result["known_prices"]["stromligning"]["min_dkk_kwh"])

    def test_missing_prices_do_not_make_up_ev_window(self):
        rows = diagnostic(NOW, publish_hours=0)["planner_output"]["slots"]
        self.assertEqual(three_hour_ev_windows(rows, NOW.isoformat(), now=NOW), [])
        result = build_analysis_input(diagnostic(NOW, publish_hours=0), lambda _: None,
                                      now=NOW, timezone_name="Europe/Copenhagen")
        self.assertEqual(result["ev_advice"]["windows"], [])
        self.assertIn("ev_window_unavailable", result["quality"]["issues"])

    def test_ev_window_cost_comparison_is_deterministic(self):
        slots = []
        for index in range(32):
            start = NOW + timedelta(minutes=15 * index)
            price = 1.0 if index < 12 else 2.0
            slots.append({"start": start.isoformat(),
                          "end": (start + timedelta(minutes=15)).isoformat(),
                          "import_price": price})
        windows = three_hour_ev_windows(
            slots, (NOW + timedelta(hours=8)).isoformat(), now=NOW)
        self.assertEqual(len(windows), 2)
        self.assertEqual(windows[0]["estimated_cost_dkk"], 33.0)
        self.assertEqual(windows[1]["estimated_cost_dkk"], 66.0)
        self.assertEqual(windows[0]["saving_vs_next_window_dkk"], 33.0)

    def test_external_price_and_solar_sources_are_compacted_with_provenance(self):
        slots = diagnostic()["planner_output"]["slots"]
        price_rows = [{"start": row["start"], "end": row["end"], "price": row["import_price"]}
                      for row in slots]
        solar_rows = [{"period_start": (NOW + timedelta(minutes=30 * i)).isoformat(),
                       "pv_estimate": 2.0} for i in range(48)]
        states = {
            "sensor.stromligning_current_price_vat": state(
                "price", "1.1", attributes={"prices": price_rows[:48]}),
            "binary_sensor.stromligning_tomorrow_available_vat": state(
                "tomorrow", "on", attributes={"prices": price_rows[48:]}),
            "sensor.solcast_pv_forecast_forecast_today": state(
                "solcast", "1", attributes={"last_poll": NOW.isoformat(),
                                               "detailedForecast": solar_rows[:24]}),
            "sensor.solcast_pv_forecast_forecast_tomorrow": state(
                "solcast2", "1", attributes={"last_poll": NOW.isoformat(),
                                                "detailedForecast": solar_rows[24:]}),
            "sensor.open_spot_forecast_dk2_price_forecast_ml": state(
                "spot", "1", attributes={"last_poll": NOW.isoformat(), "stale": False,
                                          "includes_vat": True, "includes_tariffs": True,
                                          "predictions": [{"start": row["start"], "end": row["end"],
                                                           "price": row["import_price"]} for row in slots]}),
        }
        result = build_analysis_input(diagnostic(), states.get, now=NOW,
                                      timezone_name="Europe/Copenhagen")
        self.assertEqual(result["forecasts"]["solcast"]["quality"], "forecast")
        self.assertEqual(result["known_prices"]["stromligning"]["quality"], "published")
        self.assertEqual(result["known_prices"]["open_spot_forecast"]["quality"], "available")
        self.assertIn("open_spot_low", {fact["id"] for fact in result["facts"]})

    def test_rejects_stale_or_naive_plan_clock(self):
        stale = diagnostic(NOW - timedelta(minutes=21))
        with self.assertRaisesRegex(ValueError, "stale"):
            build_analysis_input(stale, lambda _: None, now=NOW,
                                 timezone_name="Europe/Copenhagen")
        with self.assertRaisesRegex(ValueError, "timezone"):
            build_analysis_input(diagnostic(), lambda _: None,
                                 now=datetime(2026, 12, 17), timezone_name="Europe/Copenhagen")

    def test_response_requires_valid_fact_references(self):
        response = {"status": "partial",
                    "headline": {"text": "Planen ser fornuftig ud", "fact_ids": ["charge"]},
                    "narrative": {"text": "HSEM venter med opladningen.", "fact_ids": ["charge"]},
                    "next_24h": [{"text": "Batteriet oplades i nat.", "fact_ids": ["charge"]}],
                    "ev_advice": {"text": "Ingen sikker ladeperiode endnu.", "fact_ids": ["charge"]},
                    "attention": [], "uncertainty": []}
        normalized = validate_response(response, {"charge"}, facts=[{"id": "charge", "value": "planned"}])
        self.assertEqual(normalized["narrative"], response["narrative"])
        response["next_24h"][0]["fact_ids"] = ["invented"]
        diagnostics = []
        normalized = validate_response(response, {"charge"}, diagnostics,
                                       facts=[{"id": "charge", "value": "planned"}])
        self.assertEqual(normalized["next_24h"], [])
        self.assertEqual(diagnostics[0]["field"], "next_24h[0]")
        self.assertEqual(diagnostics[0]["reason"], "unknown_fact_id")

    def test_invalid_ev_is_dropped_without_rejecting_grounded_core(self):
        response = {"status": "partial",
                    "headline": {"text": "Batteriet følger planen", "fact_ids": ["charge"]},
                    "narrative": {"text": "HSEM gemmer energi til den senere periode.", "fact_ids": ["charge"]},
                    "next_24h": [], "ev_advice": {"text": "Lad kl. 19:45", "fact_ids": ["charge"]},
                    "attention": [], "uncertainty": []}
        diagnostics = []
        result = validate_response(response, {"charge"}, diagnostics,
                                   facts=[{"id": "charge", "value": {"start": "2026-12-17T22:00:00+01:00"}}])
        self.assertIsNone(result["ev_advice"])
        self.assertEqual(result["narrative"]["text"], response["narrative"]["text"])
        self.assertEqual(diagnostics[0]["field"], "ev_advice")
        self.assertEqual(diagnostics[0]["reason"], "time_not_in_cited_facts")

    def test_core_diagnostic_reports_exact_field_reason_and_length(self):
        response = {"status": "ok",
                    "headline": {"text": "Kort", "fact_ids": ["charge"]},
                    "narrative": {"text": "x" * 1801, "fact_ids": ["charge"]},
                    "next_24h": [], "ev_advice": None, "attention": [], "uncertainty": []}
        with self.assertRaises(ValueError) as caught:
            validate_response(response, {"charge"}, facts=[{"id": "charge", "value": "ok"}])
        diagnostic = caught.exception.diagnostic()
        self.assertEqual(diagnostic["field"], "narrative")
        self.assertEqual(diagnostic["reason"], "text_too_long")
        self.assertEqual(diagnostic["actual_length"], 1801)
        self.assertEqual(diagnostic["limit"], 1800)

    def test_schema_and_validator_share_limits_and_nullable_ev(self):
        schema = schema_for_input({"facts": [{"id": "charge"}]})
        self.assertEqual(schema["$defs"]["narrative"]["properties"]["text"]["maxLength"], 1800)
        self.assertEqual(schema["$defs"]["ev_claim"]["properties"]["text"]["maxLength"], 700)
        self.assertEqual(schema["properties"]["next_24h"]["maxItems"], 8)
        self.assertEqual(schema["properties"]["ev_advice"]["anyOf"][1]["type"], "null")
        self.assertNotIn("uniqueItems", schema["$defs"]["narrative"]["properties"]["fact_ids"])

    def test_duplicate_fact_ids_remain_rejected_by_local_validator(self):
        response = {"status": "ok",
                    "headline": {"text": "Batteriet følger planen", "fact_ids": ["charge", "charge"]},
                    "narrative": {"text": "HSEM venter med opladningen.", "fact_ids": ["charge"]}}
        with self.assertRaises(ValueError) as caught:
            validate_response(response, {"charge"}, facts=[{"id": "charge", "value": "planned"}])
        self.assertEqual(caught.exception.diagnostic()["reason"], "duplicate_fact_ids")

    def test_response_rejection_diagnostics_are_specific_but_redacted(self):
        self.assertEqual(safe_response_error(ValueError("ungrounded ev_advice")),
                         "response_ungrounded_ev_advice")
        self.assertEqual(safe_response_error(ValueError("invalid narrative text")),
                         "response_invalid_narrative_text")
        self.assertEqual(safe_response_error(ValueError("OpenAI response is incomplete")),
                         "response_incomplete")
        unsafe = ValueError("raw model output and unit-test-secret must never persist")
        self.assertEqual(safe_response_error(unsafe), "response_invalid_unclassified")
        self.assertNotIn("unit-test-secret", safe_response_error(unsafe))

    def test_retry_policy_is_bounded_and_specific(self):
        self.assertTrue(response_retryable("response_ungrounded_ev_advice"))
        self.assertTrue(response_retryable("response_incomplete"))
        self.assertFalse(response_retryable("response_refusal"))
        self.assertTrue(transient_api_error("api_transport_error"))
        self.assertFalse(transient_api_error("api_authentication_failed"))
        self.assertEqual(retry_output_limit("response_incomplete"), 2000)
        self.assertEqual(retry_output_limit("response_invalid_json"), 1400)
        self.assertIn("fact_ids present", retry_instruction("response_ungrounded_narrative"))
        summary = retry_failure_summary("response_ungrounded_narrative", "api_server_error")
        self.assertIn("response_ungrounded_narrative", summary)
        self.assertIn("api_server_error", summary)
        self.assertNotIn("secret", retry_failure_summary("secret output", "api_server_error"))


class BudgetTests(unittest.TestCase):
    def test_reasoning_tokens_are_recorded_and_charged_once(self):
        cost, counts = usage_cost("gpt-6-luna", {
            "input_tokens": 1000, "output_tokens": 500,
            "output_tokens_details": {"reasoning_tokens": 300}, "total_tokens": 1500,
        })
        self.assertEqual(counts["reasoning_tokens"], 300)
        self.assertAlmostEqual(cost, 0.00035)

    def test_reservation_budget_daily_limit_and_persistence(self):
        ledger = UsageLedger()
        reservation, estimate = ledger.reserve("gpt-6-luna", 1000, NOW, 5)
        self.assertGreater(estimate, 0)
        record = ledger.settle(reservation, "gpt-6-luna", {
            "input_tokens": 1000, "output_tokens": 500,
            "output_tokens_details": {"reasoning_tokens": 200},
        }, NOW)
        self.assertAlmostEqual(record["cost"], 0.00035)
        self.assertEqual(UsageLedger(ledger.as_dict()).snapshot(NOW, 5)["reasoning_tokens_month"], 200)
        with self.assertRaises(BudgetError):
            ledger.reserve("gpt-6-luna", 1000, NOW + timedelta(hours=1), 5)
        self.assertGreater(maximum_call_reserve("gpt-6.2-sol", 12000), 0.02)

    def test_test_budget_is_separate_and_stops_before_cap(self):
        ledger = UsageLedger()
        for index in range(3):
            reservation, _ = ledger.reserve("gpt-6.2-sol", 1000, NOW + timedelta(minutes=index), 5,
                                            test=True, test_budget=0.1,
                                            enforce_schedule=False)
            ledger.settle(reservation, "gpt-6.2-sol", {
                "input_tokens": 1000, "output_tokens": 500,
                "output_tokens_details": {"reasoning_tokens": 200},
            }, NOW + timedelta(minutes=index))
        self.assertEqual(ledger.snapshot(NOW, 5, test=True, test_budget=0.1)["calls_today"], 3)
        self.assertGreater(ledger.snapshot(NOW, 5)["spent_usd"], 0)
        # Test-call reasoning is part of total monthly usage, but test calls
        # must not consume the ordinary daily analysis allowance.
        self.assertEqual(ledger.snapshot(NOW, 5)["reasoning_tokens_month"], 600)
        self.assertEqual(ledger.snapshot(NOW, 5)["calls_today"], 0)
        ordinary, _ = ledger.reserve("gpt-6.2-sol", 1000, NOW, 5)
        self.assertEqual(ledger.snapshot(NOW, 5)["calls_today"], 1)

    def test_legacy_comparison_calls_are_migrated_out_of_daily_counter(self):
        legacy = UsageLedger()
        for index in range(6):
            at = NOW + timedelta(minutes=index)
            reservation, _ = legacy.reserve("gpt-6-luna", 1000, at, 5,
                                             test=True, test_budget=1,
                                             enforce_schedule=False)
            legacy.settle(reservation, "gpt-6-luna", {
                "input_tokens": 100, "output_tokens": 50,
            }, at + timedelta(seconds=2))
        legacy_state = legacy.as_dict()
        legacy_state["calls"] = legacy_state.pop("test_calls")
        restored = UsageLedger(legacy_state)
        self.assertEqual(restored.snapshot(NOW, 5)["calls_today"], 0)
        self.assertEqual(restored.snapshot(NOW, 5, test=True)["calls_today"], 6)
        restored.reserve("gpt-6.2-sol", 1000, NOW + timedelta(minutes=10), 5)
        self.assertEqual(restored.snapshot(NOW, 5)["calls_today"], 1)

    def test_rejected_answer_still_has_settled_usage(self):
        ledger = UsageLedger()
        reservation, _ = ledger.reserve("gpt-6.2-sol", 1000, NOW, 5)
        ledger.settle(reservation, "gpt-6.2-sol", {
            "input_tokens": 100, "output_tokens": 50,
            "output_tokens_details": {"reasoning_tokens": 20},
        }, NOW)
        malformed = {"status": "ok", "headline": {"text": "Påstand uden gyldig kilde.",
                     "fact_ids": ["not-a-fact"]}}
        with self.assertRaises(ValueError):
            validate_response(malformed, {"real_fact"})
        state = ledger.as_dict()
        self.assertEqual(len(state["usage"]), 1)
        self.assertGreater(state["usage"][0]["cost"], 0)
        self.assertEqual(ledger.snapshot(NOW, 5)["reasoning_tokens_month"], 20)

    def test_retry_usage_counts_twice_but_as_one_daily_analysis(self):
        ledger = UsageLedger()
        first, _ = ledger.reserve("gpt-6.2-sol", 1000, NOW, 5,
                                  attempts=1, max_output_tokens=1400)
        ledger.settle(first, "gpt-6.2-sol", {"input_tokens": 100, "output_tokens": 40}, NOW)
        retry, _ = ledger.reserve("gpt-6.2-sol", 1200, NOW + timedelta(seconds=2), 5,
                                  enforce_schedule=False, attempts=1, max_output_tokens=2000,
                                  record_analysis=False)
        ledger.settle(retry, "gpt-6.2-sol", {"input_tokens": 120, "output_tokens": 60},
                      NOW + timedelta(seconds=3))
        snapshot = ledger.snapshot(NOW + timedelta(seconds=4), 5)
        self.assertEqual(snapshot["calls_today"], 1)
        self.assertAlmostEqual(snapshot["spent_usd"],
                               usage_cost("gpt-6.2-sol", {"input_tokens": 100, "output_tokens": 40})[0]
                               + usage_cost("gpt-6.2-sol", {"input_tokens": 120, "output_tokens": 60})[0])
        self.assertEqual(snapshot["api_attempts_month"], 2)
        self.assertTrue(all(row["usage_known"] for row in snapshot["recent_api_attempts"]))

    def test_attempt_diagnostics_keep_rejected_usage_and_unknown_transport_separate(self):
        ledger = UsageLedger()
        reservation, _ = ledger.reserve("gpt-6.2-sol", 1000, NOW, 5, manual=True)
        ledger.begin_attempt(reservation, NOW)
        ledger.settle(reservation, "gpt-6.2-sol", {
            "input_tokens": 100, "output_tokens": 80,
            "output_tokens_details": {"reasoning_tokens": 25},
        }, NOW + timedelta(seconds=1))
        ledger.mark_attempt(reservation, "rejected", diagnostics=[{
            "code": "response_invalid_narrative_text", "field": "narrative",
            "reason": "text_too_long", "actual_length": 1810, "limit": 1800,
        }])
        transport, _ = ledger.reserve("gpt-6.2-sol", 1000, NOW + timedelta(minutes=15), 5,
                                      enforce_schedule=False, record_analysis=False)
        ledger.begin_attempt(transport, NOW + timedelta(minutes=15))
        ledger.fail(transport, uncertain=True, error_code="api_transport_error")
        snapshot = UsageLedger(ledger.as_dict()).snapshot(NOW + timedelta(minutes=16), 5)
        attempts = snapshot["recent_api_attempts"]
        self.assertEqual(attempts[-2]["status"], "rejected")
        self.assertEqual(attempts[-2]["reasoning_tokens"], 25)
        self.assertEqual(attempts[-2]["diagnostics"][0]["actual_length"], 1810)
        self.assertEqual(attempts[-1]["status"], "failed_usage_unknown")
        self.assertIsNone(attempts[-1]["cost_usd"])

    def test_comparison_reserve_uses_single_bounded_attempt(self):
        ledger = UsageLedger()
        _, reserve = ledger.reserve("gpt-6.2-sol", 12000, NOW, 5,
                                    test=True, test_budget=1,
                                    enforce_schedule=False, attempts=1,
                                    max_output_tokens=450)
        self.assertAlmostEqual(reserve, maximum_call_reserve(
            "gpt-6.2-sol", 12000, max_output_tokens=450, attempts=1))

    def test_invalid_usage_keeps_conservative_reservation(self):
        ledger = UsageLedger()
        reservation, _ = ledger.reserve("gpt-6-luna", 1000, NOW, 5)
        with self.assertRaises(ValueError):
            ledger.settle(reservation, "gpt-6-luna", {"input_tokens": 1}, NOW)
        self.assertIn(reservation, ledger.reservations)


class ComparisonFixtureTests(unittest.TestCase):
    def test_three_scenarios_are_marked_and_structurally_suitable(self):
        from pathlib import Path
        scenarios = json.loads((Path(__file__).parents[1] / "custom_components" / "aea_passiv"
                                / "comparison_scenarios.json").read_text(encoding="utf-8"))
        self.assertEqual(len(scenarios), 3)
        self.assertTrue(all(item["provenance"] == "synthetic_test_only" for item in scenarios))
        self.assertTrue(all(item.get("facts") for item in scenarios))
        self.assertIn("missing", {fact["id"] for fact in scenarios[2]["facts"]})


class FakeResponse:
    status = 200

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return False

    async def json(self, content_type=None):
        return {"id": "resp-test", "model": "gpt-6-luna", "status": "completed",
                "output": [{"type": "message", "content": [{"type": "output_text",
                    "text": json.dumps({"status": "ok"})}]}],
                "usage": {"input_tokens": 20, "output_tokens": 10,
                          "output_tokens_details": {"reasoning_tokens": 4}}}


class FakeSession:
    aea_timeout = object()

    def __init__(self):
        self.calls = []

    def post(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return FakeResponse()


class Fake400Response(FakeResponse):
    status = 400

    async def json(self, content_type=None):
        return {"error": {"message": "Invalid schema: 'uniqueItems' is not permitted; fixture-key",
                           "type": "invalid_request_error", "param": "text.format.schema",
                           "code": "invalid_json_schema"}}


class Fake400Session(FakeSession):
    def post(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return Fake400Response()


class OpenAIClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_responses_api_request_is_schema_constrained_and_not_stored(self):
        session = FakeSession()
        result = await request_analysis(session, "fixture-key", "gpt-6-luna", {"facts": [{"id":"charge"}]},
                                        max_output_tokens=450, max_attempts=1,
                                        instructions="blind test instructions")
        self.assertEqual(result["response_id"], "resp-test")
        self.assertEqual(result["usage"]["output_tokens_details"]["reasoning_tokens"], 4)
        body = session.calls[0][1]["json"]
        self.assertFalse(body["store"])
        self.assertTrue(body["text"]["format"]["strict"])
        refs=body["text"]["format"]["schema"]["$defs"]["narrative"]["properties"]["fact_ids"]
        self.assertEqual(refs["items"]["enum"],["charge"])
        self.assertEqual((refs["minItems"],refs["maxItems"]),(1,6))
        self.assertEqual(body["model"], "gpt-6-luna")
        self.assertEqual(body["max_output_tokens"], 450)
        self.assertEqual(body["instructions"], "blind test instructions")
        self.assertEqual(session.calls[0][1]["headers"]["Authorization"], "Bearer fixture-key")

    async def test_http_400_keeps_only_safe_schema_diagnostic(self):
        session = Fake400Session()
        with self.assertRaises(OpenAIRequestError) as caught:
            await request_analysis(session, "fixture-key", "gpt-6-luna", {"facts": [{"id": "charge"}]},
                                   max_attempts=1)
        self.assertEqual(caught.exception.code, "api_http_400")
        self.assertEqual(caught.exception.diagnostic, {
            "code": "invalid_json_schema", "field": "text.format.schema",
            "reason": "unsupported_schema_keyword:uniqueItems"})
        self.assertNotIn("fixture-key", json.dumps(caught.exception.diagnostic))

if __name__ == "__main__":
    unittest.main()
