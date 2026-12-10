"""Discover and control a Songpal speaker's own settings.

Each speaker describes its settings in a menu (getSettingsTree), much like the
Sony app: a title, a type and the calls that read and change it. Values,
choices and ranges come from those read calls. Entities are created from what
the speaker reports, so model differences (a night mode that is on/off on one
soundbar and a choice on another) need no model knowledge here.

The definitions are saved on the config entry, so the entities exist (as
unavailable) while the speaker is offline, e.g. a stereo partner.
"""

import asyncio
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
import logging
import re
from typing import Any

from songpal import Device, SongpalException

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.debounce import Debouncer
from homeassistant.util.hass_dict import HassKey

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

SETTINGS_STORES: HassKey[dict[str, SongpalSettings]] = HassKey(f"{DOMAIN}_settings")

CONF_SETTINGS = "settings"

TYPE_BOOLEAN = "booleanTarget"
TYPE_ENUM = "enumTarget"
TYPE_INTEGER = "integerTarget"
TYPE_DOUBLE = "doubleNumberTarget"
SUPPORTED_TYPES = {TYPE_BOOLEAN, TYPE_ENUM, TYPE_INTEGER, TYPE_DOUBLE}

# Not useful as entities, or playback (not device) features.
SKIPPED_TARGETS = {"deviceName", "timeZone"}
SKIPPED_GET_APIS = {
    "getPlaybackModeSettings",  # Repeat / shuffle.
    "getWuTangInfo",  # Google Cast usage data / activation.
}
# Also on the media player: created disabled by default.
DISABLED_TARGETS = {"soundField"}  # The media player's sound mode.
# Read calls tried when a speaker has no settings menu.
FALLBACK_GET_APIS = (
    ("audio", "getSoundSettings", "setSoundSettings"),
    ("audio", "getSpeakerSettings", "setSpeakerSettings"),
    ("system", "getPowerSettings", "setPowerSettings"),
    ("system", "getDeviceMiscSettings", "setDeviceMiscSettings"),
)
# Raw labels some firmware reports instead of text.
_RAW_LABEL = re.compile(r"^IDMR_TEXT_")
REFRESH_COOLDOWN = 2


@dataclass
class SettingDef:
    """What a setting is; saved on the config entry."""

    target: str
    type: str
    title: str
    service: str
    get_api: str
    set_api: str
    # Directory titles above the setting, outermost first.
    path: list[str] = field(default_factory=list)

    @property
    def key(self) -> str:
        """Return a stable id for the setting."""
        return f"{self.service}.{self.target}"

    @property
    def name(self) -> str:
        """Return the entity name: the speaker's own title.

        Bare numbers (equalizer bands) get their directory's title.
        """
        title = self.title.strip()
        if (not title or title.isdigit()) and self.path:
            return f"{self.path[-1]} {title}".strip()
        return title or _prettify(self.target)

    @property
    def enabled_default(self) -> bool:
        """Return whether the entity starts enabled (not a media player duplicate)."""
        return self.target not in DISABLED_TARGETS

    @property
    def is_config(self) -> bool:
        """Return whether this is a device configuration setting."""
        return self.service != "audio"


@dataclass
class SettingValue:
    """A setting's current value, choices and availability."""

    value: str | None = None
    available: bool = True
    # (value, label) pairs, for choices.
    options: list[tuple[str, str]] = field(default_factory=list)
    min: float | None = None
    max: float | None = None
    step: float | None = None


def _prettify(value: str) -> str:
    """Return a readable label for a raw value such as "on_narration_off"."""
    words = re.sub(r"([a-z])([A-Z])", r"\1 \2", value).replace("_", " ")
    return words[:1].upper() + words[1:]


def _label(candidate: dict[str, Any]) -> str:
    title = (candidate.get("title") or "").strip()
    value = str(candidate.get("value"))
    if not title or _RAW_LABEL.match(title):
        return _prettify(value)
    return title


def _number(value: Any) -> float | None:
    try:
        number = float(value)
    except TypeError, ValueError:
        return None
    # -1 and None mean "not given" in candidates.
    return None if number == -1 else number


def _parse_value(raw: dict[str, Any]) -> SettingValue:
    """Parse one entry of a read call's result."""
    candidates = raw.get("candidate") or []
    result = SettingValue(
        value=None if raw.get("currentValue") is None else str(raw["currentValue"]),
        available=raw.get("isAvailable", True) is not False,
    )
    if raw.get("type") in (TYPE_INTEGER, TYPE_DOUBLE) and candidates:
        first = candidates[0]
        result.min = _number(first.get("min"))
        result.max = _number(first.get("max"))
        result.step = _number(first.get("step"))
    else:
        labels: set[str] = set()
        for cand in candidates:
            if cand.get("value") is None:
                continue
            value = str(cand["value"])
            label = _label(cand)
            if label in labels:
                label = f"{label} ({value})"
            labels.add(label)
            result.options.append((value, label))
        if result.value is not None and result.value not in (
            v for v, _ in result.options
        ):
            result.options.append((result.value, _prettify(result.value)))
    return result


class SongpalSettings:
    """The settings of one speaker (config entry)."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Initialize from the definitions saved on the entry."""
        self.hass = hass
        self.entry = entry
        self.defs: dict[str, SettingDef] = {}
        for saved in entry.data.get(CONF_SETTINGS, []):
            try:
                definition = SettingDef(**saved)
            except TypeError:
                continue
            self.defs[definition.key] = definition
        self.values: dict[str, SettingValue] = {}
        self.connected = False
        self._dev: Device | None = None
        # Availability from the menu (with its directories), by key.
        self._menu_available: dict[str, bool] = {}
        self._listeners: list[Callable[[], None]] = []
        # The media player, for entities mirroring it (Source).
        self.media_player: Any = None
        self._media_player_listeners: list[Callable[[], None]] = []
        self._def_listeners: list[Callable[[], None]] = []
        self._refresh = Debouncer(
            hass,
            _LOGGER,
            cooldown=REFRESH_COOLDOWN,
            immediate=True,
            function=self._async_refresh,
            background=True,
        )

    # ------------------------------------------------------------------
    # Listeners

    @callback
    def async_add_listener(self, listener: Callable[[], None]) -> CALLBACK_TYPE:
        """Call listener on value or availability changes."""
        self._listeners.append(listener)
        return lambda: self._listeners.remove(listener)

    @callback
    def async_add_defs_listener(self, listener: Callable[[], None]) -> CALLBACK_TYPE:
        """Call listener when new settings are discovered."""
        self._def_listeners.append(listener)
        return lambda: self._def_listeners.remove(listener)

    @callback
    def async_add_media_player_listener(
        self, listener: Callable[[], None]
    ) -> CALLBACK_TYPE:
        """Call listener when the media player's state is written."""
        self._media_player_listeners.append(listener)
        return lambda: self._media_player_listeners.remove(listener)

    @callback
    def async_media_player_updated(self) -> None:
        """Tell listeners the media player's state changed."""
        for listener in list(self._media_player_listeners):
            listener()

    @callback
    def _async_notify(self) -> None:
        for listener in list(self._listeners):
            listener()

    # ------------------------------------------------------------------
    # Connection (driven by the media player, which owns the device)

    @callback
    def async_connected(self, dev: Device) -> None:
        """Read the settings now that the speaker is reachable."""
        self._dev = dev
        self.connected = True
        self.async_schedule_refresh()

    @callback
    def async_disconnected(self) -> None:
        """Mark the settings unavailable."""
        if self.connected:
            self.connected = False
            self._async_notify()

    @callback
    def async_schedule_refresh(self) -> None:
        """Read the settings again (debounced)."""
        if self._dev is not None:
            self.hass.async_create_task(self._refresh.async_call())

    @callback
    def async_setting_changed(self, target: str, value: Any) -> None:
        """Follow a change notified by the speaker.

        Other settings may become (un)available with it, so all are read
        again shortly after.
        """
        for key, definition in self.defs.items():
            if definition.target == target and key in self.values:
                self.values[key].value = None if value is None else str(value)
        self._async_notify()
        self.async_schedule_refresh()

    @callback
    def async_shutdown(self) -> None:
        """Stop pending refreshes."""
        self._refresh.async_shutdown()

    # ------------------------------------------------------------------
    # Reading

    async def _async_refresh(self) -> None:
        dev = self._dev
        if dev is None:
            return
        try:
            found = await self._async_discover(dev)
            values = await self._async_read_values(dev, found)
        except Exception as err:  # noqa: BLE001
            # A background read: never let an odd reply escape; retried on the
            # next change or reconnect.
            _LOGGER.debug("Unable to read settings of %s: %r", self.entry.title, err)
            return
        # Only settings the speaker returned a value for become entities.
        found = {k: d for k, d in found.items() if k in values}
        new = found.keys() - self.defs.keys()
        self.defs.update(found)
        self.values = values
        self._async_save()
        if new:
            _LOGGER.debug("New settings for %s: %s", self.entry.title, sorted(new))
            for listener in list(self._def_listeners):
                listener()
        self._async_notify()

    async def _async_discover(self, dev: Device) -> dict[str, SettingDef]:
        """Return the settings in the speaker's menu."""
        found: dict[str, SettingDef] = {}
        self._menu_available = {}
        try:
            tree = await dev.services["system"]["getSettingsTree"]({"usage": ""})
        except SongpalException, KeyError:
            tree = None
        if tree:
            self._walk(tree.get("settings") or [], [], True, found)
            return found
        # No menu: ask the usual read calls for everything they have.
        for service, get_api, set_api in FALLBACK_GET_APIS:
            for raw in await self._async_read(dev, service, get_api):
                target = raw.get("target")
                if raw.get("type") not in SUPPORTED_TYPES or not target:
                    continue
                definition = SettingDef(
                    target=target,
                    type=raw["type"],
                    title=raw.get("title") or "",
                    service=service,
                    get_api=get_api,
                    set_api=set_api,
                )
                if self._wanted(definition):
                    found[definition.key] = definition
        return found

    def _walk(
        self,
        nodes: list[dict[str, Any]],
        path: list[str],
        available: bool,
        found: dict[str, SettingDef],
    ) -> None:
        for node in nodes:
            node_available = available and node.get("isAvailable", True) is not False
            title = (node.get("title") or "").strip()
            if node.get("type") == "directory":
                self._walk(
                    node.get("settings") or [],
                    [*path, title] if title else path,
                    node_available,
                    found,
                )
                continue
            api = node.get("apiMapping") or {}
            target = api.get("target")
            if node.get("type") not in SUPPORTED_TYPES or not target:
                continue
            definition = SettingDef(
                target=target,
                type=node["type"],
                title=title,
                service=api.get("service") or "",
                get_api=(api.get("getApi") or {}).get("name") or "",
                set_api=(api.get("setApi") or {}).get("name") or "",
                path=path,
            )
            if definition.key in found or not self._wanted(definition):
                continue
            found[definition.key] = definition
            # The menu's availability (with its directories) is kept apart.
            self._menu_available[definition.key] = node_available

    @staticmethod
    def _wanted(definition: SettingDef) -> bool:
        return bool(
            definition.service
            and definition.get_api
            and definition.set_api
            and definition.target not in SKIPPED_TARGETS
            and definition.get_api not in SKIPPED_GET_APIS
        )

    async def _async_read_values(
        self, dev: Device, defs: dict[str, SettingDef]
    ) -> dict[str, SettingValue]:
        """Read the values of the settings, one call per read API."""
        values: dict[str, SettingValue] = {}
        calls = {(d.service, d.get_api) for d in defs.values()}
        results = await asyncio.gather(
            *(self._async_read(dev, service, api) for service, api in calls)
        )
        for (service, _api), raws in zip(calls, results, strict=True):
            for raw in raws:
                key = f"{service}.{raw.get('target')}"
                if key not in defs:
                    continue
                value = _parse_value(raw)
                value.available = value.available and self._menu_available.get(
                    key, True
                )
                values[key] = value
        return values

    @staticmethod
    async def _async_read(dev: Device, service: str, api: str) -> list[dict[str, Any]]:
        try:
            method = dev.services[service][api]
        except KeyError, SongpalException:
            return []
        for params in ({"target": ""}, {}):
            try:
                result = await method(params)
            except SongpalException as err:
                _LOGGER.debug("%s.%s(%s) failed: %s", service, api, params, err)
                continue
            if isinstance(result, dict):
                return [result]
            if isinstance(result, list):
                return [r for r in result if isinstance(r, dict)]
            return []
        return []

    @callback
    def _async_save(self) -> None:
        saved = [asdict(d) for d in self.defs.values()]
        if self.entry.data.get(CONF_SETTINGS) != saved:
            self.hass.config_entries.async_update_entry(
                self.entry, data={**self.entry.data, CONF_SETTINGS: saved}
            )

    # ------------------------------------------------------------------
    # Changing

    def is_available(self, key: str) -> bool:
        """Return whether a setting can be used now."""
        value = self.values.get(key)
        return self.connected and value is not None and value.available

    async def async_set(self, key: str, value: str) -> None:
        """Change a setting on the speaker."""
        definition = self.defs[key]
        if self._dev is None or not self.connected:
            raise HomeAssistantError(f"{self.entry.title} is not reachable")
        try:
            method = self._dev.services[definition.service][definition.set_api]
            await method({"settings": [{"target": definition.target, "value": value}]})
        except (KeyError, SongpalException) as err:
            raise HomeAssistantError(
                f"Unable to change {definition.name} on {self.entry.title}: {err}"
            ) from err
        if (current := self.values.get(key)) is not None:
            current.value = value
        self._async_notify()
        self.async_schedule_refresh()


@callback
def async_get_settings(hass: HomeAssistant, entry: ConfigEntry) -> SongpalSettings:
    """Return the settings store of a speaker, creating it if needed."""
    stores = hass.data.setdefault(SETTINGS_STORES, {})
    if (store := stores.get(entry.entry_id)) is None:
        store = stores[entry.entry_id] = SongpalSettings(hass, entry)
    return store


@callback
def async_remove_settings(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Drop a speaker's settings store."""
    if (
        store := hass.data.get(SETTINGS_STORES, {}).pop(entry.entry_id, None)
    ) is not None:
        store.async_shutdown()
