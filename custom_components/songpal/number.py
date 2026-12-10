"""Surround speaker distances for Songpal soundbars."""

from typing import override

from homeassistant.components.number import NumberDeviceClass, NumberEntity, NumberMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory, UnitOfLength
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .entity import SongpalMultiChannelEntity, async_setup_multichannel_platform
from .group import GroupMember, SongpalGroupManager
from .multichannel import DISTANCE_MAX_CM


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the distance numbers."""

    def _factory(manager: SongpalGroupManager, member: GroupMember):
        if not member.can_set_distance:
            return []
        return [
            DistanceNumber(manager, member, "distance_rear_left", "SL"),
            DistanceNumber(manager, member, "distance_rear_right", "SR"),
        ]

    async_setup_multichannel_platform(hass, entry, async_add_entities, _factory)


class DistanceNumber(SongpalMultiChannelEntity, NumberEntity):
    """A speaker's distance from the listening position, as in the Sony app.

    The soundbar delays the nearer speakers so the sound arrives together.
    """

    _attr_entity_category = EntityCategory.CONFIG
    _attr_device_class = NumberDeviceClass.DISTANCE
    _attr_native_unit_of_measurement = UnitOfLength.METERS
    _attr_native_min_value = 0
    _attr_native_max_value = DISTANCE_MAX_CM / 100
    _attr_native_step = 0.1
    _attr_mode = NumberMode.BOX

    def __init__(
        self,
        manager: SongpalGroupManager,
        member: GroupMember,
        key: str,
        channel: str,
    ) -> None:
        """Initialize."""
        super().__init__(manager, member, key)
        self._channel = channel

    @property
    @override
    def available(self) -> bool:
        """Return whether the soundbar reported its distances."""
        return super().available and self._channel in self.member.mc_distance

    @property
    @override
    def native_value(self) -> float | None:
        """Return the distance in metres."""
        value = self.member.mc_distance.get(self._channel)
        return None if value is None else int(value) / 100

    @override
    async def async_set_native_value(self, value: float) -> None:
        """Set the distance."""
        await self._manager.async_set_distance(self.member, self._channel, value)
