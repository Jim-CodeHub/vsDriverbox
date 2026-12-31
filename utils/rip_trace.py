"""Bounded passive RIP diagnostics. Never changes pixels, files or wire bytes.

sendall completion is a local socket observation, NOT a printer acknowledgement.
File disappearance is NOT proof of RIP consumption. No active device queries.
"""
import atexit
from collections import OrderedDict
from contextlib import contextmanager
import os
from pathlib import Path
import struct
import threading
import time
import uuid
import zlib


def enabled():
    return os.environ.get('DAODAI_RIP_TRACE', '1').lower() not in ('0', 'false', 'off')


def emit(stage, **fields):
    try:
        if enabled():
            from utils.clock_trace import event
            event('rip.trace', stage, **fields)
    except Exception:
        pass


def header_fields(header, fmt):
    data = bytes(header)
    out = dict(header_format=fmt, raw_header_hex=data[:280].hex(), header_bytes=len(data))
    if fmt == 'new' and len(data) >= 280:
        vals = struct.unpack_from('<6I', data)
        out.update(zip(('x_dpi', 'y_dpi', 'width', 'height', 'bits', 'colors'), vals))
        out['pass_mode_raw_word44'] = struct.unpack_from('<I', data, 44)[0]
        out['row_bytes_per_color'] = (out['width'] * out['bits'] + 7) // 8
    elif fmt == 'old' and len(data) >= 48:
        vals = struct.unpack_from('<8I', data)
        out.update(zip(('magic', 'x_dpi', 'y_dpi', 'row_bytes_per_color', 'height',
                        'width', 'bits', 'colors'), vals))
        out['old_fields_interpretation'] = 'existing PRN layout; raw header retained for vendor confirmation'
    for axis, size in [('x', 'width'), ('y', 'height')]:
        if out.get(axis+'_dpi', 0):
            out[axis+'_nominal_mm'] = out[size]*25.4/out[axis+'_dpi']
    return out


def endpoint_snapshot(role, ports, run_id):
    """One background local process/socket inventory; never connect to endpoints."""
    def read():
        try:
            import psutil
            rows = []
            for c in psutil.net_connections(kind='tcp'):
                local = list(c.laddr) if c.laddr else []
                remote = list(c.raddr) if c.raddr else []
                if not any(a and a[1] in ports for a in [local, remote]):
                    continue
                proc = dict(pid=c.pid)
                if c.pid:
                    try:
                        p = psutil.Process(c.pid)
                        proc.update(name=p.name(), exe=p.exe(), created=p.create_time())
                    except (psutil.Error, OSError):
                        proc['process_details_unavailable'] = True
                rows.append(dict(local=local, remote=remote, status=c.status, **proc))
                if len(rows) >= 64:
                    break
            emit('endpoint_snapshot', role=role, run_id=run_id, connections=rows,
                 meaning='local OS snapshot only; no RIP or device internal state')
        except Exception as exc:
            emit('endpoint_snapshot_unavailable', role=role, run_id=run_id, error=str(exc))
    try:
        if enabled():
            threading.Thread(target=read, name='rip-endpoint-snapshot', daemon=True).start()
    except Exception:
        pass


class RelayTrace:
    """Parallel scalar bookkeeping; production queues/headers remain untouched."""
    def __init__(self, owner):
        self.run_id = uuid.uuid4().hex
        self.frames = OrderedDict()
        self.lock = threading.RLock()
        self.sent = self.enqueued = 0
        self.sent_crc = self.enqueued_crc = 0
        self.cpu_ns = 0
        self.owner = owner

    def call(self, action, *args, **kw):
        if not enabled():
            return
        before = time.thread_time_ns()
        try:
            with self.lock:
                getattr(self, '_'+action)(*args, **kw)
        except Exception as exc:
            emit('observer_error', run_id=self.run_id, action=action, error=str(exc))
        finally:
            self.cpu_ns += time.thread_time_ns()-before

    def _start(self):
        p = self.owner
        emit('relay_start', run_id=self.run_id, transport=p.listen_mode, header_format=p.header_format,
             listen_ip=p.listen_ip, listen_port=p.listen_port, listen_dir=p.listen_dir,
             target_ip=p.target_ip, target_port=p.target_port, forward_mode=p.forward_mode,
             target_delay_s=p.target_delay, print_length_mm=p.print_length,
             header_policy='first header height rewritten; subsequent headers removed; payload concatenated')
        endpoint_snapshot('box', {p.listen_port, p.target_port}, self.run_id)

    def _header(self, header, fmt, expected_size, index):
        if len(self.frames) >= 512:
            dropped, _ = self.frames.popitem(last=False)
            emit('relay_trace_evicted', run_id=self.run_id, prn_index=dropped)
        self.frames[index] = dict(begin_ns=time.perf_counter_ns(), received=0, crc=0,
                                  expected_body=expected_size-len(header))
        emit('rip_header_received', run_id=self.run_id, prn_index=index,
             expected_file_bytes=expected_size, **header_fields(header, fmt))

    def _out_header(self, original, forwarded, fmt, index):
        emit('forward_header_policy', run_id=self.run_id, prn_index=index,
             action='rewrite_first_height' if forwarded is not None else 'omit_subsequent_header',
             original=header_fields(original, fmt),
             forwarded=None if forwarded is None else header_fields(forwarded, fmt))

    def _body(self, index, data):
        f = self.frames.get(index)
        if f is not None:
            f['received'] += len(data)
            f['crc'] = zlib.crc32(data, f['crc'])

    def _queued(self, data, index):
        start = self.enqueued
        self.enqueued += len(data)
        self.enqueued_crc = zlib.crc32(data, self.enqueued_crc)
        f = self.frames.get(index)
        if f is not None:
            f.setdefault('wire_start', start)
            f['wire_end'] = self.enqueued
        emit('relay_chunk_queued', run_id=self.run_id, prn_index=index,
             byte_start=start, byte_end=self.enqueued, bytes=len(data),
             stream_crc32=f'{self.enqueued_crc:08x}')

    def _complete(self, index):
        f = self.frames.get(index)
        if f is None:
            return
        f['complete'] = True
        emit('rip_body_complete', run_id=self.run_id, prn_index=index,
             received_bytes=f['received'], expected_body_bytes=f['expected_body'],
             complete=f['received']==f['expected_body'], payload_crc32=f"{f['crc']:08x}",
             receive_to_queue_ms=(time.perf_counter_ns()-f['begin_ns'])/1e6,
             wire_start=f.get('wire_start'), wire_end=f.get('wire_end'))
        self._completed_sent()

    def _completed_sent(self):
        for i, f in list(self.frames.items()):
            if f.get('complete') and f.get('wire_end', float('inf')) <= self.sent:
                emit('prn_locally_sent', run_id=self.run_id, prn_index=i,
                     header_to_send_ms=(time.perf_counter_ns()-f['begin_ns'])/1e6,
                     wire_start=f.get('wire_start'), wire_end=f.get('wire_end'),
                     meaning='sendall returned; not downstream consumption or physical print completion')
                del self.frames[i]

    def _sent(self, data):
        self.sent += len(data)
        self.sent_crc = zlib.crc32(data, self.sent_crc)
        emit('relay_chunk_sent', run_id=self.run_id, bytes=len(data), byte_end=self.sent,
             stream_crc32=f'{self.sent_crc:08x}', meaning='local sendall completion only')
        self._completed_sent()

    def _peer(self, addr):
        emit('rip_peer', run_id=self.run_id, peer=list(addr))

    def _stop(self, reason):
        emit('relay_summary', run_id=self.run_id, reason=reason, enqueued_bytes=self.enqueued,
             sent_bytes=self.sent, enqueued_crc32=f'{self.enqueued_crc:08x}',
             sent_crc32=f'{self.sent_crc:08x}', equal_at_snapshot=(self.sent==self.enqueued
                        and self.sent_crc==self.enqueued_crc), pending_frames=len(self.frames),
             observer_thread_cpu_ms=self.cpu_ns/1e6)


_watcher = None
_watcher_lock = threading.Lock()


class FileObserver:
    def __init__(self):
        self.items = OrderedDict()
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self.run, name='rip-file-observer', daemon=True)
        self.thread.start()
        atexit.register(self.stop.set)

    def add(self, path, token):
        # Only paths explicitly published by this process. No directory scans.
        with self.lock:
            if len(self.items) >= 128:
                _, old = self.items.popitem(last=False)
                emit('hotfile_watch_evicted', publication_id=old['token'])
            self.items[str(path)] = dict(token=token, start=time.monotonic(), state=None)

    def run(self):
        while not self.stop.wait(.5):
            with self.lock:
                entries = list(self.items.items())
            for path, item in entries:
                try:
                    s = os.stat(path); state = (s.st_size, s.st_mtime_ns)
                    status = 'present'
                except FileNotFoundError:
                    state = None; status = 'absent'
                except OSError as exc:
                    emit('hotfile_watch_error', publication_id=item['token'], error=str(exc))
                    continue
                age = time.monotonic()-item['start']
                if state != item['state'] or status == 'absent' or age >= 120:
                    emit('hotfile_observed', publication_id=item['token'], path=path,
                         status=status, size=state[0] if state else None, age_ms=age*1000,
                         observation_interval_ms=500, timeout=age>=120,
                         meaning='filesystem state only; absence does not prove RIP consumption')
                with self.lock:
                    if self.items.get(path) is item:
                        item['state'] = state
                        if status == 'absent' or age >= 120:
                            del self.items[path]


def watch(path, token):
    global _watcher
    try:
        if not enabled():
            return
        with _watcher_lock:
            if _watcher is None:
                _watcher = FileObserver()
                endpoint_snapshot('printer', {9100, 9111}, token)
        _watcher.add(path, token)
    except Exception as exc:
        emit('hotfile_watch_unavailable', error=str(exc))


@contextmanager
def publication(path, **fields):
    token = uuid.uuid4().hex
    start = time.perf_counter_ns()
    emit('tiff_write_begin', publication_id=token, path=str(path), **fields)
    try:
        yield
    except BaseException as exc:
        emit('tiff_write_error', publication_id=token, path=str(path), error=str(exc), **fields)
        raise
    else:
        emit('tiff_write_closed', publication_id=token, path=str(path),
             duration_ms=(time.perf_counter_ns()-start)/1e6,
             meaning='writer returned; not RIP acceptance', **fields)
        watch(path, token)


def archive_tags(path, **fields):
    """Read only small TIFF tags from our retained copy, never decode raster."""
    if not enabled():
        return
    try:
        from PIL import Image
        with Image.open(path) as im:
            tags = {str(k): str(im.tag_v2.get(k))[:256]
                    for k in [256, 257, 258, 259, 262, 274, 277, 282, 283, 284, 296, 332, 334]}
            emit('tiff_archive_tags', path=str(path), width=im.width, height=im.height,
                 mode=im.mode, tags=tags, **fields)
    except Exception as exc:
        emit('tiff_archive_tags_unavailable', path=str(path), error=str(exc), **fields)
