"""Speaker grouping for Songpal devices.

Sony's multiroom ("SongPal Link") grouping is not part of the ScalarWebAPI that
the rest of the integration uses. It is a UPnP service
(urn:schemas-sony-com:service:Group:1) on the device's UPnP description, which
python-songpal wraps in ``songpal.group.GroupControl``.

The manager below only knows entity ids, UPnP locations and UDNs; it never holds
entity instances. Entities are told about changes through a dispatcher signal.
"""

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timedelta
import logging
import re
from urllib.parse import urlparse

from async_upnp_client.aiohttp import AiohttpRequester
from async_upnp_client.client_factory import UpnpFactory
from async_upnp_client.exceptions import UpnpError
from songpal.group import GroupControl

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_NAME
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.service_info.ssdp import ATTR_UPNP_UDN
from homeassistant.util.hass_dict import HassKey

from .const import (
    CONF_ENDPOINT,
    CONF_GROUP_DEVICES,
    CONF_MC_ACTIONS,
    CONF_MC_CAPABILITY,
    CONF_STEREO_NAME,
    CONF_STEREO_PARTNER,
    CONF_SURROUND_LEFT,
    CONF_SURROUND_NAME,
    CONF_SURROUND_RIGHT,
    CONF_UDN,
    CONF_UPNP_LOCATION,
    DOMAIN,
    GROUP_ST,
    SCALARWEB_ST,
    SIGNAL_GROUP_UPDATED,
    SIGNAL_MULTICHANNEL_READY,
)
from .multichannel import (
    GROUP_TYPE_NONE,
    GROUP_TYPE_STEREO,
    GROUP_TYPE_SURROUND_DOUBLE,
    GROUP_TYPE_SURROUND_SINGLE,
    OFFSET_CHANNELS,
    OFFSETS,
    STEREO_ROLES,
    MultiChannelControl,
    SpeakerRole,
)

_LOGGER = logging.getLogger(__name__)

GROUP_MANAGER: HassKey[SongpalGroupManager] = HassKey(f"{DOMAIN}_group_manager")

REFRESH_INTERVAL = timedelta(seconds=30)
# MultiChannel actions worth remembering (saved with the capabilities).
KNOWN_ACTIONS = (
    "X_PlayReactionSound",
    "X_PlayRearSound",
    "X_SetGroupName",
    "X_SetOffsetTimeByDistance",
    "X_SetOffsetLevel",
)
UPNP_TIMEOUT = 10
# Seconds to let speakers settle after a group change before reading it back.
SETTLE_DELAY = 1
# Seconds after ending a setup to look for speakers rejoining the network.
REJOIN_DELAY = 15

_UUID_RE = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE
)


def normalize_udn(udn: str | None) -> str | None:
    """Return the bare lower-case uuid of a UDN ("uuid:XXXX" -> "xxxx")."""
    if not udn:
        return None
    if match := _UUID_RE.search(udn):
        return match.group(0).lower()
    return udn.lower().removeprefix("uuid:")


def _parse_udn_list(value: str | None) -> list[str]:
    """Extract the uuids from a SlaveList/MasterUUID style string."""
    if not value:
        return []
    found = [m.lower() for m in _UUID_RE.findall(value)]
    if found:
        return found
    return [u for part in value.split(",") if (u := normalize_udn(part.strip()))]


@dataclass
class GroupMember:
    """Grouping state of one Songpal speaker (config entry)."""

    name: str
    entry: ConfigEntry
    # The speaker's media player, once it is set up (a stereo partner or
    # surround rear is offline while in a setup, so it may never be).
    entity_id: str | None = None
    location: str | None = None
    udn: str | None = None
    control: GroupControl | None = None
    unsupported: bool = False
    grouped: bool = False
    is_master: bool = False
    master_udn: str | None = None
    slave_udns: list[str] = field(default_factory=list)
    # Surround / stereo (MultiChannel service)
    mc: MultiChannelControl | None = None
    mc_unsupported: bool = False
    mc_capability: set[str] = field(default_factory=set)
    mc_actions: set[str] = field(default_factory=set)
    mc_state: dict = field(default_factory=dict)
    # Per channel offsets (soundbar), by kind: Method, and a raw value each.
    mc_offsets: dict[str, dict] = field(default_factory=dict)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    @property
    def can_lead_surround(self) -> bool:
        """Return whether this is a soundbar that can use surround rears."""
        return any(
            c.startswith("SURROUND_") and c.endswith("_FRONT")
            for c in self.mc_capability
        )

    @property
    def can_be_rear(self) -> bool:
        """Return whether this speaker can be a surround rear."""
        return any(
            c.startswith("SURROUND_") and c.endswith("_REAR")
            for c in self.mc_capability
        )

    @property
    def can_stereo(self) -> bool:
        """Return whether this speaker can be half of a stereo pair."""
        return GROUP_TYPE_STEREO in self.mc_capability

    @property
    def mc_type(self) -> str:
        """Return the active GroupType this speaker reports."""
        return (self.mc_state.get("GroupType") or GROUP_TYPE_NONE).upper()

    @property
    def mc_left(self) -> str | None:
        """Return the normalized UDN of the left player this speaker reports."""
        return normalize_udn(self.mc_state.get("LeftPlayer"))

    @property
    def mc_right(self) -> str | None:
        """Return the normalized UDN of the right player this speaker reports."""
        return normalize_udn(self.mc_state.get("RightPlayer"))

    @property
    def can_identify(self) -> bool:
        """Return whether the speaker can announce its side."""
        return "X_PlayReactionSound" in self.mc_actions

    @property
    def offset_kinds(self) -> list[str]:
        """Return the per channel offsets (distance, level) the soundbar takes."""
        if not self.can_lead_surround:
            return []
        return [k for k, (_, set_, _, _) in OFFSETS.items() if set_ in self.mc_actions]

    @property
    def label(self) -> str:
        """Return a name for log messages."""
        return self.entity_id or self.name

    @property
    def key(self) -> str | None:
        """Return the normalized UDN."""
        return normalize_udn(self.udn)

    @property
    def available(self) -> bool:
        """Return whether grouping can be used for this member."""
        return self.control is not None and self.udn is not None


GROUP_KIND_STEREO = "stereo"
GROUP_KIND_SURROUND = "surround"
# Group device kinds, with their device model text.
GROUP_KINDS = {GROUP_KIND_STEREO: "Stereo pair", GROUP_KIND_SURROUND: "Surround"}


def group_device_identifier(mp_unique_id: str, kind: str) -> tuple[str, str]:
    """Return the identifier of the group device a speaker leads."""
    return (DOMAIN, f"{mp_unique_id}_{kind}_group")


def media_player_unique_id(hass: HomeAssistant, entry_id: str) -> str | None:
    """Return the unique id of an entry's media player (its MAC address).

    The speaker device's identifier is this id. Read from the entity
    registry, so it is known while the speaker is offline.
    """
    registry = er.async_get(hass)
    return next(
        (
            reg.unique_id
            for reg in er.async_entries_for_config_entry(registry, entry_id)
            if reg.domain == "media_player"
        ),
        None,
    )


# Entities on group devices, by kind: (platform, key).
GROUP_ENTITIES = {
    GROUP_KIND_STEREO: (
        ("button", "swap_stereo"),
        ("button", "unpair_stereo"),
        ("text", "stereo_name"),
    ),
    GROUP_KIND_SURROUND: (
        ("button", "test_rear_left"),
        ("button", "test_rear_right"),
        ("button", "swap_surround"),
        ("button", "separate_surround"),
        ("text", "surround_name"),
        ("number", "distance_rear_left"),
        ("number", "distance_rear_right"),
        ("number", "level_rear_left"),
        ("number", "level_rear_right"),
    ),
}


@callback
def async_remove_stale_group_entities(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Remove group entities of a speaker that leads no such group device.

    Before group devices, every capable speaker had swap / name entities;
    now only the leader's group device does.
    """
    if (mp_unique_id := media_player_unique_id(hass, entry.entry_id)) is None:
        return
    kinds = set(entry.data.get(CONF_GROUP_DEVICES, []))
    registry = er.async_get(hass)
    for kind, entities in GROUP_ENTITIES.items():
        if kind in kinds:
            continue
        for platform, key in entities:
            entity_id = registry.async_get_entity_id(
                platform, DOMAIN, f"{mp_unique_id}_{key}"
            )
            if entity_id is not None:
                _LOGGER.debug(
                    "Removing %s: %s leads no %s", entity_id, entry.title, kind
                )
                registry.async_remove(entity_id)


@callback
def async_get_group_manager(hass: HomeAssistant) -> SongpalGroupManager:
    """Return the group manager, creating it if needed."""
    if (manager := hass.data.get(GROUP_MANAGER)) is None:
        manager = hass.data[GROUP_MANAGER] = SongpalGroupManager(hass)
    return manager


class SongpalGroupManager:
    """Keep track of Songpal speakers, by config entry id."""

    def __init__(self, hass: HomeAssistant) -> None:
        """Initialize the manager."""
        self.hass = hass
        self._members: dict[str, GroupMember] = {}
        self._unsub_refresh: CALLBACK_TYPE | None = None

    # ------------------------------------------------------------------
    # Registration

    @callback
    def async_register_entry(self, entry: ConfigEntry) -> None:
        """Start tracking a speaker, whether or not it is reachable now.

        Its UDN and surround/stereo capabilities are saved on the entry, so a
        stereo partner or surround rear (offline while in a setup) is still
        known, and its setup controls work through the leader.
        """
        self._members[entry.entry_id] = GroupMember(
            name=entry.data[CONF_NAME],
            entry=entry,
            location=entry.data.get(CONF_UPNP_LOCATION),
            udn=entry.data.get(CONF_UDN),
            mc_capability=set(entry.data.get(CONF_MC_CAPABILITY, [])),
            mc_actions=set(entry.data.get(CONF_MC_ACTIONS, [])),
        )
        if self._unsub_refresh is None:
            self._unsub_refresh = async_track_time_interval(
                self.hass, self._async_refresh_all, REFRESH_INTERVAL
            )
        self._async_update_group_devices()

    @callback
    def async_unregister_entry(self, entry_id: str) -> None:
        """Stop tracking a speaker."""
        self._members.pop(entry_id, None)
        if not self._members and self._unsub_refresh is not None:
            self._unsub_refresh()
            self._unsub_refresh = None
        async_dispatcher_send(self.hass, SIGNAL_GROUP_UPDATED)

    async def async_attach(self, entry: ConfigEntry, entity_id: str) -> None:
        """Link a speaker's media player, and read its state."""
        member = self._members[entry.entry_id]
        member.entity_id = entity_id
        await self._async_refresh_and_notify([member])

    @callback
    def async_rename(self, entry: ConfigEntry, entity_id: str) -> None:
        """Follow a media player entity id change."""
        if (member := self._members.get(entry.entry_id)) is not None:
            member.entity_id = entity_id
        async_dispatcher_send(self.hass, SIGNAL_GROUP_UPDATED)

    @callback
    def async_detach(self, entry: ConfigEntry, entity_id: str) -> None:
        """Unlink a speaker's media player (removed or renamed)."""
        member = self._members.get(entry.entry_id)
        if member is not None and member.entity_id == entity_id:
            member.entity_id = None
        async_dispatcher_send(self.hass, SIGNAL_GROUP_UPDATED)

    # ------------------------------------------------------------------
    # Queries used by the entities

    def get_member(self, entity_id: str) -> GroupMember | None:
        """Return the member for a media player entity id."""
        return next(
            (m for m in self._members.values() if m.entity_id == entity_id), None
        )

    def get_entry_member(self, entry_id: str) -> GroupMember | None:
        """Return the member for a config entry id."""
        return self._members.get(entry_id)

    def mc_usable(self, member: GroupMember) -> bool:
        """Return whether surround/stereo controls work for this speaker.

        Either its own MultiChannel service is reachable, or it is in a setup
        led by a reachable speaker (which then acts for it).
        """
        if member.mc is not None:
            return True
        owner = self.owner(member)
        return owner is not None and owner is not member and owner.mc is not None

    def supports_grouping(self, entity_id: str) -> bool:
        """Return whether the entity can be grouped."""
        member = self.get_member(entity_id)
        return member is not None and member.available

    def group_members(self, entity_id: str) -> list[str] | None:
        """Return the group of an entity, master first."""
        member = self.get_member(entity_id)
        if member is None or not member.available:
            return None
        if not member.grouped:
            return [entity_id]
        if member.is_master:
            return self._master_group(member)
        master = self._by_udn(member.master_udn)
        if master is None:
            # Grouped to a speaker Home Assistant does not manage.
            return [entity_id]
        group = self._master_group(master)
        if entity_id not in group:
            group.append(entity_id)
        return group

    def _master_group(self, master: GroupMember) -> list[str]:
        assert master.entity_id is not None
        slaves = (self._by_udn(udn) for udn in master.slave_udns)
        members = [
            master.entity_id,
            *(
                s.entity_id
                for s in slaves
                if s is not None and s is not master and s.entity_id is not None
            ),
        ]
        # Slaves that report this master even if its SlaveList did not parse.
        for other in self._members.values():
            if (
                other.grouped
                and not other.is_master
                and other.master_udn is not None
                and other.master_udn == master.key
                and other.entity_id is not None
                and other.entity_id not in members
            ):
                members.append(other.entity_id)
        return members

    def _by_udn(self, udn: str | None) -> GroupMember | None:
        key = normalize_udn(udn)
        if key is None:
            return None
        for member in self._members.values():
            if member.key == key:
                return member
        return None

    # ------------------------------------------------------------------
    # Actions

    async def async_join(self, master_id: str, entity_ids: list[str]) -> None:
        """Group entity_ids with master_id as the group master."""
        master = self._require(master_id)
        slaves: list[GroupMember] = []
        for entity_id in entity_ids:
            if entity_id == master_id:
                continue
            slave = self.get_member(entity_id)
            if slave is None or not slave.available:
                raise ServiceValidationError(
                    f"{entity_id} is not a Songpal speaker that supports grouping"
                )
            slaves.append(slave)
        if not slaves:
            return

        async with master.lock:
            await self._async_refresh(master)
            if master.grouped and not master.is_master:
                raise HomeAssistantError(
                    f"{master_id} is a member of another group; unjoin it first"
                )
            control = self._control(master)
            if master.grouped:
                new = [s for s in slaves if s.key not in master.slave_udns]
                if new:
                    await self._call(control.add(",".join(s.udn for s in new)))
            else:
                await self._call(control.create(master.name, [s.udn for s in slaves]))

        # Let the speakers settle before reading back their state.
        await asyncio.sleep(SETTLE_DELAY)
        await self._async_refresh_and_notify([master, *slaves])

    async def async_unjoin(self, entity_id: str) -> None:
        """Remove an entity from its group.

        On the master this dissolves the whole group. On a slave the master is
        asked to drop just that speaker (X_Leave).
        """
        member = self._require(entity_id)
        await self._async_refresh(member)
        if not member.grouped:
            return

        if member.is_master:
            affected = [member, *self._slaves_of(member)]
            async with member.lock:
                await self._call(self._control(member).abort())
        else:
            master = self._by_udn(member.master_udn)
            if master is None or not master.available:
                raise HomeAssistantError(
                    f"The group master of {entity_id} is not managed by Home "
                    "Assistant; ungroup it from the master speaker"
                )
            affected = [master, member]
            async with master.lock:
                try:
                    await self._call(self._control(master).remove(member.udn))
                except HomeAssistantError as err:
                    raise HomeAssistantError(
                        f"The speaker did not accept removing {entity_id} from "
                        f"the group ({err}); unjoin {master.label} to "
                        "dissolve the whole group instead"
                    ) from err

        await asyncio.sleep(SETTLE_DELAY)
        await self._async_refresh_and_notify(affected)

    # ------------------------------------------------------------------
    # Surround / stereo (MultiChannel)

    def role(self, member: GroupMember) -> SpeakerRole:
        """Return the surround/stereo role of a speaker."""
        if member.mc_type != GROUP_TYPE_NONE:
            return self._role_in(member, member)
        # Rears may not report the setup themselves; ask the others.
        for other in self._members.values():
            if other is member or other.mc_type == GROUP_TYPE_NONE:
                continue
            if member.key in (other.mc_left, other.mc_right):
                return self._role_in(other, member)
        return SpeakerRole.NONE

    @staticmethod
    def _role_in(owner: GroupMember, member: GroupMember) -> SpeakerRole:
        surround = owner.mc_type.startswith("SURROUND")
        if member.key is not None and member.key == owner.mc_left:
            return (
                SpeakerRole.SURROUND_REAR_LEFT if surround else SpeakerRole.STEREO_LEFT
            )
        if member.key is not None and member.key == owner.mc_right:
            return (
                SpeakerRole.SURROUND_REAR_RIGHT
                if surround
                else SpeakerRole.STEREO_RIGHT
            )
        if surround:
            return SpeakerRole.SURROUND_LEADER
        # A stereo master lists only its partner; it plays the empty side
        # (right at first, left after a swap).
        if not owner.mc_left and owner.mc_right:
            return SpeakerRole.STEREO_LEFT
        return SpeakerRole.STEREO_RIGHT

    def owner(self, member: GroupMember) -> GroupMember | None:
        """Return the speaker that controls the setup this speaker is part of.

        That is a speaker reporting an active setup that includes this one.
        For surround, prefer the soundbar (not listed as a rear); in a stereo
        pair the master may sit in either slot after a left/right swap.
        """
        matches = [
            cand
            for cand in (
                member,
                *(m for m in self._members.values() if m is not member),
            )
            if cand.mc_type != GROUP_TYPE_NONE
            and (cand is member or member.key in (cand.mc_left, cand.mc_right))
        ]
        for cand in matches:
            if cand.key not in (cand.mc_left, cand.mc_right):
                return cand
        return matches[0] if matches else None

    def rear_candidates(self, leader: GroupMember) -> list[GroupMember]:
        """Return the speakers that can be surround rears for a soundbar."""
        return [m for m in self._members.values() if m is not leader and m.can_be_rear]

    def stereo_candidates(self, member: GroupMember) -> list[GroupMember]:
        """Return the speakers that can be stereo partners of a speaker."""
        return [m for m in self._members.values() if m is not member and m.can_stereo]

    def selected(self, member: GroupMember, option: str) -> GroupMember | None:
        """Return the speaker chosen for a surround/stereo slot."""
        return self._by_udn(member.entry.options.get(option))

    def stereo_partner(self, member: GroupMember) -> GroupMember | None:
        """Return the other speaker of the active pair, else the chosen one."""
        if self.role(member) in STEREO_ROLES and (owner := self.owner(member)):
            if owner is not member:
                return owner
            return self._by_udn(owner.mc_left or owner.mc_right)
        return self.selected(member, CONF_STEREO_PARTNER)

    def current_rear(self, leader: GroupMember, option: str) -> GroupMember | None:
        """Return the active rear for a slot, or the chosen one when inactive."""
        if self.role(leader) is SpeakerRole.SURROUND_LEADER:
            udn = leader.mc_left if option == CONF_SURROUND_LEFT else leader.mc_right
            return self._by_udn(udn)
        return self.selected(leader, option)

    async def async_select(
        self, member: GroupMember, option: str, choice: GroupMember | None
    ) -> None:
        """Remember a surround rear / stereo partner; apply it if active."""
        self.hass.config_entries.async_update_entry(
            member.entry,
            options={**member.entry.options, option: choice.udn if choice else None},
        )
        self._async_update_group_devices()
        if option == CONF_STEREO_PARTNER:
            paired = self.role(member) in STEREO_ROLES
            if paired and choice is not self.stereo_partner(member):
                # Unpair; with a new choice, pair again with this speaker
                # leading (also when it was the partner until now).
                await self.async_set_stereo(member, False)
                if choice is not None:
                    await self.async_set_stereo(member, True)
            else:
                async_dispatcher_send(self.hass, SIGNAL_GROUP_UPDATED)
            return
        if self.role(member) is SpeakerRole.SURROUND_LEADER:
            await self.async_set_surround(member, False)
            await self.async_set_surround(member, True)
        else:
            async_dispatcher_send(self.hass, SIGNAL_GROUP_UPDATED)

    async def _async_leave_multiroom(self, members: list[GroupMember]) -> None:
        """End the multiroom groups these speakers are in.

        A speaker in a multiroom group refuses MultiChannel X_Start.
        """
        masters: dict[str, GroupMember] = {}
        for member in members:
            if member.control is None:
                continue
            await self._async_refresh_group(member)
            if not member.grouped:
                continue
            master = member if member.is_master else self._by_udn(member.master_udn)
            if master is None or master.control is None:
                raise HomeAssistantError(
                    f"{member.name} is in a multiroom group led by a speaker Home "
                    "Assistant does not manage; ungroup it first"
                )
            masters[master.entry.entry_id] = master
        for master in masters.values():
            _LOGGER.info(
                "Ending the multiroom group of %s to start surround/stereo",
                master.label,
            )
            async with master.lock:
                await self._call(self._control(master).abort())
        if masters:
            await asyncio.sleep(SETTLE_DELAY)

    async def async_set_surround(self, leader: GroupMember, on: bool) -> None:
        """Turn surround on (with the chosen rears) or off on a soundbar."""
        mc = self._mc(leader)
        if not on:
            if self.role(leader) is SpeakerRole.SURROUND_LEADER:
                async with leader.lock:
                    await self._call(mc.abort())
                await self._async_settle(rejoin=True)
            return
        left = self.selected(leader, CONF_SURROUND_LEFT)
        right = self.selected(leader, CONF_SURROUND_RIGHT)
        if left is None and right is None:
            raise ServiceValidationError(
                f"Choose the surround rear speakers of {leader.name} first"
            )
        if left is right:
            raise ServiceValidationError("Rear left and rear right must differ")
        group_type = (
            GROUP_TYPE_SURROUND_DOUBLE if left and right else GROUP_TYPE_SURROUND_SINGLE
        )
        await self._async_leave_multiroom([m for m in (leader, left, right) if m])
        async with leader.lock:
            await self._call(
                mc.start(
                    group_type,
                    self._stored_name(leader, CONF_SURROUND_NAME),
                    left.udn if left else "",
                    right.udn if right else "",
                )
            )
        await self._async_settle()

    async def async_set_stereo(self, member: GroupMember, on: bool) -> None:
        """Pair this speaker (right) with its chosen partner (left), or unpair."""
        if not on:
            if (owner := self.owner(member)) is not None:
                async with owner.lock:
                    await self._call(self._mc(owner).abort())
                await self._async_settle(rejoin=True)
            return
        mc = self._mc(member)
        partner = self.selected(member, CONF_STEREO_PARTNER)
        if partner is None:
            raise ServiceValidationError(
                f"Choose the stereo partner of {member.name} first"
            )
        name = self._stored_name(member, CONF_STEREO_NAME)
        await self._async_leave_multiroom([member, partner])
        async with member.lock:
            try:
                await self._call(
                    mc.start(GROUP_TYPE_STEREO, name, partner.udn, member.udn)
                )
            except HomeAssistantError:
                # The app's saved pair lists only the left player; the master
                # may expect an empty RightPlayer.
                _LOGGER.debug("Stereo start with RightPlayer failed, retrying empty")
                await self._call(mc.start(GROUP_TYPE_STEREO, name, partner.udn, ""))
        await self._async_settle()

    async def async_swap(self, member: GroupMember) -> None:
        """Swap left and right of the setup this speaker is part of."""
        owner = self.owner(member)
        if owner is None:
            raise ServiceValidationError(
                f"{member.name} is not in a surround or stereo setup"
            )
        left = owner.mc_state.get("LeftPlayer") or ""
        right = owner.mc_state.get("RightPlayer") or ""
        if owner.mc_type == GROUP_TYPE_STEREO:
            # The master leaves its own side empty; name it explicitly.
            left = left or owner.udn or ""
            right = right or owner.udn or ""
        async with owner.lock:
            await self._call(self._mc(owner).change_lr(right, left))
        if owner.mc_type != GROUP_TYPE_STEREO:
            # Keep the saved rears in step, so the next start uses the swap.
            options = owner.entry.options
            self.hass.config_entries.async_update_entry(
                owner.entry,
                options={
                    **options,
                    CONF_SURROUND_LEFT: options.get(CONF_SURROUND_RIGHT),
                    CONF_SURROUND_RIGHT: options.get(CONF_SURROUND_LEFT),
                },
            )
        await self._async_settle()

    # Setup names

    @staticmethod
    def _stored_name(member: GroupMember, option: str) -> str:
        """Return the saved name for a setup this speaker leads, or a default."""
        if name := member.entry.options.get(option):
            return name
        suffix = "Stereo" if option == CONF_STEREO_NAME else "Surround"
        return f"{member.name} {suffix}"

    def _active_leader(self, member: GroupMember, option: str) -> GroupMember | None:
        """Return the leader of the active setup of this kind, if any."""
        role = self.role(member)
        if option == CONF_STEREO_NAME:
            if role not in STEREO_ROLES:
                return None
        elif role is not SpeakerRole.SURROUND_LEADER:
            return None
        return self.owner(member)

    # Group devices (one per leader and kind: stereo pair, surround)

    @staticmethod
    def group_kinds(member: GroupMember) -> set[str]:
        """Return the kinds of group device this speaker leads."""
        return set(member.entry.data.get(CONF_GROUP_DEVICES, []))

    def group_device_name(self, member: GroupMember, kind: str) -> str:
        """Return the group device's name: the setup's name."""
        option = CONF_STEREO_NAME if kind == GROUP_KIND_STEREO else CONF_SURROUND_NAME
        return self.setup_name(member, option)

    def _wanted_group_kinds(self, member: GroupMember) -> set[str]:
        """Return the group devices a speaker should have.

        One exists once a partner / rear is chosen, or the speaker leads a
        setup; it is kept afterwards, so its entities keep their ids.
        """
        kinds = self.group_kinds(member)
        options = member.entry.options
        role = self.role(member)
        leads = self.owner(member) is member
        if member.can_stereo and (
            options.get(CONF_STEREO_PARTNER) or (role in STEREO_ROLES and leads)
        ):
            kinds.add(GROUP_KIND_STEREO)
        if member.can_lead_surround and (
            options.get(CONF_SURROUND_LEFT)
            or options.get(CONF_SURROUND_RIGHT)
            or role is SpeakerRole.SURROUND_LEADER
        ):
            kinds.add(GROUP_KIND_SURROUND)
        return kinds

    @callback
    def _async_update_group_devices(self) -> None:
        """Save new group devices; their entities are then added."""
        for member in list(self._members.values()):
            kinds = self._wanted_group_kinds(member)
            if kinds == self.group_kinds(member):
                continue
            self.hass.config_entries.async_update_entry(
                member.entry,
                data={**member.entry.data, CONF_GROUP_DEVICES: sorted(kinds)},
            )
            async_dispatcher_send(
                self.hass, SIGNAL_MULTICHANNEL_READY, member.entry.entry_id
            )

    def setup_name(self, member: GroupMember, option: str) -> str:
        """Return the name of the active setup, else the one it would start with."""
        if (leader := self._active_leader(member, option)) is not None and (
            name := leader.mc_state.get("GroupName")
        ):
            return name
        return self._stored_name(member, option)

    async def async_set_setup_name(
        self, member: GroupMember, option: str, name: str
    ) -> None:
        """Save a setup name; rename the setup on the speaker if it is active.

        An empty name goes back to the default.
        """
        leader = self._active_leader(member, option)
        target = leader or member
        self.hass.config_entries.async_update_entry(
            target.entry, options={**target.entry.options, option: name.strip() or None}
        )
        if leader is None:
            async_dispatcher_send(self.hass, SIGNAL_GROUP_UPDATED)
            return
        index = int(leader.mc_state.get("GroupMemoryCurrentIndex") or 0)
        async with leader.lock:
            await self._call(
                self._mc(leader).set_group_name(
                    index, self._stored_name(leader, option)
                )
            )
        await self._async_settle()

    async def async_set_offset(
        self, member: GroupMember, kind: str, channel: str, raw: int
    ) -> None:
        """Set one channel's distance or level (raw value), keeping the others."""
        mc = self._mc(member)
        _, _, low, high = OFFSETS[kind]
        async with member.lock:
            # Read first: the call sets every channel at once.
            current = await self._call(mc.offset(kind))
            values = {c: int(current.get(c) or 0) for c in OFFSET_CHANNELS}
            values[channel] = max(low, min(high, raw))
            await self._call(
                mc.set_offset(kind, current.get("Method") or "CUSTOM", values)
            )
            member.mc_offsets[kind] = await self._call(mc.offset(kind))
        async_dispatcher_send(self.hass, SIGNAL_GROUP_UPDATED)

    async def async_play_rear_sound(self, leader: GroupMember, speaker: str) -> None:
        """Play the soundbar's test sound on a rear (LEFT, RIGHT or BOTH)."""
        if self.role(leader) is not SpeakerRole.SURROUND_LEADER:
            raise ServiceValidationError(f"Turn on surround on {leader.name} first")
        await self._call(self._mc(leader).play_rear_sound(speaker))

    async def async_identify(self, member: GroupMember) -> None:
        """Have the speaker announce its planned side ("left"/"right"), or beep.

        Speakers refuse this (UPnP 810) while a setup is on, so it is meant
        for checking the choices before pairing.
        """
        mc = self._mc(member)
        if not mc.has_action("X_PlayReactionSound"):
            raise ServiceValidationError(f"{member.name} cannot play an identify sound")
        if self.role(member) is not SpeakerRole.NONE:
            raise ServiceValidationError(
                f"{member.name} cannot identify itself while paired; "
                "turn the pair or surround off first"
            )
        await self._call(mc.play_reaction_sound(self.planned_side(member)))

    def planned_side(self, member: GroupMember) -> str:
        """Return LEFT/RIGHT for the side this speaker is chosen for, else TONE."""
        if self.selected(member, CONF_STEREO_PARTNER) is not None:
            return "RIGHT"  # It leads its stereo pair and plays right.
        for other in self._members.values():
            if other is member:
                continue
            if self.selected(other, CONF_STEREO_PARTNER) is member:
                return "LEFT"
            if self.selected(other, CONF_SURROUND_LEFT) is member:
                return "LEFT"
            if self.selected(other, CONF_SURROUND_RIGHT) is member:
                return "RIGHT"
        return "TONE"

    @staticmethod
    def _mc(member: GroupMember) -> MultiChannelControl:
        if member.mc is None:
            raise ServiceValidationError(
                f"Surround/stereo is not available for {member.name}"
            )
        return member.mc

    async def _async_settle(self, rejoin: bool = False) -> None:
        await asyncio.sleep(SETTLE_DELAY)
        await self._async_refresh_all()
        if rejoin:
            # Partners/rears take a while to rejoin the network after a
            # setup ends; look again before the next periodic refresh.
            self.hass.async_create_background_task(
                self._async_refresh_later(REJOIN_DELAY), "songpal-rejoin-refresh"
            )

    async def _async_refresh_later(self, delay: float) -> None:
        await asyncio.sleep(delay)
        await self._async_refresh_all()

    def _slaves_of(self, master: GroupMember) -> list[GroupMember]:
        return [
            m
            for e in self._master_group(master)
            if e != master.entity_id and (m := self.get_member(e)) is not None
        ]

    def _require(self, entity_id: str) -> GroupMember:
        member = self.get_member(entity_id)
        if member is None or not member.available:
            raise ServiceValidationError(
                f"Grouping is not available for {entity_id}: its UPnP group "
                "service was not found"
            )
        return member

    @staticmethod
    def _control(member: GroupMember) -> GroupControl:
        assert member.control is not None
        return member.control

    @staticmethod
    async def _call(coro):
        try:
            async with asyncio.timeout(UPNP_TIMEOUT):
                return await coro
        except (UpnpError, TimeoutError, OSError) as err:
            raise HomeAssistantError(f"Songpal group call failed: {err!r}") from err

    # ------------------------------------------------------------------
    # State refresh

    async def _async_refresh_all(self, _now: datetime | None = None) -> None:
        await self._async_refresh_and_notify(list(self._members.values()))

    async def _async_refresh_and_notify(self, members: list[GroupMember]) -> None:
        results = await asyncio.gather(
            *(self._async_refresh(m) for m in members), return_exceptions=True
        )
        for member, result in zip(members, results, strict=True):
            if isinstance(result, Exception):
                _LOGGER.debug(
                    "Unable to refresh group state of %s: %r", member.label, result
                )
        self._async_infer_capabilities()
        self._async_update_group_devices()
        self._async_link_devices()
        async_dispatcher_send(self.hass, SIGNAL_GROUP_UPDATED)

    @callback
    def _async_link_devices(self) -> None:
        """Link speakers to the group device of the setup they are in.

        While a setup is on, its speakers (leader and partner / rears) are
        "Connected via" its group device; cleared when it ends. The group
        device's name follows the setup's name.
        """
        registry = dr.async_get(self.hass)
        for member in self._members.values():
            device = self._speaker_device(registry, member)
            if device is None:
                continue
            via = None
            if (owner := self.owner(member)) is not None:
                kind = (
                    GROUP_KIND_STEREO
                    if owner.mc_type == GROUP_TYPE_STEREO
                    else GROUP_KIND_SURROUND
                )
                via = self._group_device(registry, owner, kind)
                if via is None and owner is not member:
                    # No group device (yet): link to the leader itself.
                    via = self._speaker_device(registry, owner)
            via_id = via.id if via is not None else None
            if device.via_device_id != via_id:
                registry.async_update_device(device.id, via_device_id=via_id)
            for kind in self.group_kinds(member):
                group = self._group_device(registry, member, kind)
                name = self.group_device_name(member, kind)
                if group is not None and group.name != name:
                    registry.async_update_device(group.id, name=name)

    def _speaker_device(
        self, registry: dr.DeviceRegistry, member: GroupMember
    ) -> dr.DeviceEntry | None:
        if (
            unique_id := media_player_unique_id(self.hass, member.entry.entry_id)
        ) is None:
            return None
        return registry.async_get_device_by_identifier(
            (DOMAIN, unique_id), member.entry.entry_id
        )

    def _group_device(
        self, registry: dr.DeviceRegistry, member: GroupMember, kind: str
    ) -> dr.DeviceEntry | None:
        if (
            unique_id := media_player_unique_id(self.hass, member.entry.entry_id)
        ) is None:
            return None
        return registry.async_get_device_by_identifier(
            group_device_identifier(unique_id, kind), member.entry.entry_id
        )

    @callback
    def _async_infer_capabilities(self) -> None:
        """Give an offline speaker in a setup the capability it is used with.

        A stereo partner or surround rear that has never been reached (so
        has no saved capabilities) still gets its controls this way. They
        are not saved: the real ones are, once the speaker is reached.
        """
        for member in self._members.values():
            if member.mc_capability or member.key is None:
                continue
            for other in self._members.values():
                if (
                    other is member
                    or other.mc_type == GROUP_TYPE_NONE
                    or member.key not in (other.mc_left, other.mc_right)
                ):
                    continue
                member.mc_capability = {
                    GROUP_TYPE_STEREO
                    if other.mc_type == GROUP_TYPE_STEREO
                    else GROUP_TYPE_SURROUND_DOUBLE
                }
                async_dispatcher_send(
                    self.hass, SIGNAL_MULTICHANNEL_READY, member.entry.entry_id
                )
                break

    async def _async_refresh(self, member: GroupMember) -> None:
        """Read the group and surround/stereo state of one speaker."""
        await self._async_setup_control(member)
        if member.mc is not None:
            member.mc_state = await self._call(member.mc.state())
            for kind in member.offset_kinds:
                member.mc_offsets[kind] = await self._call(member.mc.offset(kind))
        if member.control is not None:
            await self._async_refresh_group(member)

    async def _async_refresh_group(self, member: GroupMember) -> None:
        """Read the multiroom group state of one speaker."""
        state = await self._call(self._control(member).state())
        _LOGGER.debug("Group state of %s: %s", member.label, state)

        mode = (state.GroupMode or "IDLE").upper()
        member.grouped = mode != "IDLE"
        if not member.grouped:
            member.is_master = False
            member.master_udn = None
            member.slave_udns = []
            return

        masters = _parse_udn_list(state.MasterUUID)
        master_udn = masters[0] if masters else None
        if master_udn is None or master_udn == member.key:
            member.is_master = True
            member.master_udn = None
            member.slave_udns = [
                u for u in _parse_udn_list(state.SlaveList) if u != member.key
            ]
        else:
            member.is_master = False
            member.master_udn = master_udn
            member.slave_udns = []

    async def _async_setup_control(self, member: GroupMember) -> None:
        """Connect to the UPnP group and MultiChannel services, once each."""
        group_needed = member.control is None and not member.unsupported
        mc_needed = member.mc is None and not member.mc_unsupported
        if not group_needed and not mc_needed:
            return
        if not await self._async_resolve_location(member):
            return
        if group_needed:
            await self._async_setup_group_control(member)
        if mc_needed and member.location is not None:
            await self._async_setup_multichannel(member)

    async def _async_resolve_location(self, member: GroupMember) -> bool:
        """Make sure the UPnP location and UDN of a speaker are known."""
        if member.location is None or member.udn is None:
            await self._async_resolve_upnp(member)
        if member.location is None:
            # Not in the SSDP cache: try the saved one again (an offline
            # stereo partner keeps its address when it comes back).
            member.location = member.entry.data.get(CONF_UPNP_LOCATION)
            member.udn = member.udn or member.entry.data.get(CONF_UDN)
        if member.location is None:
            # Not (yet) seen by SSDP; retried on the next refresh.
            return False

        if member.udn is None:
            member.udn = await self._async_fetch_udn(member.location)
            if member.udn is None:
                return False
            self._async_store(member)
        return True

    async def _async_setup_group_control(self, member: GroupMember) -> None:
        """Connect to the UPnP multiroom group service."""
        assert member.location is not None
        control = GroupControl(member.location)
        try:
            async with asyncio.timeout(UPNP_TIMEOUT):
                found = await control.connect()
        except (UpnpError, TimeoutError, OSError) as err:
            _LOGGER.debug(
                "Unable to read UPnP description of %s at %s: %r",
                member.label,
                member.location,
                err,
            )
            # The stored location may be stale (new IP/port): look it up again
            # in the SSDP cache next time.
            member.location = None
            return
        if not found:
            _LOGGER.info(
                "%s has no UPnP group service; grouping disabled for it",
                member.label,
            )
            member.unsupported = True
            return

        member.control = control
        _LOGGER.debug(
            "Grouping enabled for %s (%s, %s)",
            member.label,
            member.location,
            member.udn,
        )

    async def _async_setup_multichannel(self, member: GroupMember) -> None:
        """Connect to the UPnP MultiChannel (surround/stereo) service."""
        assert member.location is not None
        mc = MultiChannelControl(member.location)
        try:
            async with asyncio.timeout(UPNP_TIMEOUT):
                if not await mc.connect():
                    _LOGGER.info(
                        "%s has no MultiChannel service; no surround/stereo",
                        member.label,
                    )
                    member.mc_unsupported = True
                    return
                capability = await mc.capability()
        except (UpnpError, TimeoutError, OSError) as err:
            _LOGGER.debug("Unable to set up MultiChannel for %s: %r", member.label, err)
            return
        member.mc = mc
        actions = {a for a in KNOWN_ACTIONS if mc.has_action(a)}
        known = member.mc_capability == capability and member.mc_actions == actions
        member.mc_capability = capability
        member.mc_actions = actions
        _LOGGER.debug(
            "Surround/stereo enabled for %s, capability %s",
            member.label,
            capability,
        )
        self._async_store(member)
        if not known:
            async_dispatcher_send(
                self.hass, SIGNAL_MULTICHANNEL_READY, member.entry.entry_id
            )

    async def _async_resolve_upnp(self, member: GroupMember) -> None:
        """Look the speaker up in the SSDP discovery cache by host."""
        if "ssdp" not in self.hass.config.components:
            return
        # Imported here so the integration still loads without ssdp.
        from homeassistant.components import ssdp  # noqa: PLC0415

        host = urlparse(member.entry.data[CONF_ENDPOINT]).hostname
        for st in (SCALARWEB_ST, GROUP_ST):
            for info in await ssdp.async_get_discovery_info_by_st(self.hass, st):
                if urlparse(info.ssdp_location or "").hostname != host:
                    continue
                member.location = info.ssdp_location
                member.udn = info.upnp.get(ATTR_UPNP_UDN) or info.ssdp_udn
                self._async_store(member)
                return

    @staticmethod
    async def _async_fetch_udn(location: str) -> str | None:
        try:
            async with asyncio.timeout(UPNP_TIMEOUT):
                device = await UpnpFactory(AiohttpRequester()).async_create_device(
                    location
                )
        except (UpnpError, TimeoutError, OSError) as err:
            _LOGGER.debug("Unable to read UDN from %s: %r", location, err)
            return None
        return device.udn

    @callback
    def _async_store(self, member: GroupMember) -> None:
        """Remember the UPnP details on the config entry."""
        data = member.entry.data
        new = {**data, CONF_UPNP_LOCATION: member.location, CONF_UDN: member.udn}
        if member.mc_capability:
            new[CONF_MC_CAPABILITY] = sorted(member.mc_capability)
            new[CONF_MC_ACTIONS] = sorted(member.mc_actions)
        if new != data:
            self.hass.config_entries.async_update_entry(member.entry, data=new)
