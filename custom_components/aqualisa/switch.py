"""Switch platform for Aqualisa shower."""

from typing import Any

from homeassistant.components.switch import SwitchEntity, SwitchDeviceClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN, KEY_LIVE_ON_OFF, KEY_REQUEST_ON_OFF
from .coordinator import SIGNAL_SHOWER_UPDATE, AqualisaCoordinator


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up switch entities."""
    coordinator: AqualisaCoordinator = hass.data[DOMAIN][entry.entry_id]

    entities = []
    for shower_id, shower in coordinator.showers.items():
        entities.append(AqualisaShowerSwitch(coordinator, shower_id, shower, entry))

    async_add_entities(entities)


class AqualisaShowerSwitch(SwitchEntity):
    """Simple on/off switch for the Aqualisa shower."""

    _attr_has_entity_name = True
    _attr_name = "Shower"
    _attr_icon = "mdi:shower-head"
    _attr_device_class = SwitchDeviceClass.SWITCH

    def __init__(
        self, coordinator: AqualisaCoordinator, shower_id: int, shower: dict,
        entry: ConfigEntry,
    ):
        self._coordinator = coordinator
        self._shower_id = shower_id
        self._attr_unique_id = f"aqualisa_{shower_id}_switch"
        self._attr_is_on = False
        self._attr_device_info = {
            "identifiers": {(DOMAIN, str(shower_id))},
        }

    async def async_added_to_hass(self) -> None:
        """Subscribe to push updates."""
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                f"{SIGNAL_SHOWER_UPDATE}_{self._shower_id}",
                self._handle_push_update,
            )
        )
        if (live := self._coordinator.live_state(self._shower_id)):
            self._handle_push_update(live)

    @callback
    def _handle_push_update(self, data: dict) -> None:
        """Handle FCM push data."""
        if KEY_LIVE_ON_OFF in data:
            self._attr_is_on = data[KEY_LIVE_ON_OFF] == "1"
        elif KEY_REQUEST_ON_OFF in data:
            self._attr_is_on = data[KEY_REQUEST_ON_OFF] == "1"
        self.async_write_ha_state()

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn on the shower.

        The coordinator assembles the start request, so this uses the same
        temperature, flow, outlet and duration as the water heater entity.
        """
        await self._coordinator.async_start_shower(self._shower_id)
        self._attr_is_on = True
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn off the shower."""
        await self._coordinator.async_stop_shower(self._shower_id)
        self._attr_is_on = False
        self.async_write_ha_state()
