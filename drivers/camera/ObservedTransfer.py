"""Use real forward overlap to refine a sparse pose only where independent texture supports it."""
import cv2
import numpy as np
from drivers.camera import GridSampler
from drivers.camera.JointClothEdge import fast_displacement
from drivers.camera.ExactAxisWarp import _lane_pool, lane_workers
from drivers.camera.SeamProfile import _limit
from drivers.camera.OverlapHandoff import read_region, OverlapHandoff, smoothstep, _release, CONTEXT


def measure(ref, image, center):
    # Resolve the full displacement from a patch containing actual image
    # structure. Reject competing matches and non-reciprocal landmarks.
    radius, half, pitch = 36, 46, 36
    width = ref.shape[1]
    columns = np.arange(radius, width-radius, pitch)
    rows = slice(center-half, center+half)
    def locate(group):
        found = []
        for x in group:
            span = slice(x-radius, x+radius)
            delta = fast_displacement(ref[rows, span], image[rows, span], 6, 10)
            if delta is not None:
                found.append((x, *delta))
        return found
    workers = min(4, lane_workers())
    found = [q for pts in _lane_pool(workers).map(locate, np.array_split(columns, 2*workers)) for q in pts]
    if len(found) < 4:
        return []
    # A terminal landmark can lie entirely on one side of its aperture.
    # Resolve each support boundary more finely and locate observations
    # at their vertical contrast centroid, not the empty centre of a patch.
    points = np.asarray(found)
    boundaries = np.r_[0, np.flatnonzero(np.diff(points[:, 0]) > 4*radius)+1, len(found)]
    centers = points[np.r_[boundaries[:-1], boundaries[1:]-1], 0].astype(int)
    extra = np.unique((centers[:, None]+np.arange(-3*radius,3*radius+1,radius//6)).ravel())
    extra = extra[(extra >= radius) & (extra <= width-radius)]
    sample = np.setdiff1d(extra, points[:,0].astype(int))
    found.extend(q for pts in _lane_pool(workers).map(locate, np.array_split(sample, 2*workers)) for q in pts)
    found.sort()
    strength = np.mean(cv2.absdiff(ref[rows][1:],ref[rows][:-1]), axis=0, dtype=np.float32)**2
    weights = np.r_[0.,np.cumsum(strength, dtype=np.float64)]
    moments = np.r_[0.,np.cumsum(strength*np.arange(width))]
    points = np.asarray(found)
    near = np.isin(points[:,0], extra)
    ll, rr = points[near,0].astype(int)-radius, points[near,0].astype(int)+radius
    contrast = weights[rr]-weights[ll]
    points[near,0] = np.where(contrast > 0., (moments[rr]-moments[ll])/np.maximum(1.e-8, contrast), points[near,0])
    points = points[points[:,0].argsort()]
    # A support ends where even adjacent patch neighborhoods no longer
    # touch. Never interpolate across a wide, unobserved gap.
    gaps = np.diff(points[:, 0]) > 4*radius
    spans = []
    for part in np.split(points, np.flatnonzero(gaps)+1):
        if len(part) < 4:
            continue
        # A single terminal match is unreliable if it jumps farther than
        # its neighbor could support. Trim such unmatched extrema only.
        good = np.linalg.norm(np.diff(part[:,1:], axis=0), axis=1) < 1. + .035*np.diff(part[:,0])
        if not good.any():
            continue
        support = np.flatnonzero(good)
        part = part[support[0]:support[-1]+2]
        pos, u, v = part.T
        # No differential warp if the unobserved margins would occupy
        # more of the profile than the actual matched span.
        if len(part) < 4 or np.ptp(pos) < 8*radius or np.max(np.hypot(u, v)) < .5:
            continue
        left = max(0, int(pos[0])-4*radius)
        right = min(width, int(pos[-1])+4*radius+1)
        spans.append((left, right, part))
    return spans



def bridge(spans):
    out=[]
    for left,right,p in spans:
        if out and left<=out[-1][1]:
            l,h,q=out[-1]
            u,v=q[-3:,1:],p[:3,1:]
            # Only bridge where both endpoint neighbourhoods agree within
            # measurement resolution, including their own internal variation.
            obs=np.vstack((u,v))
            if np.max(np.linalg.norm(obs[:,None,:]-obs[None,:,:],axis=2))<1.:
                # Fill only the gap between measurements. Interpolate in
                # the same field with the same displacement derivative bound.
                lines=np.linspace(q[-1],p[0],int(np.ceil((p[0,0]-q[-1,0])/60))+1)
                out[-1]=(l,right,np.vstack((q,lines[1:-1],p)))
                continue
        out.append((left,right,p))
    return out


def mapping(points, left, right, width):
    x = np.arange(left, right, dtype=np.float32)
    pos, dx, dy = points.T
    index = np.searchsorted(pos, x).clip(1, len(pos)-1)
    dist = np.minimum(abs(x-pos[index-1]), abs(x-pos[index]))
    weight = 1-smoothstep((dist-60)/60)
    if not left:
        weight[:int(pos[0])] = 1.
    if right == width:
        weight[int(pos[-1])-left:] = 1.
    if left:
        weight *= smoothstep((x-left)/60)
    if right < width:
        weight *= smoothstep((right-1-x)/60)
    # A bounded gradient keeps the physical map monotone even when two
    # patches disagree. Preserve the unmeasured exterior on both sides.
    def bounded(a, limit):
        values = np.interp(x, pos, a).astype(np.float32)*weight
        target = _limit(values, limit)
        for _ in range(2):
            target = _limit(target + np.clip(values-target, -.5, .5), limit)
        distance = np.minimum(x-left if left else width, right-1-x if right < width else width)
        return np.clip(target, -limit*distance, limit*distance, out=target)
    return x, weight, bounded(dx, .023), bounded(dy, .035)


def refine_stations(grid, prior, band):
    _, old, delta, origin, scale, h, old_x, _ = prior
    reach = CONTEXT
    center = reach//2
    half = reach//8
    start, stop = center-half, center+half
    depth = len(band)-CONTEXT
    if (depth <= stop+reach or h < grid.x_blend_rows or len(old.x) != band.shape[1]
            or not OverlapHandoff._covered(old, delta, origin, scale, h, h+reach-1)):
        return None
    # Only the real trailing part of the earlier view is read.
    rows = np.arange(h, h+reach)
    if (GridSampler.available(old) and getattr(old, 'edge_evidence', None) is None
            and not getattr(old, 'cloth_edge_adjustments', ())):
        t = (origin+rows*scale).astype(np.float32)
        ref = GridSampler.sample_rows(old, t*len(old.shifts)-.5, 1-t*getattr(old, 'feed_release', 1.), delta)
    else:
        ref = read_region(grid, old, delta, origin, scale, rows, slice(None), old_x)
    return apply_observed(ref, band, center, half, depth)


def apply_observed(ref, band, center, half, depth):
    start, stop = center-half, center+half
    spans = measure(ref, band, center+half)
    if not spans:
        return None
    observations=sum(len(p[2]) for p in spans)
    spans=bridge(spans)
    y = np.arange(start, depth, dtype=np.float32)
    release = _release((y-stop)/(depth-stop-1))
    alpha = smoothstep((y[:2*half]-start)/(2*half-1))[:, None]
    regions = []
    for i, (left, right, part) in enumerate(spans):
        if i:
            left = max(left, int(spans[i-1][2][-1, 0]+part[0, 0])//2)
        if i+1 < len(spans):
            right = min(right, int(part[-1, 0]+spans[i+1][2][0, 0])//2)
        x, weight, dx, dy = mapping(part, left, right, band.shape[1])
        out = np.empty((depth-start, right-left), np.uint8)
        def sample(first):
            sl = slice(first,first+24)
            t = release[sl, None]
            cv2.remap(band, x+t*dx, y[sl,None]+t*dy, cv2.INTER_LINEAR, dst=out[sl], borderMode=cv2.BORDER_REPLICATE)
        workers = min(4, lane_workers())
        list(_lane_pool(workers).map(sample, range(0, len(y), 24)))
        patch = band[:depth, left:right]
        original = ref[:stop, left:right]
        mix = weight*(1-alpha)
        out[:2*half] = np.rint(original[start:]*mix+out[:2*half]*(1-mix)).astype(np.uint8)
        patch[start:] = out
        patch[:start] = np.rint(patch[:start]+weight*(original[:start].astype(np.float32)-patch[:start])).astype(np.uint8)
        regions.append((left, right))
    return dict(regions=regions, transfer_rows=[start,stop], release_end=depth,
                observations=observations, observed_transfer=True)
