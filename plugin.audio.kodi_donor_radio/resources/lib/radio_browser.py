# SPDX-License-Identifier: GPL-2.0-or-later
"""Bounded Radio Browser reads and deliberately non-retried click counting."""
import json
import random
import re
import socket
import threading
import time
from urllib.parse import quote, urlencode, urlsplit

from http_client import Cancelled, HttpClient, HttpError, USER_AGENT, bounded_lookup, read_bounded
from models import Station
from radio_ui import _number, bounded_text, coordinates, safe_favicon, station_identifier

_MIRROR_SUFFIX = '.api.radio-browser.info'
# Used only when reverse DNS names no mirror, so listings survive resolvers without PTR.
_FALLBACK_MIRRORS = ('de1' + _MIRROR_SUFFIX, 'de2' + _MIRROR_SUFFIX, 'nl1' + _MIRROR_SUFFIX,
                     'at1' + _MIRROR_SUFFIX)


def discover_mirrors(cancel=None, timeout=5):
    """Bound documented forward and reverse DNS with one discovery deadline."""
    cancel = cancel if cancel is not None else threading.Event()
    deadline = time.monotonic() + timeout
    return bounded_lookup(lambda: _lookup_mirrors(cancel, deadline), timeout, cancel)


def _lookup_mirrors(cancel, deadline):
    names = set()
    try:
        records = socket.getaddrinfo('all.api.radio-browser.info', 443, type=socket.SOCK_STREAM)
    except OSError:
        records = ()  # The fallback names may still resolve.
    for record in records:
        if cancel.is_set():
            raise Cancelled('Request cancelled')
        if time.monotonic() >= deadline:
            raise TimeoutError('Mirror discovery timed out')
        try:
            name = socket.gethostbyaddr(record[4][0])[0].rstrip('.').lower()
            if name.endswith(_MIRROR_SUFFIX):
                names.add('https://' + name)
        except OSError:
            continue
    mirrors = sorted(names or ('https://' + name for name in _FALLBACK_MIRRORS))
    random.shuffle(mirrors)
    return mirrors


class RadioBrowser:
    def __init__(self, client=None, mirror_lookup=None, cancel=None, connect_timeout=5):
        self.client = client or HttpClient()
        self.mirror_lookup = mirror_lookup
        self.cancel = cancel if cancel is not None else threading.Event()
        self.connect_timeout = connect_timeout
        self._mirrors = None
        self._preferred = None

    @property
    def mirror_urls(self):
        """Return a snapshot of mirrors discovered by this browser, if any."""
        return tuple(self._mirrors or ())

    def _servers(self):
        if self._mirrors is None:
            if self.mirror_lookup is None:
                mirrors = discover_mirrors(self.cancel, self.connect_timeout)
            else:
                mirrors = bounded_lookup(self.mirror_lookup, self.connect_timeout, self.cancel)
            discovered = list(dict.fromkeys(mirrors))
            # Cache only successful discovery. An empty DNS result can be a
            # transient outage, and must not poison this browser instance.
            if discovered:
                self._mirrors = discovered
        if not self._mirrors:
            raise HttpError('No Radio Browser mirrors available')
        return ([self._preferred] if self._preferred else []) + [m for m in self._mirrors if m != self._preferred]

    def _json(self, path, params=None, retry=True):
        query = '?' + urlencode(params) if params is not None else ''
        last_error = None
        for mirror in self._servers():
            if self.cancel.is_set():
                raise Cancelled('Request cancelled')
            try:
                with self.client.open(mirror.rstrip('/') + path + query,
                                      {'User-Agent': USER_AGENT}, self.cancel) as response:
                    if response.status != 200:
                        raise HttpError('Directory HTTP error')
                    result = json.loads(read_bounded(response).decode('utf-8'))
                self._preferred = mirror
                return result
            except Cancelled:
                raise
            except (OSError, ValueError) as error:
                last_error = error
                if not retry:
                    break
        raise last_error or HttpError('Directory request failed')

    @staticmethod
    def _page(offset, limit):
        if (type(offset) is not int or type(limit) is not int or
                not 0 <= offset <= 10000000 or not 1 <= limit <= 50):
            raise ValueError('Invalid directory page')
        return {'offset': offset, 'limit': limit}

    def search(self, name, country, tag, offset, limit=50):
        return self.search_page(name, country, tag, offset, limit)[0]

    def search_page(self, name, country, tag, offset, limit=50):
        params = {'name': name, 'country': country, 'tag': tag}
        if country:
            params['countryExact'] = 'true'
        if tag:
            params['tagExact'] = 'true'
        params.update(self._page(offset, limit))
        params.update(hidebroken='true', order='clickcount', reverse='true')
        rows = self._json('/json/stations/search', params)
        return self._stations(rows), len(rows) >= limit

    @staticmethod
    def _country_code(code, optional=False):
        if not isinstance(code, str) or not (optional and code == '' or re.fullmatch(r'[A-Z]{2}', code)):
            raise ValueError('Invalid country code')
        return code

    def search_country(self, code, offset, limit=50):
        return self.search_country_page(code, offset, limit)[0]

    def search_country_page(self, code, offset, limit=50):
        params = {'countrycode': self._country_code(code), 'hidebroken': 'true',
                  'order': 'clickcount', 'reverse': 'true'}
        params.update(self._page(offset, limit))
        rows = self._json('/json/stations/search', params)
        return self._stations(rows), len(rows) >= limit

    def geographic(self, code, offset, limit=50, near=None):
        """One directory page; retain the raw cursor on malformed rows.

        near=(latitude, longitude, radius_km) makes the directory filter by distance.
        """
        self._country_code(code, optional=True)
        params = {'has_geo_info': 'true', 'hidebroken': 'true',
                  'order': 'clickcount', 'reverse': 'true'}
        if code:
            params['countrycode'] = code
        if near is not None:
            latitude, longitude, radius_km = near
            params['geo_lat'], params['geo_long'] = coordinates(latitude, longitude)
            params['geo_distance'] = round(_number(radius_km, 0.001, 20040) * 1000)
        params.update(self._page(offset, limit))
        rows = self._json('/json/stations/search', params)
        stations = self._stations(rows)
        return stations[:limit], len(rows) >= limit

    def country_entries(self):
        rows = self._json('/json/countries', {'limit': 300})
        if not isinstance(rows, list):
            raise ValueError('Invalid country list')
        entries = []
        for row in rows[:300]:
            if not isinstance(row, dict):
                continue
            code = row.get('iso_3166_1')
            try:
                self._country_code(code)
            except ValueError:
                continue
            name = bounded_text(row.get('name'), 256)
            if name.strip():
                entries.append((name, code))
        return entries

    @staticmethod
    def _stations(rows):
        if not isinstance(rows, list):
            raise ValueError('Invalid station list')
        stations = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            uuid, title = row.get('stationuuid'), row.get('name')
            url = row.get('url_resolved') or row.get('url')
            codec, hls = row.get('codec', ''), row.get('hls', 0)
            if (not all(isinstance(value, str) and value for value in (uuid, title, url))
                    or not isinstance(codec, str) or hls not in (0, 1, False, True)):
                continue
            try:
                if urlsplit(url).scheme not in ('http', 'https') or not urlsplit(url).hostname:
                    continue
            except ValueError:
                continue
            try:
                station_identifier(uuid)
            except ValueError:
                continue
            latitude, longitude = row.get('geo_lat'), row.get('geo_long')
            try:
                coordinates(latitude, longitude)
            except ValueError:
                latitude = longitude = None
            metadata = {name: bounded_text(row.get(source), limit) for name, source, limit in (
                ('country', 'country', 256), ('country_code', 'countrycode', 8),
                ('state', 'state', 256), ('city', 'city', 256), ('language', 'language', 256),
                ('tags', 'tags', 1024))}
            code = metadata['country_code'].strip().upper()
            metadata['country_code'] = code if len(code) == 2 and code.isascii() and code.isalpha() else ''
            title = bounded_text(title, 512)
            if not title.strip():
                continue
            for name, source, maximum in (('bitrate', 'bitrate', 100000),
                                          ('click_count', 'clickcount', 2147483647),
                                          ('votes', 'votes', 2147483647)):
                value = row.get(source, 0)
                metadata[name] = value if type(value) is int and 0 <= value <= maximum else 0
            stations.append(Station(uuid, bounded_text(title, 512), url,
                                    bounded_text(codec, 64), bool(hls),
                                    favicon=safe_favicon(row.get('favicon', '')),
                                    latitude=latitude, longitude=longitude, **metadata))
        return stations

    def by_uuid(self, station_uuid):
        station_identifier(station_uuid)
        stations = self._stations(self._json('/json/stations/byuuid', {'uuids': station_uuid}))
        for station in stations:
            if station.uuid == station_uuid:
                return station
        raise ValueError('Station not found')

    def by_uuids(self, station_uuids):
        """Resolve one bounded batch; directory order and unrelated rows are ignored."""
        if not isinstance(station_uuids, (list, tuple)) or not 1 <= len(station_uuids) <= 50:
            raise ValueError('Invalid station batch')
        for station_uuid in station_uuids:
            station_identifier(station_uuid)
        stations = self._stations(self._json('/json/stations/byuuid',
                                            {'uuids': ','.join(station_uuids)}))
        by_id = {station.uuid: station for station in stations}
        return [by_id[station_uuid] for station_uuid in station_uuids if station_uuid in by_id]

    def _names(self, path, params, with_more=False):
        rows = self._json(path, params)
        if not isinstance(rows, list):
            raise ValueError('Invalid directory list')
        names = [row['name'] for row in rows if isinstance(row, dict) and isinstance(row.get('name'), str)]
        return (names, len(rows) >= params.get('limit', len(rows))) if with_more else names

    def countries(self):
        return self._names('/json/countries', {'limit': 300})

    def _tag_page(self, offset, limit):
        return dict(self._page(offset, limit), order='stationcount', reverse='true')

    def tags(self, offset, limit=50):
        return self._names('/json/tags', self._tag_page(offset, limit))

    def tags_page(self, offset, limit=50):
        return self._names('/json/tags', self._tag_page(offset, limit), with_more=True)

    def click(self, uuid):
        """One invocation per user selection; uncertain delivery is never retried."""
        try:
            self._json('/json/url/' + quote(uuid, safe=''), retry=False)
        except (OSError, ValueError):
            pass  # Click counting cannot prevent listening.

    def vote(self, station_uuid):
        """Submit one deliberate vote; never retry an uncertain public mutation."""
        station_identifier(station_uuid)
        result = self._json('/json/vote/' + quote(station_uuid, safe=''), retry=False)
        if not isinstance(result, dict) or type(result.get('ok')) is not bool:
            raise ValueError('Invalid vote response')
        return result['ok']
