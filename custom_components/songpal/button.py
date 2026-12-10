"""Test, identify and swap buttons for Songpal surround/stereo setups."""

from collections.abc import Awaitable, Callable
from typing import override

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .entity import SongpalMultiChannelEntity, async_setup_multichannel_platform
from .group import (
    GROUP_KIND_STEREO,
    GROUP_KIND_SURROUND,
    GroupMember,
    SongpalGroupManager,
)
from .multichannel import STEREO_ROLES, SpeakerRole

type Press = Callable[[SongpalGroupManager, GroupMember], Awaitable[None]]
type Check = Callable[[SongpalGroupManager, GroupMember], bool]


def _in_surround(manager: SongpalGroupManager, member: GroupMember) -> bool:
    return manager.role(member) is SpeakerRole.SURROUND_LEADER


def _leads_stereo(manager: SongpalGroupManager, member: GroupMember) -> bool:
    return manager.role(member) in STEREO_ROLES and manager.owner(member) is member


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
        kinds = manager.group_kinds(member)
        # On the surround group device the soundbar leads.
        if member.can_lead_surround and GROUP_KIND_SURROUND in kinds:
            entities += [
                SongpalButton(
                    manager,
                    member,
                    key,
                    press,
                    _in_surround,
                    group_kind=GROUP_KIND_SURROUND,
                )
                for key, press in (
                    ("test_rear_left", lambda m, s: m.async_play_rear_sound(s, "LEFT")),
                    (
                        "test_rear_right",
                        lambda m, s: m.async_play_rear_sound(s, "RIGHT"),
                    ),
                    ("swap_surround", lambda m, s: m.async_swap(s)),
                    (
                        "separate_surround",
                        lambda m, s: m.async_set_surround(s, False),
                    ),
                )
            ]
        # On the stereo group device this speaker leads.
        if member.can_stereo and GROUP_KIND_STEREO in kinds:
            entities += [
                SongpalButton(
                    manager,
                    member,
                    key,
                    press,
                    _leads_stereo,
                    group_kind=GROUP_KIND_STEREO,
                )
                for key, press in (
                    ("swap_stereo", lambda m, s: m.async_swap(s)),
                    ("unpair_stereo", lambda m, s: m.async_set_stereo(s, False)),
                )
            ]
        if member.can_identify:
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
        group_kind: str | None = None,
    ) -> None:
        """Initialize."""
        super().__init__(manager, member, key, group_kind)
        if group_kind is not None:
            # The group device's own controls.
            self._attr_entity_category = None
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
