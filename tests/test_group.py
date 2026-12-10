# Runs inside a Home Assistant core checkout (2026.12.1): copy custom_components/songpal
# over homeassistant/components/songpal and this file into tests/components/songpal/.
"""Test songpal grouping via media_player join/unjoin."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest
from pytest_homeassistant.common import MockConfigEntry
from songpal import SongpalException

from homeassistant.components import media_player
from homeassistant.components.media_player import MediaPlayerEntityFeature
from homeassistant.components.songpal.const import (
    CONF_ENDPOINT,
    CONF_MC_ACTIONS,
    CONF_MC_CAPABILITY,
    CONF_UDN,
    CONF_UPNP_LOCATION,
    DOMAIN,
    SIGNAL_GROUP_UPDATED,
)
from homeassistant.components.songpal.group import async_get_group_manager
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_NAME
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_send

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
        # MultiChannel: A is a soundbar, B and C can be rears or a stereo pair.
        self.mc = {_bare(u): self._mc_idle() for u in UDN.values()}
        self.stereo_needs_empty_right = False
        # The soundbar's speaker distances (cm), as the HT-NT5 reports them.
        self.offsets = {
            "distance": {
                "Method": "CUSTOM",
                "FL": 300,
                "C": 300,
                "FR": 300,
                "SL": 300,
                "SR": 300,
                "SW": 0,
            },
            "level": {
                "Method": "CUSTOM",
                **dict.fromkeys(("FL", "C", "FR", "SL", "SR", "SW"), 0),
            },
        }
        # Speakers off the home network (a stereo partner while paired).
        self.offline: set[str] = set()

    @staticmethod
    def _mc_idle():
        return {
            "State": "IDLE",
            "GroupType": "NONE",
            "LeftPlayer": "",
            "RightPlayer": "",
        }

    def multichannel(self, url: str):
        net = self
        eid = next(e for e, h in HOSTS.items() if f"//{h}:" in url)
        me = _bare(UDN[eid])

        class MultiChannel:
            async def connect(self):
                if eid in net.offline:
                    raise OSError("no route to host")
                return True

            def has_action(self, action):
                if action == "X_PlayReactionSound":
                    return eid != A
                if action.startswith("X_SetOffset"):
                    return eid == A
                return True

            async def capability(self):
                if eid == A:
                    return {"SURROUND_DOUBLE_FRONT"}
                return {"SURROUND_DOUBLE_REAR", "STEREO"}

            async def state(self):
                return dict(net.mc[me])

            async def start(self, group_type, name, left, right):
                net.calls.append(("mc_start", eid, group_type, name, left, right))
                if group_type == "STEREO" and right and net.stereo_needs_empty_right:
                    raise OSError("bad RightPlayer")
                # Only the leader/master reports the setup; like the real
                # SRS-ZR5, a stereo master leaves its own side empty.
                net.mc[me] = {
                    "State": "ACTIVE",
                    "GroupType": group_type,
                    "GroupName": name,
                    "GroupMemoryCurrentIndex": 0,
                    "LeftPlayer": "" if _bare(left) == me else left,
                    "RightPlayer": "" if _bare(right) == me else right,
                }

            async def abort(self):
                net.calls.append(("mc_abort", eid))
                net.mc[me] = net._mc_idle()

            async def change_lr(self, left, right):
                net.calls.append(("mc_change_lr", eid, left, right))
                if not left or not right:
                    raise OSError("X_ChangeLR failed (816)")
                net.mc[me]["LeftPlayer"] = "" if _bare(left) == me else left
                net.mc[me]["RightPlayer"] = "" if _bare(right) == me else right

            async def offset(self, kind):
                return dict(net.offsets[kind])

            async def set_offset(self, kind, method, values):
                net.calls.append(("mc_set_offset", eid, kind, method, values))
                net.offsets[kind] = {"Method": method, **values}

            async def set_group_name(self, index, name):
                net.calls.append(("mc_set_name", eid, index, name))
                net.mc[me]["GroupName"] = name

            async def play_rear_sound(self, speaker):
                net.calls.append(("rear_sound", eid, speaker))

            async def play_reaction_sound(self, sound):
                net.calls.append(("reaction_sound", eid, sound))

        return MultiChannel()

    @staticmethod
    def _idle():
        return {"GroupMode": "IDLE", "MasterUUID": "", "SlaveList": ""}

    def control(self, url: str):
        net = self
        eid = next(e for e, h in HOSTS.items() if f"//{h}:" in url)
        me = _bare(UDN[eid])

        class Control:
            async def connect(self):
                if eid in net.offline:
                    raise OSError("no route to host")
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

    net.devices = {eid: devices[f"http://{HOSTS[eid]}:10000/sony"] for eid in (A, B, C)}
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
            "homeassistant.components.songpal.group.MultiChannelControl",
            side_effect=net.multichannel,
        ),
        patch(
            "homeassistant.components.ssdp.async_get_discovery_info_by_st",
            side_effect=fake_ssdp,
        ),
        patch("homeassistant.components.songpal.group.SETTLE_DELAY", 0),
        patch("homeassistant.components.songpal.group.REJOIN_DELAY", 0),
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
        assert (
            state.attributes["supported_features"] & MediaPlayerEntityFeature.GROUPING
        )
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


async def test_external_group_change(hass: HomeAssistant, network: FakeNetwork) -> None:
    """Groups made outside HA (Sony app) show up on the periodic refresh."""
    from datetime import timedelta

    from pytest_homeassistant.common import async_fire_time_changed

    from homeassistant.util import dt as dt_util

    network._group(_bare(UDN[B]), [_bare(UDN[C])])
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=31))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert _members(hass, C) == [B, C]
    assert _members(hass, A) == [A]


# ----------------------------------------------------------------------
# Surround / stereo


def _device(hass, entity_id):
    reg = er.async_get(hass).async_get(entity_id)
    return dr.async_get(hass).async_get(reg.device_id)


def _state(hass, entity_id):
    state = hass.states.get(entity_id)
    assert state is not None, entity_id
    return state.state


async def _svc(hass, domain, service, entity_id, **data):
    await hass.services.async_call(
        domain, service, {"entity_id": entity_id, **data}, blocking=True
    )


ROLE_B = "sensor.speaker_b_speaker_role"
ROLE_C = "sensor.speaker_c_speaker_role"
ROLE_A = "sensor.speaker_a_speaker_role"


async def test_multichannel_entities(hass: HomeAssistant, network: FakeNetwork) -> None:
    """The soundbar gets surround controls, the speakers stereo controls.

    Group controls (swap, unpair, name, rear tests and offsets) live on a
    group device, created once a partner / rear is chosen.
    """
    for entity_id in (
        "select.speaker_a_surround_rear_left",
        "select.speaker_a_surround_rear_right",
        "switch.speaker_a_surround",
        "select.speaker_b_stereo_partner",
        "switch.speaker_b_stereo_pair",
        "button.speaker_b_identify",
    ):
        assert hass.states.get(entity_id) is not None, entity_id
    assert hass.states.get("switch.speaker_b_surround") is None
    assert hass.states.get("button.speaker_a_identify") is None
    assert hass.states.get("switch.speaker_a_stereo_pair") is None
    # No group devices yet.
    assert hass.states.get("button.speaker_a_surround_swap_rear_left_right") is None
    assert hass.states.get("button.speaker_c_stereo_unpair") is None
    for role in (ROLE_A, ROLE_B, ROLE_C):
        assert _state(hass, role) == "none"
    options = hass.states.get("select.speaker_a_surround_rear_left").attributes[
        "options"
    ]
    assert options == ["None", "Speaker B", "Speaker C"]
    # Device linking: the select sits on the media player's device.
    reg = er.async_get(hass)
    assert (
        reg.async_get("select.speaker_a_surround_rear_left").device_id
        == reg.async_get(A).device_id
    )

    # Choosing a rear creates the soundbar's surround group device.
    await _svc(
        hass,
        "select",
        "select_option",
        "select.speaker_a_surround_rear_left",
        option="Speaker B",
    )
    group = _device(hass, "button.speaker_a_surround_separate")
    assert group.name == "Speaker A Surround"
    assert group.model == "Surround"
    for entity_id in (
        "button.speaker_a_surround_test_rear_left",
        "button.speaker_a_surround_test_rear_right",
        "button.speaker_a_surround_swap_rear_left_right",
        "text.speaker_a_surround_name",
        "number.speaker_a_surround_rear_left_distance",
        "number.speaker_a_surround_rear_right_level",
    ):
        assert reg.async_get(entity_id).device_id == group.id, entity_id
    # Not on the speakers.
    assert hass.states.get("button.speaker_b_stereo_swap_left_right") is None


async def test_surround(hass: HomeAssistant, network: FakeNetwork) -> None:
    """Choose rears, start surround, test, swap, identify, stop."""
    with pytest.raises(Exception, match="Choose the surround rear"):
        await _svc(hass, "switch", "turn_on", "switch.speaker_a_surround")

    await _svc(
        hass,
        "select",
        "select_option",
        "select.speaker_a_surround_rear_left",
        option="Speaker B",
    )
    await _svc(
        hass,
        "select",
        "select_option",
        "select.speaker_a_surround_rear_right",
        option="Speaker C",
    )
    assert not [c for c in network.calls if c[0] == "mc_start"]

    await _svc(hass, "switch", "turn_on", "switch.speaker_a_surround")
    assert network.calls[-1] == (
        "mc_start",
        A,
        "SURROUND_DOUBLE_REAR",
        "Speaker A Surround",
        UDN[B],
        UDN[C],
    )
    assert _state(hass, "switch.speaker_a_surround") == "on"
    assert _state(hass, ROLE_A) == "surround_leader"
    assert _state(hass, ROLE_B) == "surround_rear_left"
    assert _state(hass, ROLE_C) == "surround_rear_right"

    await _svc(hass, "button", "press", "button.speaker_a_surround_test_rear_left")
    assert network.calls[-1] == ("rear_sound", A, "LEFT")

    # Rears are driven by the soundbar (its test buttons), not themselves.
    assert _state(hass, "button.speaker_b_identify") == "unavailable"

    await _svc(
        hass, "button", "press", "button.speaker_a_surround_swap_rear_left_right"
    )
    assert network.calls[-1] == ("mc_change_lr", A, UDN[C], UDN[B])
    assert _state(hass, ROLE_B) == "surround_rear_right"
    assert _state(hass, "select.speaker_a_surround_rear_left") == "Speaker C"

    await _svc(hass, "button", "press", "button.speaker_a_surround_test_rear_right")
    assert network.calls[-1] == ("rear_sound", A, "RIGHT")

    await _svc(hass, "switch", "turn_off", "switch.speaker_a_surround")
    assert network.calls[-1] == ("mc_abort", A)

    # Unpaired, a rear announces the side it is chosen for (now right).
    await _svc(hass, "button", "press", "button.speaker_b_identify")
    assert network.calls[-1] == ("reaction_sound", B, "RIGHT")
    for role in (ROLE_A, ROLE_B, ROLE_C):
        assert _state(hass, role) == "none"

    # Without surround, the test and swap buttons do not apply.
    for button in ("test_rear_left", "test_rear_right", "swap_rear_left_right"):
        assert _state(hass, f"button.speaker_a_surround_{button}") == "unavailable"


async def test_surround_reselect_while_active(
    hass: HomeAssistant, network: FakeNetwork
) -> None:
    """Changing a rear while surround is on restarts it with the new rear."""
    await _svc(
        hass,
        "select",
        "select_option",
        "select.speaker_a_surround_rear_left",
        option="Speaker B",
    )
    await _svc(hass, "switch", "turn_on", "switch.speaker_a_surround")
    assert network.calls[-1][2] == "SURROUND_SINGLE_REAR"
    await _svc(
        hass,
        "select",
        "select_option",
        "select.speaker_a_surround_rear_right",
        option="Speaker C",
    )
    assert network.calls[-2] == ("mc_abort", A)
    assert network.calls[-1][2:] == (
        "SURROUND_DOUBLE_REAR",
        "Speaker A Surround",
        UDN[B],
        UDN[C],
    )


async def test_stereo_pair(hass: HomeAssistant, network: FakeNetwork) -> None:
    """Pair B (left) with C (right), identify, swap, unpair."""
    with pytest.raises(Exception, match="Choose the stereo partner"):
        await _svc(hass, "switch", "turn_on", "switch.speaker_c_stereo_pair")
    await _svc(
        hass,
        "select",
        "select_option",
        "select.speaker_c_stereo_partner",
        option="Speaker B",
    )
    # Not paired: swap does not apply; B shows no partner (C chose B).
    assert _state(hass, "button.speaker_c_stereo_swap_left_right") == "unavailable"
    assert _state(hass, "select.speaker_b_stereo_partner") == "None"

    # Before pairing, Identify announces the side each speaker will play.
    await _svc(hass, "button", "press", "button.speaker_c_identify")
    assert network.calls[-1] == ("reaction_sound", C, "RIGHT")
    await _svc(hass, "button", "press", "button.speaker_b_identify")
    assert network.calls[-1] == ("reaction_sound", B, "LEFT")

    await _svc(hass, "switch", "turn_on", "switch.speaker_c_stereo_pair")
    assert network.calls[-1] == (
        "mc_start",
        C,
        "STEREO",
        "Speaker C Stereo",
        UDN[B],
        UDN[C],
    )
    assert _state(hass, ROLE_B) == "stereo_left"
    assert _state(hass, ROLE_C) == "stereo_right"
    assert _state(hass, "switch.speaker_b_stereo_pair") == "on"

    # Paired speakers refuse identify sounds (UPnP 810), even the master.
    assert _state(hass, "button.speaker_c_identify") == "unavailable"
    # Both speakers show each other as partner.
    assert _state(hass, "select.speaker_b_stereo_partner") == "Speaker C"
    assert _state(hass, "select.speaker_c_stereo_partner") == "Speaker B"

    assert _state(hass, "button.speaker_b_identify") == "unavailable"

    await _svc(hass, "button", "press", "button.speaker_c_stereo_swap_left_right")
    assert network.calls[-1] == ("mc_change_lr", C, UDN[C], UDN[B])
    assert _state(hass, ROLE_B) == "stereo_right"
    assert _state(hass, ROLE_C) == "stereo_left"

    # Swapping back names the master's empty side explicitly.
    await _svc(hass, "button", "press", "button.speaker_c_stereo_swap_left_right")
    assert network.calls[-1] == ("mc_change_lr", C, UDN[B], UDN[C])
    assert _state(hass, ROLE_B) == "stereo_left"
    assert _state(hass, ROLE_C) == "stereo_right"

    # Both speakers are connected via the pair's group device.
    group = _device(hass, "button.speaker_c_stereo_unpair")
    assert group.name == "Speaker C Stereo"
    assert _device(hass, B).via_device_id == group.id
    assert _device(hass, C).via_device_id == group.id

    # Unpair on the group device.
    await _svc(hass, "button", "press", "button.speaker_c_stereo_unpair")
    assert network.calls[-1] == ("mc_abort", C)
    assert _state(hass, ROLE_B) == "none"
    assert _state(hass, "button.speaker_b_identify") != "unavailable"
    assert _device(hass, B).via_device_id is None
    assert _state(hass, "button.speaker_c_stereo_unpair") == "unavailable"

    # Turning it off on the partner's switch aborts it on the master too.
    await _svc(hass, "switch", "turn_on", "switch.speaker_c_stereo_pair")
    await _svc(hass, "switch", "turn_off", "switch.speaker_b_stereo_pair")
    assert network.calls[-1] == ("mc_abort", C)


async def test_stereo_empty_right_fallback(
    hass: HomeAssistant, network: FakeNetwork
) -> None:
    """A master rejecting its own UDN as RightPlayer is retried with none."""
    network.stereo_needs_empty_right = True
    await _svc(
        hass,
        "select",
        "select_option",
        "select.speaker_c_stereo_partner",
        option="Speaker B",
    )
    await _svc(hass, "switch", "turn_on", "switch.speaker_c_stereo_pair")
    assert network.calls[-1] == (
        "mc_start",
        C,
        "STEREO",
        "Speaker C Stereo",
        UDN[B],
        "",
    )
    assert _state(hass, ROLE_B) == "stereo_left"
    assert _state(hass, ROLE_C) == "stereo_right"


async def test_stereo_ends_multiroom_first(
    hass: HomeAssistant, network: FakeNetwork
) -> None:
    """Speakers in a multiroom group leave it before a stereo pair starts."""
    await _join(hass, C, [B])
    await _svc(
        hass,
        "select",
        "select_option",
        "select.speaker_c_stereo_partner",
        option="Speaker B",
    )
    await _svc(hass, "switch", "turn_on", "switch.speaker_c_stereo_pair")
    assert network.calls[-2] == ("abort", _bare(UDN[C]))
    assert network.calls[-1][:3] == ("mc_start", C, "STEREO")
    assert _members(hass, B) == [B]
    assert _state(hass, ROLE_B) == "stereo_left"


async def test_inputs_unsupported_stays_available(
    hass: HomeAssistant, network: FakeNetwork
) -> None:
    """A speaker refusing to list inputs (e.g. while grouped) stays available."""
    from songpal import SongpalException

    from homeassistant.setup import async_setup_component

    network.devices[B].get_inputs.side_effect = SongpalException(
        "Got an error for getCurrentExternalTerminalsStatus: [15, 'unsupported operation']"
    )
    await async_setup_component(hass, "homeassistant", {})
    await hass.services.async_call(
        "homeassistant", "update_entity", {"entity_id": B}, blocking=True
    )
    state = hass.states.get(B)
    assert state.state == "on"
    assert state.attributes.get("source_list") in (None, [])

    # Once out of the group, the next group refresh reads the inputs again.
    network.devices[B].get_inputs.side_effect = None
    async_dispatcher_send(hass, SIGNAL_GROUP_UPDATED)
    await hass.async_block_till_done()
    assert hass.states.get(B).attributes.get("source_list")


async def test_setup_names(hass: HomeAssistant, network: FakeNetwork) -> None:
    """Name a pair before starting it, rename it while active, reset it."""
    name = "text.speaker_c_stereo_name"
    # The name lives on the group device, created with the partner choice.
    assert hass.states.get(name) is None
    await _svc(
        hass,
        "select",
        "select_option",
        "select.speaker_c_stereo_partner",
        option="Speaker B",
    )
    assert _state(hass, name) == "Speaker C Stereo"

    await _svc(hass, "text", "set_value", name, value="Living room")
    assert _state(hass, name) == "Living room"
    await _svc(hass, "switch", "turn_on", "switch.speaker_c_stereo_pair")
    assert network.calls[-1][:4] == ("mc_start", C, "STEREO", "Living room")
    # The group device is named after the pair.
    assert _device(hass, name).name == "Living room"

    # Renaming while active renames the pair on the master.
    await _svc(hass, "text", "set_value", name, value="Den")
    assert network.calls[-1] == ("mc_set_name", C, 0, "Den")
    assert _state(hass, name) == "Den"
    assert _device(hass, name).name == "Den"

    # Re-pairing keeps the name; an empty name goes back to the default.
    await _svc(hass, "switch", "turn_off", "switch.speaker_c_stereo_pair")
    assert _state(hass, name) == "Den"
    await _svc(hass, "text", "set_value", name, value="")
    assert _state(hass, name) == "Speaker C Stereo"


async def test_stereo_partner_select_on_partner(
    hass: HomeAssistant, network: FakeNetwork
) -> None:
    """The partner's select shows the master; None there unpairs."""
    await _svc(
        hass,
        "select",
        "select_option",
        "select.speaker_c_stereo_partner",
        option="Speaker B",
    )
    await _svc(hass, "switch", "turn_on", "switch.speaker_c_stereo_pair")
    assert _state(hass, ROLE_C) == "stereo_right"

    # Choosing the current partner again changes nothing.
    n = len(network.calls)
    await _svc(
        hass,
        "select",
        "select_option",
        "select.speaker_b_stereo_partner",
        option="Speaker C",
    )
    assert len(network.calls) == n

    # None on the partner unpairs (on the master).
    await _svc(
        hass,
        "select",
        "select_option",
        "select.speaker_b_stereo_partner",
        option="None",
    )
    assert network.calls[-1] == ("mc_abort", C)
    assert _state(hass, ROLE_B) == "none"
    # The master keeps its own choice for the next pairing.
    assert _state(hass, "select.speaker_c_stereo_partner") == "Speaker B"


async def test_media_player_entity_id_change(
    hass: HomeAssistant, network: FakeNetwork, caplog: pytest.LogCaptureFixture
) -> None:
    """Renaming the media player's entity id does not duplicate the controls."""
    registry = er.async_get(hass)
    registry.async_update_entity(B, new_entity_id="media_player.den_speaker")
    await hass.async_block_till_done()
    assert "does not generate unique IDs" not in caplog.text
    assert _state(hass, ROLE_B) == "none"
    assert _state(hass, "switch.speaker_b_stereo_pair") == "off"
    # Grouping follows the new entity id.
    await _join(hass, C, ["media_player.den_speaker"])
    assert _members(hass, C) == [C, "media_player.den_speaker"]


@pytest.mark.parametrize("saved_capabilities", [True, False])
async def test_offline_partner_uses_master(
    hass: HomeAssistant, network: FakeNetwork, saved_capabilities: bool
) -> None:
    """A partner that is offline at startup still gets working controls."""

    await _svc(
        hass,
        "select",
        "select_option",
        "select.speaker_c_stereo_partner",
        option="Speaker B",
    )
    await _svc(hass, "switch", "turn_on", "switch.speaker_c_stereo_pair")

    # Restart B's entry while it is off the network, as when paired.
    network.offline.add(B)
    network.devices[B].get_supported_methods.side_effect = SongpalException("down")
    entry_b = next(
        e
        for e in hass.config_entries.async_entries(DOMAIN)
        if e.data[CONF_NAME] == "Speaker B"
    )
    if not saved_capabilities:
        # Paired before this version saved capabilities: inferred instead.
        hass.config_entries.async_update_entry(
            entry_b,
            data={
                k: v
                for k, v in entry_b.data.items()
                if k not in (CONF_MC_CAPABILITY, CONF_MC_ACTIONS)
            },
        )
    await hass.config_entries.async_reload(entry_b.entry_id)
    await hass.async_block_till_done()
    # The next periodic refresh reads the master's pair state.
    await _refresh(hass)

    # Its media player is there (not retrying setup), unavailable.
    assert _state(hass, B) == "unavailable"
    assert er.async_get(hass).async_get(B).config_entry_id == entry_b.entry_id
    assert entry_b.state is ConfigEntryState.LOADED
    assert _state(hass, ROLE_B) == "stereo_left"
    # Its device shows as connected via the pair's group device.
    assert (
        _device(hass, B).via_device_id
        == _device(hass, "button.speaker_c_stereo_unpair").id
    )
    assert _state(hass, "switch.speaker_b_stereo_pair") == "on"
    assert _state(hass, "select.speaker_b_stereo_partner") == "Speaker C"
    assert hass.states.get("button.speaker_b_identify").state == "unavailable"

    # Its controls act through the master.
    await _svc(hass, "button", "press", "button.speaker_c_stereo_swap_left_right")
    assert network.calls[-1] == ("mc_change_lr", C, UDN[C], UDN[B])
    await _svc(hass, "switch", "turn_off", "switch.speaker_b_stereo_pair")
    assert network.calls[-1] == ("mc_abort", C)
    # Unpaired and still offline: nothing acts for it any more.
    assert _state(hass, ROLE_B) == "unavailable"
    assert _device(hass, B).via_device_id is None

    # Back on the network: the media player reconnects on a group refresh.
    network.offline.discard(B)
    network.devices[B].get_supported_methods.side_effect = None
    await _refresh(hass)
    assert _state(hass, B) == "on"
    assert _state(hass, ROLE_B) == "none"


async def _refresh(hass: HomeAssistant) -> None:
    """Run a periodic group refresh.

    Called directly: an offline media player's reconnect loop is a
    background task that never ends, so the tests cannot wait for all.
    """
    await async_get_group_manager(hass)._async_refresh_all()
    await hass.async_block_till_done()


async def test_surround_distances(hass: HomeAssistant, network: FakeNetwork) -> None:
    """The soundbar's rear distances (m) and levels (dB); others are kept."""
    # On the surround group device, created with a rear choice.
    await _svc(
        hass,
        "select",
        "select_option",
        "select.speaker_a_surround_rear_left",
        option="Speaker B",
    )
    assert _state(hass, "number.speaker_a_surround_rear_left_distance") == "3.0"
    assert _state(hass, "number.speaker_a_surround_rear_right_distance") == "3.0"
    assert hass.states.get("number.speaker_b_surround_rear_left_distance") is None

    await _svc(
        hass,
        "number",
        "set_value",
        "number.speaker_a_surround_rear_left_distance",
        value=2.4,
    )
    assert network.calls[-1] == (
        "mc_set_offset",
        A,
        "distance",
        "CUSTOM",
        {"FL": 300, "C": 300, "FR": 300, "SL": 240, "SR": 300, "SW": 0},
    )
    assert _state(hass, "number.speaker_a_surround_rear_left_distance") == "2.4"

    # Levels: dB, raw in 0.1 dB.
    assert _state(hass, "number.speaker_a_surround_rear_right_level") == "0.0"
    await _svc(
        hass,
        "number",
        "set_value",
        "number.speaker_a_surround_rear_right_level",
        value=-2.5,
    )
    assert network.calls[-1] == (
        "mc_set_offset",
        A,
        "level",
        "CUSTOM",
        {"FL": 0, "C": 0, "FR": 0, "SL": 0, "SR": -25, "SW": 0},
    )
    assert _state(hass, "number.speaker_a_surround_rear_right_level") == "-2.5"


async def test_stale_group_entities_removed(
    hass: HomeAssistant, network: FakeNetwork
) -> None:
    """A speaker leading no pair loses the swap/name entities it used to have."""
    registry = er.async_get(hass)
    entry_b = next(
        e
        for e in hass.config_entries.async_entries(DOMAIN)
        if e.data[CONF_NAME] == "Speaker B"
    )
    mp_b = registry.async_get(B).unique_id
    old = registry.async_get_or_create(
        "button", DOMAIN, f"{mp_b}_swap_stereo", config_entry=entry_b
    )
    await hass.config_entries.async_reload(entry_b.entry_id)
    await hass.async_block_till_done()
    assert registry.async_get(old.entity_id) is None
