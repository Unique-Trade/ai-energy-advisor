"""Manual update button for the read-only energy briefing."""
from homeassistant.components.button import ButtonEntity

from .const import DOMAIN


async def async_setup_entry(hass, entry, async_add_entities):
    runtime = hass.data[DOMAIN]
    async_add_entities([AeaUpdateButton(runtime.advisor, entry),
                        AeaDeepAnalysisButton(runtime.deep_analysis, entry)])


class AeaUpdateButton(ButtonEntity):
    _attr_has_entity_name = True
    _attr_name = "Opdatér Energibriefing"
    _attr_icon = "mdi:refresh"
    _attr_unique_id = "manual_analysis"

    def __init__(self, advisor, entry):
        self.advisor = advisor
        self._attr_device_info = {
            "identifiers": {(DOMAIN, entry.entry_id)},
            "name": "AEA Energirådgiver",
            "manufacturer": "AEA",
            "model": "AI-baseret energibriefing",
        }

    async def async_press(self):
        await self.advisor.async_generate("manual")


class AeaDeepAnalysisButton(ButtonEntity):
    _attr_has_entity_name = True
    _attr_name = "Kør AI-analyse"
    _attr_icon = "mdi:chart-timeline-variant-shimmer"
    _attr_unique_id = "manual_deep_analysis"

    def __init__(self, analysis, entry):
        self.analysis = analysis
        self._attr_device_info = {
            "identifiers": {(DOMAIN, entry.entry_id)},
            "name": "AEA Energirådgiver",
            "manufacturer": "AEA",
            "model": "Dybdegående AI-analyse",
        }

    async def async_press(self):
        await self.analysis.async_generate("manual")
