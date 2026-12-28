"""The latest read-only AI briefing and its freshness metadata."""
from homeassistant.components.sensor import SensorEntity
from homeassistant.core import callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect

from .advisor_runtime import SIGNAL_UPDATE
from .const import DOMAIN


async def async_setup_entry(hass, entry, async_add_entities):
    runtime = hass.data[DOMAIN]
    async_add_entities([AeaAdviceSensor(runtime.advisor, entry)])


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
