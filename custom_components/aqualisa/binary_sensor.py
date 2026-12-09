"""Binary sensor platform for Aqualisa shower."""

from datetime import datetime, timezone

from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.util import dt as dt_util

from .const import (
    API_TIMEZONE,
    DOMAIN,
    KEY_LIVE_ON_OFF,
    KEY_SOURCE,
    ONLINE_TIMEOUT,
    SOURCE_POLL,
)
from .coordinator import SIGNAL_SHOWER_UPDATE, AqualisaCoordinator

# Resolved once at import, which Home Assistant does off the event loop.
_API_TZ = dt_util.get_time_zone(API_TIMEZONE) or timezone.utc


def seconds_since(last_seen: str | None) -> float | None:
    """Seconds since an API lastSeen timestamp, or None if it cannot be read.

    lastSeen arrives with no UTC offset and is in UK time, so it is read as
    such rather than in whatever zone Home Assistant happens to be configured
    for. A value that does carry an offset is taken at its word.
    """
    if not last_seen:
        return None
    try:
        seen = datetime.fromisoformat(last_seen.replace("Z", "+00:00"))
    except (ValueError, TypeError, AttributeError):
        return None
    if seen.tzinfo is None:
        seen = seen.replace(tzinfo=_API_TZ)
    return (dt_util.utcnow() - seen).total_seconds()


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up binary sensor entities."""
    coordinator: AqualisaCoordinator = hass.data[DOMAIN][entry.entry_id]

    entities = []
    for shower_id, shower in coordinator.showers.items():
        entities.append(AqualisaOnlineSensor(coordinator, shower_id, shower, entry))
        entities.append(AqualisaRunningSensor(coordinator, shower_id, shower, entry))

    async_add_entities(entities)


class AqualisaOnlineSensor(BinarySensorEntity):
    """Shower online/connectivity status."""

    _attr_has_entity_name = True
    _attr_name = "Online"
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY

    def __init__(self, coordinator, shower_id, shower, entry):
        self._coordinator = coordinator
        self._shower_id = shower_id
        self._shower = shower
        self._attr_unique_id = f"aqualisa_{shower_id}_online"
        self._attr_device_info = {
            "identifiers": {(DOMAIN, str(shower_id))},
        }
        self._attr_is_on = self._online_from_last_seen()

    def _online_from_last_seen(self) -> bool | None:
        """Derive online state from the shower's lastSeen timestamp.

        Read through the coordinator rather than the dict captured at
        construction, since a refresh replaces the stored shower payload.
        """
        shower = self._coordinator.showers.get(self._shower_id) or self._shower
        age = seconds_since(shower.get("lastSeen"))
        return None if age is None else age < ONLINE_TIMEOUT

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                f"{SIGNAL_SHOWER_UPDATE}_{self._shower_id}",
                self._handle_update,
            )
        )

    @callback
    def _handle_update(self, data: dict) -> None:
        if data.get(KEY_SOURCE) == SOURCE_POLL:
            # A REST refresh says nothing about liveness on its own; re-derive
            # it from the lastSeen the refresh just brought in.
            self._attr_is_on = self._online_from_last_seen()
        else:
            # Any push message means the device is online
            self._attr_is_on = True
        self.async_write_ha_state()


class AqualisaRunningSensor(BinarySensorEntity):
    """Shower running status."""

    _attr_has_entity_name = True
    _attr_name = "Running"
    _attr_device_class = BinarySensorDeviceClass.RUNNING

    def __init__(self, coordinator, shower_id, shower, entry):
        self._coordinator = coordinator
        self._shower_id = shower_id
        self._attr_unique_id = f"aqualisa_{shower_id}_running"
        self._attr_is_on = False
        self._attr_device_info = {
            "identifiers": {(DOMAIN, str(shower_id))},
        }

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                f"{SIGNAL_SHOWER_UPDATE}_{self._shower_id}",
                self._handle_update,
            )
        )
        if (live := self._coordinator.live_state(self._shower_id)):
            self._handle_update(live)

    @callback
    def _handle_update(self, data: dict) -> None:
        if KEY_LIVE_ON_OFF in data:
            self._attr_is_on = data[KEY_LIVE_ON_OFF] == "1"
            self.async_write_ha_state()
