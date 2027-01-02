"""Update coordinator for the Parcello integration."""

from __future__ import annotations

from datetime import timedelta
import logging
from typing import TYPE_CHECKING, Any

from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import Parcel, ParcelloApiClient, ParcelloApiError, ParcelloAuthError
from .const import (
    ACTIVE_STATUSES,
    ATTR_CARRIER,
    ATTR_CONFIG_ENTRY_ID,
    ATTR_NAME,
    ATTR_PARCEL_ID,
    ATTR_TRACKING_ID,
    CONF_DELIVERED_DAYS,
    CONF_SCAN_INTERVAL,
    DEFAULT_DELIVERED_DAYS,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    EVENT_STATUS_CHANGED,
    STATUS_DELIVERED,
    STATUS_LOADING,
)

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from . import ParcelloConfigEntry

_LOGGER = logging.getLogger(__name__)

# Parcels the server has not tracked yet are requested one by one, like the
# app does. This keeps a long list from causing many requests.
MAX_SINGLE_UPDATES = 5


class ParcelloCoordinator(DataUpdateCoordinator[dict[str, Parcel]]):
    """Fetch the parcels of a Parcello account."""

    config_entry: ParcelloConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ParcelloConfigEntry,
        client: ParcelloApiClient,
    ) -> None:
        """Initialize the coordinator."""
        minutes = int(entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL))
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            # Home Assistant logs the name; the title is the email address.
            name=f"{DOMAIN} {entry.entry_id}",
            update_interval=timedelta(minutes=minutes),
        )
        self.client = client
        # Status of every parcel for the events, see _fire_changes.
        self._statuses: dict[str, str | None] = {}
        # Number of single updates of the parcels not tracked yet.
        self._single_updates: dict[str, int] = {}
        self.delivered_days = int(
            entry.options.get(CONF_DELIVERED_DAYS, DEFAULT_DELIVERED_DAYS)
        )

    async def _async_update_data(self) -> dict[str, Parcel]:
        """Fetch the parcels and fire the events."""
        try:
            parcels = {
                parcel.id: parcel for parcel in await self.client.async_get_parcels()
            }
            for parcel in self._next_single_updates(parcels):
                try:
                    parcels[parcel.id] = await self.client.async_get_parcel(parcel.id)
                except ParcelloAuthError:
                    raise
                except ParcelloApiError as err:
                    # The parcel from the list is good enough until the
                    # next update.
                    _LOGGER.debug("Updating parcel %s failed: %s", parcel.id, err)
        except ParcelloAuthError as err:
            raise ConfigEntryAuthFailed(
                translation_domain=DOMAIN, translation_key="invalid_auth"
            ) from err
        except ParcelloApiError as err:
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="update_failed",
                translation_placeholders={"error": str(err)},
            ) from err

        self._fire_changes(parcels)
        return parcels

    def _next_single_updates(self, parcels: dict[str, Parcel]) -> list[Parcel]:
        """Return the parcels to request now, the least requested ones first.

        Otherwise parcels that stay untracked would block all others.
        """
        counts = {
            parcel.id: self._single_updates.get(parcel.id, 0)
            for parcel in parcels.values()
            if parcel.needs_update
        }
        selected = sorted(counts, key=counts.__getitem__)[:MAX_SINGLE_UPDATES]
        for parcel_id in selected:
            counts[parcel_id] += 1
        self._single_updates = counts
        return [parcels[parcel_id] for parcel_id in selected]

    def _fire_changes(self, parcels: dict[str, Parcel]) -> None:
        """Fire an event for every changed status.

        "loading" only means that Parcello is tracking the parcel again. A
        known parcel keeps its status meanwhile, so that e.g. "out for
        delivery" is not reported a second time afterwards.
        """
        statuses: dict[str, str | None] = {}
        for parcel in parcels.values():
            old_status = self._statuses.get(parcel.id)
            if old_status and parcel.status == STATUS_LOADING:
                statuses[parcel.id] = old_status
                continue
            statuses[parcel.id] = parcel.status
            # No events for the parcels known before Home Assistant started.
            if self.data is not None and parcel.status != old_status:
                self._fire_status_changed(parcel, old_status)
        self._statuses = statuses

    def _fire_status_changed(self, parcel: Parcel, old_status: str | None) -> None:
        last_event = parcel.last_event
        data: dict[str, Any] = {
            ATTR_CONFIG_ENTRY_ID: self.config_entry.entry_id,
            ATTR_PARCEL_ID: parcel.id,
            ATTR_TRACKING_ID: parcel.tracking_id,
            ATTR_NAME: parcel.name,
            ATTR_CARRIER: parcel.carrier,
            "old_status": old_status,
            "status": parcel.status,
            "outgoing": parcel.outgoing,
            "last_event": last_event.as_dict() if last_event else None,
        }
        self.hass.bus.async_fire(EVENT_STATUS_CHANGED, data)

    def is_visible(self, parcel: Parcel) -> bool:
        """Return True if the parcel has entities.

        Delivered parcels are kept for the configured number of days after
        their last tracking event (always, if no event has a time).
        """
        if parcel.status != STATUS_DELIVERED:
            return True
        if self.delivered_days <= 0:
            return False
        last_event = parcel.last_event
        if last_event is None or last_event.timestamp is None:
            return True
        return dt_util.utcnow() - last_event.timestamp <= timedelta(
            days=self.delivered_days
        )

    def expected_parcels(self) -> list[Parcel]:
        """Return the incoming parcels which are not delivered yet."""
        return [
            parcel
            for parcel in (self.data or {}).values()
            if not parcel.outgoing and parcel.status in ACTIVE_STATUSES
        ]
