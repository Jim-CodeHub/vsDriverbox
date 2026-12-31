"""Anchor output row boundaries to encoder Step; register the material at each seam."""
import math
import os
from copy import copy
from time import perf_counter

import cv2
import numpy as np

from drivers.camera.MachineStep import MachineStep
from drivers.camera import GridSampler
from drivers.camera.ExactAxisWarp import _lane_pool, lane_workers
from drivers.camera.StripEdgeRegistration import EDGE_ROWS, match_edges
from drivers.camera.ClothEdgeOverlap import HEAD_ROWS, TAIL_ROWS, align_edges, edge_limits
from drivers.camera.JointClothEdge import JointClothEdge
from drivers.camera.OverlapHandoff import OverlapHandoff


class RegisteredBand:
    def __init__(self, image, first_col, row0, shifts, width, search_offset=0, registration=None,
                 wide_scan_recovery=False):
        self.image = image
        self.first_col = first_col
        self.row0 = row0
        self.shifts = shifts
        self.x = np.arange(width, dtype=np.float32)
        self.search_offset = search_offset
        self.registration = registration
        self.wide_scan_recovery = wide_scan_recovery

    def sample(self, y):
        """Sample before the crop, retaining the usual Box horizontal coordinates."""
        y = np.asarray(y, dtype=np.float32)
        if y.ndim==2 and y.shape[1]==1 and GridSampler.available(self):
            return GridSampler.sample_rows(self,y)
        mx = np.broadcast_to(self.first_col-y, (len(y), len(self.x))).copy()
        lo = np.clip(y, 0, len(self.shifts)-1)
        i = lo.astype(np.int32)
        shift = self.shifts[i] + (lo-i).astype(np.float32)*(self.shifts[np.minimum(i+1,len(self.shifts)-1)]-self.shifts[i])
        my = self.row0 + shift + self.x
        return cv2.remap(self.image, mx, my, cv2.INTER_LINEAR, borderMode=cv2.BORDER_CONSTANT)


class LocalSeamGrid:
    # Two distinct strips of material vote on the same correspondence. Rows
    # near the actual cut are reserved for independent validation in replay.
    radius = 10
    support = 144
    pitch = 128
    half_width = 144
    x_blend_rows = 256
    x_gradient_limit = 0.014
    # A local discrepancy can survive into the next overlap only as a
    # geometrically contracting remainder. Never change the Step counter.
    differential_carry = 3.0 / 32

    def __init__(self, align_x=None):
        self.feed_step_units_per_output_row = float(os.environ.get('DAODAI_PRINT_ENCODER_UNITS', '846.674511420693'))
        if not math.isfinite(self.feed_step_units_per_output_row) or self.feed_step_units_per_output_row <= 0:
            raise ValueError('Invalid print encoder scale')
        self.previous = self.origin = self.end = None
        self._previous_source = None
        self.align_scan = os.environ.get('BOX_SEAM_ALIGN_X', '1') != '0' if align_x is None else align_x
        self.allow_edge_origin_jump = True
        self.reference_direction = None
        self.last_direction = None
        self.edge_info = None
        self.startup_edge_shift = None
        self.printed_edge_tail = None
        self._joint_edge = JointClothEdge() if os.environ.get('BOX_JOINT_CLOTH_EDGE','1')=='1' else None
        self._handoff = OverlapHandoff()
        self._carry = 0.
        self._prev_gpu = None

    @property
    def units(self):
        return self.feed_step_units_per_output_row

    @units.setter
    def units(self, value):
        self.feed_step_units_per_output_row = value

    @property
    def align_x(self):
        return self.align_scan

    @align_x.setter
    def align_x(self, value):
        self.align_scan = value

    def _contour_match(self, source, head, prior, previous_shift=None):
        evidence = match_edges(self.previous, head, self.support, previous_correction=previous_shift)
        if evidence is not None or self.x_stations or prior is None:
            return evidence
        # A print crop may cut through one of two contours that the camera
        # saw. Consult only shared, genuinely exposed columns of the scans.
        # The crop itself and its machine coordinates never move.
        width = len(source.x)
        left = max(-width, *(math.ceil(-s.row0-float(np.min(s.shifts))) for s in (source, prior)))
        right = min(2*width, *(math.floor(len(s.image)-1-s.row0-float(np.max(s.shifts)))+1
                                for s in (source, prior)))
        if right <= left or (left >= 0 and right <= width):
            return None
        offsets = np.asarray(EDGE_ROWS, dtype=np.float32)[:, None]

        def scan_rows(s, centre):
            wide = RegisteredBand(s.image, s.first_col, s.row0+left, s.shifts, right-left)
            return wide.sample(centre+offsets)

        paired = match_edges(scan_rows(prior, len(prior.shifts)), scan_rows(source, source.search_offset),
                             None, previous_correction=previous_shift)
        if paired is None:
            return None
        edges, shift, two_sided = paired
        edges = edges+left
        visible = (edges >= 0) & (edges < width)
        if visible.sum() != 1:
            return None
        return edges, shift, two_sided

    def join_startup_tail(self, source, head, previous_shift, prior):
        if (previous_shift is None or self.last_x_field is not None
                or len(source.shifts) < self.x_blend_rows + self.support + 2):
            return
        evidence = self._contour_match(source, head, prior, previous_shift)
        if evidence is None and getattr(self,'use_stroke',False):
            # A one-sided starting observation can include a common origin error.
            # Require a second, independent full contour pair on both sides of
            # the cut. Only remove translation shared by both endpoints.
            pair = self._contour_match(source, head, prior)
            if pair is None or not pair[2]:
                return
            residual = previous_shift + pair[1]
            if np.ptp(residual) >= 1.:
                return
            distance = len(source.shifts) - self.support - 1
            shift = float(np.mean(residual))
            if distance <= 0 or 1.5*abs(shift) > distance*self.x_gradient_limit:
                return
            # Keep the last support rows and the next pair's machine pose intact.
            t = np.minimum(1., np.arange(len(source.shifts), dtype=np.float32)/distance)
            adjusted = source.shifts - np.float32(shift)*(1-t*t*(3-2*t))
            if (source.row0 + adjusted.min() < 0 or
                    source.row0 + len(source.x)+adjusted.max() >= len(source.image)):
                return
            source.shifts = adjusted
            self.edge_info = {'shared_startup_error_px': residual.tolist(),
                              'startup_translation_px': shift}
            return
        if evidence is None:
            return
        (left, right), shift, _ = evidence
        ramp = 640
        dx = np.interp(source.x,[left-ramp,left,right,right+ramp],np.r_[0,-shift,0]).astype(np.float32)
        rate = np.max(np.abs(np.diff(dx))) + 1.5*np.max(np.abs(dx))/self.x_blend_rows
        dx *= min(1., self.x_gradient_limit/max(float(rate),1e-9))
        self.last_x_field = dx
        self.edge_info = {'startup_seam_shift_px': shift.tolist()}

    def correct_direction_origin(self, source, head):
        prior = self._previous_source
        self._previous_source = copy(source)  # retain the original sampling origin, before any correction
        self.edge_info = None
        if not self.align_scan or not self.allow_edge_origin_jump or source.registration is None:
            return
        direction, wins, valid_msp = source.registration
        if self.reference_direction is None:
            self.reference_direction = direction
        anchor = self.reference_direction
        previous_anchor = self.last_direction == anchor
        self.last_direction = direction
        prior_startup_shift = self.startup_edge_shift
        self.startup_edge_shift = None
        if not valid_msp or wins >= 3 or head is None:
            return
        if direction == anchor:
            self.join_startup_tail(source,head,prior_startup_shift,prior)
            return
        if not previous_anchor:
            return
        started = perf_counter()
        evidence = self._contour_match(source, head, prior)
        if evidence is None:
            return
        edges, shift, two_sided = evidence
        rigid = round(float(np.mean(shift)))
        # Leave the existing output crop in place. Change only where it reads in
        # this frame. The adjustment never feeds back into the Box registrar.
        row0 = source.row0 - rigid
        if row0 + min(source.shifts) < 0 or row0 + len(source.x) + max(source.shifts) >= len(source.image):
            return
        source.row0 = row0
        source.edge_evidence = edges, shift
        source.edge_rigid = rigid
        if not two_sided:
            self.startup_edge_shift = shift
        self.edge_info = {'edge_shift_px': shift.tolist(), 'rigid_shift_px': rigid,
                          'edge_detection_ms': (perf_counter() - started) * 1000}

    @classmethod
    def observe(cls, prev, curr, x, y, w):
        result = cls._observe_xy(prev, curr, x, y, w)
        return None if result is None else result[1]

    @classmethod
    def _observe_xy(cls, prev, curr, x, y, w, variance=None):
        r, h = cls.radius, 42
        template = prev[y-h:y+h,x-w:x+w]
        image = curr[y-h-r:y+h+r,x-w-r:x+w+r]
        if (template.std() < 3 if variance is None else variance < 0):
            return None
        corr = cv2.matchTemplate(image, template, cv2.TM_CCOEFF_NORMED)
        _, best, _, (ix, iy) = cv2.minMaxLoc(corr)
        if best < .65 or min(ix,iy) == 0 or max(ix,iy) == 2*r:
            return None
        def peak(v):
            a, b, c = map(float,v)
            return .5*(a-c)/(a-2*b+c) if a-2*b+c < 0 else 0.
        dx = ix-r + peak(corr[iy,ix-1:ix+2])
        dy = iy-r + peak(corr[iy-1:iy+2,ix])
        corr[max(0,iy-3):iy+4,max(0,ix-3):ix+4] = -2
        if best-float(corr.max()) < .04:
            return None
        return dx, dy

    def field(self, source):
        w, h = len(source.x), len(source.shifts)
        offsets = np.arange(-self.support,self.support,dtype=np.float32)[:,None]
        # Only store future overlap that actually exists in this frame.
        centre = source.search_offset
        # Extra overlapping rows are optional, and only sampled where both
        # the current head and the continuation of the tail are visible.
        if (getattr(self, 'use_stroke', False) and
                source.first_col - max(h, centre) >= self.support + self.support//3):
            offsets = np.arange(-self.support,self.support+self.support//3,dtype=np.float32)[:,None]
        head = (source.sample(offsets + centre) if self.previous is not None
                and source.first_col+self.support-centre < source.image.shape[1]
                and source.first_col-self.support-centre >= 0 else None)
        tail = source.sample(h+offsets) if source.first_col-(h+self.support-1)>=0 else None
        self.profile_support = 0
        self._vote = None
        edge_checked = False
        if head is not None and self.align_scan and getattr(self, 'use_stroke', False):
            from drivers.camera.SeamProfile import profile, _limit
            result = profile(self.previous, head, self.support)
            # Do not infer a two-axis field from a single straight boundary.
            # Keep the existing two-contour check, including the exposed area outside the crop.
            if result is not None and result[0] is not None and result[2] >= 3 * self.pitch:
                self._measured_x, dy, self.profile_support = result
                dx = _limit(self._measured_x, .009)
                self._vote = head
                self.last_x_field = dx
                self.x_stations = int(np.count_nonzero(dx[::self.pitch]))
                self.correct_direction_origin(source, head)
                return dy + np.float32(centre), tail, int(np.count_nonzero(dy[::self.pitch]))
            if (result is not None and result[1] is not None
                    and source.registration is not None
                    and (source.registration[1] >= 3 or source.search_offset != 0)):
                # 1-D vertical seam support on a verified (wins>=3) frame or a sparse
                # frame with an active running feed prior (e.g. horizontal steel ruler).
                # Keep lateral X unset; never fire on wins<3 narrow-strip frames (search_offset==0).
                self.last_x_field = None
                self.x_stations = 0
                self.correct_direction_origin(source, head)
                edge_checked = True
                if self.edge_info is None:
                    dy = result[1]
                    return dy + np.float32(centre), tail, int(np.count_nonzero(dy[::self.pitch]))
        margin = self.half_width+self.radius
        centres = np.arange(margin,w-margin,self.pitch)
        values = np.full(len(centres),np.nan)
        lateral = np.full(len(centres),np.nan)
        valid = 0
        if head is not None and len(centres):
            def template_gate(y):
                # Equivalent to std < 3 for uint8, with one column reduction
                # shared by all overlapping station windows of this template.
                a = self.previous[y-42:y+42]
                col_sum = cv2.reduce(a, 0, cv2.REDUCE_SUM, dtype=cv2.CV_32S).ravel()
                squares = cv2.multiply(a, a, dtype=cv2.CV_16U)
                col_sq = cv2.reduce(squares, 0, cv2.REDUCE_SUM, dtype=cv2.CV_64F).ravel()
                return (np.r_[0, np.cumsum(col_sum, dtype=np.int64)],
                        np.r_[0, np.cumsum(col_sq, dtype=np.int64)])

            lower_y, upper_y = self.support+85, self.support-85
            lower, upper = template_gate(lower_y), template_gate(upper_y)

            def observe(x, y, w, gate):
                prefix, squares = gate
                total = int(prefix[x+w] - prefix[x-w])
                sq = int(squares[x+w] - squares[x-w])
                n = 84 * 2 * w
                v = sq*n - total*total - 9*n*n
                result = self._observe_xy(self.previous, head, x, y, w, v if v else None)
                return result if self.align_scan or result is None else result[1]

            def estimate(x):
                # Try the station's own texture before widening into neighbouring material.
                for w in (self.half_width//2, self.half_width):
                    first = observe(x, lower_y, w, lower)
                    if first is None:
                        continue
                    second = observe(x, upper_y, w, upper)
                    if second is None:
                        continue
                    if not self.align_scan:
                        if abs(first-second) <= 1.25:
                            return ((first+second)/2, np.nan)
                        continue
                    if abs(first[1]-second[1]) <= 1.25:
                        correction_x = (first[0]+second[0])/2 if abs(first[0]-second[0]) <= 0.85 else np.nan
                        return ((first[1]+second[1])/2, correction_x)
                return None
            workers=lane_workers()
            estimates=(_lane_pool(workers).map(estimate,centres) if workers>1 else map(estimate,centres))
            for i,value in enumerate(estimates):
                if value is not None:
                    values[i], lateral[i] = centre + value[0], value[1]
                    valid += 1
        # A station without two matching textures cannot measure a length.
        # Use the shared frame observation there. Interpolate a single hole
        # only when its neighbours independently agree within the vote limit.
        if len(centres):
            missing = ~np.isfinite(values)
            for i in np.flatnonzero(missing):
                if (0 < i < len(values)-1 and not missing[i-1] and not missing[i+1]
                        and abs(values[i-1]-values[i+1]) <= 1.25):
                    values[i] = (values[i-1]+values[i+1])/2
            values[~np.isfinite(values)] = centre
            xs = np.r_[0, centres, w-1]
            delta = np.interp(source.x,xs,np.r_[centre,values,centre]).astype(np.float32)
        else:
            delta = np.full(w,centre,np.float32)
        self.last_x_field, self.x_stations = self._horizontal_field(source.x, centres, lateral)
        if not edge_checked:
            self.correct_direction_origin(source, head)
        return delta,tail,valid

    def _horizontal_field(self, columns, stations, values):
        valid = np.isfinite(values)
        if not np.any(valid):
            return None, 0
        # field() places stations exactly one pitch apart. Evaluate the same
        # five-neighbour median and weights together for every station.
        windows = np.lib.stride_tricks.sliding_window_view(np.pad(values,(2,2),constant_values=np.nan),5)
        finite = np.isfinite(windows)
        count = finite.sum(axis=1)
        ordered = np.sort(np.where(finite,windows,np.inf),axis=1)
        idx = np.arange(len(stations))
        lo = np.maximum(count-1,0)//2
        center = np.where(count,(ordered[idx,lo]+ordered[idx,count//2])*.5,0.)
        offsets = np.where(finite,windows,0.)
        weights = np.exp(-.5*np.arange(-2,3,dtype=np.float64)**2)*finite
        weights /= np.maximum(1.,abs(offsets-center[:,None])/.65)
        lateral = ((weights*offsets).sum(axis=1)/np.maximum(1.,weights.sum(axis=1))).astype(np.float32)
        dx = np.interp(columns, np.r_[0,stations,len(columns)-1], np.r_[0,lateral,0]).astype(np.float32)
        # Bound shear in the running direction and the column stretch together.
        rate = np.max(np.abs(np.diff(dx))) + 1.5*np.max(np.abs(dx))/self.x_blend_rows
        dx *= min(1., self.x_gradient_limit/max(float(rate), 1e-9))
        return dx, int(np.count_nonzero(valid))

    def sample_output(self, source, phase, rows, y_delta):
        evidence = getattr(source, 'edge_evidence', None)
        if evidence is None:
            adjustments = getattr(source,'cloth_edge_adjustments',())
            if not adjustments:
                return self._sample_regular(source, phase, rows, y_delta, self.last_x_field)
            output = np.empty((len(rows),len(source.x)),dtype=source.image.dtype)
            left = 0
            for first,last,field in adjustments:
                self._sample_regular(source,phase,rows,y_delta,self.last_x_field,output,left,first)
                self._sample_cloth_edge(output,source,phase,rows,y_delta,first,last,field)
                left = last
            self._sample_regular(source,phase,rows,y_delta,self.last_x_field,output,left,len(source.x))
            return output
        edges, shift = evidence
        residual = source.edge_rigid - shift
        target = edges + shift
        # The two edge observations constrain miniature scale changes only in
        # their valid neighbourhood, tapering the remainder back outside it.
        ramp = 96
        knot0, knot1 = int(target[0]) - ramp, math.ceil(target[1]) + ramp
        x0, x1 = max(0, knot0), min(len(source.x), knot1 + 1)
        if x1 <= x0:
            return self._sample_regular(source,phase,rows,y_delta,self.last_x_field)
        x = source.x[x0:x1]
        adjustment = np.interp(x, [knot0, *target, knot1], [0, *residual, 0]).astype(np.float32)
        output = np.empty((len(rows), len(source.x)), dtype=source.image.dtype)
        for start, end in ((0, x0), (x1, len(source.x))):
            if start >= end:
                continue
            part = RegisteredBand(source.image, source.first_col, source.row0+start, source.shifts, end-start)
            dx = None if self.last_x_field is None else self.last_x_field[start:end]
            output[:,start:end] = self._sample_regular(part,phase,rows,y_delta[start:end],dx)
        h = len(source.shifts)
        if self.last_x_field is None and not np.ptp(source.shifts) and not np.ptp(y_delta):
            # When both shifts are constant, build each map axis once. Both
            # maps are identical to the general float32 expressions below.
            y = (phase*h-.5) + (1-phase)*y_delta[0]
            mx = source.first_col - y
            my = (np.float32(source.row0) + source.shifts[0]) + x + adjustment
            shape = len(rows), len(x)
            output[:,x0:x1] = cv2.remap(source.image, np.broadcast_to(mx[:,None],shape),
                                        np.broadcast_to(my,shape), cv2.INTER_LINEAR,
                                        borderMode=cv2.BORDER_CONSTANT)
            return output
        if self.last_x_field is not None:
            r = np.clip(rows/self.x_blend_rows, 0., 1.).astype(np.float32)
            gain = 1-r*r*(3-2*r)
        for start in range(0, len(rows), 96):
            sl = slice(start, min(start+96, len(rows)))
            t = phase[sl,None]
            y = (t*h-.5) + (1-t)*y_delta[x0:x1]
            limited = np.clip(y, 0, h-1)
            i = limited.astype(np.int32)
            frac = np.subtract(limited, i, dtype=np.float32)
            shift_at_y = source.shifts[i] + frac*(source.shifts[np.minimum(i+1,h-1)]-source.shifts[i])
            my = (source.row0 + shift_at_y) + x + adjustment
            if self.last_x_field is not None:
                my += gain[sl,None] * self.last_x_field[x0:x1]
            mx = source.first_col - y
            # Read the affected pixels directly from the calibrated source.
            output[sl,x0:x1] = cv2.remap(source.image,mx,my,cv2.INTER_LINEAR,borderMode=cv2.BORDER_CONSTANT)
        return output

    @staticmethod
    def _cloth_edge_field(source, side, edge, shift, *, probe=False):
        radius = max(384,math.ceil(abs(shift)*132))
        # Taper over more columns inside the cloth than outside in the background.
        left,right = (128,radius) if side==0 else (radius,128)
        first,last = max(0,math.floor(edge-left)),min(len(source.x),math.ceil(edge+right)+1)
        if probe:
            first,last = max(first,math.floor(edge)-96),min(last,math.ceil(edge)+97)
        x = source.x[first:last]
        u = np.clip(np.abs(x-edge)/np.where(x<edge,left,right),0,1).astype(np.float32)
        return first,last,-shift*(1-u*u*(3-2*u))

    def _sample_cloth_edge(self, out, source, phase, rows, y_delta, first, last, local):
        x = source.x[first:last]
        h = len(source.shifts)
        progress = np.clip(rows/max(1,h-1),0,1).astype(np.float32)
        # Rounded ends, with a constant-slope middle. The correction reaches
        # exactly zero at this band's tail and cannot accumulate into the roll.
        ramp = np.float32(.12)
        gain = 1-(progress - (ramp*ramp-np.maximum(0,ramp-progress)**2)/(2*ramp)
                  - np.maximum(0,progress-(1-ramp))**2/(2*ramp))/(1-ramp)
        gain = np.clip(gain,0,1)
        p = np.clip(rows/self.x_blend_rows,0,1).astype(np.float32)
        arc = getattr(source, 'feed_arc', None)
        old_gain = 1-p*p*(3-2*p)
        def sample_block(offset):
            sl = slice(offset,min(offset+64,len(rows)))
            t = phase[sl,None]
            y = (t*h-.5)+(1-t*getattr(source,'feed_release',1.))*y_delta[first:last]
            if arc is not None:
                y += (16*(p[sl,None]*(1.-p[sl,None]))**2)*arc[first:last]
            limited = np.clip(y,0,h-1)
            i = limited.astype(np.int32)
            a = source.shifts[i]
            s = a+np.subtract(limited,i,dtype=np.float32)*(source.shifts[np.minimum(i+1,h-1)]-a)
            my = ((source.row0+s)+x)+gain[sl,None]*local
            if self.last_x_field is not None:
                my += old_gain[sl,None]*self.last_x_field[first:last]
            mx = source.first_col-y
            cv2.remap(source.image,mx,my,cv2.INTER_LINEAR,dst=out[sl,first:last],borderMode=cv2.BORDER_CONSTANT)

        starts = range(0,len(rows),64)
        workers = lane_workers()
        if workers>1 and len(starts)>1:
            list(_lane_pool(workers).map(sample_block,starts))
        else:
            for offset in starts:
                sample_block(offset)

    def _sample_regular(self, source, phase, rows, y_delta, x_delta, output=None, first=0, last=None):
        width = len(source.x)
        last = width if last is None else last
        if last <= first:
            return output
        if output is None and x_delta is None and first==0 and last==width:
            return self._sample_base(source,phase,y_delta)
        if output is None:
            output = np.empty((len(rows),width),dtype=source.image.dtype)

        def separable(row_slice, a, b):
            if b <= a:
                return
            part = source if a==0 and b==width else RegisteredBand(
                source.image,source.first_col,source.row0+a,source.shifts,b-a)
            if part is not source and hasattr(source, 'feed_release'):
                part.feed_release = source.feed_release
            output[row_slice,a:b] = self._sample_base(part,phase[row_slice],y_delta[a:b])

        if x_delta is None:
            separable(slice(None),first,last)
            return output
        # Base Y is evaluated on the print grid. The X offset goes to zero
        # with zero slope, and the scanline and the encoded bounds stay fixed.
        progress = np.clip(rows/self.x_blend_rows,0.,1.).astype(np.float32)
        gain = 1-progress*progress*(3-2*progress)
        h = len(source.shifts)
        n = int(np.searchsorted(rows, self.x_blend_rows))
        if n == 0:
            separable(slice(None),first,last)
            return output
        if n < len(rows):
            separable(slice(n,None),first,last)
        arc = getattr(source,'feed_arc',None)
        if arc is not None:
            weight_y = 16*(progress*(1-progress))**2
        elif source.wide_scan_recovery and GridSampler.available(source):
            # The scan-origin fallback often exposes a large blank margin.
            # Use the existing separable sampler wherever X has no local field.
            active = np.flatnonzero(x_delta[first:last])
            if not len(active):
                separable(slice(0,n),first,last)
                return output
            begin,end = first+int(active[0]),first+int(active[-1])+1
            separable(slice(0,n),first,begin)
            separable(slice(0,n),end,last)
            first,last = begin,end
        elif GridSampler.available(source) and output[:n].flags.c_contiguous:
            # An exactly zero X displacement makes these columns separable.
            # Pass their original column indices into the native sampler:
            # rebasing the origin of a right margin can change float rounding.
            active = np.flatnonzero(x_delta[first:last])
            begin = first + int(active[0]) if len(active) else last
            end = first + int(active[-1]) + 1 if len(active) else last
            t = phase[:n]
            base, weight = t*h-.5, 1-t*getattr(source, "feed_release", 1.)
            if begin-first >= self.pitch:
                GridSampler.sample_rows(source,base,weight,y_delta,output=output[:n],first=first,last=begin)
                first=begin
            if last-end >= self.pitch:
                GridSampler.sample_rows(source,base,weight,y_delta,output=output[:n],first=end,last=last)
                last=end
            if first==last:
                return output

        # Select the active span first. The wide-scan path intentionally
        # evaluates its blank margins relative to their own row origins.
        # Changing that addition order moves float32 half-step ties.
        if (getattr(self,'use_stroke',False) and GridSampler.head_available(source)
                and output[:n].flags.c_contiguous):
            t = phase[:n]
            curve = weight_y[:n] if arc is not None else None
            GridSampler.sample_rows(
                source,t*h-.5,1-t*getattr(source,'feed_release',1.),y_delta,
                output=output[:n],first=first,last=last,lateral=x_delta,
                gain=gain[:n],arc=arc,curve=curve)
            return output

        def sample_head(start):
            sl = slice(start,min(n,start+48))
            t = phase[sl,None]
            y = (t*h-.5)+(1-t*getattr(source,'feed_release',1.))*y_delta[first:last]
            if arc is not None:
                y += weight_y[sl,None]*arc[first:last]
            limited = np.clip(y,0,h-1)
            i = limited.astype(np.int32)
            left = source.shifts[i]
            # The integer part is exactly representable and at most one below
            # limited, so the float32 subtraction has the same result.
            fraction = np.subtract(limited,i,dtype=np.float32)
            shift = left + fraction*(source.shifts[np.minimum(i+1,h-1)]-left)
            my = ((source.row0 + shift) + source.x[first:last]) + gain[sl,None]*x_delta[first:last]
            mx = source.first_col-y
            cv2.remap(source.image,mx,my,cv2.INTER_LINEAR,dst=output[sl,first:last],borderMode=cv2.BORDER_CONSTANT)
        starts = range(0,n,48)
        workers = lane_workers()
        if workers > 1 and len(starts) > 1:
            list(_lane_pool(workers).map(sample_head,starts))
        else:
            for start in starts:
                sample_head(start)
        return output

    @staticmethod
    def _sample_base(source, phase, delta):
        h = len(source.shifts)
        release = getattr(source,'feed_release',1.)
        if GridSampler.available(source):
            if not np.ptp(delta):
                return GridSampler.sample_rows(source, (phase*h-.5)+(1-phase*release)*delta[0])
            return GridSampler.sample_rows(source,phase*h-.5,1-phase*release,delta)
        out = np.empty((len(phase),len(source.x)),dtype=source.image.dtype)
        for off in range(0,len(out),96):
            block = out[off:off+96]
            t = phase[off:off+len(block),None]
            block[:] = source.sample(t*h-.5 + (1-t*release)*delta)
        return out

    def _render_gpu(self, source, start, end):
        """Tier 3 GPU end-to-end seam profile + correction + band sampling directly from VRAM."""
        from drivers.camera.GpuPipeline import get_gpu_pipeline, _t
        from drivers.camera.SeamProfile import _limit
        torch, dev = _t()
        gpu = get_gpu_pipeline()
        rect_gpu = source.image.gpu

        origin = start if self.origin is None else self.origin
        feed_scale = self.feed_step_units_per_output_row
        y0, y1 = (start - origin) / feed_scale, (end - origin) / feed_scale
        i0, i1 = math.ceil(y0 - .5), math.ceil(y1 - .5)
        h = len(source.shifts)
        w = len(source.x)
        if i1 <= i0 or not .98 <= h / (y1 - y0) <= 1.02:
            raise ValueError('Source and Step interval exceed machine Y scale limits')
        if not .98 <= (h - source.search_offset) / (y1 - y0) <= 1.02:
            raise ValueError('Observed overlap and Step interval exceed machine Y scale limits')

        shifts_t = torch.from_numpy(np.ascontiguousarray(source.shifts, dtype=np.float32)).to(dev)
        centre = source.search_offset
        use_stroke = getattr(self, 'use_stroke', False)
        if use_stroke and source.first_col - max(h, centre) >= self.support + self.support // 3:
            offs_np = np.arange(-self.support, self.support + self.support // 3, dtype=np.float32)[:, None]
        else:
            offs_np = np.arange(-self.support, self.support, dtype=np.float32)[:, None]
        offs_t = torch.from_numpy(offs_np).to(dev)

        # Convert rect_gpu to float32 ONCE (reused by head, tail, and final band sampling!)
        d_wy = getattr(source.image, 'deferred_warp_y', None)
        d_lf = getattr(source.image, 'deferred_lane_frac', 0.0)
        d_wx = getattr(source.image, 'deferred_warp_x', None)
        src_f = rect_gpu.to(torch.float32).unsqueeze(0).unsqueeze(0)
        head_gpu = (gpu.sample_strip_gpu(rect_gpu, source.first_col, source.row0, shifts_t, offs_t + float(centre), w, as_uint8=False, src_f=src_f, deferred_warp_y=d_wy, deferred_lane_frac=d_lf, deferred_warp_x=d_wx)
                    if self._prev_gpu is not None
                    and source.first_col + self.support - centre < source.image.shape[1]
                    and source.first_col - self.support - centre >= 0 else None)
        tail_gpu = (gpu.sample_strip_gpu(rect_gpu, source.first_col, source.row0, shifts_t, offs_t + float(h), w, as_uint8=False, src_f=src_f, deferred_warp_y=d_wy, deferred_lane_frac=d_lf, deferred_warp_x=d_wx)
                    if source.first_col - (h + self.support - 1) >= 0 else None)

        self.profile_support = 0
        self._vote = None
        self.edge_info = None
        delta = None
        stations = 0
        self.last_x_field, self.x_stations = None, 0

        if head_gpu is not None and self.align_scan and use_stroke:
            result = gpu.seam_profile_gpu(self._prev_gpu, head_gpu, self.support)
            if result is not None and result[0] is not None and result[2] >= 3 * self.pitch:
                self._measured_x, dy, self.profile_support = result
                dx = _limit(self._measured_x, .009)
                self._vote = head_gpu
                self.last_x_field = dx
                self.x_stations = int(np.count_nonzero(dx[::self.pitch]))
                delta = dy + np.float32(centre)
                stations = int(np.count_nonzero(dy[::self.pitch]))
            elif (result is not None and result[1] is not None
                  and source.registration is not None
                  and (source.registration[1] >= 3 or source.search_offset != 0)):
                dy = result[1]
                delta = dy + np.float32(centre)
                stations = int(np.count_nonzero(dy[::self.pitch]))

        if delta is None:
            # Sparse / narrow strip fallback (e.g. 34mm ribbon) or startup frame 0
            if head_gpu is not None and self._prev_gpu is not None:
                if self.previous is None:
                    self.previous = self._prev_gpu.add(0.5).clamp(0, 255).to(torch.uint8).cpu().numpy()
                source.image = source.image.to_cpu()
                out_cpu, step_cpu, info_cpu = self.render(source, start, end)
                self._prev_gpu = tail_gpu
                return out_cpu, step_cpu, info_cpu
            delta = np.full(w, float(centre), dtype=np.float32)

        pose = 0
        if use_stroke:
            prior = getattr(self, '_turn', None)
            support = self.profile_support and source.registration is not None and tail_gpu is not None
            here = (float(np.median(delta)), h, source.registration[0]) if support else None
            if here is not None and prior is not None and here[2] != prior[2] and abs(h - prior[1]) <= 1:
                trial = round((here[0] - prior[0]) / 4.)
                if abs(trial) < .01 * h and source.first_col - trial - h >= self.support:
                    pose = trial
            previous_pose = getattr(self, '_pose', 0)
            if pose or previous_pose:
                corrected = delta + (previous_pose - pose)
                ratio = (h - corrected) / (y1 - y0)
                if ratio.min() < .98 or ratio.max() > 1.02:
                    pose = 0
                delta = delta + np.float32(previous_pose - pose)
                source.first_col -= pose
            carry = self._carry
            if self.profile_support and self.edge_info is None:
                delta = delta + carry
                if (i1 - i0 >= self.x_blend_rows + self.support
                        and source.first_col - h >= self.support + float(np.max(abs(delta)))):
                    if delta.min() < 0 < delta.max():
                        self.last_x_field = _limit(self._measured_x, self.x_gradient_limit * .5)
                        self.x_stations = int(np.count_nonzero(self.last_x_field[::self.pitch]))
                        source.feed_release = 1. - self.differential_carry
            self._pose, self._turn = pose, here
            if self._vote is not None and getattr(self, 'last_field', None) is not None and self._prev_gpu is not None:
                adjust = gpu.seam_correction_gpu(
                    self._prev_gpu, self._vote, self.support, h, self._last_h,
                    self.last_field - carry, delta, self.last_x_field, source.search_offset,
                    pose, previous_pose + carry, self.x_blend_rows, getattr(source, 'feed_release', 1.))
                delta = _limit(delta + adjust, .022)
                self._vote = None
            self._last_h = h

        if i1 - i0 < self.x_blend_rows + self.support:
            self.last_x_field, self.x_stations = None, 0
        low = max(h - 1.02 * (y1 - y0), source.first_col - (source.image.shape[1] - 1))
        high = min(h - .98 * (y1 - y0), source.first_col)
        delta = np.clip(delta, low, high).astype(np.float32)

        t_np = ((np.arange(i0, i1) + .5 - y0) / (y1 - y0)).astype(np.float32)
        rows_np = np.arange(i1 - i0, dtype=np.float32)
        release = float(getattr(source, 'feed_release', 1.0))

        with torch.no_grad():
            t_t = torch.from_numpy(t_np).to(dev).unsqueeze(1)
            d_t = torch.from_numpy(delta).to(dev).unsqueeze(0)
            y_coords_t = t_t * float(h) - 0.5 + (1.0 - t_t * release) * d_t
            lat_t = None
            lat_gain_t = None
            if self.last_x_field is not None:
                lat_t = torch.from_numpy(np.ascontiguousarray(self.last_x_field, dtype=np.float32)).to(dev)
                u_t = torch.from_numpy(np.clip(rows_np / float(self.x_blend_rows), 0.0, 1.0)).to(dev)
                lat_gain_t = 1.0 - u_t * u_t * (3.0 - 2.0 * u_t)
            out_gpu = gpu.sample_strip_gpu(
                rect_gpu, source.first_col, source.row0, shifts_t,
                y_coords_t, w, lateral_t=lat_t, lateral_gain_t=lat_gain_t, as_uint8=True, src_f=src_f,
                deferred_warp_y=d_wy, deferred_lane_frac=d_lf, deferred_warp_x=d_wx)
            out = out_gpu.cpu().numpy()

        self.origin, self.end = origin, end
        self._prev_gpu = tail_gpu
        self.previous = None  # kept in VRAM via _prev_gpu
        step = MachineStep(len(out), start, end)
        step.ready_rows = (i0, i1)
        self.last_field = delta
        self._carry = (1. - getattr(source, 'feed_release', 1.0)) * delta if hasattr(source, 'feed_release') else 0.
        return out, step, dict(
            end_pose=pose, profile_support=self.profile_support, local_stations=stations,
            search_offset_px=source.search_offset, edge_registration=self.edge_info,
            cloth_edge_overlap=None, joint_cloth_edge=None, joint_cloth_edge_ms=None,
            overlap_handoff=None, gpu_pipeline=True,
            output_rows=len(out), x_stations=self.x_stations,
            x_seam_max_px=float(np.max(np.abs(self.last_x_field))) if self.last_x_field is not None else 0.,
            seam_min_px=float(delta.min()), seam_max_px=float(delta.max()),
            seam_median_px=float(np.median(delta)),
        )

    def render(self, source, start, end):
        if hasattr(source.image, 'gpu'):
            return self._render_gpu(source, start, end)
        if not np.isfinite([start,end]).all() or end<=start or (self.end is not None and abs(self.end-start)>1e-4):
            raise ValueError('Invalid or discontinuous machine Step interval')
        origin = start if self.origin is None else self.origin
        feed_scale = self.feed_step_units_per_output_row
        y0,y1 = (start-origin)/feed_scale,(end-origin)/feed_scale
        i0,i1 = math.ceil(y0-.5),math.ceil(y1-.5)
        h = len(source.shifts)
        if i1<=i0 or not .98<=h/(y1-y0)<=1.02:
            raise ValueError('Source and Step interval exceed machine Y scale limits')
        if not .98 <= (h-source.search_offset)/(y1-y0) <= 1.02:
            raise ValueError('Observed overlap and Step interval exceed machine Y scale limits')
        delta,tail,stations = self.field(source)
        # Split a measured reversal bias between the two sampling origins. For alternating
        # errors d+e and d-e the two endpoints are +e/2 and -e/2, leaving a common scale d.
        # Recompute from the unmodified overlap each time. Never integrate motion into Step.
        pose = 0
        if getattr(self, 'use_stroke', False):
            prior = getattr(self, '_turn', None)
            support = self.profile_support and source.registration is not None and tail is not None
            here = (float(np.median(delta)), h, source.registration[0]) if support else None
            if here is not None and prior is not None and here[2] != prior[2] and abs(h-prior[1]) <= 1:
                trial = round((here[0] - prior[0]) / 4.)
                if abs(trial) < .01*h and source.first_col - trial - h >= self.support:
                    pose = trial
            previous_pose = getattr(self, '_pose', 0)
            if pose or previous_pose:
                corrected = delta + (previous_pose - pose)
                ratio = (h-corrected) / (y1-y0)
                if ratio.min() < .98 or ratio.max() > 1.02:
                    pose = 0
                delta = delta + np.float32(previous_pose - pose)
                source.first_col -= pose
            # The output Step remains fixed. Carry a bounded, contracting
            # fraction of the measured offset into the next real overlap.
            # Across-width sign changes permit differential correction.
            # A common offset is a scale observation. Leave it on the Step grid.
            carry = self._carry
            if self.profile_support and self.edge_info is None:
                delta = delta + carry
                if (i1-i0>=self.x_blend_rows+self.support
                        and source.first_col-h>=self.support+float(np.max(abs(delta)))):
                    if delta.min() < 0 < delta.max():
                        # Reserve half the lateral gradient budget for the transition
                        # along the feed. Never redistribute a whole-frame scale offset.
                        from drivers.camera.SeamProfile import _limit
                        self.last_x_field = _limit(self._measured_x, self.x_gradient_limit * .5)
                        self.x_stations = int(np.count_nonzero(self.last_x_field[::self.pitch]))
                        source.feed_release = 1. - self.differential_carry
            self._pose, self._turn = pose, here
            if self._vote is not None and getattr(self,'last_field',None) is not None:
                from drivers.camera.SeamProfile import correction, _limit
                adjust = correction(self.previous, self._vote, self.support, h, self._last_h,
                                    self.last_field-carry, delta, self.last_x_field, source.search_offset,
                                    pose, previous_pose+carry, self.x_blend_rows, getattr(source,"feed_release",1.))
                delta = _limit(delta + adjust,.022)
                self._vote = None
            self._last_h = h

        if i1-i0 < self.x_blend_rows+self.support:
            # Keep enough unmodified material at the tail for the next pair.
            self.last_x_field, self.x_stations = None, 0
        # Constrain the local map to supported pixels and the same scale guard.
        low = max(h-1.02*(y1-y0), source.first_col-(source.image.shape[1]-1))
        high = min(h-.98*(y1-y0), source.first_col)
        delta = np.clip(delta,low,high)
        t = ((np.arange(i0,i1)+.5-y0)/(y1-y0)).astype(np.float32)
        rows = np.arange(i1-i0)
        if (hasattr(source,"feed_release") and self.last_x_field is not None and self.edge_info is None
                and self._handoff is not None):
            from drivers.camera.OverlapResidual import refine
            delta = refine(self,source,t,rows,delta,y1-y0)
        adjustments = []
        fields = []
        out, joint_edge = None, []
        joint_edge_ms = None
        if self._joint_edge is not None and (source.wide_scan_recovery or self.origin is None):
            out = self.sample_output(source,t,rows,delta)
            def phases(sample_rows):
                return ((i0+sample_rows+.5-y0)/(y1-y0)).astype(np.float32)
            joint_start = perf_counter()
            joint_edge = self._joint_edge.apply(self,source,out,phases,delta,self.origin is None)
            joint_edge_ms = (perf_counter()-joint_start)*1000
        elif self._joint_edge is not None:
            self._joint_edge.previous = None
        if (not joint_edge and source.wide_scan_recovery and len(rows)>=self.x_blend_rows+self.support
                and self.align_scan and self.printed_edge_tail is not None
                and self.edge_info is None and os.environ.get('BOX_CLOTH_EDGE_OVERLAP','1') != '0'):
            baseline = self._sample_regular(source,t[HEAD_ROWS],HEAD_ROWS,delta,self.last_x_field)
            for side,edge,shift in align_edges(self.printed_edge_tail,baseline):
                target = edge+shift
                original_error = abs(shift)
                # Check the contour again after sampling. Pixel quantization
                # and frayed edges can move the fitted corner by several pixels.
                probe = baseline.copy()
                field = self._cloth_edge_field(source,side,edge,shift,probe=True)
                self._sample_cloth_edge(probe,source,t[HEAD_ROWS],HEAD_ROWS,delta,*field)
                measured = edge_limits(probe,HEAD_ROWS)[side]
                if measured is None or abs(measured-edge)>20:
                    continue
                residual = target-measured
                best_error = abs(residual)
                if 1.0<best_error<7 and abs(shift+residual)<=16:
                    refined = shift+residual
                    probe[:] = baseline
                    field = self._cloth_edge_field(source,side,edge,refined,probe=True)
                    self._sample_cloth_edge(probe,source,t[HEAD_ROWS],HEAD_ROWS,delta,*field)
                    measured = edge_limits(probe,HEAD_ROWS)[side]
                    if measured is not None and abs(target-measured)<best_error:
                        shift, best_error = refined,abs(target-measured)
                if best_error>=original_error-.35:
                    continue
                field = self._cloth_edge_field(source,side,edge,shift)
                if fields and field[0]<fields[-1][1]:
                    continue
                fields.append(field)
                adjustments.append((side,edge,shift))
            source.cloth_edge_adjustments = fields
        if out is None or fields:
            out = self.sample_output(source,t,rows,delta)
        handoff = None
        if self._handoff is not None:
            handoff_started = perf_counter()
            handoff = self._handoff.apply(self,source,out,delta,(i0+.5-y0)/(y1-y0),1/(y1-y0),
                                          lateral_verified=bool(joint_edge or adjustments or self.edge_info))
            if handoff is not None:
                handoff['duration_ms'] = (perf_counter()-handoff_started)*1000
        self.printed_edge_tail = out[TAIL_ROWS] if self.align_scan and len(out)>=-TAIL_ROWS[-1] else None
        self.origin,self.end,self.previous = origin,end,tail
        step = MachineStep(len(out),start,end)
        step.ready_rows = (i0,i1)
        self.last_field = delta
        self._carry = (1.-source.feed_release)*delta if hasattr(source,"feed_release") else 0.
        return out,step,dict(end_pose=pose, profile_support=self.profile_support, local_stations=stations,search_offset_px=source.search_offset,
                             edge_registration=self.edge_info,
                             cloth_edge_overlap=adjustments or None,
                             joint_cloth_edge=joint_edge or None,
                             joint_cloth_edge_ms=joint_edge_ms,
                             overlap_handoff=handoff,
                             x_stations=self.x_stations, x_seam_max_px=0.0 if self.last_x_field is None else float(np.max(np.abs(self.last_x_field))),
                             local_source_span_rows=[float(h-getattr(source,'feed_release',1.)*delta.max()),
                                                     float(h-getattr(source,'feed_release',1.)*delta.min())],
                             feed_carry_max_px=float(np.max(np.abs(self._carry))),
                             feed_arc_max_px=float(np.max(np.abs(getattr(source,'feed_arc',0.)))),
                             local_y_range=[float(delta.min()),float(delta.max())],
                             ready_rows=[i0,i1],native_rows=h)

