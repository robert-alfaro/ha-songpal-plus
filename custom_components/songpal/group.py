"""Speaker grouping for Songpal devices.

Sony's multiroom ("SongPal Link") grouping is not part of the ScalarWebAPI that
the rest of the integration uses. It is a UPnP service
(urn:schemas-sony-com:service:Group:1) on the device's UPnP description, which
python-songpal wraps in ``songpal.group.GroupControl``.

The manager below only knows entity ids, UPnP locations and UDNs; it never holds
entity instances. Entities are told about changes through a dispatcher signal.
"""

from __future__ import annotations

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
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.service_info.ssdp import ATTR_UPNP_UDN
from homeassistant.util.hass_dict import HassKey

from .const import (
    CONF_ENDPOINT,
    CONF_UDN,
    CONF_UPNP_LOCATION,
    DOMAIN,
    GROUP_ST,
    SCALARWEB_ST,
    SIGNAL_GROUP_UPDATED,
)

_LOGGER = logging.getLogger(__name__)

GROUP_MANAGER: HassKey[SongpalGroupManager] = HassKey(f"{DOMAIN}_group_manager")

REFRESH_INTERVAL = timedelta(seconds=30)
UPNP_TIMEOUT = 10
# Seconds to let speakers settle after a group change before reading it back.
SETTLE_DELAY = 1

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
    """Grouping state of one Songpal entity."""

    entity_id: str
    name: str
    entry: ConfigEntry
    location: str | None = None
    udn: str | None = None
    control: GroupControl | None = None
    unsupported: bool = False
    grouped: bool = False
    is_master: bool = False
    master_udn: str | None = None
    slave_udns: list[str] = field(default_factory=list)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    @property
    def key(self) -> str | None:
        """Return the normalized UDN."""
        return normalize_udn(self.udn)

    @property
    def available(self) -> bool:
        """Return whether grouping can be used for this member."""
        return self.control is not None and self.udn is not None


@callback
def async_get_group_manager(hass: HomeAssistant) -> SongpalGroupManager:
    """Return the group manager, creating it if needed."""
    if (manager := hass.data.get(GROUP_MANAGER)) is None:
        manager = hass.data[GROUP_MANAGER] = SongpalGroupManager(hass)
    return manager


class SongpalGroupManager:
    """Keep track of Songpal speaker groups, by entity id."""

    def __init__(self, hass: HomeAssistant) -> None:
        """Initialize the manager."""
        self.hass = hass
        self._members: dict[str, GroupMember] = {}
        self._unsub_refresh: CALLBACK_TYPE | None = None

    # ------------------------------------------------------------------
    # Registration

    async def async_register(self, entity_id: str, name: str, entry: ConfigEntry) -> None:
        """Start tracking the grouping state of an entity."""
        member = GroupMember(
            entity_id=entity_id,
            name=name,
            entry=entry,
            location=entry.data.get(CONF_UPNP_LOCATION),
            udn=entry.data.get(CONF_UDN),
        )
        self._members[entity_id] = member
        if self._unsub_refresh is None:
            self._unsub_refresh = async_track_time_interval(
                self.hass, self._async_refresh_all, REFRESH_INTERVAL
            )
        await self._async_refresh_and_notify([member])

    @callback
    def async_unregister(self, entity_id: str) -> None:
        """Stop tracking an entity."""
        self._members.pop(entity_id, None)
        if not self._members and self._unsub_refresh is not None:
            self._unsub_refresh()
            self._unsub_refresh = None
        async_dispatcher_send(self.hass, SIGNAL_GROUP_UPDATED)

    # ------------------------------------------------------------------
    # Queries used by the entities

    def supports_grouping(self, entity_id: str) -> bool:
        """Return whether the entity can be grouped."""
        member = self._members.get(entity_id)
        return member is not None and member.available

    def group_members(self, entity_id: str) -> list[str] | None:
        """Return the group of an entity, master first."""
        member = self._members.get(entity_id)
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
        members = [master.entity_id]
        for udn in master.slave_udns:
            if (slave := self._by_udn(udn)) is not None and slave is not master:
                members.append(slave.entity_id)
        # Slaves that report this master even if its SlaveList did not parse.
        for other in self._members.values():
            if (
                other.grouped
                and not other.is_master
                and other.master_udn is not None
                and other.master_udn == master.key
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
            slave = self._members.get(entity_id)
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
                        f"the group ({err}); unjoin {master.entity_id} to "
                        "dissolve the whole group instead"
                    ) from err

        await asyncio.sleep(SETTLE_DELAY)
        await self._async_refresh_and_notify(affected)

    def _slaves_of(self, master: GroupMember) -> list[GroupMember]:
        return [
            self._members[e]
            for e in self._master_group(master)
            if e != master.entity_id and e in self._members
        ]

    def _require(self, entity_id: str) -> GroupMember:
        member = self._members.get(entity_id)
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
                    "Unable to refresh group state of %s: %r", member.entity_id, result
                )
        async_dispatcher_send(self.hass, SIGNAL_GROUP_UPDATED)

    async def _async_refresh(self, member: GroupMember) -> None:
        """Read the group state of one speaker."""
        if member.unsupported:
            return
        if member.control is None and not await self._async_setup_control(member):
            return

        state = await self._call(self._control(member).state())
        _LOGGER.debug("Group state of %s: %s", member.entity_id, state)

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

    async def _async_setup_control(self, member: GroupMember) -> bool:
        """Find the UPnP location/UDN of a speaker and connect to its group service."""
        if member.location is None or member.udn is None:
            await self._async_resolve_upnp(member)
        if member.location is None:
            # Not (yet) seen by SSDP; retried on the next refresh.
            return False

        if member.udn is None:
            member.udn = await self._async_fetch_udn(member.location)
            if member.udn is None:
                return False
            self._async_store(member)

        control = GroupControl(member.location)
        try:
            async with asyncio.timeout(UPNP_TIMEOUT):
                found = await control.connect()
        except (UpnpError, TimeoutError, OSError) as err:
            _LOGGER.debug(
                "Unable to read UPnP description of %s at %s: %r",
                member.entity_id,
                member.location,
                err,
            )
            # The stored location may be stale (new IP/port): look it up again
            # in the SSDP cache next time.
            member.location = None
            return False
        if not found:
            _LOGGER.info(
                "%s has no UPnP group service; grouping disabled for it",
                member.entity_id,
            )
            member.unsupported = True
            return False

        member.control = control
        _LOGGER.debug(
            "Grouping enabled for %s (%s, %s)",
            member.entity_id,
            member.location,
            member.udn,
        )
        return True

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
        if (
            data.get(CONF_UPNP_LOCATION) == member.location
            and data.get(CONF_UDN) == member.udn
        ):
            return
        self.hass.config_entries.async_update_entry(
            member.entry,
            data={**data, CONF_UPNP_LOCATION: member.location, CONF_UDN: member.udn},
        )
