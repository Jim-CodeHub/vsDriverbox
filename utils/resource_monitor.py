"""Read-only, low-frequency telemetry. Never imported by pixel processing code.

CPU values are interval averages, not instantaneous. Process CPU 100% means
one logical core; host CPU 100% means the whole machine. GPU is obtained from
the installed NVIDIA driver in a separate, bounded subprocess, never CUDA.
Unavailable values remain null with a status, never a fictitious zero.
"""
import csv
import io
import os
from pathlib import Path
import platform
import subprocess
import sys
import threading
import time


def interval(name, default, minimum):
    try:
        return max(minimum, min(300., float(os.environ.get(name, default))))
    except (ValueError, TypeError):
        return default


def numeric(value):
    try:
        return float(value.strip())
    except (ValueError, TypeError, AttributeError):
        return None


def parse_gpu(text):
    keys = ('index', 'name', 'driver_version', 'gpu_percent', 'memory_controller_percent',
            'memory_total_mib', 'memory_used_mib', 'temperature_c', 'power_w', 'sm_clock_mhz', 'pstate')
    rows = []
    for values in csv.reader(io.StringIO(text)):
        if len(values) != len(keys):
            continue
        row = {k: v.strip() if k in ('name', 'driver_version', 'pstate') else numeric(v)
               for k, v in zip(keys, values)}
        rows.append(row)
    return rows


def windows_process_rows(pids):
    """Bounded read-only Win32 queries; avoid psutil's expensive per-PID fallback.

    Protected/system processes are skipped, not escalated. No command lines or
    environment of other programs are read. No WMI/PowerShell process launches.
    """
    import ctypes as c
    from ctypes import wintypes as w
    kernel=c.WinDLL('kernel32',use_last_error=True)
    kernel.OpenProcess.argtypes=[w.DWORD,w.BOOL,w.DWORD];kernel.OpenProcess.restype=w.HANDLE
    kernel.CloseHandle.argtypes=[w.HANDLE];kernel.CloseHandle.restype=w.BOOL
    kernel.GetProcessTimes.argtypes=[w.HANDLE]+[c.POINTER(w.FILETIME)]*4
    kernel.GetProcessTimes.restype=w.BOOL
    kernel.QueryFullProcessImageNameW.argtypes=[w.HANDLE,w.DWORD,w.LPWSTR,c.POINTER(w.DWORD)]
    kernel.QueryFullProcessImageNameW.restype=w.BOOL
    class Memory(c.Structure):
        _fields_=[('cb',w.DWORD),('PageFaultCount',w.DWORD)]+[(n,c.c_size_t) for n in
            ('PeakWorkingSetSize','WorkingSetSize','QuotaPeakPagedPoolUsage','QuotaPagedPoolUsage',
             'QuotaPeakNonPagedPoolUsage','QuotaNonPagedPoolUsage','PagefileUsage','PeakPagefileUsage','PrivateUsage')]
    kernel.K32GetProcessMemoryInfo.argtypes=[w.HANDLE,c.POINTER(Memory),w.DWORD]
    kernel.K32GetProcessMemoryInfo.restype=w.BOOL
    def ticks(v):return (v.dwHighDateTime<<32)+v.dwLowDateTime
    rows=[]
    for pid in pids:
        handle=kernel.OpenProcess(0x1010,False,pid) or kernel.OpenProcess(0x1000,False,pid)
        if not handle:continue
        try:
            created,exited,kern,user=(w.FILETIME() for _ in range(4))
            if not kernel.GetProcessTimes(handle,c.byref(created),c.byref(exited),c.byref(kern),c.byref(user)):continue
            name=c.create_unicode_buffer(1024);length=w.DWORD(len(name))
            named=kernel.QueryFullProcessImageNameW(handle,0,name,c.byref(length))
            mem=Memory();mem.cb=c.sizeof(mem)
            memory_ok=kernel.K32GetProcessMemoryInfo(handle,c.byref(mem),mem.cb)
            rows.append(dict(pid=pid,name=Path(name.value).name if named else 'unavailable',
                             created=(ticks(created)-116444736000000000)/1e7,
                             cpu_seconds=(ticks(kern)+ticks(user))/1e7,
                             rss_bytes=int(mem.WorkingSetSize) if memory_ok else None))
        finally:kernel.CloseHandle(handle)
    return rows


class ResourceMonitor:
    def __init__(self, emit, context, root, host_owner):
        self.emit, self.context = emit, context
        self.root, self.host_owner = Path(root), host_owner
        self.stop = threading.Event()
        self.period = interval('DAODAI_RESOURCE_INTERVAL_S', 2., 1.)
        self.gpu_period = interval('DAODAI_GPU_INTERVAL_S', 5., 2.)
        self.inventory_period = interval('DAODAI_RESOURCE_TOP_INTERVAL_S', 10., 5.)
        self.latest = None
        self.seq = 0
        self.threads = []

    def start(self):
        if os.environ.get('DAODAI_RESOURCE_MONITOR', '1') == '0':
            self.emit('resource_disabled', reason='DAODAI_RESOURCE_MONITOR=0')
            return
        for name, target in [('resource-sampler', self.run)] + (
                [('gpu-sampler', self.gpu_run)] if self.host_owner else []):
            thread = threading.Thread(target=target, name=name, daemon=True)
            self.threads.append(thread)
            thread.start()

    def close(self):
        # No join on the compute/UI thread; the GPU subprocess has its own timeout.
        self.stop.set()

    def run(self):
        try:
            import psutil
            proc = psutil.Process()
            proc.cpu_percent(None)
            if self.host_owner:
                psutil.cpu_percent(None, percpu=True)
            info = dict(python=platform.python_version(), platform=platform.platform(),
                        executable=sys.executable, ppid=proc.ppid(), psutil=psutil.__version__,
                        cpu_logical=psutil.cpu_count(), cpu_physical=psutil.cpu_count(logical=False),
                        memory_total=psutil.virtual_memory().total, host_owner=self.host_owner,
                        process_created_unix=proc.create_time(), sample_period_s=self.period,
                        gpu_period_s=self.gpu_period, inventory_period_s=self.inventory_period,
                        cpu_unit='process:100%=one core; host:100%=whole machine',
                        selected_env={k:v for k,v in os.environ.items() if k.startswith(
                            ('DAODAI_PROCESS_', 'DAODAI_RESOURCE_', 'DAODAI_GPU_')) or k in
                            ('OMP_NUM_THREADS', 'MKL_NUM_THREADS', 'OPENBLAS_NUM_THREADS', 'KMP_DUPLICATE_LIB_OK')})
            for key, fn in [('affinity', proc.cpu_affinity), ('priority', proc.nice)]:
                try: info[key] = fn()
                except Exception as exc: info[key + '_status'] = type(exc).__name__
            self.emit('resource_environment', **info)
        except Exception as exc:
            self.emit('resource_unavailable', error=type(exc).__name__, message=str(exc)[:512])
            return
        previous = time.perf_counter()
        last_inventory = -float('inf')
        old_io = None
        processes = {}
        while not self.stop.wait(self.period):
            begin = time.perf_counter()
            own_cpu_begin = time.thread_time()
            dt = begin - previous
            previous = begin
            self.seq += 1
            try:
                with proc.oneshot():
                    mem = proc.memory_info()
                    data = dict(cpu_percent=proc.cpu_percent(None), rss_bytes=mem.rss,
                                memory=mem._asdict(), threads=proc.num_threads(),
                                cpu_seconds=proc.cpu_times()._asdict(), status=proc.status())
                    for key, fn in [('io', proc.io_counters), ('context_switches', proc.num_ctx_switches),
                                    ('handles', proc.num_handles)]:
                        try:
                            value = fn()
                            data[key] = value._asdict() if hasattr(value, '_asdict') else value
                        except Exception as exc: data[key + '_status'] = type(exc).__name__
                data['cpu_machine_percent'] = data['cpu_percent'] / max(1, psutil.cpu_count() or 1)
                row = dict(sample_id=self.seq, observed_interval_s=round(dt, 6),
                           sample_late_s=max(0., dt-self.period), process=data,
                           **self.context())
                if self.host_owner:
                    cores = psutil.cpu_percent(None, percpu=True)
                    row['system_load'] = dict(cpu_percent=sum(cores)/max(1,len(cores)), core_percent=cores,
                                       memory=psutil.virtual_memory()._asdict(), swap=psutil.swap_memory()._asdict())
                    try:
                        disk = psutil.disk_io_counters()
                        if disk:
                            current = disk._asdict()
                            row['system_load']['disk_io'] = current
                            if old_io:
                                row['system_load']['disk_delta'] = {k: max(0, v-old_io.get(k,v)) for k,v in current.items()}
                            old_io = current
                    except Exception as exc: row['system_load']['disk_status'] = type(exc).__name__
                    if begin-last_inventory >= self.inventory_period:
                        last_inventory = begin
                        self.inventory(psutil, processes)
                row['sampling_wall_ms'] = (time.perf_counter()-begin)*1000
                row['sampling_thread_cpu_ms'] = (time.thread_time()-own_cpu_begin)*1000
                self.latest = (self.seq, time.perf_counter_ns())
                self.emit('resource_sample', **row)
            except Exception as exc:
                self.emit('resource_sample_error', sample_id=self.seq, error=type(exc).__name__, message=str(exc)[:512])
        self.emit('resource_stopped', samples=self.seq)

    def inventory(self, psutil, cache):
        now = time.perf_counter()
        rows, current = [], {}
        if os.name!='nt':
            self.emit('resource_competitors',status='unavailable',reason='Win32 inventory unsupported on this platform')
            return
        for info in windows_process_rows(psutil.pids()):
            key=(info['pid'],info['created'])
            cpu=info['cpu_seconds']
            current[key]=(now,cpu)
            prev=cache.get(key)
            pct=max(0.,(cpu-prev[1])/(now-prev[0])*100) if prev and now>prev[0] else None
            rows.append(dict(pid=info['pid'],name=info['name'],cpu_percent=pct,
                             rss_bytes=info['rss_bytes'],process_created_unix=info['created']))
        cache.clear(); cache.update(current)
        topcpu=sorted(rows, key=lambda r:r['cpu_percent'] or 0, reverse=True)[:5]
        topmem=sorted(rows, key=lambda r:r['rss_bytes'] or 0, reverse=True)[:5]
        fields=dict(process_count=len(rows), top_cpu=topcpu, top_memory=topmem,
                    inventory_wall_ms=(time.perf_counter()-now)*1000,
                    scope='readable processes only; protected processes skipped',
                    cpu_warmup=not any(r['cpu_percent'] is not None for r in rows))
        try:
            fields['log_volume'] = dict(path=str(self.root), **psutil.disk_usage(str(self.root))._asdict())
        except Exception as exc: fields['log_volume_status'] = type(exc).__name__
        self.emit('resource_competitors', **fields)

    def gpu_run(self):
        # Absolute driver tool path; no shell, hidden child window, no user files scanned.
        candidates=[Path(os.environ.get('WINDIR','C:/Windows'))/'System32/nvidia-smi.exe',
                    Path(os.environ.get('ProgramW6432','C:/Program Files'))/'NVIDIA Corporation/NVSMI/nvidia-smi.exe']
        tool=next((str(p) for p in candidates if p.is_file()), None)
        if tool is None:
            self.emit('resource_gpu', status='unavailable', reason='NVIDIA driver query tool absent; non-NVIDIA GPU not measured')
            return
        query='index,name,driver_version,utilization.gpu,utilization.memory,memory.total,memory.used,temperature.gpu,power.draw,clocks.current.sm,pstate'
        while not self.stop.is_set():
            begin=time.perf_counter()
            delay=self.gpu_period
            try:
                result=subprocess.run([tool,'--query-gpu='+query,'--format=csv,noheader,nounits'],
                    stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=2,
                    creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0), check=False)
                text=result.stdout[:32768].decode('utf-8',errors='replace')
                rows=parse_gpu(text)
                status='ok' if result.returncode==0 and rows else 'unavailable'
                self.emit('resource_gpu',status=status,devices=rows,exit_code=result.returncode,
                          error=result.stderr[:512].decode('utf-8',errors='replace'),
                          query_wall_ms=(time.perf_counter()-begin)*1000,
                          scope='whole-device NVIDIA driver sample; not per-process attribution')
                if status!='ok': delay=60.
            except Exception as exc:
                self.emit('resource_gpu',status='unavailable',reason=type(exc).__name__,
                          message=str(exc)[:256],query_wall_ms=(time.perf_counter()-begin)*1000)
                delay=60.
            if self.stop.wait(delay): break
