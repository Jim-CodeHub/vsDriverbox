"""Bounded, read-only PLC/camera diagnostics. Never supplies production data.

Additional PLC reads use a separate client/thread, never the live metadata
client. SDK features are read once before acquisition; no selector is written.
Camera hardware timestamps are recorded in their own, unsynchronized domain.
"""
from collections import OrderedDict, deque
import functools
import math
import os
import threading
import time
import uuid
from utils.clock_trace import event


def enabled():
    return os.environ.get('BOX_PLC_TRACE', '1') != '0'


def emit(stage, **fields):
    try:
        if enabled():
            event('box.plc_camera', stage, **fields)
    except Exception:
        pass


def interval():
    try:
        value=float(os.environ.get('BOX_PLC_POLL_INTERVAL_S', '.1'))
        return min(2., max(.1, value)) if math.isfinite(value) else .1
    except (ValueError, TypeError):
        return .1


def observed_plc_read(fn):
    """Preserve get_info's result, exceptions, cache and exact RPC order."""
    @functools.wraps(fn)
    def wrapped(self, *args, **kwargs):
        if not enabled():
            return fn(self, *args, **kwargs)
        start=time.perf_counter_ns();wall=time.time_ns();result=None;error=None
        self._trace_position_regs=None;self._trace_status_regs=None
        self._trace_position_ns=None
        try:
            result=fn(self, *args, **kwargs)
            return result
        except BaseException as exc:
            error=dict(type=type(exc).__name__,message=str(exc)[:512])
            raise
        finally:
            try:
                end=time.perf_counter_ns()
                sample=dict(read_begin_mono_ns=start,read_end_mono_ns=end,read_begin_wall_ns=wall,
                    read_ms=(end-start)/1e6,ok=result is True,error=error,
                    role=getattr(self,'_trace_role','production_metadata'),
                    camera_run=getattr(self,'_trace_run',None),
                    pos_regs=getattr(self,'_trace_position_regs',None),
                    status_regs=getattr(self,'_trace_status_regs',None),
                    position_read_ns=getattr(self,'_trace_position_ns',None),
                    x_reg=float(self.XaxisPosition),y_reg=float(self.YaxisPosition),
                    msp_units=float(self.x_axis_pos()),step_units=float(self.y_axis_pos()),
                    direction=int(self.StatusDirection),print=int(self.StatusPrint),
                    emergency=int(self.StatusEmergency),trigger=int(self.StatusTrigger),
                    rip_format=int(self.StatusRipFormat),cache_valid=result is True)
                self._trace_last_read=sample
                # Suppress unchanged shadow samples, retaining at least 1 Hz heartbeat.
                key=(tuple(sample['pos_regs'] or []),tuple(sample['status_regs'] or []),sample['ok'])
                shadow=sample['role']=='shadow_poll'
                due=end-getattr(self,'_trace_emitted_ns',0)>=1_000_000_000
                changed=key!=getattr(self,'_trace_emitted_key',None)
                if not shadow or due or changed or error:
                    sample['suppressed_unchanged']=getattr(self,'_trace_suppressed',0)
                    emit('plc_read',**sample)
                    self._trace_emitted_ns=end;self._trace_emitted_key=key;self._trace_suppressed=0
                else:
                    self._trace_suppressed=getattr(self,'_trace_suppressed',0)+1
                # A production read failure cancels the extra observer connection.
                if not shadow and not sample['ok']:
                    observer=getattr(self,'_trace_observer',None)
                    if observer is not None:observer.suspend('production_metadata_read_failed')
            except Exception:
                pass
    return wrapped


class PLCReadObserver:
    def __init__(self, factory, run, context=lambda:{}):
        self.factory=factory;self.run_id=run;self.context=context
        self.stop_event=threading.Event();self.thread=None;self.latest=None
        self.sample_count=0;self.errors=0;self.error_streak=0;self.poll_interval=interval()

    def start(self):
        if not enabled() or os.environ.get('BOX_PLC_BACKGROUND_POLL','1')=='0':
            emit('plc_poll_disabled',camera_run=self.run_id);return
        self.thread=threading.Thread(target=self._run,name='plc-readonly-observer',daemon=True)
        self.thread.start()

    def suspend(self, reason):
        self.stop_event.set();emit('plc_poll_suspended',camera_run=self.run_id,reason=reason)

    def close(self):
        self.stop_event.set()
        if self.thread and self.thread is not threading.current_thread():self.thread.join(timeout=.5)

    def _run(self):
        client=None
        emit('plc_poll_start',camera_run=self.run_id,interval_s=self.poll_interval,
             position_registers=[180,181,182,183],status_registers=[190],
             read_only=True,separate_connection=True,timeout_s=.2,retries=0,
             position_semantics='PLC-provided position; command/feedback not known',
             exposure_synchronous=False)
        try:
            client=self.factory();client._trace_role='shadow_poll';client._trace_run=self.run_id
            while not self.stop_event.is_set():
                begin=time.perf_counter();good=False
                try:
                    good=client.get_info() is True
                    self.sample_count+=1
                    self.latest=dict(getattr(client,'_trace_last_read',{}))
                except Exception as exc:
                    emit('plc_poll_error',camera_run=self.run_id,error=type(exc).__name__,message=str(exc)[:512])
                if good:
                    self.error_streak=0
                else:
                    self.errors+=1;self.error_streak+=1
                    client.close()
                delay=(self.poll_interval if good else min(30.,float(2**min(self.error_streak,5))))
                # Unavailable/slow PLC never creates a retry loop on a processing thread.
                self.stop_event.wait(max(.01,delay-(time.perf_counter()-begin)))
        except Exception as exc:
            emit('plc_poll_unavailable',camera_run=self.run_id,error=type(exc).__name__,message=str(exc)[:512])
        finally:
            if client is not None:
                try:client.close()
                except Exception:pass
            emit('plc_poll_end',camera_run=self.run_id,reads=self.sample_count,errors=self.errors)


class CameraTrace:
    def __init__(self, config):
        self.run_id=uuid.uuid4().hex;self.lock=threading.Lock()
        self.requests=deque(maxlen=256);self.images=OrderedDict();self.metadata=OrderedDict()
        self.starts=OrderedDict();self.poller=None;self.frame=-1;self.line_count=0
        self.active=enabled()
        self.record('camera_trace_config',**config,background_interval_s=interval(),
                    observation_only=True,hardware_clock_synchronized=False)

    def record(self, stage, **fields):
        if self.active:emit(stage,camera_run=self.run_id,**fields)

    def start_polling(self, factory, production_client):
        self.poller=PLCReadObserver(factory,self.run_id)
        production_client._trace_observer=self.poller
        self.poller.start()

    def snap(self):
        latest=self.poller.latest if self.poller else None
        if not latest:return dict(plc_sample=None)
        return dict(plc_sample={k:latest.get(k) for k in
                    ['read_end_mono_ns','step_units','msp_units','direction','trigger','ok']},
                    plc_age_ms=(time.perf_counter_ns()-latest['read_end_mono_ns'])/1e6)

    def frame_start(self, index):
        now=time.perf_counter_ns();self.frame=index
        with self.lock:
            self.requests.append(dict(capture_index=index,frame_begin_ns=now))
            self.starts[index]=now
            if len(self.starts)>256:self.starts.popitem(last=False)
        self.record('frame_start',capture_index=index,**self.snap())

    def metadata_begin(self):
        with self.lock:ctx=dict(self.requests.popleft()) if self.requests else dict(capture_index=None)
        ctx['worker_begin_ns']=time.perf_counter_ns()
        self.record('metadata_request_dequeued',**ctx,
                    queue_delay_ms=(ctx['worker_begin_ns']-ctx['frame_begin_ns'])/1e6 if 'frame_begin_ns' in ctx else None)
        return ctx

    def metadata_ready(self, info, ctx, plc):
        sample=getattr(plc,'_trace_last_read',{})
        with self.lock:
            self.metadata[id(info)]=dict(ctx)
            if len(self.metadata)>256:self.metadata.popitem(last=False)
        self.record('metadata_ready',**ctx,metadata_key=id(info),
                    frame_to_read_ms=(sample['read_begin_mono_ns']-ctx['frame_begin_ns'])/1e6
                        if sample and 'frame_begin_ns' in ctx else None,
                    plc_read_ok=sample.get('ok'),position_read_ns=sample.get('position_read_ns'),
                    step=info['Step'],msp=info['MotionStartPoint'],direction=info['Direction'],
                    **self.snap())

    def image_ready(self, index, image, buffer_info):
        with self.lock:
            self.images[id(image)]=dict(capture_index=index,ready_ns=time.perf_counter_ns())
            if len(self.images)>256:self.images.popitem(last=False)
        fields={name:int(getattr(buffer_info,name,0)) for name in
                ['BlockID','TimestampNs','FrameStartTimestampFromCameraNs','ImageWidth','ImageHeight',
                 'ValidImageHeight','ImageSize','ValidImageSize','PixelFormat','ErrorReason',
                 'GevResendPacketCount','GevLostPacketCount']}
        self.record('frame_buffer_ready',capture_index=index,raw_key=id(image),sdk=fields,
                    frame_ms=(time.perf_counter_ns()-self.starts[index])/1e6 if index in self.starts else None,
                    hardware_clock_synchronized=False,**self.snap())

    def paired(self, image, info):
        with self.lock:
            a=self.images.pop(id(image),{});b=self.metadata.pop(id(info),{})
        self.record('image_metadata_paired',raw_key=id(image),metadata_key=id(info),
                    image_capture_index=a.get('capture_index'),metadata_capture_index=b.get('capture_index'),
                    index_equal=a.get('capture_index')==b.get('capture_index') if a and b else None,
                    wait_after_image_ms=(time.perf_counter_ns()-a['ready_ns'])/1e6 if a else None,
                    step=info['Step'],msp=info['MotionStartPoint'],direction=info['Direction'])

    def line_event(self):
        self.line_count+=1  # aggregate, never add a JSON record per scanline

    def snapshot_features(self, sdk, device):
        names=('TriggerSelector','TriggerMode','TriggerSource','TriggerActivation','TriggerDelay',
               'Width','Height','OffsetX','OffsetY','PixelFormat','AcquisitionMode',
               'AcquisitionLineRate','AcquisitionLineRateEnable','AcquisitionFrameRate',
               'ExposureMode','ExposureTime','ExposureAuto','Gain','GainAuto',
               'LineSelector','LineMode','LineSource','LineStatus','LineStatusAll',
               'EncoderSelector','EncoderSourceA','EncoderSourceB','EncoderMode',
               'EncoderDivider','EncoderValue','ReverseX','ReverseY',
               'DeviceVendorName','DeviceModelName','DeviceSerialNumber','DeviceFirmwareVersion')
        values={};started=time.perf_counter()
        for name in names:
            if time.perf_counter()-started>.25:
                self.record('camera_feature_snapshot_budget',unqueried=list(names[len(values):]))
                break
            try:
                res,value=sdk.ItkDevToString(device,name.encode('ascii'))
                values[name]=dict(status=int(res),value=value.decode('utf-8',errors='replace')[:256]
                                 if isinstance(value,bytes) else str(value)[:256])
            except Exception as exc:values[name]=dict(unavailable=type(exc).__name__)
        self.record('camera_feature_snapshot',features=values,selector_written=False,
                    duration_ms=(time.perf_counter()-started)*1000)

    def close(self):
        if self.poller:self.poller.close()
        self.record('camera_trace_end',last_capture_index=self.frame,end_of_line_events=self.line_count,
                    pending_metadata=len(self.metadata),pending_images=len(self.images))

    def reset(self):
        self.record('camera_reset_requested')
        with self.lock:
            self.requests.clear();self.images.clear();self.metadata.clear();self.starts.clear()
        self.frame=-1;self.line_count=0


def trace(camera, method, *args, **kwargs):
    """A diagnostic failure must never escape into a camera callback."""
    try:
        t=getattr(camera,'_plc_trace',None)
        if t is not None and t.active:return getattr(t,method)(*args,**kwargs)
    except Exception as exc:
        emit('trace_error',method=method,error=type(exc).__name__,message=str(exc)[:512])
    return None
