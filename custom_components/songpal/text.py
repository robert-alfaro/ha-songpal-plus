"""Stereo pair and surround names for Songpal speakers."""

from typing import override

from homeassistant.components.text import TextEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import CONF_STEREO_NAME, CONF_SURROUND_NAME
from .entity import SongpalMultiChannelEntity, async_setup_multichannel_platform
from .group import (
    GROUP_KIND_STEREO,
    GROUP_KIND_SURROUND,
    GroupMember,
    SongpalGroupManager,
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the name fields."""

    def _factory(manager: SongpalGroupManager, member: GroupMember):
        entities: list[TextEntity] = []
        # On the group devices this speaker leads.
        kinds = manager.group_kinds(member)
        if member.can_lead_surround and GROUP_KIND_SURROUND in kinds:
            entities.append(
                SetupNameText(
                    manager,
                    member,
                    "surround_name",
                    CONF_SURROUND_NAME,
                    GROUP_KIND_SURROUND,
                )
            )
        if member.can_stereo and GROUP_KIND_STEREO in kinds:
            entities.append(
                SetupNameText(
                    manager, member, "stereo_name", CONF_STEREO_NAME, GROUP_KIND_STEREO
                )
            )
        return entities

    async_setup_multichannel_platform(hass, entry, async_add_entities, _factory)


class SetupNameText(SongpalMultiChannelEntity, TextEntity):
    """The name of a stereo pair or surround setup.

    Shows the active setup's name, else the name the next start will use.
    Setting it renames an active setup on the speaker; it is also saved for
    the next start. An empty value goes back to the default name.
    """

    _attr_entity_category = EntityCategory.CONFIG
    _attr_native_min = 0

    def __init__(
        self,
        manager: SongpalGroupManager,
        member: GroupMember,
        key: str,
        option: str,
        group_kind: str,
    ) -> None:
        """Initialize."""
        super().__init__(manager, member, key, group_kind)
        self._option = option

    @property
    @override
    def native_value(self) -> str:
        """Return the setup name."""
        return self._manager.setup_name(self.member, self._option)

    @override
    async def async_set_value(self, value: str) -> None:
        """Set the setup name."""
        await self._manager.async_set_setup_name(self.member, self._option, value)
