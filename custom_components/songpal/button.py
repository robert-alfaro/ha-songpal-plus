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
from .multichannel import STEREO_ROLES, SpeakerRole

type Press = Callable[[SongpalGroupManager, GroupMember], Awaitable[None]]
type Check = Callable[[SongpalGroupManager, GroupMember], bool]


def _in_surround(manager: SongpalGroupManager, member: GroupMember) -> bool:
    return manager.role(member) is SpeakerRole.SURROUND_LEADER


def _in_stereo(manager: SongpalGroupManager, member: GroupMember) -> bool:
    return manager.role(member) in STEREO_ROLES


def _not_in_setup(manager: SongpalGroupManager, member: GroupMember) -> bool:
    # Speakers refuse identify sounds while in a setup (UPnP 810).
    return manager.role(member) is SpeakerRole.NONE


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
                    _in_surround,
                ),
                SongpalButton(
                    manager,
                    member,
                    "test_rear_right",
                    lambda m, s: m.async_play_rear_sound(s, "RIGHT"),
                    _in_surround,
                ),
                SongpalButton(
                    manager,
                    member,
                    "swap_surround",
                    lambda m, s: m.async_swap(s),
                    _in_surround,
                ),
            ]
        if member.can_stereo:
            entities.append(
                # Works from either speaker: it is sent to the pair's master.
                SongpalButton(
                    manager,
                    member,
                    "swap_stereo",
                    lambda m, s: m.async_swap(s),
                    _in_stereo,
                )
            )
        if member.mc is not None and member.mc.has_action("X_PlayReactionSound"):
            entities.append(
                SongpalButton(
                    manager,
                    member,
                    "identify",
                    lambda m, s: m.async_identify(s),
                    _not_in_setup,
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
        available_when: Check,
    ) -> None:
        """Initialize."""
        super().__init__(manager, member, key)
        self._press = press
        self._available_when = available_when

    @property
    @override
    def available(self) -> bool:
        """Return whether the action applies in the speaker's current setup."""
        return super().available and self._available_when(self._manager, self.member)

    @override
    async def async_press(self) -> None:
        """Run the action."""
        await self._press(self._manager, self.member)
