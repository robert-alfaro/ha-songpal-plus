# Runs inside a Home Assistant core checkout (2026.12.1): copy custom_components/songpal
# over homeassistant/components/songpal and this file into tests/components/songpal/.
"""Test songpal grouping via media_player join/unjoin."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest
from pytest_homeassistant.common import MockConfigEntry

from homeassistant.components import media_player
from homeassistant.components.media_player import MediaPlayerEntityFeature
from homeassistant.components.songpal.const import (
    CONF_ENDPOINT,
    CONF_UDN,
    CONF_UPNP_LOCATION,
    DOMAIN,
)
from homeassistant.const import CONF_NAME
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from . import _create_mocked_device

A, B, C = "media_player.speaker_a", "media_player.speaker_b", "media_player.speaker_c"
UDN = {
    A: "uuid:00000000-0000-1010-8000-00000000000a",
    B: "uuid:00000000-0000-1010-8000-00000000000b",
    C: "uuid:00000000-0000-1010-8000-00000000000c",
}
HOSTS = {A: "10.0.0.1", B: "10.0.0.2", C: "10.0.0.3"}


def _bare(udn: str) -> str:
    return udn.removeprefix("uuid:")


class FakeNetwork:
    """Simulate the UPnP group state of several speakers."""

    def __init__(self) -> None:
        self.state = {_bare(u): self._idle() for u in UDN.values()}
        self.leave_fails = False
        self.calls: list[tuple] = []

    @staticmethod
    def _idle():
        return {"GroupMode": "IDLE", "MasterUUID": "", "SlaveList": ""}

    def control(self, url: str):
        net = self
        eid = next(e for e, h in HOSTS.items() if f"//{h}:" in url)
        me = _bare(UDN[eid])

        class Control:
            async def connect(self):
                return True

            async def state(self):
                return SimpleNamespace(**net.state[me])

            async def create(self, name, slaves):
                net.calls.append(("create", me, list(slaves)))
                net._group(me, [_bare(s) for s in slaves])

            async def add(self, slaves):
                net.calls.append(("add", me, slaves))
                current = [_bare(s) for s in net.state[me]["SlaveList"].split(",") if s]
                net._group(me, current + [_bare(s) for s in slaves.split(",")])

            async def remove(self, slaves):
                net.calls.append(("remove", me, slaves))
                if net.leave_fails:
                    raise OSError("X_Leave not supported")
                current = [_bare(s) for s in net.state[me]["SlaveList"].split(",") if s]
                gone = _bare(slaves)
                net.state[gone] = net._idle()
                net._group(me, [s for s in current if s != gone])

            async def abort(self):
                net.calls.append(("abort", me))
                for s in net.state[me]["SlaveList"].split(","):
                    if s:
                        net.state[_bare(s)] = net._idle()
                net.state[me] = net._idle()

        return Control()

    def _group(self, master, slaves):
        # Real devices report uuids with the prefix in SlaveList.
        self.state[master] = {
            "GroupMode": "GROUP",
            "MasterUUID": "",
            "SlaveList": ",".join(f"uuid:{s}" for s in slaves),
        }
        for s in slaves:
            self.state[s] = {
                "GroupMode": "GROUP",
                "MasterUUID": f"uuid:{master}",
                "SlaveList": "",
            }


@pytest.fixture
async def network(hass: HomeAssistant):
    """Set up three grouping-capable speakers."""
    net = FakeNetwork()
    devices = {}
    for i, eid in enumerate((A, B, C)):
        name = eid.split(".")[1].replace("_", " ").title()
        endpoint = f"http://{HOSTS[eid]}:10000/sony"
        data = {CONF_NAME: name, CONF_ENDPOINT: endpoint}
        # Speaker C was added manually: no UPnP data stored, found via SSDP.
        if eid != C:
            data[CONF_UPNP_LOCATION] = f"http://{HOSTS[eid]}:52323/dmr.xml"
            data[CONF_UDN] = UDN[eid]
        MockConfigEntry(domain=DOMAIN, data=data).add_to_hass(hass)
        devices[endpoint] = _create_mocked_device(wired_mac=f"mac{i}")

    async def fake_ssdp(hass, st):
        return [
            SimpleNamespace(
                ssdp_location=f"http://{HOSTS[C]}:52323/dmr.xml",
                ssdp_udn=UDN[C],
                upnp={"UDN": UDN[C]},
            )
        ]

    hass.config.components.add("ssdp")
    with (
        patch(
            "homeassistant.components.songpal.media_player.Device",
            side_effect=lambda endpoint: devices[endpoint],
        ),
        patch(
            "homeassistant.components.songpal.group.GroupControl",
            side_effect=net.control,
        ),
        patch(
            "homeassistant.components.ssdp.async_get_discovery_info_by_st",
            side_effect=fake_ssdp,
        ),
        patch("homeassistant.components.songpal.group.SETTLE_DELAY", 0),
    ):
        # Setting up one entry sets up the integration and all its entries.
        entry = hass.config_entries.async_entries(DOMAIN)[0]
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        yield net


def _members(hass: HomeAssistant, eid: str):
    return hass.states.get(eid).attributes.get("group_members")


async def _join(hass, master, members):
    await hass.services.async_call(
        media_player.DOMAIN,
        "join",
        {"entity_id": master, "group_members": members},
        blocking=True,
    )


async def _unjoin(hass, eid):
    await hass.services.async_call(
        media_player.DOMAIN, "unjoin", {"entity_id": eid}, blocking=True
    )


async def test_setup_grouping(hass: HomeAssistant, network: FakeNetwork) -> None:
    """All speakers support grouping; C's UPnP data is resolved and stored."""
    for eid in (A, B, C):
        state = hass.states.get(eid)
        assert state.attributes["supported_features"] & MediaPlayerEntityFeature.GROUPING
        assert _members(hass, eid) == [eid]
    entry_c = next(
        e
        for e in hass.config_entries.async_entries(DOMAIN)
        if HOSTS[C] in e.data[CONF_ENDPOINT]
    )
    assert entry_c.data[CONF_UDN] == UDN[C]
    assert entry_c.data[CONF_UPNP_LOCATION].startswith(f"http://{HOSTS[C]}")


async def test_join_add_unjoin(hass: HomeAssistant, network: FakeNetwork) -> None:
    """Create a group, extend it, drop a slave, then dissolve it."""
    await _join(hass, A, [B])
    assert network.calls[-1] == ("create", _bare(UDN[A]), [UDN[B]])
    for eid in (A, B):
        assert _members(hass, eid) == [A, B]
    assert _members(hass, C) == [C]

    await _join(hass, A, [B, C])
    assert network.calls[-1] == ("add", _bare(UDN[A]), UDN[C])
    for eid in (A, B, C):
        assert _members(hass, eid) == [A, B, C]

    # Slave leaves: the master is asked to drop it.
    await _unjoin(hass, C)
    assert network.calls[-1] == ("remove", _bare(UDN[A]), UDN[C])
    assert _members(hass, A) == [A, B]
    assert _members(hass, C) == [C]

    # Master leaves: the group is dissolved.
    await _unjoin(hass, A)
    assert network.calls[-1] == ("abort", _bare(UDN[A]))
    for eid in (A, B, C):
        assert _members(hass, eid) == [eid]


async def test_slave_unjoin_unsupported(
    hass: HomeAssistant, network: FakeNetwork
) -> None:
    """A device refusing X_Leave gives a helpful error."""
    await _join(hass, A, [B])
    network.leave_fails = True
    with pytest.raises(HomeAssistantError, match="unjoin media_player.speaker_a"):
        await _unjoin(hass, B)


async def test_join_on_slave_rejected(
    hass: HomeAssistant, network: FakeNetwork
) -> None:
    """A slave cannot become master of another group."""
    await _join(hass, A, [B])
    with pytest.raises(HomeAssistantError, match="another group"):
        await _join(hass, B, [C])


async def test_external_group_change(
    hass: HomeAssistant, network: FakeNetwork
) -> None:
    """Groups made outside HA (Sony app) show up on the periodic refresh."""
    from datetime import timedelta

    from pytest_homeassistant.common import async_fire_time_changed

    from homeassistant.util import dt as dt_util

    network._group(_bare(UDN[B]), [_bare(UDN[C])])
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=31))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert _members(hass, C) == [B, C]
    assert _members(hass, A) == [A]
