"""Explicit offline verification entry; never constructs Camera/Printer devices."""
import argparse
import hashlib
import json
import sys
import time
from pathlib import Path
import cv2
import numpy as np
from drivers.camera.StreamRealtime import RealtimeBandExtractor


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--offline-verify-xcont', action='store_true', required=True)
    parser.add_argument('--source', type=Path, required=True)
    refs=parser.add_mutually_exclusive_group(required=True)
    refs.add_argument('--reference', type=Path)
    refs.add_argument('--reference-manifest', type=Path)
    parser.add_argument('--result', type=Path, required=True)
    parser.add_argument('--limit', type=int, default=57)
    parser.add_argument('--calib-dir', type=Path, default=None,
                        help='Offline verification only: explicit matching calibration pair directory')
    parser.add_argument('--hold-pix', type=int, default=500)
    parser.add_argument('--save-bands', type=Path, default=None,
                        help='Offline verification only: save exact bands for downstream replay')
    parser.add_argument('--zero-msp-indices', default='',
                        help='Offline fault injection only: comma-separated input indices')
    args=parser.parse_args()
    zero_indices={int(i) for i in args.zero_msp_indices.split(',') if i.strip()}
    reference_rows=(json.loads(args.reference_manifest.read_text(encoding='utf-8'))['packets']
                    if args.reference_manifest else None)
    if args.result.exists(): raise FileExistsError(args.result)
    root=Path(getattr(sys,'_MEIPASS',Path(__file__).resolve().parents[2]))
    cal=args.calib_dir.resolve() if args.calib_dir else root/'calib';start=time.perf_counter()
    report=dict(frozen=bool(getattr(sys,'frozen',False)),frames=[],packets=[],error=None,
                hold_pix=args.hold_pix,calibration_dir=str(cal),
                injected_zero_msp_indices=sorted(zero_indices),
                calibration_sha256={str(i):hashlib.sha256((cal/f'{i}_final_calib.yaml').read_bytes()).hexdigest() for i in (4,5)})
    cv2.setNumThreads(4)
    engine=RealtimeBandExtractor(cal/'4_final_calib.yaml',cal/'5_final_calib.yaml',seam_inset=384,
        canvas_start=7906,canvas_width=21259,hold_pix=args.hold_pix,x_base_L=2461790,x_base_R=29057700,x_invert=629)
    if args.save_bands:
        args.save_bands.mkdir(parents=True,exist_ok=False)
    def read(path):
        im=cv2.imdecode(np.fromfile(path,dtype=np.uint8),cv2.IMREAD_GRAYSCALE)
        if im is None:raise ValueError(f'Cannot read {path}')
        return im
    try:
        infos=json.loads((args.source/'LocalImageInfos.json').read_text(encoding='utf-8'))[:args.limit]
        for input_index,r in enumerate(infos):
            v=dict(r['Info'])
            if input_index in zero_indices:v['MotionStartPoint']=0.0
            image=read(args.source/Path(r['ImagePath'].replace('\\','/')))
            tick=time.perf_counter()
            bands=engine.process_frame(image,v['Step'],v['Direction'],v['MotionStartPoint'])
            process_seconds=time.perf_counter()-tick
            for band,step in bands:
                k=len(report['frames'])
                digest=hashlib.sha256(band.tobytes()).hexdigest()
                bounds=getattr(step,'machine_bounds',None)
                expected=(0.0 if k==0 else float(infos[k-1]['Info']['Step']),float(infos[k]['Info']['Step']))
                if bounds != expected: raise AssertionError(f'Machine bounds lost/misaligned: {k} {bounds} {expected}')
                if reference_rows is None:
                    ref=read(args.reference/f'{k}.tif')
                    same=band.shape==ref.shape and np.array_equal(band,ref)
                else:
                    ref=reference_rows[k]
                    same=list(band.shape)==ref['shape'] and digest==ref['sha256']
                    if 'machine_bounds' in ref and list(bounds)!=ref['machine_bounds']:
                        raise AssertionError(f'Machine bounds differ from reference: {k}')
                report['frames'].append(dict(index=k,shape=list(band.shape),step=step,machine_bounds=bounds,pixel_equal=bool(same),
                    sha256=digest,released_during_input=input_index,process_seconds=process_seconds,
                    pose=engine._stitcher.records[-1],
                    output_coordinates=engine.last_output_coordinate_info))
                report['packets'].append(dict(index=k,shape=list(band.shape),sha256=digest,machine_bounds=bounds))
                if args.save_bands:
                    import tifffile
                    tifffile.imwrite(args.save_bands/f'{k}.tif',band,photometric='minisblack',
                                     resolution=(300.,300.),resolutionunit='INCH')
                if not same or band.shape[0]!=step:raise AssertionError(f'Frame {k} differs from validated reference')
            args.result.write_text(json.dumps(report,indent=2),encoding='utf-8')
        if len(report['frames'])!=args.limit:raise AssertionError('Incomplete replay')
        report['mode']=engine._output_coordinates
        report['last_bridge']=engine.last_output_coordinate_info
    except Exception as exc:
        report['error']=repr(exc)
        raise
    finally:
        engine.reset();report['elapsed_seconds']=time.perf_counter()-start
        args.result.write_text(json.dumps(report,indent=2),encoding='utf-8')

if __name__=='__main__':main()
