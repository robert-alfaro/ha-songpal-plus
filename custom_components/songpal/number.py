"""Surround speaker distances and levels for Songpal soundbars."""

from typing import override

from homeassistant.components.number import NumberDeviceClass, NumberEntity, NumberMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory, UnitOfLength, UnitOfSoundPressure
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .entity import SongpalMultiChannelEntity, async_setup_multichannel_platform
from .group import GROUP_KIND_SURROUND, GroupMember, SongpalGroupManager
from .multichannel import OFFSET_DISTANCE, OFFSET_LEVEL, OFFSETS
from .setting_entity import (
    NUMBER_TYPES,
    SongpalSettingNumber,
    async_setup_settings_platform,
)

REARS = (("left", "SL"), ("right", "SR"))


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the distance and level numbers."""

    def _factory(manager: SongpalGroupManager, member: GroupMember):
        entities: list[NumberEntity] = []
        # On the surround group device (the Sony app shows them there).
        if GROUP_KIND_SURROUND not in manager.group_kinds(member):
            return entities
        kinds = member.offset_kinds
        if OFFSET_DISTANCE in kinds:
            entities += [
                DistanceNumber(manager, member, f"distance_rear_{side}", channel)
                for side, channel in REARS
            ]
        if OFFSET_LEVEL in kinds:
            entities += [
                LevelNumber(manager, member, f"level_rear_{side}", channel)
                for side, channel in REARS
            ]
        return entities

    async_setup_multichannel_platform(hass, entry, async_add_entities, _factory)
    # The speaker's own settings.
    async_setup_settings_platform(
        hass, entry, async_add_entities, NUMBER_TYPES, SongpalSettingNumber
    )


class _OffsetNumber(SongpalMultiChannelEntity, NumberEntity):
    """One channel of a soundbar's per channel offset, as in the Sony app."""

    _attr_entity_category = EntityCategory.CONFIG
    _attr_mode = NumberMode.BOX
    _kind: str
    # Raw units per displayed unit.
    _scale: int

    def __init__(
        self,
        manager: SongpalGroupManager,
        member: GroupMember,
        key: str,
        channel: str,
    ) -> None:
        """Initialize."""
        super().__init__(manager, member, key, GROUP_KIND_SURROUND)
        self._channel = channel
        _, _, low, high = OFFSETS[self._kind]
        self._attr_native_min_value = low / self._scale
        self._attr_native_max_value = high / self._scale

    @property
    @override
    def available(self) -> bool:
        """Return whether the soundbar reported the value."""
        return super().available and self._channel in self.member.mc_offsets.get(
            self._kind, {}
        )

    @property
    @override
    def native_value(self) -> float | None:
        """Return the value."""
        value = self.member.mc_offsets.get(self._kind, {}).get(self._channel)
        return None if value is None else int(value) / self._scale

    @override
    async def async_set_native_value(self, value: float) -> None:
        """Set the value."""
        await self._manager.async_set_offset(
            self.member, self._kind, self._channel, round(value * self._scale)
        )


class DistanceNumber(_OffsetNumber):
    """A rear's distance from the listening position (raw: cm).

    The soundbar delays the nearer speakers so the sound arrives together.
    """

    _kind = OFFSET_DISTANCE
    _scale = 100
    _attr_device_class = NumberDeviceClass.DISTANCE
    _attr_native_unit_of_measurement = UnitOfLength.METERS
    _attr_native_step = 0.1


class LevelNumber(_OffsetNumber):
    """A rear's level (raw: 0.1 dB; the Sony app uses 0.5 dB steps)."""

    _kind = OFFSET_LEVEL
    _scale = 10
    # A relative level, not a sound pressure: no device class.
    _attr_native_unit_of_measurement = UnitOfSoundPressure.DECIBEL
    _attr_native_step = 0.5
