"""Causal C1 inverse Y map. Holds one source frame for boundary interpolation.

The encoder/print scale is an explicit field-trial reference, not camera YAML.
X is never resampled. Each row samples only the two adjacent source rows.
"""
import numpy as np
import cv2

class MachineYBridge:
    def __init__(self, units_per_row=846.674511420693, *, eager=False):
        self.eager=bool(eager)
        self.units=float(units_per_row)
        if not np.isfinite(self.units) or self.units <= 0:
            raise ValueError('Invalid printer encoder scale')
        self.previous=None
        self.origin=None
        self.source_end=0
        self.output_next=0
        self.last_slope=None
        self.last_end=None
        self.dpi=None

    def _render(self, frame, start, stop, next_head=None):
        centers=np.arange(start,stop,dtype=float)+.5
        y=frame['map'](centers)-.5-frame['source_start']
        buf=frame['image']
        if next_head is not None:
            buf=np.concatenate([buf,next_head],axis=0)
        if frame['halo'] is not None:
            buf=np.concatenate([frame['halo'],buf],axis=0); y+=1
        if not len(y):
            return None
        mx=np.broadcast_to(np.arange(buf.shape[1],dtype=np.float32),(len(y),buf.shape[1])).copy()
        my=np.broadcast_to(y.astype(np.float32)[:,None],mx.shape).copy()
        return cv2.remap(buf,mx,my,cv2.INTER_LINEAR,borderMode=cv2.BORDER_REPLICATE)

    def append(self, image, bounds, dpi):
        start,end=map(float,bounds)
        if not np.isfinite([start,end]).all() or end <= start:
            raise ValueError('Invalid machine interval')
        if self.last_end is not None and abs(start-self.last_end)>1e-4:
            raise ValueError('Machine interval discontinuity; stop, do not guess')
        if self.dpi is not None and self.dpi != dpi:
            raise ValueError('DPI changed during machine Y stream')
        if self.previous is not None:
            prev=self.previous['image']
            if prev.shape[1:] != image.shape[1:] or prev.dtype != image.dtype:
                raise ValueError('Machine Y image shape/dtype changed')
        origin=start if self.origin is None else self.origin
        d0=(start-origin)/self.units*dpi/300
        d1=(end-origin)/self.units*dpi/300
        h=len(image); slope=h/(d1-d0)
        left=slope if self.last_slope is None else self.last_slope
        from scipy.interpolate import CubicHermiteSpline
        f=CubicHermiteSpline([d0,d1],[self.source_end,self.source_end+h],[left,slope])
        derivative=f.derivative()(np.linspace(d0,d1,101))
        if np.min(derivative)<.98 or np.max(derivative)>1.02:
            raise ValueError('Machine Y scale exceeds +/-2% trial guard')
        # All validation precedes state mutation.
        result=None
        if self.previous is not None:
            p=self.previous
            stop=max(self.output_next,int(np.ceil(p['d1']-.5)))
            result=self._render(p,self.output_next,stop,image[:2])
            self.output_next=stop
        halo=None if self.previous is None else self.previous['image'][-1:].copy()
        self.previous=dict(image=np.array(image,copy=True),map=f,d1=d1,source_start=self.source_end,halo=halo)
        unassisted_stop=self.output_next
        if self.eager:
            stop=max(self.output_next,int(np.ceil(d1-.5)))
            centers=np.arange(self.output_next,stop,dtype=float)+.5
            y=f(centers)-.5-self.source_end
            # Never approximate missing future pixels. Only publish a prefix
            # whose two interpolation taps are already in the current image.
            missing=np.flatnonzero(y > h-1)
            safe_stop=self.output_next+(int(missing[0]) if len(missing) else len(y))
            unassisted_stop=safe_stop
            prefix=self._render(self.previous,self.output_next,safe_stop)
            if prefix is not None:
                result=prefix if result is None else np.concatenate([result,prefix],axis=0)
            self.output_next=safe_stop
        self.origin=origin;self.source_end+=h;self.last_slope=slope;self.last_end=end;self.dpi=dpi
        return result,dict(machine_start=start,machine_end=end,encoder_units_per_print_row=self.units,
            mapped_y0=d0,mapped_y1=d1,source_y1=self.source_end,held_source_rows=h,
            derivative_min=float(derivative.min()),derivative_max=float(derivative.max()),
            published_stop=self.output_next,
            held_print_rows=max(0,int(np.ceil(d1-.5))-self.output_next),
            unassisted_stop=unassisted_stop,
            mapping='causal_C1_machine_Y; X identity; safe-prefix' if self.eager else 'causal_C1_machine_Y; X identity; one-frame hold')
