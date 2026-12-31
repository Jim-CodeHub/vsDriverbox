"""Explicit no-device diagnostic verification, including loopback Modbus TCP.

This CLI never constructs a hardware Camera, opens a device, or writes a PLC.
Synthetic camera SDK buffers and a local read-only test PLC are explicit.
"""
import argparse
import ctypes
import hashlib
import json
import os
from pathlib import Path
import queue
import socketserver
import struct
import threading
import time
import types
import unittest
from unittest.mock import patch
import numpy as np
from drivers.camera.Camera import Camera
import drivers.camera.IKapC as SDK
import drivers.camera.IKapCDef as SDKDEF
from utils import plc_camera_trace as trace
from utils import clock_trace


def wait_for(fn,timeout=3):
    end=time.monotonic()+timeout
    while time.monotonic()<end:
        if fn():return
        time.sleep(.005)
    raise AssertionError('Loopback verification timed out')


class PLCServer(socketserver.ThreadingTCPServer):
    allow_reuse_address=True;daemon_threads=True
    def __init__(self):
        self.values=(123.5,70.625,0xC800);self.requests=[];self.fail_positions=False
        super().__init__(('127.0.0.1',0),PLCHandler)
        self.worker=threading.Thread(target=self.serve_forever,daemon=True);self.worker.start()
    def close(self):self.shutdown();self.server_close();self.worker.join(timeout=1)


def exact(sock,n):
    data=b''
    while len(data)<n:
        part=sock.recv(n-len(data))
        if not part:raise EOFError
        data+=part
    return data


class PLCHandler(socketserver.BaseRequestHandler):
    def handle(self):
        while True:
            try:
                header=exact(self.request,7);tid,proto,length,unit=struct.unpack('>HHHB',header)
                pdu=exact(self.request,length-1);function=pdu[0]
                address,count=struct.unpack('>HH',pdu[1:5])
                self.server.requests.append((function,address,count))
                if function!=3:payload=bytes([function|128,1])
                elif address==180 and count==4 and self.server.fail_positions:payload=b'\x83\x04'
                elif address==180 and count==4:
                    x,y,_=self.server.values
                    values=[]
                    for v in [x,y]:
                        hi,lo=struct.unpack('>HH',struct.pack('>f',v));values.extend([lo,hi])
                    payload=b'\x03\x08'+struct.pack('>4H',*values)
                elif address==190 and count==1:payload=b'\x03\x02'+struct.pack('>H',self.server.values[2])
                else:payload=b'\x83\x02'
                self.request.sendall(struct.pack('>HHHB',tid,proto,len(payload)+1,unit)+payload)
            except (EOFError,ConnectionError,OSError):return


class DiagnosticsTests(unittest.TestCase):
    def setUp(self):self.server=PLCServer()
    def tearDown(self):self.server.close()
    def client(self):return Camera.VisionModbus(ip='127.0.0.1',port=self.server.server_address[1],timeout=.2,retries=0)

    def test_existing_rpc_result_and_failure_cache_preserved(self):
        c=self.client()
        try:
            self.assertTrue(c.get_info());self.assertEqual(c.x_axis_pos(),1235000.)
            self.assertEqual(c.y_axis_pos(),706250.);self.assertTrue(c.is_right_to_left())
            self.assertEqual(self.server.requests,[(3,180,4),(3,190,1)])
            self.server.fail_positions=True
            self.assertFalse(c.get_info());self.assertEqual(c.y_axis_pos(),706250.)
            self.assertFalse(c._trace_last_read['cache_valid'])
        finally:c.close()

    def test_separate_readonly_client_and_automatic_suspend(self):
        primary=self.client();obs=trace.PLCReadObserver(self.client,'test_readonly')
        try:
            primary._trace_observer=obs;obs.start()
            wait_for(lambda:obs.sample_count>=3)
            self.assertTrue(primary.get_info());self.assertIsNotNone(obs.latest)
            self.assertTrue(all(r in [(3,180,4),(3,190,1)] for r in self.server.requests))
            self.server.fail_positions=True
            self.assertFalse(primary.get_info());self.assertTrue(obs.stop_event.is_set())
        finally:obs.close();primary.close()

    def test_disabled_diagnostics_do_not_create_connection(self):
        with patch.dict(os.environ,{'BOX_PLC_TRACE':'0'}):
            obs=trace.PLCReadObserver(lambda:self.fail('Must not connect'),'disabled');obs.start()
            self.assertIsNone(obs.thread)

    def test_shadow_failure_backoff_and_bounded_close(self):
        self.server.fail_positions=True;obs=trace.PLCReadObserver(self.client,'test_backoff')
        obs.start();wait_for(lambda:obs.errors>=1);time.sleep(.25)
        self.assertEqual(obs.errors,1)
        begin=time.perf_counter();obs.close();self.assertLess(time.perf_counter()-begin,.7)

    def test_unknown_camera_features_never_write_selector(self):
        class FakeSDK:
            def ItkDevToString(self,h,name):return 3,b''
        rows=[]
        with patch.object(trace,'event',side_effect=lambda c,s,**kw:rows.append((s,kw))):
            t=trace.CameraTrace({});t.snapshot_features(FakeSDK(),None)
        row=next(kw for s,kw in rows if s=='camera_feature_snapshot')
        self.assertFalse(row['selector_written']);self.assertEqual(row['features']['TriggerSource']['status'],3)

    def test_pairing_is_passive_and_bounded(self):
        rows=[]
        with patch.object(trace,'event',side_effect=lambda c,s,**kw:rows.append((s,kw))):
            t=trace.CameraTrace({});image=np.ones((8,8),np.uint8);info={'Step':5.,'Direction':True,'MotionStartPoint':8.}
            before=dict(info);pixels=image.copy();t.frame_start(4);ctx=t.metadata_begin()
            t.metadata_ready(info,ctx,types.SimpleNamespace());t.image_ready(4,image,types.SimpleNamespace())
            t.paired(image,info)
            self.assertEqual(before,info);self.assertTrue(np.array_equal(image,pixels))
            paired=next(kw for s,kw in rows if s=='image_metadata_paired');self.assertTrue(paired['index_equal'])
            for i in range(300):t.frame_start(i)
            self.assertLessEqual(len(t.requests),256);self.assertLessEqual(len(t.starts),256)
            t.reset();self.assertFalse(t.requests);self.assertFalse(t.metadata)

    def test_logger_exception_cannot_escape_callback(self):
        with patch.object(trace,'event',side_effect=RuntimeError('test logger unavailable')):
            t=trace.CameraTrace({});cam=types.SimpleNamespace(_plc_trace=t)
            trace.trace(cam,'frame_start',0);trace.trace(cam,'record','known_error')

    def test_poll_interval_clamps_invalid_and_high_rates(self):
        for value,expected in [('nan',.1),('0',.1),('bad',.1),('10',2.),('.2',.2)]:
            with patch.dict(os.environ,{'BOX_PLC_POLL_INTERVAL_S':value}):self.assertEqual(trace.interval(),expected)

    def test_callbacks_fifo_metadata_and_tcp_pixels_exact_on_off(self):
        outputs=[]
        for observe in [False,True]:
            with patch.dict(os.environ,{'BOX_PLC_TRACE':'1' if observe else '0'}):
                packets=self.simulated_camera(observe)
                outputs.append(packets)
        self.assertEqual(outputs[0],outputs[1]);self.assertEqual(len(outputs[1]),3)

    def simulated_camera(self,observe):
        # Exercise actual callback -> metadata worker -> stitch worker -> sender.
        c=Camera.__new__(Camera);packets=[];paired=[]
        c.running=True;c.data_connected=True;c._machine_step_protocol=False;c.DATA_HEADER_SIZE=28
        c.data_socket=types.SimpleNamespace(sendall=lambda data:packets.append(data))
        c._log=lambda msg:None;c._log_error=lambda msg:self.fail(msg)
        c._Camera__cap_mode=False;c._Camera__log_img_mode=False;c._Camera__image_queue=None
        c._Camera__realtime_display_enabled=False;c._Camera__frameScnt=0;c._Camera__frameOcnt=0;c._Camera__frameEcnt=0
        c._Camera__m_hStream=None;c._Camera__error_check=lambda res:self.assertEqual(res,0)
        for name in ['MbTQueue','StTQ_inf','StTQ_img','DtTQueue']:setattr(c,'_Camera__'+name,queue.Queue())
        c._Camera__modbus=self.client();c._plc_trace=trace.CameraTrace(dict(simulated_camera=True))
        class CropOnly:
            def stitch_frame(self,image,step,direction,msp,on_band):
                # A deliberately tiny synthetic processor. Real geometry is tested separately.
                paired.append((step,direction,msp))
                on_band(image[5:45,10:90],40.)
        c._Camera__stitch=CropOnly()
        threads=[threading.Thread(target=getattr(c,'_Camera__'+name),daemon=True) for name in ['Mb_Thread','St_Thread','Dt_Thread']]
        for t in threads:t.start()
        if observe:c._plc_trace.start_polling(self.client,c._Camera__modbus)
        try:
            for index in range(3):
                self.server.values=(123.5+index,70.625*(index+1),0xC800 if index%2 else 0x8800)
                c.cb_on_start_of_frame(None)
                # Input is supplied once per frame, no future frame is preloaded.
                # The unmodified production worker drains metadata between its
                # 1-second image waits; real field scan duration is about 3 s.
                # Wait for that existing drain rather than preload a future image.
                wait_for(lambda:c._Camera__StTQ_inf.qsize()>0)
                wait_for(lambda:c._Camera__StTQ_inf.qsize()==0)
                image=(np.arange(64*128,dtype=np.uint16).reshape(64,128)+index).astype(np.uint8)
                c.ReceiveBuff=ctypes.create_string_buffer(image.tobytes())
                info=types.SimpleNamespace(State=SDKDEF.ITKBUFFER_VAL_STATE_FULL,ImageSize=image.nbytes,
                     ImageHeight=64,ImageWidth=128,BlockID=index+10,TimestampNs=100000+index,
                     FrameStartTimestampFromCameraNs=90000+index)
                with patch.object(SDK,'ItkStreamGetCurrentBuffer',return_value=(0,None)),\
                     patch.object(SDK,'ItkBufferGetInfo',return_value=(0,info)),\
                     patch.object(SDK,'ItkBufferRead',return_value=0):c.cb_on_end_of_frame(None)
                wait_for(lambda:len(packets)==index+1)
                expected=image[5:45,10:90].copy().tobytes()
                self.assertEqual(packets[-1][28:],expected)
                self.assertEqual(struct.unpack('<IIIIId',packets[-1][:28]),(0x4D414749,28+len(expected),80,40,len(expected),40.))
                self.assertEqual(paired[-1],(70.625*(index+1)*10000,bool(index%2), (123.5+index)*10000))
            if observe:self.assertFalse(c._plc_trace.images);self.assertFalse(c._plc_trace.metadata)
            return [hashlib.sha256(p).hexdigest() for p in packets]
        finally:
            c.running=False;c._plc_trace.close()
            for name in ['MbTQueue','StTQ_inf','StTQ_img','DtTQueue']:getattr(c,'_Camera__'+name).put(None)
            for t in threads:t.join(timeout=1.2)
            c._Camera__modbus.close()


def main():
    p=argparse.ArgumentParser();p.add_argument('--offline-verify-plc-trace',action='store_true')
    p.add_argument('--result',type=Path,required=True);args=p.parse_args()
    started=time.perf_counter();suite=unittest.defaultTestLoader.loadTestsFromTestCase(DiagnosticsTests)
    result=unittest.TextTestRunner(verbosity=2).run(suite)
    writer=clock_trace._writer
    if writer:writer.q.join()
    report=dict(passed=result.wasSuccessful(),tests=result.testsRun,failures=len(result.failures),errors=len(result.errors),
                seconds=time.perf_counter()-started,frozen=bool(getattr(__import__('sys'),'frozen',False)),
                physical_plc=False,physical_camera=False,loopback_modbus=True,
                synthetic_sdk_buffers=True,production_gate_changed=False)
    args.result.parent.mkdir(parents=True,exist_ok=True)
    args.result.write_text(json.dumps(report,indent=2),encoding='utf-8')
    if not result.wasSuccessful():raise SystemExit(1)


if __name__=='__main__':main()
