"""AEA passive collector."""
from .const import DOMAIN

PLATFORMS = ["sensor", "button"]


async def async_setup_entry(hass, entry):
    from .integration import setup

    result = await setup(hass, entry)
    if not result:
        return False
    from .advisor_runtime import AdvisorRuntime
    from .deep_analysis import DeepAnalysisRuntime
    runtime = hass.data[DOMAIN]
    runtime.advisor = AdvisorRuntime(hass, entry)
    runtime.deep_analysis = DeepAnalysisRuntime(hass, entry)
    await runtime.advisor.async_start()
    await runtime.deep_analysis.async_start()
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass, entry):
    from .integration import unload

    runtime = hass.data.get(DOMAIN)
    if runtime is not None and not runtime.collector.writable.is_set():
        return False
    if not await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        return False
    if runtime is not None and runtime.deep_analysis is not None:
        await runtime.deep_analysis.async_stop()
    if runtime is not None and runtime.advisor is not None:
        await runtime.advisor.async_stop()
    return await unload(hass, entry)
