"""Keep the single SQLite file quiescent for Home Assistant's archive copy."""
from .const import DOMAIN


async def async_pre_backup(hass):
    runtime = hass.data.get(DOMAIN)
    if runtime is not None:
        await runtime.collector.pause_backup()


async def async_post_backup(hass):
    runtime = hass.data.get(DOMAIN)
    if runtime is not None:
        runtime.collector.resume_backup()
