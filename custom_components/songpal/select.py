"""Surround rear and stereo partner selection for Songpal speakers."""

from typing import override

from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import CONF_STEREO_PARTNER, CONF_SURROUND_LEFT, CONF_SURROUND_RIGHT
from .entity import SongpalMultiChannelEntity, async_setup_multichannel_platform
from .group import GroupMember, SongpalGroupManager
from .setting_entity import (
    ENUM_TYPES,
    SongpalSettingSelect,
    async_setup_settings_platform,
)

NO_SPEAKER = "None"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the selects."""

    def _factory(manager: SongpalGroupManager, member: GroupMember):
        entities: list[SelectEntity] = []
        if member.can_lead_surround:
            entities += [
                SurroundRearSelect(
                    manager, member, "surround_rear_left", CONF_SURROUND_LEFT
                ),
                SurroundRearSelect(
                    manager, member, "surround_rear_right", CONF_SURROUND_RIGHT
                ),
            ]
        if member.can_stereo:
            entities.append(StereoPartnerSelect(manager, member, "stereo_partner"))
        return entities

    async_setup_multichannel_platform(hass, entry, async_add_entities, _factory)
    # The speaker's own settings.
    async_setup_settings_platform(
        hass, entry, async_add_entities, ENUM_TYPES, SongpalSettingSelect
    )


class _SpeakerSelect(SongpalMultiChannelEntity, SelectEntity):
    """Choose another Songpal speaker."""

    _option: str

    def _candidates(self) -> list[GroupMember]:
        raise NotImplementedError

    def _current(self) -> GroupMember | None:
        return self._manager.selected(self.member, self._option)

    @property
    @override
    def options(self) -> list[str]:
        """Return the speakers to choose from."""
        names = [m.name for m in self._candidates()]
        if (current := self._current()) is not None and current.name not in names:
            names.append(current.name)
        return [NO_SPEAKER, *names]

    @property
    @override
    def current_option(self) -> str | None:
        """Return the chosen speaker."""
        current = self._current()
        return current.name if current else NO_SPEAKER

    @override
    async def async_select_option(self, option: str) -> None:
        """Choose a speaker."""
        choice = None
        if option != NO_SPEAKER:
            choice = next((m for m in self._candidates() if m.name == option), None)
            if choice is None:
                raise ServiceValidationError(f"Unknown speaker {option}")
        await self._manager.async_select(self.member, self._option, choice)


class SurroundRearSelect(_SpeakerSelect):
    """Choose the left or right surround rear of a soundbar."""

    def __init__(self, manager, member, key: str, option: str) -> None:
        """Initialize."""
        super().__init__(manager, member, key)
        self._option = option

    def _candidates(self) -> list[GroupMember]:
        return self._manager.rear_candidates(self.member)

    def _current(self) -> GroupMember | None:
        return self._manager.current_rear(self.member, self._option)


class StereoPartnerSelect(_SpeakerSelect):
    """Choose the stereo partner; it plays left when this speaker leads.

    While paired, it shows the other speaker on both speakers. Choosing
    another speaker re-pairs with this one leading; None unpairs.
    """

    _option = CONF_STEREO_PARTNER

    def _candidates(self) -> list[GroupMember]:
        return self._manager.stereo_candidates(self.member)

    def _current(self) -> GroupMember | None:
        # While paired, both speakers show each other.
        return self._manager.stereo_partner(self.member)
