# pvr.radio — Kodi Radio in Kodi's Radio section

Decided with Keith on 2026-12-25. The add-on lives in its own repository,
[keithah/pvr.radio](https://github.com/keithah/pvr.radio); this note records
why it is shaped the way it is and how it relates to the Python add-on here.

## Why a second add-on

Kodi's built-in Radio section is filled only by PVR clients, and PVR clients are
C++ binary add-ons built against Kodi's add-on dev kit. The Python add-on cannot
appear there, and its code cannot be reused in one. `pvr.radio` (display name
"Kodi Radio") is a small PVR client that puts the listener's stations there.

## Decisions

| Question | Decision | Reason |
| --- | --- | --- |
| Which stations become channels | The Python add-on's favorites, plus one channel group per saved place | PVR needs a finite list; these are the stations the listener already chose |
| Relationship to the Python add-on | Stand-alone: its own Radio Browser requests and direct stream addresses | It must work at Kodi start, before any Python service is up, and a binary add-on cannot sensibly depend on a relay inside another add-on |
| Where the code lives | Its own repository | Kodi binary add-ons are built and branched per Kodi version from their own repositories |
| Kodi versions | 22 (Piers) and 23 (main); not 21 | Keith's focus; both use the same PVR function signatures, so one source serves both |
| Platforms | macOS arm64 built and run; others unbuilt | Nothing in the source is platform-specific (HTTP and files go through Kodi) |

Approaches considered and not taken: favorites only, or favorites with a
"most-clicked" starter list (Keith chose place groups instead); playing through
the Python relay (kept as a possible later opt-in); a `pvr.radio/` directory in
this repository.

## How it works

- **Channels.** It reads `favorites.json` and `places.json` from the Python
  add-on's profile and never writes there. It looks under
  `addon_data/plugin.audio.radio/` first, the id the Python add-on gets in the
  open rename (pull request 15), then under `addon_data/plugin.audio.kodi_donor_radio/`,
  the id it has in this repository today. Those two files and their
  `schema_version: 1` shape are the whole contract between the add-ons:
  changing either file's name, location or fields breaks `pvr.radio`. A comment
  beside the stores in `radio_ui.py` points here, and
  `test_profile_files_keep_the_shape_pvr_radio_reads` in `tests/test_radio_ui.py`
  pins the fields `pvr.radio` reads.
- **Favorites** become a "Favorites" group in the listener's order. The files
  hold no stream or logo addresses, so names, logos and stream addresses come
  from one Radio Browser `stations/byuuid` request per 50 favorites.
- **Each saved place** becomes a group of up to 50 stations from Radio
  Browser's radius search (`geo_lat`, `geo_long`, and `geo_distance` in metres,
  the stored `radius_km` times 1000), most-clicked first. The Python add-on
  uses the same radius search for a place but adds its own filters (the
  place's country when one is stored, stations with coordinates only, and its
  own distance check and paging), so the two can show different stations for
  one place. Two places with the same
  name share one group holding both places' stations.
- **Adding and removing.** The listener uses the Python add-on's favorites and
  places as before. `pvr.radio` looks at the two files every 15 seconds and asks
  Kodi to refresh when either changed. With nothing saved, the Radio section is
  empty. The Python add-on also rewrites `favorites.json` with new content
  without the listener editing anything: each time a favorite starts playing
  (its last-played time), and when the Favorites list is first opened in a Kodi
  run if Radio Browser's details for a favorite, click count included, have
  changed; each such rewrite makes `pvr.radio` reload its channels from Radio
  Browser.
- **Playing.** Kodi gets the station's stream address and plays it itself.
- **Failures.** If a file is unreadable or Radio Browser does not answer, Kodi
  keeps the channels and groups it already has stored, and `pvr.radio` retries
  at growing intervals up to 5 minutes. Nothing is kept by `pvr.radio` itself,
  so on a first start with no network the Radio section is empty until a retry
  succeeds.
- **Radio Browser use.** Requests carry the User-Agent `pvr.radio/<version>`.
  Station details are fetched when Kodi starts, when a favorite or place
  changes, after 24 hours, and on each retry after a failure.

## Where it departs from this project's rules

"The spec" below is `donor-radio-spec.md`. These follow from the stand-alone
decision and are for Keith to accept or change, not settled policy:

- **Station URL safety.** The Python add-on resolves every station address and
  refuses non-public destinations before its relay connects (`url_policy.py`).
  Here Kodi opens the address, so `pvr.radio` can only check its text: it drops
  addresses that are not plain `http(s)`, that carry a `|` (which Kodi reads as
  request options such as method, body and headers), that hold credentials, or
  that name `localhost` or a loopback, private, link-local or multicast IP
  address. Every IPv6 literal and every numeric host not written as plain
  `a.b.c.d` (decimal, hex or octal spellings of an address) is dropped too. A host
  name that resolves to a private address, including one that changes its
  answer between lookups, or a redirect to one, is not caught.
- **Remote logos.** The spec has the Python add-on use bundled artwork and
  never keep remote image addresses. The task for `pvr.radio` asked for station
  logos, so Kodi fetches each station's logo from the address Radio Browser
  lists, under the same text check. The logo's host sees the listener's IP
  address, a logo redirect is followed without any check, and Kodi keeps the
  remote address and a cached copy of the image.
- **Click reports.** The spec has one Radio Browser click reported per
  deliberate play. `pvr.radio` reports none; adding it means one more request
  from the add-on each time a channel is tuned.
- **Raw stream address and no vote.** The spec never hands Kodi's skin the raw
  stream address and offers a vote action on each station. A PVR channel is
  the raw address, and there is no vote action.
- **One fixed Radio Browser host.** The spec finds a mirror at start and moves
  to the next on error. `pvr.radio` sends everything to the round-robin name
  `all.api.radio-browser.info` and retries later on error.
- **Broken favorites are listed.** The spec filters out stations flagged
  broken. Place searches do; a favorite is listed whatever its flag, because
  the listener chose it. A station with no usable stream address has no
  channel.
- **No local cache.** The spec keeps listings usable through a short outage
  from local caches. `pvr.radio` keeps nothing itself and relies on the
  channels Kodi has stored.
- **Play history.** The spec records each play in the Python add-on's history
  and in a favorite's last-played time. A station tuned from the Radio section
  updates neither, because `pvr.radio` never writes to the Python profile, so
  it does not count toward "Recently played" or "Most played" there.

## What a PVR channel cannot do here

A PVR client hands Kodi one stream address (plus a MIME type, an inputstream
add-on and a "realtime" flag), or raw bytes it reads itself. Kodi plays that as
a single item. Consequences:

- **No pre-roll.** The Python add-on plays an ad as a separate Kodi item before
  the station. A PVR channel has no "item before"; an ad would have to be
  spliced into the stream's own bytes, which is the unproven continuous-splice
  work (`continuous-splice-design.md`).
- **No relay features**: no relay reconnect, HLS rewriting or ICY marker
  diagnostics. Kodi's own player still showed the station's ICY title in the
  runs below.
- **No programme guide.**

## Evidence

2026-12-25, macOS arm64, isolated profiles under the USB sandbox profile from
`testing.md`, on Kodi 22.0 RC2 (`20261109-d686683a55`) and a Kodi 23.0 alpha1
build (`20261203-55ef87a325`). On both, the add-on loaded on first enable,
listed three seeded favorites and a 23-station "Seattle" place group with names
and logos, and played a channel with advancing player time. On Kodi 22 only:
adding or removing a favorite changed the channels 10 to 13 seconds later, and
starting with an unreadable favorites file kept the stored channels and groups
until the file was repaired. Not confirmed: audible output (Kodi was muted for
most runs), a start with no network, and any other platform. The build recipe,
the result table and a screenshot are in the `pvr.radio` README.
