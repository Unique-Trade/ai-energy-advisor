"""HA orchestration for the read-only AEA advisor."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
import json
import logging
from pathlib import Path
import secrets
import time
from zoneinfo import ZoneInfo

from homeassistant.core import callback, SupportsResponse
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import (
    async_track_state_change_event,
    async_track_time_change,
)
from homeassistant.helpers.storage import Store

from .advisor import (
    INSTRUCTIONS, MAX_INPUT_BYTES, MAX_OUTPUT_TOKENS, MAX_FACTS, MODELS, ResponseValidationError, schema_for_input,
    build_analysis_input, response_retryable, retry_instruction,
    retry_failure_summary, retry_output_limit, safe_response_error,
    transient_api_error, validate_response,
)
from .budget import BudgetError, UsageLedger
from .solar_history import SolarHistory
from .collector import utc_now
from .dynamics import snapshot, changes, expires, same_day_success
from .const import DOMAIN, EXPORT, HSEM, WORK_MODE
from .openai_client import OpenAIRequestError, request_analysis

LOG = logging.getLogger(__name__)
SIGNAL_UPDATE = f"{DOMAIN}_advice_updated"
STORAGE_KEY = f"{DOMAIN}.advisor"
COMPARISON_KEY_STORE = f"{DOMAIN}.comparison_model_key"
MAX_MONTHLY_BUDGET_USD = 9.0
BRIEFING_HOURS = (6, 10, 14, 18, 22)
SCHEDULED_REASONS = tuple(f"slot_{hour:02d}" for hour in BRIEFING_HOURS)
COMPARISON_BUDGET_USD = 1.0
COMPARISON_OUTPUT_TOKENS = 450
COMPARISON_MODELS = ("gpt-6-luna", "gpt-6.2-sol")
COMPARISON_INSTRUCTIONS = INSTRUCTIONS + "\nDette er en blind modeltest. Svar kort: headline højst én sætning, narrative højst tre korte sætninger, højst to punkter i hver liste. Hvis provenance er synthetic_test_only, gør tydeligt opmærksom på, at det er et syntetisk eksempel og ikke aktuelle husdata. Brug kun de medsendte fact-id'er."
EV_STATUS = "binary_sensor.ev_hsem_charging_status"


def _load_comparison_scenarios():
    """Read bundled fixtures off the Home Assistant event loop."""
    path = Path(__file__).with_name("comparison_scenarios.json")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, list) or not all(isinstance(item, dict) for item in data):
        raise ValueError("Invalid comparison scenario structure")
    return data


class AdvisorRuntime:
    def __init__(self, hass, entry):
        self.hass = hass
        self.entry = entry
        self.store = Store(hass, 1, STORAGE_KEY)
        self.comparison_key_store = Store(hass, 1, COMPARISON_KEY_STORE)
        self.http = async_get_clientsession(hass)
        self.zone = ZoneInfo(hass.config.time_zone)
        self.solar_history = SolarHistory(hass, self.zone)
        self.ledger = UsageLedger()
        self.last_success = None
        self.status = "starting"
        self.last_error = None
        self.last_validation_diagnostics = []
        self.comparison = None
        self.comparison_model_key = None
        self.comparison_revealed = False
        self.comparison_scenarios = []
        self.unsubscribers = []
        self.debounce_task = None
        self.call_lock = asyncio.Lock()
        self.started = False
        self.scheduled_success = {}
        self.auto_last_at = None
        self.plan_changed_since_analysis = False

    async def async_start(self):
        try:
            self.comparison_scenarios = await self.hass.async_add_executor_job(
                _load_comparison_scenarios)
        except (OSError, ValueError, TypeError) as err:
            LOG.error("Unable to load blind comparison scenarios: %s", type(err).__name__)
            self.comparison_scenarios = []
        saved = await self.store.async_load() or {}
        self.ledger = UsageLedger(saved.get("ledger"))
        self.scheduled_success = {k: v for k, v in (saved.get("scheduled_success") or {}).items()
                                  if k in SCHEDULED_REASONS and isinstance(v, str)} \
            if isinstance(saved.get("scheduled_success"), dict) else {}
        self.auto_last_at = saved.get("auto_last_at")
        last = saved.get("last_success")
        self.last_success = last if isinstance(last, dict) else None
        if "successful_calls" not in (saved.get("ledger") or {}):
            self.ledger.migrate_success_history(self.last_success)
        self.last_error = saved.get("last_error") if isinstance(saved.get("last_error"), str) else None
        saved_diagnostics = saved.get("last_validation_diagnostics")
        self.last_validation_diagnostics = saved_diagnostics[-12:] if isinstance(saved_diagnostics, list) else []
        comparison = saved.get("comparison")
        self.comparison = comparison if isinstance(comparison, dict) else None
        private = await self.comparison_key_store.async_load() or {}
        model_key = private.get("model_key")
        self.comparison_model_key = model_key if isinstance(model_key, dict) else None
        self.comparison_revealed = bool(private.get("revealed", False))
        if self.comparison and self.comparison.get("status") == "running":
            self.comparison["status"] = "interrupted_after_restart"
            self.comparison["last_error"] = "HA genstartede under sammenligningen; testen genoptages ikke automatisk."
            await self._save()
        self.status = saved.get("status") or ("response_rejected" if self.last_error else "ready" if self.last_success else "waiting_for_first_analysis")
        if self.status == "running":
            self.status = "interrupted_after_restart"
            self.last_error = "Analyse afbrudt af genstart. Budgetreservation bevares."

        self.unsubscribers.extend([
            *[async_track_time_change(self.hass, self._scheduled_briefing,
                                      hour=hour, minute=0, second=0)
              for hour in BRIEFING_HOURS],
            async_track_state_change_event(self.hass, [WORK_MODE], self._state_changed),
        ])
        self.hass.services.async_register(DOMAIN, "generate_analysis", self.async_manual_generate)
        self.hass.services.async_register(DOMAIN, "run_model_comparison", self.async_run_model_comparison)
        self.hass.services.async_register(DOMAIN, "reveal_model_comparison", self.async_reveal_model_comparison)
        self.hass.services.async_register(DOMAIN, "solar_history", self.async_solar_history,
                                          supports_response=SupportsResponse.ONLY)
        self.started = True

    async def async_stop(self):
        if not self.started:
            return
        for unsubscribe in self.unsubscribers:
            unsubscribe()
        self.unsubscribers.clear()
        if self.debounce_task:
            self.debounce_task.cancel()
            self.debounce_task = None
        if self.hass.services.has_service(DOMAIN, "generate_analysis"):
            self.hass.services.async_remove(DOMAIN, "generate_analysis")
        for service in ("run_model_comparison", "reveal_model_comparison", "solar_history"):
            if self.hass.services.has_service(DOMAIN, service):
                self.hass.services.async_remove(DOMAIN, service)
        self.started = False

    async def async_solar_history(self, call):
        # Authenticated HA action; the caller cannot specify a path or date range.
        if call.data:
            from homeassistant.exceptions import HomeAssistantError
            raise HomeAssistantError("Denne læsefunktion modtager ingen parametre")
        return await self.solar_history.get(utc_now())

    def _options(self):
        options = self.entry.options
        return {
            "api_key": options.get("api_key") if "api_key" in options else self.entry.data.get("api_key"),
            "model": options.get("model", "gpt-6.2-sol"),
            "monthly_budget_usd": min(MAX_MONTHLY_BUDGET_USD,
                                      max(0.1, float(options.get("monthly_budget_usd", MAX_MONTHLY_BUDGET_USD)))),
            "analysis_enabled": bool(options.get("analysis_enabled", False)),
        }

    @callback
    def _scheduled_briefing(self, now):
        reason = f"slot_{now.hour:02d}"
        if self._auto_allowed(reason):
            self.hass.async_create_task(self.async_generate(reason))

    def _auto_allowed(self, reason):
        now = utc_now().astimezone(self.zone)
        if reason not in SCHEDULED_REASONS:
            return False
        if not self._options()["analysis_enabled"] or self.call_lock.locked():
            return False
        if same_day_success(self.scheduled_success.get(reason), now):
            return False
        from .quality import aware
        previous = aware(self.auto_last_at)
        if previous is not None and now - previous < timedelta(minutes=30):
            return False
        try:
            self.ledger.check_schedule(now, max_daily=6, min_interval_hours=3)
        except BudgetError:
            return False
        return True

    @callback
    def _state_changed(self, event):
        if event.data.get("entity_id") != WORK_MODE:
            return
        now = utc_now()
        delta = changes((self.last_success or {}).get("plan_snapshot"),
                        snapshot(self.hass.states.get(WORK_MODE), now), now)
        changed = bool(delta and delta["material"])
        if changed != self.plan_changed_since_analysis:
            self.plan_changed_since_analysis = changed
            self._notify()

    @callback
    def _debounce(self, reason):
        if self.debounce_task and not self.debounce_task.done():
            return
        self.debounce_task = self.hass.async_create_task(self._debounced_generate(reason))

    async def _debounced_generate(self, reason):
        try:
            await asyncio.sleep(60)
            if self._auto_allowed(reason):
                await self.async_generate(reason)
        except asyncio.CancelledError:
            raise
        finally:
            self.debounce_task = None

    async def async_manual_generate(self, call):
        await self.async_generate("manual")

    async def async_run_model_comparison(self, call):
        if self.comparison and self.comparison.get("attempted"):
            return
        if not hasattr(self, "comparison_lock"):
            self.comparison_lock = asyncio.Lock()
        if self.comparison_lock.locked():
            return
        async with self.comparison_lock:
            await self._run_model_comparison()

    async def _run_model_comparison(self):
        opts = self._options()
        if not opts["api_key"]:
            self.comparison = {"attempted": False, "status": "api_key_required",
                               "last_error": "Tilføj OpenAI-nøglen under AEA-indstillinger før testen.",
                               "completed_calls": 0, "scenarios": []}
            await self._save()
            self._notify()
            return

        model_a, model_b = secrets.SystemRandom().sample(COMPARISON_MODELS, 2)
        self.comparison_model_key = {"model_a": model_a, "model_b": model_b}
        self.comparison_revealed = False
        await self.comparison_key_store.async_save({"model_key": self.comparison_model_key,
                                                    "revealed": False})
        self.comparison = {"attempted": True, "status": "running", "started_at": utc_now().isoformat(),
                           "completed_calls": 0, "call_limit": 6,
                           "test_budget_usd": COMPARISON_BUDGET_USD,
                           "monthly_budget_usd": opts["monthly_budget_usd"],
                           "scenarios": [], "last_error": None}
        await self._save()
        self._notify()

        if not self.comparison_scenarios:
            self.comparison = {"attempted": False, "status": "scenario_data_error",
                               "last_error": "Scenariedata kunne ikke indlæses.",
                               "completed_calls": 0, "scenarios": []}
            await self._save()
            self._notify()
            return
        scenarios = [dict(item) for item in self.comparison_scenarios]
        # Prefer one fresh real snapshot for the winter scenario when it contains
        # both charge and discharge activity; otherwise retain the marked fixture.
        try:
            diagnostic = await self.hass.services.async_call(
                HSEM, EXPORT, {"write_file": False}, blocking=True, return_response=True)
            live = build_analysis_input(diagnostic, self.hass.states.get, now=utc_now(),
                                        timezone_name=self.hass.config.time_zone)
            if (live.get("quality", {}).get("overall") == "complete"
                    and live.get("hsem_plan", {}).get("charge_windows")
                    and (live.get("hsem_plan", {}).get("energy_totals_kwh", {}).get(
                        "battery_discharge_kwh") or 0) > 0):
                live["scenario_id"] = "winter-live-ha"
                live["provenance"] = "live_home_assistant_snapshot"
                scenarios[0] = live
        except Exception:
            # The comparison remains useful with its explicitly synthetic fixture.
            pass

        for scenario in scenarios:
            row = {"scenario_id": scenario.get("scenario_id"),
                   "provenance": scenario.get("provenance"), "model_a": None, "model_b": None}
            self.comparison["scenarios"].append(row)
            for label, model in (("model_a", model_a), ("model_b", model_b)):
                payload = json.dumps(scenario, ensure_ascii=False, separators=(",", ":"))
                request_bytes = len((COMPARISON_INSTRUCTIONS + payload).encode("utf-8")) + 4096
                now = utc_now()
                try:
                    reservation, _ = self.ledger.reserve(
                        model, request_bytes, now.astimezone(self.zone), opts["monthly_budget_usd"],
                        test=True, test_budget=COMPARISON_BUDGET_USD, enforce_schedule=False,
                        attempts=1, max_output_tokens=COMPARISON_OUTPUT_TOKENS)
                except BudgetError as err:
                    self.comparison["status"] = "budget_stopped"
                    self.comparison["last_error"] = err.code
                    break
                await self._save()
                started = time.monotonic()
                self.ledger.begin_attempt(reservation, utc_now())
                await self._save()
                try:
                    response = await request_analysis(
                        self.http, opts["api_key"], model, scenario,
                        max_output_tokens=COMPARISON_OUTPUT_TOKENS, max_attempts=1,
                        instructions=COMPARISON_INSTRUCTIONS)
                except OpenAIRequestError as err:
                    self.ledger.fail(reservation, uncertain=err.uncertain, error_code=err.code)
                    self.comparison["status"] = "stopped_on_api_error"
                    self.comparison["last_error"] = err.code
                    await self._save()
                    break
                elapsed_ms = round((time.monotonic() - started) * 1000)
                usage = response.get("usage", {})
                try:
                    usage_record = self.ledger.settle(reservation, model, usage, utc_now())
                    valid_ids = {item["id"] for item in scenario.get("facts", [])}
                    if response.get("response_error"):
                        raise ResponseValidationError("$", str(response["response_error"]),
                                                      code=str(response["response_error"]))
                    validation_diagnostics = []
                    result = validate_response(response.get("result"), valid_ids,
                                               validation_diagnostics, facts=scenario.get("facts", []),
                                               timezone_name="Europe/Copenhagen")
                    self.ledger.mark_attempt(reservation,
                        "accepted_with_optional_drops" if validation_diagnostics else "accepted",
                        diagnostics=validation_diagnostics)
                    self.last_validation_diagnostics.extend(
                        {"attempt": self.comparison["completed_calls"] + 1, **item}
                        for item in validation_diagnostics)
                    row[label] = {"result": result,
                                  "token_usage": {key: value for key, value in usage_record.items()
                                                  if key not in ("model", "month", "at", "test")},
                                  "cost_usd": usage_record["cost"], "latency_ms": elapsed_ms}
                except Exception as err:
                    if reservation in self.ledger.reservations:
                        self.ledger.fail(reservation, uncertain=True,
                                         error_code=safe_response_error(err))
                    diagnostic = (err.diagnostic() if hasattr(err, "diagnostic") else
                                  {"code": safe_response_error(err), "field": "$",
                                   "reason": "response_validation_failed"})
                    diagnostic = {"attempt": self.comparison["completed_calls"] + 1, **diagnostic}
                    self.last_validation_diagnostics.append(diagnostic)
                    self.ledger.mark_attempt(reservation, "rejected", diagnostics=[diagnostic])
                    row[label] = {"error": "response_rejected", "latency_ms": elapsed_ms,
                                  "token_usage": usage if isinstance(usage, dict) else {}}
                    self.comparison["last_error"] = "Et svar kunne ikke valideres; øvrige testkald fortsætter."
                self.comparison["completed_calls"] += 1
                await self._save()
                self._notify()
            if self.comparison["status"] != "running":
                break

        if self.comparison["status"] == "running":
            self.comparison["status"] = "complete" if self.comparison["completed_calls"] == 6 else "incomplete"
        self.comparison["finished_at"] = utc_now().isoformat()
        await self._save()
        self._notify()

    async def async_reveal_model_comparison(self, call):
        if not self.comparison or not self.comparison.get("attempted") or not self.comparison_model_key:
            return
        self.comparison_revealed = True
        await self.comparison_key_store.async_save({"model_key": self.comparison_model_key, "revealed": True})
        self._notify()

    async def async_generate(self, reason: str):
        if reason != "manual" and not self._auto_allowed(reason):
            return
        # A blind comparison is the only permitted API activity before the
        # owner chooses a model. This guard also covers manual service calls.
        if not self._options()["analysis_enabled"]:
            self.status = "awaiting_model_choice"
            self.last_error = "Almindelige AI-analyser afventer modelvalget efter den blinde test."
            await self._save()
            self._notify()
            return
        if self.call_lock.locked():
            return
        async with self.call_lock:
            opts = self._options()
            model = opts["model"]
            api_key = opts["api_key"]
            if not api_key:
                self.status = "api_key_required"
                self.last_error = "Tilføj OpenAI-nøglen under AEA-indstillinger for at aktivere analyse."
                await self._save()
                self._notify()
                return
            if model not in MODELS:
                self.status = "configuration_error"
                self.last_error = "Den valgte model understøttes ikke."
                await self._save()
                self._notify()
                return
            try:
                self.ledger.check_schedule(utc_now().astimezone(self.zone), manual=reason == "manual",
                                            max_daily=6, min_interval_hours=3)
            except BudgetError as err:
                self.status = err.code
                self.last_error = self._budget_message(err.code, manual=reason=="manual")
                await self._save()
                self._notify()
                return
            self.status = "running"
            self.last_error = None
            self.last_validation_diagnostics = []
            if reason != "manual":
                self.auto_last_at=utc_now().isoformat()
                await self._save()
            self._notify()
            try:
                diagnostic = await self.hass.services.async_call(
                    HSEM, EXPORT, {"write_file": False}, blocking=True, return_response=True)
                now = utc_now()
                analysis_input = build_analysis_input(
                    diagnostic, self.hass.states.get, now=now,
                    timezone_name=self.hass.config.time_zone)
                from types import SimpleNamespace
                raw_slots = diagnostic.get("planner_output",{}).get("slots",[]) if isinstance(diagnostic,dict) else []
                current_plan = snapshot(SimpleNamespace(state="plan",last_reported=now,attributes={"hourly_recommendations":raw_slots}), now)
                # Narrative briefings are rolling accounts, not reports about
                # changes since the previous AI call. Keep the archived plan and
                # comparison helpers available for AEA 1.3B, but omit prior prose.
                history = await self.solar_history.get(now)
                for k, day in history["days"].items():
                    comparison = day.get("comparison")
                    if comparison and len(analysis_input["facts"]) < MAX_FACTS:
                        fact = {"id":"solar_history_"+k.replace("-",""),"kind":"historical_comparison",
                                "label":"Historisk Solcast vs. målt DC-produktion (samme periode)", "value":comparison}
                        analysis_input["facts"].append(fact)
                        if len(json.dumps(analysis_input,ensure_ascii=False,separators=(",",":")).encode()) > MAX_INPUT_BYTES:
                            analysis_input["facts"].pop()
                schema_for_input(analysis_input)
                request_bytes = len((INSTRUCTIONS + json.dumps(
                    analysis_input, ensure_ascii=False, separators=(",", ":"))).encode("utf-8")) + 4096
                if request_bytes > MAX_INPUT_BYTES + 12_000:
                    raise ValueError("analysis_input_too_large")
            except Exception as err:
                self.status = "data_unavailable"
                self.last_error = self._safe_reason(err)
                await self._save()
                self._notify()
                return

            try:
                reservation, _ = self.ledger.reserve(
                    model, request_bytes, now.astimezone(self.zone), opts["monthly_budget_usd"],
                    enforce_schedule=(reason != "comparison"), max_daily=6,
                    min_interval_hours=3, attempts=1, max_output_tokens=MAX_OUTPUT_TOKENS, manual=reason=="manual")
            except BudgetError as err:
                self.status = err.code
                self.last_error = self._budget_message(err.code, manual=reason=="manual")
                await self._save()
                self._notify()
                return
            await self._save()
            attempt_code = None
            first_error_code = None
            for attempt in range(2):
                attempt_tokens = retry_output_limit(attempt_code) if attempt else MAX_OUTPUT_TOKENS
                attempt_instructions = (INSTRUCTIONS if attempt == 0 else
                                        INSTRUCTIONS + "\n" + retry_instruction(attempt_code))
                if attempt:
                    retry_bytes = len((attempt_instructions + json.dumps(
                        analysis_input, ensure_ascii=False, separators=(",", ":"))).encode("utf-8")) + 4096
                    try:
                        reservation, _ = self.ledger.reserve(
                            model, retry_bytes, utc_now().astimezone(self.zone),
                            opts["monthly_budget_usd"], enforce_schedule=False,
                            attempts=1, max_output_tokens=attempt_tokens,
                            record_analysis=False)
                    except BudgetError:
                        self.status = "response_rejected"
                        self.last_error = retry_failure_summary(
                            first_error_code or "response_invalid_unclassified",
                            "response_retry_budget_exhausted")
                        await self._save()
                        break
                    await self._save()
                try:
                    self.ledger.begin_attempt(reservation, utc_now())
                    await self._save()
                    response = await request_analysis(
                        self.http, api_key, model, analysis_input,
                        max_output_tokens=attempt_tokens, max_attempts=1,
                        instructions=attempt_instructions)
                    usage_record = self.ledger.settle(
                        reservation, model, response.get("usage", {}), utc_now())
                    await self._save()
                    if response.get("response_error"):
                        raise ResponseValidationError("$", str(response["response_error"]),
                                                      code=str(response["response_error"]))
                    valid_ids = {item["id"] for item in analysis_input["facts"]}
                    validation_diagnostics = []
                    result = validate_response(response.get("result"), valid_ids,
                                               validation_diagnostics, facts=analysis_input["facts"],
                                               timezone_name=analysis_input.get("timezone", self.zone.key))
                    self.last_validation_diagnostics.extend(
                        {"attempt": attempt + 1, **item} for item in validation_diagnostics)
                    self.ledger.mark_attempt(
                        reservation,
                        "accepted_with_optional_drops" if validation_diagnostics else "accepted",
                        diagnostics=validation_diagnostics)
                    self.last_success = {
                        "result": result,
                        "plan_snapshot": current_plan,
                        "valid_until": expires(result, analysis_input["facts"], now),
                        "advisor_version": "1.3.2",
                        "generated_at": utc_now().isoformat(),
                        "analysis_input_at": analysis_input["generated_at"],
                        "model": model,
                        "reason": reason,
                        "response_id": response.get("response_id"),
                        "usage": usage_record,
                        "quality": analysis_input["quality"],
                    }
                    self.ledger.mark_success(utc_now().astimezone(self.zone))
                    delta=changes(current_plan,snapshot(self.hass.states.get(WORK_MODE),utc_now()),utc_now())
                    self.plan_changed_since_analysis=bool(delta and delta["material"])
                    if reason in SCHEDULED_REASONS:
                        self.scheduled_success[reason] = utc_now().isoformat()
                    self.status = "fresh"
                    self.last_error = None
                    await self._save()
                    break
                except OpenAIRequestError as err:
                    self.ledger.fail(reservation, uncertain=err.uncertain, error_code=err.code)
                    if err.diagnostic:
                        self.ledger.mark_attempt(
                            reservation, "failed_usage_unknown",
                            diagnostics=[err.diagnostic], error_code=err.code)
                    if attempt == 0 and transient_api_error(err.code):
                        attempt_code = err.code
                        first_error_code = err.code
                        await asyncio.sleep(1)
                        continue
                    self.status = err.code
                    self.last_error = (retry_failure_summary(first_error_code, err.code)
                                       if attempt and first_error_code else self._error_message(err.code))
                    await self._save()
                    break
                except Exception as err:
                    # Usage is settled before validation; transport uncertainty is
                    # reserved conservatively if no usage could be recorded.
                    if reservation in self.ledger.reservations:
                        self.ledger.fail(reservation, uncertain=True,
                                         error_code=safe_response_error(err))
                    code = safe_response_error(err)
                    diagnostic = (err.diagnostic() if hasattr(err, "diagnostic") else
                                  {"code": code, "field": "$",
                                   "reason": "response_validation_failed"})
                    self.last_validation_diagnostics.append({"attempt": attempt + 1, **diagnostic})
                    self.ledger.mark_attempt(reservation, "rejected", diagnostics=[diagnostic])
                    if attempt == 0 and response_retryable(code):
                        attempt_code = code
                        first_error_code = code
                        await asyncio.sleep(1)
                        continue
                    self.status = "response_rejected"
                    if attempt and first_error_code:
                        self.last_error = retry_failure_summary(first_error_code, code)
                    else:
                        self.last_error = (code if code != "response_invalid_unclassified"
                                           else "Data eller svar kunne ikke valideres.")
                    await self._save()
                    break
            self._notify()

    async def _save(self):
        await self.store.async_save({"ledger": self.ledger.as_dict(),
                                     "last_success": self.last_success,
                                     "last_error": self.last_error,
                                     "status": self.status,
                                     "comparison": self.comparison,
                                     "scheduled_success": self.scheduled_success, "auto_last_at":self.auto_last_at,
                                     "last_validation_diagnostics": self.last_validation_diagnostics})

    def _notify(self):
        from homeassistant.helpers.dispatcher import async_dispatcher_send
        async_dispatcher_send(self.hass, SIGNAL_UPDATE)

    @staticmethod
    def _safe_reason(error):
        text = str(error)
        if text.startswith("HSEM plan") or text.startswith("analysis") or text.startswith("compact"):
            return text[:200]
        code = safe_response_error(error)
        if code != "response_invalid_unclassified":
            return code
        return "Data eller svar kunne ikke valideres."

    @staticmethod
    def _error_message(code):
        return {
            "api_key_missing": "OpenAI-nøgle mangler.",
            "rate_limited": "OpenAI har midlertidigt begrænset kaldet.",
            "api_authentication_failed": "OpenAI-nøglen blev afvist; kontrollér AEA-indstillingerne.",
            "api_transport_error": "Forbindelsen til OpenAI fejlede; budgetreservationen beholdes forsigtigt.",
            "api_server_error": "OpenAI-tjenesten svarede ikke efter ét genforsøg.",
        }.get(code, "OpenAI-kaldet fejlede; seneste gyldige analyse bevares.")

    @staticmethod
    def _budget_message(code, *, manual=False):
        return {
            "monthly_budget_exhausted": "Det lokale månedlige API-budget er nået.",
            "daily_call_limit": "Dagens grænse på seks godkendte analyser er nået.",
            "daily_attempt_limit": "Dagens sikkerhedsgrænse på otte analyseforsøg er nået.",
            "minimum_interval": ("Der skal gå mindst 15 minutter mellem manuelle analyseforsøg." if manual else "Der skal gå mindst tre timer mellem automatiske analyseforsøg."),
        }.get(code, "API-kaldet blev stoppet af budgetkontrollen.")

    def view(self):
        now = utc_now().astimezone(self.zone)
        summary = self.ledger.snapshot(now, self._options()["monthly_budget_usd"])
        result = self.last_success
        age_hours = None
        if result:
            stamp = datetime.fromisoformat(result["generated_at"])
            age_hours = max(0, (now - stamp.astimezone(self.zone)).total_seconds() / 3600)
        if result and age_hours is not None and age_hours >= 4:
            freshness = "stale"
        elif result and age_hours is not None and age_hours >= 2:
            freshness = "aging"
        elif result:
            freshness = "fresh"
        else:
            freshness = "none"
        return {"status": self.status, "freshness": freshness,
                "previous_analysis": bool(result and (self.status not in {"fresh","ready"} or freshness != "fresh" or self.plan_changed_since_analysis)), "plan_changed_since_analysis":self.plan_changed_since_analysis, "last_error": self.last_error,
                "last_success": result, "age_hours": round(age_hours, 1) if age_hours is not None else None,
                "last_validation_diagnostics": self.last_validation_diagnostics,
                "budget": summary,
                "comparison": self.comparison,
                "comparison_model_key": self.comparison_model_key if self.comparison_revealed else None,
                "comparison_revealed": self.comparison_revealed}
