"""The latest read-only AI briefing and deep analysis."""
from datetime import datetime
from zoneinfo import ZoneInfo
from homeassistant.components.sensor import SensorEntity
from homeassistant.core import callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect

from .advisor_runtime import SIGNAL_UPDATE
from .deep_analysis import SIGNAL_UPDATE as DEEP_SIGNAL_UPDATE
from .const import DOMAIN


async def async_setup_entry(hass, entry, async_add_entities):
    runtime = hass.data[DOMAIN]
    async_add_entities([AeaAdviceSensor(runtime.advisor, entry),
                        AeaDeepAnalysisSensor(runtime.deep_analysis, entry)])


class AeaAdviceSensor(SensorEntity):
    _attr_has_entity_name = True
    _attr_name = "Energibriefing"
    _attr_icon = "mdi:home-lightning-bolt-outline"
    _attr_unique_id = "energy_advice"

    def __init__(self, advisor, entry):
        self.advisor = advisor
        self._attr_device_info = {
            "identifiers": {(DOMAIN, entry.entry_id)},
            "name": "AEA Energirådgiver",
            "manufacturer": "AEA",
            "model": "AI-baseret energibriefing",
        }

    async def async_added_to_hass(self):
        self.async_on_remove(async_dispatcher_connect(self.hass, SIGNAL_UPDATE, self._changed))

    @callback
    def _changed(self):
        self.async_write_ha_state()

    @property
    def native_value(self):
        text = self.advisor.view().get("briefing")
        if text:
            return text[:250]
        if self.advisor.status == "api_key_required":
            return "OpenAI-nøgle mangler"
        return "Afventer første Energibriefing"

    @property
    def extra_state_attributes(self):
        view = self.advisor.view()
        success = view.get("last_success") or {}
        return {
            "status": view["status"],
            "freshness": view["freshness"],
            "last_error": view["last_error"],
            "age_hours": view["age_hours"],
            "previous_analysis": view["previous_analysis"],
            "narrative": view.get("briefing"),
            "generated_at": success.get("generated_at"),
            "analysis_input_at": success.get("analysis_input_at"),
            "model": success.get("model"),
            "token_usage": success.get("usage", {}),
            "data_quality": success.get("quality", {}),
            "advisor_version": success.get("advisor_version"),
            "analysis_reason": success.get("reason"),
        }


class AeaDeepAnalysisSensor(SensorEntity):
    _attr_has_entity_name = True
    _attr_name = "AI-analyse"
    _attr_icon = "mdi:chart-timeline-variant-shimmer"
    _attr_unique_id = "deep_analysis"

    def __init__(self, analysis, entry):
        self.analysis = analysis
        self._attr_device_info = {
            "identifiers": {(DOMAIN, entry.entry_id)},
            "name": "AEA Energirådgiver",
            "manufacturer": "AEA",
            "model": "Dybdegående AI-analyse",
        }

    async def async_added_to_hass(self):
        self.async_on_remove(async_dispatcher_connect(
            self.hass, DEEP_SIGNAL_UPDATE, self._changed))

    @callback
    def _changed(self):
        self.async_write_ha_state()

    @property
    def native_value(self):
        view = self.analysis.view()
        if view.get("status") == "running":
            return "AI-analyse kører"
        if view.get("generated_at"):
            try:
                local = datetime.fromisoformat(view["generated_at"]).astimezone(
                    ZoneInfo(self.hass.config.time_zone))
                return f"Seneste analyse · {local:%d/%m kl. %H:%M}"
            except (TypeError, ValueError):
                return "Seneste AI-analyse"
        return "Afventer første AI-analyse"

    @property
    def extra_state_attributes(self):
        view = self.analysis.view()
        success = view.get("last_success") or {}
        return {
            "status": view["status"],
            "analysis": view.get("analysis"),
            "generated_at": view.get("generated_at"),
            "last_error": view.get("last_error"),
            "model": success.get("model"),
            "token_usage": success.get("usage", {}),
            "history_quality": success.get("history_quality", {}),
            "plan_quality": success.get("plan_quality", {}),
            "advisor_version": success.get("advisor_version"),
            "analysis_reason": success.get("reason"),
        }
