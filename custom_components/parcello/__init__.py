"""The Parcello integration."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
import logging
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import Platform
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
    callback,
)
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.typing import ConfigType

from .api import (
    Parcel,
    ParcelloAlreadyTrackedError,
    ParcelloApiClient,
    ParcelloApiError,
    ParcelloAuthError,
)
from .const import (
    ATTR_CARRIER,
    ATTR_CONFIG_ENTRY_ID,
    ATTR_NAME,
    ATTR_PARCEL_ID,
    ATTR_TRACKING_ID,
    ATTR_USE_DEFAULT_ADDRESS,
    CONF_TOKEN,
    CONF_USER_ID,
    DOMAIN,
    SERVICE_ADD_PARCEL,
    SERVICE_GET_PARCELS,
    SERVICE_MARK_DELIVERED,
    SERVICE_REMOVE_PARCEL,
    SERVICE_UPDATE_PARCEL,
    STATUS_DELIVERED,
)
from .coordinator import ParcelloCoordinator

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [Platform.CALENDAR, Platform.SENSOR]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

type ParcelloConfigEntry = ConfigEntry[ParcelloCoordinator]

GET_PARCELS_SCHEMA = vol.Schema({vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string})
ADD_PARCEL_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string,
        vol.Required(ATTR_TRACKING_ID): vol.All(cv.string, vol.Strip, vol.Length(1)),
        vol.Optional(ATTR_NAME): vol.All(cv.string, vol.Strip),
        vol.Optional(ATTR_CARRIER): vol.All(cv.string, vol.Strip),
    }
)
# Services for the parcels with a tracking number: remove, mark as delivered.
PARCEL_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string,
        vol.Required(ATTR_TRACKING_ID): vol.All(cv.string, vol.Strip, vol.Length(1)),
    }
)
UPDATE_PARCEL_SCHEMA = PARCEL_SCHEMA.extend(
    {
        vol.Optional(ATTR_NAME): vol.All(cv.string, vol.Strip, vol.Length(1)),
        vol.Optional(ATTR_USE_DEFAULT_ADDRESS, default=False): cv.boolean,
    }
)


def api_language(hass: HomeAssistant) -> str:
    """Return the language of the tracking messages (German or English)."""
    return "de" if hass.config.language.split("-")[0] == "de" else "en"


# Home Assistant requires this exact coroutine signature.
async def async_setup(  # NOSONAR
    hass: HomeAssistant,
    config: ConfigType,  # NOSONAR
) -> bool:
    """Register the integration services."""
    _async_register_services(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ParcelloConfigEntry) -> bool:
    """Set up Parcello from a config entry."""
    client = ParcelloApiClient(
        async_get_clientsession(hass),
        entry.data[CONF_USER_ID],
        entry.data[CONF_TOKEN],
        api_language(hass),
    )
    coordinator = ParcelloCoordinator(hass, entry, client)
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ParcelloConfigEntry) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def _async_update_listener(
    hass: HomeAssistant, entry: ParcelloConfigEntry
) -> None:
    """Reload the entry when the options change."""
    await hass.config_entries.async_reload(entry.entry_id)


@callback
def _async_get_entries(
    hass: HomeAssistant, entry_id: str | None
) -> list[ParcelloConfigEntry]:
    """Return the loaded entries targeted by a service call."""
    entries = [
        entry
        for entry in hass.config_entries.async_entries(DOMAIN)
        if entry.state is ConfigEntryState.LOADED
        and (entry_id is None or entry.entry_id == entry_id)
    ]
    if not entries:
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="entry_not_found"
        )
    return entries


@callback
def _async_api_error(
    hass: HomeAssistant, entry: ParcelloConfigEntry, err: ParcelloApiError
) -> HomeAssistantError:
    """Return the error for a failed service call, ask for a new login."""
    if isinstance(err, ParcelloAuthError):
        entry.async_start_reauth(hass)
        return HomeAssistantError(
            translation_domain=DOMAIN, translation_key="invalid_auth"
        )
    return HomeAssistantError(
        translation_domain=DOMAIN,
        translation_key="api_error",
        translation_placeholders={"error": str(err)},
    )


@callback
def _async_register_services(hass: HomeAssistant) -> None:
    async def _handle_get_parcels(call: ServiceCall) -> ServiceResponse:
        # The parcels of the last update, without a request to Parcello.
        return {
            "parcels": [
                {ATTR_CONFIG_ENTRY_ID: entry.entry_id, **parcel.as_dict()}
                for entry in _async_get_entries(
                    hass, call.data.get(ATTR_CONFIG_ENTRY_ID)
                )
                for parcel in (entry.runtime_data.data or {}).values()
            ]
        }

    async def _handle_add_parcel(call: ServiceCall) -> ServiceResponse:
        entries = _async_get_entries(hass, call.data.get(ATTR_CONFIG_ENTRY_ID))
        if len(entries) > 1:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="entry_required"
            )
        entry = entries[0]
        coordinator = entry.runtime_data
        client = coordinator.client
        tracking_id = call.data[ATTR_TRACKING_ID]
        try:
            carrier = call.data.get(ATTR_CARRIER) or (
                await client.async_identify_carrier(tracking_id)
            )
            # The app assigns the default address to new parcels; without
            # it the server marks the parcel as "no address".
            address = await client.async_get_default_address()
            parcel_id = await client.async_add_parcel(
                tracking_id, call.data.get(ATTR_NAME), carrier, address
            )
        except ParcelloAlreadyTrackedError as err:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="already_tracked",
                translation_placeholders={"tracking_id": tracking_id},
            ) from err
        except ParcelloApiError as err:
            raise _async_api_error(hass, entry, err) from err
        try:
            # Lets the server track the new parcel at the carrier.
            await client.async_get_parcel(parcel_id)
        except ParcelloApiError as err:
            # The parcel is in the account; the coordinator tries again.
            _LOGGER.debug("Tracking the new parcel failed: %s", err)
        await coordinator.async_request_refresh()
        return {ATTR_PARCEL_ID: parcel_id, ATTR_CARRIER: carrier}

    async def _for_each_parcel(
        call: ServiceCall,
        action: Callable[[ParcelloApiClient, Parcel], Awaitable[None]],
    ) -> None:
        """Run an action for all parcels with the tracking number."""
        entries = _async_get_entries(hass, call.data.get(ATTR_CONFIG_ENTRY_ID))
        tracking_id = call.data[ATTR_TRACKING_ID]
        found = False
        for entry in entries:
            coordinator = entry.runtime_data
            parcels = [
                parcel
                for parcel in (coordinator.data or {}).values()
                if (parcel.tracking_id or "").casefold() == tracking_id.casefold()
            ]
            if not parcels:
                continue
            found = True
            try:
                for parcel in parcels:
                    await action(coordinator.client, parcel)
            except ParcelloApiError as err:
                raise _async_api_error(hass, entry, err) from err
            finally:
                # Also shows what was changed before an error.
                await coordinator.async_request_refresh()
        if not found:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="parcel_not_found",
                translation_placeholders={"tracking_id": tracking_id},
            )

    async def _handle_remove_parcel(call: ServiceCall) -> None:
        async def _remove(client: ParcelloApiClient, parcel: Parcel) -> None:
            await client.async_delete_parcel(parcel.id)

        await _for_each_parcel(call, _remove)

    async def _handle_mark_delivered(call: ServiceCall) -> None:
        async def _mark(client: ParcelloApiClient, parcel: Parcel) -> None:
            if parcel.status != STATUS_DELIVERED:
                await client.async_mark_delivered(parcel)

        await _for_each_parcel(call, _mark)

    async def _handle_update_parcel(call: ServiceCall) -> None:
        name = call.data.get(ATTR_NAME)
        use_default_address = call.data[ATTR_USE_DEFAULT_ADDRESS]
        if not name and not use_default_address:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="nothing_to_update"
            )

        async def _update(client: ParcelloApiClient, parcel: Parcel) -> None:
            changes: dict[str, Any] = {}
            if name:
                changes["name"] = name
            if use_default_address:
                address = await client.async_get_default_address()
                if address is None:
                    raise ServiceValidationError(
                        translation_domain=DOMAIN,
                        translation_key="no_default_address",
                    )
                changes["assigned_address"] = address
            await client.async_edit_parcel(parcel.id, changes)
            if use_default_address:
                try:
                    # Lets the server predict the delivery to the address.
                    await client.async_get_parcel(parcel.id)
                except ParcelloApiError as err:
                    _LOGGER.debug("Tracking the changed parcel failed: %s", err)

        await _for_each_parcel(call, _update)

    hass.services.async_register(
        DOMAIN,
        SERVICE_GET_PARCELS,
        _handle_get_parcels,
        schema=GET_PARCELS_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_ADD_PARCEL,
        _handle_add_parcel,
        schema=ADD_PARCEL_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_REMOVE_PARCEL,
        _handle_remove_parcel,
        schema=PARCEL_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_MARK_DELIVERED,
        _handle_mark_delivered,
        schema=PARCEL_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_UPDATE_PARCEL,
        _handle_update_parcel,
        schema=UPDATE_PARCEL_SCHEMA,
    )
