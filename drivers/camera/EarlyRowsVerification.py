"""Offline sender using the production connection and image-send worker."""
import argparse
import json
from pathlib import Path
import queue
import threading
from time import perf_counter
import numpy as np
import cv2
from drivers.camera.Camera import Camera
from drivers.camera.MachineStep import MachineStep


def run():
    p=argparse.ArgumentParser()
    p.add_argument('--verify-early-y-send',action='store_true')
    p.add_argument('--fixture',type=Path,required=True)
    p.add_argument('--port',type=int,required=True)
    p.add_argument('--result',type=Path,required=True)
    a=p.parse_args()
    cam=Camera.__new__(Camera)
    cam.data_connected=False
    cam._Camera__Image_DPI=300
    cam.data_ip,cam.data_port='127.0.0.1',a.port
    cam._log=lambda msg: None
    cam._Camera__frameEcnt=0
    cam._Camera__DtTQueue=queue.Queue()
    def fail(message): raise RuntimeError(message)
    cam.stop=fail
    if not cam.connect(): raise ConnectionError(cam.last_data_error)
    cam.running=True
    rows=json.loads(a.fixture.read_text('utf-8-sig'))
    try:
        if isinstance(rows, dict):
            source = Path(rows['capture'])
            cal = Path(rows['calibration'])
            geometry = {key: rows[key] for key in ('x_base_L', 'x_base_R', 'x_invert', 'hold_pix') if key in rows}
            stitch = Camera.ImageStitch(canvas_start=rows['start'], canvas_width=rows['width'],
                YamlPath=str(cal/'4_final_calib.yaml'), YamlPathFalse=str(cal/'5_final_calib.yaml'),
                cal_sel='新版', stream_realtime=True, stream_seam_inset=384, **geometry)
            if not stitch.load_calib_yaml():
                raise ValueError('Could not load calibration pair')
            records = json.loads((source/'LocalImageInfos.json').read_text('utf-8-sig'))[:rows['limit']]
            worker = threading.Thread(target=cam._Camera__Dt_Thread, daemon=True)
            worker.start()
            timings = []
            def publish(band, step):
                cam._Camera__DtTQueue.put((band.copy(), step))
            for record in records:
                image = cv2.imdecode(np.fromfile(source/record['ImagePath'], dtype=np.uint8), cv2.IMREAD_GRAYSCALE)
                info = record['Info']
                begin = perf_counter()
                bands = stitch.stitch_frame(image, info['Step'], info['Direction'], info['MotionStartPoint'], on_band=publish)
                if len(bands) != 1:
                    raise ValueError('Expected one band per capture')
                timings.append([begin, perf_counter()])
            cam._Camera__DtTQueue.put(None)
            worker.join(60)
            if worker.is_alive() or cam._Camera__frameEcnt != len(records):
                raise RuntimeError('Transmission did not complete')
            from drivers.camera import GridSampler
            a.result.write_text(json.dumps(dict(sent=len(records), times=timings,
                protocol=cam._early_sender.protocol, native=GridSampler._sample is not None,
                stop=cam._early_sender.sent_rows)), encoding='utf-8')
            return
        for item in rows:
            gray=cv2.imdecode(np.fromfile(item['path'],dtype=np.uint8),cv2.IMREAD_GRAYSCALE)
            cam._Camera__DtTQueue.put((gray,MachineStep(len(gray),*item['machine_bounds'])))
            cam._Camera__DtTQueue.put(None)
            cam._Camera__Dt_Thread()
        assert cam._Camera__frameEcnt==len(rows)
        a.result.write_text(json.dumps(dict(sent=len(rows),stop=cam._early_sender.sent_rows)),encoding='utf-8')
    finally:
        cam.disconnect()
