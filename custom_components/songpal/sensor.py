"""Surround/stereo role and IP address sensors for Songpal speakers."""

from typing import override
from urllib.parse import urlparse

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import CONF_ENDPOINT, DOMAIN
from .entity import (
    SongpalMultiChannelEntity,
    async_setup_multichannel_platform,
    async_when_media_player_known,
)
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

    # On the speaker's device, once its media player is registered.
    async_when_media_player_known(
        hass,
        entry,
        lambda unique_id: async_add_entities([IpAddressSensor(entry, unique_id)]),
    )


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
