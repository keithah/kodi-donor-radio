# Kodi Radio

A GPL-2.0-or-later Kodi radio and controlled monetization POC. Search Radio
Browser, browse countries and tags, save places and favorites, and play supported
stations through a Python relay embedded in the addon service. Native Kodi
listings, sequential setup dialogs, and a shared offline radio map are implemented.
Optional diagnostics record ICY metadata and explicit HLS cue evidence. Opt-in VAST preroll and midroll replacement are
restricted to configured loopback HLS fixtures. A separate, opt-in network
pre-roll plays MP3 ads from a configured VAST tag (Live365 Audience Network)
before Radio Browser stations and fires their tracking from observed Kodi
player time; it is off by default and its default tag is the partner's
production pre-roll zone. Experimental fixture success beacons require a qualified
controlled fixture launch. Neither path is production-validated or billable yet.

**Earlier playback validation: Kodi 21.3 Omega on macOS ARM64**, including MP3, AAC,
ICY and five controlled HLS cue scenarios. This host required a process-local
workaround for a Kodi USB initialization hang. Advancing player time and cue
logs were verified; audible output was not independently confirmed. See
[the validation record](docs/testing.md) for evidence and remaining limits.
The later Kodi-master owned-renderer experiment has captured audio and real
loopback beacons, but its runtime gate **failed**; see the
[2026-10-29 checkpoint](docs/superpowers/reports/kodi-owned-clock-beacons-2026-10-29.md).

## Build and install

The addon requires only Kodi's Python APIs and the Python standard library.
No external proxy, hosted relay, executable, FFmpeg or pip installation is needed
at runtime. The service binds an OS-assigned port on `127.0.0.1` and exposes
opaque session URLs; station URLs are never arbitrary loopback relay parameters.

From the repository root:

```sh
python3 -m pytest -q
python3 tools/package_addon.py --output dist
python3 tools/check_package.py dist/plugin.audio.radio-0.1.0.zip
```

`pytest` is a development dependency (`python3 -m pip install pytest` in a local
virtual environment if needed). Packaging/checking use the standard library.
The ZIP has one `plugin.audio.radio/` root. It contains the approved
source, metadata, localization, full GPL v2 license and project-authored geometric
artwork. Tests, development tools, generated audio, caches and secrets are excluded.
Fixed ordering, timestamps and mode 0644 produce byte-identical ZIPs for identical
source, independent of filesystem metadata. New addon source files must be added
to the explicit manifest in `tools/check_package.py`.

Copy the ZIP to the Kodi device. In Kodi, enable **Settings → System → Add-ons →
Unknown sources**, then choose **Add-ons → Install from zip file** and select
`plugin.audio.radio-0.1.0.zip`. Find **Kodi Radio** under music
add-ons. Search or browse, select a station, and use Kodi's normal playback stop
controls. Keep the bundled service enabled. Changing diagnostics, test mode, or
the fixture origin restarts the service and retires existing playback sessions.
Advertising settings apply to the next station selection without a restart.

Builds before 2026-12-25 used the id `plugin.audio.kodi_donor_radio`. Kodi treats
the new id as a different add-on and starts it empty. To keep places, favorites
and history, first close Kodi and copy the contents of
`userdata/addon_data/plugin.audio.kodi_donor_radio/` into
`userdata/addon_data/plugin.audio.radio/`; only then uninstall the old add-on.
Kodi's own favourites that point at the old `plugin://` address must be added again.

## Places, favorites, and map

The root lists setup, saved places, Favorites, genre/country browsing, Search,
Open the map, Settings, and the existing ICY marker action. Station menus provide
Play, Add to / Remove from favorites, Show on map, Station info, and an explicit
Vote for station action. Voting asks for confirmation, sends one non-retried
Radio Browser vote, and does not count as a play. Station routes contain UUIDs;
playback resolves the current stream through the relay. Favorites retain safe
display metadata and the last deliberate-play time.

Choose **Set up Kodi Radio** from the root, or **Run setup** in Settings. Native dialogs ask
for a country before browsing its bounded station scan or searching for a place
within that country, then offer a radius
of 10, 25, 60, 100, or 250 miles. Save one or more places at the final confirmation;
cancelling leaves existing places unchanged. Place menus change the radius,
choose the default, or remove the place. Nearby results are filtered locally
from bounded country pages, so they are not a complete nearby-station catalog.
`places.json` and `favorites.json` live in the add-on's Kodi profile; stream URLs
and service credentials are excluded.

| Setting | Default | Behavior |
| --- | --- | --- |
| Guided setup | Off | Offer setup once per Kodi session when opening the root with no saved places; the setup row and Settings action remain available after cancellation |
| Offer setup at the top of the list | On | Show the root setup action |
| Preview stations while browsing | On | Preview a station after 400 ms of stable focus in the map rail |
| Run setup | Action | Run the same setup dialogs from Settings |

**Open the map** and **Show on map** launch the same custom window. It displays
up to 60 city pins from a maximum 200-row discovery seed and up to 50 stations in
the selected city's rail. Directional navigation is intended to move between
cities without wrapping, with rail, Preview, and Back controls. The map renders
bundled Natural Earth land polygons locally for the current view behind geographically aligned pins and a graticule. It needs no map tile
service or extra imaging dependency. Generated 1680×840 PNGs display in a
1030×515 viewport; profile storage retains at most 20 generated textures, each
at most 2 MiB, with atomic writes and Kodi image-cache bypass. Image failures
leave station navigation and playback available. The themed Home, Now playing,
and other themed screens,
`interface` selector, and `theme_open_on` setting are deferred.

Map previews do not report Radio Browser clicks. A deliberate Play reports one
best-effort click after successful resolution. Moving focus or closing the map
cancels preview work and retires only its owned relay session. Add-on direct
playback starts share a profile lock and intent token. Kodi UI actions, other
add-ons, and native `setResolvedUrl` starts remain outside that lock and can
race; the pending preview handoff is bounded to five seconds.

The new GUI has automated and package coverage. Its Kodi 21.3 live acceptance is
**partial**: listings, station-context and root map entry, preview inside the map,
return selection, setup cancellation, and settings were observed. Reliable setup
completion, the full D-pad/focus matrix, live click count, controlled-fixture and
audible playback, and preview cancellation remain unverified.
See [the live GUI follow-up](docs/testing.md#live-gui-follow-up--2026-10-24).

## Stream scope

| Input | POC behavior |
| --- | --- |
| Public HTTP/HTTPS continuous MP3/AAC | Bounded streaming relay; codec/demux playback needs Kodi validation |
| ICY metadata | Remove framing without changing audio; classify explicit AD commands, Adswizz `adw_ad` fields, and cautious inferred markers on the same connection; never replace ICY audio or send VAST beacons |
| M3U/PLS station indirection | Follow at most three indirections, with loop/size/redirect limits |
| Ordinary clear HLS master/media playlists | Rewrite supported playlist/segment/map references; preserve signed relative URLs and rendition state; log AdsWizz ad-break transitions only when an `adswizzContext` EXTINF field accompanies an `ad_*.aac` segment from the known AdsWizz delivery host |
| Explicit HLS CUE-OUT/CONT/IN and DATERANGE evidence | Observe and classify cautiously; receipt time is distinct from audible playback time |
| Encrypted HLS/DRM, low latency HLS, content steering, variable substitution, unsupported URI-bearing extensions | Fail closed; no direct upstream playback fallback |
| Non-HTTP(S), credential-bearing, private/loopback station URLs | Reject; developer fixtures have a separate exact-origin test-mode exception |

## Network pre-roll (Live365 VAST)

Turn on **Settings → Network pre-roll ads → Play a network pre-roll before
stations**. The default tag is the production pre-roll zone; its `{NAME}` fields are filled
from the station and settings, or dropped when unknown. For testing, set the tag
to the always-on development zone
`https://ssp.audiocdn.com/vast/tag?zoneId=ortb-test-zone&position=pre`. Neither
zone fills every request, so a station can start without a pre-roll even when
the tag is correct. Partner validation of the request data is still required
before going live.

When a Radio Browser station is chosen, the service requests the tag, keeps the
returned MP3 creatives in memory, and gives Kodi a loopback
`/network-ads/<token>.mp3` URL. After each creative ends naturally the next one
plays, then the station. No fill, a VAST/transport error, or a bad creative plays
the station directly, and a creative Kodi cannot play is skipped. Stopping during
an ad stops; the station does not start. Preparing a break has a 10 s budget for
the tag and all downloads, a pre-roll plays at most once every five minutes, at most two breaks prepare at once, and finished
creatives are dropped from memory. The service keeps about 8 creatives; the
pod that is playing is never dropped, so a new pod that arrives during it can
briefly push the total above 8.

Every parameter in the partner's integration guide that applies to a radio app is
sent, URL encoded. Values already present in the configured tag are never
overridden, except `{NAME}` or `%%NAME%%` placeholders: those are filled from the table below
or dropped. When the tag asks for them, `ip` (same rule as `X-Device-IP`) and
`user_agent` are also sent as query fields.

| Sent | Source |
| --- | --- |
| `X-Device-User-Agent` header | Kodi's user agent (also the request `User-Agent`) |
| `X-Device-IP` header | Override setting, else this device's IPv4 when publicly routable; omitted behind NAT |
| `zoneId`, `position` | The configured tag (`position=pre` added if missing) |
| `content_genre` | First Radio Browser tag, else the fallback genre setting |
| `content_language`, `content_country` | Station language mapped to ISO 639-1; station country code |
| `publisher_name` | Setting, else the station name |
| `publisher_domain`, `content_categories`, `blocked_categories`, `store_url`, `schain` | Settings, when set |
| `maxAds`, `duration` | Settings (1-5 ads; break seconds × 1000, omitted when 0) |
| `bundle_id` | `plugin.audio.radio` |
| `gdpr`, `consent` | GDPR setting (Unknown omits); the setting's consent only when GDPR applies. A `gdpr` of `0` or `1` or a `consent` already in the tag is sent as written, so changing the setting does not remove it (edit the tag instead); any other tag `gdpr` value is dropped and the setting's value is sent |

Kodi has no advertising ID, so `maid` is not sent.
Podcast and out-of-home parameters do not apply.

Tracking: Impression and `start` fire when the player clock first advances; the
quartiles fire on the first 250 ms service sample at or after 25/50/75% of the
measured MP3 length (the VAST duration when it cannot be measured); `complete` fires when Kodi ends the creative naturally after all
quartiles, ending between 1.5 s before that length and 10% + 1.5 s
after it. A Kodi seek, a forward jump or a backward jump stops further events for
that creative, and a chained creative that has not started within 10 s is
skipped. Stop or error never sends later events; a
playback error before start sends the Error URL with code 405. Fetching or
caching a creative never counts as an impression. Each beacon is attempted at
most once, without retries; if the beacon queue is full it is dropped (recorded
as `dropped` with diagnostics on). Beacons go from the listener's device with Kodi's `User-Agent`; the
`X-Device-*` headers go only to the ad request and same-origin wrappers;
cross-origin hops (redirects or wrappers) do not receive them. With diagnostics on, `events.jsonl` records each beacon's
target, observed player position, HTTP outcome and latency (never its URL).

## Controlled VAST status

Ad insertion is an opt-in development feature. `test_mode`, `ad_enabled`,
`ad_preroll`, and `ad_midroll` default off, and the VAST URL defaults empty.
The current implementation accepts only the configured numeric loopback fixture
origin; it does not request production ads and does not monetize ordinary Radio
Browser stations. The supported insertion fixture is clear, single-rendition
AAC-LC in MPEG-TS at 48 kHz stereo. Preroll is prepared before playback; midroll
replacement requires a complete, explicitly marked HLS break and an exact
measured sample-count match. No-fill, unsupported media, or mismatch preserves
the station's original break.

The controlled test menu's **Test ad tracking** context action uses the legacy
continuous AAC adapter. It explicitly selects Kodi VideoPlayer and qualifies that
exact route with already-enabled FFmpegDirect 22.2.10, 22.2.11 or 22.2.12
(Kodi 22's repository serves 22.2.12). A short-lived, single-use
launch ticket binds that selection
to one fixture session. Tracking also requires owned AV startup, consecutive
clock progress, and matching session and URL observations. Paused/interrupted ads,
seeks and ambiguous clocks cannot report completion. Zero-start prerolls on this
legacy path suppress all success beacons.
Buffering after established playback revokes that session’s qualification. Ordinary
playback does not acquire this qualification. Adaptive/native fallbacks remain
available, but do not acquire the continuous clock contract.

The separate owned-renderer experiment uses a precomposed controlled HLS fixture
and a session-bound native clock. It has sent actual loopback preroll and midroll
beacons, but has not passed captured-audio acceptance. The latest complete run
contains an unexpected 19.354 ms silence gap; an earlier run also qualified a
clock query inside silence. See the
[current checkpoint](docs/superpowers/reports/kodi-owned-clock-beacons-2026-10-29.md)
for the failed gate and remaining work. Neither path is claimed seamless. The
[earlier continuous-path report](docs/testing-continuous-clock.md) retains its
observed pause/resume omission. No Kodi-core audio or pause change is included.
These checks are release gates; the current build is not a production ad system.
See the [monetization roadmap](docs/monetization-roadmap.md) and
[validation record](docs/testing.md).

The separate `pvr.radio` add-on, which lists favorites and saved places in
Kodi's Radio section, reads this add-on's `favorites.json` and `places.json`;
see [the pvr.radio design note](docs/pvr-radio-design.md).

A directory entry is a hint, not proof of codec or protocol support. Broken,
geo-restricted, certificate-invalid and unavailable stations can fail independently
of the parser. Continuous streams and rewritten manifests accept the initial
`Range: bytes=0-` probe with a full HTTP 200 response; other seeks return 416.
Segment/map byte ranges retain upstream 206/416 semantics. HEAD returns retained
metadata for continuous streams and playlist MIME types without consuming playback;
segment/map HEAD remains 405. Continuous streams have one consumer and retire on disconnect. Kodi's
probing/reopening behavior still needs runtime validation. HLS routes preserve
only allowlisted media extensions after opaque IDs. Extensionless or unknown
segment extensions remain opaque and may be rejected by strict demuxers.
Supported HLS syntax is defined by
`resources/lib/hls.py`; in-band SCTE-35/ID3/codec parsing is outside this POC.

## Diagnostics and controlled verification

Diagnostics default off. Enable **Diagnostic logging** in addon settings to write
sanitized JSON lines to
`special://profile/addon_data/plugin.audio.radio/events.jsonl` and
Kodi's debug logger. Local files rotate at 1 MiB with two backups; evidence fields
are bounded to 2,048 bytes. The service descriptor in that profile is transient
control state and must not be shared. Event logs suppress URL query strings,
credentials and sensitive title/cue fields, and session/rendition IDs (relay
bearer tokens) are written only as correlation hashes; inspect any diagnostic
export before sharing it. Radio Browser receives normal directory reads and one non-retried
click report when a listener selects a real station; no click is reported by the
smoke tool or fixture navigation.

Generate playable authored 440 Hz tones and run the developer fixture server:

```sh
python3 tools/generate_audio.py
python3 tools/fixture_server.py --assets tests/generated-audio --port 8765
```

The generator finds `ffmpeg` on `PATH`. If it is installed elsewhere, pass its
location with `--ffmpeg /path/to/ffmpeg`.

To decode MP3, ICY and normal HLS fixtures through an automatically started
relay and origin, run after generating assets:

```sh
python3 tools/smoke_relay_ffmpeg.py
```

This developer smoke requires two seconds of nonzero decoded PCM audio from each
fixture; it does not run Kodi.

Both tools find `ffmpeg` on `PATH`; pass `--ffmpeg /path/to/ffmpeg` if it is
installed elsewhere. Generated MP3/AAC/HLS assets are ignored under
`tests/generated-audio/` and excluded from the ZIP. In addon
settings enable test mode, set the exact origin `http://127.0.0.1:8765` without a
trailing slash, and enable diagnostics. Open **Controlled test streams**. Restart
the fixture server between scenarios so its three manifest windows begin fresh.
Compare events with `/expected/{scenario}.json`, and record heard tone audio,
stop/switch/restart behavior and cleanup timings in [docs/testing.md](docs/testing.md).
See [fixture routes and timelines](tools/README-fixtures.md).

Controlled ICY marker streams are available at `/icy/{scenario}.mp3`, with
expected ordered observations at `/expected/icy/{scenario}.json`. They cover
AD commands, TildeATS category 4/category 0 and `##` end forms, wrapped
commands, punctuation candidates, inferred endings and unresolved timeout.
With test mode enabled and the exact loopback origin configured, Kodi's
controlled-stream menu includes one playable entry per ICY scenario, backed by
the generated MP3 tone.
Unknown values remain bounded evidence: at most 64 observations within 300
seconds. Listener labels apply to the active station session; remembering a
label stores that exact marker for that station. ICY remains observation-only,
and its framing is removed without changing audio bytes. See the fixture guide
for the supported conventions and limitations.

For a bounded live read without synthetic click counts:

```sh
python3 tools/smoke_radio_browser.py --limit 3
```

Discovery and each station have a 15-second deadline by default; up to three
HLS manifest levels and one 4 KiB segment sample are read per station. Continuous
samples use the resolver's initial bytes, at most 512 bytes. Output contains UUID,
scheme, protocol and outcome, never upstream URLs or metadata. Exit 0 means every
sample returned bytes, 1 means discovery/reachability/policy/unsupported/empty-sample
failure, and 2 identifies a parser failure. This is no proof of decoded/audible
media, cue coverage, advertisement presence or absence, paid demand, or revenue.

## License and next stages

Project-authored source, tools, tests, synthetic tone generation and the radio
icon/fanart are licensed under GPL-2.0-or-later. The complete GPL version 2 text is
in [LICENSE.txt](plugin.audio.radio/LICENSE.txt); you may choose any later
GPL version. Artwork is original geometry with no third-party imagery, fonts or
Kodi logo. Radio Browser entries and third-party streams retain their respective
rights; this license does not relicense station content.

Monetization remains the product goal under the user-directed repository-policy
exception assumption. This assumption is not independently verified repository
approval. [The staged roadmap](docs/monetization-roadmap.md) retains VAST/preroll,
HLS replacement, continuous-stream investigation, and listener ad budgets with
explicit decisions and acceptance evidence before each implementation phase.
