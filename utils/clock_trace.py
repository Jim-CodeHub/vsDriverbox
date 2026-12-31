"""Passive, bounded production timeline. No pixels or protocol changes.

Mirror this file in DigitalPrinter/utils when updating the trace format.
Wall time joins applications on the same host; monotonic time measures spans.
Different hosts MUST have synchronized clocks before measuring transport delay.
"""
import atexit
import functools
import json
import os
from pathlib import Path
import queue
import socket
import sys
import threading
import time
import uuid
import traceback
from contextlib import contextmanager

_lock = threading.Lock()
_writer = None


class Writer:
    def __init__(self):
        root = (Path(sys.executable).resolve().parent if getattr(sys, 'frozen', False)
                else Path(__file__).resolve().parents[1])
        self.root = Path(os.environ.get('DAODAI_CLOCK_DIR', str(root / 'log' / 'clock')))
        self.session = uuid.uuid4().hex
        self.app_session = os.environ.setdefault('DAODAI_TRACE_APP_SESSION', uuid.uuid4().hex)
        self.owner_pid = int(os.environ.setdefault('DAODAI_TRACE_OWNER_PID', str(os.getpid())))
        self.stem = time.strftime('%Y%m%d_%H%M%S') + '_' + str(os.getpid()) + '_' + self.session[:8]
        self.q = queue.Queue(maxsize=8192)
        self.dropped = 0
        self.failed = 0
        self.closed = False
        self.sample_monitor = None
        self.active = {}
        self.active_lock = threading.Lock()
        self.highwater = 0
        self.written = 0
        self.write_ns = 0
        self.thread = threading.Thread(target=self.run, name='clock-writer', daemon=True)
        self.thread.start()
        atexit.register(self.close)

    def start_monitor(self):
        try:
            from utils.resource_monitor import ResourceMonitor
            self.sample_monitor = ResourceMonitor(
                lambda stage, **fields: event('telemetry', stage, **fields),
                self.resource_context, self.root, self.owner_pid == os.getpid())
            self.sample_monitor.start()
        except Exception as exc:
            event('telemetry', 'resource_unavailable', error=type(exc).__name__, message=str(exc))
        previous = threading.excepthook
        def hook(args):
            event('process', 'uncaught_thread_exception',
                  exception_type=args.exc_type.__name__, message=str(args.exc_value)[:2048],
                  traceback=''.join(traceback.format_exception(args.exc_type, args.exc_value, args.exc_traceback))[-8192:])
            previous(args)
        threading.excepthook = hook

    def resource_context(self):
        with self.active_lock:
            active = list(self.active.values())[:32]
        now = time.perf_counter_ns()
        return dict(active_spans=[dict(v, age_ms=(now-v['started_ns'])/1e6) for v in active],
                    clock_queue_size=self.q.qsize(), clock_queue_highwater=self.highwater,
                    clock_records_written=self.written, clock_write_ms=self.write_ns/1e6)

    def run(self):
        handle = None
        size = 0
        try:
            try:
                self.root.mkdir(parents=True, exist_ok=True)
                path = self.root / (self.stem + '.jsonl')
                handle = path.open('a', encoding='utf-8')
            except OSError:
                # Installed Box may live in read-only Program Files. An explicit
                # override is never silently redirected; the default may fall back.
                if os.environ.get('DAODAI_CLOCK_DIR'):
                    raise
                self.root = Path(os.environ.get('LOCALAPPDATA', str(Path.home()))) / 'DaodaiClock' / 'logs'
                self.root.mkdir(parents=True, exist_ok=True)
                path = self.root / (self.stem + '.jsonl')
                handle = path.open('a', encoding='utf-8')
            while True:
                item = self.q.get()
                try:
                    if item is None:
                        break
                    start_write = time.perf_counter_ns()
                    line = json.dumps(item, ensure_ascii=False, separators=(',', ':')) + '\n'
                    if size + len(line.encode('utf-8')) > 8 * 1024 * 1024:
                        handle.close()
                        # Only this process's own two backup files are rotated.
                        backup = Path(str(path) + '.2')
                        backup.unlink(missing_ok=True)
                        first = Path(str(path) + '.1')
                        if first.exists():
                            first.replace(backup)
                        path.replace(first)
                        handle = path.open('a', encoding='utf-8')
                        size = 0
                    handle.write(line)
                    size += len(line.encode('utf-8'))
                    if self.q.empty():
                        handle.flush()
                    self.written += 1
                    self.write_ns += time.perf_counter_ns()-start_write
                finally:
                    self.q.task_done()
        except Exception:
            self.failed += 1
        finally:
            if handle is not None:
                handle.close()

    def close(self):
        if self.closed:
            return
        if self.sample_monitor is not None:
            self.sample_monitor.close()
        event('telemetry', 'logging_summary', dropped_records=self.dropped,
              write_errors=self.failed, **self.resource_context())
        self.closed = True
        try:
            self.q.put(None, timeout=0.2)
            self.thread.join(timeout=2)
        except Exception:
            pass


def event(component, stage, **fields):
    """Never wait for disk, never raise into the processing pipeline."""
    global _writer
    try:
        if os.environ.get('DAODAI_CLOCK_TRACE', '1') == '0':
            return
        if _writer is None:
            with _lock:
                if _writer is None:
                    _writer = Writer()
                    _writer.start_monitor()
        w = _writer
        if w.closed:
            return
        record = dict(schema=1, wall_ns=time.time_ns(), mono_ns=time.perf_counter_ns(),
                      host=socket.gethostname(), pid=os.getpid(), tid=threading.get_ident(),
                      thread=threading.current_thread().name, session=w.session,
                      component=component, stage=stage, dropped=w.dropped, io_errors=w.failed)
        record.update(app_session=w.app_session, owner_pid=w.owner_pid,
                      app=os.environ.get('DAODAI_TRACE_APP', 'unclassified'))
        if w.sample_monitor is not None and w.sample_monitor.latest is not None:
            seq, stamp = w.sample_monitor.latest
            record.update(resource_sample_id=seq, resource_age_ms=(time.perf_counter_ns()-stamp)/1e6)
        # Callers supply scalar metadata, never images/task objects.
        record.update(fields)
        token = fields.get('span_id')
        if token:
            with w.active_lock:
                if fields.get('phase') == 'begin' and len(w.active) < 128:
                    w.active[token] = dict(component=component,stage=stage,span_id=token,
                                           index=fields.get('index'),tid=record['tid'],started_ns=record['mono_ns'])
                elif fields.get('phase') == 'end':
                    w.active.pop(token, None)
        w.q.put_nowait(record)
        w.highwater = max(w.highwater, w.q.qsize())
    except Exception:
        if _writer is not None:
            _writer.dropped += 1


@contextmanager
def span(component, stage, **fields):
    token = uuid.uuid4().hex
    start = time.perf_counter_ns()
    cpu_start = time.thread_time_ns()
    event(component, stage, phase='begin', span_id=token, **fields)
    try:
        yield
    except BaseException as exc:
        event(component, stage, phase='end', span_id=token, status='error',
              error=type(exc).__name__, message=str(exc)[:2048],
              traceback=traceback.format_exc()[-8192:], thread_cpu_ns=time.thread_time_ns()-cpu_start,
              duration_ns=time.perf_counter_ns()-start, **fields)
        raise
    else:
        event(component, stage, phase='end', span_id=token, status='ok',
              duration_ns=time.perf_counter_ns()-start, thread_cpu_ns=time.thread_time_ns()-cpu_start, **fields)


def start_application(app):
    """Called after freeze_support in the root process, before spawning workers."""
    os.environ['DAODAI_TRACE_APP'] = app
    os.environ['DAODAI_TRACE_OWNER_PID'] = str(os.getpid())
    os.environ['DAODAI_TRACE_APP_SESSION'] = uuid.uuid4().hex
    event(app, 'application_start', executable=sys.executable, frozen=bool(getattr(sys,'frozen',False)))
    old_hook = sys.excepthook
    def hook(kind, exc, tb):
        event('process','uncaught_exception',exception_type=kind.__name__,message=str(exc)[:2048],
              traceback=''.join(traceback.format_exception(kind,exc,tb))[-8192:])
        old_hook(kind, exc, tb)
    sys.excepthook = hook


def timed(component, stage, index_arg=None, self_index=None):
    def decorate(fn):
        @functools.wraps(fn)
        def wrapped(*args, **kwargs):
            fields = {}
            try:
                if index_arg is not None and len(args) > index_arg:
                    fields['index'] = int(args[index_arg])
                elif self_index and args:
                    fields['index'] = int(getattr(args[0], self_index, -1))
            except Exception:
                pass
            with span(component, stage, **fields):
                return fn(*args, **kwargs)
        return wrapped
    return decorate
