"""AEA passive collector."""
from .const import DOMAIN


async def async_setup_entry(hass, entry):
    from .integration import setup

    return await setup(hass, entry)


async def async_unload_entry(hass, entry):
    from .integration import unload

    return await unload(hass, entry)
