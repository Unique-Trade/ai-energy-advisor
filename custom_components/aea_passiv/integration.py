"""Read-only Home Assistant adapter."""
import asyncio
from dataclasses import dataclass
from datetime import timedelta
import logging
from pathlib import Path
import sqlite3

from homeassistant.core import callback
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers.event import (
    async_track_state_change_event, async_track_time_interval, async_track_utc_time_change,
)

from .collector import Collector, material_change, own_state, utc_now
from .const import APPLIER, DB_DIRECTORY, DB_FILENAME, DOMAIN, EXPORT, HSEM, OVERRIDES, REGISTERS
from .const import SOLCAST_POLL, SOURCES, WORK_MODE
from .store import Store

LOG = logging.getLogger(__name__)


@dataclass
class Runtime:
    collector: Collector
    task: asyncio.Task
    unsubscribe: tuple
    advisor: object | None = None
    deep_analysis: object | None = None


async def setup(hass, entry):
    if DOMAIN in hass.data:
        return False
    if not hass.services.has_service(HSEM, EXPORT):
        raise ConfigEntryNotReady("HSEM diagnostic service is not available")
    # Reserve the singleton before yielding to the executor.
    hass.data[DOMAIN] = None
    store = Store(Path(hass.config.path(DB_DIRECTORY, DB_FILENAME)))
    try:
        await hass.async_add_executor_job(store.initialize)
    except (OSError, sqlite3.Error, ValueError) as error:
        hass.data.pop(DOMAIN, None)
        raise ConfigEntryNotReady("AEA archive could not be opened safely") from error
    except BaseException:
        hass.data.pop(DOMAIN, None)
        raise

    async def diagnostics():
        return await hass.services.async_call(
            HSEM, EXPORT, {"write_file": False}, blocking=True, return_response=True
        )

    collector = Collector(store, hass.async_add_executor_job, hass.states.get,
                          diagnostics, hass.config.time_zone)

    @callback
    def changed(event):
        entity = event.data["entity_id"]
        old, new = event.data.get("old_state"), event.data.get("new_state")
        when = event.time_fired
        context = getattr(getattr(new, "context", None), "id", None)
        if entity == APPLIER:
            collector.applier(old, new, when)
        elif entity == WORK_MODE:
            if material_change(old, new, when):
                collector.capture(when, "material_plan_change", context)
        elif entity in SOURCES:
            collector.source(entity, new, when)
        elif entity == SOLCAST_POLL:
            value = own_state(new)
            if value is not None and (old is None or old.state != new.state):
                collector.enqueue("solcast_provider_clock_observation", when, value)
        else:
            value = own_state(new, ("unit_of_measurement",))
            if value is not None and (old is None or old.state != new.state):
                collector.enqueue("register" if entity in REGISTERS else "manual_override_observation",
                                  when, value)

    @callback
    def run_quarter(_):
        now = utc_now()
        collector.sources(now)
        collector.capture(now, "quarter")

    @callback
    def measure(_):
        collector.sample(utc_now())

    task = entry.async_create_background_task(hass, collector.run(), "aea_passiv_writer")
    unsubscribe = (
        async_track_state_change_event(hass, [APPLIER, WORK_MODE, SOLCAST_POLL, *SOURCES,
                                                *OVERRIDES, *REGISTERS], changed),
        async_track_utc_time_change(hass, run_quarter, minute=[0, 15, 30, 45], second=10),
        async_track_time_interval(hass, measure, timedelta(seconds=30)),
    )
    hass.data[DOMAIN] = Runtime(collector, task, unsubscribe)
    now = utc_now()
    collector.enqueue("collector_lifecycle", now, {"state": "started", "component_version": "0.1.0"})
    run_quarter(now)
    measure(now)
    return True


async def unload(hass, entry):
    runtime = hass.data.get(DOMAIN)
    if runtime is None:
        return True
    if not runtime.collector.writable.is_set():
        LOG.warning("AEA cannot unload while the automatic backup is reading the archive")
        return False
    for unsubscribe in runtime.unsubscribe:
        unsubscribe()
    now = utc_now()
    runtime.collector.enqueue("collector_lifecycle", now, {"state": "stopping"})
    runtime.collector.stop()
    try:
        await asyncio.wait_for(asyncio.shield(runtime.task), 15)
    except TimeoutError:
        runtime.task.cancel()
        try:
            await runtime.task
        except asyncio.CancelledError:
            pass
    finally:
        hass.data.pop(DOMAIN, None)
    return True
