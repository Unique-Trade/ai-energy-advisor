"""One local archive entry with optional, user-configured AI advice."""
import voluptuous as vol

from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.helpers.selector import selector

from .const import DOMAIN


class AeaPassivConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    VERSION = 1

    async def async_step_user(self, user_input=None):
        await self.async_set_unique_id("local-passive")
        self._abort_if_unique_id_configured()
        if user_input is not None:
            return self.async_create_entry(title="AEA Energirådgiver", data={})
        return self.async_show_form(step_id="user")

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        # Current Home Assistant constructs the options flow without arguments
        # and assigns ``config_entry`` before invoking its first step.
        return AeaPassivOptionsFlow()


class AeaPassivOptionsFlow(config_entries.OptionsFlowWithReload):
    async def async_step_init(self, user_input=None):
        if user_input is not None:
            updated = {}
            if user_input.get("clear_api_key"):
                updated["api_key"] = ""
            elif user_input.get("api_key"):
                updated["api_key"] = user_input["api_key"].strip()
            elif self.config_entry.options.get("api_key"):
                updated["api_key"] = self.config_entry.options["api_key"]
            return self.async_create_entry(title="", data=updated)

        schema = vol.Schema({
            vol.Optional("api_key", default=""): selector({"text": {"type": "password"}}),
            vol.Optional("clear_api_key", default=False): selector({"boolean": {}}),
        })
        return self.async_show_form(step_id="init", data_schema=schema)
