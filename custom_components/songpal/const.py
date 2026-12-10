"""Constants for the Songpal component."""

DOMAIN = "songpal"

CONF_ENDPOINT = "endpoint"
# UPnP device description URL and UDN, used for the UPnP group service.
# Filled in automatically from SSDP discovery; never asked from the user.
CONF_UPNP_LOCATION = "upnp_location"
CONF_UDN = "udn"

ERROR_REQUEST_RETRY = 40000

SCALARWEB_ST = "urn:schemas-sony-com:service:ScalarWebAPI:1"
GROUP_ST = "urn:schemas-sony-com:service:Group:1"

SIGNAL_GROUP_UPDATED = f"{DOMAIN}_group_updated"
SIGNAL_MULTICHANNEL_READY = f"{DOMAIN}_multichannel_ready"

# Config entry options holding the chosen surround rears / stereo partner (UDNs).
CONF_SURROUND_LEFT = "surround_left"
CONF_SURROUND_RIGHT = "surround_right"
CONF_STEREO_PARTNER = "stereo_partner"
CONF_STEREO_NAME = "stereo_name"
CONF_MC_CAPABILITY = "multichannel_capability"
CONF_GROUP_DEVICES = "group_devices"
CONF_MC_ACTIONS = "multichannel_actions"
CONF_SURROUND_NAME = "surround_name"
