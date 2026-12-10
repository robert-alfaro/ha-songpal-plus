"""Surround/stereo role sensor for Songpal speakers."""

from typing import override

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .entity import SongpalMultiChannelEntity, async_setup_multichannel_platform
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


class SpeakerRoleSensor(SongpalMultiChannelEntity, SensorEntity):
    """The speaker's role in a surround or stereo setup."""

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = [role.value for role in SpeakerRole]

    @property
    @override
    def native_value(self) -> str:
        """Return the role."""
        return self._manager.role(self.member).value
