"""Test songpal settings discovery (night mode, voice, subwoofer, ...).

Runs inside a Home Assistant core checkout, with this integration copied
over homeassistant/components/songpal and this file in
tests/components/songpal (next to the core's own songpal tests).

The fake speaker answers with what an HT-NT5 reported (trimmed).
"""

from typing import Any

import pytest
from pytest_homeassistant.common import MockConfigEntry
from songpal import SongpalException

from homeassistant.components.songpal.const import DOMAIN
from homeassistant.components.songpal.settings import CONF_SETTINGS
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from . import CONF_DATA, _create_mocked_device, _patch_media_player_device


def _api(service: str, get: str, set_: str, target: str) -> dict[str, Any]:
    return {
        "service": service,
        "getApi": {"name": get, "version": "1.1"},
        "setApi": {"name": set_, "version": "1.1"},
        "target": target,
    }


def _sound(target: str) -> dict[str, Any]:
    return _api("audio", "getSoundSettings", "setSoundSettings", target)


TREE = {
    "settings": [
        {
            "type": "directory",
            "isAvailable": True,
            "settings": [
                {
                    "title": "Sound Settings",
                    "type": "directory",
                    "isAvailable": True,
                    "settings": [
                        {
                            "title": "ClearAudio+ ",
                            "type": "booleanTarget",
                            "isAvailable": False,
                            "apiMapping": _sound("clearAudio"),
                        },
                        {
                            "title": "Sound Field",
                            "type": "enumTarget",
                            "isAvailable": True,
                            "apiMapping": _sound("soundField"),
                        },
                        {
                            "title": "Night",
                            "type": "booleanTarget",
                            "isAvailable": True,
                            "apiMapping": _sound("nightMode"),
                        },
                        {
                            "title": "Voice",
                            "type": "enumTarget",
                            "isAvailable": True,
                            "apiMapping": _sound("voice"),
                        },
                        {
                            "title": "Subwoofer Volume",
                            "type": "integerTarget",
                            "isAvailable": True,
                            "apiMapping": _sound("subwooferLevel"),
                        },
                        {
                            "title": "Sound Adjustments",
                            "type": "directory",
                            "isAvailable": False,
                            "settings": [
                                {
                                    "title": "A/V SYNC",
                                    "type": "integerTarget",
                                    "isAvailable": True,
                                    "apiMapping": _sound("avSyncMs"),
                                }
                            ],
                        },
                    ],
                },
                {
                    "title": "System",
                    "type": "directory",
                    "isAvailable": True,
                    "settings": [
                        {
                            "title": "Quick Start/Network Standby",
                            "type": "booleanTarget",
                            "isAvailable": True,
                            "apiMapping": _api(
                                "system",
                                "getPowerSettings",
                                "setPowerSettings",
                                "quickStartMode",
                            ),
                        },
                        {
                            "title": "Device Name",
                            "type": "stringTarget",
                            "isAvailable": True,
                            "apiMapping": _api(
                                "system",
                                "getDeviceMiscSettings",
                                "setDeviceMiscSettings",
                                "deviceName",
                            ),
                        },
                    ],
                },
            ],
        },
        {
            "type": "directory",
            "isAvailable": True,
            "settings": [
                {
                    "title": "Repeat",
                    "type": "enumTarget",
                    "isAvailable": True,
                    "apiMapping": _api(
                        "avContent",
                        "getPlaybackModeSettings",
                        "setPlaybackModeSettings",
                        "repeatType",
                    ),
                }
            ],
        },
    ]
}

ON_OFF = [{"value": "on", "title": "On"}, {"value": "off", "title": "Off"}]


class FakeSpeaker:
    """The settings calls of a speaker."""

    def __init__(self) -> None:
        self.values: dict[str, dict[str, dict[str, Any]]] = {
            "getSoundSettings": {
                "clearAudio": {
                    "type": "booleanTarget",
                    "currentValue": "on",
                    "candidate": ON_OFF,
                },
                "soundField": {
                    "type": "enumTarget",
                    "currentValue": "movie",
                    "candidate": [{"value": "movie", "title": "Movie"}],
                },
                "nightMode": {
                    "title": "Night",
                    "type": "booleanTarget",
                    "currentValue": "off",
                    "candidate": ON_OFF,
                },
                "voice": {
                    "title": "Voice",
                    "type": "enumTarget",
                    "currentValue": "type2",
                    "candidate": [
                        {"value": "type1", "title": "Up Off"},
                        {"value": "type2", "title": "Up 1"},
                        {"value": "type3", "title": "Up 2"},
                    ],
                },
                "subwooferLevel": {
                    "type": "integerTarget",
                    "currentValue": "8",
                    "candidate": [{"min": 0, "max": 12, "step": 1}],
                },
                "avSyncMs": {
                    "type": "integerTarget",
                    "currentValue": "0",
                    "candidate": [{"min": 0, "max": 300, "step": 25}],
                },
            },
            "getPowerSettings": {
                "quickStartMode": {
                    "type": "booleanTarget",
                    "currentValue": "on",
                    "candidate": ON_OFF,
                },
            },
            "getDeviceMiscSettings": {
                "deviceName": {"type": "stringTarget", "currentValue": "HT-NT5"},
            },
            "getPlaybackModeSettings": {
                "repeatType": {
                    "type": "enumTarget",
                    "currentValue": "off",
                    "candidate": [
                        {"value": "off", "title": "Off"},
                        {"value": "all", "title": "All"},
                    ],
                },
            },
        }
        self.sets: list[tuple[str, dict[str, Any]]] = []
        self.tree: dict[str, Any] | None = TREE

    def services(self) -> dict[str, dict[str, Any]]:
        """Return the services mapping of the device."""

        def getter(api: str):
            async def call(params):
                return [
                    {"target": target, **value}
                    for target, value in self.values[api].items()
                ]

            return call

        def setter(api: str, get_api: str):
            async def call(params):
                self.sets.append((api, params))
                for item in params["settings"]:
                    self.values[get_api][item["target"]]["currentValue"] = item["value"]

            return call

        async def tree(params):
            if self.tree is None:
                raise SongpalException("no settings tree")
            return self.tree

        return {
            "system": {
                "getSettingsTree": tree,
                "getPowerSettings": getter("getPowerSettings"),
                "setPowerSettings": setter("setPowerSettings", "getPowerSettings"),
                "getDeviceMiscSettings": getter("getDeviceMiscSettings"),
            },
            "avContent": {
                "getPlaybackModeSettings": getter("getPlaybackModeSettings"),
            },
            "audio": {
                "getSoundSettings": getter("getSoundSettings"),
                "setSoundSettings": setter("setSoundSettings", "getSoundSettings"),
            },
        }


@pytest.fixture
async def speaker(hass: HomeAssistant):
    """Set up one speaker with settings."""
    fake = FakeSpeaker()
    device = _create_mocked_device()
    device.services = fake.services()
    entry = MockConfigEntry(domain=DOMAIN, data=CONF_DATA)
    entry.add_to_hass(hass)
    with _patch_media_player_device(device):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
        fake.entry = entry
        yield fake


def _state(hass: HomeAssistant, entity_id: str) -> str:
    state = hass.states.get(entity_id)
    assert state is not None, entity_id
    return state.state


async def _call(hass, domain, service, entity_id, **data) -> None:
    await hass.services.async_call(
        domain, service, {"entity_id": entity_id, **data}, blocking=True
    )
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_entities_from_settings(
    hass: HomeAssistant, speaker: FakeSpeaker
) -> None:
    """Each setting becomes an entity of its type, named as the speaker names it."""
    assert _state(hass, "switch.name_night") == "off"
    assert _state(hass, "select.name_voice") == "Up 1"
    assert hass.states.get("select.name_voice").attributes["options"] == [
        "Up Off",
        "Up 1",
        "Up 2",
    ]
    number = hass.states.get("number.name_subwoofer_volume")
    assert number.state == "8.0"
    assert (number.attributes["min"], number.attributes["max"]) == (0, 12)

    # Unavailable in the menu (itself or its directory).
    assert _state(hass, "switch.name_clearaudio") == "unavailable"
    assert _state(hass, "number.name_a_v_sync") == "unavailable"

    # System settings are configuration entities.
    registry = er.async_get(hass)
    quick = registry.async_get("switch.name_quick_start_network_standby")
    assert quick.entity_category is EntityCategory.CONFIG
    assert registry.async_get("switch.name_night").entity_category is None

    # The sound mode is also on the media player: disabled by default.
    assert hass.states.get("select.name_sound_field") is None
    assert registry.async_get("select.name_sound_field").disabled_by is (
        er.RegistryEntryDisabler.INTEGRATION
    )
    # Repeat / shuffle are playback features, not settings.
    assert hass.states.get("select.name_repeat") is None
    assert not [
        e
        for e in er.async_entries_for_config_entry(registry, speaker.entry.entry_id)
        if "repeat" in e.unique_id
    ]
    assert not [e for e in registry.entities.values() if "deviceName" in e.unique_id]

    # The definitions are saved for when the speaker is offline.
    saved = {s["target"] for s in speaker.entry.data[CONF_SETTINGS]}
    assert saved == {
        "soundField",
        "clearAudio",
        "nightMode",
        "voice",
        "subwooferLevel",
        "avSyncMs",
        "quickStartMode",
    }


async def test_change_settings(hass: HomeAssistant, speaker: FakeSpeaker) -> None:
    """Switches, selects and numbers change the setting on the speaker."""
    await _call(hass, "switch", "turn_on", "switch.name_night")
    assert speaker.sets[-1] == (
        "setSoundSettings",
        {"settings": [{"target": "nightMode", "value": "on"}]},
    )
    assert _state(hass, "switch.name_night") == "on"

    await _call(hass, "select", "select_option", "select.name_voice", option="Up 2")
    assert speaker.sets[-1][1] == {"settings": [{"target": "voice", "value": "type3"}]}
    assert _state(hass, "select.name_voice") == "Up 2"

    await _call(hass, "number", "set_value", "number.name_subwoofer_volume", value=10)
    assert speaker.sets[-1][1] == {
        "settings": [{"target": "subwooferLevel", "value": "10"}]
    }

    await _call(hass, "switch", "turn_off", "switch.name_quick_start_network_standby")
    assert speaker.sets[-1] == (
        "setPowerSettings",
        {"settings": [{"target": "quickStartMode", "value": "off"}]},
    )


async def test_without_settings_menu(hass: HomeAssistant) -> None:
    """A speaker without a settings menu: the usual read calls are asked."""
    fake = FakeSpeaker()
    fake.tree = None
    device = _create_mocked_device()
    device.services = fake.services()
    entry = MockConfigEntry(domain=DOMAIN, data=CONF_DATA)
    entry.add_to_hass(hass)
    with _patch_media_player_device(device):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
    assert _state(hass, "switch.name_night") == "off"
    assert _state(hass, "select.name_voice") == "Up 1"
    assert er.async_get(hass).async_get("select.name_sound_field").disabled_by
    # Without a title, the setting's id is made readable.
    assert _state(hass, "switch.name_clear_audio") == "on"


async def test_offline_speaker_keeps_settings(
    hass: HomeAssistant, speaker: FakeSpeaker
) -> None:
    """Saved settings give unavailable entities while the speaker is offline."""
    entry = speaker.entry
    assert await hass.config_entries.async_unload(entry.entry_id)
    offline = _create_mocked_device(throw_exception=True)
    with _patch_media_player_device(offline):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    assert _state(hass, "media_player.name") == "unavailable"
    assert _state(hass, "switch.name_night") == "unavailable"
    assert _state(hass, "select.name_voice") == "unavailable"


async def test_ip_address_sensor(hass: HomeAssistant, speaker: FakeSpeaker) -> None:
    """The configured address is a diagnostic sensor on the device."""
    assert _state(hass, "sensor.name_ip_address") == "0.0.0.0"
    reg = er.async_get(hass).async_get("sensor.name_ip_address")
    assert reg.entity_category is EntityCategory.DIAGNOSTIC
    assert reg.device_id == er.async_get(hass).async_get("media_player.name").device_id


async def test_source_select(hass: HomeAssistant, speaker: FakeSpeaker) -> None:
    """The media player's input as a select, disabled by default."""
    registry = er.async_get(hass)
    entity_id = "select.name_source"
    assert registry.async_get(entity_id).disabled_by is (
        er.RegistryEntryDisabler.INTEGRATION
    )
    registry.async_update_entity(entity_id, disabled_by=None)
    await hass.config_entries.async_reload(speaker.entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    state = hass.states.get(entity_id)
    player = hass.states.get("media_player.name")
    assert state.attributes["options"] == player.attributes["source_list"]
    assert state.state == player.attributes["source"]
