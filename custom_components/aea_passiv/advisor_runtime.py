"""Simple read-only orchestration for the five daily AEA briefings."""
from __future__ import annotations

import asyncio
from datetime import datetime
import json
import logging
from zoneinfo import ZoneInfo

from homeassistant.core import SupportsResponse, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_track_time_change
from homeassistant.helpers.storage import Store

from .advisor import MODEL_ID, build_analysis_input, build_fallback_analysis_input
from .collector import utc_now
from .const import DOMAIN, EXPORT, HSEM
from .openai_client import OpenAIRequestError, request_analysis
from .solar_history import SolarHistory

LOG = logging.getLogger(__name__)
SIGNAL_UPDATE = f"{DOMAIN}_advice_updated"
STORAGE_KEY = f"{DOMAIN}.advisor"
BRIEFING_HOURS = (6, 10, 14, 18, 22)
SCHEDULED_REASONS = tuple(f"slot_{hour:02d}" for hour in BRIEFING_HOURS)


def compact_briefing_input(analysis: dict, solar_history: dict | None = None) -> dict:
    """Keep the prompt focused on current energy, prices and HSEM's 24h plan."""
    plan = dict(analysis.get("hsem_plan") or {})
    # The briefing discusses the plan and price windows, not calculated cost sums.
    plan.pop("estimated_total_cost_dkk", None)
    history = {"status": (solar_history or {}).get("status"), "days": {}}
    for day, row in ((solar_history or {}).get("days") or {}).items():
        if not isinstance(row, dict):
            continue
        forecast = row.get("forecast") if isinstance(row.get("forecast"), dict) else None
        production = row.get("production") if isinstance(row.get("production"), dict) else None
        comparison = row.get("comparison") if isinstance(row.get("comparison"), dict) else None
        history["days"][day] = {
            "forecast_kwh": forecast.get("total_kwh") if forecast else None,
            "forecast_captured_at": forecast.get("captured_at") if forecast else None,
            "measured_dc_kwh": production.get("total_kwh") if production else None,
            "measured_through": production.get("cutoff") if production else None,
            "measured_complete": production.get("complete") if production else None,
            "forecast_vs_measured": comparison,
        }
    result = {
        "local_time": analysis.get("local_time"),
        "horizon_end": analysis.get("horizon_end"),
        "data_quality": analysis.get("quality"),
        "current_measurements": analysis.get("measured"),
        "hsem_status": analysis.get("hsem_status"),
        "solar_forecast": analysis.get("forecasts"),
        "published_prices": analysis.get("known_prices"),
        "hsem_plan_next_24h": plan,
        "heatmap_hourly_prices": analysis.get("heatmap_hourly_prices"),
        "charge_price_examples": analysis.get("charge_price_examples"),
        "recent_solar_history": history,
    }
    return result


def briefing_text(success: dict | None) -> str | None:
    """Read both the new plain-text result and the stored 1.3.x format."""
    if not isinstance(success, dict):
        return None
    result = success.get("result")
    if isinstance(result, str):
        return result
    # Keep the last 1.3.x briefing visible across the upgrade until 1.4 succeeds.
    if isinstance(result, dict):
        narrative = result.get("narrative")
        if isinstance(narrative, dict) and isinstance(narrative.get("text"), str):
            return narrative["text"]
        headline = result.get("headline")
        if isinstance(headline, dict) and isinstance(headline.get("text"), str):
            return headline["text"]
    return None


class AdvisorRuntime:
    def __init__(self, hass, entry):
        self.hass = hass
        self.entry = entry
        self.store = Store(hass, 1, STORAGE_KEY)
        self.http = async_get_clientsession(hass)
        self.zone = ZoneInfo(hass.config.time_zone)
        self.solar_history = SolarHistory(hass, self.zone)
        self.last_success = None
        self.status = "starting"
        self.last_error = None
        self.scheduled_attempts = {}
        self.unsubscribers = []
        self.call_lock = asyncio.Lock()

    async def async_start(self):
        saved = await self.store.async_load() or {}
        last = saved.get("last_success")
        self.last_success = last if isinstance(last, dict) else None
        self.last_error = saved.get("last_error") if isinstance(saved.get("last_error"), str) else None
        old_attempts = saved.get("scheduled_attempts")
        if not isinstance(old_attempts, dict):
            old_attempts = saved.get("scheduled_success")
        self.scheduled_attempts = {
            key: value for key, value in (old_attempts or {}).items()
            if key in SCHEDULED_REASONS and isinstance(value, str)
        } if isinstance(old_attempts, dict) else {}
        self.status = saved.get("status") or ("ready" if self.last_success else "waiting_for_first_analysis")
        if self.status == "running":
            self.status = "interrupted_after_restart"
            self.last_error = "Analysen blev afbrudt af Home Assistant-genstart; seneste briefing vises fortsat."
            await self._save()

        self.unsubscribers.extend(
            async_track_time_change(self.hass, self._scheduled_briefing,
                                    hour=hour, minute=0, second=0)
            for hour in BRIEFING_HOURS
        )
        self.hass.services.async_register(DOMAIN, "generate_analysis", self.async_manual_generate)
        self.hass.services.async_register(DOMAIN, "solar_history", self.async_solar_history,
                                          supports_response=SupportsResponse.ONLY)

    async def async_stop(self):
        for unsubscribe in self.unsubscribers:
            unsubscribe()
        self.unsubscribers.clear()
        for service in ("generate_analysis", "solar_history"):
            if self.hass.services.has_service(DOMAIN, service):
                self.hass.services.async_remove(DOMAIN, service)

    async def async_solar_history(self, call):
        if call.data:
            from homeassistant.exceptions import HomeAssistantError
            raise HomeAssistantError("Denne læsefunktion modtager ingen parametre")
        return await self.solar_history.get(utc_now())

    def _options(self):
        options = self.entry.options
        return {
            "api_key": options.get("api_key") if "api_key" in options else self.entry.data.get("api_key"),
        }

    @callback
    def _scheduled_briefing(self, now):
        reason = f"slot_{now.hour:02d}"
        if reason not in SCHEDULED_REASONS or self.call_lock.locked():
            return
        day = now.date().isoformat()
        if self.scheduled_attempts.get(reason) == day:
            return
        self.scheduled_attempts[reason] = day
        self.hass.async_create_task(self._run_scheduled(reason))

    async def _run_scheduled(self, reason):
        await self._save()
        await self.async_generate(reason)

    async def async_manual_generate(self, call):
        await self.async_generate("manual")

    async def async_generate(self, reason: str):
        if self.call_lock.locked():
            return
        async with self.call_lock:
            options = self._options()
            api_key = options["api_key"]
            if not api_key:
                self.status = "api_key_required"
                self.last_error = "OpenAI-nøgle mangler. Seneste briefing vises fortsat."
                await self._save()
                self._notify()
                return

            self.status = "running"
            self.last_error = None
            await self._save()
            self._notify()
            try:
                now = utc_now()
                try:
                    diagnostic = await self.hass.services.async_call(
                        HSEM, EXPORT, {"write_file": False}, blocking=True, return_response=True)
                except Exception as err:
                    diagnostic = None
                    LOG.info("AEA HSEM plan unavailable (%s)", type(err).__name__)
                try:
                    analysis = build_analysis_input(
                        diagnostic, self.hass.states.get, now=now,
                        timezone_name=self.hass.config.time_zone)
                except Exception as err:
                    LOG.info("AEA using briefing snapshot without HSEM plan (%s)", type(err).__name__)
                    analysis = build_fallback_analysis_input(
                        self.hass.states.get, now=now, timezone_name=self.hass.config.time_zone)
                history = await self.solar_history.get(now)
                briefing_input = compact_briefing_input(analysis, history)
                json.dumps(briefing_input, ensure_ascii=False)
            except Exception as err:
                self.status = "data_unavailable"
                self.last_error = "Energidata kunne ikke indlæses. Seneste briefing vises fortsat."
                LOG.warning("AEA briefing input unavailable (%s)", type(err).__name__)
                await self._save()
                self._notify()
                return

            try:
                response = await request_analysis(self.http, api_key, MODEL_ID, briefing_input)
            except OpenAIRequestError as err:
                self.status = err.code
                self.last_error = self._error_message(err.code)
                LOG.warning("AEA briefing request failed (%s)", err.code)
                await self._save()
                self._notify()
                return
            except Exception as err:
                self.status = "analysis_error"
                self.last_error = "Briefingen kunne ikke opdateres. Seneste briefing vises fortsat."
                LOG.error("AEA briefing failed (%s)", type(err).__name__)
                await self._save()
                self._notify()
                return

            generated = utc_now().isoformat()
            self.last_success = {
                "result": response["text"],
                "generated_at": generated,
                "analysis_input_at": analysis["generated_at"],
                "model": MODEL_ID,
                "reason": reason,
                "response_id": response.get("response_id"),
                "usage": response.get("usage", {}),
                "quality": analysis.get("quality", {}),
                "advisor_version": "1.4.1",
            }
            if reason in SCHEDULED_REASONS:
                self.scheduled_attempts[reason] = utc_now().astimezone(self.zone).date().isoformat()
            self.status = "fresh"
            self.last_error = None
            await self._save()
            self._notify()

    async def _save(self):
        await self.store.async_save({
            "last_success": self.last_success,
            "last_error": self.last_error,
            "status": self.status,
            "scheduled_attempts": self.scheduled_attempts,
        })

    def _notify(self):
        from homeassistant.helpers.dispatcher import async_dispatcher_send
        async_dispatcher_send(self.hass, SIGNAL_UPDATE)

    def view(self):
        now = utc_now().astimezone(self.zone)
        success = self.last_success
        age_hours = None
        if success:
            try:
                stamp = datetime.fromisoformat(success["generated_at"])
                age_hours = max(0, (now - stamp.astimezone(self.zone)).total_seconds() / 3600)
            except (KeyError, TypeError, ValueError):
                age_hours = None
        freshness = "none"
        if success and age_hours is not None:
            freshness = "stale" if age_hours >= 4 else "aging" if age_hours >= 2 else "fresh"
        return {
            "status": self.status,
            "freshness": freshness,
            "previous_analysis": bool(success and (self.status != "fresh" or freshness != "fresh")),
            "last_error": self.last_error,
            "last_success": success,
            "briefing": briefing_text(success),
            "age_hours": round(age_hours, 1) if age_hours is not None else None,
        }

    @staticmethod
    def _error_message(code):
        return {
            "api_key_missing": "OpenAI-nøgle mangler. Seneste briefing vises fortsat.",
            "api_authentication_failed": "OpenAI afviste API-nøglen. Seneste briefing vises fortsat.",
            "rate_limited": "OpenAI begrænsede kaldet. Seneste briefing vises fortsat.",
            "api_server_error": "OpenAI svarede med en serverfejl. Seneste briefing vises fortsat.",
            "api_transport_error": "Forbindelsen til OpenAI fejlede. Seneste briefing vises fortsat.",
        }.get(code, "Briefingen kunne ikke opdateres. Seneste briefing vises fortsat.")
