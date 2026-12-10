"""Client for Sony's UPnP MultiChannel service (surround and stereo pairs).

``urn:schemas-sony-com:service:MultiChannel:1`` is what the Sony app uses to
make a soundbar use wireless speakers as surround rears, or to pair two
speakers as stereo left/right. It is undocumented and python-songpal does not
wrap it; the actions below were read from the devices' SCPD:

    X_GetCapability -> Capability ("SURROUND_DOUBLE_FRONT", "SURROUND_DOUBLE_REAR,STEREO", ...)
    X_GetState      -> State, GroupType, GroupName, LeftPlayer, RightPlayer, ...
    X_Start(GroupType, GroupName, LeftPlayer, RightPlayer)
        GroupType: SURROUND_DOUBLE_REAR | SURROUND_SINGLE_REAR | STEREO | NONE
    X_Abort
    X_ChangeLR(LeftPlayer, RightPlayer)
    X_PlayRearSound(RearSpeaker: LEFT | RIGHT | BOTH)       (soundbar)
    X_PlayReactionSound(ReactionSound: LEFT | RIGHT | TONE)  (speakers)
"""

from enum import StrEnum
import logging
from typing import Any

from async_upnp_client.aiohttp import AiohttpRequester
from async_upnp_client.client import UpnpService
from async_upnp_client.client_factory import UpnpFactory

_LOGGER = logging.getLogger(__name__)

MULTICHANNEL_ST = "urn:schemas-sony-com:service:MultiChannel:1"

GROUP_TYPE_NONE = "NONE"
GROUP_TYPE_SURROUND_DOUBLE = "SURROUND_DOUBLE_REAR"
GROUP_TYPE_SURROUND_SINGLE = "SURROUND_SINGLE_REAR"
GROUP_TYPE_STEREO = "STEREO"


class SpeakerRole(StrEnum):
    """Role of a speaker in a surround or stereo setup."""

    NONE = "none"
    SURROUND_LEADER = "surround_leader"
    SURROUND_REAR_LEFT = "surround_rear_left"
    SURROUND_REAR_RIGHT = "surround_rear_right"
    STEREO_LEFT = "stereo_left"
    STEREO_RIGHT = "stereo_right"


# Channels of the X_Get/SetOffset* calls, which set all of them at once.
OFFSET_CHANNELS = ("FL", "C", "FR", "SL", "SR", "SW")
# Per channel offset kinds: (get action, set action, raw min, raw max).
# Distance is in cm (0-10 m); level in 0.1 dB (-10 to +10 dB).
OFFSET_DISTANCE = "distance"
OFFSET_LEVEL = "level"
OFFSETS = {
    OFFSET_DISTANCE: (
        "X_GetOffsetTimeByDistance",
        "X_SetOffsetTimeByDistance",
        0,
        1000,
    ),
    OFFSET_LEVEL: ("X_GetOffsetLevel", "X_SetOffsetLevel", -100, 100),
}

STEREO_ROLES = {SpeakerRole.STEREO_LEFT, SpeakerRole.STEREO_RIGHT}


class MultiChannelControl:
    """Thin async wrapper around the MultiChannel UPnP service."""

    def __init__(self, location: str) -> None:
        """Initialize."""
        self.location = location
        self._service: UpnpService | None = None

    async def connect(self) -> bool:
        """Read the device description; return False without the service."""
        device = await UpnpFactory(AiohttpRequester()).async_create_device(
            self.location
        )
        if not device.has_service(MULTICHANNEL_ST):
            return False
        self._service = device.service(MULTICHANNEL_ST)
        return True

    def has_action(self, action: str) -> bool:
        """Return whether the device offers an action."""
        return self._service is not None and self._service.has_action(action)

    async def call(self, action: str, **kwargs: Any) -> dict[str, Any]:
        """Call an action."""
        assert self._service is not None
        _LOGGER.debug("MultiChannel %s at %s: %s", action, self.location, kwargs)
        result = await self._service.action(action).async_call(**kwargs)
        _LOGGER.debug("MultiChannel %s result: %s", action, result)
        return result

    async def capability(self) -> set[str]:
        """Return the roles the device supports."""
        res = await self.call("X_GetCapability")
        return {
            c.strip() for c in (res.get("Capability") or "").split(",") if c.strip()
        }

    async def state(self) -> dict[str, Any]:
        """Return the current surround/stereo state."""
        return await self.call("X_GetState")

    async def start(self, group_type: str, name: str, left: str, right: str) -> None:
        """Start a surround or stereo setup."""
        await self.call(
            "X_Start",
            GroupType=group_type,
            GroupName=name,
            LeftPlayer=left,
            RightPlayer=right,
        )

    async def abort(self) -> None:
        """End the current setup."""
        await self.call("X_Abort")

    async def change_lr(self, left: str, right: str) -> None:
        """Reassign left and right."""
        await self.call("X_ChangeLR", LeftPlayer=left, RightPlayer=right)

    async def offset(self, kind: str) -> dict[str, Any]:
        """Return a per channel offset (Method, then a raw value per channel)."""
        return await self.call(OFFSETS[kind][0])

    async def set_offset(self, kind: str, method: str, values: dict[str, int]) -> None:
        """Set a per channel offset (raw values for all OFFSET_CHANNELS)."""
        await self.call(OFFSETS[kind][1], Method=method, **values)

    async def set_group_name(self, index: int, name: str) -> None:
        """Rename the saved setup at an index (the active one's is in state)."""
        await self.call("X_SetGroupName", Index=index, GroupName=name)

    async def play_rear_sound(self, speaker: str) -> None:
        """Play the test sound on a rear speaker (LEFT, RIGHT or BOTH)."""
        await self.call("X_PlayRearSound", RearSpeaker=speaker)

    async def play_reaction_sound(self, sound: str) -> None:
        """Play a reaction sound on this speaker (LEFT, RIGHT or TONE)."""
        await self.call("X_PlayReactionSound", ReactionSound=sound)
