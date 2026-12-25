# SPDX-License-Identifier: GPL-2.0-or-later
import concurrent.futures
import hashlib
import http.client
import json
import socket
import struct
import threading
import time
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

import pytest

from http_client import HttpClient
from models import Station
from url_policy import UrlPolicy


@pytest.fixture
def origin():
    calls = Counter()
    seen_headers = []
    audio = bytes(range(256)) * 32
    class Handler(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'
        def do_GET(self):
            calls[self.path] += 1
            seen_headers.append(dict(self.headers))
            status, headers, body = 200, {}, audio
            if self.path == '/truncated-list':
                body = b'#EXTM3U\n#EXT-X-TARGETDURATION:2\n#EXT-X-CUE-OUT:20\n#EXTINF:2,\n/segment\n'
                headers['Content-Type'] = 'application/vnd.apple.mpegurl'
            elif self.path == '/adswizz-hls':
                body = (
                    '#EXTM3U\n#EXT-X-TARGETDURATION:5\n#EXT-X-MEDIA-SEQUENCE:100\n'
                    '#EXTINF:4.1,ordinary\nhttps://radio.example/content/100.aac\n'
                    '#EXTINF:4.1,comment="adswizzContext=private-context"\n'
                    'https://delivery-cdn-cf.adswizz.com/adswizz/test/ad_123_0.aac?token=secret\n'
                    '#EXTINF:4.1,comment="adswizzContext=private-context"\n'
                    'https://delivery-cdn-cf.adswizz.com/adswizz/test/ad_123_1.aac\n'
                    '#EXTINF:4.1,ordinary\nhttps://radio.example/content/103.aac\n'
                ).encode()
                headers['Content-Type'] = 'application/vnd.apple.mpegurl'
            elif self.path == '/latin1-hls':
                body = (b'#EXTM3U\n#EXT-X-TARGETDURATION:9.5\n#EXT-X-SERVER-CONTROL:CAN-SKIP-UNTIL=12.0\n'
                        b'#EXTINF:10,Caf\xe9\tlive\n/segment \n')
                headers['Content-Type'] = 'application/vnd.apple.mpegurl'
            elif self.path == '/empty-segment':
                body = b''
            elif self.path == '/truncated-segment':
                body = b'part'
            elif self.path == '/reset':
                version = calls[self.path]
                seq = 10 if version <= 3 else 9 if version == 4 else 0
                lead = '#EXTINF:2,\n/segment?reset=9\n' if version == 4 else ''
                body = ('#EXTM3U\n#EXT-X-TARGETDURATION:2\n#EXT-X-MEDIA-SEQUENCE:%s\n%s#EXT-X-DATERANGE:ID="same",START-DATE="2099-01-01T00:00:00Z",SCTE35-OUT=0xfc00\n#EXTINF:2,\n/segment?reset=%s\n' % (seq, lead, seq)).encode()
                headers['Content-Type'] = 'application/vnd.apple.mpegurl'
            elif self.path.startswith('/list') or self.path.startswith('/variant'):
                seq = calls[self.path]
                body = ('#EXTM3U\n#EXT-X-TARGETDURATION:2\n#EXT-X-MEDIA-SEQUENCE:%s\n#EXT-X-CUE-OUT:20\n#EXTINF:2,\n/segment?version=%s\n' % (seq, seq)).encode()
                headers['Content-Type'] = 'application/vnd.apple.mpegurl'
            elif self.path == '/master':
                body = b'#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=64000\n/variant-a\n#EXT-X-STREAM-INF:BANDWIDTH=128000\n/variant-b\n'
                headers['Content-Type'] = 'application/vnd.apple.mpegurl'
            elif self.path.startswith('/icy-markers/'):
                scenario = self.path.rsplit('/', 1)[-1]
                if scenario == 'adswizz':
                    values = [
                        {'StreamTitle': '', 'adw_ad': 'true', 'insertionType': 'midroll',
                         'durationMilliseconds': '30000',
                         'adswizzContext': 'opaque-tracking-context'},
                        {'StreamTitle': '', 'adw_ad': 'false'},
                    ]
                else:
                    titles = {
                        'explicit': ['AD_START_30', 'AD_START_30', 'AD_STOP', 'AD_STOP'],
                        'inferred': ['-', '-', 'Artist - Track', 'Artist - Track'],
                        'tracks': ['Artist - One', 'Artist - Two'],
                    }[scenario]
                    values = [{'StreamTitle': title} for title in titles]
                chunks = []
                for index, fields in enumerate(values):
                    metadata = ''.join("%s='%s';" % (key, value)
                                       for key, value in fields.items()).encode()
                    metadata += b'\0' * (-len(metadata) % 16)
                    chunks.append(bytes([65 + index]) * 4 + bytes([len(metadata) // 16]) + metadata)
                body = b''.join(chunks)
                headers.update({'Content-Type': 'audio/mpeg', 'icy-metaint': '4'})
            elif self.path == '/icy':
                metadata = b"StreamTitle='token=secret';".ljust(32, b'\0')
                body = b'abcd' + b'\2' + metadata + b'efgh' + b'\0'
                headers.update({'Content-Type': 'audio/mpeg', 'icy-metaint': '4'})
            elif self.path.startswith('/icy-interval/'):
                headers.update({'Content-Type': 'audio/mpeg',
                                'icy-metaint': self.path.rsplit('/', 1)[-1]})
            elif self.path == '/nominated':
                headers.update({'Content-Type': 'audio/mpeg', 'Connection': 'content-type', 'Set-Cookie': 'token=upstream-secret'})
            elif self.path == '/bad-range':
                status = 206
                headers['Content-Range'] = 'bytes 5-2/10'
            elif self.path == '/compressed':
                headers['Content-Encoding'] = 'gzip'
            elif self.path == '/fail':
                status, body = 503, b'no'
            elif self.path == '/hang':
                headers['Content-Type'] = 'audio/mpeg'
                body = b'x' * 512
            elif self.path.startswith('/segment') and self.headers.get('Range'):
                if self.headers['Range'] == 'bytes=2-5':
                    status, body = 206, audio[2:6]
                    headers['Content-Range'] = 'bytes 2-5/%s' % len(audio)
                else:
                    status, body = 416, b''
                    headers['Content-Range'] = 'bytes */%s' % len(audio)
            self.send_response(status)
            for key, value in headers.items():
                self.send_header(key, value)
            truncated = self.path in ('/truncated-list', '/empty-segment', '/truncated-segment')
            self.send_header('Content-Length', '100000000' if self.path == '/hang' else str(len(body) + (100 if truncated else 0)))
            if truncated:
                self.close_connection = True
            self.end_headers()
            try:
                self.wfile.write(body)
                self.wfile.flush()
                if self.path == '/hang':
                    time.sleep(2)
            except OSError:
                pass
        def log_message(self, *args):
            pass
    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    server.daemon_threads = True
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    base = 'http://127.0.0.1:%s' % server.server_port
    yield base, calls, audio, seen_headers
    server.shutdown()
    server.server_close()


@pytest.fixture
def relay(origin):
    from relay import RelayServer
    from sessions import SessionManager
    class Sink:
        def __init__(self):
            self.events = []
        def emit(self, event):
            self.events.append(event)
    sink = Sink()
    m = SessionManager(HttpClient(UrlPolicy([origin[0]]), read_timeout=.5), sink)
    server = RelayServer(m)
    descriptor = server.start()
    yield server, m, sink, descriptor
    server.close()


def request(url, method='GET', body=None, headers=None, timeout=3):
    parts = urlsplit(url)
    conn = http.client.HTTPConnection(parts.hostname, parts.port, timeout=timeout)
    conn.request(method, parts.path + ('?' + parts.query if parts.query else ''), body, headers or {})
    response = conn.getresponse()
    result = response.status, dict(response.getheaders()), response.read()
    conn.close()
    return result


def create(relay, origin, path):
    return relay[1].create(Station('id', 'Radio', origin[0] + path, '', False))


def resource_url(session, body):
    return 'http://127.0.0.1:%s' % urlsplit(session.playback_url).port + next(line for line in body.decode().splitlines() if not line.startswith('#'))


def test_client_gone_detects_half_close_and_ignores_live_socket():
    import socket
    from relay import _client_gone
    a, b = socket.socketpair()
    try:
        assert _client_gone(a) is False
        b.sendall(b'hi')
        assert _client_gone(a) is False
        data = a.recv(2)
        assert data == b'hi'
        b.shutdown(socket.SHUT_WR)
        # peer half-closed after we drained data: EOF is "gone"
        assert _client_gone(a) is True
    finally:
        try: a.close()
        except OSError: pass
        try: b.close()
        except OSError: pass


def test_continuous_uses_probe_replays_prefix_and_exact_audio(relay, origin):
    s = create(relay, origin, '/audio')
    status, headers, body = request(s.playback_url)
    assert status == 200 and body == origin[2]
    assert origin[1]['/audio'] == 1
    assert 'Content-Length' not in headers
    assert s.cancel.is_set()


def test_hls_same_fetch_observed_and_segment_hash_and_ranges(relay, origin):
    s = create(relay, origin, '/list')
    status, _, body = request(s.playback_url)
    assert status == 200 and b'MEDIA-SEQUENCE:2' in body
    assert origin[1]['/list'] == 2  # resolver probe plus exactly one relay fetch
    assert relay[2].events[0].details['media_sequence'] == 2
    target = resource_url(s, body)
    assert '127.0.0.1' in target and 'version' not in target
    assert hashlib.sha256(request(target)[2]).digest() == hashlib.sha256(origin[2]).digest()
    status, headers, body = request(target, headers={'Range': 'bytes=2-5'})
    assert status == 206 and body == origin[2][2:6] and headers['Content-Range'].startswith('bytes 2-5/')
    status, headers, body = request(target, headers={'Range': 'bytes=99999-'})
    assert status == 416 and headers['Content-Range'].startswith('bytes */') and body == b''


def test_cancelled_playlist_request_replies_without_waiting_for_client_timeout(relay, origin):
    session = create(relay, origin, '/list')
    resource = session._resources[session._root]
    resource.playlist_lock.acquire()
    results, errors = [], []

    def fetch():
        try:
            results.append(request(session.playback_url, timeout=.5))
        except Exception as error:
            errors.append(error)

    worker = threading.Thread(target=fetch)
    worker.start()
    deadline = time.monotonic() + 1
    while not resource.active and time.monotonic() < deadline:
        time.sleep(.005)
    try:
        assert resource.active, 'request should be waiting on the playlist lock'
        session.cancel.set()
    finally:
        resource.playlist_lock.release()
    worker.join(1)
    assert not worker.is_alive()
    assert errors == []
    assert results and results[0][0] == 404


def test_icy_headers_removed_metadata_event_and_sink_errors_do_not_break_audio(relay, origin):
    s = create(relay, origin, '/icy')
    def emit(event):
        relay[2].events.append(event)
        raise RuntimeError('diagnostics failed')
    relay[2].emit = emit
    status, headers, body = request(s.playback_url)
    assert status == 200 and body == b'abcdefgh'
    assert not any(k.lower() in ('content-length', 'icy-metaint') for k in headers)
    event = relay[2].events[0]
    assert event.kind == 'metadata_observed' and event.session_id == s.id
    assert event.evidence == {'StreamTitle': 'token=secret'}


def test_zero_icy_interval_forwards_unframed_audio_unchanged(relay, origin):
    session = create(relay, origin, '/icy-interval/0')
    status, headers, body = request(session.playback_url)
    assert status == 200 and body == origin[2]
    assert headers['Content-Type'] == 'audio/mpeg'
    assert not any(key.lower() == 'icy-metaint' for key in headers)
    assert not relay[2].events


@pytest.mark.parametrize('interval', ['-1', 'oops', '1.5', '99999999999'])
def test_malformed_icy_interval_rejected_before_audio_headers(relay, origin, interval):
    session = create(relay, origin, '/icy-interval/' + interval)
    status, _, body = request(session.playback_url)
    assert status == 502 and body != origin[2]


def test_control_auth_health_forgery_and_switch(relay, origin):
    base = 'http://127.0.0.1:%s' % relay[3].port
    assert request(base + '/health')[0] == 200
    assert relay[3].control_token.encode() not in request(base + '/health')[2]
    payload = json.dumps({'uuid': 'id', 'name': 'Radio', 'url': origin[0] + '/audio', 'codec': '', 'hls': False})
    assert request(base + '/sessions', 'POST', payload)[0] == 401
    auth = {'Authorization': 'Bearer ' + relay[3].control_token}
    untrusted = json.dumps({'uuid': 'id', 'name': 'Radio', 'url': origin[0] + '/list',
                            'codec': '', 'hls': True, 'ads': {'enabled': True}})
    assert request(base + '/sessions', 'POST', untrusted, auth)[0] == 400
    status, _, body = request(base + '/sessions', 'POST', payload, auth)
    assert status == 201
    first = json.loads(body)
    status, _, body = request(base + '/sessions', 'POST', payload, auth)
    assert status == 201 and request(first['playback_url'])[0] == 404
    current = json.loads(body)
    assert request(base + '/media/forged/forged')[0] == 404
    assert request(current['playback_url'] + '?url=http://127.0.0.1/')[0] == 404
    assert request(base + '/sessions/' + current['id'], 'DELETE', headers=auth)[0] == 204
    assert request(current['playback_url'])[0] == 404


def test_hls_rolling_resources_bounded_and_concurrent_renditions(relay, origin):
    relay[1].resource_limit = 6
    s = create(relay, origin, '/master')
    _, _, master = request(s.playback_url)
    urls = ['http://127.0.0.1:%s' % relay[3].port + line for line in master.decode().splitlines() if not line.startswith('#')]
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(request, urls))
    assert all(result[0] == 200 for result in results)
    assert len({event.details['rendition_id'] for event in relay[2].events}) == 2
    for _ in range(12):
        assert request(urls[0])[0] == 200
        assert s.resource_count <= 6


def test_upstream_failures_and_transformations_are_not_success(relay, origin):
    with pytest.raises(OSError):
        create(relay, origin, '/fail')
    s = create(relay, origin, '/compressed')
    assert request(s.playback_url)[0] == 502
    s = create(relay, origin, '/list')
    route = s.register_many([origin[0] + '/fail'])[0]
    assert request('http://127.0.0.1:%s' % relay[3].port + route)[0] == 503


def test_cancel_shutdown_ends_blocked_reads_within_deadline(relay, origin):
    s = create(relay, origin, '/hang')
    parts = urlsplit(s.playback_url)
    conn = http.client.HTTPConnection(parts.hostname, parts.port, timeout=2)
    conn.request('GET', parts.path)
    response = conn.getresponse()
    assert response.read(512) == b'x' * 512
    started = time.monotonic()
    relay[0].close()
    assert time.monotonic() - started < 12
    assert s.cancel.is_set() and s.source.response.closed
    conn.close()


def test_head_does_not_consume_probe_and_second_get_fails_clearly(relay, origin):
    s = create(relay, origin, '/audio')
    assert request(s.playback_url, 'HEAD')[0] == 200
    assert not s.source.response.closed
    assert request(s.playback_url)[2] == origin[2]
    assert request(s.playback_url)[0] == 404
    assert origin[1]['/audio'] == 1


def test_partial_control_and_worker_limit_shutdown(relay, origin):
    relay[0].close()
    from relay import RelayServer
    from sessions import SessionManager
    server = RelayServer(SessionManager(), worker_limit=1, client_timeout=.3)
    descriptor = server.start()
    client = socket.create_connection(('127.0.0.1', descriptor.port))
    client.sendall(b'GET /health HTTP/1.1\r\nHost: localhost\r\n')
    try:
        time.sleep(.05)
        assert request('http://127.0.0.1:%s/health' % descriptor.port)[0] == 503
        started = time.monotonic()
        server.close()
        assert time.monotonic() - started < 1
    finally:
        client.close()
        server.close()


def test_slow_disconnected_consumer_has_bounded_reads_and_cleanup():
    from relay import RelayServer
    from sessions import SessionManager
    from station_resolver import ResolvedSource
    class Infinite:
        status = 200
        headers = {'content-type': 'audio/mpeg'}
        def __init__(self):
            self.reads, self.closed = 0, False
        def read(self, size):
            self.reads += 1
            return b'a' * size
        def close(self):
            self.closed = True
    upstream = Infinite()
    manager = SessionManager(resolver=lambda *args: ResolvedSource('http://radio.example/', 'continuous', upstream, b'first'))
    server = RelayServer(manager, client_timeout=.15)
    descriptor = server.start()
    session = manager.create(Station('id', 'Radio', 'http://radio.example/', '', False))
    client = socket.socket()
    client.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1024)
    client.connect(('127.0.0.1', descriptor.port))
    client.sendall(('GET %s HTTP/1.1\r\nHost: localhost\r\n\r\n' % urlsplit(session.playback_url).path).encode())
    try:
        time.sleep(.4)
        assert upstream.reads < 200  # kernel buffers plus one 64 KiB application chunk
        assert upstream.closed and session.cancel.is_set()
    finally:
        client.close()
        server.close()


def test_abrupt_disconnect_closes_continuous_origin(relay, origin):
    s = create(relay, origin, '/hang')
    client = socket.create_connection(('127.0.0.1', relay[3].port))
    client.sendall(('GET %s HTTP/1.1\r\nHost: localhost\r\n\r\n' % urlsplit(s.playback_url).path).encode())
    assert client.recv(4096)
    client.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack('ii', 1, 0))
    client.close()
    deadline = time.monotonic() + 2
    # Transport closure can precede handler unwinding and session cancellation.
    while not (s.source.response.closed and s.cancel.is_set()) and time.monotonic() < deadline:
        time.sleep(.02)
    assert s.source.response.closed and s.cancel.is_set()


def test_control_client_and_credential_headers_not_forwarded(relay, origin):
    from control import ControlClient
    control = ControlClient(relay[3])
    assert control.health()['status'] == 'ok'
    result = control.create(Station('id', 'Radio', origin[0] + '/list', '', True))
    s = relay[1].get(result['id'])
    _, _, body = request(result['playback_url'])
    target = resource_url(s, body)
    assert request(target, headers={'Authorization': 'Bearer local-secret', 'Cookie': 'token=local-secret'})[0] == 200
    assert 'Authorization' not in origin[3][-1] and 'Cookie' not in origin[3][-1]
    control.stop(s.id)
    assert request(result['playback_url'])[0] == 404


def test_preview_create_cannot_replace_an_existing_deliberate_session(relay, origin):
    from control import ControlClient
    control = ControlClient(relay[3])
    deliberate = control.create(Station('deliberate', 'Chosen radio', origin[0] + '/list', '', True))
    active = relay[1].get(deliberate['id'])
    assert request(deliberate['playback_url'])[0] == 200
    with pytest.raises(OSError):
        control.create_preview(Station('preview', 'Preview radio', origin[0] + '/list', '', True))
    assert relay[1].get(deliberate['id']) is active
    assert not active.cancel.is_set()


def test_hop_headers_and_invalid_range_never_forwarded_as_success(relay, origin):
    s = create(relay, origin, '/nominated')
    status, headers, body = request(s.playback_url)
    assert status == 200 and body == origin[2]
    assert 'Content-Type' not in headers and 'Set-Cookie' not in headers
    s = create(relay, origin, '/list')
    route = s.register_many([origin[0] + '/bad-range'])[0]
    assert request('http://127.0.0.1:%s' % relay[3].port + route, headers={'Range': 'bytes=2-5'})[0] == 502


def test_playlist_reset_reuses_cue_id_in_new_epoch_but_overlap_does_not(relay, origin):
    s = create(relay, origin, '/reset')
    assert request(s.playback_url)[0] == 200
    assert request(s.playback_url)[0] == 200  # identical window
    assert request(s.playback_url)[0] == 200  # lower first sequence with stable overlap
    starts = [e for e in relay[2].events if e.kind == 'break_start']
    assert len(starts) == 1 and starts[0].details['epoch'] == 0
    assert request(s.playback_url)[0] == 200  # clear non-overlapping reset to zero
    starts = [e for e in relay[2].events if e.kind == 'break_start']
    assert [e.details['epoch'] for e in starts] == [0, 1]
    assert any(e.kind == 'break_unresolved' and e.details['reason'] == 'epoch_changed' for e in relay[2].events)


@pytest.mark.parametrize('path,kind', [('/empty-segment', 'segment'), ('/truncated-list', 'playlist')])
def test_premature_upstream_eof_before_headers_is_502(relay, origin, path, kind):
    s = create(relay, origin, '/list')
    route = s.register_many([origin[0] + path], [kind])[0]
    count = s.resource_count
    status, _, body = request('http://127.0.0.1:%s' % relay[3].port + route)
    assert status == 502 and body == b''
    assert s.resource_count == count
    assert [e.kind for e in relay[2].events] == ['stream_error']
    assert relay[2].events[0].details['reason'] == 'incomplete_upstream_body'


def test_premature_segment_eof_after_headers_terminates_and_observes_error(relay, origin):
    s = create(relay, origin, '/list')
    route = s.register_many([origin[0] + '/truncated-segment'], ['segment'])[0]
    conn = http.client.HTTPConnection('127.0.0.1', relay[3].port, timeout=2)
    try:
        conn.request('GET', route)
        response = conn.getresponse()
        assert response.status == 200  # status was already delivered with first bytes
        with pytest.raises(http.client.IncompleteRead) as error:
            response.read()
        assert error.value.partial == b'part'
        assert relay[2].events[-1].kind == 'stream_error'
        assert relay[2].events[-1].details['reason'] == 'incomplete_upstream_body'
    finally:
        conn.close()


@pytest.mark.parametrize('path,expected', [('/audio', 'audio'), ('/icy', 'icy'), ('/list', 'hls')])
def test_initial_full_body_range_probe_is_accepted(relay, origin, path, expected):
    s = create(relay, origin, path)
    status, headers, body = request(s.playback_url, headers={'Range': 'bytes=0-'})
    assert status == 200
    assert 'Content-Range' not in headers
    if expected == 'hls':
        assert body.startswith(b'#EXTM3U')
        assert request(resource_url(s, body), headers={'Range': 'bytes=2-5'})[0] == 206
        assert 'Range' not in origin[3][-2]  # manifest probe was not forwarded
    else:
        assert body == (b'abcdefgh' if expected == 'icy' else origin[2])
        assert origin[1][path] == 1  # the retained probe remains the sole upstream


@pytest.mark.parametrize('path', ['/audio', '/list'])
@pytest.mark.parametrize('value', ['bytes=1-', 'bytes=0-10', 'bytes=-10', 'invalid'])
def test_nonseekable_resources_reject_other_ranges(relay, origin, path, value):
    s = create(relay, origin, path)
    assert request(s.playback_url, headers={'Range': value})[0] == 416


def test_safe_suffix_routes_are_exact_and_still_relay_ranges(relay, origin):
    s = create(relay, origin, '/list')
    assert s.playback_url.endswith('.m3u8')
    base = 'http://127.0.0.1:%s' % relay[3].port
    for extension in ('ts', 'aac', 'mp3', 'mp4', 'm4s', 'm4a', 'ac3', 'ec3'):
        route = s.register_many([origin[0] + '/segment.' + extension + '?token=secret'], ['segment'])[0]
        assert route.endswith('.' + extension)
        assert 'token' not in route and 'segment' not in route
        assert request(base + route, headers={'Range': 'bytes=2-5'})[0] == 206
        assert request(base + route.rsplit('.', 1)[0] + '.exe')[0] == 404
        assert request(base + route.rsplit('.', 1)[0])[0] == 404
    unknown = s.register_many([origin[0] + '/segment.untrusted'], ['segment'])[0]
    assert '.' not in unknown.rsplit('/', 1)[-1]
    assert request(base + unknown + '.ts')[0] == 404
    assert request(base + unknown)[0] == 200


def test_extensionless_path_named_like_codec_does_not_gain_suffix(relay, origin):
    s = create(relay, origin, '/list')
    route = s.register_many([origin[0] + '/ts'], ['segment'])[0]
    assert '.' not in route.rsplit('/', 1)[-1]


@pytest.mark.parametrize('path,content_type', [('/audio', None), ('/icy', 'audio/mpeg'),
    ('/list', 'application/vnd.apple.mpegurl')])
def test_head_metadata_does_not_claim_fetch_or_observe_before_playback(relay,origin,path,content_type):
    s = create(relay, origin, path)
    calls = origin[1].copy()
    for headers in ({}, {'Range': 'bytes=1-'}):
        status, returned, body = request(s.playback_url, 'HEAD', headers=headers)
        assert status == 200 and body == b''
        assert returned.get('Content-Type') == content_type
        assert 'Content-Length' not in returned and 'icy-metaint' not in returned
        assert origin[1] == calls and not relay[2].events
        assert not s.cancel.is_set() and not s.active
        if s.source.response is not None:
            assert not s.source.response.closed
    status, _, body = request(s.playback_url)
    assert status == 200
    if path == '/list':
        assert body.startswith(b'#EXTM3U')
    else:
        assert body == (b'abcdefgh' if path == '/icy' else origin[2])
        assert origin[1] == calls


def test_head_validates_exact_resources_without_fetching_segments(relay,origin):
    s = create(relay, origin, '/list')
    base = 'http://127.0.0.1:%s' % relay[3].port
    variant = s.register_many([origin[0] + '/variant-a'], ['playlist'])[0]
    segment = s.register_many([origin[0] + '/segment.ts'], ['segment'])[0]
    calls = origin[1].copy()
    assert request(base + variant, 'HEAD')[0] == 200
    assert request(base + segment, 'HEAD')[0] == 405
    for invalid in (s.playback_url + '?url=hidden', s.playback_url[:-5],
                    base + segment[:-3], base + '/media/' + 'a'*48 + '/' + 'b'*48):
        assert request(invalid, 'HEAD')[0] == 404
    assert request(base + '/sessions', 'HEAD')[0] == 405
    assert origin[1] == calls and not relay[2].events and not s.cancel.is_set()
    relay[1].stop(s.id)
    assert request(s.playback_url, 'HEAD')[0] == 404


@pytest.mark.parametrize('path,hint,expected_mime', [
    ('/icy', True, 'audio/mpeg'),
    ('/audio', True, 'application/octet-stream'),
    ('/list', False, 'application/vnd.apple.mpegurl'),
])
def test_control_exposes_resolved_mime_without_consuming_media(relay, origin, path, hint, expected_mime):
    from control import ControlClient
    control = ControlClient(relay[3])
    result = control.create(Station('mime', 'Radio', origin[0] + path, 'WRONG', hint))
    assert result['mime_type'] == expected_mime
    assert request(result['playback_url'])[0] == 200


def test_loopback_relay_start_does_not_resolve_hostname(monkeypatch):
    from relay import RelayServer

    def unexpected_lookup(*args, **kwargs):
        raise AssertionError('Loopback relay startup must not wait for DNS')

    monkeypatch.setattr(socket, 'getfqdn', unexpected_lookup)
    server = RelayServer()
    try:
        descriptor = server.start()
        assert server._server.server_name == '127.0.0.1'
        assert server._server.server_port == descriptor.port
        assert server._server.socket.getsockname() == ('127.0.0.1', descriptor.port)
        assert request('http://127.0.0.1:%s/health' % descriptor.port)[0] == 200
    finally:
        server.close()


@pytest.mark.parametrize('scenario,titles,audio,boundaries', [
    ('explicit', ['AD_START_30', 'AD_START_30', 'AD_STOP', 'AD_STOP'],
     b'AAAABBBBCCCCDDDD', [('break_start', 'explicit'), ('break_end', 'explicit')]),
    ('inferred', ['-', '-', 'Artist - Track', 'Artist - Track'],
     b'AAAABBBBCCCCDDDD', [('break_start', 'inferred'), ('break_end', 'inferred')]),
    ('tracks', ['Artist - One', 'Artist - Two'], b'AAAABBBB', []),
])
def test_icy_marker_observations_keep_metadata_and_exact_audio(
        relay, origin, scenario, titles, audio, boundaries):
    session = create(relay, origin, '/icy-markers/' + scenario)
    status, headers, body = request(session.playback_url)
    assert status == 200 and body == audio
    assert not any(key.lower() == 'icy-metaint' for key in headers)
    events = relay[2].events
    metadata = [event for event in events if event.kind == 'metadata_observed']
    assert [event.evidence['StreamTitle'] for event in metadata] == titles
    assert all(event.source == 'icy' for event in metadata)
    markers = [event for event in events if event.source == 'icy_marker']
    assert [(event.kind, event.details['classification']) for event in markers
            if event.kind.startswith('break_')] == boundaries
    assert all(event.session_id == session.id and event.station_uuid == 'id'
               and event.protocol == 'icy' for event in markers)
    assert session.ad is None and not session.ad_enabled
    candidates = [event for event in markers if event.kind == 'icy_marker_candidate']
    assert [event.evidence['StreamTitle'] for event in candidates] == (
        ['-'] if scenario == 'inferred' else [])
    if scenario == 'explicit':
        assert markers[0].to_dict()['details'] == {
            'classification': 'explicit', 'marker_format': 'ad_command',
            'confidence': 'explicit', 'duration': 30}


def test_adswizz_icy_fields_reach_tracker_through_relay(relay, origin):
    session = create(relay, origin, '/icy-markers/adswizz')
    status, headers, body = request(session.playback_url)

    assert status == 200 and body == b'AAAABBBB'
    assert not any(key.lower() == 'icy-metaint' for key in headers)
    events = relay[2].events
    observed = [event for event in events if event.kind == 'metadata_observed']
    assert len(observed) == 2
    assert observed[0].evidence == {
        'StreamTitle': '', 'adw_ad': 'true', 'insertionType': 'midroll',
        'durationMilliseconds': '30000',
    }
    assert 'opaque-tracking-context' not in str([event.to_dict() for event in events])
    markers = [event for event in events if event.source == 'icy_marker']
    assert [(event.kind, event.details['marker_format'], event.details['classification'])
            for event in markers] == [
                ('break_start', 'adswizz', 'explicit'),
                ('break_end', 'adswizz', 'explicit'),
            ]


def test_adswizz_hls_segments_reach_tracker_through_relay_without_private_fields(relay, origin):
    session = create(relay, origin, '/adswizz-hls')
    status, _, body = request(session.playback_url)

    assert status == 200 and b'#EXTM3U' in body
    markers = [event for event in relay[2].events if event.source == 'adswizz_hls']
    assert [event.kind for event in markers] == ['break_start', 'break_end']
    assert markers[0].details['media_sequence'] == 101
    assert markers[1].details['media_sequence'] == 103
    serialized = str([event.to_dict() for event in relay[2].events])
    assert 'private-context' not in serialized
    assert 'delivery-cdn-cf' not in serialized
    assert 'secret' not in serialized


def observe_marker(session, marker):
    session.observe_icy_metadata({'StreamTitle': marker}, '2026-10-23T00:00:00Z', time.monotonic())


def test_icy_control_requires_auth_rejects_origins_and_caps_body(relay, origin, tmp_path):
    from icy_marker_store import IcyMarkerStore
    relay[1].icy_marker_store = IcyMarkerStore(tmp_path)
    session = create(relay, origin, '/icy')
    observe_marker(session, '-')
    base = 'http://127.0.0.1:%d' % relay[3].port
    auth = {'Authorization': 'Bearer ' + relay[3].control_token}
    payload = json.dumps({'session_id': session.id, 'marker': '-', 'action': 'end'})
    for headers in ({}, {'Authorization': 'Bearer wrong'}, dict(auth, Origin='https://evil.example'),
                    dict(auth, Origin='')):
        assert request(base + '/icy-marker/candidate', headers=headers)[0] == 401
        assert request(base + '/icy-marker/learn', 'POST', payload, headers)[0] == 401
    assert request(base + '/icy-marker/learn', 'POST', ' ' * 4097, auth)[0] == 400
    for data in ('[]', '{}', '{', json.dumps({'session_id': session.id, 'marker': '-', 'action': 'bad'}),
                 json.dumps({'session_id': session.id, 'marker': '-', 'action': 'end', 'station_uuid': 'other'})):
        assert request(base + '/icy-marker/learn', 'POST', data, auth)[0] == 400
    assert relay[1].icy_marker_store.lookup('id', '-') is None


def test_icy_client_learning_is_exact_station_scoped_and_overrides_next_metadata(relay, origin, tmp_path):
    from control import ControlClient
    from icy_marker_store import IcyMarkerStore
    relay[1].icy_marker_store = IcyMarkerStore(tmp_path)
    client = ControlClient(relay[3])
    assert client.current_icy_candidate() is None
    session = create(relay, origin, '/icy')
    observe_marker(session, '-')
    assert client.current_icy_candidate() == {'session_id': session.id, 'station_uuid': 'id', 'marker': '-'}
    with pytest.raises(OSError):
        client.learn_icy_marker(session.id, ' - ', 'end')
    client.learn_icy_marker(session.id, '-', 'end')
    assert IcyMarkerStore(tmp_path).lookup('id', '-') == 'end'
    observe_marker(session, '-')  # same title, newly learned meaning must take precedence
    assert [(e.kind, e.details['classification']) for e in relay[2].events
            if e.source == 'icy_marker' and e.kind == 'break_end'] == [('break_end', 'learned')]
    other = relay[1].create(Station('other', 'Other', origin[0] + '/icy', '', False))
    observe_marker(other, '-')
    assert relay[2].events[-1].details['classification'] == 'inferred'
    restored = relay[1].create(Station('id', 'Radio', origin[0] + '/icy', '', False))
    observe_marker(restored, '-')
    assert relay[2].events[-1].details['classification'] == 'learned'
    assert restored.ad is None


def test_icy_learning_rejects_stale_candidate_session_and_stop(relay, origin, tmp_path):
    from control import ControlClient
    from icy_marker_store import IcyMarkerStore
    relay[1].icy_marker_store = IcyMarkerStore(tmp_path)
    client = ControlClient(relay[3])
    session = create(relay, origin, '/icy')
    observe_marker(session, '-')
    observe_marker(session, '#')
    with pytest.raises(OSError):
        client.learn_icy_marker(session.id, '-', 'end')
    replacement = relay[1].create(Station('other', 'Other', origin[0] + '/icy', '', False))
    observe_marker(replacement, '#')
    with pytest.raises(OSError):
        client.learn_icy_marker(session.id, '#', 'end')
    relay[1].stop(replacement.id)
    assert client.current_icy_candidate() is None
    with pytest.raises(OSError):
        client.learn_icy_marker(replacement.id, '#', 'end')
    assert not (tmp_path / 'icy-markers.json').exists()


def test_icy_marker_store_write_does_not_hold_relay_or_session_locks(relay, origin, tmp_path, monkeypatch):
    from icy_marker_store import IcyMarkerStore

    store = IcyMarkerStore(tmp_path)
    relay[1].icy_marker_store = store
    session = create(relay, origin, '/icy')
    observe_marker(session, '-')
    entered_write = threading.Event()
    finish_write = threading.Event()
    original_learn = store.learn

    def slow_learn(*args):
        entered_write.set()
        assert finish_write.wait(2)
        return original_learn(*args)

    monkeypatch.setattr(store, 'learn', slow_learn)
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        labeling = pool.submit(relay[1].label_icy_marker, session.id, '-', 'end', True)
        try:
            assert entered_write.wait(1)
            lookup = pool.submit(relay[1].get, session.id)
            assert lookup.result(timeout=0.5) is session
        finally:
            finish_write.set()
        assert labeling.result(timeout=2) is True


@pytest.mark.parametrize('change', ['candidate', 'session'])
def test_icy_marker_rule_persists_when_playback_changes_during_write(
        relay, origin, tmp_path, monkeypatch, change):
    from icy_marker_store import IcyMarkerStore

    store = IcyMarkerStore(tmp_path)
    relay[1].icy_marker_store = store
    session = create(relay, origin, '/icy')
    observe_marker(session, '-')
    entered_write = threading.Event()
    finish_write = threading.Event()
    original_learn = store.learn

    def slow_learn(*args):
        entered_write.set()
        assert finish_write.wait(2)
        return original_learn(*args)

    monkeypatch.setattr(store, 'learn', slow_learn)
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        labeling = pool.submit(relay[1].label_icy_marker, session.id, '-', 'end', True)
        assert entered_write.wait(1)
        def change_playback():
            if change == 'candidate':
                with session._lock:
                    session.icy_tracker._candidate = (time.monotonic(), '#')
            else:
                relay[1].stop(session.id)

        replacement = pool.submit(change_playback)
        try:
            replacement.result(timeout=0.5)
        finally:
            finish_write.set()
        assert labeling.result(timeout=2) is True

    assert store.lookup('id', '-') == 'end'
    assert not any(event.kind == 'icy_marker_labeled' for event in relay[2].events)


def test_icy_control_does_not_expose_unsafe_or_oversized_candidate(relay, origin):
    from control import ControlClient
    client = ControlClient(relay[3])
    session = create(relay, origin, '/icy')
    for candidate in ('token=secret', 'https://radio.example/', '\n-', 'é' * 129):
        # Exercise the trust boundary even if future parser variants nominate unsafe data.
        with session._lock:
            session.icy_tracker._candidate = (time.monotonic(), candidate)
        assert client.current_icy_candidate() is None


def test_icy_learning_body_boundary_and_invalid_framing(relay, origin, tmp_path):
    from icy_marker_store import IcyMarkerStore
    relay[1].icy_marker_store = IcyMarkerStore(tmp_path)
    session = create(relay, origin, '/icy')
    observe_marker(session, '-')
    path = '/icy-marker/learn'
    auth = {'Authorization': 'Bearer ' + relay[3].control_token}
    base = 'http://127.0.0.1:%d' % relay[3].port
    payload = json.dumps({'session_id': session.id, 'marker': '-', 'action': 'end'})
    assert request(base + path, 'POST', payload.ljust(4096), auth)[0] == 204
    for extra in ('Content-Length: 2\r\nContent-Length: 2\r\n',
                  'Content-Length: -1\r\n', 'Content-Length: invalid\r\n', '',
                  'Transfer-Encoding: chunked\r\n'):
        client = socket.create_connection(('127.0.0.1', relay[3].port))
        client.settimeout(2)
        try:
            client.sendall(('POST %s HTTP/1.1\r\nHost: localhost\r\nAuthorization: %s\r\n%s\r\n{}' % (
                path, auth['Authorization'], extra)).encode())
            response = http.client.HTTPResponse(client)
            response.begin()
            assert response.status == (401 if 'Transfer-Encoding' in extra else 400)
            response.read()
        finally:
            client.close()


@pytest.mark.parametrize('legacy', [False, True])
def test_icy_candidate_expires_and_disk_failure_does_not_apply_label(relay, origin, tmp_path, monkeypatch, legacy):
    from control import ControlClient
    from icy_marker_store import IcyMarkerStore
    import os
    relay[1].icy_marker_store = IcyMarkerStore(tmp_path)
    session = create(relay, origin, '/icy')
    client = ControlClient(relay[3])
    observe_marker(session, '-')
    def fail(*args):
        raise OSError('private filesystem failure')
    monkeypatch.setattr(os, 'replace', fail)
    previous_events = list(relay[2].events)
    with pytest.raises(OSError):
        if legacy:
            client.learn_icy_marker(session.id, '-', 'end')
        else:
            client.label_icy_marker(session.id, '-', 'end', True)
    assert relay[1].icy_marker_store.lookup('id', '-') is None
    assert relay[2].events == previous_events
    assert not (tmp_path / 'icy-markers.json').exists()
    observe_marker(session, '#')
    observe_marker(session, '-')
    assert relay[2].events[-1].kind == 'break_end'
    assert relay[2].events[-1].details['classification'] == 'inferred'
    client.label_icy_marker(session.id, '-', 'end', False)
    assert relay[2].events[-1].kind == 'icy_marker_labeled'
    assert relay[1].icy_marker_store.lookup('id', '-') is None
    assert not (tmp_path / 'icy-markers.json').exists()
    with session._lock:
        session.icy_tracker._candidate = (time.monotonic() - 301, '-')
    assert client.current_icy_candidate() is None
    with pytest.raises(OSError):
        client.learn_icy_marker(session.id, '-', 'end')


def test_icy_learning_rejects_truncated_json_body_even_when_json_is_complete(relay, origin, tmp_path):
    from icy_marker_store import IcyMarkerStore
    relay[1].icy_marker_store = IcyMarkerStore(tmp_path)
    session = create(relay, origin, '/icy')
    observe_marker(session, '-')
    payload = json.dumps({'session_id': session.id, 'marker': '-', 'action': 'end'}).encode()
    client = socket.create_connection(('127.0.0.1', relay[3].port))
    client.settimeout(2)
    try:
        headers = ('POST /icy-marker/learn HTTP/1.1\r\nHost: localhost\r\n'
                   'Authorization: Bearer %s\r\nContent-Length: %d\r\n\r\n' % (
                       relay[3].control_token, len(payload) + 10))
        client.sendall(headers.encode() + payload)
        client.shutdown(socket.SHUT_WR)
        response = http.client.HTTPResponse(client)
        response.begin()
        assert response.status == 400
        assert relay[1].icy_marker_store.lookup('id', '-') is None
    finally:
        client.close()


@pytest.mark.parametrize('remember', [False, True])
def test_icy_label_applies_now_and_only_persists_when_requested(relay, origin, tmp_path, remember):
    from control import ControlClient
    from icy_marker_store import IcyMarkerStore
    relay[1].icy_marker_store = IcyMarkerStore(tmp_path)
    session = create(relay, origin, '/icy')
    observe_marker(session, '-')
    client = ControlClient(relay[3])
    client.label_icy_marker(session.id, '-', 'end', remember)
    events = relay[2].events
    assert [event.kind for event in events][-2:] == ['icy_marker_labeled', 'break_end']
    assert events[-1].details['classification'] == 'learned'
    assert (tmp_path / 'icy-markers.json').exists() == remember
    assert IcyMarkerStore(tmp_path).lookup('id', '-') == ('end' if remember else None)
    count = len([event for event in events if event.source == 'icy_marker'])
    observe_marker(session, '-')
    assert len([event for event in events if event.source == 'icy_marker']) == count
    replacement = create(relay, origin, '/icy')
    observe_marker(replacement, '-')
    assert events[-1].details['classification'] == ('learned' if remember else 'inferred')


def test_icy_transient_label_needs_no_store_and_rejects_stale_values(relay, origin):
    from control import ControlClient
    client = ControlClient(relay[3])
    session = create(relay, origin, '/icy')
    observe_marker(session, '-')
    client.label_icy_marker(session.id, '-', 'start', False)
    assert relay[2].events[-1].kind == 'icy_marker_labeled'
    observe_marker(session, '#')
    for session_id, marker in ((session.id, '-'), (session.id, ' # '), ('a' * 48, '#')):
        with pytest.raises(OSError):
            client.label_icy_marker(session_id, marker, 'end', False)
    assert relay[2].events[-1].kind != 'icy_marker_labeled'


def test_relay_server_start_after_close_fails():
    from relay import RelayServer
    server = RelayServer()
    server.start()
    server.close()
    with pytest.raises(RuntimeError):
        server.start()


def test_failed_create_reply_stops_the_published_session(relay, origin, monkeypatch):
    import relay as relay_module
    from control import ControlClient
    original = relay_module._Handler._reply
    def failing(self, status, payload=None):
        if status == 201:
            raise BrokenPipeError('client went away')
        return original(self, status, payload)
    monkeypatch.setattr(relay_module._Handler, '_reply', failing)
    with pytest.raises(OSError):
        ControlClient(relay[3]).create(Station('id', 'Radio', origin[0] + '/audio', '', False))
    assert relay[1]._session is None


def test_icy_label_route_preserves_auth_origins_body_bounds_and_boolean_type(relay, origin):
    session = create(relay, origin, '/icy')
    observe_marker(session, '-')
    base = 'http://127.0.0.1:%d' % relay[3].port
    auth = {'Authorization': 'Bearer ' + relay[3].control_token}
    data = {'session_id': session.id, 'marker': '-', 'action': 'end', 'remember': False}
    for headers in ({}, dict(auth, Origin=''), dict(auth, Origin='https://evil.example')):
        assert request(base + '/icy-marker/label', 'POST', json.dumps(data), headers)[0] == 401
    assert request(base + '/icy-marker/label', 'POST', ' ' * 4097, auth)[0] == 400
    for value in (0, 1, None, 'false'):
        assert request(base + '/icy-marker/label', 'POST', json.dumps(dict(data, remember=value)), auth)[0] == 400
    assert not any(event.kind == 'icy_marker_labeled' for event in relay[2].events)


class _Upstream:
    status = 200
    def __init__(self, blocks, error=None, **headers):
        self.blocks, self.error, self.closed = list(blocks), error, False
        self.headers = dict({'content-type': 'audio/mpeg'}, **headers)
    def read(self, size):
        if self.blocks:
            return self.blocks.pop(0)
        if self.error is not None:
            raise self.error
        return b''
    def close(self):
        self.closed = True


def _reconnecting_relay(monkeypatch, upstreams, delays=(0, 0, 0, 0, 0), stable=0):
    import relay as relay_module
    from relay import RelayServer
    from sessions import SessionManager
    from station_resolver import ResolvedSource
    monkeypatch.setattr(relay_module, '_RECONNECT_DELAYS', delays)
    monkeypatch.setattr(relay_module, '_RECONNECT_STABLE', stable)
    calls = []
    def resolver(url, client, cancel):
        calls.append(url)
        upstream = upstreams[len(calls) - 1] if len(calls) <= len(upstreams) else OSError('down')
        if isinstance(upstream, Exception):
            raise upstream
        return ResolvedSource(url, 'continuous', upstream, b'')
    manager = SessionManager(resolver=resolver)
    server = RelayServer(manager)
    server.start()
    session = manager.create(Station('id', 'Radio', 'http://radio.example/live', '', False))
    return server, manager, session, calls


def test_continuous_reconnects_after_upstream_error_and_eof_with_fresh_icy_state(monkeypatch):
    upstreams = [
        # Cut inside a metadata block: stale decoder state would eat 'efgh'.
        _Upstream([b'abcd\x02Stream'], TimeoutError('stalled'), **{'icy-metaint': '4'}),
        _Upstream([b'efgh\x00ij'], **{'icy-metaint': '4'}),
        OSError('refused'),
        _Upstream([b'klmn'], **{'icy-name': 'Live'}),
        _Upstream([b'never'], **{'content-type': 'audio/aac'}),
    ]
    server, manager, session, calls = _reconnecting_relay(monkeypatch, upstreams)
    try:
        status, headers, body = request(session.playback_url)
    finally:
        server.close()
    assert status == 200 and body == b'abcdefghijklmn'
    assert len(calls) == 5 and session.cancel.is_set()
    assert all(item.closed for item in upstreams if not isinstance(item, Exception))


def test_continuous_gives_up_after_five_failed_reconnects(monkeypatch):
    server, manager, session, calls = _reconnecting_relay(
        monkeypatch, [_Upstream([b'abcd'], **{'icy-name': 'Live'})])
    try:
        assert request(session.playback_url)[2] == b'abcd'
    finally:
        server.close()
    assert len(calls) == 6 and session.cancel.is_set()


@pytest.mark.parametrize('stable, headers', [
    (10, {'icy-name': 'Live'}), (0, {'content-length': '4', 'icy-name': 'Live'}), (0, {})])
def test_continuous_does_not_reconnect_short_lived_or_fixed_length_upstream(monkeypatch, stable, headers):
    server, manager, session, calls = _reconnecting_relay(
        monkeypatch, [_Upstream([b'abcd'], **headers), _Upstream([b'again'])], stable=stable)
    try:
        assert request(session.playback_url)[2] == b'abcd'
    finally:
        server.close()
    assert len(calls) == 1


def test_metadata_trickle_does_not_count_as_stable_audio(monkeypatch):
    class Slow(_Upstream):
        def read(self, size):
            if len(self.blocks) == 1:
                time.sleep(.3)
            return super().read(size)
    # Four audio bytes at once, then only an unfinished metadata block after the stable period.
    first = Slow([b'abcd', b'\x01partial'], **{'icy-metaint': '4'})
    server, manager, session, calls = _reconnecting_relay(
        monkeypatch, [first, _Upstream([b'again'])], stable=.15)
    try:
        assert request(session.playback_url)[2] == b'abcd'
    finally:
        server.close()
    assert len(calls) == 1


def test_stop_interrupts_reconnect_backoff(monkeypatch):
    server, manager, session, calls = _reconnecting_relay(
        monkeypatch, [_Upstream([b'abcd'], **{'icy-name': 'Live'})], delays=(30,) * 5)
    try:
        worker = threading.Thread(target=request, args=(session.playback_url,),
                                  kwargs={'timeout': 5}, daemon=True)
        worker.start()
        time.sleep(.3)
        assert worker.is_alive()  # Held in the backoff, not finished.
        manager.stop(session.id)
        worker.join(2)
        assert not worker.is_alive() and len(calls) == 1
    finally:
        server.close()


def test_hls_playlist_with_latin1_title_and_loose_syntax_is_relayed(relay, origin):
    s = create(relay, origin, '/latin1-hls')
    status, _, body = request(s.playback_url)
    assert status == 200 and b'Caf\xef\xbf\xbd\tlive\n/media/' in body and not body.endswith(b' \n')
    assert request(resource_url(s, body))[2] == origin[2]
