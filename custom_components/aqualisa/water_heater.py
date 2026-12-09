"""Water heater platform for Aqualisa shower."""

from typing import Any

from homeassistant.components.water_heater import (
    WaterHeaterEntity,
    WaterHeaterEntityFeature,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_TEMPERATURE, STATE_OFF, STATE_ON, UnitOfTemperature
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import (
    DOMAIN,
    KEY_LIVE_ON_OFF,
    KEY_LIVE_TEMPERATURE,
    KEY_REQUEST_ON_OFF,
    TEMP_MAX,
    TEMP_MIN,
)
from .coordinator import SIGNAL_SHOWER_UPDATE, AqualisaCoordinator


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up water heater entities."""
    coordinator: AqualisaCoordinator = hass.data[DOMAIN][entry.entry_id]

    entities = []
    for shower_id, shower in coordinator.showers.items():
        entities.append(AqualisaWaterHeater(coordinator, shower_id, shower, entry))

    async_add_entities(entities)


class AqualisaWaterHeater(WaterHeaterEntity):
    """Aqualisa shower as a water heater entity."""

    _attr_has_entity_name = True
    _attr_name = None
    _attr_native_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_min_temp = TEMP_MIN
    _attr_max_temp = TEMP_MAX
    _attr_supported_features = (
        WaterHeaterEntityFeature.TARGET_TEMPERATURE
        | WaterHeaterEntityFeature.OPERATION_MODE
        | WaterHeaterEntityFeature.ON_OFF
    )
    _attr_operation_list = [STATE_OFF, STATE_ON]

    def __init__(
        self, coordinator: AqualisaCoordinator, shower_id: int, shower: dict,
        entry: ConfigEntry,
    ):
        self._coordinator = coordinator
        self._shower_id = shower_id
        self._attr_current_operation = STATE_OFF
        self._attr_native_current_temperature = None
        self._attr_native_target_temperature = coordinator.target_temperature(shower_id)

        location = shower.get("location", "Shower")
        serial = shower.get("serialNumber", "unknown")
        self._attr_unique_id = f"aqualisa_{shower_id}"
        self._attr_device_info = {
            "identifiers": {(DOMAIN, str(shower_id))},
            "name": f"Aqualisa {location}",
            "manufacturer": "Aqualisa",
            "model": shower.get("controllerPartNumber", "Smart Shower"),
            "sw_version": shower.get("firmwareVersion"),
            "serial_number": serial,
        }

    @property
    def _is_on(self) -> bool:
        return self._attr_current_operation == STATE_ON

    async def async_added_to_hass(self) -> None:
        """Subscribe to push updates."""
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
        """Handle a push message or a polled refresh."""
        is_on = self._is_on
        if KEY_LIVE_ON_OFF in data:
            is_on = data[KEY_LIVE_ON_OFF] == "1"
        if KEY_REQUEST_ON_OFF in data and not is_on:
            is_on = data[KEY_REQUEST_ON_OFF] == "1"
        self._attr_current_operation = STATE_ON if is_on else STATE_OFF

        if KEY_LIVE_TEMPERATURE in data:
            try:
                self._attr_native_current_temperature = float(data[KEY_LIVE_TEMPERATURE])
            except (ValueError, TypeError):
                pass

        # The coordinator decides when the device's requested temperature is
        # current enough to adopt. Show whatever a start would actually use.
        self._attr_native_target_temperature = self._coordinator.target_temperature(
            self._shower_id
        )
        self.async_write_ha_state()

    async def async_set_temperature(self, **kwargs: Any) -> None:
        """Set target temperature."""
        temp = kwargs.get(ATTR_TEMPERATURE)
        if temp is None:
            return
        temp = float(temp)
        # The service only converts units, it does not range-check, and this
        # value is sent to a shower somebody may be standing under.
        if not TEMP_MIN <= temp <= TEMP_MAX:
            raise ServiceValidationError(
                f"Temperature must be between {TEMP_MIN} and {TEMP_MAX} °C"
            )

        settings = self._coordinator.settings(self._shower_id)
        previous = settings.get("temperature")
        settings["temperature"] = temp
        if self._is_on:
            try:
                await self._coordinator.async_update_shower(self._shower_id)
            except HomeAssistantError:
                # The shower did not take it, so do not go on showing it.
                if previous is None:
                    settings.pop("temperature", None)
                else:
                    settings["temperature"] = previous
                raise
        self._attr_native_target_temperature = temp
        self.async_write_ha_state()

    async def async_set_operation_mode(self, operation_mode: str) -> None:
        """Set operation mode (on/off)."""
        if operation_mode == STATE_ON:
            await self.async_turn_on()
        else:
            await self.async_turn_off()

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn on the shower."""
        await self._coordinator.async_start_shower(self._shower_id)
        self._attr_current_operation = STATE_ON
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn off the shower."""
        await self._coordinator.async_stop_shower(self._shower_id)
        self._attr_current_operation = STATE_OFF
        self.async_write_ha_state()
