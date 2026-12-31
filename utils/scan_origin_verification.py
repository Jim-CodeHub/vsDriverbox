"""Estimate a large scan-axis displacement from several independent cloth patches."""

import os

import cv2
import numpy as np

from drivers.camera.ExactAxisWarp import _lane_pool, lane_workers


SCAN_SEARCH = 48
FEED_SEARCH = 16
MIN_SCAN_JUMP = 12.0


def _peak(template, search):
    corr = cv2.matchTemplate(search, template, cv2.TM_CCOEFF_NORMED)
    _, score, _, (x, y) = cv2.minMaxLoc(corr)
    if score < .72 or not (0 < x < corr.shape[1]-1 and 0 < y < corr.shape[0]-1):
        return None

    def subpixel(v):
        left, center, right = map(float, v)
        curvature = left-2*center+right
        return .5*(left-right)/curvature if curvature < 0 else 0.0

    point = np.array([x+subpixel(corr[y,x-1:x+2]), y+subpixel(corr[y-1:y+2,x])])
    corr[max(0,y-4):y+5,max(0,x-3):x+4] = -2
    if score-float(corr.max()) < .025:
        return None
    return point


def match_scan_window(previous, current, scan_search=SCAN_SEARCH, feed_search=FEED_SEARCH):
    if (previous.shape[0] <= 2 * scan_search + 16
            or previous.shape[1] <= 2 * feed_search + 16
            or current.shape != previous.shape):
        return None
    a = cv2.GaussianBlur(previous,(5,5),1.1)
    template = a[scan_search:-scan_search,feed_search:-feed_search]
    if cv2.meanStdDev(template)[1].item() < 3:
        return None
    b = cv2.GaussianBlur(current,(5,5),1.1)
    match = _peak(template,b)
    if match is None:
        return None
    x,y = np.rint(match).astype(int)
    reverse = _peak(b[y:y+template.shape[0],x:x+template.shape[1]],a)
    if reverse is None or np.linalg.norm(reverse+match-[x+feed_search,y+scan_search])>.8:
        return None
    return match-[feed_search,scan_search]


def estimate_scan_origin(windows, frac_gap, scan_span, minimum=4):
    """Return a rigid X observation only with repeated horizontal and feed agreement."""
    def observe(item):
        station, previous, current = item
        v = match_scan_window(previous,current)
        return None if v is None else [station,float(v[0]),float(v[1]+frac_gap)]

    workers = 1 if os.environ.get('BOX_SCAN_ORIGIN_WORKERS')=='1' else lane_workers()
    observations = _lane_pool(workers).map(observe,windows) if workers>1 else map(observe,windows)
    matches = [v for v in observations if v is not None]
    if len(matches)<minimum:
        return None
    values = np.array(matches)
    center = np.median(values[:,1:],axis=0)
    good = values[(np.abs(values[:,1]-center[0])<=2.5)&(np.abs(values[:,2]-center[1])<=3.5)]
    if len(good)<minimum or np.ptp(good[:,0]) < .22*scan_span:
        return None
    inferred = float(np.median(good[:,2]))
    if not MIN_SCAN_JUMP <= abs(inferred) < SCAN_SEARCH-3:
        return None
    return dict(shift_px=-inferred, feed_residual_px=float(np.median(good[:,1])),
                matches=good.tolist(), total_matches=len(matches))


def estimate_narrow_scan_origin(previous_ov, current_ov, oy, frac_gap, minimum=3):
    """Adaptive fallback scan-origin recovery for any cloth width (8 mm ~ 1800 mm) and shifts up to +/-76 px.

    Handles:
      1) Ultra-narrow to medium textured strips (8 mm ~ 650 mm, single or up to 2 parallel strips)
         by splitting the feed-axis overlap into independent non-overlapping windows.
      2) Wide textured fabrics (>= 35% of overlap) whose shift exceeded the standard +/-45 px range
         by probing 6x2 wide-search windows (+/-80 px scan, +/-24 px feed).
    Plain strips without 2-D interior texture fail the strict round-trip uniqueness gate
    and continue through StripEdgeRegistration unchanged.
    """
    oh, ow = previous_ov.shape[:2]
    if ow < 560 or oh < 600 or current_ov.shape[:2] != (oh, ow):
        return None
    scan_s = 80
    feed_s = 24
    stripe = 32
    n_stripes = oh // stripe
    if n_stripes < 10:
        return None
    step_x = max(1, ow // 48)
    std_a = np.zeros(n_stripes, dtype=np.float32)
    std_b = np.zeros(n_stripes, dtype=np.float32)
    for s in range(n_stripes):
        sl = slice(s * stripe, (s + 1) * stripe, 4)
        std_a[s] = float(previous_ov[sl, ::step_x].std())
        std_b[s] = float(current_ov[sl, ::step_x].std())
    act_a = std_a >= 12.0
    act_b = std_b >= 12.0
    # Allow +/-3 stripes (+/-96 px) tolerance between views to cover up to +/-76 px scan jumps.
    act_b_dil = act_b.copy()
    for shift in range(1, 4):
        act_b_dil[shift:] |= act_b[:-shift]
        act_b_dil[:-shift] |= act_b[shift:]
    active = act_a & act_b_dil
    idx = np.flatnonzero(active)
    if len(idx) < 3:
        return None
    splits = np.flatnonzero(np.diff(idx) > 3) + 1
    all_runs = [r for r in np.split(idx, splits) if len(r) >= 3]
    if not all_runs:
        return None
    ranked = sorted(all_runs, key=lambda r: float(std_a[r].sum()), reverse=True)
    primary = ranked[0]
    primary_h = int(primary[-1] - primary[0] + 1) * stripe
    windows = []
    if primary_h < int(0.35 * oh):
        # Compact narrow / medium strip(s): up to top 2 parallel textured strips, split along feed axis.
        selected = [r for r in ranked[:2] if int(r[-1] - r[0] + 1) * stripe < int(0.35 * oh)]
        req_min = minimum
        for run_idx, run in enumerate(selected):
            y0 = int(run[0]) * stripe
            y1 = min(oh, int(run[-1] + 1) * stripe)
            band_h = y1 - y0
            center = (y0 + y1) // 2
            win_h = min(560, max(2 * scan_s + 96, band_h + 2 * scan_s + 32))
            if win_h > oh:
                win_h = oh
            wy0 = max(0, min(oh - win_h, center - win_h // 2))
            wy1 = wy0 + win_h
            if wy1 - wy0 < 2 * scan_s + 64:
                continue
            n_feed = 4 if run_idx == 0 else 2
            win_w = min(240, max(2 * feed_s + 64, ow // n_feed - 8))
            if win_w < 2 * feed_s + 48 or win_w >= ow:
                continue
            centers_x = np.linspace(win_w // 2 + 4, ow - win_w // 2 - 4, n_feed, dtype=int)
            for cx in centers_x:
                x0 = int(cx) - win_w // 2
                x1 = x0 + win_w
                windows.append((int(oy + center), previous_ov[wy0:wy1, x0:x1], current_ov[wy0:wy1, x0:x1]))
        mode = "narrow_strip"
    else:
        # Wide cloth with large (>45 px) scan jump: 6 scan stations x 2 feed stations.
        y0 = int(primary[0]) * stripe
        y1 = min(oh, int(primary[-1] + 1) * stripe)
        win_h = 460
        win_w = min(200, max(2 * feed_s + 64, ow // 3))
        if y1 - y0 < win_h + 64 or win_w < 2 * feed_s + 48 or win_w >= ow:
            return None
        req_min = max(4, minimum)
        stations_y = np.linspace(y0 + win_h // 2, y1 - win_h // 2, 6, dtype=int)
        feeds_x = (max(win_w // 2 + 2, ow // 3), min(ow - win_w // 2 - 2, (2 * ow) // 3))
        for sy in stations_y:
            wy0 = max(0, min(oh - win_h, int(sy) - win_h // 2))
            wy1 = wy0 + win_h
            for fx in feeds_x:
                x0 = max(0, min(ow - win_w, int(fx) - win_w // 2))
                x1 = x0 + win_w
                windows.append((int(oy + sy), previous_ov[wy0:wy1, x0:x1], current_ov[wy0:wy1, x0:x1]))
        mode = "wide_jump"
    if len(windows) < req_min:
        return None

    def observe(item):
        station, pa, pb = item
        v = match_scan_window(pa, pb, scan_search=scan_s, feed_search=feed_s)
        return None if v is None else [station, float(v[0]), float(v[1] + frac_gap)]

    workers = 1 if os.environ.get('BOX_SCAN_ORIGIN_WORKERS') == '1' else lane_workers()
    obs = _lane_pool(workers).map(observe, windows) if workers > 1 else map(observe, windows)
    matches = [v for v in obs if v is not None]
    if len(matches) < req_min:
        return None
    values = np.array(matches)
    med = np.median(values[:, 1:], axis=0)
    good = values[(np.abs(values[:, 1] - med[0]) <= 2.0) & (np.abs(values[:, 2] - med[1]) <= 2.5)]
    if len(good) < req_min:
        return None
    inferred = float(np.median(good[:, 2]))
    if not MIN_SCAN_JUMP <= abs(inferred) < scan_s - 3:
        return None
    return dict(shift_px=-inferred, feed_residual_px=float(np.median(good[:, 1])),
                matches=good.tolist(), total_matches=len(matches),
                narrow_strip=(mode == "narrow_strip"), recovery_mode=mode)
