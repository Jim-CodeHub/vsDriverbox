"""Exact byte-image fast paths for the Box's separable resampling.

INTER_LINEAR uses OpenCV's interpolation table, including integer rounding.
Uncertain float32 X quantization rows retain the original remap. The uniform
lane shift uses a byte-pair LUT built with the original float32 operations;
it does not quantize or change that shift. Non-applicable images return None
so callers keep their original general implementations.
"""
import os
import threading
from concurrent.futures import ThreadPoolExecutor

import cv2
import numpy as np

TAB=int(cv2.INTER_TAB_SIZE)
_LANE_POOLS = {}
_LANE_POOL_LOCK = threading.Lock()


def lane_workers():
    """Bound CPU use independently from window matching; stages run in order."""
    logical_cpus = os.cpu_count() or 2
    joint_enabled = os.environ.get('BOX_JOINT_CLOTH_EDGE', '1') == '1'
    if joint_enabled and logical_cpus >= 16:
        # Scale with logical CPUs on large machines (32 logical -> 16), matching
        # the parallel axes/seam stages instead of leaving cores idle.
        default = min(16, max(8, logical_cpus // 2))
    else:
        default = min(4, max(1, logical_cpus // 2))
    return max(1, min(32, int(os.environ.get('BOX_AXIS_WORKERS', str(default)))))


def _lane_pool(workers):
    # Reused across frames/runs; ThreadPoolExecutor joins on process exit.
    # No input or output image is cached in this registry.
    with _LANE_POOL_LOCK:
        if workers not in _LANE_POOLS:
            _LANE_POOLS[workers] = ThreadPoolExecutor(
                max_workers=workers, thread_name_prefix='box-axis')
        return _LANE_POOLS[workers]

def _deltas(height, smoothed):
    knots=np.linspace(0.,float(height-1),num=len(smoothed),dtype=np.float32)
    return np.interp(np.arange(height,dtype=np.float32),knots,
                     np.asarray(smoothed,np.float32)).astype(np.float32)

def _eligible(image):
    return (image.dtype==np.uint8 and image.ndim==2 and
            0<min(image.shape) and max(image.shape)<np.iinfo(np.int16).max)


def _warp_y_numpy(image,smoothed,chunk_rows):
    if not _eligible(image):return None
    h,w=image.shape
    delta=_deltas(h,smoothed)
    if not np.isfinite(delta).all() or max(h,w)+float(np.max(abs(delta)))>=np.iinfo(np.int16).max:
        return None
    y=np.arange(h,dtype=np.float32)-delta
    q=np.rint(y*TAB).astype(np.int32)
    # The same relative integer source row and interpolation-table phase can
    # be applied to a run of rows using contiguous views, without 2-D maps.
    key=q-np.arange(h,dtype=np.int32)*TAB
    cuts=np.r_[0,np.flatnonzero(key[1:]!=key[:-1])+1,h]
    out=np.empty_like(image)
    for first,last in zip(cuts[:-1],cuts[1:]):
        offset=int(key[first]//TAB);part=int(key[first]%TAB)
        for start in range(first,last,chunk_rows):
            stop=min(last,start+chunk_rows)
            lo=max(start,-offset);hi=min(stop,h-offset)
            if not part:
                out[start:stop]=0
                if lo<hi:out[lo:hi]=image[lo+offset:hi+offset]
                continue
            acc=np.zeros((stop-start,w),dtype=np.uint16)
            if lo<hi:acc[lo-start:hi-start]=np.multiply(image[lo+offset:hi+offset],TAB-part,dtype=np.uint16)
            lo=max(start,-offset-1);hi=min(stop,h-offset-1)
            if lo<hi:acc[lo-start:hi-start]+=np.multiply(image[lo+offset+1:hi+offset+1],part,dtype=np.uint16)
            acc+=TAB//2;acc//=TAB;out[start:stop]=acc
    return out

def warp_y(image,smoothed,chunk_rows):
    """Same table coordinates as the NumPy kernel, sampled by OpenCV.

    Quantization retains the original float32 order. X phase is zero; Y
    phase is the original 1/32 fraction. Contiguous runs of rows with the
    same interpolation weights share one operation.
    """
    if os.environ.get('BOX_FIXED_AXIS_MAP', '1') == '0':
        return _warp_y_numpy(image,smoothed,chunk_rows)
    if not _eligible(image):return None
    h,w=image.shape
    delta=_deltas(h,smoothed)
    if not np.isfinite(delta).all() or max(h,w)+float(np.max(abs(delta)))>=np.iinfo(np.int16).max:
        return None
    y=np.arange(h,dtype=np.float32)-delta
    q=np.rint(y*TAB).astype(np.int32)
    relative = q - np.arange(h, dtype=np.int32) * TAB
    cuts = np.r_[0, np.flatnonzero(np.diff(relative)) + 1, h]
    out = np.empty((h, w), dtype=np.uint8)
    black = np.zeros((1, w), dtype=np.uint8)
    for start, stop in zip(cuts[:-1], cuts[1:]):
        offset, fraction = divmod(int(relative[start]), TAB)
        # Split at the four source-image edges. Both inputs are ordinary
        # contiguous slices everywhere else, with identical CV_8U weights.
        edges = sorted({start, stop, *(x for x in (-offset-1, -offset, h-offset-1, h-offset)
                                       if start < x < stop)})
        for lo, hi in zip(edges, edges[1:]):
            row = lo + offset
            a = image[row:hi+offset] if 0 <= row < h else None
            b = image[row+1:hi+offset+1] if 0 <= row+1 < h else None
            if fraction == 0 or (a is None and b is None):
                out[lo:hi] = a if a is not None else 0
            else:
                weight = fraction / TAB
                # All values are multiples of 1/32. Offset by a quarter of
                # that unit to reproduce remap's integer half-up rounding.
                cv2.addWeighted(a if a is not None else black, 1-weight,
                                b if b is not None else black, weight,
                                0.25/TAB, dst=out[lo:hi])
    return out


def shift_lane(image,frac,chunk_rows):
    if not _eligible(image) or image.strides[1]!=1:return None
    if abs(frac)<1e-3:return image
    if image.shape[1] == 1:return image.copy()
    weight=abs(float(frac))
    if not np.isfinite(weight) or weight>=1.:return None
    v=np.arange(256,dtype=np.float32)
    # Evaluate the original multiply/add/round sequence for every byte pair.
    # The high byte is the right-hand pixel, the low byte the left-hand pixel.
    # Both direction-specific tables keep the native operation order.
    if frac>0:table=v[:,None]*(1.-weight)+v[None,:]*weight+.5
    else:table=v[None,:]*(1.-weight)+v[:,None]*weight+.5
    table=np.clip(table,0,255).astype(np.uint8).ravel()
    out=np.empty_like(image)
    # Try an exact dyadic interpolation. Check all 65536 byte pairs against
    # the original float32 LUT before selecting this branch for this shift.
    # With denominator 32768 the weighted sum plus half a unit is exactly
    # representable in float32 and never lands on a rounding tie.
    denominator = 32768
    n = round(weight * denominator)
    v_int = np.arange(256, dtype=np.int32)
    near, far = ((v_int[:, None], v_int[None, :]) if frac > 0
                 else (v_int[None, :], v_int[:, None]))
    for numerator in (n, n-1, n+1):
        if not 0 <= numerator <= denominator:
            continue
        trial = (near * (denominator-numerator) + far * numerator + denominator//2) // denominator
        if np.array_equal(trial.ravel(), table):
            beta = numerator / denominator
            if frac > 0:
                dst, a, b = out[:,1:], image[:,1:], image[:,:-1]
                out[:,0] = image[:,0]
            else:
                dst, a, b = out[:,:-1], image[:,:-1], image[:,1:]
                out[:,-1] = image[:,-1]
            cv2.addWeighted(a, 1-beta, b, beta, 0.5/denominator, dst=dst)
            return out
    # A read-only view of overlapping adjacent byte pairs; no full-size maps
    # or floating image buffers. Explicit little-endian encoding matches LUT.
    pairs=np.lib.stride_tricks.as_strided(image,shape=(image.shape[0],image.shape[1]-1,2),
        strides=(image.strides[0],1,1),writeable=False).view('<u2')[...,0]
    rows=max(1,int(chunk_rows)*2)
    def work(start):
        stop=min(image.shape[0],start+rows)
        if frac>0:
            out[start:stop,1:]=table[pairs[start:stop]]
            out[start:stop,0]=image[start:stop,0]
        else:
            out[start:stop,:-1]=table[pairs[start:stop]]
            out[start:stop,-1]=image[start:stop,-1]
    starts=range(0,image.shape[0],rows)
    workers=lane_workers()
    if workers>1 and image.size>=1024*1024 and len(starts)>1:
        # Read shared source/LUT, write disjoint rows, join before pose updates.
        list(_lane_pool(workers).map(work,starts))
    else:
        for start in starts:work(start)
    return out

def warp_x(image,smoothed,chunk_rows):
    if not _eligible(image):return None
    h,w=image.shape
    delta=_deltas(h,smoothed)
    if not np.isfinite(delta).all() or max(h,w)+float(np.max(abs(delta)))>=np.iinfo(np.int16).max:
        return None
    exact=-delta.astype(np.float64)*TAB
    # Float32(x-delta) can straddle a 1/32 tie differently at large x.
    # Prove the entire row has one phase, otherwise use the original remap.
    maxcoord=(w-1+abs(delta)).astype(np.float32)
    error=np.spacing(maxcoord).astype(np.float64)*(TAB/2)
    # Strictly outside every possible half-table tie after float32 rounding.
    # This bound includes the largest coordinate magnitude in the entire row.
    safe=abs(exact-np.floor(exact)-.5)>error
    q=np.rint(exact).astype(np.int32)
    key=np.where(safe,q,np.iinfo(np.int32).min)
    cuts=np.r_[0,np.flatnonzero(key[1:]!=key[:-1])+1,h]
    out=np.empty_like(image)
    for first,last in zip(cuts[:-1],cuts[1:]):
        offset=int(q[first]//TAB);part=int(q[first]%TAB)
        for start in range(first,last,chunk_rows):
            stop=min(last,start+chunk_rows)
            if not safe[first]:
                x=np.arange(w,dtype=np.float32)[None,:]
                mx=np.repeat(x,stop-start,axis=0)-delta[start:stop,None]
                my=np.repeat(np.arange(start,stop,dtype=np.float32)[:,None],w,axis=1)
                out[start:stop]=cv2.remap(image,mx,my,cv2.INTER_LINEAR,borderMode=cv2.BORDER_REPLICATE)
                continue
            lo=min(w,max(0,-offset))
            hi=min(w,max(0,w-offset-(1 if part else 0)))
            dst=out[start:stop];src=image[start:stop]
            dst[:,:lo]=src[:,:1];dst[:,hi:]=src[:,-1:]
            if hi<=lo:continue
            if not part:
                dst[:,lo:hi]=src[:,lo+offset:hi+offset]
            else:
                acc=np.multiply(src[:,lo+offset:hi+offset],TAB-part,dtype=np.uint16)
                acc+=np.multiply(src[:,lo+offset+1:hi+offset+1],part,dtype=np.uint16)
                acc+=TAB//2;acc//=TAB;dst[:,lo:hi]=acc
    return out
