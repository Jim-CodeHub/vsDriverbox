"""Transfer between two real observations only where their common geometry disagrees."""

import cv2
import numpy as np
from copy import copy
from drivers.camera import GridSampler
from drivers.camera.SeamProfile import _limit
from drivers.camera.ExactAxisWarp import _lane_pool, lane_workers
from drivers.camera.JointClothEdge import fast_displacement


CONTEXT = 192
FORWARD = 350
PROBE_ROWS = np.arange(-56, 100, 2)
PROBE_X_STEP = 4


def smoothstep(value):
    t = np.clip(value, 0., 1.).astype(np.float32)
    return t * t * (3 - 2 * t)


def read_region(grid, source, delta, phase_origin, phase_scale, rows, cols, x_field):
    """Sample selected coordinates using the same inverse map as the actual band."""
    phase = (phase_origin + rows * phase_scale).astype(np.float32)[:, None]
    h = len(source.shifts)
    y = (phase * h - .5) + (1 - phase*getattr(source,'feed_release',1.)) * delta[cols]
    if getattr(source,'feed_arc',None) is not None and rows[0] < grid.x_blend_rows:
        t = np.clip(rows / grid.x_blend_rows, 0., 1.).astype(np.float32)
        y += (16*(t*(1-t))**2)[:,None] * source.feed_arc[cols]
    x = source.x[cols]
    if y.min() >= h - 1 or not np.ptp(source.shifts):
        my = np.broadcast_to(np.float32(source.row0 + source.shifts[-1]) + x, y.shape).copy()
    elif y.max() <= 0:
        my = np.broadcast_to(np.float32(source.row0 + source.shifts[0]) + x, y.shape).copy()
    else:
        limited = np.clip(y, 0, h - 1)
        i = limited.astype(np.int32)
        lo = source.shifts[i]
        shifts = lo + np.subtract(limited, i, dtype=np.float32) * (source.shifts[np.minimum(i + 1, h - 1)] - lo)
        my = (source.row0 + shifts) + x
    if x_field is not None and rows[0] < grid.x_blend_rows:
        my += (1 - smoothstep(rows / grid.x_blend_rows))[:, None] * x_field[cols]
    evidence = getattr(source, 'edge_evidence', None)
    if evidence is not None:
        edges, shift = evidence
        target = edges + shift
        my += np.interp(x, [int(target[0]) - 96, *target, int(np.ceil(target[1])) + 96],
                        [0., *(source.edge_rigid - shift), 0.]).astype(np.float32)
    else:
        for first, last, field in getattr(source, 'cloth_edge_adjustments', ()):
            idx = np.flatnonzero((x >= first) & (x < last))
            if not len(idx):
                continue
            t = np.clip(rows / max(1, h - 1), 0., 1.).astype(np.float32)
            ramp = np.float32(.12)
            gain = np.clip(1 - (t - (ramp * ramp - np.maximum(0, ramp - t)**2) / (2 * ramp)
                                - np.maximum(0, t - (1 - ramp))**2 / (2 * ramp)) / (1 - ramp), 0, 1)
            my[:, idx] += gain[:, None] * field[x[idx].astype(int) - first]
    return cv2.remap(source.image, source.first_col - y, my, cv2.INTER_LINEAR, borderMode=cv2.BORDER_CONSTANT)


def conflicting_regions(a, b, contour=None):
    """Locate repeatable movement at the cut, from corners and edge normals."""
    # A corner observes both displacement components. A single straight contour
    # supplies its normal component only. Neighbouring samples must corroborate it.
    h, w = a.shape
    block = 24
    count = w // block
    if count < 3:
        return None
    region = slice(0, count * block)
    profiles = [im[:, region].reshape(h, count, block).mean(axis=2, dtype=np.float32) for im in (a, b)]
    slopes = [np.diff(cv2.GaussianBlur(p, (1, 5), 0), axis=0) for p in profiles]
    indices = [np.argmax(abs(g), axis=0) for g in slopes]
    ids = np.arange(count)
    signs = [g[idx, ids] for g, idx in zip(slopes, indices)]
    shift = (indices[1] - indices[0]) * 2
    positions = [PROBE_ROWS[idx] + 1 for idx in indices]
    crossed = ((np.minimum(*positions) <= 3) & (np.maximum(*positions) >= -3))
    normal = ((np.minimum(abs(signs[0]), abs(signs[1])) >= 7)
              & (signs[0] * signs[1] > 0) & (abs(shift) >= 4) & (abs(shift) <= 36))
    line = normal & crossed
    evidence = np.zeros(count, bool)
    adjacent = (line[:-2] & line[1:-1] & line[2:]
                & (np.maximum.reduce((shift[:-2], shift[1:-1], shift[2:]))
                   - np.minimum.reduce((shift[:-2], shift[1:-1], shift[2:])) <= 4))
    for sl in (slice(None, -2), slice(1, -1), slice(2, None)):
        evidence[sl] |= adjacent
    # A one-dimensional transition cannot establish motion along the edge.
    # Only use well-localised forward/reverse patch matches for a 2-D warp.
    centers = np.arange(32, w - 32, 46)
    matches = []
    import os as _os
    if _os.environ.get('BOX_SPEED_TIER', '').strip().lower() in ('tier2_cpu', 'tier3_gpu') and len(centers) >= 8:
        def _probe_one(xc):
            m = fast_displacement(a[5:59, xc - 32:xc + 32], b[5:59, xc - 32:xc + 32], 9, 12)
            return None if m is None else (xc, m[0] * PROBE_X_STEP, m[1] * 2)
        workers = min(8, lane_workers())
        for res in _lane_pool(workers).map(_probe_one, centers):
            if res is not None:
                matches.append(res)
    else:
        for x in centers:
            motion = fast_displacement(a[5:59, x - 32:x + 32], b[5:59, x - 32:x + 32], 9, 12)
            if motion is not None:
                matches.append((x, motion[0] * PROBE_X_STEP, motion[1] * 2))
    offset = None
    if matches:
        coordinates = np.asarray(matches)
        x = coordinates[:, 0]
        displacements = coordinates[:, 1:]
        residual = np.linalg.norm(displacements, axis=1)
        bad = x[residual > 2.5]
        if len(bad) >= 5 and np.median(residual) > .5:
            measured = displacements[residual > 2.5]
            center = np.median(measured, axis=0)
            if np.percentile(np.linalg.norm(measured - center, axis=1), 90) > 1.0:
                return dict(regions=[(0, (w - 1) * PROBE_X_STEP + 1)], offset=None,
                            observations=len(matches), disagreeing=len(bad))
            offset = tuple(center)
            evidence[np.minimum(count - 1, (bad // block).astype(int))] = True
            # Weak texture is not a second motion. When both ends of an
            # observed span agree and no point in it contradicts that motion,
            # carry the same rigid translation through its unmeasured middle.
            if contour is not None:
                edges, shift_xy = contour
                left, right = np.clip((edges + shift_xy) / PROBE_X_STEP, 0, w - 1)
                inside = (x >= left) & (x <= right)
                if (inside.sum() >= 5 and np.all(residual[inside] > 2.5)
                        and np.ptp(x[inside]) >= (right - left) / 2):
                    evidence[int(left // block):int(right // block) + 1] = True
    if not evidence.any():
        # A cropped support can carry a good fit at the cut while leaving the
        # advance across the overlap poorly constrained. Check the other end
        # of the real overlap when an affine extrapolation would exceed half
        # the span of its controls, with controls continuing out of view at
        # the opposite edge. Isolated matches cannot establish a support.
        if len(matches) >= 8:
            agreed = x[residual < 2.5]
            if len(agreed) >= 8:
                gaps = np.diff(agreed)
                runs = np.split(agreed, np.flatnonzero(gaps > 3 * 46) + 1)
                supports = [g for g in runs if len(g) >= 4]
                if supports:
                    l, r = supports[0][0], supports[-1][-1]
                    gaps = (l, w-1-r)
                    if (min(gaps) <= 32 + 46 and max(gaps) > (r-l)/2
                            and len(agreed) * 46 >= .8 * (r-l)):
                        return dict(regions=[(max(0, int(l-46)*PROBE_X_STEP),
                                              min(w*PROBE_X_STEP, int(r+46)*PROBE_X_STEP))],
                                    verify_span=True, observations=len(matches))
        return None
    if offset is None:
        # A transverse edge supplies a normal displacement. Its tangent
        # stays in the existing registered coordinate system.
        offset = (0., float(np.median(shift[evidence])))
        # The seam crossing is a seed, not the edge's endpoint. Continuing
        # the same measured edge on both views avoids switching exposures
        # halfway along it. Require equal polarity and motion to within two
        # probe-row intervals, and never bridge a gap in the observations.
        support = normal & (abs(shift - offset[1]) <= 4)
        connected = (support[:-1] & support[1:] & (signs[0][:-1] * signs[0][1:] > 0)
                     & (abs(np.diff(positions[0])) <= 4) & (abs(np.diff(positions[1])) <= 4))
        labels = np.r_[0, np.cumsum(~connected)]
        evidence |= np.isin(labels, labels[evidence])
        # The probe spans every other row. Restore the position inside that
        # interval by fitting the signed slope around its measured maximum.
        # A single edge still supplies no information parallel to the edge.
        valid = evidence & support
        for peak, grad in zip(indices, slopes):
            valid &= (peak > 0) & (peak < len(grad) - 1)
        if valid.sum() >= 3:
            def subrow(grad, peak):
                ix, col = peak[valid], ids[valid]
                before, top, after = (abs(grad[ix+k, col]) for k in (-1, 0, 1))
                d = .5 * (after-before) / np.maximum(2*top-before-after, 1.e-6)
                return PROBE_ROWS[ix] + np.clip(d, -.5, .5) * (PROBE_ROWS[1]-PROBE_ROWS[0])
            earlier, later = map(subrow, slopes, indices)
            offset = (0., float(np.median(later-earlier)))
    # Expand evidence just enough to include the supporting neighbourhood.
    expanded = cv2.dilate(evidence[None].astype(np.uint8), np.ones((1, 7), np.uint8))[0]
    ends = np.flatnonzero(np.diff(expanded.astype(bool), prepend=False, append=False))
    return dict(regions=[(int(l * block * PROBE_X_STEP), (w - 1) * PROBE_X_STEP + 1 if r == count else int(r * block * PROBE_X_STEP))
                         for l, r in zip(ends[::2], ends[1::2])],
                offset=offset, observations=len(matches), disagreeing=int(evidence.sum()))


def overlap_flow(previous, current):
    """Estimate a dense inverse map from ordinary corners and intensity gradients."""
    estimator = cv2.DISOpticalFlow_create(cv2.DISOPTICAL_FLOW_PRESET_MEDIUM)
    estimator.setFinestScale(0)
    estimator.setGradientDescentIterations(20)
    estimator.setVariationalRefinementIterations(4)
    previous, current = map(np.ascontiguousarray, (previous, current))
    coarse = estimator.calc(cv2.pyrDown(previous), cv2.pyrDown(current), None)
    flow = cv2.pyrUp(coarse, dstsize=(previous.shape[1], previous.shape[0])) * 2.
    y, x = np.indices(previous.shape, dtype=np.float32)
    sampled = cv2.remap(current, x + flow[:, :, 0], y + flow[:, :, 1],
                        cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
    # A last subpixel brightness-constancy update, allowing local exposure
    # differences. Flat neighbourhoods add no displacement.
    ref = previous.astype(np.float32)
    moved = sampled.astype(np.float32)
    err = ref - moved
    err = np.clip(err - cv2.GaussianBlur(err, (0, 0), 8), -24, 24)
    gx = cv2.Sobel(moved, -1, 1, 0, ksize=3, scale=.125)
    gy = cv2.Sobel(moved, -1, 0, 1, ksize=3, scale=.125)

    def avg(v):
        return cv2.GaussianBlur(v, (0, 0), 5)
    xx, xy, yy = avg(gx * gx) + 1., avg(gx * gy), avg(gy * gy) + 1.
    bx, by = avg(gx * err), avg(gy * err)
    det = xx * yy - xy * xy
    flow[:, :, 0] += np.clip((yy * bx - xy * by) / det, -1., 1.)
    flow[:, :, 1] += np.clip((xx * by - xy * bx) / det, -1., 1.)
    # Along a straight edge, a dense flow can slide along the edge with
    # almost no photometric cost. Bound it by neighbouring 2-D observations
    # whose forward and reverse tracks return to the same physical corner.
    corners = cv2.goodFeaturesToTrack(previous, maxCorners=450, qualityLevel=.01, minDistance=7, blockSize=5)
    if corners is None or len(corners) < 6:
        return flow
    lk = dict(winSize=(25, 25), maxLevel=3,
              criteria=(cv2.TERM_CRITERIA_COUNT | cv2.TERM_CRITERIA_EPS, 25, .01))
    matched, seen, error = cv2.calcOpticalFlowPyrLK(previous, current, corners, None, **lk)
    returned, seen_back, _ = cv2.calcOpticalFlowPyrLK(current, previous, matched, None, **lk)
    points = corners[:, 0, :]
    delta = matched[:, 0, :] - points
    keep = (seen[:, 0].astype(bool) & seen_back[:, 0].astype(bool) & (error[:, 0] < 22)
            & (np.linalg.norm(returned[:, 0, :] - points, axis=1) < .50)
            & (np.linalg.norm(delta, axis=1) < 38))
    if keep.sum() < 6:
        return flow
    h, w = previous.shape
    nx, ny = (w + 7) // 8, (h + 7) // 8
    gx, gy = np.meshgrid((np.arange(nx) + .5) * w / nx - .5, (np.arange(ny) + .5) * h / ny - .5)
    axis = np.array([85., 58.])
    q = np.column_stack((gx.ravel(), gy.ravel())) / axis
    xy = points[keep] / axis
    from scipy.spatial import cKDTree
    distance, idx = cKDTree(xy).query(q, k=min(10, len(xy)))
    values = delta[keep][idx]
    design = np.concatenate((np.ones_like(distance[:, :, None]), xy[idx] - q[:, None, :]), axis=2)
    weight = np.exp(-distance**2 * .6)

    def fit(weights):
        tr = (design * weights[:, :, None]).transpose(0, 2, 1)
        return np.linalg.solve(tr @ design + np.diag([1.e-7, .08, .12]), tr @ values)
    model = fit(weight)
    err = np.linalg.norm(design @ model - values, axis=2)
    model = fit(weight / np.maximum(1., err / .65)**2)
    supported = (1 - smoothstep((distance[:, 2] - .8) / 1.8))
    center = cv2.resize(model[:, 0, :].astype(np.float32).reshape(ny, nx, 2), (w, h))
    strength = cv2.resize(supported.reshape(ny, nx), (w, h))[:, :, None]
    # Keep the subpixel dense estimate close to the measured affine field.
    # Extrapolated or inconsistent landmarks have little influence.
    dev = flow - center
    radius = np.linalg.norm(dev, axis=2, keepdims=True)
    change = strength * smoothstep((radius - 1.25) / 1.5) * dev * (1. - .55 / np.maximum(.55, radius))
    alternative = flow - change

    def disagreement(candidate):
        q = cv2.remap(current, x + candidate[:, :, 0], y + candidate[:, :, 1], cv2.INTER_LINEAR,
                      borderMode=cv2.BORDER_REPLICATE).astype(np.float32)
        q -= cv2.GaussianBlur(q, (0, 0), 8)
        return avg(np.minimum((detail - q)**2, 1600))
    detail = ref - cv2.GaussianBlur(ref, (0, 0), 8)
    first, second = disagreement(flow), disagreement(alternative)
    # In an unobservable neighbourhood the corner field provides the tie
    # breaker. Where either map breaks a real edge, the photographs decide.
    preference = smoothstep((first - second + .28) / (.45 + .04 * first))
    return flow - preference[:, :, None] * change


def bounded_field(flow):
    """Bound local stretch in both axes on a shared grid, including tile joins."""
    h, w = flow.shape[:2]
    nx, ny = max(2, (w + 5) // 6), max(2, (h + 5) // 6)
    nodes = cv2.resize(flow, (nx, ny), interpolation=cv2.INTER_AREA)
    nodes = cv2.medianBlur(nodes, 3)
    np.clip(nodes, -38, 38, out=nodes)
    for axis, step in ((0, h / ny), (1, w / nx)):
        v = np.swapaxes(nodes, 0, axis)
        ramp = np.arange(len(v), dtype=np.float32)[:, None, None] * np.float32(.22 * step)

        def lower(z):
            forward = np.minimum.accumulate(z - ramp, axis=0) + ramp
            return (np.minimum.accumulate((forward + ramp)[::-1], axis=0)[::-1] - ramp)
        v[:] = (lower(v) - lower(-v)) * .5
    return cv2.resize(nodes, (w, h), interpolation=cv2.INTER_LINEAR)


def transfer_error(reference, registered):
    """Estimate disagreement before mixing two views, on independent patch centres."""
    h, w = reference.shape
    xs = np.arange(84, w - 80, 91)
    ys = np.arange(48, h - 34, 22)
    if len(xs) < 2 or len(ys) < 2:
        return np.zeros((h, w), np.float32)
    errors = np.zeros((len(ys), len(xs)), np.float32)
    for j, y in enumerate(ys):
        for i, x in enumerate(xs):
            roi = (slice(y - 30, y + 30), slice(x - 78, x + 78))
            motion = fast_displacement(reference[roi], registered[roi], 8, 7)
            if motion is not None:
                errors[j, i] = min(5., np.hypot(*motion))
    # Mixing uses a neighbourhood in both X and Y. Also avoid transferring
    # beside a badly aligned patch where the smaller window had no texture.
    errors = cv2.dilate(errors, np.ones((3, 3), np.uint8))
    yy, xx = np.indices((h, w), np.float32)
    return cv2.remap(errors, (xx - float(xs[0])) / 91., (yy - float(ys[0])) / 22.,
                     cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)


def residual_grid(reference, registered, polish=False):
    """Fit small remaining translations measured on the *warped* common area."""
    h, w = reference.shape
    rx, ry = (96, 37) if polish else (79, 32)
    xs = np.arange(rx + 5, w - rx - 2, 53 if polish else 58)
    ys = np.arange(ry + 5, h - ry - 4, 17 if polish else 18)
    if len(xs) < 2 or len(ys) < 3:
        return None

    def sample_row(y):
        points = []
        for x in xs:
            roi = (slice(y - ry, y + ry), slice(x - rx, x + rx))
            d = fast_displacement(reference[roi], registered[roi], 18 if polish else 6, 12 if polish else 6)
            if d is not None and np.hypot(*d) <= 3:
                points.append((x, y, *d))
        return points
    results = _lane_pool(min(4, lane_workers())).map(sample_row, ys)
    points = np.asarray([p for row in results for p in row])
    if len(points) < 8:
        return None
    ny, nx = (h + 7) // 8, (w + 11) // 12
    qx, qy = np.meshgrid((np.arange(nx) + .5) * w / nx - .5, (np.arange(ny) + .5) * h / ny - .5)
    q = np.column_stack((qx.ravel(), qy.ravel()))
    axis = np.array([58., 22.])
    from scipy.spatial import cKDTree
    d, idx = cKDTree(points[:, :2] / axis).query(q / axis, k=5)
    weight = np.exp(-1.7 * d**2)
    values = points[idx, 2:]
    # Reject the unobservable component when neighbouring matches disagree.
    dev = np.linalg.norm(values - values[:, :1], axis=2)
    weight /= np.maximum(1., dev / .38)**2
    mean = (weight[:, :, None] * values).sum(axis=1) / np.maximum(.35, weight.sum(axis=1))[:, None]
    return cv2.resize(mean.astype(np.float32).reshape(ny, nx, 2), (w, h))


def coarse_residual(reference, current):
    """Interpolate small, well-supported residuals on a regular overlap grid."""
    h, w = reference.shape
    nx = max(2, w // 68)
    xs = np.rint((np.arange(nx) + .5) * w / nx).astype(int)
    ys = np.arange(35, h-32, 22)
    values = np.zeros((len(ys), nx, 2), np.float32)
    supported = np.zeros((len(ys), nx), np.float32)

    def measure_row(j):
        y = ys[j]
        for i, x in enumerate(xs):
            lo, hi = max(0, x - 78), min(w, x + 78)
            roi = (slice(y - 32, y + 32), slice(lo, hi))
            d = fast_displacement(reference[roi], current[roi], 6, 6)
            if d is not None and np.hypot(*d) < 3:
                values[j, i] = d
                supported[j, i] = 1.
    list(_lane_pool(min(4, lane_workers())).map(measure_row, range(len(ys))))
    obs = values[supported.astype(bool)]
    if len(obs) < 10 or np.percentile(np.linalg.norm(obs, axis=1), 90) < .5:
        return None
    weights = cv2.GaussianBlur(supported, (5, 3), .53, borderType=cv2.BORDER_REPLICATE)
    nodes = cv2.GaussianBlur(values, (5, 3), .53, borderType=cv2.BORDER_REPLICATE)
    nodes /= np.maximum(.4, weights)[:, :, None]
    # Preserve the measured Y positions when expanding the sparse rows.
    py = np.interp(np.arange(h), ys, np.arange(len(ys))).astype(np.float32)
    columns = np.broadcast_to(np.arange(nx, dtype=np.float32), (h, nx))
    strips = cv2.remap(nodes, columns, np.broadcast_to(py[:, None], columns.shape),
                       cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
    return cv2.resize(strips, (w, h)), len(obs)




def _release(fraction):
    """Return to the machine grid at a bounded rate with zero slope at both ends."""
    p = np.clip(fraction, 0., 1.)
    r = np.float32(.12)
    early = (r*r - np.maximum(0, r-p)**2) / (2*r)
    late = np.maximum(0, p-(1-r))**2 / (2*r)
    return np.clip(1 - (p-early-late) / (1-r), 0., 1.)


def _seed_strip(a,b):
    h,w=a.shape
    xs=np.arange(48,w-48,17)
    def region(batch):
        res=[]
        for x in batch:
            sl=np.s_[h//2-36:h//2+36,x-48:x+48]
            d=fast_displacement(a[sl],b[sl],13,12)
            if d is not None:res.append((x,*d))
        return res
    points=[v for batch in _lane_pool(min(4,lane_workers())).map(region,np.array_split(xs,8)) for v in batch]
    if not points:return [np.zeros(w,'f') for k in range(2)]
    pos,u,v=np.array(points).T
    # Restrict extrapolation
    x=np.arange(w)
    left=np.searchsorted(pos,x).clip(0,len(pos)-1)
    support=np.minimum(abs(pos[left]-x),abs(pos[np.maximum(0,left-1)]-x))
    fade=1-smoothstep((support-48)/96)
    return [np.interp(x,pos,t).astype('f')*fade+np.float32(np.median(t))*(1.-fade) for t in (u,v)]
def _measure_strip(a, b):
    # The initial correspondence is estimated once over the full strip.
    # Each iteration uses two horizontal averages of gradients and one
    # average of brightness residuals. Keep both iterations inside a halo.
    # The source map uses global coordinates, including at tile edges.
    u = v = None
    for k, (old, new) in ((1, (cv2.pyrDown(a), cv2.pyrDown(b))), (0, (a, b))):
        h, w = old.shape
        span = 13 if k else 16
        if u is None:
            u, v = _seed_strip(old, new)
        else:
            u, v = [cv2.resize(t[None], (w, 1))[0] * 2 for t in (u, v)]
        lo = 40 >> k
        hi = h - lo
        x = np.arange(w, dtype=np.float32)
        y = np.arange(lo, hi, dtype=np.float32)[:, None]
        old, new = [cv2.GaussianBlur(im, (0, 0), 1.1) for im in (old, new)]
        def refine(bounds):
            first, last = bounds
            halo = 6 * span + 2
            left = max(0, first - halo)
            right = min(w, last + halo)
            src = old[:, left:right]
            ux = u[left:right].copy()
            vy = v[left:right].copy()
            xx = x[left:right]
            def spread(z):
                return cv2.boxFilter(z, -1, (2*span+1, 1), borderType=cv2.BORDER_REPLICATE)
            def energy(a, b):
                z = np.einsum("ij,ij->j", a, b)[None, :] * np.float32(1. / len(a))
                return spread(spread(z)).ravel()
            gx = cv2.Sobel(src, cv2.CV_32F, 1, 0, scale=.125)[lo:hi]
            gy = cv2.Sobel(src, cv2.CV_32F, 0, 1, scale=.125)[lo:hi]
            p, q, r = energy(gx, gx), energy(gx, gy), energy(gy, gy)
            reg = .19 + .0005 * (p + r)
            p += reg
            r += reg
            det = p*r - q*q
            for _ in range(2):
                mx = np.broadcast_to(xx + ux, (len(y), len(xx)))
                moved = cv2.remap(new, mx, y + vy, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
                error = cv2.subtract(src[lo:hi], moved, dtype=cv2.CV_32F)
                error -= cv2.boxFilter(error, -1, (2*span+1, 38 >> k))
                np.clip(error, -48, 48, out=error)
                bx, by = energy(gx, error), energy(gy, error)
                ux += np.clip((r*bx-q*by)/det, -1., 1.)
                vy += np.clip((p*by-q*bx)/det, -1., 1.)
            center = slice(first-left,last-left)
            return ux[center], vy[center]
        workers = min(lane_workers(), 6, max(1, w // 1024))
        edges = np.linspace(0, w, workers+1, dtype=int)
        chunks = list(_lane_pool(workers).map(refine, zip(edges,edges[1:])))
        u, v = [np.concatenate(components) for components in zip(*chunks)]
    return _limit(u, .085), _limit(v, .035)


def _residual_strip(a, b, dx, dy, route):
    """Use wider patches to verify feed motion where local two-axis support is absent."""
    w = a.shape[1]
    x = np.arange(w, dtype=np.float32)
    yy = np.arange(route+8, route+88, dtype=np.float32)[:, None]
    old = a[route+8:route+88]
    new = cv2.remap(b, x+np.broadcast_to(dx, old.shape), yy+dy, cv2.INTER_LINEAR,
                    borderMode=cv2.BORDER_REPLICATE)
    workers = min(lane_workers(), 6)
    def measure(sites, radius):
        def samples(batch):
            points = []
            for xx in batch:
                sl = np.s_[:, xx-radius:xx+radius]
                q = fast_displacement(old[sl], new[sl], 6, 6)
                if q is not None and np.hypot(*q) < 2.5:
                    points.append((xx, *q))
            return points
        groups = _lane_pool(workers).map(samples, np.array_split(sites, workers*3))
        return [p for group in groups for p in group]

    def distance(pos):
        left = np.searchsorted(pos, x).clip(0, len(pos)-1)
        return np.minimum(abs(pos[left]-x), abs(pos[np.maximum(0, left-1)]-x))

    sites = np.arange(65, w-64, 28)
    points = measure(sites, 60)
    if not points:
        return [np.zeros(w, np.float32) for _ in range(2)]
    pos, u, v = np.asarray(points).T
    support = distance(pos)
    fade = 1-smoothstep((support-80)/120)
    du = _limit(np.interp(x, pos, u).astype(np.float32)*fade, .025)
    # Longer windows can see across a weak strip, but cannot establish
    # that it shares the lateral displacement of the neighboring edge.
    radius = 108
    weak = sites[(sites >= radius) & (sites+radius <= w) & (support[sites] >= 80)]
    if len(weak):
        extra = measure(weak, radius)
        if extra:
            pos, _, v = np.asarray(sorted(points+extra)).T
            support = distance(pos)
            fade = 1-smoothstep((support-80)/120)
    dv = _limit(np.interp(x, pos, v).astype(np.float32)*fade, .025)
    return du, dv


def transfer(a,b,band,spans):
    """Follow two measured profiles across the real overlap, then return to the Step grid."""
    overlap=len(a)-CONTEXT
    if overlap<96:
        return None
    route=min(overlap-96,overlap//2)
    if route<96 or len(spans)!=1 or spans[0][0]!=0 or spans[0][1]<a.shape[1]-PROBE_X_STEP:
        return _full_transfer(a,b,band,spans)
    return _cross_strip(a[CONTEXT:],band,route)


def _cross_strip(previous,band,route):
    """Sample the second exposure once. Only the observed overlap can precede the transition."""
    w=band.shape[1]
    half=56
    sl=slice(route-96,route+96)
    dx,dy=_measure_strip(previous[sl],band[sl])
    du,dv=_residual_strip(previous,band,dx,dy,route)
    # Bound both endpoint profiles, including the residual at full weight.
    end_x = _limit(dx + du, .07)
    dx = _limit(dx, .07)
    du = end_x - dx
    start=route-half
    stop=route+half
    depth=max(min(len(band)-80,stop+320),len(band)-CONTEXT)
    x=np.arange(w,dtype='f')
    y=np.arange(start,depth,dtype='f')
    release=_release((y-stop-60)/max(1,depth-61-stop))
    weight=release*np.clip((y-route+16)/64.,0,1)
    # Build the inverse map in cache-sized row batches. All workers read
    # the original band; publish the result only after every read is done.
    patch=np.empty((len(y),w),np.uint8)
    def remap_rows(first):
        sl=slice(first,first+24)
        mx=x+release[sl,None]*dx+weight[sl,None]*du
        my=y[sl,None]+release[sl,None]*dy+weight[sl,None]*dv
        cv2.remap(band,mx,my,cv2.INTER_LINEAR,dst=patch[sl],borderMode=cv2.BORDER_REPLICATE)
        if first<2*half:
            last=min(first+24,2*half)
            original=previous[start+first:start+last]
            alpha=smoothstep((y[first:last]-start)/(2*half-1))[:,None]
            patch[first:last]=np.rint(original*(1-alpha)+patch[first:last]*alpha).astype(np.uint8)
    workers=min(4,lane_workers())
    list(_lane_pool(workers).map(remap_rows,range(0,len(y),24)))
    band[:start]=previous[:start]
    band[start:depth]=patch
    return dict(regions=[(0,w)],blend_half_rows=half,
                handoff_samples=[[0,route],[w-1,route]],strip_profile=True)


def _full_transfer(previous, current, band, spans):
    """Change source view inside the overlap and return smoothly to the machine grid."""
    h, w = previous.shape
    overlap = h - CONTEXT
    depth = min(len(band) - 24, overlap + 150)
    if depth <= overlap or overlap < 90:
        return None
    y = np.arange(depth, dtype=np.float32)
    release = 1 - smoothstep((y - overlap) / (depth - 1 - overlap))
    handoff = np.full(w, overlap * .45, np.float32)
    work = []
    # Tile with a real surrounding halo; overlapping estimates are blended in X.
    for begin, end in spans:
        begin, end = max(0, begin - 128), min(w, end + 128)
        if work and begin <= work[-1][1]:
            work[-1] = (work[-1][0], max(end, work[-1][1]))
        else:
            work.append((begin, end))
    for begin, end in work:
        left, right = max(0, begin - 96), min(w, end + 96)
        ref = previous[:, left:right]
        alt = current[:h, left:right]
        flow = np.zeros((overlap, right - left, 2), np.float32)

        def compute_tile(first):
            last = min(first + 640, right - left)
            l, r = max(0, first - 112), min(last + 112, right - left)
            if r - l < 32:
                return
            obs = overlap_flow(ref[:, l:r], alt[:, l:r])
            flow[:, first:last] = obs[CONTEXT:, first - l:last - l]
        tiles = range(0, right - left, 640)
        workers = min(4, lane_workers(), len(tiles))
        if workers > 1:
            list(_lane_pool(workers).map(compute_tile, tiles))
        else:
            for first in tiles:
                compute_tile(first)
        flow = bounded_field(flow)
        # Limit extrapolation to the last well-supported rows of this overlap.
        tail = np.median(flow[-30:-12:3], axis=0).astype(np.float32)
        flow[-18:] += smoothstep(np.arange(18) / 17)[:, None, None] * (tail - flow[-18:])
        dx, dy = [np.concatenate((flow[:, :, k], np.broadcast_to(tail[:, k], (depth - overlap, len(tail)))))
                  * release[:, None] for k in (0, 1)]
        x = np.arange(right - left, dtype=np.float32)
        registered = cv2.remap(current[:, left:right], x[None, :] + dx, CONTEXT + y[:, None] + dy,
                               cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
        # Route the transfer through rows where the two views already agree.
        a = ref[CONTEXT:]
        for polish in (False, True):
            residual = residual_grid(a, registered[:overlap], polish)
            if residual is None:
                break
            weight = (smoothstep((y[:overlap] - 26) / 32) * smoothstep((overlap - 12 - y[:overlap]) / 45))[:, None]
            dx[:overlap] += weight * residual[:, :, 0]
            dy[:overlap] += weight * residual[:, :, 1]
            registered[:overlap] = cv2.remap(current[:, left:right], x[None, :] + dx[:overlap],
                                             CONTEXT + y[:overlap, None] + dy[:overlap], cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
        b = registered[:overlap]
        a_low, b_low = [cv2.GaussianBlur(im, (0, 0), 1.2).astype(np.float32) for im in (a, b)]
        # Cutting across a feature is more sensitive to subpixel residuals
        # than handing over in an adjacent uniform area. Penalise both the
        # observed disagreement and such high-gradient crossings.
        difference = a_low - b_low
        cost = np.minimum(abs(difference - cv2.GaussianBlur(difference, (0, 0), 6)), 36)
        detail = cv2.magnitude(cv2.Sobel(a_low, -1, 1, 0, scale=.125), cv2.Sobel(a_low, -1, 0, 1, scale=.125))
        cost += .45 * np.minimum(detail, 32)
        cost = cv2.boxFilter(cost, -1, (111, 55))
        cost += 6. * transfer_error(a, b)
        half_blend = min(38, overlap // 9)
        # Reserve a real, independently measurable overlap after the blend.
        witness = min(72, overlap // 5)
        candidates = np.arange(round(overlap * .40), overlap - half_blend - witness, 4)
        # A minimum-cost continuous path avoids the averaging of two good
        # but distant rows into a bad row midway between them.
        stations = np.arange(0, cost.shape[1], 24)
        scores = cost[np.ix_(candidates, stations)].astype(np.float32)
        states = len(candidates)
        back = np.zeros(scores.shape, dtype=np.int16)
        distance = abs(np.arange(states)[:, None] - np.arange(states)[None, :])
        penalty = np.where(distance <= 2, .05 * distance, np.inf)
        for j in range(1, len(stations)):
            opts = scores[:, j - 1, None] + penalty
            back[:, j] = opts.argmin(axis=0)
            scores[:, j] += opts.min(axis=0)
        best = np.empty(len(stations), np.int16)
        best[-1] = scores[:, -1].argmin()
        for j in range(len(stations) - 1, 0, -1):
            best[j - 1] = back[best[j], j]
        route = np.interp(np.arange(cost.shape[1]), stations, candidates[best]).astype(np.float32)
        handoff[left:right] = route
        blend = smoothstep((y[:overlap, None] - route + half_blend) / (2 * half_blend))
        registered[:overlap] = np.rint(a + blend * (b.astype(np.float32) - a)).astype(np.uint8)
        x = np.arange(begin, end)
        across = np.ones(len(x), np.float32)
        if begin > 0:
            across *= smoothstep((x - begin) / 120)
        if end < w:
            across *= smoothstep((end - 1 - x) / 120)
        old = band[:depth, begin:end]
        patch = registered[:, begin - left:end - left].astype(np.float32)
        old[:] = np.rint(old + across * (patch - old)).astype(np.uint8)
    cols = np.r_[np.arange(0, w - 1, 24), w - 1]
    return dict(regions=work, blend_half_rows=half_blend,
                handoff_samples=np.column_stack((cols, handoff[cols])).round(2).tolist())


class OverlapHandoff:
    def __init__(self):
        self.previous = None

    @staticmethod
    def _sample(grid, source, delta, phase_origin, scale, rows):
        phase = (phase_origin + rows * scale).astype(np.float32)
        extremes = np.array([delta.min(), delta.max()])
        actual = source.first_col - (phase[:, None] * len(source.shifts) - .5 + (1 - phase[:, None]*getattr(source,'feed_release',1.)) * extremes)
        if actual.min() < 0 or actual.max() >= source.image.shape[1] - 1:
            return None
        return grid.sample_output(source, phase, rows, delta)

    @staticmethod
    def _covered(source, delta, origin, scale, first, last):
        phase = (origin + np.array([first, last]) * scale)[:, None]
        y = phase * len(source.shifts) - .5 + (1 - phase*getattr(source,'feed_release',1.)) * np.array([delta.min(), delta.max()])
        return y.max() <= source.first_col and source.first_col - y.min() < source.image.shape[1] - 1

    @staticmethod
    def _translation(grid, previous, band, plan):
        _, src, delta, origin, scale, h, field, _ = previous
        dx, dy = np.asarray(plan['offset'], dtype=np.float32)
        start = int(np.ceil(max(abs(dx), abs(dy)))) + 18
        stop = start + 36
        # A short recovery can compress an entire observed displacement into
        # a few lines. Use the full interval up to the next overlap; no part
        # of the next observation or the machine step may be displaced.
        depth = len(band) - CONTEXT
        if depth <= stop or not OverlapHandoff._covered(src, delta, origin, scale, h, h + stop - 1):
            return None
        rows = np.arange(depth, dtype=np.float32)
        # Constant rate with a quadratic transition at each end, just as in
        # the edge registration. This bounds the peak scale change while
        # avoiding an abrupt switch at the two fixed endpoints.
        gain = _release((rows - stop) / max(1, depth - stop - 1))
        alpha = smoothstep((rows[:stop] - start) / (stop - 1 - start))[:, None]
        fade = max(64, int(np.ceil(4 * abs(dx))))
        regions = []
        for first, last in plan['regions']:
            left = max(0, first - fade)
            right = min(band.shape[1], last + fade)
            if regions and left <= regions[-1][1] + abs(dx):
                regions[-1] = (regions[-1][0], right)
            else:
                regions.append((left, right))
        for left, right in regions:
            x = np.arange(left, right, dtype=np.float32)
            old = read_region(grid, src, delta, origin, scale, h + rows[:stop], slice(left, right), field)
            # The first rows come entirely from the preceding exposure, which
            # was observed beyond the cut. The current exposure is sampled
            # only after both views include the landmark.
            mx = np.ascontiguousarray(x[None, :] + (gain * dx)[:, None], dtype=np.float32)
            my = np.broadcast_to(np.asarray(rows + gain * dy, dtype=np.float32)[:, None], mx.shape)
            new = cv2.remap(band, mx, my, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
            new[:stop] = np.rint(old + alpha * (new[:stop].astype(np.float32) - old)).astype(np.uint8)
            weight = np.ones(len(x), np.float32)
            if left:
                weight *= smoothstep((x - left) / fade)
            if right < band.shape[1]:
                weight *= smoothstep((right - 1 - x) / fade)
            patch = band[:depth, left:right]
            patch[:] = np.rint(patch + weight * (new.astype(np.float32) - patch)).astype(np.uint8)
        return dict(**plan, transfer_rows=[start, stop], release_end=depth)

    def apply(self, grid, source, band, delta, origin, scale, *, lateral_verified=False):
        prior, self.previous = self.previous, None
        if len(band) < 2 * CONTEXT:
            return None
        neg = PROBE_ROWS[PROBE_ROWS < 0]
        pos = PROBE_ROWS[PROBE_ROWS >= 0]
        cols = slice(None, None, PROBE_X_STEP)
        preview = np.vstack((band[len(band) + neg, cols], read_region(grid, source, delta, origin, scale,
                                                                      len(band) + pos, cols, grid.last_x_field)))
        # Keep a view of the emitted tail. The render call owns this band and
        # the camera queues it directly; no output is changed after publication.
        self.previous = (preview, source, delta, origin, scale, len(band), grid.last_x_field, band[-CONTEXT:])
        if prior is None:
            return None
        early, old_source, old_delta, old_origin, old_scale, old_h, old_x, tail = prior
        probe = np.vstack((read_region(grid, source, delta, origin, scale,
                          neg, cols, grid.last_x_field), band[pos, cols]))
        contour = getattr(source, 'edge_evidence', None)
        if contour is None:
            contour = getattr(old_source, 'edge_evidence', None)
        plan = conflicting_regions(early, probe, contour)
        if not plan or plan.get('verify_span'):
            info=None
            if plan:
                if not lateral_verified:
                    info=self._partial_support(grid, prior, band, plan)
            elif not lateral_verified and not grid.profile_support and grid.x_stations >= 3:
                from drivers.camera.ObservedTransfer import refine_stations
                info=refine_stations(grid, prior, band)
            # Keep a feature cut by the boundary on one observation. Do not
            # change its geometry. A previous solution owns its whole interval.
            from drivers.camera.FeatureTransfer import find_routes, use_routes, reserve
            occupied=info['regions'] if info else []
            routes=[r for r in find_routes(early, probe, PROBE_X_STEP, PROBE_ROWS)
                    if not any(l<r[1] and h>r[0] for l,h in occupied)]
            routes=reserve(routes,band.shape[1],occupied,20*PROBE_X_STEP)
            if routes and self._covered(old_source,old_delta,old_origin,old_scale,
                                        old_h,old_h+max(cut for _,_,cut in routes)+29):
                def read(n,left,right):
                    return read_region(grid,old_source,old_delta,old_origin,old_scale,
                                       old_h+np.arange(n),slice(left,right),old_x)
                moved=use_routes(routes,read,band)
                if moved:
                    if info is None:
                        info=dict(regions=[],observations=0)
                    info['feature_transfers']=moved
            return info
        if plan['offset'] is not None:
            return self._translation(grid, prior, band, plan)
        # Both exposures must physically cover the requested coordinates.
        upper = min(FORWARD, len(band) - 64)
        while upper >= 96 and not self._covered(old_source, old_delta, old_origin, old_scale, old_h, old_h + upper - 1):
            upper -= 16
        if upper < 96:
            return None
        # The two-profile fit reads only the forward intersection. Do not
        # generate the old dense solver's context and second full band.
        route=min(upper-96,upper//2)
        spans=plan['regions']
        if (route>=96 and len(spans)==1 and spans[0][0]==0
                and spans[0][1]>=band.shape[1]-PROBE_X_STEP):
            ref=copy(grid)
            ref.last_x_field=old_x
            rows=np.arange(route+96)
            old=self._sample(ref,old_source,old_delta,old_origin,old_scale,old_h+rows)
            if old is None:
                return None
            info=_cross_strip(old,band,route)
            info.update(observations=plan['observations'],disagreeing=plan['disagreeing'])
            return info
        rows = np.arange(-CONTEXT, upper)
        ref = copy(grid)
        ref.last_x_field = old_x
        old = self._sample(ref, old_source, old_delta, old_origin, old_scale, old_h + rows)
        if old is None:
            return None
        new = self._sample(grid, source, delta, origin, scale, rows[:CONTEXT])
        if new is None:
            return None
        old[:CONTEXT] = tail
        info = transfer(old, np.concatenate((new, band)), band, plan['regions'])
        if info:
            info.update(observations=plan['observations'], disagreeing=plan['disagreeing'])
        return info

    @staticmethod
    def _partial_support(grid, prior, band, plan):
        """Verify two-dimensional registration throughout a partially bracketed crop."""
        _, src, delta, origin, scale, h, field, _ = prior
        overlap = 216
        if len(band) < 2*overlap or not OverlapHandoff._covered(src, delta, origin, scale, h, h+overlap-1):
            return None
        first, last = plan['regions'][0]
        first = max(0, first-160)
        last = min(band.shape[1], last+160)
        depth = overlap+80
        rows = np.arange(overlap, dtype=np.float32)
        if (GridSampler.available(src) and getattr(src, 'edge_evidence', None) is None
                and not getattr(src, 'cloth_edge_adjustments', ()) and h >= grid.x_blend_rows):
            # Original column coordinates matter to float32 interpolation at
            # the right crop. Only write the real overlap needed in this view.
            phase = (origin + (h + rows) * scale).astype(np.float32)
            buf = np.empty((overlap, len(src.x)), np.uint8)
            GridSampler.sample_rows(src, phase * len(src.shifts) - .5, 1 - phase*getattr(src,'feed_release',1.), delta,
                                    output=buf, first=first, last=last)
            ref = buf[:, first:last]
        else:
            ref = read_region(grid, src, delta, origin, scale, h+rows, slice(first, last), field)
        img = band[:depth, first:last]
        measured = coarse_residual(ref, img[:overlap])
        if measured is None:
            return None
        residual, observations = measured
        # Linear interpolation of observed residuals, followed by a smooth
        # release. The boundary rows and the machine interval stay fixed.
        y = np.arange(depth, dtype=np.float32)
        xx = np.arange(last-first, dtype=np.float32)
        weight = 1-smoothstep((y-overlap+1)/(depth-overlap))
        mx, my = (np.empty((depth, len(xx)), dtype=np.float32) for _ in range(2))
        np.add(xx, residual[:, :, 0], out=mx[:overlap])
        np.add(y[:overlap, None], residual[:, :, 1], out=my[:overlap])
        mx[overlap:] = xx + weight[overlap:, None] * residual[-1, :, 0]
        my[overlap:] = y[overlap:, None] + weight[overlap:, None] * residual[-1, :, 1]
        aligned = cv2.remap(img, mx, my, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
        half = 26
        route = 88
        band_mix = slice(route-half,route+half)
        blend = smoothstep((rows[band_mix]-route+half)/(2*half))[:, None]
        aligned[:route-half] = ref[:route-half]
        base = ref[band_mix]
        aligned[band_mix] = np.rint(base+blend*(aligned[band_mix].astype(np.float32)-base)).astype(np.uint8)
        # Outside the two ramps, a unit blend between bytes is an exact copy.
        pad = 148
        left = pad if first else 0
        right = len(xx) - pad if last < band.shape[1] else len(xx)
        img[:, left:right] = aligned[:, left:right]
        for sl, distance in ((slice(0,left),xx[:left]), (slice(right,None),len(xx)-1-xx[right:])):
            if distance.size:
                original = img[:, sl]
                mix = smoothstep(distance / pad)
                original[:] = np.rint(original + mix * (aligned[:, sl].astype(np.float32) - original)).astype(np.uint8)
        return dict(regions=[[first, last]], handoff_samples=[[first, route], [last-1, route]],
                    blend_half_rows=half, observations=observations, partial_support=True)
