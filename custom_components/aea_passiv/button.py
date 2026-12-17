"""Manual, rate-limited update button."""
from homeassistant.components.button import ButtonEntity

from .const import DOMAIN


async def async_setup_entry(hass, entry, async_add_entities):
    advisor = hass.data[DOMAIN].advisor
    async_add_entities([AeaUpdateButton(advisor, entry), AeaComparisonButton(advisor, entry)])


class AeaUpdateButton(ButtonEntity):
    _attr_has_entity_name = True
    _attr_name = "Opdatér energirådgivning"
    _attr_icon = "mdi:refresh"
    _attr_unique_id = "manual_analysis"

    def __init__(self, advisor, entry):
        self.advisor = advisor
        self._attr_device_info = {
            "identifiers": {(DOMAIN, entry.entry_id)},
            "name": "AEA Energirådgiver",
            "manufacturer": "AEA",
            "model": "AI-baseret energibeskrivelse",
        }

    async def async_press(self):
        await self.advisor.async_generate("manual")


class AeaComparisonButton(ButtonEntity):
    _attr_has_entity_name = True
    _attr_name = "Kør blind modeltest"
    _attr_icon = "mdi:scale-balance"
    _attr_entity_category = None
    _attr_unique_id = "run_blind_model_comparison"

    def __init__(self, advisor, entry):
        self.advisor = advisor
        self._attr_device_info = {
            "identifiers": {(DOMAIN, entry.entry_id)},
            "name": "AEA Energirådgiver",
            "manufacturer": "AEA",
            "model": "AI-baseret energibeskrivelse",
        }

    async def async_press(self):
        await self.advisor.async_run_model_comparison(None)
