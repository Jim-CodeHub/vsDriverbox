"""Independent spatial NCC evidence for a bounded, otherwise rejected phase shift.

No machine-specific offsets or pass indices. A single strong window is not enough.
"""
import cv2
import numpy as np
from time import perf_counter


SEARCH_MARGIN_PX = 12


def _translation(a, b, margin=SEARCH_MARGIN_PX):
    response=cv2.matchTemplate(b,a[margin:-margin,margin:-margin],cv2.TM_CCOEFF_NORMED)
    _,score,_,(x,y)=cv2.minMaxLoc(response)
    delta=np.array([x-margin,y-margin],dtype=float)
    edge=x in (0,response.shape[1]-1) or y in (0,response.shape[0]-1)
    for axis in (0,1):
        j=x if axis==0 else y
        line=response[y,:] if axis==0 else response[:,x]
        if 0<j<len(line)-1:
            denominator=float(line[j-1]-2*line[j]+line[j+1])
            if denominator < -1e-8:
                delta[axis]+=.5*float(line[j-1]-line[j+1])/denominator
    other=response.copy();other[max(0,y-3):y+4,max(0,x-3):x+4]=-1
    return delta,float(score),bool(edge),float(score-np.max(other))


def verify_translation(patches, proposed_dy, fraction_gap, minimum_windows=3):
    """Require forward/backward unique matches in independent scan-axis windows."""
    started=perf_counter()
    windows=[]
    for window_index, aa, bb in patches:
        if aa.shape!=bb.shape or min(aa.shape,default=0)<64:
            continue
        a=cv2.GaussianBlur(aa,(0,0),1.2).astype(np.float32)
        b=cv2.GaussianBlur(bb,(0,0),1.2).astype(np.float32)
        if min(float(a.std()),float(b.std()))<4:
            continue
        forward,score,edge,gap=_translation(a,b)
        backward,reverse_score,reverse_edge,reverse_gap=_translation(b,a)
        cycle=float(np.linalg.norm(forward+backward))
        dy=float(forward[1]+fraction_gap)
        accepted=(not edge and not reverse_edge and min(score,reverse_score)>=.65
            and min(gap,reverse_gap)>=.02 and cycle<=.5 and abs(dy-proposed_dy)<=1.25)
        windows.append(dict(window=int(window_index),accepted=bool(accepted),dy_px=dy,
            dx_integer_px=float(forward[0]),score=score,reverse_score=reverse_score,
            peak_gap=gap,reverse_peak_gap=reverse_gap,cycle_px=cycle))
    accepted=[r for r in windows if r['accepted']]
    if len(accepted)>=minimum_windows:
        dys=[r['dy_px'] for r in accepted]
        med_dy=float(np.median(dys))
        coherent=[r for r in accepted if abs(r['dy_px']-med_dy)<=.85]
        accepted=coherent
    else:
        med_dy=float(proposed_dy)
    return dict(accepted=len(accepted)>=minimum_windows,valid_windows=len(accepted),
        proposed_dy_px=float(proposed_dy),verified_dy_px=float(med_dy),
        method='independent_bidirectional_unique_NCC',windows=windows,
        duration_ms=(perf_counter()-started)*1000)
