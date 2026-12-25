# SPDX-License-Identifier: GPL-2.0-or-later
"""Narrow Kodi boundary fakes; relay/session behavior stays real where possible."""
import importlib
import json
import os
from pathlib import Path
import re
import sys
import threading
import time
from types import SimpleNamespace
from urllib.parse import urlencode, urlsplit, parse_qs
import xml.etree.ElementTree as ET

import pytest

from control import ControlClient, ServiceDescriptor
from models import Station
from relay import RelayServer
from sessions import SessionManager

ADDON = Path(__file__).resolve().parents[1] / 'plugin.audio.kodi_donor_radio'
STATION = Station('station-1', 'Station One', 'https://radio.example/live', 'MP3', False)


def station_payload(station):
    return json.dumps({key: getattr(station, key)
                       for key in ('uuid', 'name', 'url', 'codec', 'hls')})


def route(runtime, **params):
    runtime.run_plugin(['plugin://plugin.audio.kodi_donor_radio', '7', '?' + urlencode(params)])


def install_map_window(monkeypatch):
    opened = []
    class MapWindow:
        def __init__(self, *native, **kwargs):
            self.native, self.kwargs = native, kwargs
            opened.append(self)
        def doModal(self): self.modal = True
        def cleanup(self): pass
    monkeypatch.setitem(sys.modules, 'kodi_radio_map', SimpleNamespace(RadioMapWindow=MapWindow))
    return opened


class Directory:
    def __init__(self, cancel=None): self.cancel=cancel; self.searches=[]; self.clicks=[]; self.lookups=[]; self.votes=[]; self.vote_result=True
    def search(self, name, country, tag, offset, limit=50):
        self.searches.append((name,country,tag,offset,limit)); return [STATION] * 50
    def search_page(self, name, country, tag, offset, limit=50):
        stations = self.search(name, country, tag, offset, limit)
        return stations, len(stations) == limit
    def countries(self): return ['Canada', 'France']
    def tags(self, offset, limit=50): self.tag_page=(offset,limit); return ['jazz'] * 50
    def tags_page(self, offset, limit=50):
        names = self.tags(offset, limit)
        return names, len(names) >= limit
    def click(self, uuid): self.clicks.append(uuid)
    def vote(self, uuid): self.votes.append(uuid); return self.vote_result
    def by_uuid(self, uuid): self.lookups.append(uuid); return STATION
    def country_entries(self): return [('Canada', 'CA'), ('France', 'FR')]
    def search_country(self, code, offset, limit=50):
        self.country_page=(code,offset,limit); return [STATION] * 50
    def search_country_page(self, code, offset, limit=50):
        stations = self.search_country(code, offset, limit)
        return stations, len(stations) == limit
    def geographic(self, code, offset, limit=50, near=None): return [], False


def directory(monkeypatch, runtime):
    result=Directory(); monkeypatch.setattr(runtime,'RadioBrowser',lambda cancel=None: result); return result


def test_home_hides_test_streams_and_uses_localized_labels(kodi):
    runtime,state,_=kodi
    route(runtime)
    assert [item.label for _,item,_ in state.items] == ['localized-30111','localized-30003','localized-30002','localized-30001','localized-30112','localized-30004','localized-30050']
    assert all('tests' not in url for url,_,_ in state.items)
    assert state.ended == [{'succeeded': True, 'cacheToDisc': False}]


def test_home_recovers_when_saved_places_are_unreadable(kodi, monkeypatch):
    runtime, state, profile = kodi
    state.settings['guided_setup'] = True
    (profile / 'places.json').write_text('{invalid')
    route(runtime)
    assert [entry.label for _, entry, _ in state.items] == [
        'localized-30165', 'localized-30111', 'localized-30003', 'localized-30002',
        'localized-30001', 'localized-30112', 'localized-30004', 'localized-30050']
    assert state.ended == [{'succeeded': True, 'cacheToDisc': False}]


def test_station_listing_recovers_when_favorites_are_unreadable(kodi, monkeypatch):
    runtime, state, profile = kodi
    (profile / 'favorites.json').write_text('{invalid')
    browser = directory(monkeypatch, runtime)
    browser.search = lambda *args, **kwargs: [STATION]
    route(runtime, mode='search', name='jazz')
    assert state.items[0][1].label == STATION.name
    assert ('localized-30121', 'RunPlugin(plugin://plugin.audio.kodi_donor_radio?mode=favorite_add&uuid=station-1)') in state.items[0][1].context
    assert state.ended == [{'succeeded': True, 'cacheToDisc': False}]


def test_map_launch_recovers_when_saved_profile_files_are_unreadable(kodi, monkeypatch):
    runtime, _, profile = kodi
    (profile / 'places.json').write_text('{invalid')
    (profile / 'favorites.json').write_text('{invalid')
    browser = directory(monkeypatch, runtime)
    browser.by_uuid = lambda *_args: (_ for _ in ()).throw(OSError('offline'))
    browser.geographic = lambda *args, **kwargs: ([], False)
    opened = install_map_window(monkeypatch)
    route(runtime, mode='map', uuid=STATION.uuid)
    assert opened and opened[-1].kwargs['stations'] == []
    assert opened[-1].kwargs['status_message'] == 'localized-30164'


def test_station_info_falls_back_to_directory_when_favorites_are_unreadable(kodi, monkeypatch):
    runtime, state, profile = kodi
    (profile / 'favorites.json').write_text('{invalid')
    directory(monkeypatch, runtime)
    route(runtime, mode='station_info', uuid=STATION.uuid)
    assert state.messages[-1].startswith(STATION.name)


def test_settings_action_does_not_replace_home_listing_with_empty_folder(kodi):
    runtime, state, _ = kodi
    route(runtime, action='settings')
    assert state.settings_opened
    assert state.ended == [{'succeeded': False, 'cacheToDisc': False}]


def test_controlled_ad_sources_appear_in_test_menu(kodi):
    runtime, state, _ = kodi
    state.settings.update({'test_mode': True, 'test_origin': 'http://127.0.0.1:58416'})
    route(runtime, action='tests')
    stations = [runtime._fixture_station(parse_qs(urlsplit(url).query)['id'][0])
                for url, _, _ in state.items]
    paths = {urlsplit(station.url).path for station in stations}
    assert {'/source/normal/index.m3u8', '/source/mutation/index.m3u8',
            '/source/expired-window/index.m3u8', '/source/finite/index.m3u8',
            '/source/stall/index.m3u8'} <= paths
    assert all(station.hls and station.codec == 'AAC' for station in stations
               if '/source/' in station.url)
    translations = (ADDON / 'resources/language/resource.language.en_gb/strings.po').read_text()
    import re
    ids = re.findall(r'^msgctxt "#(\d+)"$', translations, re.MULTILINE)
    assert len(ids) == len(set(ids))


def test_icy_marker_scenarios_are_selectable_with_localized_labels_and_exact_origin(kodi):
    runtime, state, _ = kodi
    state.settings.update({'test_mode': True, 'test_origin': 'http://127.0.0.1:58416'})
    route(runtime, action='tests')
    expected = {
        'explicit': 30061, 'tildeats': 30062, 'wrapped': 30063,
        'return-to-track': 30064, 'paired-marker': 30065,
        'punctuation': 30066, 'unresolved': 30067,
    }
    stations = []
    for url, item, _ in state.items:
        params = parse_qs(urlsplit(url).query)
        station = runtime._fixture_station(params['id'][0])
        if '/icy/' in station.url:
            stations.append((item.label, json.loads(station_payload(station))))
    assert [(label, urlsplit(station['url']).path.rsplit('/', 1)[-1])
            for label, station in stations] == [
        ('localized-%d' % label, scenario + '.mp3')
        for scenario, label in expected.items()]
    assert all(urlsplit(station['url']).scheme == 'http'
               and urlsplit(station['url']).netloc == '127.0.0.1:58416'
               and station['codec'] == 'MP3' and station['hls'] is False
               and station['uuid'].startswith('fixture-')
               for _, station in stations)
    translations = (ADDON / 'resources/language/resource.language.en_gb/strings.po').read_text()
    ids = {int(value) for value in re.findall(r'^msgctxt "#(\d+)"$', translations, re.MULTILINE)}
    assert set(expected.values()) <= ids
    state.items.clear()
    state.settings['test_origin'] = 'http://127.0.0.2:58416'
    route(runtime, action='tests')
    assert not any(parse_qs(urlsplit(url).query).get('mode') == ['play_fixture']
                   for url, _, _ in state.items)


@pytest.mark.parametrize('params,expected', [
    ({'action':'search','name':'jazz'},('jazz','','',0,50)),
    ({'action':'stations','country':'France','offset':'50'},('','France','',50,50)),
    ({'action':'stations','tag':'jazz','offset':'100'},('','','jazz',100,50)),
])
def test_station_navigation_keeps_filters_and_pages(kodi,monkeypatch,params,expected):
    runtime,state,_=kodi; browser=directory(monkeypatch,runtime)
    route(runtime,**params)
    assert browser.searches == [expected]
    assert len(state.items)==51
    next_params=parse_qs(urlsplit(state.items[-1][0]).query)
    assert next_params['offset'] == [str(expected[3]+50)]
    assert state.items[0][1].props['IsPlayable']=='true'
    assert state.items[-1][1].label=='localized-30005'


def test_country_and_tag_navigation(kodi,monkeypatch):
    runtime,state,_=kodi; browser=directory(monkeypatch,runtime)
    route(runtime,action='countries')
    assert [item.label for _,item,_ in state.items]==['Canada','France']
    state.items.clear(); route(runtime,action='tags',offset=50)
    assert browser.tag_page==(50,50)
    assert parse_qs(urlsplit(state.items[-1][0]).query)['offset']==['100']


def test_tag_page_skips_invalid_remote_tag_and_keeps_other_tags(kodi, monkeypatch):
    runtime, state, _ = kodi
    browser = directory(monkeypatch, runtime)
    browser.tags = lambda *args: ['jazz', 'x' * 257, 'bad\x01tag', 'news']
    browser.tags_page = lambda offset, limit: (browser.tags(offset, limit), False)
    route(runtime, mode='tags')
    assert [entry.label for _, entry, _ in state.items] == ['jazz', 'news']


def test_tag_pagination_uses_upstream_page_continuation(kodi, monkeypatch):
    runtime, state, _ = kodi
    browser = directory(monkeypatch, runtime)
    browser.tags_page = lambda offset, limit: (['tag-%02d' % i for i in range(49)], True)
    route(runtime, mode='tags')
    assert len(state.items) == 50
    assert state.items[-1][1].label == 'localized-30005'
    assert parse_qs(urlsplit(state.items[-1][0]).query)['offset'] == ['50']


def test_place_continuation_does_not_show_empty_warning_with_results(kodi, monkeypatch):
    from radio_ui import PlaceStore
    runtime, state, profile = kodi
    browser = directory(monkeypatch, runtime)
    place = PlaceStore(profile).save('Home', 0, 0, 25)
    station = Station('nearby', 'Nearby', 'https://x.example/live', '', False,
                      latitude=0, longitude=0)
    browser.geographic = lambda code, offset, limit, near=None: ([station], True)
    route(runtime, mode='place', id=place.place_id)
    assert len(state.items) == 2
    assert 'localized-30116' not in state.messages


def test_map_preview_reuses_discovered_directory_mirrors(kodi, monkeypatch):
    runtime, _, profile = kodi
    mirrors = ['https://nl1.api.radio-browser.info']
    browser_instances = []

    class Browser:
        def __init__(self, cancel=None, mirror_lookup=None):
            self.cancel, self.mirror_lookup = cancel, mirror_lookup
            self._mirrors = list(mirrors)
            browser_instances.append(self)
        @property
        def mirror_urls(self): return tuple(self._mirrors)
        def by_uuid(self, uuid): return STATION
        def geographic(self, code, offset, limit, near=None): return [STATION], False

    monkeypatch.setattr(runtime, 'RadioBrowser', Browser)
    descriptor = ServiceDescriptor(32123, 'a' * 48, 'b' * 64)
    runtime.publish_descriptor(profile, descriptor)
    class Client:
        def __init__(self, descriptor, timeout=10): pass
        def create_preview(self, station):
            return {'id': 'c' * 48,
                    'playback_url': 'http://127.0.0.1:32123/media/' + 'c' * 48 + '/' + 'd' * 48,
                    'mime_type': 'audio/aac'}
    monkeypatch.setattr(runtime, 'ControlClient', Client)
    opened = install_map_window(monkeypatch)
    route(runtime, mode='map', uuid=STATION.uuid)
    result = opened[-1].kwargs['preview_start'](STATION.uuid, threading.Event())
    assert result['session_id'] == 'c' * 48
    assert len(browser_instances) == 3
    assert browser_instances[-1].mirror_lookup() == mirrors


def test_root_and_station_context_open_same_shared_map_without_clicks(kodi, monkeypatch):
    runtime, state, profile = kodi
    browser = directory(monkeypatch, runtime)
    browser.geographic = lambda code, offset, limit, near=None: ([STATION], False)
    opened = install_map_window(monkeypatch)
    route(runtime, mode='map')
    assert opened[-1].kwargs['selected_uuid'] == '' and opened[-1].modal
    source = 'plugin://plugin.audio.kodi_donor_radio?mode=tag&tag=jazz'
    route(runtime, mode='map', uuid=STATION.uuid, origin=source)
    assert opened[-1].kwargs['selected_uuid'] == STATION.uuid and opened[-1].modal
    assert opened[-1].kwargs['stations'] == [runtime.StationSummary.from_station(STATION)]
    assert opened[-1].kwargs['origin_route'] == source
    assert opened[-1].kwargs['playback_arbiter'].lock_path == profile / 'playback-start.lock'
    assert opened[-1].kwargs['profile_path'] == profile
    assert opened[-1].kwargs['geometry_path'] == ADDON / 'resources/map/natural_earth_110m_land.json'
    assert opened[-1].native[0] == 'map.xml'
    assert opened[-1].native[1] == opened[-1].kwargs['addon_path']
    assert opened[-1].native[2:] == ('Default', '1080i', False)
    assert browser.clicks == []


def test_successful_empty_map_has_no_network_error(kodi, monkeypatch):
    runtime, _, _ = kodi
    directory(monkeypatch, runtime)
    opened = install_map_window(monkeypatch)
    route(runtime, mode='map')
    assert opened[-1].kwargs['stations'] == []
    assert opened[-1].kwargs['status_message'] == ''


@pytest.mark.parametrize('with_selected', [False, True])
def test_map_discovery_failure_has_distinct_error_and_retains_selected(kodi, monkeypatch, with_selected):
    from dataclasses import replace
    runtime, _, _ = kodi
    browser = directory(monkeypatch, runtime)
    selected = replace(STATION, latitude=0, longitude=0)
    browser.by_uuid = lambda uuid: selected
    def failed(*args): raise OSError('offline')
    browser.geographic = failed
    opened = install_map_window(monkeypatch)
    route(runtime, mode='map', **({'uuid': STATION.uuid} if with_selected else {}))
    assert opened[-1].kwargs['status_message'] == 'localized-30163'
    assert opened[-1].kwargs['stations'] == ([selected] if with_selected else [])


def test_map_selected_lookup_failure_keeps_successful_discovery_and_reports_lookup_error(kodi, monkeypatch):
    runtime, _, _ = kodi
    browser = directory(monkeypatch, runtime)
    def failed(uuid): raise OSError('lookup unavailable')
    browser.by_uuid = failed
    browser.geographic = lambda *args, **kwargs: ([STATION], False)
    opened = install_map_window(monkeypatch)
    route(runtime, mode='map', uuid=STATION.uuid)
    assert opened[-1].kwargs['status_message'] == 'localized-30164'
    assert opened[-1].kwargs['stations'] == [runtime.StationSummary.from_station(STATION)]


@pytest.mark.parametrize('discovery_fails', [False, True])
def test_map_lookup_failure_preserves_cached_selected_display_record(kodi, monkeypatch, discovery_fails):
    from dataclasses import replace
    from radio_ui import FavoriteStore, StationSummary
    runtime, _, profile = kodi
    cached = StationSummary.from_station(replace(STATION, latitude=12, longitude=34))
    FavoriteStore(profile).add(cached)
    browser = directory(monkeypatch, runtime)
    def failed(*args): raise OSError('offline')
    browser.by_uuid = failed
    if discovery_fails:
        browser.geographic = failed
    opened = install_map_window(monkeypatch)
    route(runtime, mode='map', uuid=STATION.uuid)
    assert opened[-1].kwargs['stations'] == [cached]
    assert opened[-1].kwargs['status_message'] == (
        'localized-30164 · localized-30163' if discovery_fails else 'localized-30164')
    assert opened[-1].kwargs['view'].north == 13.5


@pytest.mark.parametrize('modal_raises', [False, True])
def test_map_modal_exit_releases_real_preview_without_reclosing_native_window(kodi, monkeypatch, modal_raises):
    from test_kodi_radio_map import load_window, WindowXML
    runtime, state, profile = kodi
    browser = directory(monkeypatch, runtime)
    browser.mirror_urls = ()
    monkeypatch.setattr(runtime, 'RadioBrowser', lambda cancel=None, mirror_lookup=None: browser)
    module = load_window(monkeypatch)
    descriptor = ServiceDescriptor(32123, 'a' * 48, 'b' * 64)
    runtime.publish_descriptor(profile, descriptor)
    events, windows, controllers = [], [], []
    player_state = {'url': '', 'playing': False}
    player = SimpleNamespace(
        isPlaying=lambda: player_state['playing'], getPlayingFile=lambda: player_state['url'],
        play=lambda url, item, windowed=False: player_state.update(url=url, playing=True),
        stop=lambda: (events.append('stop-player'), player_state.update(url='', playing=False)))
    state.settings['preview_on_browse'] = True
    monkeypatch.setattr(module.xbmc, 'Player', lambda: player)
    class Client:
        def __init__(self, descriptor, timeout=10): pass
        def create_preview(self, station):
            return {'id': 'c' * 48, 'playback_url': 'http://127.0.0.1:32123/media/' +
                    'c' * 48 + '/' + 'd' * 48, 'mime_type': 'audio/aac'}
        def stop(self, session): events.append(('stop-session', session))
    monkeypatch.setattr(runtime, 'ControlClient', Client)
    def modal(self):
        windows.append(self)
        # Run only the thread boundary inline; resolution, player ownership,
        # session registration and cleanup remain the real implementation.
        self._thread_factory = lambda target, daemon=True: SimpleNamespace(start=target)
        self.onInit()
        controller = self._preview
        controllers.append(controller)
        controller._resolve(0, STATION.uuid, threading.Event())
        assert player_state['playing']
        if modal_raises:
            raise RuntimeError('native modal aborted')
        # Native close/dismiss returns without calling RadioMapWindow.close.
    monkeypatch.setattr(WindowXML, 'doModal', modal)
    if modal_raises:
        with pytest.raises(RuntimeError, match='native modal aborted'):
            runtime._open_map({}, runtime.xbmc.Monitor(), threading.Event(),
                              'plugin://plugin.audio.kodi_donor_radio')
    else:
        runtime._open_map({}, runtime.xbmc.Monitor(), threading.Event(),
                          'plugin://plugin.audio.kodi_donor_radio')
    assert not player_state['playing']
    assert events == ['stop-player', ('stop-session', 'c' * 48)]
    assert windows[0]._preview is None and controllers[0]._closed
    assert not windows[0].closed, 'cleanup after doModal must not invoke native close'
    windows[0].cleanup()
    assert events == ['stop-player', ('stop-session', 'c' * 48)]


def test_map_scan_is_bounded_and_keeps_a_selected_station(kodi):
    runtime, _, _ = kodi
    requests = []
    class Browser:
        def geographic(self, code, offset, limit, near=None):
            requests.append((code, offset, limit))
            return [STATION] * limit, True
    result = runtime._map_stations(Browser(), 'CA', None, threading.Event())
    assert len(result) == 200
    assert requests == [('CA', 0, 50), ('CA', 50, 50), ('CA', 100, 50), ('CA', 150, 50)]
    selected = Station('selected', 'Selected', 'https://radio.example/live', 'MP3', False)
    result = runtime._map_stations(type('Browser', (), {'geographic': lambda *args, **kwargs: ([], False)})(),
                                   '', selected, threading.Event())
    assert result == [selected]


def test_map_scan_reserves_one_of_200_slots_for_absent_context_station(kodi):
    runtime, _, _ = kodi
    class Browser:
        def geographic(self, code, offset, limit, near=None):
            page = [Station('scan-%03d' % index, 'Scanned %03d' % index,
                            'https://radio.example/live', 'MP3', False)
                    for index in range(offset, offset + limit)]
            return page, True

    selected = Station('context-selected', 'Context selected',
                       'https://radio.example/selected', 'MP3', False)
    result = runtime._map_stations(Browser(), 'CA', selected, threading.Event())
    assert len(result) == 200
    assert result[0] is selected
    assert selected in result
    assert result[-1].uuid == 'scan-198'
    assert all(station.uuid != 'scan-199' for station in result)


def test_map_view_centers_station_and_handles_antimeridian(kodi):
    runtime, _, _ = kodi
    from radio_map import project
    station = Station('geo', 'Geo station', 'https://radio.example/live', 'MP3', False,
                      latitude=0, longitude=179.8)
    view = runtime._map_view(station=station)
    assert view.west > view.east
    assert project(0, 179.8, view) == (500, 325)


def test_map_view_requires_both_coordinates_and_falls_back_to_place(kodi):
    from types import SimpleNamespace
    runtime, _, _ = kodi
    partial_station = SimpleNamespace(latitude=12, longitude=None)
    place = SimpleNamespace(latitude=10, longitude=20, radius_km=50)
    view = runtime._map_view(place=place, station=partial_station)
    assert view.west < 20 < view.east
    assert view.south < 10 < view.north
    world = runtime._map_view(station=partial_station)
    assert (world.north, world.south, world.west, world.east) == (90, -90, -180, 180)


def test_cancelled_search_does_not_fetch(kodi,monkeypatch):
    runtime,state,_=kodi; browser=directory(monkeypatch,runtime); state.input=''
    route(runtime,action='search')
    assert browser.searches==[] and state.items==[]


@pytest.mark.parametrize('click_failure', [False, True])
def test_playback_resolves_only_service_url_reports_click_once(kodi,monkeypatch,click_failure):
    runtime,state,profile=kodi; browser=directory(monkeypatch,runtime)
    descriptor=ServiceDescriptor(32123,'a'*48,'b'*64); runtime.publish_descriptor(profile,descriptor)
    created=[]; stopped=[]; click_states=[]
    def click(uuid):
        browser.clicks.append(uuid)
        click_states.append(list(state.resolved))
        if click_failure:
            raise OSError('Directory unavailable')
    browser.click=click
    class Client:
        def __init__(self,descriptor,timeout=10): self.descriptor=descriptor
        def health(self): return {'status':'ok','instance_id':'a'*48}
        def stop(self,session_id): stopped.append(session_id)
        def create(self,station): created.append(station); return {'id':'c'*48,'playback_url':'http://127.0.0.1:32123/media/'+'c'*48+'/'+'d'*48,'mime_type':'audio/aac'}
    monkeypatch.setattr(runtime,'ControlClient',Client)
    route(runtime,action='play',uuid=STATION.uuid)
    assert created==[STATION] and browser.clicks==['station-1']
    assert len(state.resolved)==1 and state.resolved[0][0]
    assert click_states == [state.resolved]
    from radio_ui import HistoryStore
    assert HistoryStore(profile).list()[0].play_count == 1
    assert stopped == []
    assert 'localized-30011' not in state.messages
    assert state.resolved[0][1].path=='http://127.0.0.1:32123/media/'+'c'*48+'/'+'d'*48
    # Directory codec/HLS fields are hints; the relay's response is authoritative.
    assert state.resolved[0][1].mime == 'audio/aac'
    # Kodi's redirect lookup opens a GET before the decoder, consuming the relay.
    assert state.resolved[0][1].lookup is False


@pytest.mark.parametrize('failure', ['missing','invalid','upstream','malformed'])
def test_unavailable_service_localized_failure_no_direct_fallback(kodi,monkeypatch,failure):
    runtime,state,profile=kodi; directory(monkeypatch,runtime)
    monkeypatch.setattr(runtime,'STARTUP_TIMEOUT',.003)
    if failure!='missing':
        runtime.publish_descriptor(profile,ServiceDescriptor(32123,'a'*48,'b'*64))
        class Client:
            def __init__(self,descriptor,timeout=10): self.descriptor=descriptor
            def health(self): return {'status':'ok','instance_id':'a'*48}
            def create(self,station):
                if failure=='upstream': raise OSError('secret upstream url')
                if failure=='malformed': return None
                return {'id':'c'*48,'playback_url':STATION.url}
            def stop(self,session_id): pass
        monkeypatch.setattr(runtime,'ControlClient',Client)
    route(runtime,action='play',uuid=STATION.uuid)
    assert state.resolved and not state.resolved[0][0] and not state.resolved[0][1].path
    assert state.messages[-1] in ('localized-30010','localized-30011')
    assert not state.logs


def test_directory_error_offers_localized_retry(kodi,monkeypatch):
    runtime,state,_=kodi; browser=directory(monkeypatch,runtime)
    browser.country_entries=lambda: (_ for _ in ()).throw(OSError('sensitive'))
    route(runtime,action='countries')
    assert state.messages[-1]=='localized-30012'
    assert state.items[-1][1].label=='localized-30006'
    assert 'mode=countries' in state.items[-1][0]
    assert state.ended == [{'succeeded': True, 'cacheToDisc': False}]


def test_startup_wait_is_abortable(kodi,monkeypatch):
    runtime,state,_=kodi; directory(monkeypatch,runtime); state.abort=True
    before=time.monotonic(); route(runtime,action='play',uuid=STATION.uuid)
    assert time.monotonic()-before < .1
    assert not state.resolved[0][0]


def test_cancelled_create_stops_late_session(kodi,monkeypatch):
    runtime,state,profile=kodi; browser=directory(monkeypatch,runtime)
    runtime.publish_descriptor(profile,ServiceDescriptor(32123,'a'*48,'b'*64))
    released=threading.Event(); stopped=threading.Event(); entered=threading.Event()
    class Client:
        def __init__(self,descriptor,timeout=10): self.descriptor=descriptor
        def health(self): return {'status':'ok','instance_id':'a'*48}
        def create(self,station):
            entered.set()
            released.wait(1)
            return {'id':'c'*48,'playback_url':'http://127.0.0.1:32123/media/'+'c'*48+'/'+'d'*48,'mime_type':'audio/aac'}
        def stop(self,session_id): assert session_id=='c'*48; stopped.set()
    monkeypatch.setattr(runtime,'ControlClient',Client)
    state.action=lambda monitor: setattr(state,'cancel',True) if entered.is_set() else None
    route(runtime,action='play',uuid=STATION.uuid)
    released.set()
    assert stopped.wait(1) and not state.resolved[0][0] and browser.clicks==[]


def test_descriptor_atomic_private_and_old_service_cannot_remove_new(kodi):
    runtime,_,profile=kodi
    old=ServiceDescriptor(32123,'a'*48,'b'*64); new=ServiceDescriptor(32124,'c'*48,'d'*64)
    runtime.publish_descriptor(profile,old)
    assert runtime.read_descriptor(profile)==old
    if os.name!='nt':
        assert profile.stat().st_mode & 0o777==0o700
        assert (profile/'service.json').stat().st_mode & 0o777==0o600
    runtime.publish_descriptor(profile,new)
    runtime.remove_descriptor(profile,old)
    assert runtime.read_descriptor(profile)==new
    runtime.remove_descriptor(profile,new)
    assert not (profile/'service.json').exists()


@pytest.mark.parametrize('value',[{'port':True,'instance_id':'a'*48,'control_token':'b'*64},
    {'port':32123,'instance_id':'oops','control_token':'b'*64},
    {'port':32123,'instance_id':'a'*48,'control_token':'b'*64,'url':'http://evil'}])
def test_descriptor_rejects_malformed_records(kodi,value):
    runtime,_,profile=kodi; (profile/'service.json').write_text(json.dumps(value))
    with pytest.raises((ValueError,OSError)): runtime.read_descriptor(profile)


def test_test_origin_is_exact_loopback_and_off_by_default(kodi):
    runtime,state,_=kodi
    assert not runtime.runtime_policy().test_origins
    state.settings.update(test_mode=True,test_origin='http://127.0.0.1:8765')
    policy=runtime.runtime_policy()
    assert policy.resolve('http://127.0.0.1:8765/icy.mp3').port==8765
    for url in ('http://127.0.0.1:8766/icy.mp3','http://127.0.0.2:8765/x'):
        with pytest.raises(ValueError): policy.resolve(url)
    for origin in ('http://localhost:8765','https://127.0.0.1:8765','http://127.0.0.1:8765/path','http://192.168.1.1:8765'):
        state.settings['test_origin']=origin
        with pytest.raises(ValueError): runtime.runtime_policy()


def test_test_navigation_opt_in_localized_and_disabled_route_rejected(kodi):
    runtime,state,_=kodi
    route(runtime,action='tests'); assert not state.items
    state.settings.update(test_mode=True,test_origin='http://127.0.0.1:8765')
    route(runtime,action='tests')
    assert len(state.items)==25
    assert all(item.label.startswith('localized-') for _,item,_ in state.items)
    station=json.loads(station_payload(runtime._fixture_station(parse_qs(urlsplit(state.items[0][0]).query)['id'][0])))
    assert station['url']=='http://127.0.0.1:8765/continuous.mp3'
    paths=[runtime._fixture_station(parse_qs(urlsplit(url).query)['id'][0]).url for url,_,_ in state.items]
    assert paths[5]=='http://127.0.0.1:8765/hls/missing-end/index.m3u8'
    assert 'http://127.0.0.1:8765/source/extended/index.m3u8' in paths
    assert 'http://127.0.0.1:8765/source/late-break/index.m3u8' in paths
    assert 'http://127.0.0.1:8765/source/recovery/index.m3u8' in paths
    assert paths[-2:]==['http://127.0.0.1:8765/splice/source.mp3','http://127.0.0.1:8765/splice/source.aac']


@pytest.mark.parametrize('callback',['onPlayBackStopped','onPlayBackEnded','onPlayBackError'])
def test_player_callbacks_release_owned_stream_not_new_session(kodi,callback):
    runtime,state,_=kodi
    manager=SimpleNamespace(stop=lambda value: stopped.append(value))
    stopped=[]; player=runtime.RelayPlayer(manager,32123)
    player.file='http://127.0.0.1:32123/media/'+'a'*48+'/'+'b'*48
    player.playing=True; player.onAVStarted()
    player.playing=False; getattr(player,callback)()
    assert stopped==['a'*48]
    getattr(player,callback)(); assert stopped==['a'*48]
    player.file=STATION.url; player.playing=True; player.onAVStarted()
    player.playing=False; getattr(player,callback)(); assert stopped==['a'*48]


def test_service_monitor_shutdown_removes_descriptor_and_expires(kodi,monkeypatch):
    runtime,state,profile=kodi
    seen=[]
    state.action=lambda monitor: (seen.append(runtime.read_descriptor(profile)),setattr(state,'abort',True))
    runtime.run_service()
    assert len(seen)==1 and seen[0].port>0
    assert not (profile/'service.json').exists() and not state.logs
    with pytest.raises(OSError): ControlClient(seen[0],timeout=.1).health()


def test_service_settings_restart_invalidates_stale_token(kodi,monkeypatch):
    runtime,state,profile=kodi; descriptors=[]
    def action(monitor):
        descriptors.append(runtime.read_descriptor(profile))
        if len(descriptors)==1:
            state.settings['diagnostics']=True; monitor.onSettingsChanged()
        else: state.abort=True
    state.action=action; runtime.run_service()
    assert len(descriptors)==2 and descriptors[0]!=descriptors[1]
    assert not (profile/'service.json').exists()


@pytest.mark.parametrize('failure', ['http', 'json'])
def test_control_client_normalizes_http_protocol_and_json_failures(monkeypatch, failure):
    import control

    closed = []
    class Response:
        status = 200
        def read(self, _size): return b'{broken' if failure == 'json' else b'{}'
    class Connection:
        def request(self, *_args, **_kwargs):
            if failure == 'http':
                raise control.http.client.BadStatusLine('invalid')
        def getresponse(self): return Response()
        def close(self): closed.append(True)
    conn = Connection()
    monkeypatch.setattr(control.http.client, 'HTTPConnection', lambda *_args, **_kwargs: conn)

    with pytest.raises(OSError, match='(?i)relay control'):
        ControlClient(ServiceDescriptor(1234, 'instance', 'token')).health()
    assert closed == [True]


def test_debug_logging_is_opt_in(kodi):
    runtime,state,profile=kodi
    from models import Event
    event=Event('cue_observed','id','station','hls','cue','plain','2026-10-21T00:00:00+00:00',1)
    runtime.event_sink(profile).emit(event)
    assert not state.logs and not (profile/'events.jsonl').exists()
    state.settings['diagnostics']=True; runtime.event_sink(profile).emit(event)
    assert len(state.logs)==1 and (profile/'events.jsonl').is_file()


def test_xml_and_all_localized_references_have_translations(kodi):
    runtime,state,_=kodi
    addon=ET.parse(ADDON/'addon.xml').getroot(); settings=ET.parse(ADDON/'resources/settings.xml').getroot()
    assert addon.find("requires/import[@addon='xbmc.python']").get('version')=='3.0.1'
    assert addon.find("extension[@point='xbmc.python.pluginsource']/provides").text=='audio'
    assert addon.find("extension[@point='xbmc.service']").get('library')=='service.py'
    assert settings.find(".//setting[@id='test_mode']/default").text=='false'
    assert settings.find(".//setting[@id='diagnostics']/default").text=='false'
    import re
    strings=(ADDON/'resources/language/resource.language.en_gb/strings.po').read_text()
    ids=set(map(int,re.findall(r'msgctxt "#(\d+)"',strings)))
    source=Path(runtime.__file__).read_text()
    references=set(map(int,re.findall(r'\b30\d{3}\b',source)))
    references.update(int(node.get('label')) for node in settings.iter() if node.get('label','').isdigit())
    assert references <= ids


@pytest.mark.parametrize('setting_id,default', [
    ('guided_setup', 'false'),
    ('offer_setup_row', 'true'),
    ('preview_on_browse', 'true'),
])
def test_radio_interface_settings_are_visible_boolean_toggles(setting_id, default):
    settings = ET.parse(ADDON / 'resources/settings.xml')
    setting = settings.find(".//setting[@id='%s']" % setting_id)
    assert setting is not None, 'Missing radio setting: ' + setting_id
    assert setting.get('type') == 'boolean'
    assert setting.findtext('default') == default
    assert setting.findtext('level') == '0'
    assert setting.find('control').get('type') == 'toggle'
    assert setting.find('visible') is None
    assert setting.find('enable') is None
    assert setting.find('dependencies') is None


def test_radio_settings_preserve_fixture_controls_and_defer_theme_selectors():
    settings = ET.parse(ADDON / 'resources/settings.xml')
    controls = {node.get('id'): node for node in settings.findall('.//setting')}
    expected = {
        'diagnostics': ('boolean', 'false', 'toggle'),
        'test_mode': ('boolean', 'false', 'toggle'),
        'test_origin': ('string', 'http://127.0.0.1:8765', 'edit'),
        'ad_enabled': ('boolean', 'false', 'toggle'),
        'ad_preroll': ('boolean', 'false', 'toggle'),
        'ad_midroll': ('boolean', 'false', 'toggle'),
        'ad_vast_url': ('string', '', 'edit'),
        'ad_continuous': ('boolean', 'false', 'toggle'),
        'ad_continuous_creative': ('string', '', 'edit'),
    }
    network = {name for name in controls if name.startswith('network_')}
    assert set(controls) == set(expected) | network | {
        'guided_setup', 'offer_setup_row', 'preview_on_browse', 'run_setup'}
    assert controls['network_ads_enabled'].findtext('default') == 'false'
    for setting_id, (kind, default, control) in expected.items():
        setting = controls[setting_id]
        assert setting.get('type') == kind
        assert setting.findtext('default') == default
        assert setting.find('control').get('type') == control
    assert controls['ad_vast_url'].findtext('constraints/allowempty') == 'true'
    # No interface/theme enums yet; only the network GDPR signal is an enum.
    assert [node.get('id') for node in settings.findall('.//setting')
            if node.find('.//options') is not None] == ['network_gdpr']


def test_radio_settings_labels_and_help_have_unique_nonempty_translations():
    settings = ET.parse(ADDON / 'resources/settings.xml')
    strings = (ADDON / 'resources/language/resource.language.en_gb/strings.po').read_text()
    entries = re.findall(r'^msgctxt "#(\d+)"\nmsgid (".*")(?:\n|$)', strings, re.MULTILINE)
    ids = [int(context) for context, _ in entries]
    assert len(ids) == len(set(ids)), 'Duplicate localization IDs'
    translations = {int(context): json.loads(message) for context, message in entries}
    references = {int(node.get(attribute)) for node in settings.iter()
                  for attribute in ('label', 'help')
                  if node.get(attribute, '').isdigit()}
    assert references <= translations.keys()
    assert all(translations[context].strip() for context in references)
    assert set(range(30100, 30107)) <= translations.keys()


def test_early_player_error_releases_session_before_av_started(kodi):
    runtime,_,_=kodi; stopped=[]
    player=runtime.RelayPlayer(SimpleNamespace(stop=stopped.append),32123)
    player.file='http://127.0.0.1:32123/media/'+'a'*48+'/'+'b'*48
    player.playing=True; player.onPlayBackStarted()
    player.playing=False; player.onPlayBackError()
    assert stopped==['a'*48]


def test_late_stop_callback_does_not_stop_current_playback(kodi):
    runtime,_,_=kodi; stopped=[]
    player=runtime.RelayPlayer(SimpleNamespace(stop=stopped.append),32123)
    player.file='http://127.0.0.1:32123/media/'+'a'*48+'/'+'b'*48
    player.playing=True; player.onAVStarted(); player.onPlayBackStopped()
    assert stopped==[]
    player.file='http://127.0.0.1:32123/media/'+'c'*48+'/'+'d'*48
    player.onAVStarted(); assert stopped==['a'*48]
    player.playing=False; player.onPlayBackStopped(); assert stopped==['a'*48,'c'*48]


def test_late_stop_callback_does_not_end_the_next_network_ad(kodi):
    runtime,_,_=kodi
    base='http://127.0.0.1:32123/network-ads/'
    finished=[]
    network=SimpleNamespace(
        token_for=lambda url: url[len(base):len(base)+48] if url.startswith(base) else None,
        finish=lambda token, reason: finished.append((token, reason)) or None,
        observe=lambda *args: None, forget_first=lambda: None, selection_for=lambda token: None)
    player=runtime.RelayPlayer(SimpleNamespace(stop=lambda _: None, selection_count=lambda: 0),32123,network_ads=network)
    player.playing=True
    player.file=base+'a'*48+'.mp3'; player.onAVStarted()
    player.file=base+'b'*48+'.mp3'; player.onAVStarted()
    assert finished==[('a'*48,'switched')]
    player.onPlayBackStopped()  # Late callback for ad A while B plays.
    assert finished==[('a'*48,'switched')] and player.network_token=='b'*48
    player.playing=False; player.onPlayBackStopped()
    assert finished[-1]==('b'*48,'stopped')


def test_chained_ad_that_fails_to_open_falls_through(kodi):
    runtime,_,_=kodi
    base='http://127.0.0.1:32123/network-ads/'
    finished=[]
    def finish(token, reason):
        finished.append((token, reason))
        return base+'b'*48+'.mp3' if token=='a'*48 else 'plugin://plugin.audio.kodi_donor_radio/?ads=0'
    network=SimpleNamespace(
        token_for=lambda url: url[len(base):len(base)+48] if url.startswith(base) else None,
        finish=finish, observe=lambda *args: None, forget_first=lambda: None, selection_for=lambda token: None)
    player=runtime.RelayPlayer(SimpleNamespace(stop=lambda _: None, selection_count=lambda: 0),32123,network_ads=network)
    played=[]; player.play=lambda url, item=None: played.append(url)
    player.playing=True; player.file=base+'a'*48+'.mp3'; player.onAVStarted()
    player.playing=False; player.onPlayBackEnded()
    player.sample_ads(); assert played==[base+'b'*48+'.mp3']
    player.onPlayBackError()  # B never started.
    assert finished[-1]==('b'*48,'error')
    player.sample_ads(); assert played[-1].startswith('plugin://')


def test_user_action_drops_pending_chain(kodi):
    runtime,_,_=kodi
    base='http://127.0.0.1:32123/network-ads/'
    seeks=[]; finished=[]
    network=SimpleNamespace(
        token_for=lambda url: url[len(base):len(base)+48] if url.startswith(base) else None,
        finish=lambda token, reason: finished.append((token, reason)) or (
            base+'b'*48+'.mp3' if token=='a'*48 else None),
        observe=lambda *args: None, seeked=seeks.append, forget_first=lambda: None, selection_for=lambda token: None)
    player=runtime.RelayPlayer(SimpleNamespace(stop=lambda _: None, selection_count=lambda: 0),32123,network_ads=network)
    played=[]; player.play=lambda url, item=None: played.append(url)
    player.playing=True; player.file=base+'a'*48+'.mp3'; player.onAVStarted()
    player.onPlayBackSeek(5000, 1000); assert seeks==['a'*48]
    player.playing=False; player.onPlayBackEnded()
    player.playing=True; player.file='http://elsewhere.example/other.mp3'; player.onAVStarted()
    player.sample_ads(); assert played==[]
    assert finished==[('a'*48,'ended'),('b'*48,'switched')]  # Pending B is released.


def test_network_speed_change_taints_the_creative(kodi):
    runtime,_,_=kodi
    base='http://127.0.0.1:32123/network-ads/'
    seeks=[]
    network=SimpleNamespace(
        token_for=lambda url: url[len(base):len(base)+48] if url.startswith(base) else None,
        finish=lambda token, reason: None, observe=lambda *args: None,
        seeked=seeks.append, forget_first=lambda: None, selection_for=lambda token: None)
    player=runtime.RelayPlayer(SimpleNamespace(stop=lambda _: None, selection_count=lambda: 0),32123,network_ads=network)
    player.playing=True; player.file=base+'a'*48+'.mp3'; player.onAVStarted()
    player.onPlayBackSpeedChanged(2); assert seeks==['a'*48]
    player.onPlayBackSpeedChanged(1); assert seeks==['a'*48]
    player.onPlayBackSpeedChanged(0); assert seeks==['a'*48]  # Pause report, not a speed change.
    player.onPlayBackSpeedChanged('loud'); assert seeks==['a'*48, 'a'*48]


def test_chained_ad_start_goes_through_the_arbiter(kodi):
    runtime,_,_=kodi
    base='http://127.0.0.1:32123/network-ads/'
    finished=[]
    class Arbiter:
        def __init__(self): self.calls=0
        def start_if_available(self, can_start, callback):
            self.calls+=1
            if not can_start(): return None
            callback(); return 'intent'
    arbiter=Arbiter()
    def finish(token, reason):
        finished.append((token, reason))
        return base+'b'*48+'.mp3' if token=='a'*48 else None
    network=SimpleNamespace(
        token_for=lambda url: url[len(base):len(base)+48] if url.startswith(base) else None,
        finish=finish, observe=lambda *args: None, forget_first=lambda: None, selection_for=lambda token: None)
    player=runtime.RelayPlayer(SimpleNamespace(stop=lambda _: None, selection_count=lambda: 0),32123,
                                network_ads=network, arbiter=arbiter)
    played=[]; player.play=lambda url, item=None: played.append(url)
    player.playing=True; player.file=base+'a'*48+'.mp3'; player.onAVStarted()
    player.playing=False; player.onPlayBackEnded()
    player.sample_ads()
    assert arbiter.calls==1 and played==[base+'b'*48+'.mp3']


@pytest.mark.parametrize('after_play', [False, True])
def test_chained_ad_arbiter_oserror_drops_chain_unless_already_playing(kodi, after_play):
    runtime,_,_=kodi
    base='http://127.0.0.1:32123/network-ads/'
    finished=[]
    class Arbiter:
        def start_if_available(self, can_start, callback):
            if after_play: callback()
            raise OSError('lock file trouble')
    def finish(token, reason):
        finished.append((token, reason))
        return base+'b'*48+'.mp3' if token=='a'*48 else None
    network=SimpleNamespace(
        token_for=lambda url: url[len(base):len(base)+48] if url.startswith(base) else None,
        finish=finish, observe=lambda *args: None, forget_first=lambda: None, selection_for=lambda token: None)
    player=runtime.RelayPlayer(SimpleNamespace(stop=lambda _: None, selection_count=lambda: 0),32123,
                                network_ads=network, arbiter=Arbiter())
    played=[]; player.play=lambda url, item=None: played.append(url)
    player.playing=True; player.file=base+'a'*48+'.mp3'; player.onAVStarted()
    player.playing=False; player.onPlayBackEnded()
    player.sample_ads()  # Must not raise into the service loop.
    if after_play:
        assert played==[base+'b'*48+'.mp3'] and ('b'*48,'switched') not in finished
    else:
        assert played==[] and finished[-1]==('b'*48,'switched')


def test_chained_ad_dropped_when_stop_handoff_pending(kodi):
    runtime,_,_=kodi
    base='http://127.0.0.1:32123/network-ads/'
    finished=[]
    class Arbiter:
        def start_if_available(self, can_start, callback): return None  # Stop pending.
    def finish(token, reason):
        finished.append((token, reason))
        return base+'b'*48+'.mp3' if token=='a'*48 else None
    network=SimpleNamespace(
        token_for=lambda url: url[len(base):len(base)+48] if url.startswith(base) else None,
        finish=finish, observe=lambda *args: None, forget_first=lambda: None, selection_for=lambda token: None)
    player=runtime.RelayPlayer(SimpleNamespace(stop=lambda _: None, selection_count=lambda: 0),32123,
                                network_ads=network, arbiter=Arbiter())
    played=[]; player.play=lambda url, item=None: played.append(url)
    player.playing=True; player.file=base+'a'*48+'.mp3'; player.onAVStarted()
    player.playing=False; player.onPlayBackEnded()
    player.sample_ads()
    assert played==[] and finished[-1]==('b'*48,'switched') and player.network_token is None


def test_chained_ad_dropped_when_something_else_is_playing(kodi):
    runtime,_,_=kodi
    base='http://127.0.0.1:32123/network-ads/'
    finished=[]
    class Arbiter:
        def start_if_available(self, can_start, callback):
            if not can_start(): return None
            callback(); return 'intent'
    def finish(token, reason):
        finished.append((token, reason))
        return base+'b'*48+'.mp3' if token=='a'*48 else None
    network=SimpleNamespace(
        token_for=lambda url: url[len(base):len(base)+48] if url.startswith(base) else None,
        finish=finish, observe=lambda *args: None, forget_first=lambda: None, selection_for=lambda token: None)
    player=runtime.RelayPlayer(SimpleNamespace(stop=lambda _: None, selection_count=lambda: 0),32123,
                                network_ads=network, arbiter=Arbiter())
    played=[]; player.play=lambda url, item=None: played.append(url)
    player.playing=True; player.file=base+'a'*48+'.mp3'; player.onAVStarted()
    player.playing=False; player.onPlayBackEnded()
    player.playing=True  # A map preview started in the gap.
    player.sample_ads()
    assert played==[] and finished[-1]==('b'*48,'switched') and player.network_token is None


def test_chained_ad_dropped_when_selection_moves_under_the_arbiter_lock(kodi):
    runtime,_,_=kodi
    base='http://127.0.0.1:32123/network-ads/'
    finished=[]; selections=[0]
    class Arbiter:
        def start_if_available(self, can_start, callback):
            selections[0]+=1  # A newer selection lands before the lock check.
            if not can_start(): return None
            callback(); return 'intent'
    def finish(token, reason):
        finished.append((token, reason))
        return base+'b'*48+'.mp3' if token=='a'*48 else None
    network=SimpleNamespace(
        token_for=lambda url: url[len(base):len(base)+48] if url.startswith(base) else None,
        finish=finish, observe=lambda *args: None, forget_first=lambda: None, selection_for=lambda token: None)
    player=runtime.RelayPlayer(SimpleNamespace(stop=lambda _: None, selection_count=lambda: selections[0]),32123,
                                network_ads=network, arbiter=Arbiter())
    played=[]; player.play=lambda url, item=None: played.append(url)
    player.playing=True; player.file=base+'a'*48+'.mp3'; player.onAVStarted()
    player.playing=False; player.onPlayBackEnded()
    player.sample_ads()
    assert played==[] and finished[-1]==('b'*48,'switched')


@pytest.mark.parametrize('recover', [True, False])
def test_service_error_remains_responsive_without_modal_dialog(kodi,monkeypatch,recover):
    runtime,state,profile=kodi
    state.settings.update(test_mode=True,test_origin='http://private.example')
    def modal(*args):
        pytest.fail('Background service must not wait for a modal dialog')
    monkeypatch.setattr(runtime.xbmcgui.Dialog, 'ok', modal)
    visits=[]
    def action(monitor):
        if not visits:
            visits.append('invalid')
            if recover:
                state.settings['test_mode']=False; monitor.onSettingsChanged()
            else:
                state.abort=True
        else:
            visits.append(runtime.read_descriptor(profile)); state.abort=True
    state.action=action; runtime.run_service()
    if recover:
        assert len(visits)==2 and visits[1].port>0
    else:
        assert visits==['invalid']
    assert not (profile/'service.json').exists()
    assert state.notifications==[('localized-30000','localized-30014','error',5000)]


def test_actual_relay_switch_and_callback_cancel_old_sources(kodi):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from http_client import HttpClient
    from url_policy import UrlPolicy
    runtime,_,_=kodi
    class Origin(BaseHTTPRequestHandler):
        def do_GET(self):
            payload=b'#EXTM3U\n#EXT-X-TARGETDURATION:2\n#EXTINF:2,\n/segment.ts\n'
            self.send_response(200); self.send_header('Content-Type','application/vnd.apple.mpegurl')
            self.send_header('Content-Length',str(len(payload))); self.end_headers(); self.wfile.write(payload)
        def log_message(self,*args): pass
    origin=ThreadingHTTPServer(('127.0.0.1',0),Origin)
    worker=threading.Thread(target=origin.serve_forever,daemon=True); worker.start()
    base='http://127.0.0.1:%d'%origin.server_port
    manager=SessionManager(client=HttpClient(policy=UrlPolicy(test_origins={base})))
    server=RelayServer(manager); descriptor=server.start()
    try:
        client=ControlClient(descriptor)
        first=client.create(Station('1','First',base+'/one','MP3',False))
        old=manager.get(first['id'])
        assert old.source.protocol=='hls'  # Content overrides wrong directory flags.
        second=client.create(Station('2','Second',base+'/two','AAC',True))
        assert old.cancel.is_set() and manager.get(first['id']) is None
        assert manager.get(second['id']) is not None
        player=runtime.RelayPlayer(manager,descriptor.port)
        player.file=second['playback_url']; player.playing=True; player.onAVStarted()
        player.playing=False; player.onPlayBackStopped()
        assert manager.get(second['id']) is None
        # A restarted instance cannot accept a token persisted by the old instance.
        server.close(); server=RelayServer(); fresh=server.start()
        with pytest.raises(OSError):
            ControlClient(ServiceDescriptor(fresh.port,descriptor.instance_id,descriptor.control_token)).stop('a'*48)
    finally:
        server.close(); origin.shutdown(); origin.server_close(); worker.join(1)


@pytest.mark.parametrize('suffix', ['.m3u8', '.ts', '.mp4', '.m4s', '.aac', '.mp3', '.m4a', '.ac3', '.ec3'])
def test_adapter_recognizes_safe_suffix_playback_routes(kodi, suffix):
    runtime, _, _ = kodi
    url = 'http://127.0.0.1:32123/media/' + 'a' * 48 + '/' + 'b' * 48
    assert runtime._relay_path(url + suffix, 32123) == 'a' * 48
    assert runtime._relay_path(url + '.exe', 32123) is None
    assert runtime._relay_path(url + suffix + '?upstream=secret', 32123) is None


def test_ad_settings_default_off_and_require_exact_fixture_origin(kodi):
    runtime, state, _ = kodi
    settings = ET.parse(ADDON / 'resources/settings.xml')
    assert settings.find(".//setting[@id='ad_vast_url']/constraints/allowempty").text == 'true'
    assert runtime.ad_settings().enabled is False
    state.settings.update(test_mode=True, test_origin='http://127.0.0.1:8765',
                          ad_enabled=True, ad_preroll=True,
                          ad_vast_url='http://127.0.0.1:8765/vast.xml')
    config = runtime.ad_settings()
    assert config.enabled and config.preroll and not config.midroll
    assert config.fixture_origin == 'http://127.0.0.1:8765'
    for url in ('http://127.0.0.1:8766/vast.xml', 'http://127.0.0.1:8765/',
                'http://127.0.0.1:8765/vast.xml#fragment', 'garbage'):
        state.settings['ad_vast_url'] = url
        with pytest.raises(ValueError): runtime.ad_settings()
    state.settings['test_mode'] = False
    assert runtime.ad_settings().enabled is False


def test_continuous_splice_setting_default_off_and_fixture_origin_only(kodi):
    runtime, state, _ = kodi
    settings = ET.parse(ADDON / 'resources/settings.xml')
    assert settings.find(".//setting[@id='ad_continuous']/default").text == 'false'
    state.settings.update(test_mode=True, test_origin='http://127.0.0.1:8765', ad_enabled=True,
                          ad_continuous_creative='http://127.0.0.1:8765/splice/creative-short.mp3')
    assert runtime.ad_settings().enabled is False  # Toggle still off.
    state.settings['ad_continuous'] = True
    config = runtime.ad_settings()
    assert config.enabled and config.continuous and not (config.preroll or config.midroll)
    assert config.vast_url == '' and config.continuous_creative_url.endswith('/creative-short.mp3')
    for url in ('http://127.0.0.1:8766/c.mp3', 'https://ads.example/c.mp3', '', 'garbage',
                'http://user@127.0.0.1:8765/c.mp3'):
        state.settings['ad_continuous_creative'] = url
        with pytest.raises(ValueError): runtime.ad_settings()
    state.settings['ad_enabled'] = False
    assert runtime.ad_settings().enabled is False


def test_ad_only_setting_change_updates_next_session_without_service_restart(kodi):
    runtime, state, _ = kodi
    state.settings.update(test_mode=True, test_origin='http://127.0.0.1:8765')
    monitor = runtime.ServiceMonitor()
    state.settings.update(ad_enabled=True, ad_preroll=True,
                          ad_vast_url='http://127.0.0.1:8765/vast.xml')
    monitor.onSettingsChanged()
    assert monitor.ad_changed and not monitor.settings_changed
    state.settings['diagnostics'] = True
    monitor.onSettingsChanged()
    assert monitor.settings_changed
    monitor.settings_changed = False  # The service consumed the restart request.
    monitor.ad_changed = False
    state.settings['ad_midroll'] = True
    monitor.onSettingsChanged()
    assert monitor.ad_changed and not monitor.settings_changed


def test_ad_create_uses_bounded_extended_control_timeout(kodi, monkeypatch):
    runtime, state, profile = kodi
    state.settings.update(test_mode=True, test_origin='http://127.0.0.1:8765',
                          ad_enabled=True, ad_preroll=True,
                          ad_vast_url='http://127.0.0.1:8765/vast.xml')
    descriptor = ServiceDescriptor(32123, 'a'*48, 'b'*64)
    runtime.publish_descriptor(profile, descriptor)
    timeouts = []
    class Client:
        def __init__(self, descriptor, timeout=10):
            self.descriptor = descriptor
            timeouts.append(timeout)
        def health(self): return {'status': 'ok', 'instance_id': descriptor.instance_id}
        def create(self, station):
            return {'id':'c'*48, 'playback_url':'http://127.0.0.1:32123/media/'+'c'*48+'/'+'d'*48,
                    'mime_type':'audio/aac'}
        def stop(self, session_id): pass
    monkeypatch.setattr(runtime, 'ControlClient', Client)
    monkeypatch.setattr(runtime.RadioBrowser, 'click', lambda *args: None)
    route(runtime, mode='play_fixture', id='fixture-30023')
    assert timeouts[-1] == 30
    assert state.resolved[0][0]


def test_invalid_ad_url_keeps_extended_fixture_create_timeout(kodi, monkeypatch):
    runtime, state, profile = kodi
    state.settings.update(test_mode=True, test_origin='http://127.0.0.1:8765',
                          ad_enabled=True, ad_preroll=True, ad_vast_url='invalid')
    descriptor = ServiceDescriptor(32123, 'a'*48, 'b'*64)
    runtime.publish_descriptor(profile, descriptor)
    timeouts = []

    class Client:
        def __init__(self, descriptor, timeout=10):
            self.descriptor = descriptor
            timeouts.append(timeout)
        def health(self): return {'status': 'ok', 'instance_id': descriptor.instance_id}
        def create(self, station):
            return {'id':'c'*48, 'playback_url':'http://127.0.0.1:32123/media/'+'c'*48+'/'+'d'*48,
                    'mime_type':'audio/aac'}
        def stop(self, session_id): pass

    monkeypatch.setattr(runtime, 'ControlClient', Client)
    route(runtime, mode='play_fixture', id='fixture-30023')
    assert timeouts[-1] == 30
    assert state.resolved[0][0]


def test_ad_change_keeps_service_and_active_config_snapshot(kodi):
    runtime, state, profile = kodi
    state.settings.update(test_mode=True, test_origin='http://127.0.0.1:8765')
    seen = []
    def action(monitor):
        descriptor = runtime.read_descriptor(profile)
        if not seen:
            seen.append((descriptor, monitor.settings_changed))
            state.settings.update(ad_enabled=True, ad_preroll=True,
                                  ad_vast_url='http://127.0.0.1:8765/vast.xml')
            monitor.onSettingsChanged()
        else:
            seen.append((descriptor, monitor.settings_changed))
            state.abort = True
    state.action = action
    runtime.run_service()
    assert len(seen) == 2
    assert seen[0][0] == seen[1][0]
    assert not seen[1][1]


def test_startup_removes_only_abandoned_ad_cache_directories(kodi):
    runtime, state, profile = kodi
    namespace = profile / 'controlled-ad-creative-cache'
    abandoned = namespace / 'old-session'
    abandoned.mkdir(parents=True)
    (abandoned / 'media.ts').write_bytes(b'old')
    neighbor = profile / 'unrelated'
    neighbor.mkdir()
    state.action = lambda monitor: setattr(state, 'abort', True)
    runtime.run_service()
    assert not abandoned.exists()
    assert neighbor.exists()


@pytest.mark.parametrize('failure', [OSError('locked cache'), ValueError('unsafe cache root')])
def test_ad_cache_cleanup_failure_does_not_block_radio_service(kodi, monkeypatch, failure):
    import ad_media
    runtime, state, profile = kodi
    seen = []
    def action(monitor):
        try:
            seen.append(runtime.read_descriptor(profile))
        finally:
            state.abort = True
    state.action = action
    monkeypatch.setattr(ad_media.CreativeCache, 'cleanup_abandoned',
                        lambda _profile: (_ for _ in ()).throw(failure))
    runtime.run_service()
    assert state.players
    assert len(seen) == 1 and seen[0].port > 0
    assert not state.notifications


def test_invalid_ad_only_edit_does_not_restart_running_service(kodi):
    runtime, state, profile = kodi
    state.settings.update(test_mode=True, test_origin='http://127.0.0.1:8765')
    descriptors = []
    def action(monitor):
        descriptors.append(runtime.read_descriptor(profile))
        if len(descriptors) == 1:
            state.settings.update(ad_enabled=True, ad_preroll=True, ad_vast_url='invalid')
            monitor.onSettingsChanged()
        else:
            state.abort = True
    state.action = action
    runtime.run_service()
    assert len(descriptors) == 2
    assert descriptors[0] == descriptors[1]
    assert not state.notifications


def test_startup_recovers_after_invalid_ad_setting_is_corrected(kodi):
    runtime, state, profile = kodi
    state.settings.update(test_mode=True, test_origin='http://127.0.0.1:8765',
                          ad_enabled=True, ad_preroll=True, ad_vast_url='invalid')
    descriptors = []
    waits = []

    def action(monitor):
        waits.append(True)
        if len(waits) == 1:
            state.settings['ad_vast_url'] = 'http://127.0.0.1:8765/vast.xml'
            monitor.onSettingsChanged()
        else:
            descriptors.append(runtime.read_descriptor(profile))
            state.abort = True

    state.action = action
    runtime.run_service()
    assert len(descriptors) == 1
    assert descriptors[0] is not None
    assert not (profile / 'service.json').exists()
    assert state.notifications == [('localized-30000', 'localized-30068', 'error', 5000)]


def test_player_refuses_ad_sample_when_file_has_switched_before_callback(kodi):
    runtime, _, _ = kodi
    current = SimpleNamespace(id='a'*48, cancel=threading.Event(), ad_enabled=False)
    manager = SimpleNamespace(get=lambda identity: current if identity == current.id else None,
                              stop=lambda identity: None)
    player = runtime.RelayPlayer(manager, 32123)
    player.owned = current.id
    player.file = 'http://127.0.0.1:32123/media/' + 'c'*48 + '/' + 'd'*48
    sampled = []
    player.ads.sample = lambda: sampled.append(True)
    player.sample_ads()
    assert sampled == []


def test_old_native_callbacks_during_new_stream_load_cannot_change_or_retire_it(kodi):
    runtime, state, _ = kodi
    old_id, new_id = 'a'*48, 'c'*48
    stopped = []
    manager = SimpleNamespace(stop=stopped.append, get=lambda identity: None)
    player = runtime.RelayPlayer(manager, 32123)
    states = []
    player.ads.on_pause = lambda identity: states.append(('pause', identity))
    player.ads.on_resume = lambda identity: states.append(('resume', identity))
    player.ads.on_seek = lambda identity: states.append(('seek', identity))
    player.ads.on_end = lambda reason, identity: states.append(('end', identity))
    player.file = 'http://127.0.0.1:32123/media/' + old_id + '/' + 'b'*48
    player.playing = True
    player.onAVStarted()
    player.file = 'http://127.0.0.1:32123/media/' + new_id + '/' + 'd'*48
    player.playing = False
    player.onAVStarted()
    assert stopped == [old_id]
    states.clear()
    player.onPlayBackPaused()
    player.onPlayBackResumed()
    player.onPlayBackSeek(3000, 1000)
    player.onPlayBackSeekChapter(2)
    player.onPlayBackStopped()
    player.onPlayBackEnded()
    player.onPlayBackError()
    assert states == []
    assert stopped == [old_id]
    assert player.owned == new_id
    player.playing = True
    player.sample_ads()
    state.player_paused = True
    player.onPlayBackPaused()
    assert states == [('pause', new_id)]


def test_delayed_native_callbacks_after_arm_require_current_file_and_state(kodi):
    runtime, state, _ = kodi
    old_id, new_id = 'a'*48, 'c'*48
    stopped = []
    player = runtime.RelayPlayer(SimpleNamespace(stop=stopped.append, get=lambda identity: None), 32123)
    calls = []
    player.ads.on_pause = lambda identity: calls.append(('pause', identity))
    player.ads.on_resume = lambda identity: calls.append(('resume', identity))
    player.ads.on_seek = lambda identity: calls.append(('seek', identity))
    player.file = 'http://127.0.0.1:32123/media/' + old_id + '/' + 'b'*48
    player.playing = True
    player.onAVStarted()
    player.file = 'http://127.0.0.1:32123/media/' + new_id + '/' + 'd'*48
    player.onAVStarted()
    player.sample_ads()
    calls.clear()
    player.onPlayBackPaused()  # old pause; current player is not paused
    state.player_paused = True
    player.onPlayBackResumed()  # old resume; current player remains paused
    assert calls == []
    player.playing = False
    state.player_caching = True
    player.onPlayBackStopped()  # old stop while the new player buffers
    assert player.owned == new_id
    state.player_caching = False
    player.file = 'http://127.0.0.1:32123/media/' + old_id + '/' + 'b'*48
    player.onPlayBackSeek(1000, 1000)
    player.onPlayBackStopped()
    assert calls == [] and stopped == [old_id]
    assert player.owned == new_id


def test_shutdown_cancels_pending_demand_without_resuming_old_stream(kodi):
    runtime, _, _ = kodi
    entered, released = threading.Event(), threading.Event()
    def resolve(url, client, cancel):
        entered.set()
        cancel.wait(1)
        released.set()
        raise OSError('cancelled demand')
    manager = SessionManager(resolver=resolve)
    player = runtime.RelayPlayer(manager, 32123)
    outcomes = []
    def demand():
        try:
            manager.create(STATION)
        except OSError:
            outcomes.append('cancelled')
    worker = threading.Thread(target=demand)
    worker.start()
    assert entered.wait(1)
    player.ads.close()
    manager.close()
    assert released.wait(1)
    worker.join(1)
    assert outcomes == ['cancelled']
    assert manager.get('a'*48) is None
    assert player.owned is None


def test_service_loads_station_labels_from_its_private_profile(kodi, monkeypatch):
    from icy_marker_store import IcyMarkerStore
    from station_resolver import ResolvedSource
    runtime, state, profile = kodi
    IcyMarkerStore(profile).learn('station-1', '-', 'end')
    real_manager = SessionManager
    def manager(**kwargs):
        result = real_manager(**kwargs)
        result.resolver = lambda *args: ResolvedSource('https://radio.example/live', 'hls', None, b'')
        return result
    monkeypatch.setattr(runtime, 'SessionManager', manager)
    learned = []
    def action(monitor):
        try:
            client = ControlClient(runtime.read_descriptor(profile))
            result = client.create(STATION)
            # Access the actual service through its player, keeping relay and store real.
            session = state.players[-1].manager.get(result['id'])
            session.observe_icy_metadata({'StreamTitle': '-'}, '2026-10-23T00:00:00Z', time.monotonic())
            learned.append(session.icy_tracker.learned_lookup('-'))
        finally:
            state.abort = True
    state.action = action
    runtime.run_service()
    assert learned == ['end']


@pytest.fixture
def icy_label_service(kodi):
    """Exercise UI writes through the real authenticated control and station store."""
    from icy_marker_store import IcyMarkerStore
    from station_resolver import ResolvedSource
    runtime, state, profile = kodi
    events = []
    manager = SessionManager(
        resolver=lambda *args: ResolvedSource(STATION.url, 'icy', None, b''),
        sink=SimpleNamespace(emit=events.append), icy_marker_store=IcyMarkerStore(profile))
    server = RelayServer(manager)
    runtime.publish_descriptor(profile, server.start())
    session = manager.create(STATION)
    def observe(marker):
        session.observe_icy_metadata({'StreamTitle': marker}, '2026-10-23T00:00:00Z', time.monotonic())
    try:
        yield SimpleNamespace(manager=manager, session=session, events=events, observe=observe,
                              store=manager.icy_marker_store, profile=profile)
    finally:
        server.close()


def test_icy_label_home_action_remains_reachable_during_audio(kodi):
    runtime, state, _ = kodi
    player = runtime.xbmc.Player()
    player.playing = True
    player.file = STATION.url
    route(runtime)
    action = [entry for entry in state.items
              if parse_qs(urlsplit(entry[0]).query).get('mode') == ['label_icy_marker']]
    assert len(action) == 1
    assert action[0][1].label == 'localized-30050'
    assert 'IsPlayable' not in action[0][1].props
    assert player.playing and player.file == STATION.url
    assert not state.resolved


@pytest.mark.parametrize('selection,action', [(0, 'start'), (1, 'end')])
@pytest.mark.parametrize('remember', [False, True])
def test_icy_label_displays_exact_candidate_applies_choice_and_optional_memory(
        kodi, icy_label_service, selection, action, remember):
    runtime, state, _ = kodi
    service = icy_label_service
    service.observe('#')
    state.selection, state.remember = selection, remember
    player = runtime.xbmc.Player()
    player.playing, player.file = True, STATION.url
    route(runtime, action='label_icy_marker')
    assert len(state.selections) == 2
    heading, options = state.selections[0]
    assert '#' in heading and 'localized-30051' in heading
    assert options == ['localized-30052', 'localized-30053', 'localized-30054']
    assert len(state.confirmations) == 1
    assert state.confirmations[0] == ('localized-30055',
                                      ['localized-30059', 'localized-30060', 'localized-30054'])
    labeled = [event for event in service.events if event.kind == 'icy_marker_labeled']
    assert len(labeled) == 1 and labeled[0].details['reason'] == action
    assert labeled[0].station_uuid == 'station-1'
    assert labeled[0].session_id == service.session.id
    assert service.store.lookup('station-1', '#') == (action if remember else None)
    assert (service.profile / 'icy-markers.json').exists() is remember
    assert service.store.lookup('another-station', '#') is None
    assert state.messages[-1] == 'localized-30058'
    assert service.manager.get(service.session.id) is service.session
    assert player.playing and player.file == STATION.url and not state.resolved
    assert state.ended == [{'succeeded': False, 'cacheToDisc': False}]


@pytest.mark.parametrize('selection', [-1, 2])
def test_icy_label_cancel_or_dismiss_does_not_apply_or_remember(kodi, icy_label_service, selection):
    runtime, state, _ = kodi
    service = icy_label_service
    service.observe('-')
    state.selection, state.remember = selection, True
    route(runtime, action='label_icy_marker')
    assert state.selections and not state.confirmations
    assert not [event for event in service.events if event.kind == 'icy_marker_labeled']
    assert not (service.profile / 'icy-markers.json').exists()
    assert 'localized-30058' not in state.messages


def test_icy_label_without_candidate_reports_noop(kodi, icy_label_service):
    runtime, state, _ = kodi
    state.selection, state.remember = 0, True
    route(runtime, action='label_icy_marker')
    assert state.messages[-1] == 'localized-30056'
    assert not state.selections and not state.confirmations
    assert not (icy_label_service.profile / 'icy-markers.json').exists()
    assert not [event for event in icy_label_service.events if event.kind == 'icy_marker_labeled']


@pytest.mark.parametrize('change', ['candidate', 'session', 'stop'])
def test_icy_label_rejects_candidate_or_session_changed_during_dialog(kodi, icy_label_service, change):
    runtime, state, _ = kodi
    service = icy_label_service
    service.observe('-')
    state.selection, state.remember = 0, True
    def change_candidate():
        if change == 'candidate':
            service.observe('#')
        elif change == 'session':
            replacement = service.manager.create(Station('station-2', 'Second', STATION.url, 'MP3', False))
            replacement.observe_icy_metadata({'StreamTitle': '-'}, '2026-10-23T00:00:00Z', time.monotonic())
        else:
            service.manager.stop(service.session.id)
    state.on_confirm = change_candidate
    route(runtime, action='label_icy_marker')
    assert state.messages[-1] == 'localized-30057'
    assert 'localized-30058' not in state.messages
    assert not [event for event in service.events if event.kind == 'icy_marker_labeled']
    assert not (service.profile / 'icy-markers.json').exists()
    assert not state.resolved


@pytest.mark.parametrize('memory_selection', [-1, 2])
def test_icy_label_dismissing_or_canceling_memory_step_does_not_apply(kodi, icy_label_service, memory_selection):
    runtime, state, _ = kodi
    service = icy_label_service
    service.observe('-')
    state.selection = 0
    state.memory_selection = memory_selection
    # The old Yes/No prompt maps dismissal to False, reproducing its transient write.
    state.remember = False
    events_before = list(service.events)
    route(runtime, action='label_icy_marker')
    assert service.events == events_before
    assert not [event for event in service.events if event.kind == 'icy_marker_labeled']
    assert not (service.profile / 'icy-markers.json').exists()
    assert service.store.lookup('station-1', '-') is None
    assert 'localized-30058' not in state.messages
    assert service.manager.get(service.session.id) is service.session


def test_legacy_station_listing_emits_uuid_only_play_route(kodi, monkeypatch):
    runtime, state, _ = kodi
    directory(monkeypatch, runtime)
    route(runtime, action='stations')
    assert parse_qs(urlsplit(state.items[0][0]).query) == {'mode': ['play'], 'uuid': ['station-1']}


def test_legacy_station_decoder_rejects_extended_metadata(kodi):
    runtime, _, _ = kodi
    payload = {'uuid': 'station-1', 'name': 'Station One', 'url': 'https://radio.example/live',
               'codec': 'MP3', 'hls': False, 'country': 'France'}
    with pytest.raises(ValueError):
        runtime._station(json.dumps(payload))


def test_root_order_places_and_action_flags_without_network(kodi, monkeypatch):
    from radio_ui import PlaceStore, FavoriteStore, StationSummary
    runtime, state, profile = kodi
    browser = directory(monkeypatch, runtime)
    first = PlaceStore(profile).save('Home', 0, 0, 25)
    second = PlaceStore(profile).save('Work', 1, 1, 25)
    FavoriteStore(profile).add(StationSummary('saved', 'Offline Radio'))
    state.settings['offer_setup_row'] = True
    route(runtime)
    assert [i.label for _, i, _ in state.items] == [
        'localized-30110', 'Home', 'Work', 'localized-30111', 'localized-30003',
        'localized-30002', 'localized-30001', 'localized-30112', 'localized-30004', 'localized-30050']
    assert [folder for _, _, folder in state.items] == [False, True, True, True, True, True, False, False, False, False]
    assert parse_qs(urlsplit(state.items[1][0]).query) == {'mode': ['place'], 'id': [first.place_id]}
    assert parse_qs(urlsplit(state.items[2][0]).query)['id'] == [second.place_id]
    assert browser.clicks == browser.lookups == browser.searches == []
    assert all('IsPlayable' not in i.props for _, i, _ in state.items)


def test_station_display_metadata_safe_artwork_and_uuid_links(kodi, monkeypatch):
    runtime, state, _ = kodi
    browser = directory(monkeypatch, runtime)
    browser.search = lambda *a: [Station('a', 'FM 88', 'https://secret.example/token', 'AAC', False,
        city='San Mateo', bitrate=64, tags='jazz,news', favicon='http://127.0.0.1:8080/admin'),
        Station('b', 'Other', 'https://secret.example/other', '', False, favicon='file:///secret')]
    route(runtime, mode='tag', tag='jazz')
    assert len(state.items) == 2
    link, item, folder = state.items[0]
    assert parse_qs(urlsplit(link).query) == {'mode': ['play'], 'uuid': ['a']}
    assert item.label == 'FM 88' and item.label2 == 'San Mateo · AAC 64'
    expected_art = Path(__file__).parents[1] / 'plugin.audio.kodi_donor_radio/resources/station-monogram.png'
    assert item.art == {'thumb': str(expected_art), 'icon': str(expected_art)}
    assert item.music_info.genres == ['jazz', 'news']
    assert item.music_info.title == 'FM 88'
    assert item.music_info.comment == 'San Mateo · jazz,news'
    assert item.info == {}
    assert item.props['IsPlayable'] == 'true' and folder is False and item.folder is False
    assert any('mode=vote' in command for _, command in item.context)
    fallback = state.items[1][1].art['thumb']
    assert Path(fallback).parts[-2:] == ('resources', 'station-monogram.png')
    assert Path(fallback).is_file()
    assert all('secret' not in url for url, _, _ in state.items)
    assert browser.clicks == browser.lookups == []


def test_station_vote_requires_explicit_confirmation_and_does_not_count_a_play(kodi, monkeypatch):
    runtime, state, _ = kodi
    browser = directory(monkeypatch, runtime)
    route(runtime, mode='vote', uuid='station-1')
    assert browser.votes == []
    state.remember = True
    route(runtime, mode='vote', uuid='station-1')
    assert browser.votes == ['station-1']
    assert browser.clicks == browser.lookups == []
    assert state.messages[-1] == 'localized-30170'
    assert state.ended[-1] == {'succeeded': False, 'cacheToDisc': False}


def test_station_vote_reports_rate_limited_response_without_counting_a_play(kodi, monkeypatch):
    runtime, state, _ = kodi
    browser = directory(monkeypatch, runtime)
    browser.vote_result = False
    state.remember = True
    route(runtime, mode='vote', uuid='station-1')
    assert browser.votes == ['station-1']
    assert browser.clicks == browser.lookups == []
    assert state.messages[-1] == 'localized-30171'


def test_fixture_routes_are_fixed_identifiers_and_require_enabled_exact_origin(kodi, monkeypatch):
    runtime, state, _ = kodi
    browser = directory(monkeypatch, runtime)
    state.settings.update(test_mode=True, test_origin='http://127.0.0.1:8765')
    route(runtime, mode='tests')
    assert len(state.items) == 25
    for link, item, folder in state.items:
        params = parse_qs(urlsplit(link).query)
        assert set(params) == {'mode', 'id'} and params['mode'] == ['play_fixture']
        assert not folder and item.props['IsPlayable'] == 'true'
        assert '127.0.0.1' not in link
    route(runtime, mode='play_fixture', id='not-known')
    assert state.resolved[-1][0] is False
    state.settings['test_mode'] = False
    route(runtime, mode='play_fixture', id='fixture-30020')
    assert state.resolved[-1][0] is False and browser.clicks == []


@pytest.mark.parametrize('uuid', ['', '../bad', 'a'*129, 'a,b', 'fixture-30020'])
def test_invalid_uuid_selection_never_resolves_or_counts(kodi, monkeypatch, uuid):
    runtime, state, _ = kodi
    browser = directory(monkeypatch, runtime)
    route(runtime, mode='play', uuid=uuid)
    assert state.resolved == [(False, state.resolved[0][1])]
    assert browser.lookups == browser.clicks == []


def test_uuid_play_resolves_transient_station_before_existing_relay(kodi, monkeypatch):
    runtime, state, _ = kodi
    browser = directory(monkeypatch, runtime)
    created=[]
    client = SimpleNamespace(descriptor=ServiceDescriptor(32123, 'a'*48, 'b'*64),
        create=lambda station: created.append(station) or {'id':'c'*48,
            'playback_url':'http://127.0.0.1:32123/media/'+'c'*48+'/'+'d'*48, 'mime_type':'audio/mpeg'})
    monkeypatch.setattr(runtime, '_service', lambda *a, **kw: client)
    route(runtime, mode='play', uuid='station-1', station=station_payload(Station('evil', 'Evil', 'https://evil', '', False)))
    assert browser.lookups == ['station-1'] and created == [STATION]
    assert browser.clicks == ['station-1'] and state.resolved[0][0]


def test_deeply_nested_history_profile_does_not_suppress_play_reporting(kodi, monkeypatch):
    runtime, state, profile = kodi
    browser = directory(monkeypatch, runtime)
    path = profile / 'history.json'
    malformed = ('[' * 2000 + '0' + ']' * 2000).encode()
    path.write_bytes(malformed)
    client = SimpleNamespace(descriptor=ServiceDescriptor(32123, 'a' * 48, 'b' * 64),
        create=lambda station: {'id': 'c' * 48,
            'playback_url': 'http://127.0.0.1:32123/media/' + 'c' * 48 + '/' + 'd' * 48,
            'mime_type': 'audio/mpeg'})
    monkeypatch.setattr(runtime, '_service', lambda *args, **kwargs: client)

    route(runtime, mode='play', uuid='station-1')

    assert state.resolved[0][0]
    assert browser.clicks == ['station-1']
    assert path.read_bytes() == malformed


def test_deeply_nested_recent_search_profile_does_not_suppress_results(kodi, monkeypatch):
    runtime, state, profile = kodi
    browser = directory(monkeypatch, runtime)
    path = profile / 'recent_searches.json'
    malformed = ('[' * 2000 + '0' + ']' * 2000).encode()
    path.write_bytes(malformed)

    route(runtime, mode='search', name='jazz')

    assert len(browser.searches) == 1
    assert state.items[0][1].label == STATION.name
    assert path.read_bytes() == malformed


def test_favorites_render_cached_order_without_directory_lookup(kodi, monkeypatch):
    from radio_ui import FavoriteStore, StationSummary
    runtime, state, profile = kodi
    browser = directory(monkeypatch, runtime)
    FavoriteStore(profile).add(StationSummary('z', 'Cached Z', city='Paris', codec='MP3', bitrate=128))
    FavoriteStore(profile).add(StationSummary('a', 'Cached A'))
    browser.by_uuid = lambda *a: (_ for _ in ()).throw(OSError('offline'))
    route(runtime, mode='favorites')
    assert [i.label for _,i,_ in state.items] == ['Cached Z', 'Cached A']
    assert state.items[0][1].label2 == 'Paris · MP3 128'
    assert browser.clicks == browser.searches == []


@pytest.mark.parametrize('mode', ['favorites', 'tag', 'countries', 'tags'])
def test_empty_listings_have_localized_message(kodi, monkeypatch, mode):
    runtime, state, _ = kodi
    browser = directory(monkeypatch, runtime)
    browser.search = lambda *a: []
    browser.tags = lambda *a: []
    browser.tags_page = lambda *a: ([], False)
    browser.country_entries = lambda: []
    route(runtime, mode=mode, tag='jazz')
    assert 'localized-30113' in state.messages
    assert state.items == [] and state.ended[-1]['succeeded']


@pytest.mark.parametrize('mode', ['setup', 'map'])
def test_future_ui_routes_return_to_listing_without_playback(kodi, monkeypatch, mode):
    runtime, state, _ = kodi
    browser = directory(monkeypatch, runtime)
    if mode == 'map': install_map_window(monkeypatch)
    route(runtime, mode=mode, uuid='station-1')
    assert state.ended == [{'succeeded': False, 'cacheToDisc': False}]
    assert state.items == state.resolved == browser.clicks == []
    assert browser.lookups == (['station-1'] if mode == 'map' else [])


def test_new_country_routes_use_iso_codes_and_page(kodi, monkeypatch):
    runtime, state, _ = kodi
    browser = directory(monkeypatch, runtime)
    browser.country_entries = lambda: [('Country %d'%i, 'US') for i in range(60)]
    route(runtime, mode='countries', offset=50)
    assert len(state.items) == 10
    assert parse_qs(urlsplit(state.items[0][0]).query) == {'mode':['country'], 'code':['US']}
    state.items.clear()
    route(runtime, mode='country', code='FR', offset=50)
    assert browser.country_page == ('FR', 50, 50)
    assert parse_qs(urlsplit(state.items[-1][0]).query) == {'mode':['country'], 'code':['FR'], 'offset':['100']}


@pytest.mark.parametrize('params', [dict(mode='tag',tag='a'*257),dict(mode='tag',tag='bad\n'),
    dict(mode='countries',offset=-1),dict(mode='countries',offset=10000001),
    dict(mode='country',code='France'),dict(mode='place',id='../bad')])
def test_invalid_routes_do_not_copy_untrusted_payload_to_retry(kodi, monkeypatch, params):
    runtime, state, _ = kodi
    browser = directory(monkeypatch, runtime)
    route(runtime, **params)
    assert 'localized-30012' in state.messages
    assert browser.searches == []
    assert all('station=' not in link and len(link)<1024 and '%0A' not in link for link,_,_ in state.items)


def test_place_local_radius_ranks_click_count_and_uses_saved_country(kodi, monkeypatch):
    from radio_ui import PlaceStore
    runtime, state, profile = kodi
    browser = directory(monkeypatch, runtime)
    place = PlaceStore(profile).save('Home', 0, 0, 25, country_code='FR')
    calls=[]
    stations = [Station(uuid, name, 'https://x.example/live', '', False, latitude=lat, longitude=0, click_count=clicks)
        for uuid,name,lat,clicks in [('z','Z',0,1),('b','A',0,5),('a','A',.1,5),('far','Far',40,99)]]
    browser.geographic = lambda code, offset, limit, near=None: calls.append((code,offset,limit)) or (stations, False)
    route(runtime, mode='place', id=place.place_id)
    assert [parse_qs(urlsplit(link).query)['uuid'][0] for link,_,_ in state.items] == ['a','b','z']
    assert calls == [('FR',0,50)] and browser.clicks == []


def test_place_scan_budget_and_continuation_do_not_claim_complete_empty(kodi, monkeypatch):
    from radio_ui import PlaceStore
    runtime, state, profile = kodi
    browser = directory(monkeypatch, runtime)
    place = PlaceStore(profile).save('Home', 0, 0, 25)
    calls=[]
    browser.geographic = lambda code, offset, limit, near=None: calls.append((code,offset,limit)) or ([], True)
    route(runtime, mode='place', id=place.place_id)
    assert calls == [('',0,50),('',50,50),('',100,50),('',150,50)]
    assert 'localized-30116' in state.messages and 'localized-30113' not in state.messages
    assert parse_qs(urlsplit(state.items[-1][0]).query) == {'mode':['place'], 'id':[place.place_id], 'offset':['200']}
    assert browser.clicks == []


def test_place_no_coordinates_reports_clear_message(kodi, monkeypatch):
    runtime, state, _ = kodi
    directory(monkeypatch, runtime)
    monkeypatch.setattr(runtime, 'PlaceStore', lambda profile: SimpleNamespace(list=lambda:[
        SimpleNamespace(place_id='old', latitude=None, longitude=None, country_code='')]))
    route(runtime, mode='place', id='old')
    assert 'localized-30114' in state.messages and state.items == []


def test_mode_precedes_legacy_action_and_cancellation_closes_listing(kodi, monkeypatch):
    from http_client import Cancelled
    runtime, state, _ = kodi
    browser = directory(monkeypatch,runtime)
    browser.tags=lambda *a: (_ for _ in ()).throw(Cancelled('cancelled'))
    route(runtime, mode='tags', action='settings')
    assert not getattr(state, 'settings_opened', False)
    assert state.items == [] and browser.clicks == []
    assert state.ended[-1] == {'succeeded':False,'cacheToDisc':False}
    assert 'localized-30013' in state.messages


@pytest.mark.parametrize('params', [dict(mode='tag', tag='jazz'), dict(mode='country', code='FR')])
def test_full_raw_page_with_malformed_station_retains_next_page(kodi, monkeypatch, params):
    from radio_browser import RadioBrowser
    runtime, state, _ = kodi
    browser = RadioBrowser()
    rows = [None] + [{'stationuuid': 'station-%d' % i, 'name': 'Radio %d' % i,
                      'url': 'https://radio.example/live'} for i in range(49)]
    monkeypatch.setattr(browser, '_json', lambda path, query: rows)
    monkeypatch.setattr(runtime, 'RadioBrowser', lambda cancel=None: browser)
    route(runtime, **params)
    assert len([entry for entry in state.items if not entry[2]]) == 49
    assert state.items[-1][1].label == 'localized-30005'
    continuation = parse_qs(urlsplit(state.items[-1][0]).query)
    assert continuation['offset'] == ['50'] and continuation['mode'] == [params['mode']]
    if params['mode'] == 'country':
        assert continuation['code'] == ['FR']
    else:
        assert continuation['tag'] == ['jazz']


def context_params(command):
    assert command.startswith('RunPlugin(plugin://plugin.audio.kodi_donor_radio?') and command.endswith(')')
    return {key: value[0] for key, value in parse_qs(urlsplit(command[10:-1]).query).items()}


def test_station_context_actions_are_uuid_only_and_favorite_state_is_current(kodi, monkeypatch):
    from radio_ui import FavoriteStore, StationSummary
    runtime, state, profile = kodi
    browser = directory(monkeypatch, runtime)
    browser.search = lambda *args: [STATION]
    route(runtime, mode='tag', tag='jazz')
    menus = state.items[0][1].context
    map_origin = 'plugin://plugin.audio.kodi_donor_radio?mode=tag&tag=jazz'
    assert [context_params(command) for _, command in menus] == [
        {'mode': 'play', 'uuid': 'station-1'}, {'mode': 'favorite_add', 'uuid': 'station-1'},
        {'mode': 'map', 'uuid': 'station-1', 'origin': map_origin},
        {'mode': 'station_info', 'uuid': 'station-1'},
        {'mode': 'vote', 'uuid': 'station-1'}]
    assert all(STATION.url not in command for _, command in menus)
    assert [label for label, _ in menus] == ['localized-30120', 'localized-30121', 'localized-30123', 'localized-30124', 'localized-30168']
    FavoriteStore(profile).add(StationSummary.from_station(STATION))
    state.items.clear()
    route(runtime, mode='favorites')
    assert context_params(state.items[0][1].context[1][1]) == {'mode':'favorite_remove','uuid':'station-1'}
    assert state.items[0][1].context[1][0] == 'localized-30122'
    assert browser.clicks == browser.lookups == []


def test_favorite_context_routes_save_safe_metadata_keep_order_and_remove_offline(kodi, monkeypatch):
    from radio_ui import FavoriteStore, StationSummary
    runtime, state, profile = kodi
    browser = directory(monkeypatch, runtime)
    store = FavoriteStore(profile)
    store.add(StationSummary('other', 'Other'))
    route(runtime, mode='favorite_add', uuid='station-1')
    route(runtime, mode='favorite_add', uuid='station-1')
    assert [s.station_uuid for s in store.list()] == ['other', 'station-1']
    assert 'radio.example' not in store.path.read_text()
    browser.by_uuid = lambda uuid: (_ for _ in ()).throw(OSError('offline'))
    route(runtime, mode='favorite_remove', uuid='station-1')
    assert [s.station_uuid for s in store.list()] == ['other']
    assert state.builtins == ['Container.Refresh'] * 3
    assert all(not ended['succeeded'] for ended in state.ended)
    assert state.items == state.resolved == browser.clicks == []


def test_place_context_routes_validate_confirm_and_refresh(kodi):
    from radio_ui import PlaceStore
    runtime, state, profile = kodi
    store = PlaceStore(profile)
    first = store.save('First', 1, 2, 25, make_default=True)
    second = store.save('Second', 3, 4, 50)
    route(runtime)
    assert [context_params(command) for _, command in state.items[0][1].context] == [
        {'mode':'place_default','id':first.place_id}, {'mode':'place_radius','id':first.place_id},
        {'mode':'place_remove','id':first.place_id}]
    state.items.clear()
    route(runtime, mode='place_default', id=second.place_id)
    assert [p.is_default for p in store.list()] == [False, True]
    state.dialog_choices = [2]
    route(runtime, mode='place_radius', id=second.place_id)
    assert store.list()[1].radius_km == pytest.approx(96.56064)
    before = store.path.read_bytes()
    state.dialog_choices = [-1]
    route(runtime, mode='place_radius', id=second.place_id)
    route(runtime, mode='place_remove', id=second.place_id)
    assert store.path.read_bytes() == before
    assert len(state.builtins) == 2
    state.remember = True
    route(runtime, mode='place_remove', id=second.place_id)
    assert [(p.name, p.is_default) for p in store.list()] == [('First', True)]
    assert state.builtins == ['Container.Refresh'] * 3
    assert len(state.confirmations) == 2
    assert state.items == state.resolved == []


def setup_directory(monkeypatch, runtime):
    browser = directory(monkeypatch, runtime)
    browser.geo_calls = []
    browser.country_entries = lambda: [('France', 'FR'), ('Japan', 'JP')]
    def geographic(code, offset, limit, near=None):
        browser.geo_calls.append((code, offset, limit))
        return [Station('paris', 'Paris Radio', 'https://secret.example/stream', 'MP3', False,
                        city='Paris', country='France', country_code='FR', latitude=48.8, longitude=2.3),
                Station('tokyo', 'Tokyo Radio', 'https://secret.example/stream', 'MP3', False,
                        city='Tokyo', country='Japan', country_code='JP', latitude=35.7, longitude=139.7)], False
    browser.geographic = geographic
    return browser


@pytest.mark.parametrize('choices,inputs', [
    ([-1], []), ([0, -1], []), ([1, 0], ['']), ([0, 0, -1], []),
    ([1, -1], []),
    ([0, 0, 0, -1], []), ([0, 0, 0, 1, -1], []),
    ([0, 0, 0, 1, 0, -1], []),
])
def test_setup_cancel_at_every_dialog_has_no_writes_refresh_or_playback(kodi, monkeypatch, choices, inputs):
    from radio_ui import PlaceStore
    runtime, state, profile = kodi
    store = PlaceStore(profile)
    store.save('Existing', 1, 2, 25, make_default=True)
    before = store.path.read_bytes()
    browser = setup_directory(monkeypatch, runtime)
    state.dialog_choices, state.dialog_inputs = choices, inputs
    player = runtime.xbmc.Player(); player.file = 'already-playing'; player.playing = True
    route(runtime, mode='setup')
    assert state.dialog_choices == [] and state.dialog_inputs == []
    assert store.path.read_bytes() == before
    assert state.builtins == state.items == state.resolved == browser.clicks == []
    assert player.file == 'already-playing' and player.playing
    assert state.ended == [{'succeeded':False, 'cacheToDisc':False}]


def test_setup_saves_multiple_valid_city_candidates_once_then_refreshes(kodi, monkeypatch):
    import radio_ui
    runtime, state, profile = kodi
    browser = setup_directory(monkeypatch, runtime)
    state.dialog_choices = [0, 0, 0, 1, 0, 1, 1, 0, 3, 1]
    state.dialog_inputs = ['Tokyo']
    calls = []
    real_replace = os.replace
    def replace(source, destination): calls.append(destination); real_replace(source, destination)
    monkeypatch.setattr(os, 'replace', replace)
    route(runtime, mode='setup')
    places = radio_ui.PlaceStore(profile).list()
    assert [(p.name, p.radius_km, p.country_code, p.is_default) for p in places] == [
        ('Paris', 40.2336, 'FR', True), ('Tokyo', 160.9344, 'JP', False)]
    assert len(calls) == 1
    assert 'secret.example' not in (profile / 'places.json').read_text()
    assert state.builtins == ['Container.Refresh']
    assert browser.geo_calls == [('FR', 0, 50), ('JP', 0, 50)]
    assert browser.clicks == browser.lookups == state.resolved == []


def test_guided_setup_preserves_pending_places_after_empty_country(kodi, monkeypatch):
    import radio_ui
    runtime, state, profile = kodi
    browser = setup_directory(monkeypatch, runtime)
    browser.country_entries = lambda: [('France', 'FR'), ('Japan', 'JP'), ('Spain', 'ES')]

    def geographic(code, offset, limit, near=None):
        browser.geo_calls.append((code, offset, limit))
        if code == 'FR':
            return [Station('paris', 'Paris Radio', 'https://secret.example/stream', 'MP3', False,
                            city='Paris', country='France', country_code='FR',
                            latitude=48.8, longitude=2.3)], False
        if code == 'ES':
            return [Station('madrid', 'Madrid Radio', 'https://secret.example/stream', 'MP3', False,
                            city='Madrid', country='Spain', country_code='ES',
                            latitude=40.4, longitude=-3.7)], False
        return [], False

    browser.geographic = geographic
    state.dialog_choices = [0, 0, 0, 0, 0, 0, 1, 0, 2, 0, 0, 1]

    route(runtime, mode='setup')

    places = radio_ui.PlaceStore(profile).list()
    assert [place.name for place in places] == ['Paris', 'Madrid']
    assert browser.geo_calls == [('FR', 0, 50), ('JP', 0, 50), ('ES', 0, 50)]
    assert 'localized-30139' in state.messages
    assert state.builtins == ['Container.Refresh']


def test_setup_uses_truthful_station_area_when_official_schema_has_no_city(kodi, monkeypatch):
    import radio_ui
    from radio_browser import RadioBrowser
    runtime, state, profile = kodi
    browser = setup_directory(monkeypatch, runtime)
    row = {'stationuuid': 'schema-station', 'name': 'Regional Radio',
           'url_resolved': 'https://radio.example/live', 'country': 'France',
           'countrycode': 'FR', 'state': 'Brittany', 'geo_lat': 48.1,
           'geo_long': -1.7, 'codec': 'MP3', 'hls': 0}
    parsed = RadioBrowser._stations([row])
    assert len(parsed) == 1 and parsed[0].city == '' and parsed[0].state == 'Brittany'
    browser.geographic = lambda *args, **kwargs: (parsed, False)
    state.dialog_choices = [0, 0, 0, 0, 1]
    route(runtime, mode='setup')
    places = radio_ui.PlaceStore(profile).list()
    assert places[0].name == 'localized-30153 · Brittany'
    assert places[0].country_code == 'FR' and state.builtins == ['Container.Refresh']


@pytest.mark.parametrize('station', [
    Station('none', 'Missing', 'https://x', '', False, city='City'),
    Station('lat', 'Invalid', 'https://x', '', False, city='City', latitude=91, longitude=0),
    Station('lon', 'Invalid', 'https://x', '', False, city='City', latitude=0, longitude=float('nan')),
    Station('nameless', 'No city', 'https://x', '', False, latitude=None, longitude=None),
])
def test_setup_rejects_candidates_without_valid_coordinates(kodi, monkeypatch, station):
    runtime, state, profile = kodi
    browser = setup_directory(monkeypatch, runtime)
    browser.geographic = lambda *args, **kwargs: ([station], False)
    state.dialog_choices = [1, 0]
    state.dialog_inputs = ['City']
    route(runtime, mode='setup')
    assert not (profile / 'places.json').exists()
    assert 'localized-30139' in state.messages
    assert state.builtins == browser.clicks == state.items == state.resolved == []


def test_setup_cities_are_deduplicated_matched_and_scan_is_bounded(kodi, monkeypatch):
    runtime, state, profile = kodi
    browser = setup_directory(monkeypatch, runtime)
    raw = browser.geographic('', 0, 50)[0]
    browser.geo_calls.clear()
    def geographic(code, offset, limit, near=None):
        browser.geo_calls.append((code, offset, limit)); return raw * 25, True
    browser.geographic = geographic
    state.dialog_choices, state.dialog_inputs = [1, 0, -1], ['Paris']
    route(runtime, mode='setup')
    assert len(browser.geo_calls) == 4
    assert all(call[0] == 'FR' for call in browser.geo_calls)
    assert state.selections[-1][1] == ['Paris · France (48.800, 2.300)']
    assert not (profile / 'places.json').exists()


def test_setup_candidates_merge_nearby_same_named_places_but_keep_distant_ones(kodi, monkeypatch):
    from threading import Event
    runtime, _, _ = kodi
    browser = setup_directory(monkeypatch, runtime)
    browser.geographic = lambda *_args, **kwargs: ([
        Station('paris-1', 'Paris One', 'https://secret.example/stream', 'MP3', False,
                city='Paris', country='France', country_code='FR',
                latitude=48.8401, longitude=2.3001),
        Station('paris-2', 'Paris Two', 'https://secret.example/stream', 'MP3', False,
                city='Paris', country='France', country_code='FR',
                latitude=48.841, longitude=2.301),
        Station('paris-3', 'Paris Three', 'https://secret.example/stream', 'MP3', False,
                city='Paris', country='France', country_code='FR',
                latitude=49.0, longitude=2.4),
    ], False)

    candidates = runtime._setup_candidates(browser, 'FR', '', Event())

    assert len(candidates) == 2
    assert candidates[0]['name'] == candidates[1]['name'] == 'Paris'
    assert (candidates[0]['latitude'], candidates[0]['longitude']) == (48.8401, 2.3001)
    assert (candidates[1]['latitude'], candidates[1]['longitude']) == (49.0, 2.4)


def test_guided_setup_uses_directory_error_when_country_list_is_empty(kodi, monkeypatch):
    runtime, state, profile = kodi
    browser = setup_directory(monkeypatch, runtime)
    browser.country_entries = lambda: []
    state.dialog_choices = [0]

    route(runtime, mode='setup')

    assert 'localized-30012' in state.messages
    assert 'localized-30139' not in state.messages
    assert not (profile / 'places.json').exists()


def test_setup_failure_after_pending_place_does_not_write_and_abort_is_respected(kodi, monkeypatch):
    runtime, state, profile = kodi
    browser = setup_directory(monkeypatch, runtime)
    real_geo = browser.geographic
    def geographic(*args, **kwargs):
        if browser.geo_calls: raise OSError('offline')
        return real_geo(*args)
    browser.geographic = geographic
    state.dialog_choices = [0, 0, 0, 1, 0, 1, 0]
    state.dialog_inputs = ['Tokyo']
    route(runtime, mode='setup')
    assert not (profile / 'places.json').exists()
    assert state.builtins == state.items == state.resolved == browser.clicks == []
    assert 'localized-30167' in state.messages


def test_settings_setup_action_and_guided_first_run_use_same_flow(kodi, monkeypatch):
    runtime, state, profile = kodi
    setup_directory(monkeypatch, runtime)
    settings = ET.parse(ADDON / 'resources/settings.xml')
    setting = settings.find(".//setting[@id='run_setup']")
    assert setting is not None and setting.get('type') == 'action'
    assert setting.findtext('data') == 'RunPlugin(plugin://plugin.audio.kodi_donor_radio/?mode=setup)'
    assert setting.find('control').attrib == {'type':'button','format':'action'}
    state.settings['guided_setup'] = True
    state.dialog_choices = [0, 0, 0, 1, 1]
    route(runtime)
    assert (profile / 'places.json').exists()
    assert state.builtins == ['Container.Refresh']
    assert state.items[0][1].label == 'Paris'
    state.dialog_choices = []
    route(runtime)
    assert state.items[0][1].label == 'Paris'


@pytest.mark.parametrize('failure_name', ['Cancelled', 'OSError'])
def test_guided_setup_cancel_or_offline_still_renders_root(kodi, monkeypatch, failure_name):
    runtime, state, _ = kodi
    state.settings['guided_setup'] = True
    failure = runtime.Cancelled if failure_name == 'Cancelled' else OSError
    monkeypatch.setattr(runtime, '_ui_transition', lambda *_args: (_ for _ in ()).throw(failure()))
    route(runtime)
    labels = [item.label for _, item, _ in state.items]
    assert 'localized-30111' in labels
    assert 'localized-30001' in labels
    assert state.ended == [{'succeeded': True, 'cacheToDisc': False}]


def test_cancelled_automatic_setup_is_offered_once_per_Kodi_session(kodi, monkeypatch):
    runtime, state, _ = kodi
    state.settings['guided_setup'] = True
    offered = []
    monkeypatch.setattr(runtime, '_ui_transition', lambda mode, *_args: offered.append(mode))

    route(runtime)
    route(runtime)

    assert offered == ['setup']
    assert state.window_properties['kodi_donor_radio.setup_offered'] == 'true'
    assert state.ended == [{'succeeded': True, 'cacheToDisc': False}] * 2


def test_station_info_uses_safe_cached_metadata_offline_without_clicks(kodi, monkeypatch):
    from radio_ui import FavoriteStore, StationSummary
    runtime, state, profile = kodi
    browser = directory(monkeypatch, runtime)
    FavoriteStore(profile).add(StationSummary('station-1','Station One',city='Paris',country='France',
                                           codec='MP3',tags='jazz',bitrate=128))
    browser.by_uuid = lambda *args: (_ for _ in ()).throw(OSError('offline'))
    route(runtime, mode='station_info', uuid='station-1')
    assert any('Station One' in message and 'Paris' in message and '128' in message for message in state.messages)
    assert state.items == state.resolved == browser.clicks == state.builtins == []


def test_station_info_lookup_is_cancellable_safe_and_not_playback(kodi, monkeypatch):
    runtime, state, _ = kodi
    browser = directory(monkeypatch, runtime)
    route(runtime, mode='station_info', uuid='station-1')
    assert browser.lookups == ['station-1']
    assert any('Station One' in message for message in state.messages)
    assert all('radio.example' not in message for message in state.messages)
    assert browser.clicks == state.resolved == []


@pytest.mark.parametrize('mode,params', [
    ('favorite_add', {'uuid':'fixture-30020'}), ('favorite_remove', {'uuid':'fixture-30020'}),
    ('station_info', {'uuid':'fixture-30020'}), ('map', {'uuid':'fixture-30020'}),
    ('favorite_add', {'uuid':'../bad'}), ('favorite_remove', {'uuid':'../bad'}),
    ('place_default', {'id':'../bad'}), ('place_radius', {'id':'missing'}), ('place_remove', {'id':'missing'})])
def test_action_routes_reject_unsafe_or_fixture_identity_without_listing_replacement(kodi, monkeypatch, mode, params):
    runtime, state, _ = kodi
    browser = directory(monkeypatch, runtime)
    route(runtime, mode=mode, **params)
    assert state.items == state.resolved == state.builtins == browser.lookups == browser.clicks == []
    assert state.ended == [{'succeeded':False,'cacheToDisc':False}]
    assert 'localized-30167' in state.messages


def playback_client(runtime, monkeypatch):
    class Client:
        descriptor = ServiceDescriptor(12345, 'a'*48, 'b'*64)
        def create(self, station):
            return {'id':'c'*48,'playback_url':'http://127.0.0.1:12345/media/'+'c'*48+'/'+'d'*48,
                    'mime_type':'audio/mpeg'}
    monkeypatch.setattr(runtime, '_service', lambda *args: Client())


def test_deliberate_play_marks_favorite_timestamp_and_context_play_works_without_handle(kodi, monkeypatch):
    from radio_ui import FavoriteStore, StationSummary
    runtime, state, profile = kodi
    browser = directory(monkeypatch, runtime)
    store = FavoriteStore(profile)
    store.add(StationSummary.from_station(STATION))
    playback_client(runtime, monkeypatch)
    runtime.run_plugin(['plugin://plugin.audio.kodi_donor_radio','-1','?mode=play&uuid=station-1'])
    assert len(state.players) == 1 and state.players[0].playing
    assert state.players[0].file.startswith('http://127.0.0.1:12345/media/')
    assert (profile / 'playback-start.lock').is_file()
    assert store.list()[0].last_played
    assert state.resolved == state.ended == []
    assert browser.clicks == ['station-1']


def test_failed_play_and_map_selection_do_not_mark_favorite_played(kodi, monkeypatch):
    from radio_ui import FavoriteStore, StationSummary
    runtime, state, profile = kodi
    browser = directory(monkeypatch, runtime)
    install_map_window(monkeypatch)
    store = FavoriteStore(profile)
    store.add(StationSummary.from_station(STATION))
    route(runtime, mode='map', uuid='station-1')
    assert store.list()[0].last_played == ''
    monkeypatch.setattr(runtime,'_service',lambda *args: (_ for _ in ()).throw(OSError('offline')))
    route(runtime, mode='play', uuid='station-1')
    assert store.list()[0].last_played == ''
    assert browser.clicks == []


def test_setup_abort_at_final_save_and_progress_cancel_leave_existing_file_untouched(kodi, monkeypatch):
    from radio_ui import PlaceStore
    runtime, state, profile = kodi
    store = PlaceStore(profile)
    store.save('Existing', 0, 0, 10)
    before = store.path.read_bytes()
    setup_directory(monkeypatch, runtime)
    state.dialog_choices = [0, 0, 0, 1, 1]
    def abort_on_save():
        if len(state.selections) == 5: state.abort = True
    state.on_select = abort_on_save
    route(runtime, mode='setup')
    assert state.dialog_choices == []
    assert store.path.read_bytes() == before
    assert state.builtins == state.items == state.resolved == []
    state.abort, state.cancel, state.on_select = False, True, None
    state.dialog_choices = [0]
    route(runtime, mode='setup')
    assert store.path.read_bytes() == before
    assert state.builtins == state.items == state.resolved == []


def test_favorite_lookup_identity_mismatch_never_saves_or_shows_wrong_station(kodi, monkeypatch):
    runtime, state, profile = kodi
    browser = directory(monkeypatch, runtime)
    browser.by_uuid = lambda uuid: Station('wrong', 'Wrong', 'https://x', '', False)
    route(runtime, mode='favorite_add', uuid='station-1')
    route(runtime, mode='station_info', uuid='station-1')
    assert not (profile / 'favorites.json').exists()
    assert state.items == state.resolved == state.builtins == browser.clicks == []
    assert not any('Wrong' in message for message in state.messages)


def test_settings_setup_button_closes_settings_before_native_dialogs():
    settings = ET.parse(ADDON / 'resources/settings.xml')
    assert settings.findtext(".//setting[@id='run_setup']/control/close") == 'true'


def test_ordinary_play_timestamps_favorite_and_profile_failure_cannot_revoke_play(kodi, monkeypatch):
    from radio_ui import FavoriteStore, StationSummary
    runtime, state, profile = kodi
    browser = directory(monkeypatch, runtime)
    store = FavoriteStore(profile)
    store.add(StationSummary.from_station(STATION))
    playback_client(runtime, monkeypatch)
    route(runtime, mode='play', uuid='station-1')
    stamp = store.list()[0].last_played
    assert stamp and state.resolved[-1][0]
    def fail(*args): raise OSError('disk unavailable')
    monkeypatch.setattr(FavoriteStore, 'mark_played', fail)
    route(runtime, mode='play', uuid='station-1')
    assert state.resolved[-1][0] and store.list()[0].last_played == stamp
    from radio_ui import HistoryStore
    assert HistoryStore(profile).list()[0].play_count == 2
    assert browser.clicks == ['station-1', 'station-1']
    assert 'localized-30011' not in state.messages


def test_setup_from_runplugin_without_directory_handle_saves_and_only_refreshes(kodi, monkeypatch):
    from radio_ui import PlaceStore
    runtime, state, profile = kodi
    setup_directory(monkeypatch, runtime)
    state.dialog_choices = [0, 0, 0, 1, 1]
    runtime.run_plugin(['plugin://plugin.audio.kodi_donor_radio/', '-1', '?mode=setup'])
    assert [p.name for p in PlaceStore(profile).list()] == ['Paris']
    assert state.builtins == ['Container.Refresh']
    assert state.contents == state.ended == state.resolved == state.items == []


@pytest.mark.parametrize('choice,expected_km', [
    (0, 16.09344), (1, 40.2336), (2, 96.56064), (3, 160.9344), (4, 402.336),
])
def test_place_radius_displays_miles_and_converts_selection_for_store(kodi, choice, expected_km):
    from radio_ui import PlaceStore
    runtime, state, profile = kodi
    store = PlaceStore(profile)
    place = store.save('Home', 0, 0, 10)
    state.dialog_choices = [choice]
    route(runtime, mode='place_radius', id=place.place_id)
    assert state.selections == [('localized-30135', [
        '10 localized-30136', '25 localized-30136', '60 localized-30136',
        '100 localized-30136', '250 localized-30136'])]
    assert store.list()[0].radius_km == pytest.approx(expected_km)
    assert state.builtins == ['Container.Refresh']


def test_radius_unit_translation_is_miles():
    strings = (ADDON / 'resources/language/resource.language.en_gb/strings.po').read_text()
    entries = dict(re.findall(r'^msgctxt "#(\d+)"\nmsgid (".*")(?:\n|$)', strings, re.MULTILINE))
    assert json.loads(entries['30136']) == 'miles'


def test_submitted_search_persists_once_and_pagination_preserves_timestamp(kodi, monkeypatch):
    from radio_ui import RecentSearchStore
    runtime, state, profile = kodi
    directory(monkeypatch, runtime)
    state.input = ' Jazz '
    runtime.run_plugin(['plugin://plugin.audio.kodi_donor_radio', '-1', '?mode=search'])
    assert not (profile / 'recent_searches.json').exists()
    route(runtime, mode='search', name=' Jazz ')
    records = RecentSearchStore(profile).list()
    assert len(records) == 1 and (records[0].query, records[0].scope) == (' Jazz ', 'name')
    assert records[0].timestamp
    before = (profile / 'recent_searches.json').read_bytes()
    route(runtime, mode='search', name=' Jazz ', offset=50)
    assert (profile / 'recent_searches.json').read_bytes() == before
    route(runtime, mode='search', name='rock')
    assert [r.query for r in RecentSearchStore(profile).list()] == ['rock', ' Jazz ']


@pytest.mark.parametrize('query', ['', '   '])
def test_blank_search_does_not_enter_recent_searches(kodi, monkeypatch, query):
    runtime, state, profile = kodi
    directory(monkeypatch, runtime)
    state.input = query
    route(runtime, mode='search')
    assert not (profile / 'recent_searches.json').exists()


def test_recent_search_profile_error_does_not_hide_results(kodi, monkeypatch):
    runtime, state, profile = kodi
    directory(monkeypatch, runtime)
    (profile / 'recent_searches.json').write_text('invalid')
    route(runtime, mode='search', name='jazz')
    assert any(item.label == 'Station One' for _, item, _ in state.items)
    assert state.ended[-1]['succeeded']
    assert (profile / 'recent_searches.json').read_text() == 'invalid'


@pytest.mark.parametrize('handle', ['7', '-1'])
def test_resolved_real_plays_persist_history_even_without_favorite(kodi, monkeypatch, handle):
    from radio_ui import HistoryStore
    runtime, state, profile = kodi
    browser = directory(monkeypatch, runtime)
    playback_client(runtime, monkeypatch)
    for _ in range(2):
        runtime.run_plugin(['plugin://plugin.audio.kodi_donor_radio', handle, '?mode=play&uuid=station-1'])
    records = HistoryStore(profile).list()
    assert len(records) == 1
    assert (records[0].station_uuid, records[0].play_count) == ('station-1', 2)
    assert records[0].last_played
    assert browser.clicks == ['station-1', 'station-1']
    assert not (profile / 'favorites.json').exists()


def test_history_profile_error_cannot_revoke_play_or_click_reporting(kodi, monkeypatch):
    runtime, state, profile = kodi
    browser = directory(monkeypatch, runtime)
    playback_client(runtime, monkeypatch)
    (profile / 'history.json').write_text('invalid')
    route(runtime, mode='play', uuid='station-1')
    assert len(state.resolved) == 1 and state.resolved[0][0]
    assert browser.clicks == ['station-1']
    assert 'localized-30011' not in state.messages
    assert (profile / 'history.json').read_text() == 'invalid'


def test_failed_resolution_and_fixture_play_do_not_enter_history(kodi, monkeypatch):
    runtime, state, profile = kodi
    browser = directory(monkeypatch, runtime)
    playback_client(runtime, monkeypatch)
    client = runtime._service()
    client.stop = lambda *_args: None
    monkeypatch.setattr(runtime, '_service', lambda *args: client)
    def fail(*args): raise OSError('resolution failed')
    monkeypatch.setattr(runtime.xbmcplugin, 'setResolvedUrl', fail)
    with pytest.raises(OSError):
        route(runtime, mode='play', uuid='station-1')
    assert not (profile / 'history.json').exists()
    assert browser.clicks == []
    monkeypatch.setattr(runtime.xbmcplugin, 'setResolvedUrl', lambda h, success, item: state.resolved.append((success, item)))
    monkeypatch.setattr(runtime, '_fixture_station', lambda _: Station('fixture-1', 'Fixture', 'http://127.0.0.1:12345/live', '', False))
    route(runtime, mode='play_fixture', id='fixture-1')
    assert state.resolved[-1][0]
    assert not (profile / 'history.json').exists()
    assert browser.clicks == []


def test_fixture_launch_shutdown_cancels_without_modal_error(kodi, monkeypatch):
    runtime, state, _ = kodi
    station = Station('fixture-30174', 'Fixture', 'http://127.0.0.1:18789/source/live/index.m3u8', 'AAC', True)
    monkeypatch.setattr(runtime, '_fixture_station', lambda _identifier: station)
    monkeypatch.setattr(runtime, 'ad_settings', lambda: SimpleNamespace(enabled=True, preroll=True, midroll=False))
    monkeypatch.setattr(runtime, '_inputstream_version', lambda _addon_id: '22.2.10')
    cancelled = []
    class Client:
        def reserve_fixture_launch(self, _uuid):
            state.abort = True
            return 'a' * 48
        def cancel_fixture_launch(self, nonce): cancelled.append(nonce)
    monkeypatch.setattr(runtime, '_service', lambda *args, **kwargs: Client())

    route(runtime, mode='launch_fixture', id=station.uuid)

    assert 'localized-30011' not in state.messages
    assert cancelled == ['a' * 48]


@pytest.mark.parametrize('store_name,mode', [('HistoryStore', 'play'), ('RecentSearchStore', 'search')])
def test_profile_disk_failure_does_not_block_requested_action(kodi, monkeypatch, store_name, mode):
    from radio_ui import HistoryStore, RecentSearchStore
    runtime, state, profile = kodi
    browser = directory(monkeypatch, runtime)
    playback_client(runtime, monkeypatch)
    store_type = HistoryStore if store_name == 'HistoryStore' else RecentSearchStore
    def fail(*args): raise OSError('disk full')
    monkeypatch.setattr(store_type, '_write', fail)
    route(runtime, mode=mode, uuid='station-1', name='jazz')
    if mode == 'play':
        assert len(state.resolved) == 1 and state.resolved[0][0]
        assert browser.clicks == ['station-1']
    else:
        assert any(item.label == 'Station One' for _, item, _ in state.items)
        assert state.ended[-1]['succeeded']
    assert not (profile / store_type.filename).exists()


@pytest.mark.parametrize('mode', ['countries', 'tags'])
def test_directory_cache_taxonomy_reuses_then_expires(kodi, monkeypatch, mode):
    runtime, state, profile = kodi
    import radio_ui
    now = [1000000.0]
    monkeypatch.setattr(runtime, 'DirectoryCacheStore', lambda path: radio_ui.DirectoryCacheStore(path, clock=lambda: now[0]), raising=False)
    browser = directory(monkeypatch, runtime)
    calls = []
    if mode == 'countries':
        def fetch(): calls.append(1); return [('Canada', 'CA')]
        browser.country_entries = fetch
    else:
        def fetch(offset, limit): calls.append(offset); return ['jazz'], True
        browser.tags_page = fetch
    route(runtime, mode=mode)
    route(runtime, mode=mode)
    assert len(calls) == 1
    if mode == 'tags': assert 'offset=50' in state.items[-1][0]
    now[0] += 7 * 86400
    route(runtime, mode=mode)
    assert len(calls) == 2


def test_directory_cache_hit_does_not_show_network_progress_ui(kodi, monkeypatch):
    import radio_ui
    runtime, state, profile = kodi
    radio_ui.DirectoryCacheStore(profile).put('countries', 'all', [('Canada', 'CA')])
    directory(monkeypatch, runtime)
    original = runtime._operation
    def operation(function, monitor, cancel, cleanup=None, show_progress=True):
        if show_progress:
            pytest.fail('fresh cache should not start network progress UI')
        return original(function, monitor, cancel, cleanup, show_progress)
    monkeypatch.setattr(runtime, '_operation', operation)

    route(runtime, mode='countries')

    assert state.items[0][1].label == 'Canada'


def test_operation_without_progress_does_not_touch_uncreated_dialog(kodi):
    runtime, _, _ = kodi
    monitor = runtime.xbmc.Monitor()
    cancel = threading.Event()
    assert runtime._operation(lambda: 'cached', monitor, cancel, show_progress=False) == 'cached'


def test_directory_cache_place_identity_stale_and_safe_rows(kodi, monkeypatch):
    from dataclasses import replace
    import radio_ui
    runtime, state, profile = kodi
    now = [1000000.0]
    monkeypatch.setattr(runtime, 'DirectoryCacheStore', lambda path: radio_ui.DirectoryCacheStore(path, clock=lambda: now[0]), raising=False)
    store = radio_ui.PlaceStore(profile)
    place = store.save('Home', 0, 0, 25)
    other = store.save('Other', 0, 0, 25)
    browser = directory(monkeypatch, runtime)
    calls = []
    def fetch(code, offset, limit, near=None):
        calls.append(offset)
        return [replace(STATION, latitude=0, longitude=0)], True
    browser.geographic = fetch
    route(runtime, mode='place', id=place.place_id)
    route(runtime, mode='place', id=place.place_id)
    assert calls == [0]
    route(runtime, mode='place', id=other.place_id)
    route(runtime, mode='place', id=place.place_id, offset=50)
    store.set_radius(place.place_id, 60)
    route(runtime, mode='place', id=place.place_id)
    assert calls == [0, 0, 50, 0]
    now[0] += 86400
    browser.geographic = lambda *args, **kwargs: (_ for _ in ()).throw(OSError('offline'))
    state.items.clear()
    route(runtime, mode='place', id=place.place_id)
    assert state.items[0][1].label == 'Station One'
    assert 'offset=50' in state.items[-1][0]
    data = (profile / 'directory_cache.json').read_text()
    assert STATION.url not in data and '"url"' not in data
    assert all(type(row) is radio_ui.StationSummary for entry in radio_ui.DirectoryCacheStore(profile, clock=lambda: now[0]).list() for row in entry.rows)


def test_directory_cache_map_exact_view_country_and_stale(kodi, monkeypatch):
    from dataclasses import replace
    from radio_map import MapView
    import radio_ui
    runtime, state, profile = kodi
    now = [1000000.0]
    monkeypatch.setattr(runtime, 'DirectoryCacheStore', lambda path: radio_ui.DirectoryCacheStore(path, clock=lambda: now[0]), raising=False)
    browser = directory(monkeypatch, runtime)
    calls = []
    def fetch(code, offset, limit, near=None): calls.append(code); return [replace(STATION, latitude=0, longitude=0)], False
    browser.geographic = fetch
    opened = install_map_window(monkeypatch)
    view = [MapView(10, -10, -20, 20, 1000, 650)]
    monkeypatch.setattr(runtime, '_map_view', lambda **kwargs: view[0])
    radio_ui.PlaceStore(profile).save('Home', 0, 0, 25, country_code='CA')
    route(runtime, mode='map'); route(runtime, mode='map')
    assert calls == ['CA']
    for changed in [MapView(11, -10, -20, 20, 1000, 650),
                    MapView(11, -11, -20, 20, 1000, 650),
                    MapView(11, -11, -21, 20, 1000, 650),
                    MapView(11, -11, -21, 21, 1000, 650),
                    MapView(11, -11, -21, 21, 999, 650),
                    MapView(11, -11, -21, 21, 999, 649)]:
        view[0] = changed
        route(runtime, mode='map')
    assert calls == ['CA'] * 7
    store = radio_ui.PlaceStore(profile)
    store.remove(store.list()[0].place_id)
    store.save('Home', 0, 0, 25, country_code='FR')
    route(runtime, mode='map')
    assert calls == ['CA'] * 7 + ['FR']
    now[0] += 86400
    browser.geographic = lambda *args, **kwargs: (_ for _ in ()).throw(OSError('offline'))
    route(runtime, mode='map')
    assert opened[-1].kwargs['stations'][0].name == 'Station One'


def test_directory_cache_search_survives_reload_without_profile_results_and_play_resolves(kodi, monkeypatch):
    runtime, state, profile = kodi
    browser = directory(monkeypatch, runtime)
    route(runtime, mode='search', name='jazz')
    runtime = importlib.reload(runtime)
    monkeypatch.setattr(runtime, 'RadioBrowser', lambda cancel=None: browser)
    route(runtime, mode='search', name='jazz')
    assert len(browser.searches) == 1
    assert state.window_properties
    for path in profile.glob('*.json'):
        assert 'Station One' not in path.read_text() and STATION.url not in path.read_text()
    monkeypatch.setattr(runtime, '_service', lambda *args: (_ for _ in ()).throw(OSError('offline')))
    route(runtime, mode='play', uuid=STATION.uuid)
    assert browser.lookups == ['station-1']


@pytest.mark.parametrize('broken', ['{bad', '[1]', 'x' * (512 * 1024 + 1)], ids=['json', 'schema', 'oversized'])
def test_directory_cache_invalid_search_property_is_removed(kodi, monkeypatch, broken):
    runtime, state, profile = kodi
    browser = directory(monkeypatch, runtime)
    state.window_properties['kodi_donor_radio.search_pages'] = broken
    route(runtime, mode='search', name='jazz')
    assert len(browser.searches) == 1
    assert state.window_properties['kodi_donor_radio.search_pages'] != broken


def test_directory_cache_search_evicts_oldest_and_bounds_bytes(kodi, monkeypatch):
    runtime, state, profile = kodi
    browser = directory(monkeypatch, runtime)
    browser.search_page = lambda *args: ([STATION], False)
    for index in range(66): route(runtime, mode='search', name='query-%d' % index)
    payload = state.window_properties['kodi_donor_radio.search_pages']
    document = json.loads(payload)
    assert len(document['pages']) == 64
    assert len(payload.encode('utf-8')) <= 512 * 1024
    browser.search_page = lambda *args: (_ for _ in ()).throw(OSError('offline'))
    state.items.clear()
    route(runtime, mode='search', name='query-65')
    assert state.items[0][1].label == 'Station One'
    state.items.clear()
    route(runtime, mode='search', name='query-0')
    assert state.items[0][1].label == 'localized-30006'


def test_directory_cache_search_expires_and_uses_stale_page_on_fetch_failure(kodi, monkeypatch):
    from types import SimpleNamespace
    runtime, state, _profile = kodi
    browser = directory(monkeypatch, runtime)
    now = [1000.0]
    monkeypatch.setattr(runtime, 'time', SimpleNamespace(time=lambda: now[0]))
    browser.search_page = lambda *args: ([STATION], True)

    route(runtime, mode='search', name='jazz')
    property_name = 'kodi_donor_radio.search_pages'
    document = json.loads(state.window_properties[property_name])
    assert document['version'] == 2
    initial = document['pages'][0]
    assert initial['stored_at'] == 1000.0

    now[0] += 86401
    browser.search_page = lambda *args: (_ for _ in ()).throw(OSError('offline'))
    state.items.clear()
    route(runtime, mode='search', name='jazz')

    assert state.items[0][1].label == 'Station One'
    stale = json.loads(state.window_properties[property_name])['pages'][0]
    assert stale['stored_at'] == 1000.0

    browser.search_page = lambda *args: ([], False)
    route(runtime, mode='search', name='jazz')
    refreshed = json.loads(state.window_properties[property_name])['pages'][0]
    assert refreshed['stored_at'] == now[0]
    assert refreshed['more'] is False


def test_directory_cache_search_unrepresentably_future_timestamp_falls_back(kodi, monkeypatch):
    runtime, state, _profile = kodi
    browser = directory(monkeypatch, runtime)
    browser.search_page = lambda *args: ([STATION], True)
    route(runtime, mode='search', name='jazz')
    property_name = 'kodi_donor_radio.search_pages'
    document = json.loads(state.window_properties[property_name])
    document['pages'][0]['stored_at'] = 10 ** 400
    state.window_properties[property_name] = json.dumps(document)

    browser.search_page = lambda *args: (_ for _ in ()).throw(OSError('offline'))
    state.items.clear()
    route(runtime, mode='search', name='jazz')

    assert state.items[0][1].label == 'Station One'


def test_directory_cache_storage_errors_do_not_hide_live_results(kodi, monkeypatch):
    runtime, state, profile = kodi
    directory(monkeypatch, runtime)
    (profile / 'directory_cache.json').write_text('{bad')
    route(runtime, mode='countries')
    assert state.items[0][1].label == 'Canada'


def test_directory_cache_search_byte_limit_evicts_before_page_limit(kodi, monkeypatch):
    from dataclasses import replace
    runtime, state, profile = kodi
    browser = directory(monkeypatch, runtime)
    browser.search_page = lambda *args: ([replace(STATION, uuid='station-%d' % i,
        name='é' * 512, tags='é' * 1024) for i in range(50)], True)
    for index in range(10): route(runtime, mode='search', name='large-%d' % index)
    raw = state.window_properties['kodi_donor_radio.search_pages']
    assert len(raw.encode('utf-8')) <= 512 * 1024
    assert 0 < len(json.loads(raw)['pages']) < 10
    assert STATION.url not in raw and '"url"' not in raw


@pytest.mark.parametrize('mode', ['countries', 'tags', 'place', 'map'])
def test_directory_cache_cancelled_fetch_never_returns_stale(kodi, monkeypatch, mode):
    from dataclasses import replace
    import radio_ui
    runtime, state, profile = kodi
    now = [1000000.0]
    monkeypatch.setattr(runtime, 'DirectoryCacheStore', lambda path: radio_ui.DirectoryCacheStore(path, clock=lambda: now[0]))
    browser = directory(monkeypatch, runtime)
    browser.geographic = lambda *args, **kwargs: ([replace(STATION, latitude=0, longitude=0)], False)
    browser.tags_page = lambda *args: (['jazz'], False)
    opened = install_map_window(monkeypatch)
    place = radio_ui.PlaceStore(profile).save('Home', 0, 0, 25)
    params = dict(mode=mode, **({'id': place.place_id} if mode == 'place' else {}))
    route(runtime, **params)
    now[0] += 8 * 86400
    state.items.clear()
    state.cancel = True
    route(runtime, **params)
    assert not state.items
    if mode == 'map': assert len(opened) == 1


@pytest.mark.parametrize('error', [OSError, ValueError, TypeError])
def test_directory_cache_write_failure_keeps_live_page(kodi, monkeypatch, error):
    runtime, state, profile = kodi
    directory(monkeypatch, runtime)
    def fail(*args, **kwargs): raise error('cache unavailable')
    monkeypatch.setattr(runtime.DirectoryCacheStore, 'put', fail)
    route(runtime, mode='countries')
    assert state.items[0][1].label == 'Canada'


def test_directory_cache_invalid_search_rows_removed_even_if_offline(kodi, monkeypatch):
    runtime, state, profile = kodi
    browser = directory(monkeypatch, runtime)
    route(runtime, mode='search', name='jazz')
    document = json.loads(state.window_properties['kodi_donor_radio.search_pages'])
    document['pages'][0]['rows'][0]['url'] = STATION.url
    state.window_properties['kodi_donor_radio.search_pages'] = json.dumps(document)
    browser.search_page = lambda *args: (_ for _ in ()).throw(OSError('offline'))
    route(runtime, mode='search', name='jazz')
    assert 'kodi_donor_radio.search_pages' not in state.window_properties


def test_directory_cache_deeply_nested_profile_is_ignored(kodi, monkeypatch):
    runtime, state, profile = kodi
    directory(monkeypatch, runtime)
    (profile / 'directory_cache.json').write_text('[' * 2000 + '0' + ']' * 2000)
    route(runtime, mode='countries')
    assert state.items[0][1].label == 'Canada'


@pytest.mark.parametrize('method', ['__init__', 'getProperty', 'setProperty', 'clearProperty'])
@pytest.mark.parametrize('failure', [OSError, RuntimeError])
def test_directory_cache_property_errors_keep_live_search_rows(kodi, monkeypatch, method, failure):
    runtime, state, profile = kodi
    browser = directory(monkeypatch, runtime)
    if method == 'clearProperty':
        state.window_properties['kodi_donor_radio.search_pages'] = '{bad'
    def fail(*args): raise failure('window unavailable')
    monkeypatch.setattr(runtime.xbmcgui.Window, method, fail)
    route(runtime, mode='search', name='jazz')
    assert state.items[0][1].label == 'Station One'
    assert len(browser.searches) == 1


def test_directory_cache_malformed_tags_round_trip_offline_with_raw_continuation(kodi, monkeypatch):
    runtime, state, profile = kodi
    browser = directory(monkeypatch, runtime)
    browser.tags_page = lambda *args: (['jazz', 'x' * 257, 'bad\x01tag', '', 'news'], True)
    route(runtime, mode='tags')
    state.items.clear()
    browser.tags_page = lambda *args: (_ for _ in ()).throw(OSError('offline'))
    route(runtime, mode='tags')
    assert [item.label for _, item, _ in state.items] == ['jazz', 'news', 'localized-30005']
    assert 'offset=50' in state.items[-1][0]
    assert runtime.DirectoryCacheStore(profile).get('tags', '[0]', 60).continuation is True


def test_directory_cache_contended_write_remains_cancellable(kodi, monkeypatch):
    from playback_arbiter import profile_file_lock
    runtime, state, profile = kodi
    directory(monkeypatch, runtime)
    entered, completed = threading.Event(), threading.Event()
    original = runtime.DirectoryCacheStore.put
    def put(self, *args, **kwargs):
        entered.set()
        try: return original(self, *args, **kwargs)
        finally: completed.set()
    monkeypatch.setattr(runtime.DirectoryCacheStore, 'put', put)
    state.action = lambda monitor: setattr(state, 'abort', True) if entered.is_set() else None
    # A watchdog releases the lock on the unfixed implementation, ensuring RED
    # is an assertion failure instead of leaving the test process deadlocked.
    with profile_file_lock(profile / '.directory_cache.json.lock'):
        finished = threading.Event()
        errors = []
        def browse():
            try: route(runtime, mode='countries')
            except Exception as error: errors.append(error)
            finally: finished.set()
        worker = threading.Thread(target=browse, daemon=True)
        worker.start()
        assert entered.wait(1)
        responsive = finished.wait(1)
    worker.join(2)
    assert completed.wait(2)
    assert not errors
    assert responsive, 'directory write blocked cancellation while cache lock was held'
    assert not state.items
    assert state.ended[-1]['succeeded'] is False


def test_directory_cache_mid_fetch_cancel_does_not_render_stale(kodi, monkeypatch):
    import radio_ui
    runtime, state, profile = kodi
    now = [1000000.0]
    monkeypatch.setattr(runtime, 'DirectoryCacheStore', lambda path: radio_ui.DirectoryCacheStore(path, clock=lambda: now[0]))
    browser = directory(monkeypatch, runtime)
    route(runtime, mode='countries')
    now[0] += 8 * 86400
    entered, release = threading.Event(), threading.Event()
    def fetch():
        entered.set()
        release.wait(2)
        raise OSError('offline')
    browser.country_entries = fetch
    state.items.clear()
    state.action = lambda monitor: setattr(state, 'cancel', True) if entered.is_set() else None
    try:
        route(runtime, mode='countries')
        assert entered.is_set()
        assert not state.items
        assert state.ended[-1]['succeeded'] is False
    finally:
        release.set()


def test_directory_cache_slow_profile_read_remains_cancellable(kodi, monkeypatch):
    runtime, state, profile = kodi
    browser = directory(monkeypatch, runtime)
    entered, release, completed = threading.Event(), threading.Event(), threading.Event()
    def get(*args, **kwargs):
        entered.set()
        try: release.wait(2)
        finally: completed.set()
        return None
    monkeypatch.setattr(runtime.DirectoryCacheStore, 'get', get)
    state.action = lambda monitor: setattr(state, 'abort', True) if entered.is_set() else None
    try:
        route(runtime, mode='countries')
        assert entered.is_set()
        assert not completed.is_set()
        assert not state.items
        assert state.ended[-1]['succeeded'] is False
    finally:
        release.set()
        assert completed.wait(1)


def test_favorite_refresh_local_listing_finishes_before_once_per_session_schedule(kodi, monkeypatch):
    from radio_ui import FavoriteStore, StationSummary
    runtime, state, profile = kodi
    FavoriteStore(profile).add(StationSummary('a', 'Saved offline'))
    browser = directory(monkeypatch, runtime)
    browser.by_uuids = lambda *args: pytest.fail('listing performed directory lookup')
    scheduled = []
    def execute(command):
        assert state.items[0][1].label == 'Saved offline'
        assert state.ended[-1]['succeeded'] is True
        scheduled.append(command)
    monkeypatch.setattr(runtime.xbmc, 'executebuiltin', execute)
    route(runtime, mode='favorites')
    runtime = importlib.reload(runtime)
    monkeypatch.setattr(runtime, 'RadioBrowser', lambda cancel=None: browser)
    route(runtime, mode='favorites')
    assert scheduled == ['RunPlugin(plugin://plugin.audio.kodi_donor_radio?mode=favorites_refresh)']
    assert not state.messages and not state.notifications
    assert {p.name for p in profile.glob('*.json')} == {'favorites.json'}


def test_favorite_refresh_batches_atomic_display_update_and_missing_retained(kodi, monkeypatch):
    from dataclasses import replace
    from radio_ui import FavoriteStore, StationSummary
    runtime, state, profile = kodi
    store = FavoriteStore(profile)
    # One atomic seed keeps the fixture about behavior, not 101 fsync calls.
    records = [StationSummary('s-%d' % i, 'Saved %d' % i,
               last_played='2026-10-23T12:00:00Z') for i in range(101)]
    store._write(records)
    route(runtime, mode='favorites')
    state.builtins.clear()
    state.items.clear(); state.ended.clear(); state.contents.clear()
    browser = directory(monkeypatch, runtime)
    batches = []
    def fetch(ids):
        assert store.list() == records
        batches.append(ids)
        return [replace(STATION, uuid=key, name='New ' + key) for key in ids if key != 's-1']
    browser.by_uuids = fetch
    monkeypatch.setattr(runtime.xbmc, 'getInfoLabel', lambda label: 'plugin://plugin.audio.kodi_donor_radio/?mode=favorites&offset=50', raising=False)
    runtime.run_plugin(['plugin://plugin.audio.kodi_donor_radio', '-1', '?mode=favorites_refresh'])
    assert batches == [[r.station_uuid for r in records[:50]],
                       [r.station_uuid for r in records[50:100]], ['s-100']]
    result = store.list()
    assert [r.station_uuid for r in result] == [r.station_uuid for r in records]
    assert result[0].name == 'New s-0' and result[1] == records[1] and result[-1].name == 'New s-100'
    assert all(r.last_played == '2026-10-23T12:00:00Z' for r in result)
    assert STATION.url not in store.path.read_text() and '"url"' not in store.path.read_text()
    assert state.builtins == ['Container.Refresh']
    assert not state.items and not state.ended and not state.contents
    assert not state.messages and not state.notifications
    route(runtime, mode='favorites')
    assert state.builtins == ['Container.Refresh']


def test_favorite_refresh_later_batch_failure_keeps_all_bytes_and_allows_retry(kodi, monkeypatch):
    from dataclasses import replace
    from radio_ui import FavoriteStore, StationSummary
    runtime, state, profile = kodi
    store = FavoriteStore(profile)
    store._write([StationSummary('s-%d' % i, 'Saved') for i in range(51)])
    before = store.path.read_bytes()
    route(runtime, mode='favorites')
    state.builtins.clear(); state.messages.clear(); state.ended.clear(); state.items.clear()
    browser = directory(monkeypatch, runtime)
    calls = []
    def fetch(ids):
        calls.append(ids)
        if len(calls) == 2: raise OSError('offline')
        return [replace(STATION, uuid=key, name='Changed') for key in ids]
    browser.by_uuids = fetch
    runtime.run_plugin(['plugin://plugin.audio.kodi_donor_radio', '-1', '?mode=favorites_refresh'])
    assert len(calls) == 2 and store.path.read_bytes() == before
    assert not state.messages and not state.notifications and not state.builtins and not state.ended
    route(runtime, mode='favorites')
    assert state.items[0][1].label == 'Saved'
    assert state.builtins == ['RunPlugin(plugin://plugin.audio.kodi_donor_radio?mode=favorites_refresh)']


@pytest.mark.parametrize('away', ['home', 'map', 'external', 'unavailable'])
def test_favorite_refresh_navigation_away_never_refreshes_visible_container(kodi, monkeypatch, away):
    from dataclasses import replace
    from radio_ui import FavoriteStore, StationSummary
    runtime, state, profile = kodi
    store = FavoriteStore(profile)
    store.add(StationSummary('a', 'Saved'))
    route(runtime, mode='favorites')
    browser = directory(monkeypatch, runtime)
    def fetch(ids):
        if away == 'home': route(runtime, mode='home')
        if away == 'map':
            monkeypatch.setattr(runtime, '_ui_transition', lambda *args: None)
            runtime.run_plugin(['plugin://plugin.audio.kodi_donor_radio', '-1', '?mode=map'])
        return [replace(STATION, uuid='a', name='Updated')]
    browser.by_uuids = fetch
    path = 'plugin://other.addon/?mode=favorites' if away == 'external' else 'plugin://plugin.audio.kodi_donor_radio/?mode=favorites'
    def folder(label):
        if away == 'unavailable': raise RuntimeError('window unavailable')
        return path
    monkeypatch.setattr(runtime.xbmc, 'getInfoLabel', folder, raising=False)
    state.builtins.clear()
    runtime.run_plugin(['plugin://plugin.audio.kodi_donor_radio', '-1', '?mode=favorites_refresh'])
    assert store.list()[0].name == 'Updated'
    assert not state.builtins


@pytest.mark.parametrize('error', [OSError, ValueError, RuntimeError])
def test_favorite_refresh_storage_failure_is_quiet_and_retryable(kodi, monkeypatch, error):
    from dataclasses import replace
    from radio_ui import FavoriteStore, StationSummary
    runtime, state, profile = kodi
    store = FavoriteStore(profile)
    store.add(StationSummary('a', 'Saved'))
    route(runtime, mode='favorites')
    browser = directory(monkeypatch, runtime)
    browser.by_uuids = lambda ids: [replace(STATION, uuid='a', name='Updated')]
    def fail(*args): raise error('unavailable')
    monkeypatch.setattr(FavoriteStore, 'refresh', fail, raising=False)
    state.messages.clear(); state.builtins.clear()
    runtime.run_plugin(['plugin://plugin.audio.kodi_donor_radio', '-1', '?mode=favorites_refresh'])
    assert store.list()[0].name == 'Saved' and not state.messages and not state.notifications
    route(runtime, mode='favorites')
    assert state.builtins == ['RunPlugin(plugin://plugin.audio.kodi_donor_radio?mode=favorites_refresh)']


@pytest.mark.parametrize('method', ['__init__', 'getProperty', 'setProperty'])
def test_favorite_refresh_window_failure_cannot_hide_local_rows(kodi, monkeypatch, method):
    from radio_ui import FavoriteStore, StationSummary
    runtime, state, profile = kodi
    FavoriteStore(profile).add(StationSummary('a', 'Saved'))
    def fail(*args): raise RuntimeError('window unavailable')
    monkeypatch.setattr(runtime.xbmcgui.Window, method, fail)
    route(runtime, mode='favorites')
    assert state.items[0][1].label == 'Saved'
    assert state.ended[-1]['succeeded'] is True
    assert not state.messages and not state.builtins


def test_favorite_refresh_preserves_edits_made_during_directory_lookup(kodi, monkeypatch):
    from dataclasses import replace
    from radio_ui import FavoriteStore, StationSummary
    runtime, state, profile = kodi
    store = FavoriteStore(profile)
    store._write([StationSummary(key, key) for key in ['a', 'b', 'c']])
    route(runtime, mode='favorites')
    browser = directory(monkeypatch, runtime)
    def fetch(ids):
        store.move('c', 0)
        store.mark_played('a', '2026-10-26T12:00:00Z')
        store.remove('b')
        store.add(StationSummary('d', 'Added during refresh'))
        return [replace(STATION, uuid=key, name='New ' + key) for key in ids]
    browser.by_uuids = fetch
    monkeypatch.setattr(runtime.xbmc, 'getInfoLabel', lambda _: '', raising=False)
    runtime.run_plugin(['plugin://plugin.audio.kodi_donor_radio', '-1', '?mode=favorites_refresh'])
    result = store.list()
    assert [row.station_uuid for row in result] == ['c', 'a', 'd']
    assert result[0].name == 'New c' and result[1].name == 'New a'
    assert result[1].last_played == '2026-10-26T12:00:00Z'
    assert result[2].name == 'Added during refresh'


def test_favorite_refresh_schedule_error_does_not_revoke_listing_and_can_retry(kodi, monkeypatch):
    from radio_ui import FavoriteStore, StationSummary
    runtime, state, profile = kodi
    FavoriteStore(profile).add(StationSummary('a', 'Saved'))
    def fail(*args): raise RuntimeError('Kodi unavailable')
    monkeypatch.setattr(runtime.xbmc, 'executebuiltin', fail)
    route(runtime, mode='favorites')
    assert state.items[0][1].label == 'Saved' and state.ended[-1]['succeeded']
    monkeypatch.setattr(runtime.xbmc, 'executebuiltin', state.builtins.append)
    route(runtime, mode='favorites')
    assert state.builtins == ['RunPlugin(plugin://plugin.audio.kodi_donor_radio?mode=favorites_refresh)']
    assert not state.messages and not state.notifications


def test_favorite_refresh_shutdown_before_commit_keeps_local_records_and_retries(kodi, monkeypatch):
    from dataclasses import replace
    from radio_ui import FavoriteStore, StationSummary
    runtime, state, profile = kodi
    store = FavoriteStore(profile)
    store.add(StationSummary('a', 'Saved'))
    route(runtime, mode='favorites')
    browser = directory(monkeypatch, runtime)
    before = store.path.read_bytes()
    def fetch(ids):
        state.abort = True
        return [replace(STATION, uuid='a', name='Updated')]
    browser.by_uuids = fetch
    state.builtins.clear()
    runtime.run_plugin(['plugin://plugin.audio.kodi_donor_radio', '-1', '?mode=favorites_refresh'])
    assert store.path.read_bytes() == before
    assert not state.builtins and not state.messages and not state.notifications
    state.abort = False
    route(runtime, mode='favorites')
    assert state.builtins == ['RunPlugin(plugin://plugin.audio.kodi_donor_radio?mode=favorites_refresh)']


def test_chained_ad_that_never_starts_times_out(kodi, monkeypatch):
    runtime,_,_=kodi
    base='http://127.0.0.1:32123/network-ads/'
    finished=[]
    def finish(token, reason):
        finished.append((token, reason))
        return base+'b'*48+'.mp3' if token=='a'*48 else 'plugin://plugin.audio.kodi_donor_radio/?ads=0'
    network=SimpleNamespace(
        token_for=lambda url: url[len(base):len(base)+48] if url.startswith(base) else None,
        finish=finish, observe=lambda *args: None, forget_first=lambda: None, selection_for=lambda token: None)
    player=runtime.RelayPlayer(SimpleNamespace(stop=lambda _: None, selection_count=lambda: 0),32123,network_ads=network)
    played=[]; player.play=lambda url, item=None: played.append(url)
    now=[1000.0]; monkeypatch.setattr(runtime.time, 'monotonic', lambda: now[0])
    player.playing=True; player.file=base+'a'*48+'.mp3'; player.onAVStarted()
    player.playing=False; player.onPlayBackEnded()
    player.onPlayBackStopped()  # A trailing stop must not cancel the chain.
    player.sample_ads(); assert played==[base+'b'*48+'.mp3']
    now[0]+=5; player.sample_ads(); assert finished[-1]==('a'*48,'ended')
    now[0]+=6; player.sample_ads(); assert finished[-1]==('b'*48,'error')
    player.sample_ads(); assert played[-1].startswith('plugin://')


def test_first_ad_open_failure_falls_through(kodi):
    runtime,_,_=kodi
    finished=[]; stopped=[]
    network=SimpleNamespace(
        token_for=lambda url: None, observe=lambda *args: None,
        unstarted_first=lambda: 'a'*48, forget_first=lambda: None, selection_for=lambda token: None,
        finish=lambda token, reason: finished.append((token, reason)) or 'plugin://plugin.audio.kodi_donor_radio/?ads=0')
    player=runtime.RelayPlayer(SimpleNamespace(stop=stopped.append, selection_count=lambda: 0),32123,network_ads=network)
    played=[]; player.play=lambda url, item=None: played.append(url)
    player.playing=False; player.onPlayBackError()
    assert finished==[('a'*48,'error')]
    player.sample_ads(); assert played==['plugin://plugin.audio.kodi_donor_radio/?ads=0']


def test_other_item_start_forgets_pending_first_ad(kodi):
    runtime,_,_=kodi
    forgotten=[]
    network=SimpleNamespace(token_for=lambda url: None, observe=lambda *args: None,
                            finish=lambda *args: None, forget_first=lambda: forgotten.append(1))
    player=runtime.RelayPlayer(SimpleNamespace(stop=lambda _: None, selection_count=lambda: 0),32123,network_ads=network)
    player.playing=True; player.file='http://elsewhere.example/b.mp3'; player.onAVStarted()
    assert forgotten


def test_superseded_preroll_starts_neither_ad_nor_its_station(kodi, monkeypatch):
    from control import SelectionSuperseded
    from network_ads import NetworkAdConfig
    runtime, state, _ = kodi
    directory(monkeypatch, runtime)
    created = []
    client = SimpleNamespace(descriptor=ServiceDescriptor(32123, 'a' * 48, 'b' * 64),
                             create=lambda station: created.append(station))
    monkeypatch.setattr(runtime, '_service', lambda *a, **kw: client)
    monkeypatch.setattr(runtime, 'network_ad_settings', lambda: NetworkAdConfig(enabled=True))
    order = []
    monkeypatch.setattr(runtime.ControlClient, 'reserve_selection',
                        lambda self: order.append('reserve') or 5)
    browser = directory(monkeypatch, runtime)
    lookup = browser.by_uuid
    browser.by_uuid = lambda uuid: order.append('lookup') or lookup(uuid)
    def superseded(self, station, follow, selection=None):
        order.append(('prepare', selection))
        raise SelectionSuperseded()
    monkeypatch.setattr(runtime.ControlClient, 'prepare_network_ads', superseded)
    route(runtime, mode='play', uuid='station-1')
    assert created == [] and state.resolved == [(False, state.resolved[0][1])]
    # The selection is claimed before the slow station lookup and carried to prepare.
    assert order == ['reserve', 'lookup', ('prepare', 5)]


def test_newer_selection_drops_the_chain_even_before_it_starts(kodi):
    runtime,_,_=kodi
    base='http://127.0.0.1:32123/network-ads/'
    finished=[]; count=[1]
    network=SimpleNamespace(
        token_for=lambda url: url[len(base):len(base)+48] if url.startswith(base) else None,
        finish=lambda token, reason: finished.append((token, reason)) or (
            base+'b'*48+'.mp3' if token=='a'*48 else None),
        observe=lambda *args: None, forget_first=lambda: None, selection_for=lambda token: None)
    manager=SimpleNamespace(stop=lambda _: None, selection_count=lambda: count[0])
    player=runtime.RelayPlayer(manager,32123,network_ads=network)
    played=[]; player.play=lambda url, item=None: played.append(url)
    player.playing=True; player.file=base+'a'*48+'.mp3'; player.onAVStarted()
    count[0]+=1  # The listener picks another station while ad A plays.
    player.playing=False; player.onPlayBackEnded()
    # Its request has already been answered, but its stream has not started yet.
    player.sample_ads(); player.sample_ads()
    assert played==[] and finished==[('a'*48,'ended'),('b'*48,'switched')]


def test_unchanged_selection_lets_the_break_continue(kodi):
    runtime,_,_=kodi
    base='http://127.0.0.1:32123/network-ads/'
    network=SimpleNamespace(
        token_for=lambda url: url[len(base):len(base)+48] if url.startswith(base) else None,
        finish=lambda token, reason: base+'b'*48+'.mp3' if token=='a'*48 else 'plugin://plugin.audio.kodi_donor_radio/?ads=0',
        observe=lambda *args: None, forget_first=lambda: None, selection_for=lambda token: None)
    count=[3]
    manager=SimpleNamespace(stop=lambda _: None, selection_count=lambda: count[0])
    player=runtime.RelayPlayer(manager,32123,network_ads=network)
    played=[]; player.play=lambda url, item=None: played.append(url)
    player.playing=True; player.file=base+'a'*48+'.mp3'; player.onAVStarted()
    player.playing=False; player.onPlayBackEnded(); player.sample_ads()
    assert played==[base+'b'*48+'.mp3']
    count[0]+=1  # A selection made while B is opening also stops the hand-off.
    player.onPlayBackError(); player.sample_ads()
    assert played==[base+'b'*48+'.mp3']


def test_invalid_network_tag_disables_preroll_visibly(kodi, monkeypatch):
    runtime, state, _ = kodi
    emitted = []
    service = SimpleNamespace(config=None, _emit=emitted.append)
    def invalid():
        raise ValueError('tag')
    monkeypatch.setattr(runtime, 'network_ad_settings', invalid)
    runtime._load_network_ads(service)
    assert service.config.enabled is False
    assert emitted == [{'event': 'network_config_invalid'}]
    assert any('30213' in str(note) for note in state.notifications)


_BREAK_BASE = 'http://127.0.0.1:32123/network-ads/'
_A, _B, _C = 'a'*48, 'b'*48, 'c'*48
_BREAK_FOLLOW = 'plugin://plugin.audio.kodi_donor_radio/?mode=play&uuid=x&ads=0'
_BREAK_CHAIN = {_A: _BREAK_BASE+_B+'.mp3', _B: _BREAK_BASE+_C+'.mp3', _C: _BREAK_FOLLOW}

def _break_net(finished, first=None):
    return SimpleNamespace(
        token_for=lambda url: url[len(_BREAK_BASE):len(_BREAK_BASE)+48] if (url or '').startswith(_BREAK_BASE) else None,
        finish=lambda t, r: finished.append((t, r)) or (_BREAK_CHAIN[t] if r in ('ended', 'error') else None),
        observe=lambda *a: None, forget_first=lambda: None,
        unstarted_first=lambda: first,
        selection_for=lambda t: 1)  # Every break here was prepared as selection 1.

def _break_manager():
    m = SessionManager(resolver=lambda *a: (_ for _ in ()).throw(RuntimeError('x')),
                       sink=SimpleNamespace(emit=lambda e: None))
    m.stop = lambda _: None
    return m

def _newer_selection_fails(m):
    # Listener picks station _B; its pre-roll request/create runs and fails/abandons.
    c = m.begin_selection(); m.end_selection(c)

def test_break_first_ad_error_after_newer_selection_is_dropped(kodi):
    m = _break_manager(); finished = []
    m.end_selection(m.begin_selection())  # the break's own prepare
    player = kodi[0].RelayPlayer(m, 32123, network_ads=_break_net(finished, first=_A))
    played = []; player.play = lambda url, item=None: played.append(url)
    _newer_selection_fails(m)               # listener chose again while _A opens
    player.playing = False; player.onPlayBackError()
    player.sample_ads()
    assert played == [], played

def test_break_second_start_callback_cannot_absorb_newer_selection(kodi):
    m = _break_manager(); finished = []
    m.end_selection(m.begin_selection())
    player = kodi[0].RelayPlayer(m, 32123, network_ads=_break_net(finished))
    played = []; player.play = lambda url, item=None: played.append(url)
    player.playing = True; player.file = _BREAK_BASE+_A+'.mp3'; player.onPlayBackStarted()
    _newer_selection_fails(m)
    player.onAVStarted()                   # same creative, later callback
    player.playing = False; player.onPlayBackEnded(); player.sample_ads()
    assert played == [], played

def test_break_chained_start_cannot_absorb_newer_selection(kodi):
    m = _break_manager(); finished = []
    m.end_selection(m.begin_selection())
    player = kodi[0].RelayPlayer(m, 32123, network_ads=_break_net(finished))
    played = []; player.play = lambda url, item=None: played.append(url)
    player.playing = True; player.file = _BREAK_BASE+_A+'.mp3'; player.onAVStarted()
    player.playing = False; player.onPlayBackEnded(); player.sample_ads()
    assert played == [_BREAK_BASE+_B+'.mp3']
    _newer_selection_fails(m)               # while _B is opening
    player.playing = True; player.file = _BREAK_BASE+_B+'.mp3'; player.onAVStarted()
    player.playing = False; player.onPlayBackEnded(); player.sample_ads()
    assert played == [_BREAK_BASE+_B+'.mp3'], played

def test_break_without_newer_selection_runs_to_station(kodi):
    m = _break_manager(); finished = []
    m.end_selection(m.begin_selection())
    player = kodi[0].RelayPlayer(m, 32123, network_ads=_break_net(finished))
    played = []; player.play = lambda url, item=None: played.append(url)
    player.playing = True; player.file = _BREAK_BASE+_A+'.mp3'; player.onPlayBackStarted(); player.onAVStarted()
    for nxt in (_B, _C):
        player.playing = False; player.onPlayBackEnded(); player.sample_ads()
        player.playing = True; player.file = _BREAK_BASE+nxt+'.mp3'; player.onPlayBackStarted(); player.onAVStarted()
    player.playing = False; player.onPlayBackEnded(); player.sample_ads()
    assert played == [_BREAK_BASE+_B+'.mp3', _BREAK_BASE+_C+'.mp3', _BREAK_FOLLOW]

def test_break_abandoned_newer_selection_drops_chain(kodi):
    m = _break_manager(); finished = []
    m.end_selection(m.begin_selection())
    player = kodi[0].RelayPlayer(m, 32123, network_ads=_break_net(finished))
    played = []; player.play = lambda url, item=None: played.append(url)
    player.playing = True; player.file = _BREAK_BASE+_A+'.mp3'; player.onAVStarted()
    _newer_selection_fails(m)
    player.playing = False; player.onPlayBackEnded(); player.sample_ads(); player.sample_ads()
    assert played == [] and (_B, 'switched') in finished


def test_station_continuation_passes_selection_and_yields_quietly(kodi, monkeypatch):
    from control import SelectionSuperseded
    runtime, state, _ = kodi
    directory(monkeypatch, runtime)
    calls = []
    def create(station, continuation=None):
        calls.append(continuation)
        raise SelectionSuperseded()
    client = SimpleNamespace(descriptor=ServiceDescriptor(32123, 'a' * 48, 'b' * 64), create=create)
    monkeypatch.setattr(runtime, '_service', lambda *a, **kw: client)
    errors = []
    monkeypatch.setattr(runtime, '_error', errors.append)
    route(runtime, mode='play', uuid='station-1', ads='0', continuation='c' * 32)
    assert calls == ['c' * 32] and errors == [] and state.resolved[0][0] is False


@pytest.mark.parametrize('params', [{'continuation': 'c' * 32}, {'ads': '0', 'continuation': 'C' * 32},
                                    {'ads': '0', 'continuation': 'c' * 31}])
def test_continuation_is_only_accepted_on_a_station_continuation(kodi, monkeypatch, params):
    runtime, state, _ = kodi
    directory(monkeypatch, runtime)
    created = []
    client = SimpleNamespace(descriptor=ServiceDescriptor(32123, 'a' * 48, 'b' * 64),
                             create=lambda *a, **kw: created.append(kw))
    monkeypatch.setattr(runtime, '_service', lambda *a, **kw: client)
    from network_ads import NetworkAdConfig
    monkeypatch.setattr(runtime, 'network_ad_settings', lambda: NetworkAdConfig())
    route(runtime, mode='play', uuid='station-1', **params)
    assert created == [] and state.resolved[0][0] is False


def test_no_fill_station_takes_the_reserved_selection(kodi, monkeypatch):
    from network_ads import NetworkAdConfig
    runtime, state, _ = kodi
    directory(monkeypatch, runtime)
    calls = []
    def create(station, selection=None):
        calls.append(selection)
        return {'id': 'c' * 48, 'playback_url': 'http://127.0.0.1:32123/media/' + 'c' * 48 + '/' + 'd' * 48,
                'mime_type': 'audio/mpeg'}
    client = SimpleNamespace(descriptor=ServiceDescriptor(32123, 'a' * 48, 'b' * 64), create=create)
    monkeypatch.setattr(runtime, '_service', lambda *a, **kw: client)
    monkeypatch.setattr(runtime, 'network_ad_settings', lambda: NetworkAdConfig(enabled=True))
    monkeypatch.setattr(runtime.ControlClient, 'reserve_selection', lambda self: 9)
    monkeypatch.setattr(runtime.ControlClient, 'prepare_network_ads',
                        lambda self, station, follow, selection=None: [])
    route(runtime, mode='play', uuid='station-1')
    assert calls == [9] and state.resolved[0][0] is True


@pytest.mark.parametrize('params,expected', [
    ({'ads': '0'}, ['reserve', ('create', 4)]),  # A deliberate pick without a pre-roll.
    ({'ads': '0', 'continuation': 'c' * 32}, [('create', None)]),  # A break's own hand-off.
])
def test_only_a_break_continuation_skips_the_reservation(kodi, monkeypatch, params, expected):
    from network_ads import NetworkAdConfig
    runtime, state, _ = kodi
    directory(monkeypatch, runtime)
    order = []
    def create(station, selection=None, continuation=None):
        order.append(('create', selection))
        return {'id': 'c' * 48, 'playback_url': 'http://127.0.0.1:32123/media/' + 'c' * 48 + '/' + 'd' * 48,
                'mime_type': 'audio/mpeg'}
    client = SimpleNamespace(descriptor=ServiceDescriptor(32123, 'a' * 48, 'b' * 64), create=create)
    monkeypatch.setattr(runtime, '_service', lambda *a, **kw: client)
    monkeypatch.setattr(runtime, 'network_ad_settings', lambda: NetworkAdConfig(enabled=True))
    monkeypatch.setattr(runtime.ControlClient, 'reserve_selection',
                        lambda self: order.append('reserve') or 4)
    route(runtime, mode='play', uuid='station-1', **params)
    assert order == expected and state.resolved[0][0] is True


def test_typed_search_navigates_to_a_url_that_carries_the_term(kodi, monkeypatch):
    from radio_ui import RecentSearchStore
    runtime, state, profile = kodi
    browser = directory(monkeypatch, runtime)
    state.input = 'smooth jazz)'
    route(runtime)
    # Kodi drops Container.Update while it loads a folder, so the Search row runs as a script.
    assert [folder for url, _, folder in state.items if url.endswith('?mode=search')] == [False]
    state.items.clear(); state.ended.clear()
    runtime.run_plugin(['plugin://plugin.audio.kodi_donor_radio', '-1', '?mode=search'])
    # A refresh of the keyboard URL would prompt again, so results live at a URL with the term.
    assert browser.searches == [] and state.items == [] and state.ended == []
    assert state.builtins == [
        'Container.Update(plugin://plugin.audio.kodi_donor_radio?mode=search&name=smooth+jazz%29)']
    assert not (profile / 'recent_searches.json').exists()
    route(runtime, mode='search', name='smooth jazz)')
    assert len(browser.searches) == 1 and state.messages.count('localized-30001') == 1
    assert [r.query for r in RecentSearchStore(profile).list()] == ['smooth jazz)']
    state.items.clear()
    route(runtime, mode='search')  # A saved link opens it as a folder: list the results in place.
    assert state.items and state.ended[-1]['succeeded'] and len(state.builtins) == 1


def test_paused_relay_item_is_not_expired_as_idle(kodi):
    runtime, state, profile = kodi
    closed, seen = [], []
    def action(monitor):
        player = state.players[-1]
        if state.waits == 1:
            player.owned, player.playing = 'a' * 48, True  # Kodi reports a paused item as playing.
        elif state.waits == 2:
            player.manager._session = SimpleNamespace(
                active=False, last_used=time.monotonic() - 3600, fixture_launch_nonce=None,
                expire_icy_markers=lambda at: None, close=lambda reason=None: closed.append(reason))
        elif state.waits == 5:
            seen.append(list(closed))
            player.playing = False
        elif state.waits == 8:
            seen.append(list(closed))
            state.abort = True
    state.action = action
    runtime.run_service()
    assert seen == [[], ['idle_timeout']]


def test_unexpected_tick_error_is_logged_once_and_service_keeps_running(kodi, monkeypatch):
    runtime, state, profile = kodi
    monkeypatch.setattr(runtime.xbmc, 'LOGERROR', 3, raising=False)
    def boom(self): raise RuntimeError('boom')
    monkeypatch.setattr(runtime.RelayPlayer, 'sample_ads', boom)
    state.action = lambda monitor: setattr(state, 'abort', state.waits >= 3)
    runtime.run_service()
    assert state.waits >= 3 and len(state.logs) == 1 and 'RuntimeError' in state.logs[0]


def test_failed_service_start_is_retried_after_30_seconds_with_one_notification(kodi, monkeypatch):
    runtime, state, profile = kodi
    state.settings.update(test_mode=True, test_origin='http://private.example')
    clock, starts = [0.0], []
    class Clock:
        def monotonic(self): return clock[0]
        def __getattr__(self, name): return getattr(time, name)
    monkeypatch.setattr(runtime, 'time', Clock())
    monkeypatch.setattr(runtime.CreativeCache, 'cleanup_abandoned',
                        staticmethod(lambda profile: starts.append(True)))
    def action(monitor):
        clock[0] += 31
        state.abort = state.waits >= 3
    state.action = action
    runtime.run_service()
    assert len(starts) >= 2
    assert state.notifications == [('localized-30000', 'localized-30014', 'error', 5000)]


def test_service_starts_when_storage_rejects_chmod(kodi, monkeypatch):
    runtime, state, profile = kodi
    def refuse(path, mode): raise OSError('modes unsupported')
    monkeypatch.setattr(runtime.os, 'chmod', refuse)
    seen = []
    state.action = lambda monitor: (seen.append(runtime.read_descriptor(profile)), setattr(state, 'abort', True))
    runtime.run_service()
    assert len(seen) == 1 and seen[0].port > 0 and not state.notifications


def test_lab_and_partner_settings_are_expert_level():
    settings = ET.parse(ADDON / 'resources/settings.xml')
    levels = {node.get('id'): node.findtext('level') for node in settings.iter('setting')}
    listener = {'run_setup', 'guided_setup', 'offer_setup_row', 'preview_on_browse', 'diagnostics',
                'network_ads_enabled', 'network_vast_url'}
    assert {key for key, level in levels.items() if level == '0'} == listener
    assert {level for key, level in levels.items() if key not in listener} == {'3'}


def test_place_and_map_ask_the_directory_for_the_radius(kodi, monkeypatch):
    from radio_ui import PlaceStore, distance_km
    runtime, state, profile = kodi
    browser = directory(monkeypatch, runtime)
    opened = install_map_window(monkeypatch)
    place = PlaceStore(profile).save('Home', 48.5, 2.25, 40, country_code='FR')
    calls = []
    browser.geographic = lambda code, offset, limit, near=None: calls.append(near) or ([], False)
    route(runtime, mode='place', id=place.place_id)
    assert calls == [(48.5, 2.25, 40)]
    route(runtime, mode='map')
    latitude, longitude, radius = calls[1]
    view = runtime._map_view(place=place)
    assert (round(latitude, 6), round(longitude, 6)) == (48.5, 2.25) and len(opened) == 1
    assert all(distance_km(latitude, longitude, lat, lon) <= radius
               for lat in (view.north, view.south) for lon in (view.west, view.east))

# CodeRabbit round on 9cc2d6a.
import test_network_ads as nt  # noqa: E402
from network_ads import NetworkAdConfig as _NetCfg  # noqa: E402


def test_invalid_continuation_is_rejected_before_any_preroll(kodi, monkeypatch):
    runtime, state, _ = kodi
    directory(monkeypatch, runtime)
    client = SimpleNamespace(descriptor=ServiceDescriptor(32123, 'a' * 48, 'b' * 64),
                             create=lambda *a, **k: {})
    monkeypatch.setattr(runtime, '_service', lambda *a, **kw: client)
    monkeypatch.setattr(runtime, 'network_ad_settings', lambda: _NetCfg(enabled=True))
    monkeypatch.setattr(runtime, '_network_entry', lambda item, *a: item['url'])
    calls = []
    monkeypatch.setattr(runtime.ControlClient, 'reserve_selection',
                        lambda self: calls.append('reserve') or 5)
    monkeypatch.setattr(runtime.ControlClient, 'prepare_network_ads',
        lambda self, station, follow, selection=None: calls.append(('prepare', selection)) or [
            {'url': 'http://127.0.0.1:32123/network-ads/' + 'c' * 48 + '.mp3', 'title': '', 'duration': 30}])
    route(runtime, mode='play', uuid='station-1', continuation='not-hex')
    # The malformed request is rejected (resolved False) before any reservation or pre-roll.
    assert state.resolved and state.resolved[0][0] is False and calls == [], (calls, state.resolved)


def test_trailing_stop_of_replaced_station_keeps_first_ad_fallback(kodi):
    runtime, state, _ = kodi
    svc, client, clock, events = nt.service(nt.inline('a', '1'), nt.inline('b', '2'))
    follow = 'plugin://plugin.audio.kodi_donor_radio/?mode=play&uuid=x&ads=0'
    svc.base_url = 'http://127.0.0.1:32123'
    manager = SimpleNamespace(stop=lambda _: None, selection_count=lambda: 0)
    player = runtime.RelayPlayer(manager, 32123, network_ads=svc)
    # Old station is on air through the relay; then the listener picks again.
    player.file = 'http://127.0.0.1:32123/media/' + 'd' * 48 + '/' + 'e' * 48
    player.playing = True; player.onAVStarted()
    first, second = svc.prepare(nt.STATION, threading.Event(), follow)
    # Plugin resolved ad A; Kodi replaces the station and requests A's bytes.
    svc.media(first['token'])
    player.file = ''; player.playing = False; state.player_caching = True
    player.onPlayBackStopped()          # trailing stop for the replaced station
    state.player_caching = False
    player.onPlayBackError()            # ad A fails to open, no started callback
    played = []; player.play = lambda url, item=None: played.append(url)
    player.sample_ads()
    svc.close()
    # the break falls through to creative B.
    assert played == [second['url']], played


def test_clock_read_after_kodi_switches_items_is_ignored(kodi):
    runtime, state, _ = kodi
    svc, client, clock, events = nt.service(nt.inline('a', '1'))
    svc.base_url = 'http://127.0.0.1:32123'
    [a] = svc.prepare(nt.STATION, threading.Event(), '')
    manager = SimpleNamespace(stop=lambda _: None, selection_count=lambda: 0)
    player = runtime.RelayPlayer(manager, 32123, network_ads=svc)
    player.file = a['url']; player.playing = True; player.onAVStarted()
    for step in range(1, 60):          # A plays to 14.75 s of 30 s
        clock.now += .25; player.getTime = lambda p=step * .25: p; player.sample_ads()
    clock.now += .25
    def switched():
        player.file = 'http://other.example/x.mp3'  # Kodi switched between the reads
        return 15.8
    hits0 = nt.beacons(svc, client)
    assert 'https://t.example/e?e=firstQuartile' in hits0 and 'https://t.example/e?e=midpoint' not in hits0
    player.getTime = switched
    player.sample_ads()
    hits = nt.beacons(svc, client)
    svc.close()
    assert 'https://t.example/e?e=midpoint' not in hits, hits


def test_F16_control_without_trailing_stop_falls_through(kodi):
    runtime, state, _ = kodi
    svc, client, clock, events = nt.service(nt.inline('a', '1'), nt.inline('b', '2'))
    svc.base_url = 'http://127.0.0.1:32123'
    first, second = svc.prepare(nt.STATION, threading.Event(), 'plugin://plugin.audio.kodi_donor_radio/?ads=0')
    player = runtime.RelayPlayer(SimpleNamespace(stop=lambda _: None, selection_count=lambda: 0), 32123, network_ads=svc)
    svc.media(first['token'])
    player.onPlayBackError()
    played = []; player.play = lambda url, item=None: played.append(url)
    player.sample_ads(); svc.close()
    assert played == [second['url']]


def test_break_continuation_plays_the_kept_station_without_a_second_lookup(kodi, monkeypatch):
    runtime, state, _ = kodi
    class Down:
        def by_uuid(self, uuid):
            raise OSError('Radio Browser unavailable')
    monkeypatch.setattr(runtime, 'RadioBrowser', lambda cancel=None: Down())
    created = []
    def create(station, continuation=None):
        created.append((station.uuid, station.name, continuation))
        return {'id': 'd' * 48, 'playback_url': 'http://127.0.0.1:32123/media/' + 'd' * 48 + '/' + 'e' * 48,
                'mime_type': 'audio/mpeg'}
    client = SimpleNamespace(descriptor=ServiceDescriptor(32123, 'a' * 48, 'b' * 64), create=create)
    monkeypatch.setattr(runtime, '_service', lambda *a, **kw: client)
    monkeypatch.setattr(runtime.ControlClient, 'continuation_station', lambda self, token: {
        'uuid': 'station-1', 'name': 'Kept', 'url': 'https://radio.example/s', 'codec': 'MP3', 'hls': False})
    route(runtime, mode='play', uuid='station-1', ads='0', continuation='c' * 32)
    assert created == [('station-1', 'Kept', 'c' * 32)]


def _first_ad_player(runtime, predecessor):
    svc, client, clock, events = nt.service(nt.inline('a', '1'), nt.inline('b', '2'))
    svc.base_url = 'http://127.0.0.1:32123'
    player = runtime.RelayPlayer(SimpleNamespace(stop=lambda _: None, selection_count=lambda: 0),
                                 32123, network_ads=svc)
    player.file = predecessor; player.playing = True; player.onAVStarted()
    first, second = svc.prepare(nt.STATION, threading.Event(),
                                'plugin://plugin.audio.kodi_donor_radio/?mode=play&uuid=x&ads=0')
    svc.media(first['token'])  # Kodi asked for the first ad's bytes.
    player.file = ''; player.playing = False
    return svc, player, second


def test_user_stop_while_first_ad_opens_does_not_resume_the_break(kodi):
    runtime, state, _ = kodi
    svc, player, _ = _first_ad_player(runtime, 'http://127.0.0.1:32123/media/' + 'd' * 48 + '/' + 'e' * 48)
    player.onPlayBackStopped()  # The replaced station's stop.
    player.onPlayBackStopped()  # The listener stopped the opening ad.
    player.onPlayBackError()    # An unrelated item then fails to open.
    played = []; player.play = lambda url, item=None: played.append(url)
    player.sample_ads(); svc.close()
    assert played == []


@pytest.mark.parametrize('predecessor', ['smb://nas/music/song.mp3',
                                         'http://127.0.0.1:32123/media/' + 'd' * 48 + '/' + 'e' * 48])
def test_late_stop_of_replaced_item_keeps_first_ad_fallback(kodi, predecessor):
    # Kodi may deliver the replaced item's Stopped after the first ad already
    # failed, when nothing is playing or opening any more.
    runtime, state, _ = kodi
    svc, player, second = _first_ad_player(runtime, predecessor)
    player.onPlayBackStopped()
    player.onPlayBackError()
    played = []; player.play = lambda url, item=None: played.append(url)
    player.sample_ads(); svc.close()
    assert played == [second['url']]


def test_other_item_replacing_an_opening_first_ad_clears_its_fallback(kodi):
    runtime, state, _ = kodi
    svc, player, _ = _first_ad_player(runtime, 'smb://nas/music/song.mp3')
    player.onPlayBackStopped()  # The song the break replaced.
    state.player_caching = True
    player.onPlayBackStopped()  # The opening ad, replaced by another item.
    state.player_caching = False
    player.onPlayBackError()    # That other item fails.
    played = []; player.play = lambda url, item=None: played.append(url)
    player.sample_ads(); svc.close()
    assert played == []


_ROW = 'plugin://plugin.audio.kodi_donor_radio/?mode=play&uuid='


def _queue_player(runtime, state, rows, *ads):
    svc, client, clock, events = nt.service(*(ads or (nt.inline('a', '1'),)))
    svc.base_url = 'http://127.0.0.1:32123'
    prepared = svc.prepare(nt.STATION, threading.Event(), '')
    player = runtime.RelayPlayer(SimpleNamespace(stop=lambda _: None, selection_count=lambda: 0),
                                 32123, network_ads=svc)
    state.playlist[:] = rows
    return svc, player, prepared


@pytest.mark.parametrize('rows', [[_ROW + 's1', _ROW + 's2', _ROW + 's3'], [_ROW + 's1']])
def test_a_starting_ad_drops_the_listing_kodi_queued(kodi, rows):
    # Kodi queues every row of a listing when one station is clicked (a single
    # row repeats with repeat-all); a finite ad must not let Kodi advance.
    runtime, state, _ = kodi
    svc, player, [ad] = _queue_player(runtime, state, rows)
    player.file = ad['url']; player.playing = True; player.onAVStarted()
    svc.close()
    assert state.playlist == []


def test_an_ad_keeps_a_queue_that_is_not_this_addons_listing(kodi):
    runtime, state, _ = kodi
    svc, player, [ad] = _queue_player(runtime, state, ['/music/a.mp3', '/music/b.mp3'])
    player.file = ad['url']; player.playing = True; player.onAVStarted()
    svc.close()
    assert state.playlist == ['/music/a.mp3', '/music/b.mp3']


def test_a_station_start_keeps_the_queue(kodi):
    runtime, state, _ = kodi
    svc, player, _ = _queue_player(runtime, state, [_ROW + 's1', _ROW + 's2'])
    player.file = 'http://127.0.0.1:32123/media/' + 'd' * 48 + '/' + 'e' * 48
    player.playing = True; player.onAVStarted()
    svc.close()
    assert state.playlist == [_ROW + 's1', _ROW + 's2']


def test_a_first_ad_open_failure_also_drops_the_queued_listing(kodi):
    runtime, state, _ = kodi
    svc, player, (first, second) = _queue_player(runtime, state, [_ROW + 's1', _ROW + 's2'],
                                                 nt.inline('a', '1'), nt.inline('b', '2'))
    svc.media(first['token'])  # Kodi asked for its bytes, then failed to open it.
    player.onPlayBackError()
    played = []; player.play = lambda url, item=None: played.append(url)
    player.sample_ads(); svc.close()
    assert played == [second['url']] and state.playlist == []


def test_a_chained_ad_is_labelled_and_skips_content_lookup(kodi):
    runtime, state, _ = kodi
    svc, client, clock, events = nt.service(nt.inline('a', '1'), nt.inline('b', '2'))
    svc.base_url = 'http://127.0.0.1:32123'
    first, second = svc.prepare(nt.STATION, threading.Event(), '')
    player = runtime.RelayPlayer(SimpleNamespace(stop=lambda _: None, selection_count=lambda: 0),
                                 32123, network_ads=svc)
    played = []; player.play = lambda url, item=None: played.append((url, item))
    player.file = first['url']; player.playing = True; player.onAVStarted()
    player.playing = False; player.onPlayBackEnded(); player.sample_ads()
    svc.close()
    [(url, item)] = played
    assert url == second['url'] and item.label == 'localized-30180'
    assert item.music_info.title == 'localized-30180'
    assert item.mime == 'audio/mpeg' and item.lookup is False


def test_an_ad_keeps_a_listeners_mixed_queue(kodi):
    runtime, state, _ = kodi
    rows = ['/music/a.mp3', _ROW + 's1', '/music/b.mp3']
    svc, player, [ad] = _queue_player(runtime, state, list(rows))
    state.playlist_position = 1  # Kodi is playing this add-on's row.
    player.file = ad['url']; player.playing = True; player.onAVStarted()
    svc.close()
    assert state.playlist == rows


def test_a_queue_of_rows_without_the_root_slash_is_still_this_addons(kodi):
    runtime, state, _ = kodi
    svc, player, [ad] = _queue_player(runtime, state, [
        'plugin://plugin.audio.kodi_donor_radio?mode=play&uuid=s1', _ROW + 's2'])
    player.file = ad['url']; player.playing = True; player.onAVStarted()
    svc.close()
    assert state.playlist == []


def test_a_playlist_api_error_does_not_break_the_ad_start(kodi, monkeypatch):
    runtime, state, _ = kodi
    svc, player, [ad] = _queue_player(runtime, state, [_ROW + 's1'])
    def broken(_playlist_id):
        raise RuntimeError('playlist unavailable')
    monkeypatch.setattr(runtime.xbmc, 'PlayList', broken)
    player.file = ad['url']; player.playing = True; player.onAVStarted()
    svc.close()
    assert player.network_token == ad['token']


def test_start_that_still_fails_after_a_settings_edit_notifies_again(kodi):
    runtime, state, profile = kodi
    state.settings.update(test_mode=True, test_origin='http://private.example')
    def action(monitor):
        monitor.settings_changed = state.waits == 1  # One edit, still invalid.
        state.abort = state.waits >= 4
    state.action = action
    runtime.run_service()
    assert state.notifications == [('localized-30000', 'localized-30014', 'error', 5000)] * 2
