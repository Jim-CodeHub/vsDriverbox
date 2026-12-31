"""Explicit synthetic bounds verification; never creates hardware or print services."""
import argparse
import json
from pathlib import Path
import sys
import numpy as np
import stitch_stream_final as S
from drivers.camera.StreamRealtime import RealtimeBandExtractor


def fixture(rows):
    full=np.random.default_rng(1113).integers(1,255,(128,2207),dtype=np.uint8)
    st=S.StreamingStitcher.__new__(S.StreamingStitcher)
    st.retain_latest_registered_strip=True
    st._latest_registered_index=1
    st._latest_registered_strip=full[:,:1823]
    st._latest_registered_full_strip=full
    st.records=[{},dict(corrected_width=2207,seam_inset_px=384,canvas_y=0,canvas_x=0,
                       skew_model_y_px=0,adjacent_y_refine_px=0,
                       original_msp=29762250.9765625,direction=False)]
    st.frames=[];st._buffer=None
    st._canvas_shape=full.shape
    st._max_col=full.shape[1]
    engine=RealtimeBandExtractor('unused','unused',seam_inset=384,canvas_start=0,
        canvas_width=128,hold_pix=600,x_base_L=0,x_base_R=0,x_invert=0)
    # Match the active output grid's encoder scale, so the fixture represents
    # exactly `rows` physical print rows under both the grid and legacy modes.
    st.d_step_x=engine._local_grid.units if engine._local_grid is not None else 1.0
    engine._stitcher=st;engine._output_window_row0=0
    engine._infos=[{},dict(Info=dict(Step=rows*st.d_step_x))];engine._scale_bridge_logged=True
    return engine,full


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--offline-verify-band-bounds',action='store_true',required=True)
    parser.add_argument('--result',type=Path,required=True)
    args=parser.parse_args()
    assert not args.result.exists()
    cases=[]
    for rows in [834,1250,1254]:
        engine,full=fixture(rows)
        band,step=engine._extract_registered_band(1)
        c0,c1=599,599+rows
        assert band.shape==(rows,128) and np.array_equal(band,full[:,c0:c1][:,::-1].T)
        assert float(step)==rows and step.machine_bounds==(0.,rows*engine._stitcher.d_step_x)
        cases.append(dict(rows=rows,columns=[c0,c1],old_reference_width=1823,
                          full_width=2207,old_would_exceed=(c1>1823),
                          exact_current_pixels=True,machine_interval_preserved=True))
    engine,_=fixture(1250)
    engine._stitcher._latest_registered_full_strip=engine._stitcher._latest_registered_full_strip[:,:1800]
    rejected=False
    try:engine._extract_registered_band(1)
    except RuntimeError:rejected=True
    assert rejected
    result=dict(passed=True,frozen=bool(getattr(sys,'frozen',False)),synthetic=True,
                physical_field_capture=False,cases=cases,true_out_of_bounds_still_rejected=rejected)
    args.result.parent.mkdir(parents=True,exist_ok=True)
    args.result.write_text(json.dumps(result,indent=2),encoding='utf-8')
    print(json.dumps(result),flush=True)
