"""Base entity for Songpal surround/stereo controls."""

from collections.abc import Callable
from typing import override

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import DOMAIN, SIGNAL_GROUP_UPDATED, SIGNAL_MULTICHANNEL_READY
from .group import GroupMember, SongpalGroupManager, async_get_group_manager

type EntityFactory = Callable[[SongpalGroupManager, GroupMember], list[Entity]]


@callback
def async_setup_multichannel_platform(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
    factory: EntityFactory,
) -> None:
    """Add a platform's entities once a speaker's MultiChannel service is known.

    The capabilities (soundbar, rear, stereo) are only known after the media
    player has found the speaker's UPnP description, so entities are added
    later, from a dispatcher signal.
    """
    manager = async_get_group_manager(hass)
    added: set[str] = set()

    @callback
    def _async_add(entity_id: str) -> None:
        member = manager.get_member(entity_id)
        if (
            member is None
            or member.mc is None
            or member.entry.entry_id != entry.entry_id
            or entity_id in added
        ):
            return
        added.add(entity_id)
        if entities := factory(manager, member):
            async_add_entities(entities)

    entry.async_on_unload(
        async_dispatcher_connect(hass, SIGNAL_MULTICHANNEL_READY, _async_add)
    )
    for member in manager.multichannel_members():
        _async_add(member.entity_id)


class SongpalMultiChannelEntity(Entity):
    """An entity on a speaker's device, backed by the group manager."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(
        self, manager: SongpalGroupManager, member: GroupMember, key: str
    ) -> None:
        """Initialize."""
        self._manager = manager
        self._media_player_id = member.entity_id
        self._last_member = member
        self._attr_translation_key = key
        # Same config entry as the media player: share its device, whose
        # identifier is the media player's unique id (the MAC address).
        registry_entry = er.async_get(manager.hass).async_get(member.entity_id)
        if registry_entry is not None and registry_entry.unique_id:
            self._attr_unique_id = f"{registry_entry.unique_id}_{key}"
            self._attr_device_info = DeviceInfo(
                identifiers={(DOMAIN, registry_entry.unique_id)}
            )
        else:
            self._attr_unique_id = f"{member.key}_{key}"

    @property
    def member(self) -> GroupMember:
        """Return the speaker this entity belongs to.

        Falls back to the last known speaker while the media player is being
        unloaded, so state writes during teardown do not fail.
        """
        if (member := self._manager.get_member(self._media_player_id)) is not None:
            self._last_member = member
        return self._last_member

    @property
    @override
    def available(self) -> bool:
        """Return whether the speaker's MultiChannel service is reachable."""
        member = self._manager.get_member(self._media_player_id)
        return member is not None and member.mc is not None

    @override
    async def async_added_to_hass(self) -> None:
        """Follow state changes from the manager."""
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, SIGNAL_GROUP_UPDATED, self.async_write_ha_state
            )
        )
