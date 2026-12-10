"""Base entity for Songpal surround/stereo controls."""

from collections.abc import Callable
from typing import override

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import DOMAIN, SIGNAL_GROUP_UPDATED, SIGNAL_MULTICHANNEL_READY
from .group import (
    GROUP_KINDS,
    GroupMember,
    SongpalGroupManager,
    async_get_group_manager,
    group_device_identifier,
    media_player_unique_id,
)

type EntityFactory = Callable[[SongpalGroupManager, GroupMember], list[Entity]]


@callback
def async_setup_multichannel_platform(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
    factory: EntityFactory,
) -> None:
    """Add a platform's entities once a speaker's capabilities are known.

    They are saved on the config entry after the first connection, so the
    entities are added right away from then on, even while the speaker is
    offline (a stereo partner or surround rear in a setup). Before that,
    they are added from a dispatcher signal once the speaker is reached.
    """
    manager = async_get_group_manager(hass)
    added: set[str | None] = set()

    @callback
    def _async_add(entry_id: str) -> None:
        member = manager.get_entry_member(entry_id)
        if entry_id != entry.entry_id or member is None or not member.mc_capability:
            return
        # Called again when the speaker is reached and its capabilities or
        # actions changed; only entities not added yet are added.
        if entities := [
            e for e in factory(manager, member) if e.unique_id not in added
        ]:
            added.update(e.unique_id for e in entities)
            async_add_entities(entities)

    entry.async_on_unload(
        async_dispatcher_connect(hass, SIGNAL_MULTICHANNEL_READY, _async_add)
    )
    _async_add(entry.entry_id)


@callback
def async_when_media_player_known(
    hass: HomeAssistant, entry: ConfigEntry, action: Callable[[str], None]
) -> None:
    """Run action with the media player's unique id once it is registered.

    Entities on the speaker's device need it; on a first setup the media
    player may be registered after the other platforms are set up.
    """
    if (unique_id := media_player_unique_id(hass, entry.entry_id)) is not None:
        action(unique_id)
        return
    unsub: CALLBACK_TYPE | None = None

    @callback
    def _registry_updated(event: Event[er.EventEntityRegistryUpdatedData]) -> None:
        nonlocal unsub
        if event.data["action"] != "create" or unsub is None:
            return
        if (unique_id := media_player_unique_id(hass, entry.entry_id)) is None:
            return
        unsub()
        unsub = None
        action(unique_id)

    unsub = hass.bus.async_listen(er.EVENT_ENTITY_REGISTRY_UPDATED, _registry_updated)
    entry.async_on_unload(lambda: unsub() if unsub else None)


class SongpalMultiChannelEntity(Entity):
    """An entity on a speaker's device, backed by the group manager."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(
        self,
        manager: SongpalGroupManager,
        member: GroupMember,
        key: str,
        group_kind: str | None = None,
    ) -> None:
        """Initialize.

        With group_kind (stereo or surround), the entity is on the group
        device this speaker leads, not on the speaker's own device.
        """
        self._manager = manager
        self._entry_id = member.entry.entry_id
        self._last_member = member
        self._attr_translation_key = key
        # Share the media player's device, whose identifier is the media
        # player's unique id (the MAC address). Found through the registry,
        # so it works while the speaker is offline.
        mp_unique_id = media_player_unique_id(manager.hass, self._entry_id)
        if not mp_unique_id:
            self._attr_unique_id = f"{member.key}_{key}"
            return
        # Unchanged when an entity moves to a group device: it keeps its id.
        self._attr_unique_id = f"{mp_unique_id}_{key}"
        if group_kind is None:
            self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, mp_unique_id)})
            return
        self._attr_device_info = DeviceInfo(
            identifiers={group_device_identifier(mp_unique_id, group_kind)},
            name=manager.group_device_name(member, group_kind),
            manufacturer="Sony Corporation",
            model=GROUP_KINDS[group_kind],
        )

    @property
    def member(self) -> GroupMember:
        """Return the speaker this entity belongs to.

        Falls back to the last known speaker while the entry is being
        unloaded, so state writes during teardown do not fail.
        """
        if (member := self._manager.get_entry_member(self._entry_id)) is not None:
            self._last_member = member
        return self._last_member

    @property
    @override
    def available(self) -> bool:
        """Return whether the speaker, or the setup leader acting for it, is reachable."""
        member = self._manager.get_entry_member(self._entry_id)
        return member is not None and self._manager.mc_usable(member)

    @override
    async def async_added_to_hass(self) -> None:
        """Follow state changes from the manager."""
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, SIGNAL_GROUP_UPDATED, self.async_write_ha_state
            )
        )
