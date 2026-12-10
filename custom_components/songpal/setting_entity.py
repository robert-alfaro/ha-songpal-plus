"""Entities for a Songpal speaker's own settings (see settings.py)."""

from collections.abc import Callable
from typing import override

from homeassistant.components.number import NumberEntity
from homeassistant.components.select import SelectEntity
from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import DOMAIN
from .group import media_player_unique_id
from .settings import (
    TYPE_BOOLEAN,
    TYPE_DOUBLE,
    TYPE_ENUM,
    TYPE_INTEGER,
    SettingDef,
    SettingValue,
    SongpalSettings,
    async_get_settings,
)

type SettingFactory = Callable[[SongpalSettings, SettingDef, str], Entity]

ON_VALUES = ("on", "true", "1")
OFF_VALUES = ("off", "false", "0")


@callback
def async_setup_settings_platform(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
    types: set[str],
    factory: SettingFactory,
) -> None:
    """Add an entity per setting of the given types, now and when discovered."""
    store = async_get_settings(hass, entry)
    added: set[str] = set()

    @callback
    def _async_add() -> None:
        # Entities join the media player's device; it must be registered.
        if (unique_id := media_player_unique_id(hass, entry.entry_id)) is None:
            return
        new = [d for k, d in store.defs.items() if d.type in types and k not in added]
        if new:
            added.update(d.key for d in new)
            async_add_entities([factory(store, d, unique_id) for d in new])

    entry.async_on_unload(store.async_add_defs_listener(_async_add))
    _async_add()


class SongpalSettingEntity(Entity):
    """A setting the speaker reports, named as the speaker names it."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(
        self, store: SongpalSettings, definition: SettingDef, mp_unique_id: str
    ) -> None:
        """Initialize."""
        self._store = store
        self._key = definition.key
        self._attr_name = definition.name
        self._attr_unique_id = (
            f"{mp_unique_id}_setting_{definition.service}_{definition.target}"
        )
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, mp_unique_id)})
        if definition.is_config:
            self._attr_entity_category = EntityCategory.CONFIG
        self._attr_entity_registry_enabled_default = definition.enabled_default

    @property
    def setting(self) -> SettingValue | None:
        """Return the current value, choices and range."""
        return self._store.values.get(self._key)

    @property
    @override
    def available(self) -> bool:
        """Return whether the speaker is reachable and offers the setting now."""
        return self._store.is_available(self._key)

    @override
    async def async_added_to_hass(self) -> None:
        """Follow changes."""
        self.async_on_remove(self._store.async_add_listener(self.async_write_ha_state))

    async def _async_set(self, value: str) -> None:
        await self._store.async_set(self._key, value)


class SongpalSettingSwitch(SongpalSettingEntity, SwitchEntity):
    """An on/off setting."""

    def _value_for(self, on: bool) -> str:
        wanted = ON_VALUES if on else OFF_VALUES
        if (setting := self.setting) is not None:
            for value, _ in setting.options:
                if value.lower() in wanted:
                    return value
        return wanted[0]

    @property
    @override
    def is_on(self) -> bool | None:
        """Return whether the setting is on."""
        if (setting := self.setting) is None or setting.value is None:
            return None
        return setting.value.lower() in ON_VALUES

    @override
    async def async_turn_on(self, **kwargs) -> None:
        """Turn the setting on."""
        await self._async_set(self._value_for(True))

    @override
    async def async_turn_off(self, **kwargs) -> None:
        """Turn the setting off."""
        await self._async_set(self._value_for(False))


class SongpalSettingSelect(SongpalSettingEntity, SelectEntity):
    """A setting with choices, labelled as the speaker labels them."""

    @property
    @override
    def options(self) -> list[str]:
        """Return the choices."""
        setting = self.setting
        return [label for _, label in setting.options] if setting else []

    @property
    @override
    def current_option(self) -> str | None:
        """Return the chosen option."""
        if (setting := self.setting) is None:
            return None
        return next((lbl for v, lbl in setting.options if v == setting.value), None)

    @override
    async def async_select_option(self, option: str) -> None:
        """Choose an option."""
        setting = self.setting
        value = next(
            (v for v, lbl in (setting.options if setting else []) if lbl == option),
            None,
        )
        if value is None:
            raise ServiceValidationError(f"Unknown option {option}")
        await self._async_set(value)


class SongpalSettingNumber(SongpalSettingEntity, NumberEntity):
    """A setting with a range."""

    def __init__(
        self, store: SongpalSettings, definition: SettingDef, mp_unique_id: str
    ) -> None:
        """Initialize."""
        super().__init__(store, definition, mp_unique_id)
        self._integer = definition.type == TYPE_INTEGER

    @property
    @override
    def native_min_value(self) -> float:
        """Return the minimum."""
        setting = self.setting
        return setting.min if setting and setting.min is not None else 0

    @property
    @override
    def native_max_value(self) -> float:
        """Return the maximum."""
        setting = self.setting
        return setting.max if setting and setting.max is not None else 100

    @property
    @override
    def native_step(self) -> float:
        """Return the step."""
        setting = self.setting
        if setting and setting.step:
            return setting.step
        return 1 if self._integer else 0.1

    @property
    @override
    def native_value(self) -> float | None:
        """Return the value."""
        if (setting := self.setting) is None or setting.value is None:
            return None
        try:
            return float(setting.value)
        except ValueError:
            return None

    @override
    async def async_set_native_value(self, value: float) -> None:
        """Set the value."""
        await self._async_set(str(round(value)) if self._integer else str(value))


BOOLEAN_TYPES = {TYPE_BOOLEAN}
ENUM_TYPES = {TYPE_ENUM}
NUMBER_TYPES = {TYPE_INTEGER, TYPE_DOUBLE}
