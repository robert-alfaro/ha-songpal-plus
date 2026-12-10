# Sony Songpal + (custom integration)

Home Assistant's built-in `songpal` integration (core 2026.12.1), extended
with **speaker grouping**:

* **Multiroom** through the standard `media_player.join` / `media_player.unjoin`
  actions.
* **Stereo pairs** (e.g. two SRS-ZR5) and **surround** (a soundbar with
  wireless rears, e.g. HT-NT5 + SRS-ZR5), each with its own group device for
  swapping sides, naming, unpairing, rear tests, distances and levels.

It also fills in what the built-in integration leaves out. That one only
exposes the media player and its sound mode, even though the speakers'
settings service offers much more. Here:

* **Speaker settings** (night mode, subwoofer level, ClearAudio+, HDMI
  control, ...) each get an entity, discovered from the speaker itself, so
  every model gets the settings it actually has.
* **Discovery**: speakers are found by SSDP in the config flow. Their grouping
  capabilities and settings are discovered at runtime and saved, so their
  entities stay in place while a speaker is offline or paired.

Because it uses the same domain, it **replaces** the built-in integration.
Grouping is based on the ideas in the closed PR home-assistant/core#66911,
reworked to follow the review there: no extra config fields, standard
join/unjoin instead of custom actions, and a group manager that works by
entity id.

## Install

With [HACS](https://hacs.xyz): **HACS → ⋮ → Custom repositories**, add
`https://github.com/robert-alfaro/ha-songpal-plus` as an **Integration**,
then download **Sony Songpal +** and restart Home Assistant.

Manually: copy `custom_components/songpal` into
`<config>/custom_components/` and restart.

Your existing Songpal config entries keep working. HA logs a warning that a
custom integration overrides `songpal`; that is expected. To go back to the
built-in integration, remove this one and restart.

## How grouping works

* Grouping uses the UPnP service `urn:schemas-sony-com:service:Group:1`
  (python-songpal `songpal.group.GroupControl`), not the ScalarWebAPI endpoint.
* The UPnP description URL and device UDN come from SSDP. Devices found by SSDP
  save them when discovered. For manually added devices they are looked up in
  HA's SSDP cache by host and then saved to the config entry.
* A speaker only shows the grouping feature once its group service is found.
* `join` on speaker A with members [B, C] creates a group with A as master, or
  adds B and C to the group A already leads.
* `unjoin` on the master dissolves the group. `unjoin` on a member asks the
  master to drop just that speaker (`X_Leave`); if the device refuses, the error
  tells you to unjoin the master instead.
* Group state is read every 30 s, so groups made in the Sony app also show up in
  `group_members`.

```yaml
action: media_player.join
target:
  entity_id: media_player.living_room
data:
  group_members:
    - media_player.kitchen
```

## Surround and stereo pairs

Multiroom (`join`) only carries network audio. Surround and stereo pairs use a
second, undocumented UPnP service, `urn:schemas-sony-com:service:MultiChannel:1`,
the one the Sony app uses. Setting a group up is done on the speakers; the
running group is controlled from its group device (see below). The entities
appear once the speaker's capabilities have been read.

On a soundbar (e.g. HT-NT5):

| Entity | What it does |
|---|---|
| Select **Surround rear left** / **Surround rear right** | Pick the rear speakers |
| Switch **Surround** | Start/stop surround with the chosen rears (one rear = single-rear surround) |

On a speaker that can pair (e.g. SRS-ZR5):

| Entity | What it does |
|---|---|
| Select **Stereo partner** | Pick the speaker to pair with; it plays left when this speaker leads. While paired, both speakers show each other. Choosing another speaker re-pairs with this one leading; None unpairs |
| Switch **Stereo pair** | Pair: this speaker is right and leads; the partner is left. Turning it off on either speaker unpairs |
| Button **Identify** | Before pairing: the speaker announces the side it is chosen for ("left"/"right"), or beeps. Unavailable while paired: speakers refuse it then |

Every speaker with the service also gets a **Speaker role** sensor: none,
surround leader, surround rear left/right, or stereo left/right. Changing a
rear or partner while the setup is active restarts it with the new choice.
The choices are saved in the config entry's options.

While a pair or surround setup is on, the partner/rears leave the home network
(the leader talks to them directly), so their media players are unavailable.
Their other entities stay available, filled in from the leader: role,
partner and the Stereo pair switch (sent to the leader). The speakers' capabilities are saved on the config entry, so this
also works when Home Assistant starts while they are paired.
If Home Assistant starts while a speaker is unreachable, its
media player is still added (unavailable) and reconnects in the background,
instead of the setup being retried; this needs it to have been set up once. The
leader keeps its inputs, so HDMI on the leader plays on both speakers. When a
setup ends, the speakers are looked for again after 15 seconds.

Confirmed on an SRS-ZR5 pair: `X_Start` works once the speakers are out of any
multiroom group (no `X_Invite` needed). The master reports only its partner,
leaving its own side empty in `X_GetState`. `X_PlayReactionSound` fails
(UPnP 810) on a paired master for LEFT, RIGHT and TONE alike.

### Group devices

Once a stereo partner or surround rears are chosen, the leading speaker gets
a group device (e.g. "SRS-ZR5 4C9A87 Stereo", "HT-NT5 Surround"), named
after the pair / surround name. It holds the group's controls:

| Group device | Entity | What it does |
|---|---|---|
| Stereo pair | Button **Swap left/right** | Swap sides (`X_ChangeLR`; only while paired) |
| | Button **Unpair** | End the pair |
| | Text **Name** | The pair's name (as in the Sony app). Used when the pair starts; renames it on the speaker if it is on. Empty = default |
| Surround | Button **Swap rear left/right** | Swap the rears (`X_ChangeLR`; only while surround is on) |
| | Button **Separate** | End surround |
| | Text **Name** | The surround setup's name; works like the pair's |
| | Buttons **Test rear left** / **Test rear right** | Play the soundbar's test sound on a rear (only while surround is on) |
| | Numbers **Rear left/right distance** | Each rear's distance from your seat, in metres (0-10 m), as in the Sony app (`X_SetOffsetTimeByDistance`, cm; the other channels are kept) |
| | Numbers **Rear left/right level** | Each rear's level, -10 to +10 dB in 0.5 dB steps, as in the Sony app (`X_SetOffsetLevel`, 0.1 dB; the other channels are kept) |

The device is named after the pair / surround name, and renamed with it.

While the setup is on, the speakers show as "Connected via" the group device.
Starting a setup, and choosing partner / rears, stays on the speakers;
their Stereo pair / Surround switches can also end it. The group device is
kept when the setup ends, so its entities keep their ids.

## Speaker settings

Each speaker describes its own settings (like the Sony app's menus), and an
entity is created for each, named as the speaker names it:

| Setting type | Entity |
|---|---|
| On/off (e.g. Night, ClearAudio+, Auto Standby) | Switch |
| Choice (e.g. Voice, Dual Mono, Control for HDMI, Bluetooth Codec) | Select |
| Range (e.g. Subwoofer Volume, A/V Sync, equalizer bands) | Number |

Sound settings show as controls; system settings (standby, auto update, HDMI
control) as configuration. A setting the speaker marks unavailable (for the
current input or mode) is unavailable in Home Assistant too. Changes made in
the Sony app or with the remote show up right away. Sound Field and
**Source** (both also on the media player) are created disabled by default;
enable them to use them in automations or dashboards. Skipped: repeat/shuffle
(playback features), Google Cast data sharing, device name and time zone.

The settings found are saved on the config entry, so their entities exist
(unavailable) while the speaker is offline. A diagnostic **IP address**
sensor shows the configured address.

Debug logging:

```yaml
logger:
  logs:
    custom_components.songpal: debug
    songpal: debug
```

## License

Apache License 2.0, as Home Assistant: this integration is built on Home
Assistant's `songpal` integration. See [LICENSE](LICENSE).
