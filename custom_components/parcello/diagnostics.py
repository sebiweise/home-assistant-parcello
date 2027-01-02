"""Diagnostics for the Parcello integration.

The API is not documented, so the raw parcels help to find out what changed
when something breaks. Personal data is redacted.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from homeassistant.components.diagnostics import REDACTED, async_redact_data
from homeassistant.const import CONF_EMAIL
from homeassistant.core import HomeAssistant

from . import ParcelloConfigEntry
from .api import decode_json
from .const import CONF_TOKEN, CONF_USER_ID

TO_REDACT = {
    CONF_EMAIL,
    CONF_TOKEN,
    CONF_USER_ID,
    "assigned_address",
    "id",
    "location",
    "survey",
}
# Only the values of these fields are shown. The API is not documented, so
# any other field may hold personal data; of those only the type is shown.
SAFE_FIELDS = {
    "carrier",
    "code",
    "currentState",
    "current_state_new",
    "date",
    "end",
    "icon",
    "needsUpdate",
    "start",
}
SAFE_PREFIXES = ("is_", "prophesy_")


def _redact(value: Any, key: str = "") -> Any:
    """Return a raw value of the API without personal data."""
    if value is None or value == "":
        return value
    if key in TO_REDACT:
        return REDACTED
    # Some fields are JSON encoded strings.
    if isinstance(value, str) and isinstance(
        decoded := decode_json(value), dict | list
    ):
        value = decoded
    if isinstance(value, Mapping):
        return {name: _redact(item, name) for name, item in value.items()}
    if isinstance(value, list):
        return [_redact(item, key) for item in value]
    if isinstance(value, bool) or key in SAFE_FIELDS or key.startswith(SAFE_PREFIXES):
        return value
    return f"<{type(value).__name__}>"


# Home Assistant requires this exact coroutine signature.
async def async_get_config_entry_diagnostics(  # NOSONAR
    hass: HomeAssistant, entry: ParcelloConfigEntry
) -> dict[str, Any]:
    """Return the diagnostics of a config entry."""
    coordinator = entry.runtime_data
    return {
        "data": async_redact_data(dict(entry.data), TO_REDACT),
        "options": dict(entry.options),
        "last_update_success": coordinator.last_update_success,
        "parcels": [
            {
                "status": parcel.status,
                "raw": _redact(parcel.raw),
            }
            for parcel in (coordinator.data or {}).values()
        ],
    }
