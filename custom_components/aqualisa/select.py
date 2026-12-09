"""Select platform for Aqualisa shower.

Both selects are settings for the next start. They render from the
coordinator's shared settings rather than keeping their own copy, so the option
shown is always the one a start will actually request.
"""

from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN, FLOW_MAX, FLOW_NAME_TO_VALUE, FLOW_NAMES
from .coordinator import SIGNAL_SHOWER_UPDATE, AqualisaCoordinator


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up select entities."""
    coordinator: AqualisaCoordinator = hass.data[DOMAIN][entry.entry_id]

    entities = []
    for shower_id, shower in coordinator.showers.items():
        entities.append(AqualisaFlowSelect(coordinator, shower_id, shower, entry))
        outlets = shower.get("outlets") or []
        if len(outlets) > 1:
            entities.append(AqualisaOutletSelect(coordinator, shower_id, shower, entry))

    async_add_entities(entities)


class AqualisaSettingSelect(SelectEntity):
    """A select that mirrors one of the coordinator's start settings."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: AqualisaCoordinator, shower_id: int, key: str):
        self._coordinator = coordinator
        self._shower_id = shower_id
        self._attr_unique_id = f"aqualisa_{shower_id}_{key}"
        self._attr_device_info = {
            "identifiers": {(DOMAIN, str(shower_id))},
        }

    def _current(self) -> str | None:
        """The option matching the coordinator's current setting."""
        raise NotImplementedError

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
        # The coordinator has already folded this update into the settings.
        option = self._current()
        if option != self._attr_current_option:
            self._attr_current_option = option
            self.async_write_ha_state()


class AqualisaFlowSelect(AqualisaSettingSelect):
    """Flow rate selection."""

    _attr_name = "Flow Rate"
    _attr_icon = "mdi:water"

    def __init__(self, coordinator, shower_id, shower, entry):
        super().__init__(coordinator, shower_id, "flow_select")
        self._attr_options = list(FLOW_NAMES.values())
        self._attr_current_option = self._current()

    def _current(self) -> str:
        return FLOW_NAMES.get(self._coordinator.flow(self._shower_id), FLOW_NAMES[FLOW_MAX])

    async def async_select_option(self, option: str) -> None:
        """Change flow rate."""
        self._coordinator.settings(self._shower_id)["flow"] = FLOW_NAME_TO_VALUE.get(
            option, FLOW_MAX
        )
        self._attr_current_option = self._current()
        self.async_write_ha_state()


class AqualisaOutletSelect(AqualisaSettingSelect):
    """Outlet selection (drencher/handset/bath)."""

    _attr_name = "Outlet"
    _attr_icon = "mdi:shower-head"

    def __init__(self, coordinator, shower_id, shower, entry):
        super().__init__(coordinator, shower_id, "outlet_select")
        self._outlets = shower.get("outlets") or []
        self._attr_options = [
            o.get("name") or o.get("outletType", f"Outlet {o.get('orderNumber', '?')}")
            for o in self._outlets
        ]
        self._attr_current_option = self._current()

    def _current(self) -> str | None:
        outlet_id = self._coordinator.outlet_id(self._shower_id)
        for option, outlet in zip(self._attr_options, self._outlets):
            if outlet.get("outletsId") == outlet_id:
                return option
        return self._attr_options[0] if self._attr_options else None

    async def async_select_option(self, option: str) -> None:
        """Change outlet."""
        for name, outlet in zip(self._attr_options, self._outlets):
            if name == option:
                self._coordinator.settings(self._shower_id)["outlet_id"] = outlet.get("outletsId")
                break
        self._attr_current_option = self._current()
        self.async_write_ha_state()
