"""Surround/stereo role and IP address sensors for Songpal speakers."""

from typing import override
from urllib.parse import urlparse

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import CONF_ENDPOINT, DOMAIN
from .entity import SongpalMultiChannelEntity, async_setup_multichannel_platform
from .group import media_player_unique_id
from .multichannel import SpeakerRole


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the sensors."""
    async_setup_multichannel_platform(
        hass,
        entry,
        async_add_entities,
        lambda manager, member: [SpeakerRoleSensor(manager, member, "speaker_role")],
    )

    # The IP address joins the media player's device, which must be known:
    # on a first setup the media player may be registered after this.
    @callback
    def _async_add_ip() -> bool:
        if (unique_id := media_player_unique_id(hass, entry.entry_id)) is None:
            return False
        async_add_entities([IpAddressSensor(entry, unique_id)])
        return True

    if not _async_add_ip():
        unsub = None

        @callback
        def _registry_updated(event: Event[er.EventEntityRegistryUpdatedData]) -> None:
            nonlocal unsub
            if event.data["action"] == "create" and _async_add_ip() and unsub:
                unsub()
                unsub = None

        unsub = hass.bus.async_listen(
            er.EVENT_ENTITY_REGISTRY_UPDATED, _registry_updated
        )
        entry.async_on_unload(lambda: unsub() if unsub else None)


class SpeakerRoleSensor(SongpalMultiChannelEntity, SensorEntity):
    """The speaker's role in a surround or stereo setup."""

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = [role.value for role in SpeakerRole]

    @property
    @override
    def native_value(self) -> str:
        """Return the role."""
        return self._manager.role(self.member).value


class IpAddressSensor(SensorEntity):
    """The speaker's IP address, from its configured endpoint."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_translation_key = "ip_address"

    def __init__(self, entry: ConfigEntry, mp_unique_id: str) -> None:
        """Initialize."""
        self._attr_unique_id = f"{mp_unique_id}_ip_address"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, mp_unique_id)})
        self._attr_native_value = urlparse(entry.data[CONF_ENDPOINT]).hostname
