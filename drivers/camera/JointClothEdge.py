"""Keep a continuous cloth contour while registering independently observed weave."""

import math

import cv2
import numpy as np
from drivers.camera.AxisCubic import AxisCubic as PchipInterpolator

from drivers.camera.ClothEdgeOverlap import TAIL_ROWS, edge_limits
from drivers.camera.ExactAxisWarp import _lane_pool, lane_workers



MARGIN = 47
REACH = 1120
SUPPORT = 128
MAX_X_GRADIENT = .10
FADE_ROWS = 288
ROWS = np.arange(-SUPPORT, SUPPORT)


def trace_edge(image, center, sign, margin=MARGIN):
    patch = image[:,center-margin:center+margin].astype(np.float32)
    if sign == -1:
        patch = patch[:,::-1]
    patch = cv2.GaussianBlur(patch,(0,0),1.6,sigmaY=2.2)
    dark = np.median(patch[:,:12],axis=1)
    light = np.median(patch[:,-13:],axis=1)
    scaled = (patch-dark[:,None])/np.maximum(light-dark,1.)[:,None]
    row = np.arange(len(patch))
    inside = scaled>=.48
    support = inside[:,:-4]&inside[:,1:-3]&inside[:,2:-2]&inside[:,3:-1]&inside[:,4:]
    j = support.argmax(axis=1)
    k = np.maximum(1,j)
    a,b = scaled[row,k-1],scaled[row,k]
    point = k-1+np.clip((.48-a)/np.maximum(b-a,1.e-5),0,1)
    return np.where((light-dark>=24)&(j>1),
                    center-margin+point if sign>0 else center+margin-1-point,np.nan)


def cut_offsets(last, first, center, sign=1):
    """Extrapolate just the nearest 8, 12, 20 or 32 actual output rows."""
    a,b = [trace_edge(image,center,sign) for image in (last[-40:],first[:40])]
    a = a[::-1]
    out = {}
    for window in (8,12,20,32):
        offsets = []
        for px, direction in ((a,-1),(b,1)):
            good = np.isfinite(px[:window])
            if good.sum()<window*.75:
                break
            rows = direction*(np.arange(window,dtype=float)+.5)
            offsets.append(np.polyfit(rows[good],px[:window][good],1)[1])
        if len(offsets)==2:
            out[window] = float(offsets[0]-offsets[1])
    return out


def compare_cut(previous, current, row, center, sign=1):
    """Separate the same-photo contour from the effect of switching photos."""
    natural = cut_offsets(previous[:row],previous[row:],center,sign)
    emitted = cut_offsets(previous[:row],current[row:],center,sign)
    return dict(natural=natural, absolute=emitted,
                excess={w:emitted[w]-v for w,v in natural.items() if w in emitted})


def find_contour(previous, current, position, sign):
    column = round(position)
    if column-MARGIN < 0 or column+MARGIN > current.shape[1]:
        return None
    contours = [trace_edge(a,column,sign) for a in (previous,current)]
    # Rows near the printed boundary are held aside for replay.
    train = (abs(ROWS) >= 31) & (abs(ROWS) <= 78)
    a, b = (q[train] for q in contours)
    keep = np.isfinite(a) & np.isfinite(b) & (abs(a-b) <= 18)
    if np.count_nonzero(keep) < 60:
        return None
    x = float(np.median(a[keep]))
    dx = float(np.median((b-a)[keep]))
    return x, dx, contours


def fast_displacement(a,b,sx,sy):
    """Use the same correlation and reverse check with native moments."""
    def locate(template,search):
        if cv2.meanStdDev(template)[1].item()<3:
            return None
        corr = cv2.matchTemplate(search,template,cv2.TM_CCOEFF_NORMED)
        _,score,_,(x,y) = cv2.minMaxLoc(corr)
        if score<.65 or not (0<x<corr.shape[1]-1 and 0<y<corr.shape[0]-1):
            return None
        def sub(samples):
            left,middle,right = map(float,samples)
            curvature = left-2*middle+right
            return .5*(left-right)/curvature if curvature<0 else 0.
        xx,yy = x+sub(corr[y,x-1:x+2]),y+sub(corr[y-1:y+2,x])
        corr[max(0,y-3):y+4,max(0,x-3):x+4] = -2
        return (xx,yy) if score-float(corr.max())>=.04 else None
    template = a[sy:-sy,sx:-sx]
    point = locate(template,b)
    if point is None:
        return None
    x,y = map(round,point)
    back = locate(b[y:y+template.shape[0],x:x+template.shape[1]],a)
    if back is None or math.hypot(back[0]+point[0]-x-sx,back[1]+point[1]-y-sy)>.8:
        return None
    return point[0]-sx,point[1]-sy


def weave_points(previous, current, edge, sign):
    offsets = (42,68,98,136,169,205,257,300,390,440,515,604,700,808,916,998)
    def observe(offset):
        col = round(edge+sign*offset)
        if col-38<0 or col+38>current.shape[1]:
            return None
        data = []
        for y in (-96,-57,57,96):
            center = SUPPORT+y
            parts = [a[center-23:center+23,col-38:col+38] for a in (previous,current)]
            displacement = fast_displacement(*parts,12,8)
            if displacement is not None:
                data.append(displacement)
        if len(data)<2 or np.ptp(np.asarray(data)[:,0])>1.3:
            return None
        dx,dy = np.median(data,axis=0)
        return offset,float(dx),float(dy)
    workers = min(4,lane_workers())
    result = _lane_pool(workers).map(observe,offsets) if workers>1 else map(observe,offsets)
    return [point for point in result if point is not None]


def fit_map(edge, dx, points, sign, reach=REACH):
    """Constrain the inverse map by both sets of matched observations."""
    widths, sx, sy = np.asarray([(0,dx,0.), *points, (reach,0.,0.)]).T
    # A contour estimate larger than its neighbouring weave can support is
    # treated as a different observation, with limited influence on pixels.
    widths = np.r_[-112., widths]
    sx = np.r_[0., sx]
    sy = np.r_[0., sy]
    first_interior = 2
    for n in range(len(widths)-2,0,-1):
        cap = MAX_X_GRADIENT*.96*(widths[n+1]-widths[n])
        sx[n] = np.clip(sx[n], sx[n+1]-cap, sx[n+1]+cap)
    sy[1] = sy[first_interior]
    x = np.arange(math.floor(edge-(112 if sign==1 else reach)),
                  math.ceil(edge+(reach if sign==1 else 112))+1)
    inward = np.clip((x-edge)*sign, widths[0], widths[-1])
    dx = np.interp(inward,widths,sx).astype(np.float32)
    dx = cv2.GaussianBlur(dx[None,:],(21,1),3)[0]
    dy = PchipInterpolator(widths,sy)(inward).astype(np.float32)
    return (int(x[0]), int(x[-1]+1), dx, dy)


def resample(grid, source, phase, rows, delta, field, painted_rows):
    first, last, dx, dy = field
    x = source.x[first:last]
    profile = np.clip(rows/painted_rows, 0, 1).astype(np.float32)
    weight = (1-profile*profile*(3-2*profile))[:, None]
    lens = len(source.shifts)
    t = phase[:,None]
    y = t*lens-.5+(1-t)*delta[first:last]
    y += weight*dy
    limited = np.clip(y,0,lens-1)
    index = limited.astype(np.int32)
    left = source.shifts[index]
    sub = np.subtract(limited,index,dtype=np.float32)
    shift = left + sub*(source.shifts[np.minimum(index+1,lens-1)]-left)
    my = ((source.row0+shift)+x)+weight*dx
    if grid.last_x_field is not None:
        progress = np.clip(rows/grid.x_blend_rows,0,1).astype(np.float32)
        fraction = 1-progress*progress*(3-2*progress)
        my += fraction[:,None]*grid.last_x_field[first:last]
    return cv2.remap(source.image, source.first_col-y, my, cv2.INTER_LINEAR,
                     borderMode=cv2.BORDER_CONSTANT)


def held_out(previous, current, edge, sign, *, measure_weave=True):
    col = round(edge)
    comparison_rows = slice(SUPPORT-22,SUPPORT+23)
    a,b = [trace_edge(x,col,sign)[comparison_rows] for x in (previous,current)]
    valid = np.isfinite(a)&np.isfinite(b)
    difference = abs(b-a)
    residual = (b-a)[valid]
    def p95(values):
        return float(np.percentile(values,95)) if len(values) else None
    stations = []
    offsets = (65,100,135,205,252,350,465,670) if measure_weave else ()
    for offset in offsets:
        x = col+sign*offset
        samples = [image[comparison_rows,x-28:x+28] for image in (previous,current)]
        move = fast_displacement(*samples,10,7)
        if move is not None:
            stations.append([offset,*move])
    return dict(edge_signed_median=float(np.median(residual)) if len(residual) else None,
                edge_abs_p95=p95(abs(residual)),
                edge_emitted_p95=p95(difference[22:][valid[22:]]),
                edge_samples=len(residual), weave=stations)


def transfer_fringe(previous, current, center, side):
    """Keep one real view at the cut; hand the fringe back where the views agree."""
    sign = 1 if side==0 else -1
    col = round(center)
    if col-MARGIN < 0 or col+MARGIN > current.shape[1]:
        return None
    start, stop = sorted((col-sign*89,col+sign*112))
    if start < 0 or stop > current.shape[1]:
        return None
    a,b = [trace_edge(v,col,sign)[SUPPORT:] for v in (previous,current)]
    differences = abs(a-b)
    best = None
    span = 23
    for y in range(16,72,4):
        # The two contours must agree during the transfer and after it.
        error = differences[y:y+span+5]
        good = np.isfinite(error)
        if good.sum()<span+2:
            continue
        median, p90 = np.percentile(error[good],[50,90])
        if median>.85 or p90>1.8:
            continue
        if best is None or (p90,median)<best[:2]:
            best = (float(p90),float(median),y)
    if best is None:
        return None
    p90,median,y = best
    end = y+span
    def retain(w):
        w = np.clip(w,0.,1.).astype(np.float32)
        return 1-w*w*(3-2*w)
    r = retain((np.arange(end)-y)/span)
    x = sign*(np.arange(start,stop)-col)
    # Keep the whole silhouette and the adjacent exposed yarns in one view.
    # Only start mixing inside the cloth after the independently matched area.
    across = retain((x-68)/44)*retain((-x-67)/22)
    weight = r[:,None]*across
    new,old = [v[SUPPORT:SUPPORT+end,start:stop] for v in (current,previous)]
    patch = np.rint(new+(old.astype(np.float32)-new)*weight).astype(np.uint8)
    return start,stop,patch,dict(transfer_rows=[y,end],transfer_edge_p90=p90,transfer_edge_median=median)


def sample_halo(grid, source, phase, rows, delta, regions):
    # The matcher reads only these neighborhoods. Do not remap the whole
    # width, and never let an observation read an unpopulated column.
    out = np.empty((len(rows),len(source.x)),dtype=np.uint8)
    for first,last in regions.values():
        grid._sample_regular(source,phase,rows,delta,grid.last_x_field,out,first,last)
    return out


def track_tail(emitted, known):
    """Measure a previously visible contour in a local window."""
    if known is None or not any(e is not None for e in known):
        return None
    margin = 138
    values = []
    for side,edge in enumerate(known):
        if edge is None:
            values.append(None)
            continue
        center = round(edge)
        if not margin<=center<emitted.shape[1]-margin:
            return None
        trace = trace_edge(emitted[TAIL_ROWS,center-margin:center+margin],margin,
                           1 if side==0 else -1,margin)+center-margin
        keep = np.isfinite(trace)&(abs(trace-center)<margin*.65)
        if keep.sum()<len(TAIL_ROWS)*.85:
            return None
        y = TAIL_ROWS[keep]+.5
        slope, x = np.polyfit(y,trace[keep],1)
        if abs(slope)>.6 or np.median(abs(trace[keep]-(slope*y+x)))>4:
            return None
        values.append(float(x))
    return tuple(values)


class JointClothEdge:
    """Keep only the previous band's proven overlap; never move band boundaries."""

    def __init__(self):
        self.previous = None

    @staticmethod
    def _regions(band, prior):
        edges = track_tail(band, prior)
        if edges is None:
            edges = edge_limits(band[TAIL_ROWS], TAIL_ROWS)
        regions = {}
        for side, edge in enumerate(edges):
            if edge is None:
                continue
            left, right = (224, REACH+116) if side==0 else (REACH+116,224)
            regions[side] = (max(0,round(edge)-left),min(band.shape[1],round(edge)+right))
        return edges, regions

    @staticmethod
    def _overlap(grid, source, band, phases, rows, delta, regions):
        out = np.empty((len(rows),band.shape[1]),dtype=np.uint8)
        in_band = 0<=rows[0]<len(band)
        visible = slice(0,SUPPORT) if in_band else slice(SUPPORT,None)
        halo = slice(SUPPORT,None) if in_band else slice(0,SUPPORT)
        samples = sample_halo(grid,source,phases(rows[halo]),rows[halo],delta,regions)
        for x0,x1 in regions.values():
            out[visible,x0:x1] = band[rows[visible],x0:x1]
            out[halo,x0:x1] = samples[:,x0:x1]
        return out

    @staticmethod
    def _supported(source, phases, delta, rows):
        t = phases(rows)
        extreme = np.array([delta.min(),delta.max()])
        reads = source.first_col-(t[:,None]*len(source.shifts)-.5+(1-t[:,None])*extreme)
        return bool(np.all((reads>=0)&(reads<source.image.shape[1]-1)))

    def apply(self, grid, source, band, phases, delta, first_frame):
        previous, self.previous = self.previous, None
        if (not grid.align_scan or (not source.wide_scan_recovery and not first_frame)
                or grid.edge_info is not None or len(band)<FADE_ROWS+SUPPORT):
            return []
        edges, regions = self._regions(band, None if previous is None else previous[2])
        if regions and self._supported(source,phases,delta,len(band)+ROWS[SUPPORT:]):
            tail = self._overlap(grid,source,band,phases,len(band)+ROWS,delta,regions)
            self.previous = tail,regions,edges
        if previous is None or not self._supported(source,phases,delta,ROWS[:SUPPORT]):
            return []
        earlier, regions, edges = previous
        current = self._overlap(grid,source,band,phases,ROWS,delta,regions)
        updates = []
        for side, seed in enumerate(edges):
            if seed is None:
                continue
            sign = 1 if side==0 else -1
            xmin,xmax = regions[side]
            left,right = (142,REACH+16) if side==0 else (REACH+16,142)
            if round(seed)-left<xmin or round(seed)+right>xmax:
                return []
            contour = find_contour(earlier,current,seed,sign)
            if contour is None:
                return []
            target, shift, _ = contour
            if round(target)-left<xmin or round(target)+right>xmax:
                return []
            points = weave_points(earlier,current,target,sign)
            if len(points)<4 or points[0][0]>98:
                return []
            field = fit_map(target,shift,points,sign)
            x0,x1,dx,dy = field
            if not xmin<=x0<x1<=xmax:
                return []
            max_gradient = float(np.max(abs(np.diff(dx))))
            if max_gradient>MAX_X_GRADIENT or np.max(abs(dy))>3.5:
                return []
            test = np.empty_like(current)
            test[:,xmin:xmax] = current[:,xmin:xmax]
            test[:,x0:x1] = resample(grid,source,phases(ROWS),ROWS,delta,field,FADE_ROWS)
            observed = held_out(earlier,test,target,sign,measure_weave=False)
            row_compare = compare_cut(earlier,test,SUPPORT,round(target),sign)
            deviation = max(map(abs,row_compare['excess'].values()),default=math.inf)
            transfer_rows = None
            if (deviation>=.65 or observed['edge_abs_p95'] is not None and observed['edge_abs_p95']>=1):
                transfer = transfer_fringe(earlier,test,target,side)
                if transfer is not None:
                    a,b,patch,timing = transfer
                    height = len(patch)
                    original = test[SUPPORT:SUPPORT+height,a:b].copy()
                    before = held_out(earlier,test,target,sign)
                    test[SUPPORT:SUPPORT+height,a:b] = patch
                    after = held_out(earlier,test,target,sign)
                    check = compare_cut(earlier,test,SUPPORT,round(target),sign)
                    old_weave = {x:math.hypot(dx,dy) for x,dx,dy in before['weave']}
                    new_weave = {x:math.hypot(dx,dy) for x,dx,dy in after['weave']}
                    if (new_weave.keys()>=old_weave.keys()
                            and before['edge_abs_p95'] is not None and after['edge_abs_p95'] is not None
                            and all(new_weave[x]<=max(1.,old_weave[x]+.12) for x in old_weave)
                            and max(map(abs,check['excess'].values()),default=math.inf)<=max(1.,deviation)
                            and after['edge_abs_p95']<=before['edge_abs_p95']):
                        transfer_rows = timing['transfer_rows']
                    else:
                        test[SUPPORT:SUPPORT+height,a:b] = original
            y = np.arange(SUPPORT,FADE_ROWS)
            head = test[SUPPORT:,x0:x1].copy()
            remaining = resample(grid,source,phases(y),y,delta,field,FADE_ROWS)
            updates.append((x0,x1,head,remaining,(side,max_gradient,transfer_rows)))
        for x0,x1,head,remaining,_ in updates:
            band[:SUPPORT,x0:x1] = head
            band[SUPPORT:FADE_ROWS,x0:x1] = remaining
        return [metadata for _,_,_,_,metadata in updates]
