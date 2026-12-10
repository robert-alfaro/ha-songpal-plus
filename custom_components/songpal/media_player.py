"""Support for Songpal-enabled (Sony) media devices."""

import asyncio
from collections import OrderedDict
import contextlib
import logging
from typing import override

from songpal import (
    ConnectChange,
    ContentChange,
    Device,
    PowerChange,
    SettingChange,
    SongpalException,
    VolumeChange,
)
from songpal.containers import Setting

from homeassistant.components.media_player import (
    DOMAIN as MEDIA_PLAYER_DOMAIN,
    MediaPlayerDeviceClass,
    MediaPlayerEntity,
    MediaPlayerEntityFeature,
    MediaPlayerState,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_NAME, EVENT_HOMEASSISTANT_STOP
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import PlatformNotReady
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import CONF_ENDPOINT, DOMAIN, ERROR_REQUEST_RETRY, SIGNAL_GROUP_UPDATED
from .group import async_get_group_manager
from .settings import SongpalSettings, async_get_settings

_LOGGER = logging.getLogger(__name__)

INITIAL_RETRY_DELAY = 10


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up songpal media player."""
    name = config_entry.data[CONF_NAME]
    endpoint = config_entry.data[CONF_ENDPOINT]

    device = Device(endpoint)
    try:
        async with asyncio.timeout(
            10
        ):  # set timeout to avoid blocking the setup process
            await device.get_supported_methods()
    except (SongpalException, TimeoutError) as ex:
        _LOGGER.debug("Unable to get methods from songpal: %s", ex)
        # Set up before: add it unavailable and keep reconnecting (a stereo
        # partner or surround rear is offline while in a setup). Never set
        # up: its unique id (MAC address) is unknown, so retry setup.
        registry = er.async_get(hass)
        known = next(
            (
                reg.unique_id
                for reg in er.async_entries_for_config_entry(
                    registry, config_entry.entry_id
                )
                if reg.domain == MEDIA_PLAYER_DOMAIN
            ),
            None,
        )
        if known is None:
            _LOGGER.warning("[%s(%s)] Unable to connect", name, endpoint)
            raise PlatformNotReady from ex
        _LOGGER.info(
            "[%s(%s)] Unable to connect; adding it unavailable and retrying",
            name,
            endpoint,
        )
        async_add_entities([SongpalEntity(name, device, offline_unique_id=known)])
        return

    songpal_entity = SongpalEntity(name, device)
    async_add_entities([songpal_entity], True)


class SongpalEntity(MediaPlayerEntity):
    """Class representing a Songpal device."""

    _attr_should_poll = False
    _attr_device_class = MediaPlayerDeviceClass.RECEIVER
    _base_supported_features = (
        MediaPlayerEntityFeature.VOLUME_SET
        | MediaPlayerEntityFeature.VOLUME_STEP
        | MediaPlayerEntityFeature.VOLUME_MUTE
        | MediaPlayerEntityFeature.SELECT_SOURCE
        | MediaPlayerEntityFeature.SELECT_SOUND_MODE
        | MediaPlayerEntityFeature.TURN_ON
        | MediaPlayerEntityFeature.TURN_OFF
    )
    _attr_has_entity_name = True
    _attr_name = None

    def __init__(self, name, device, offline_unique_id: str | None = None):
        """Init.

        offline_unique_id is given when the device could not be reached at
        setup: the entity starts unavailable and reconnects in the background.
        """
        self._name = name
        self._dev = device
        self._offline_unique_id = offline_unique_id
        self._sysinfo = None
        self._model = None

        self._state = False
        self._attr_available = False
        self._initialized = False
        # The speaker's own settings (night mode, ...), fed from here.
        self._settings: SongpalSettings | None = None

        self._volume_control = None
        self._volume_min = 0
        self._volume_max = 1
        self._volume = 0
        self._attr_is_volume_muted = False

        self._active_source = None
        self._sources = {}
        self._inputs_failed = False
        self._reconnect_now = asyncio.Event()
        self._active_sound_mode = None
        self._sound_modes = {}

    @override
    async def async_added_to_hass(self) -> None:
        """Run when entity is added to hass."""
        entry = self.platform.config_entry
        assert entry is not None
        self._settings = async_get_settings(self.hass, entry)
        self._settings.media_player = self
        self.async_on_remove(self._async_detach_settings)
        self._async_sync_settings()
        await self.async_activate_websocket()
        await self._async_setup_grouping()

    @callback
    def _async_detach_settings(self) -> None:
        assert self._settings is not None
        self._settings.async_disconnected()
        if self._settings.media_player is self:
            self._settings.media_player = None
        self._settings.async_media_player_updated()

    @callback
    @override
    def async_write_ha_state(self) -> None:
        """Write the state; entities mirroring it (Source) follow."""
        super().async_write_ha_state()
        if self._settings is not None:
            self._settings.async_media_player_updated()

    @callback
    def _async_sync_settings(self) -> None:
        """Tell the settings store whether the speaker is reachable."""
        if self._settings is None:
            return
        if self._attr_available:
            if not self._settings.connected:
                self._settings.async_connected(self._dev)
        else:
            self._settings.async_disconnected()

    async def _async_setup_grouping(self) -> None:
        """Register with the group manager and follow group changes."""
        entry = self.platform.config_entry
        assert entry is not None
        manager = async_get_group_manager(self.hass)
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, SIGNAL_GROUP_UPDATED, self._async_group_updated
            )
        )
        # Detach must run even if the first refresh fails.
        self.async_on_remove(lambda: manager.async_detach(entry, self.entity_id))
        await manager.async_attach(entry, self.entity_id)

    @callback
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """Follow an entity id change (made in place, without re-adding)."""
        super().async_entity_id_changed(old_entity_id)
        entry = self.platform.config_entry
        assert entry is not None
        async_get_group_manager(self.hass).async_rename(entry, self.entity_id)

    @callback
    def _async_group_updated(self) -> None:
        """Follow a group refresh (periodic, or after a group change)."""
        if not self._attr_available:
            # A stereo partner / surround rear is offline while paired; try
            # to reconnect now rather than at the end of a long backoff.
            self._reconnect_now.set()
        elif self._inputs_failed:
            # Inputs are refused while in a multiroom group; retry them.
            self.async_schedule_update_ha_state(True)
        else:
            self.async_write_ha_state()

    @override
    async def async_will_remove_from_hass(self) -> None:
        """Run when entity will be removed from hass."""
        await self._dev.stop_listen_notifications()

    async def _get_sound_modes_info(self):
        """Get available sound modes and the active one."""
        for settings in await self._dev.get_sound_settings():
            if settings.target == "soundField":
                break
        else:
            return None, {}

        if isinstance(settings, Setting):
            settings = [settings]

        sound_modes = {}
        active_sound_mode = None
        for setting in settings:
            cur = setting.currentValue
            for opt in setting.candidate:
                if not opt.isAvailable:
                    continue
                if opt.value == cur:
                    active_sound_mode = opt.value
                sound_modes[opt.value] = opt

        _LOGGER.debug("Got sound modes: %s", sound_modes)
        _LOGGER.debug("Active sound mode: %s", active_sound_mode)

        return active_sound_mode, sound_modes

    async def async_activate_websocket(self):
        """Activate websocket for listening if wanted."""
        _LOGGER.debug("Activating websocket connection")

        # Narrowed once here rather than at each call site: the entity is only
        # ever added from async_setup_entry, so the platform always has an entry.
        entry = self.platform.config_entry
        assert entry is not None

        async def _volume_changed(volume: VolumeChange):
            _LOGGER.debug("Volume changed: %s", volume)
            self._volume = volume.volume
            self._attr_is_volume_muted = volume.mute
            self.async_write_ha_state()

        async def _source_changed(content: ContentChange):
            _LOGGER.debug("Source changed: %s", content)
            if content.is_input and content.uri in self._sources:
                self._active_source = self._sources[content.uri]
                _LOGGER.debug("New active source: %s", self._active_source)
                self.async_write_ha_state()
            else:
                _LOGGER.debug("Got non-handled content change: %s", content)

        async def _setting_changed(setting: SettingChange):
            _LOGGER.debug("Setting changed: %s", setting)

            if self._settings is not None:
                self._settings.async_setting_changed(
                    setting.target, setting.currentValue
                )
            if setting.target == "soundField":
                self._active_sound_mode = setting.currentValue
                _LOGGER.debug("New active sound mode: %s", self._active_sound_mode)
                self.async_write_ha_state()
            else:
                _LOGGER.debug("Got non-handled setting change: %s", setting)

        async def _power_changed(power: PowerChange):
            _LOGGER.debug("Power changed: %s", power)
            self._state = power.status
            self.async_write_ha_state()

        async def _try_reconnect(connect: ConnectChange):
            _LOGGER.warning(
                "[%s(%s)] Got disconnected, trying to reconnect",
                self.name,
                self._dev.endpoint,
            )
            _LOGGER.debug("Disconnected: %s", connect.exception)
            self._attr_available = False
            self._async_sync_settings()
            self.async_write_ha_state()
            await self._async_reconnect()

        self._dev.on_notification(VolumeChange, _volume_changed)
        self._dev.on_notification(ContentChange, _source_changed)
        self._dev.on_notification(PowerChange, _power_changed)
        self._dev.on_notification(SettingChange, _setting_changed)
        self._dev.on_notification(ConnectChange, _try_reconnect)

        async def handle_stop(event):
            await self._dev.stop_listen_notifications()

        self.async_on_remove(
            self.hass.bus.async_listen(EVENT_HOMEASSISTANT_STOP, handle_stop)
        )

        if self._sysinfo is None:
            # Not reachable at setup: connect in the background.
            entry.async_create_background_task(
                self.hass, self._async_reconnect(), "songpal-reconnect"
            )
        else:
            entry.async_create_background_task(
                self.hass,
                self._dev.listen_notifications(),
                "songpal-listen-notifications",
            )

    async def _async_reconnect(self) -> None:
        """Try to reconnect until it works, then listen for notifications.

        Woken early by group refreshes (every 30 seconds, and after a
        surround/stereo setup ends), so a speaker that was offline in a
        setup comes back soon after the setup ends.
        """
        entry = self.platform.config_entry
        assert entry is not None
        delay = INITIAL_RETRY_DELAY
        while not self._attr_available:
            _LOGGER.debug("Trying to reconnect in %s seconds", delay)
            self._reconnect_now.clear()
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(delay):
                    await self._reconnect_now.wait()

            try:
                await self._dev.get_supported_methods()
            except SongpalException as ex:
                _LOGGER.debug("Failed to reconnect: %s", ex)
                delay = min(2 * delay, 300)
            else:
                # We need to inform HA about the state in case we are coming
                # back from a disconnected state.
                await self.async_update_ha_state(force_refresh=True)

        entry.async_create_background_task(
            self.hass,
            self._dev.listen_notifications(),
            "songpal-listen-notifications",
        )
        _LOGGER.warning(
            "[%s(%s)] Connection reestablished", self.name, self._dev.endpoint
        )

    @property
    @override
    def unique_id(self):
        """Return a unique ID."""
        if self._sysinfo is None:
            return self._offline_unique_id
        return self._sysinfo.macAddr or self._sysinfo.wirelessMacAddr

    @property
    @override
    def device_info(self) -> DeviceInfo:
        """Return the device info."""
        if self._sysinfo is None:
            # Offline at setup: the device exists already; just link to it.
            return DeviceInfo(identifiers={(DOMAIN, self.unique_id)})
        connections = set()
        if self._sysinfo.macAddr:
            connections.add((dr.CONNECTION_NETWORK_MAC, self._sysinfo.macAddr))
        if self._sysinfo.wirelessMacAddr:
            connections.add((dr.CONNECTION_NETWORK_MAC, self._sysinfo.wirelessMacAddr))
        return DeviceInfo(
            connections=connections,
            identifiers={(DOMAIN, self.unique_id)},
            manufacturer="Sony Corporation",
            model=self._model,
            name=self._name,
            sw_version=self._sysinfo.version,
        )

    async def async_set_sound_setting(self, name, value):
        """Change a setting on the device."""
        _LOGGER.debug("Calling set_sound_setting with %s: %s", name, value)
        await self._dev.set_sound_settings(name, value)

    async def async_update(self) -> None:
        """Fetch updates from the device."""
        try:
            if self._sysinfo is None:
                self._sysinfo = await self._dev.get_system_info()

            if self._model is None:
                interface_info = await self._dev.get_interface_information()
                self._model = interface_info.modelName

            volumes = await self._dev.get_volume_information()
            if not volumes:
                _LOGGER.error("Got no volume controls, bailing out")
                self._attr_available = False
                return

            if len(volumes) > 1:
                _LOGGER.debug("Got %s volume controls, using the first one", volumes)

            volume = volumes[0]
            _LOGGER.debug("Current volume: %s", volume)

            self._volume_max = volume.maxVolume
            self._volume_min = volume.minVolume
            self._volume = volume.volume
            self._volume_control = volume
            if self._volume_max:
                self._attr_volume_step = 1 / self._volume_max
            self._attr_is_volume_muted = self._volume_control.is_muted

            status = await self._dev.get_power()
            self._state = status.status
            _LOGGER.debug("Got state: %s", status)

            try:
                inputs = await self._dev.get_inputs()
            except SongpalException as ex:
                # Speakers in a multiroom group (leader or member) refuse
                # getCurrentExternalTerminalsStatus; stay available without
                # a source list instead of going unavailable.
                _LOGGER.debug("Unable to get inputs: %s", ex)
                inputs = []
                self._inputs_failed = True
            else:
                self._inputs_failed = False
            _LOGGER.debug("Got ins: %s", inputs)

            self._sources = OrderedDict()
            self._active_source = None
            for input_ in inputs:
                self._sources[input_.uri] = input_
                if input_.active:
                    self._active_source = input_

            _LOGGER.debug("Active source: %s", self._active_source)

            (
                self._active_sound_mode,
                self._sound_modes,
            ) = await self._get_sound_modes_info()

            self._attr_available = True

        except SongpalException as ex:
            _LOGGER.error("Unable to update: %s", ex)
            self._attr_available = False
        self._async_sync_settings()

    @override
    async def async_select_source(self, source: str) -> None:
        """Select source."""
        for out in self._sources.values():
            if out.title == source:
                await out.activate()
                return

        _LOGGER.error("Unable to find output: %s", source)

    @property
    @override
    def source_list(self):
        """Return list of available sources."""
        return [src.title for src in self._sources.values()]

    @override
    async def async_select_sound_mode(self, sound_mode: str) -> None:
        """Select sound mode."""
        for mode in self._sound_modes.values():
            if mode.title == sound_mode:
                await self._dev.set_sound_settings("soundField", mode.value)
                return

        _LOGGER.error("Unable to find sound mode: %s", sound_mode)

    @property
    @override
    def sound_mode_list(self) -> list[str] | None:
        """Return list of available sound modes.

        When active mode is None it means that sound mode is
        unavailable on the sound bar.
        Can be due to incompatible sound bar or the sound bar is in a mode that does not
        support sound mode changes.
        """
        if not self._active_sound_mode:
            return None
        return [sound_mode.title for sound_mode in self._sound_modes.values()]

    @property
    @override
    def state(self) -> MediaPlayerState:
        """Return current state."""
        if self._state:
            return MediaPlayerState.ON
        return MediaPlayerState.OFF

    @property
    @override
    def source(self):
        """Return currently active source."""
        # Avoid a KeyError when _active_source is not (yet) populated
        return getattr(self._active_source, "title", None)

    @property
    @override
    def sound_mode(self) -> str | None:
        """Return currently active sound_mode."""
        active_sound_mode = self._sound_modes.get(self._active_sound_mode)
        return active_sound_mode.title if active_sound_mode else None

    @property
    @override
    def volume_level(self):
        """Return volume level."""
        return self._volume / self._volume_max

    @override
    async def async_set_volume_level(self, volume: float) -> None:
        """Set volume level."""
        volume = round(volume * self._volume_max)
        _LOGGER.debug("Setting volume to %s", volume)
        return await self._volume_control.set_volume(volume)

    @override
    async def async_turn_on(self) -> None:
        """Turn the device on."""
        try:
            await self._dev.set_power(True)
        except SongpalException as ex:
            if ex.code == ERROR_REQUEST_RETRY:
                _LOGGER.debug(
                    "Swallowing %s, the device might be already in the wanted state", ex
                )
                return
            raise

    @override
    async def async_turn_off(self) -> None:
        """Turn the device off."""
        try:
            await self._dev.set_power(False)
        except SongpalException as ex:
            if ex.code == ERROR_REQUEST_RETRY:
                _LOGGER.debug(
                    "Swallowing %s, the device might be already in the wanted state", ex
                )
                return
            raise

    @property
    @override
    def supported_features(self) -> MediaPlayerEntityFeature:
        """Flag supported features; grouping only when the group service is found."""
        features = self._base_supported_features
        if self.hass is not None and async_get_group_manager(
            self.hass
        ).supports_grouping(self.entity_id):
            features |= MediaPlayerEntityFeature.GROUPING
        return features

    @property
    @override
    def group_members(self) -> list[str] | None:
        """Return the entity ids of the group, master first."""
        if self.hass is None:
            return None
        return async_get_group_manager(self.hass).group_members(self.entity_id)

    @override
    async def async_join_players(self, group_members: list[str]) -> None:
        """Group the given players with this one as the group master."""
        await async_get_group_manager(self.hass).async_join(
            self.entity_id, group_members
        )

    @override
    async def async_unjoin_player(self) -> None:
        """Remove this player from its group (dissolves it if this is the master)."""
        await async_get_group_manager(self.hass).async_unjoin(self.entity_id)

    @override
    async def async_mute_volume(self, mute: bool) -> None:
        """Mute or unmute the device."""
        _LOGGER.debug("Set mute: %s", mute)
        return await self._volume_control.set_mute(mute)
