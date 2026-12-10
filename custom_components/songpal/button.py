"""Test, identify and swap buttons for Songpal surround/stereo setups."""

from collections.abc import Awaitable, Callable
from typing import override

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .entity import SongpalMultiChannelEntity, async_setup_multichannel_platform
from .group import GroupMember, SongpalGroupManager

type Press = Callable[[SongpalGroupManager, GroupMember], Awaitable[None]]


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the buttons."""

    def _factory(manager: SongpalGroupManager, member: GroupMember):
        entities: list[ButtonEntity] = []
        if member.can_lead_surround:
            entities += [
                SongpalButton(
                    manager,
                    member,
                    "test_rear_left",
                    lambda m, s: m.async_play_rear_sound(s, "LEFT"),
                ),
                SongpalButton(
                    manager,
                    member,
                    "test_rear_right",
                    lambda m, s: m.async_play_rear_sound(s, "RIGHT"),
                ),
                SongpalButton(
                    manager, member, "swap_surround", lambda m, s: m.async_swap(s)
                ),
            ]
        if member.can_stereo:
            entities.append(
                SongpalButton(
                    manager,
                    member,
                    "swap_stereo",
                    lambda m, s: m.async_swap(s),
                    master_only=True,
                )
            )
        if member.mc is not None and member.mc.has_action("X_PlayReactionSound"):
            entities.append(
                SongpalButton(
                    manager,
                    member,
                    "identify",
                    lambda m, s: m.async_identify(s),
                    master_only=True,
                )
            )
        return entities

    async_setup_multichannel_platform(hass, entry, async_add_entities, _factory)


class SongpalButton(SongpalMultiChannelEntity, ButtonEntity):
    """A button calling a group manager action."""

    _attr_entity_category = EntityCategory.CONFIG

    def __init__(
        self,
        manager: SongpalGroupManager,
        member: GroupMember,
        key: str,
        press: Press,
        master_only: bool = False,
    ) -> None:
        """Initialize."""
        super().__init__(manager, member, key)
        self._press = press
        self._master_only = master_only

    @property
    @override
    def available(self) -> bool:
        """Return False on a speaker another one controls (it is offline)."""
        if not super().available:
            return False
        return not (self._master_only and self._manager.follows_other(self.member))

    @override
    async def async_press(self) -> None:
        """Run the action."""
        await self._press(self._manager, self.member)
