"""Surround and stereo pair switches for Songpal speakers."""

from typing import Any, override

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .entity import SongpalMultiChannelEntity, async_setup_multichannel_platform
from .group import GroupMember, SongpalGroupManager
from .multichannel import SpeakerRole
from .setting_entity import (
    BOOLEAN_TYPES,
    SongpalSettingSwitch,
    async_setup_settings_platform,
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the switches."""

    def _factory(manager: SongpalGroupManager, member: GroupMember):
        entities: list[SwitchEntity] = []
        if member.can_lead_surround:
            entities.append(SurroundSwitch(manager, member, "surround"))
        if member.can_stereo:
            entities.append(StereoPairSwitch(manager, member, "stereo_pair"))
        return entities

    async_setup_multichannel_platform(hass, entry, async_add_entities, _factory)
    # The speaker's own settings.
    async_setup_settings_platform(
        hass, entry, async_add_entities, BOOLEAN_TYPES, SongpalSettingSwitch
    )


class SurroundSwitch(SongpalMultiChannelEntity, SwitchEntity):
    """Use the chosen rear speakers as surrounds of this soundbar."""

    @property
    @override
    def is_on(self) -> bool:
        """Return whether surround is active."""
        return self._manager.role(self.member) is SpeakerRole.SURROUND_LEADER

    @override
    async def async_turn_on(self, **kwargs: Any) -> None:
        """Start surround with the chosen rears."""
        await self._manager.async_set_surround(self.member, True)

    @override
    async def async_turn_off(self, **kwargs: Any) -> None:
        """End surround."""
        await self._manager.async_set_surround(self.member, False)


class StereoPairSwitch(SongpalMultiChannelEntity, SwitchEntity):
    """Pair this speaker (right) with its chosen partner (left)."""

    @property
    @override
    def is_on(self) -> bool:
        """Return whether this speaker is in a stereo pair."""
        return self._manager.role(self.member) in (
            SpeakerRole.STEREO_LEFT,
            SpeakerRole.STEREO_RIGHT,
        )

    @override
    async def async_turn_on(self, **kwargs: Any) -> None:
        """Start the stereo pair."""
        await self._manager.async_set_stereo(self.member, True)

    @override
    async def async_turn_off(self, **kwargs: Any) -> None:
        """End the stereo pair."""
        await self._manager.async_set_stereo(self.member, False)
