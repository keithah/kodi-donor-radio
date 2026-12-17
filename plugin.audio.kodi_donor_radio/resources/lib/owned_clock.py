# SPDX-License-Identifier: GPL-2.0-or-later
"""Session-owned controlled-fixture clock. No public Kodi time fallback.

The injected estimator factory must load the verified frozen V2 implementation.
Callbacks only mutate bounded memory; the monitoring loop owns transport IO.
"""
import ctypes
from dataclasses import dataclass, replace
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
import sys
import threading
import uuid

URL = 'http://127.0.0.1:18789/live/index.m3u8'
SESSION_ROOT = Path('/private/tmp/kodi-audio-validation-20261027/native-pause-repair/owned-renderer/clock-sessions')
FRESH_NS = 100_000_000
MAX_QUERY_NS = 5_000_000
TOTAL_SAMPLES = 8_641_536


def _mach_clock():
    if sys.platform != 'darwin':
        return lambda: (_ for _ in ()).throw(RuntimeError('Mach clock requires macOS'))
    lib = ctypes.CDLL('/usr/lib/libSystem.B.dylib')
    class Timebase(ctypes.Structure):
        _fields_ = [('numer', ctypes.c_uint32), ('denom', ctypes.c_uint32)]
    info = Timebase()
    lib.mach_timebase_info.argtypes = [ctypes.POINTER(Timebase)]
    lib.mach_timebase_info.restype = ctypes.c_int
    if lib.mach_timebase_info(ctypes.byref(info)) or not info.denom:
        raise RuntimeError('Mach timebase unavailable')
    lib.mach_absolute_time.argtypes = []
    lib.mach_absolute_time.restype = ctypes.c_uint64
    return lambda: lib.mach_absolute_time()*info.numer//info.denom


mach_host_ns = _mach_clock()


def _uint(value):
    return type(value) is int and 0 <= value <= 2**63-1


def _hex(value, length):
    return isinstance(value, str) and re.fullmatch('[0-9a-f]{%d}' % length, value) is not None


def _json(raw):
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError('duplicate_json_key')
            result[key] = value
        return result
    value = json.loads(raw, object_pairs_hook=pairs,
                       parse_constant=lambda _: (_ for _ in ()).throw(ValueError('nonfinite_json')))
    if not isinstance(value, dict):
        raise ValueError('object_required')
    return value


MONITOR_READY_FIELDS = (
    'nonce', 'timeline_sha256', 'native_pid', 'player_mode', 'requested_core',
    'video_queue_tenths', 'video_extradata_hex', 'output_backend',
    'hal_contract_version', 'device_uid', 'device_format', 'lifecycle_capability',
    'hal_phase', 'hal_clock_version',
)


def monitor_ready_payload(binding):
    """Canonical field selection shared by the monitor and resolver."""
    ready = {key: binding[key] for key in MONITOR_READY_FIELDS
             if key in binding and binding[key] is not None
             and (key != 'output_backend' or binding[key] != 'ae')}
    ready['kind'] = 'owned_monitor_ready'
    return ready


@dataclass(frozen=True)
class OwnedClockBinding:
    nonce: str
    incarnation: object
    timeline_sha256: str
    first_packet_sha256: str
    selected_url: str
    launch_mach_ns: int
    native_pid: int
    rate: int = 48000
    source_origin: int = 0
    player_mode: str = "paplayer_pcm_v1"
    requested_core: str = "PAPlayer"
    video_queue_tenths: object = None
    video_extradata_hex: object = None
    output_backend: str = 'ae'
    hal_contract_version: object = None
    device_uid: object = None
    device_format: object = None
    lifecycle_capability: object = None
    hal_phase: object = None
    hal_clock_version: object = None

    def __post_init__(self):
        hal = self.output_backend == 'hal_callback_v1'
        expected_format = dict(rate=48000, frames=512, channels=2, buffers=1, format='float32_interleaved')
        if (self.output_backend not in ('ae', 'hal_callback_v1')
                or (hal and (self.player_mode != 'videoplayer_video_v1'
                    or type(self.hal_contract_version) is not int or self.hal_contract_version != 1
                    or self.hal_phase not in ('controls','clock')
                    or (self.hal_phase=='clock' and (type(self.hal_clock_version) is not int or self.hal_clock_version!=1))
                    or (self.hal_phase=='controls' and self.hal_clock_version is not None)
                    or self.device_uid != 'BuiltInSpeakerDevice'
                    or self.device_format != expected_format
                    or any(type(self.device_format[k]) is not type(v) for k,v in expected_format.items())
                    or self.lifecycle_capability != 'retained_exposed_context_until_process_exit'))
                or (not hal and any(v is not None for v in (self.hal_contract_version,
                    self.device_uid,self.device_format,self.lifecycle_capability,self.hal_phase,self.hal_clock_version)))):
            raise ValueError('invalid_output_backend_binding')
        if ((self.player_mode,self.requested_core) not in (("paplayer_pcm_v1","PAPlayer"),("videoplayer_pcm_v1","VideoPlayer"),("videoplayer_video_v1","VideoPlayer"))
                or (self.player_mode=="videoplayer_video_v1" and (type(self.video_queue_tenths) is not int or self.video_queue_tenths!=40))
                or (self.player_mode!="videoplayer_video_v1" and self.video_queue_tenths is not None)
                or (self.player_mode=="videoplayer_video_v1" and self.video_extradata_hex!="00")
                or (self.player_mode!="videoplayer_video_v1" and self.video_extradata_hex is not None)
                or not _hex(self.nonce,32) or (self.incarnation is not None and not _hex(self.incarnation,32))
                or not _hex(self.timeline_sha256,64) or not _hex(self.first_packet_sha256,64)
                or not _uint(self.launch_mach_ns) or not _uint(self.native_pid) or not self.native_pid
                or type(self.rate) is not int or self.rate != 48000
                or type(self.source_origin) is not int or self.source_origin != 0):
            raise ValueError('invalid_owned_binding')


@dataclass(frozen=True)
class OwnedCommand:
    nonce: str
    incarnation: object
    revision: int
    state: str
    issued_mach_ns: int

    def wire(self):
        if self.incarnation is None:
            raise ValueError('command_not_bound')
        return ('v1 %s %s %d %s %d\n' % (self.nonce,self.incarnation,self.revision,
                                        self.state,self.issued_mach_ns)).encode('ascii')


@dataclass(frozen=True)
class OwnedClockSnapshot:
    valid: bool = False
    reasons: tuple = ('waiting',)
    seconds: object = None
    query_host_ns: object = None
    row_sequence: object = None
    row_sha256: object = None
    native_generation: object = None
    generation: int = 0
    authorization_ns: object = None
    proof_id: object = None
    proof_sha256: object = None
    backend: str = 'ae'
    query_start_ns: object = None
    query_end_ns: object = None
    segment_sha256: object = None
    applied_sequence: object = None
    applied_sha256: object = None
    effective_intent: object = None
    playback_epoch: object = None
    gain_epoch: object = None
    device_generation: object = None
    stream_generation: object = None
    source_zero_sequence: object = None
    source_zero_sha256: object = None
    source_zero_ticks: object = None
    timebase_numer: object = None
    timebase_denom: object = None
    initial_deadline_ns: object = None


class OwnedClockProvider:
    def __init__(self, binding, estimator_factory, now_ns=mach_host_ns):
        if binding.output_backend != 'ae':
            raise ValueError('ae_provider_backend_mismatch')
        self.binding, self.now_ns = binding, now_ns
        self.estimator = estimator_factory()
        self.lock = threading.RLock()
        self.generation = 0
        self.retired = False
        self.reason = 'waiting_hello'
        self._hello = None
        self._commands = [OwnedCommand(binding.nonce,binding.incarnation,1,'waiting',binding.launch_mach_ns)]
        self._sequence = 0
        self._ack = 0
        self._ack_applied = 0
        self._native_generation = self._guard_generation = None
        self._epoch = self._counter = None
        self._host_generation = self._host_identity = None
        self._last_query = None
        self._last = OwnedClockSnapshot()
        if binding.selected_url != URL:
            self.retire('route_mismatch')

    def _invalidate(self, reason):
        self.reason = reason
        self.estimator.clear_anchor()
        self._last = OwnedClockSnapshot(reasons=(reason,),generation=self.generation)

    def retire(self, reason):
        with self.lock:
            if not self.retired:
                self.retired = True
                self.generation += 1
                self._invalidate(reason)

    def route(self, selected_url):
        if selected_url != URL or selected_url != self.binding.selected_url:
            self.retire('route_mismatch')

    def bind_hello(self, hello):
        with self.lock:
            b = self.binding
            valid = (isinstance(hello,dict) and hello.get('output_backend','ae')=='ae' and type(hello.get('protocol')) is int and hello['protocol']==1
                and hello.get('player_mode','paplayer_pcm_v1')==b.player_mode
                and hello.get('requested_core','PAPlayer')==b.requested_core
                and hello.get('video_extradata_hex')==b.video_extradata_hex
                and hello.get('video_queue_tenths')==b.video_queue_tenths
                and (b.video_queue_tenths is None or type(hello.get('video_queue_tenths')) is int)
                and hello.get('nonce')==b.nonce and _hex(hello.get('incarnation'),32)
                and (b.incarnation is None or hello['incarnation']==b.incarnation)
                and hello.get('timeline_sha256')==b.timeline_sha256
                and hello.get('first_packet_sha256')==b.first_packet_sha256
                and type(hello.get('native_pid')) is int and hello['native_pid']==b.native_pid
                and type(hello.get('stream_generation')) is int and hello['stream_generation']==1
                and hello.get('qualification_scope')=='controlled_fixture'
                and _uint(hello.get('native_open_mach_ns'))
                and b.launch_mach_ns <= hello['native_open_mach_ns'] <= self.now_ns())
            if not valid or (self._hello is not None and self._hello != hello):
                self.retire('hello_mismatch')
                return False
            # Even retired evidence can bind controls so a valid pause is not lost.
            self.binding = replace(b, incarnation=hello['incarnation'])
            self._hello = dict(hello)
            self._commands = [replace(c,incarnation=hello['incarnation']) for c in self._commands]
            if any(c.issued_mach_ns < hello['native_open_mach_ns'] for c in self._commands[1:]):
                self.retire('control_before_open')
            return not self.retired

    def control(self, state, issued_ns=None):
        """Invalidate synchronously; never perform transport or await native ack."""
        with self.lock:
            issued = self.now_ns() if issued_ns is None else issued_ns
            if (state not in ('play','pause','resume','stop') or not _uint(issued)
                    or issued <= self._commands[-1].issued_mach_ns or len(self._commands)>=64
                    or (self._hello and issued < self._hello['native_open_mach_ns'])
                    or self._commands[-1].state=='stop'
                    or (state=='play' and self._commands[-1].state!='waiting')
                    or (state in ('pause','resume') and self._commands[-1].state=='waiting')):
                self.retire('invalid_callback_control')
                return None
            command = OwnedCommand(self.binding.nonce,self.binding.incarnation,
                                   len(self._commands)+1,state,issued)
            self._commands.append(command)
            if not self.retired:
                self.generation += 1
                self._invalidate('callback_'+state)
            if state=='stop':
                self.retire('callback_stop')
            return command

    def pending_commands(self):
        with self.lock:
            return tuple(self._commands) if self._hello else ()

    def _host_evidence(self, row, own):
        b = self.binding
        if (own.get('player_mode','paplayer_pcm_v1') != b.player_mode
                or own.get('requested_core','PAPlayer') != b.requested_core
                or own.get('video_extradata_hex') != b.video_extradata_hex
                or own.get('video_queue_tenths') != b.video_queue_tenths
                or (b.video_queue_tenths is not None and type(own.get('video_queue_tenths')) is not int)):
            self.retire('player_mode_mismatch'); return False
        if b.player_mode == 'videoplayer_video_v1':
            host=row.get('host_representation')
            expected=dict(video_extradata_hex='00',version=1,stream_type='video',codec='rawvideo',fourcc=0x30323449,
                width=16,height=16,fps_rate=10,fps_scale=1,packet_bytes=384,packet_duration_s=.1,lead_frames=60)
            accepted=row.get('accepted_adddata_frames')
            if (not isinstance(host,dict) or any(type(host.get(k)) is not type(v) or host[k]!=v for k,v in expected.items())
                    or host.get('failed') is not False or not _uint(host.get('video_frames'))
                    or not _uint(accepted) or accepted>8641536 or host['video_frames']>accepted//4800+60):
                self.retire('video_control_evidence');return False
        if b.requested_core != 'VideoPlayer':
            return True  # Archived v1 PAPlayer rows retain their original interpretation.
        before, after = own.get('host_mode_generation_before'), own.get('host_mode_generation_after')
        caller, observed = own.get('host_caller_id'), own.get('host_caller_observed_mach_ns')
        override = row.get('host_override')
        if (any(not _uint(v) for v in (before,after,caller,observed)) or not before or after<before
                or (self._host_generation is not None and after<self._host_generation)
                or own.get('host_override_applicable') is not False
                or type(own.get('host_mode_armed')) is not bool
                or not isinstance(override,dict)
                or any(override.get(k) is not False for k in ('enabled','active','failed'))
                or any(type(override.get(k)) is not int or override[k]!=0 for k in ('starts','ends','outstanding'))):
            self.retire('player_mode_evidence'); return False
        identity = (caller,observed)
        if caller:
            if (own.get('host_caller_name')!='VideoPlayer'
                    or any(type(own.get(k)) is not int or own[k]!=0 for k in ('host_caller_identity_status','host_caller_name_status'))
                    or not self._hello['native_open_mach_ns'] <= observed <= self.now_ns()
                    or (self._host_identity is not None and identity!=self._host_identity)):
                self.retire('player_caller_mismatch'); return False
            self._host_identity = identity
        elif (self._host_identity is not None or observed or own['host_mode_armed']
                or own.get('host_caller_name')!='' or own.get('host_caller_identity_status')!=-1
                or own.get('host_caller_name_status')!=-1):
            self.retire('player_caller_mismatch'); return False
        if self._host_generation != after:
            self.generation += 1
            self.estimator.clear_anchor()
        self._host_generation = after
        return bool(caller and own['host_mode_armed'] and before==after)

    def ingest(self, raw):
        """Consume every complete clock line exactly once, before any estimator update."""
        with self.lock:
            digest = hashlib.sha256(raw).hexdigest()
            try:
                if len(raw)>16384:
                    raise ValueError('row_bound')
                row = _json(raw)
            except (ValueError,UnicodeError,RecursionError):
                self.retire('malformed_row')
                return self.snapshot()
            if row.get('kind') != 'clock_sample':
                return self.snapshot()
            own = row.get('ownership')
            # Terminal observations take precedence even if their timing numbers are broken.
            if (row.get('failed') is True or row.get('drained') is True
                    or row.get('control_state') in ('stop','drained')):
                self.retire('native_terminal')
            if self.retired:
                return self.snapshot()
            if not self._hello or not isinstance(own,dict):
                self.retire('unbound_row')
                return self.snapshot()
            b = self.binding
            integers = ('protocol','observation_sequence','control_revision','control_issued_mach_ns',
                        'control_applied_mach_ns','state_generation_before','state_generation_after',
                        'stream_generation','output_guard_generation')
            if (any(not _uint(own.get(k)) for k in integers) or own['protocol']!=1
                    or own.get('nonce')!=b.nonce or own.get('incarnation')!=b.incarnation
                    or own.get('timeline_sha256')!=b.timeline_sha256 or own['stream_generation']!=1
                    or any(type(own.get(k)) is not bool for k in ('eligible','source_zero_confirmed','output_guard_valid'))
                    or own.get('output_guard_scope')!='fixture_default_device_observation'
                    or own['observation_sequence'] != self._sequence+1):
                self.retire('ownership_or_sequence')
                return self.snapshot()
            self._sequence = own['observation_sequence']
            host_valid = self._host_evidence(row, own)
            if self.retired: return self.snapshot()
            reason = own.get('reason')
            pending = ('eligible','output_guard_unarmed','qos_unconfirmed','generation_changed',
                       'source_unconfirmed','speed_resume_required','control_inactive')
            if reason not in pending or (not own['output_guard_valid'] and own['output_guard_generation']!=1):
                self.retire('native_retired')
                return self.snapshot()
            if (own['source_zero_confirmed'] and
                    (type(row.get('first_source_pts')) not in (int,float) or row['first_source_pts']!=0)):
                self.retire('source_zero_mismatch')
                return self.snapshot()
            revision = own['control_revision']
            if revision > len(self._commands) or revision < self._ack or revision > self._ack+1:
                self.retire('control_ack_sequence')
                return self.snapshot()
            if revision:
                command = self._commands[revision-1]
                if (own['control_state']!=command.state or own['control_issued_mach_ns']!=command.issued_mach_ns
                        or own['control_applied_mach_ns'] < max(command.issued_mach_ns,self._hello['native_open_mach_ns'])
                        or (revision==self._ack and own['control_applied_mach_ns']!=self._ack_applied)
                        or (revision>self._ack and own['control_applied_mach_ns']<self._ack_applied)):
                    self.retire('control_ack_mismatch')
                    return self.snapshot()
            elif own['control_state']!='unbound' or own['control_issued_mach_ns'] or own['control_applied_mach_ns']:
                self.retire('control_ack_mismatch')
                return self.snapshot()
            self._ack, self._ack_applied = revision, own['control_applied_mach_ns']
            before, after = own['state_generation_before'], own['state_generation_after']
            guard = own['output_guard_generation']
            epoch, counter = row.get('source_epoch'), row.get('accepted_adddata_frames')
            # Independent irreversible evidence cannot be hidden by a broken delay,
            # query timestamp or playback flag in the same owned observation.
            if ((_uint(epoch) and self._epoch is not None and epoch!=self._epoch)
                    or (_uint(counter) and self._counter is not None and counter<self._counter)
                    or (self._native_generation is not None and after<self._native_generation)
                    or (self._guard_generation is not None and guard<self._guard_generation)
                    or (_uint(counter) and counter>TOTAL_SAMPLES)):
                self.retire('epoch_counter_or_generation_rewind')
                return self.snapshot()
            ints = ('steady_ns','mach_absolute_ns','delay_query_start_steady_ns',
                    'delay_query_end_steady_ns','accepted_adddata_frames','source_epoch')
            delay = row.get('audioengine_delay_s')
            if (any(not _uint(row.get(k)) for k in ints)
                    or any(type(row.get(k)) is not bool for k in ('playback_started','failed','drained','renderer_qos_request_confirmed'))
                    or type(delay) not in (float,int) or not 0 <= delay <= 2**63-1 or not math.isfinite(delay)):
                self._invalidate('invalid_schema')
                return self.snapshot()
            if self._native_generation != after or self._guard_generation != guard:
                self.generation += 1
                self.estimator.clear_anchor()
            self._native_generation,self._guard_generation = after,guard
            qs,qe = row['delay_query_start_steady_ns'],row['delay_query_end_steady_ns']
            start = row['mach_absolute_ns']+qs-row['steady_ns']
            query = row['mach_absolute_ns']+(qs+qe)//2-row['steady_ns']
            now = self.now_ns()
            reasons = []
            if not 0 <= now-query <= FRESH_NS or (self._last_query is not None and query<=self._last_query):
                reasons.append('query_freshness')
            self._last_query = query
            if not 0 <= qe-qs <= MAX_QUERY_NS:
                reasons.append('query_width')
            if (revision != len(self._commands) or self._commands[-1].state not in ('play','resume')
                    or row.get('control_state') != own['control_state'] or start <= self._ack_applied):
                reasons.append('control_pending')
            if (not host_valid or before!=after or not own['eligible'] or reason!='eligible' or not own['source_zero_confirmed']
                    or not own['output_guard_valid'] or not row['renderer_qos_request_confirmed']
                    or not row['playback_started'] or row.get('first_source_pts')!=0):
                reasons.append('native_unqualified')
            if reasons:
                self.estimator.clear_anchor()
                result = None
            else:
                result = self.estimator.update(row)
                reasons.extend(result['reasons'])
            checked = self.now_ns()
            if not 0 <= checked-query <= FRESH_NS:
                reasons.append('evaluation_freshness')
                self.estimator.clear_anchor()
            elif result is not None:
                # Only fully validated, fresh estimator inputs establish or advance
                # source baselines; stale/future rows cannot poison later checks.
                self._epoch,self._counter = epoch,counter
            self._last = OwnedClockSnapshot(not reasons,tuple(dict.fromkeys(reasons)),
                result['seconds'] if result and not reasons else None,query,self._sequence,digest,
                after,self.generation,checked)
            return self._last

    def snapshot(self):
        with self.lock:
            now = self.now_ns()
            last = self._last
            reasons = list(last.reasons)
            if self.retired:
                reasons.append(self.reason)
            if last.generation != self.generation:
                reasons.append('superseded_generation')
            if last.query_host_ns is None or not 0 <= now-last.query_host_ns <= FRESH_NS:
                reasons.append('snapshot_freshness')
            return replace(last,valid=last.valid and not reasons,seconds=last.seconds if last.valid and not reasons else None,
                           reasons=tuple(dict.fromkeys(reasons)),authorization_ns=now)

    def authorize(self, evidence, action):
        """Recheck and run a bounded in-memory decision under the callback lock."""
        with self.lock:
            current = self.snapshot()
            if (not current.valid or current.generation!=evidence.generation
                    or not evidence.valid or current.native_generation!=evidence.native_generation
                    or not 0 <= self.now_ns()-evidence.query_host_ns <= FRESH_NS):
                return False
            return action(current)


class OwnedTransportError(RuntimeError):
    pass


def _identity(st):
    return st.st_dev,st.st_ino


def _private(st, directory=False):
    return (st.st_uid==os.getuid() and stat.S_IMODE(st.st_mode)==(0o700 if directory else 0o600)
            and (stat.S_ISDIR(st.st_mode) if directory else stat.S_ISREG(st.st_mode) and st.st_nlink==1))


def _open_directory(path):
    """Walk without following even an intermediate symlink."""
    fd = os.open('/',os.O_RDONLY|os.O_DIRECTORY)
    try:
        for component in Path(path).absolute().parts[1:]:
            next_fd = os.open(component,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW,dir_fd=fd)
            os.close(fd)
            fd = next_fd
        return fd
    except BaseException:
        os.close(fd)
        raise


def _rename_exclusive(fd, source, destination):
    # RENAME_EXCL is the same macOS primitive used by the native hello publisher.
    if sys.platform != 'darwin':
        raise OwnedTransportError('exclusive_rename_requires_macos')
    lib = ctypes.CDLL('/usr/lib/libSystem.B.dylib',use_errno=True)
    rename = lib.renameatx_np
    rename.argtypes = [ctypes.c_int,ctypes.c_char_p,ctypes.c_int,ctypes.c_char_p,ctypes.c_uint]
    rename.restype = ctypes.c_int
    if rename(fd,source.encode(),fd,destination.encode(),0x00000004):
        code = ctypes.get_errno()
        raise OSError(code,os.strerror(code))


class OwnedClockTransport:
    """Pinned private session, immutable hello/commands, bounded append-only reads."""
    @classmethod
    def create(cls, root, binding):
        root = Path(root)
        parent = _open_directory(root)
        try:
            os.mkdir(binding.nonce,0o700,dir_fd=parent)
        finally:
            os.close(parent)
        return cls(root/binding.nonce)

    def __init__(self, directory):
        self.directory = Path(directory)
        self.fd = _open_directory(directory)
        self.identity = os.fstat(self.fd)
        if not _private(self.identity,True):
            os.close(self.fd)
            raise OwnedTransportError('session_permissions')
        self.hello = None
        self.ledger = None
        self.ledger_identity = None
        self.offset = 0
        self.pending = b''
        self.commands = {}
        self.gain_commands = {}
        self.binding = None
        self.device_generation = None
        self._gain_lock = threading.Lock()
        self.failed = False

    def _check_directory(self):
        fd = _open_directory(self.directory)
        try:
            st = os.fstat(fd)
            if not _private(st,True) or _identity(st)!=_identity(self.identity):
                raise OwnedTransportError('session_replaced')
        finally:
            os.close(fd)

    def _read_immutable(self, name, limit):
        fd = os.open(name,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK,dir_fd=self.fd)
        try:
            before = os.fstat(fd)
            if not _private(before) or before.st_size>limit:
                raise OwnedTransportError('immutable_file_bound_or_type')
            raw = os.read(fd,limit+1)
            after = os.fstat(fd)
            current = os.stat(name,dir_fd=self.fd,follow_symlinks=False)
            fingerprint = lambda s: (_identity(s),s.st_size,s.st_mtime_ns,s.st_ctime_ns)
            if fingerprint(before)!=fingerprint(after) or fingerprint(after)!=fingerprint(current) or len(raw)!=before.st_size:
                raise OwnedTransportError('immutable_file_changed')
            return raw,fingerprint(after)
        finally:
            os.close(fd)

    def poll(self, provider):
        try:
            if self.failed:
                raise OwnedTransportError('transport_retired')
            self._check_directory()
            try:
                hello = self._read_immutable('hello.json',2048)
            except FileNotFoundError:
                if self.hello is not None:
                    raise OwnedTransportError('hello_removed')
                return ()
            if self.hello is not None and hello!=self.hello:
                raise OwnedTransportError('hello_changed')
            if self.hello is None:
                self.hello = hello
                provider.bind_hello(_json(hello[0]))
            for name,expected in list(self.commands.items()):
                if self._read_immutable(name,512)!=expected:
                    raise OwnedTransportError('command_changed')
            with self._gain_lock:
                gain_commands = list(self.gain_commands.items())
            for name,expected in gain_commands:
                if self._read_immutable(name,2048)!=expected:
                    raise OwnedTransportError('gain_command_changed')
            st = os.stat('native.jsonl',dir_fd=self.fd,follow_symlinks=False)
            if not _private(st):
                raise OwnedTransportError('ledger_type')
            if self.ledger is None:
                self.ledger = os.open('native.jsonl',os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK,dir_fd=self.fd)
                self.ledger_identity = _identity(os.fstat(self.ledger))
            if _identity(st)!=self.ledger_identity or not _private(os.fstat(self.ledger)):
                raise OwnedTransportError('ledger_replaced')
            if st.st_size<self.offset or st.st_size-self.offset>262144:
                raise OwnedTransportError('ledger_size_or_backlog')
            data = os.read(self.ledger,262145)
            if len(data)>262144:
                raise OwnedTransportError('ledger_batch_bound')
            self.offset += len(data)
            current = os.stat('native.jsonl',dir_fd=self.fd,follow_symlinks=False)
            if not _private(current) or _identity(current)!=self.ledger_identity or current.st_size<self.offset:
                raise OwnedTransportError('ledger_changed_during_read')
            self._check_directory()
            lines = (self.pending+data).split(b'\n')
            self.pending = lines.pop()
            if any(len(line)>16384 for line in lines+[self.pending]):
                raise OwnedTransportError('ledger_line_bound')
            result = []
            for line in lines:
                row = _json(line)
                kind=row.get('kind')
                if kind=='clock_sample' or (isinstance(kind,str) and kind.startswith('hal_')):
                    result.append(provider.ingest(line))
            return tuple(result)
        except (OSError,ValueError,UnicodeError,RecursionError,RuntimeError,OwnedTransportError) as exc:
            self.failed = True
            provider.retire('transport_invalid')
            raise OwnedTransportError('transport_invalid') from exc

    def flush_commands(self, provider):
        """Monitoring loop only. Hidden temp then macOS exclusive atomic rename."""
        try:
            self._check_directory()
            first_error = None
            for command in provider.pending_commands():
                name = 'command-%06d.txt' % command.revision
                if name in self.commands:
                    continue
                # Attempt every pending command in order even after an
                # Continue after a failed revision only when that revision
                # is already committed on disk (rename succeeded; e.g. a
                # readback failure). Failures before commit (open/wire/short
                # write/rename) leave a gap, so stop: publishing later
                # revisions would strand the native reader at the barrier.
                # The first error is reported after the loop.
                on_disk = False
                temp = '.command-'+uuid.uuid4().hex+'.tmp'
                try:
                    try:
                        fd = os.open(temp,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600,dir_fd=self.fd)
                        try:
                            wire = command.wire()
                            os.fchmod(fd,0o600)
                            if os.write(fd,wire)!=len(wire):
                                raise OwnedTransportError('command_short_write')
                        finally:
                            os.close(fd)
                        _rename_exclusive(self.fd,temp,name)
                        temp = None
                        on_disk = True
                    finally:
                        if temp is not None:
                            try:
                                os.unlink(temp,dir_fd=self.fd)
                            except OSError:
                                pass
                    self.commands[name] = self._read_immutable(name,512)
                except (OSError,ValueError,OwnedTransportError) as exc:
                    if first_error is None:
                        first_error = exc
                    if not on_disk:
                        # A pre-existing file means the revision is already on
                        # disk (e.g. EEXIST collision). Only stop when the
                        # revision never reached disk.
                        try:
                            os.stat(name, dir_fd=self.fd)
                            on_disk = True
                        except OSError:
                            break
            if first_error is not None:
                raise first_error
        except (OSError,ValueError,OwnedTransportError) as exc:
            self.failed = True
            provider.retire('command_transport_invalid')
            raise OwnedTransportError('command_transport_invalid') from exc

    def close(self):
        if self.ledger is not None:
            os.close(self.ledger)
            self.ledger = None
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None

    def write_gain(self, command):
        """Exclusive immutable gain records; one serialized owner, no overwrites."""
        with self._gain_lock:
            try:
                self._check_directory()
                b = self.binding
                if (self.failed or b is None or b.output_backend != 'hal_callback_v1'
                        or command.nonce != b.nonce or command.incarnation != b.incarnation
                        or command.timeline_sha256 != b.timeline_sha256
                        or command.device_generation != self.device_generation
                        or command.revision != len(self.gain_commands)+1):
                    raise OwnedTransportError('gain_sequence_or_binding')
                name = 'gain-%06d.json' % command.revision
                temp = '.gain-'+uuid.uuid4().hex+'.tmp'
                try:
                    fd = os.open(temp,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600,dir_fd=self.fd)
                    try:
                        wire = command.wire()
                        os.fchmod(fd,0o600)
                        if len(wire)>2048 or os.write(fd,wire)!=len(wire):
                            raise OwnedTransportError('gain_short_write')
                    finally:
                        os.close(fd)
                    _rename_exclusive(self.fd,temp,name)
                    temp = None
                finally:
                    if temp is not None:
                        try:
                            os.unlink(temp,dir_fd=self.fd)
                        except OSError:
                            pass
                self.gain_commands[name] = self._read_immutable(name,2048)
            except (OSError,ValueError,OwnedTransportError) as exc:
                self.failed = True
                raise OwnedTransportError('gain_transport_invalid') from exc
