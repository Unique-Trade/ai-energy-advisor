"""Opt-in of the one local collector from the administrator's HA UI."""
from homeassistant.config_entries import ConfigFlow

from .const import DOMAIN


class AeaPassivConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    async def async_step_user(self, user_input=None):
        await self.async_set_unique_id("local-passive")
        self._abort_if_unique_id_configured()
        if user_input is not None:
            return self.async_create_entry(title="AEA Passiv", data={})
        return self.async_show_form(step_id="user")
