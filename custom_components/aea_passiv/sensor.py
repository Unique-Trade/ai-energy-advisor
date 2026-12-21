"""Read-only AEA advisory and token-cost sensors."""
from __future__ import annotations

from homeassistant.components.sensor import SensorEntity
from homeassistant.core import callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import EntityCategory

from .advisor_runtime import SIGNAL_UPDATE
from .const import DOMAIN


async def async_setup_entry(hass, entry, async_add_entities):
    runtime = hass.data[DOMAIN]
    async_add_entities([AeaAdviceSensor(runtime.advisor, entry), AeaMonthlyCostSensor(runtime.advisor, entry),
                        AeaComparisonSensor(runtime.advisor, entry)])


class AeaAdviceSensor(SensorEntity):
    _attr_has_entity_name = True
    _attr_name = "Energirådgivning"
    _attr_icon = "mdi:home-lightning-bolt-outline"
    _attr_entity_category = None
    _attr_unique_id = "energy_advice"

    def __init__(self, advisor, entry):
        self.advisor = advisor
        self._attr_device_info = {
            "identifiers": {(DOMAIN, entry.entry_id)},
            "name": "AEA Energirådgiver",
            "manufacturer": "AEA",
            "model": "AI-baseret energibeskrivelse",
        }

    async def async_added_to_hass(self):
        self.async_on_remove(async_dispatcher_connect(self.hass, SIGNAL_UPDATE, self._changed))

    @callback
    def _changed(self):
        self.async_write_ha_state()

    @property
    def native_value(self):
        view = self.advisor.view()
        success = view["last_success"]
        if success:
            return success["result"]["headline"]["text"][:250]
        if view["status"] == "api_key_required":
            return "OpenAI-nøgle mangler"
        if view["status"] == "waiting_for_tomorrow_prices":
            return "Afventer næste dags priser"
        return "Afventer første analyse"

    @property
    def extra_state_attributes(self):
        view = self.advisor.view()
        success = view["last_success"]
        attrs = {"status": view["status"], "freshness": view["freshness"],
                 "last_error": view["last_error"], "age_hours": view["age_hours"],
                 "budget": view["budget"], "previous_analysis": view["previous_analysis"],"plan_changed_since_analysis":view["plan_changed_since_analysis"]}
        if success:
            result = success["result"]
            attrs.update({
                "narrative": result["narrative"]["text"],
                "narrative_fact_ids": result["narrative"]["fact_ids"],
                "next_24h": result["next_24h"],
                "ev_advice": result["ev_advice"]["text"],
                "ev_fact_ids": result["ev_advice"]["fact_ids"],
                "attention": result["attention"],
                "uncertainty": result["uncertainty"],
                "analysis_status": result["status"],
                "generated_at": success["generated_at"],
                "valid_until": success.get("valid_until"),
                "advisor_version": success.get("advisor_version"),
                "analysis_reason": success.get("reason"),
                "analysis_input_at": success["analysis_input_at"],
                "model": success["model"],
                "token_usage": success["usage"],
                "data_quality": success["quality"],
            })
        return attrs


class AeaMonthlyCostSensor(SensorEntity):
    _attr_has_entity_name = True
    _attr_name = "API-forbrug denne måned"
    _attr_icon = "mdi:currency-usd"
    _attr_native_unit_of_measurement = "USD"
    _attr_suggested_display_precision = 4
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_unique_id = "api_monthly_cost"

    def __init__(self, advisor, entry):
        self.advisor = advisor
        self._attr_device_info = {
            "identifiers": {(DOMAIN, entry.entry_id)},
            "name": "AEA Energirådgiver",
            "manufacturer": "AEA",
            "model": "AI-baseret energibeskrivelse",
        }

    async def async_added_to_hass(self):
        self.async_on_remove(async_dispatcher_connect(self.hass, SIGNAL_UPDATE, self._changed))

    @callback
    def _changed(self):
        self.async_write_ha_state()

    @property
    def native_value(self):
        return self.advisor.view()["budget"]["spent_usd"]

    @property
    def extra_state_attributes(self):
        return self.advisor.view()["budget"]


class AeaComparisonSensor(SensorEntity):
    _attr_has_entity_name = True
    _attr_name = "Blind modeltest"
    _attr_icon = "mdi:scale-balance"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_unique_id = "blind_model_comparison"

    def __init__(self, advisor, entry):
        self.advisor = advisor
        self._attr_device_info = {
            "identifiers": {(DOMAIN, entry.entry_id)},
            "name": "AEA Energirådgiver",
            "manufacturer": "AEA",
            "model": "AI-baseret energibeskrivelse",
        }

    async def async_added_to_hass(self):
        self.async_on_remove(async_dispatcher_connect(self.hass, SIGNAL_UPDATE, self._changed))

    @callback
    def _changed(self):
        self.async_write_ha_state()

    @property
    def native_value(self):
        comparison = self.advisor.view()["comparison"] or {}
        return comparison.get("status", "not_started")

    @property
    def extra_state_attributes(self):
        view = self.advisor.view()
        comparison = view["comparison"] or {}
        attrs = {key: comparison.get(key) for key in (
            "attempted", "started_at", "finished_at", "api_attempts", "completed_calls", "call_limit",
            "test_budget_usd", "monthly_budget_usd", "last_error")}
        attrs["scenarios"] = comparison.get("scenarios", [])
        attrs["model_identity_revealed"] = view["comparison_revealed"]
        if view["comparison_model_key"]:
            attrs["model_key"] = view["comparison_model_key"]
        attrs["monthly_budget"] = view["budget"]
        return attrs
