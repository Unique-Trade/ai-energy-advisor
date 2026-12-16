"""Inert installation probe; no devices, services or data access."""

async def async_setup(hass, config):
    """Return success without performing any operation."""
    return True
