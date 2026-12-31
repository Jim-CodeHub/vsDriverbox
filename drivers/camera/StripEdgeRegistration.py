"""Measure a pair of opposite contours in a bidirectional overlap."""

import cv2
import numpy as np

EDGE_ROWS = (-130, -104, -78, -52, -26, 26, 52, 78, 104, 130)


def contour_pair(row):
    stride = 12
    coarse = row[::stride]
    counts = np.bincount(coarse, minlength=256).cumsum()
    dark, bright = np.searchsorted(counts, len(coarse) * np.array([.20, .96]))
    min_span = 160
    if bright - dark < 35:
        # Fallback for narrow plain/solid strips occupying < 4% of the scan width (e.g. 10-70 mm).
        dark, bright = np.searchsorted(counts, len(coarse) * np.array([.20, .995]))
        if bright - dark < 35:
            return None
        min_span = 96
    above = coarse >= (dark + bright)/2
    cuts = np.flatnonzero(above[1:] != above[:-1])+1
    if len(cuts)<2:
        return None
    spans = np.diff(cuts)*stride
    # Both contours need real background on the other side of the edge.
    # The width of the feature relative to the crop is immaterial.
    usable = (cuts[:-1]*stride>160)&(cuts[1:]*stride<len(row)-160)&(spans>min_span)
    if not usable.any():
        return None
    j = np.argmax(np.where(usable,spans,0))
    a,b = cuts[j:j+2]*stride
    first_sign = 1 if above[cuts[j]] else -1
    refined = []
    for x, polarity in ((a, first_sign), (b, -first_sign)):
        base = x-20
        roi = row[None,base:x+20].astype(np.float32)
        grad = polarity*np.diff(cv2.GaussianBlur(roi, (7, 1), 1.0)[0])
        k = int(np.argmax(grad))
        if k < 2 or k >= len(grad)-2 or grad[k] < 5:
            return None
        l, m, r = map(float, grad[k-1:k+2])
        offset = .5*(l-r)/(l-2*m+r) if l-2*m+r<0 else 0.0
        refined.append(base+k+.5+offset)
    return refined


def match_edges(previous, current, centre, previous_correction=None):
    offsets, edges, differences = [], [], []
    for i, y in enumerate(EDGE_ROWS):
        row = i if centre is None else centre+y
        p, q = contour_pair(previous[row]), contour_pair(current[row])
        if p is not None and q is not None:
            offsets.append(y)
            edges.append(q)
            differences.append(np.subtract(p, q))
    if len(offsets)<5 or min(map(abs, offsets))>26 or offsets[-1]-offsets[0]<104:
        return None
    two_sided = offsets[1] < 0 < offsets[-2]
    shifts = np.asarray(differences)
    agreement = np.median(shifts, axis=0)
    if np.max(np.abs(shifts-agreement)) > 2.2:
        return None
    # Interpolate between two independent parts of the overlap, centred on
    # the seam. The two edges must move together and retain the strip's width.
    y = np.asarray(offsets, dtype=np.float64)
    y0 = y - y.mean()
    slope = (y0 @ shifts) / (y0 @ y0)
    shift = np.median(shifts-y[:,None]*slope, axis=0)
    edges = np.asarray(edges)
    edge_at_cut = edges.mean(axis=0) - (y0 @ edges / (y0 @ y0))*y.mean()
    if previous_correction is None:
        if not (12 < min(abs(shift)) <= max(abs(shift)) < 80 and abs(shift[0]-shift[1]) < 3.5):
            return None
    else:
        shift += previous_correction
        if not two_sided or np.max(np.abs(shift)) > 3.0:
            return None
    if abs(shift[0]-shift[1]) > max(1.2, .002*np.diff(edge_at_cut)[0]):
        return None
    return edge_at_cut, shift, two_sided
