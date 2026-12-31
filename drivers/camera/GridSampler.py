"""Optional CPU sampler for the local seam grid. Reference path stays available."""
import ctypes
import os
import sys
from pathlib import Path

import numpy as np

from drivers.camera.ExactAxisWarp import _lane_pool, lane_workers


def _load():
    if os.name != 'nt' or os.environ.get('BOX_NATIVE_GRID','1')=='0':
        return None
    candidates = [Path(__file__).with_name('DLL')/'local_seam_sample.dll']
    meipass = getattr(sys, '_MEIPASS', None)
    if meipass:
        candidates.append(Path(meipass)/'drivers'/'camera'/'DLL'/'local_seam_sample.dll')
    library = None
    for dll_path in candidates:
        if dll_path.is_file():
            try:
                library = ctypes.CDLL(str(dll_path))
                break
            except OSError:
                continue
    if library is None:
        return None
    ptr,integer=ctypes.c_void_p,ctypes.c_int
    try:
        sample=library.sample_grid
    except AttributeError:
        return None
    sample.restype=None
    sample.argtypes=[ptr,integer,integer,integer,integer,integer,ptr,integer,
                     ptr,ptr,ptr,ptr,integer,integer,integer,integer]
    try:
        head = library.sample_head
    except AttributeError:
        head = None  # old DLL: use the original Python/OpenCV head
    else:
        head.restype = None
        head.argtypes = sample.argtypes + [ptr]*4
    try:
        axes = library.sample_axes
    except AttributeError:
        axes = None
    else:
        axes.restype = None
        axes.argtypes = [ptr,integer,integer,integer,ptr,ptr,ptr,ptr,ptr,
                         integer,integer,integer,integer]
    sample.axes = axes
    sample.head = head
    return sample


_sample=_load()


def available(source):
    im=source.image
    if hasattr(im, 'gpu'):
        return False
    return (_sample is not None and im.ndim==2 and im.dtype==np.uint8 and im.strides[1]==1
            and 0<im.strides[0]<2**31 and max(im.shape)<32767)


def head_available(source):
    return available(source) and getattr(_sample, 'head', None) is not None


def sample_rows(source,base,weight=None,delta=None,*,output=None,first=0,last=None,
                lateral=None,gain=None,arc=None,curve=None):
    image=source.image
    base=np.ascontiguousarray(base,dtype=np.float32).reshape(-1)
    shifts=np.ascontiguousarray(source.shifts,dtype=np.float32)
    weight=np.ascontiguousarray(weight,dtype=np.float32) if weight is not None else None
    delta=np.ascontiguousarray(delta,dtype=np.float32) if delta is not None else None
    height,width=len(base),len(source.x)
    out=output if output is not None else np.empty((height,width),np.uint8)
    last=width if last is None else last
    if output is not None and (out.shape!=(height,width) or out.dtype!=np.uint8 or not out.flags.c_contiguous):
        raise ValueError('Native row output must have the full contiguous band stride')
    if not 0<=first<=last<=width:
        raise ValueError('Native column interval is outside the output')
    args=(image.ctypes.data,image.strides[0],*image.shape,source.first_col,source.row0,
          shifts.ctypes.data,len(shifts),base.ctypes.data,weight.ctypes.data if weight is not None else None,
          delta.ctypes.data if delta is not None else None,out.ctypes.data,width,height)
    if (shifts.ndim != 1 or not len(shifts)
            or (delta is not None and (delta.shape != (width,) or weight is None or weight.shape != (height,)))):
        raise ValueError('Invalid grid vectors')
    fn = _sample
    profile = ()
    if lateral is not None:
        if not head_available(source) or gain is None or delta is None or (arc is None) != (curve is None):
            raise ValueError('Incomplete head projection')
        # Keep each contiguous buffer alive until all worker futures finish.
        buffers = [None if v is None else np.ascontiguousarray(v,dtype=np.float32)
                   for v in (lateral,gain,arc,curve)]
        if any(v is not None and v.shape != (n,) for v,n in zip(buffers,(width,height,width,height))):
            raise ValueError('Head projection dimensions do not match the band')
        profile = tuple(None if v is None else v.ctypes.data for v in buffers)
        fn = _sample.head
    workers=lane_workers()
    columns=last-first
    span=max(64,((columns+workers*64-1)//(workers*64))*64)
    def part(left):
        fn(*args,left,min(last,left+span),*profile)
    if workers==1 or columns<=span:
        part(first)
    else:
        list(_lane_pool(workers).map(part,range(first,last,span)))
    return out


def sample_axes(image, out, fx, fy, cross_x, cross_y, reflect):
    if (not getattr(_sample, 'axes', None) or image.ndim!=2 or image.dtype!=np.uint8
            or image.strides[1]!=1 or not 0 < image.strides[0]<2**31
            or not 0<min(image.shape) or max(image.shape)>=32767
            or out.dtype!=np.uint8 or out.ndim!=2 or not out.flags.c_contiguous):
        return False
    height,width=out.shape
    if (min(height,width)<=0 or max(height,width)>=32767 or fx is None or fy is None
            or np.shares_memory(image,out)):
        return False
    vectors=[]
    for arr,n in zip((fx,fy,cross_x,cross_y),(width,height,height,width)):
        if arr is None:
            vectors.append(np.zeros(n,np.float64))
        elif arr.shape!=(n,) or not np.isfinite(arr).all():
            return False
        else:
            vectors.append(np.ascontiguousarray(arr,dtype=np.float64))
    for axis,cross in ((fx,cross_x),(fy,cross_y)):
        if cross is not None and np.result_type(axis,cross)!=np.float64:
            return False
    args=(image.ctypes.data,image.strides[0],*image.shape,
          *(v.ctypes.data for v in vectors),out.ctypes.data,width)
    workers=lane_workers()
    chunk=max(64,(height+workers*2-1)//(workers*2))

    def render(first):
        _sample.axes(*args,first,min(first+chunk,height),int(bool(reflect)))
    if workers==1 or chunk>=height:
        render(0)
    else:
        list(_lane_pool(workers).map(render,range(0,height,chunk)))
    return True
