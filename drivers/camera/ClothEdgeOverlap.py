"""Estimate cloth contours on each side of the emitted seam."""

import cv2
import numpy as np


HEAD_ROWS = np.arange(8,90,2)
# Keep both sides on the same sampling phase. Sampling alternating rows on
# only one side can mistake the staggered weave for an X displacement.
TAIL_ROWS = -HEAD_ROWS
COARSE_KERNEL = cv2.getGaussianKernel(65,8,cv2.CV_32F).ravel()


def _positions(rows):
    stride = 16
    # Evaluate only the columns consumed by the coarse detector.
    padded = np.pad(rows.astype(np.float32),((0,0),(32,32)),mode='reflect')
    windows = np.lib.stride_tricks.sliding_window_view(padded,len(COARSE_KERNEL),axis=1)[:,::stride]
    coarse = np.einsum('ijk,k->ij',windows,COARSE_KERNEL)
    low, high = np.percentile(coarse,[8,72],axis=1)
    mask = (coarse > (low+.48*(high-low))[:,None]).astype(np.uint8)
    mask = cv2.morphologyEx(mask,cv2.MORPH_CLOSE,np.ones((1,19),np.uint8))
    positions = np.full((len(rows),2),np.nan)
    for i,row in enumerate(rows):
        if high[i]-low[i]<25:
            continue
        ends = np.flatnonzero(np.diff(mask[i],prepend=0,append=0))*stride
        if not len(ends):
            continue
        runs = np.flatnonzero(ends[1::2]-ends[::2]>1500)
        if not len(runs):
            continue
        for side,(x,sign) in enumerate(zip((ends[2*runs[0]],ends[2*runs[-1]+1]),(1,-1))):
            if not 128 < x < len(row)-128:
                continue
            r = row[x-30:x+30].astype(np.float32)
            grad = sign*np.diff(cv2.GaussianBlur(r[None],(0,0),1.8)[0])
            j = int(np.argmax(grad))
            if not 1<=j<len(grad)-1 or grad[j]<4:
                continue
            a,b,c = map(float,grad[j-1:j+2])
            extra = .5*(a-c)/(a-2*b+c) if a-2*b+c<0 else 0.
            positions[i,side] = x-30+j+.5+extra
    return positions


def _at_boundary(y, positions):
    weights = np.isfinite(positions)
    if np.count_nonzero(weights) < len(y)*.72:
        return None
    y, positions = y[weights], positions[weights]
    fit = np.polyfit(y,positions,1)
    error = positions - np.polyval(fit,y)
    good = abs(error-np.median(error))<=24
    if np.count_nonzero(good) < len(weights)*.68 or not np.any(abs(y[good])<22):
        return None
    slope, offset = np.polyfit(y[good],positions[good],1)
    return float(offset) if abs(slope)<.65 else None


def edge_limits(rows, offsets):
    positions = _positions(rows)
    return tuple(_at_boundary(offsets+.5, positions[:,side]) for side in (0,1))


def align_edges(previous, current):
    origin = edge_limits(previous,TAIL_ROWS)
    head = edge_limits(current,HEAD_ROWS)
    return [(side, edge, prior-edge) for side,(prior,edge) in enumerate(zip(origin,head))
            if prior is not None and edge is not None and 3.0<=abs(prior-edge)<=16]


