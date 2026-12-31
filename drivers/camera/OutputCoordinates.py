"""Causal output-coordinate bridge. Engineering policy, not head extrinsics.

Registration remains untouched. The output crop removes cumulative registration
translation with a C2 transition between passes; no learned drift slope or legacy
calibration is used. A flatter C2 transition can distribute a larger change
within the same shear limit while preserving both endpoints.
"""
import numpy as np


class ContinuousMachineAnchor:
    def __init__(self, max_shear=0.01):
        if not np.isfinite(max_shear) or max_shear <= 0:
            raise ValueError('max_shear must be finite and positive')
        self.max_shear = float(max_shear)
        self.reset()

    def reset(self):
        self.anchor = None
        self.previous = 0.0

    def rows(self, compensation, height):
        value = float(compensation)
        if not np.isfinite(value) or int(height) != height or height <= 0:
            raise ValueError('finite compensation and positive integer height required')
        anchor = value if self.anchor is None else self.anchor
        target = value - anchor
        start = self.previous
        delta = target - start
        max_delta = self.max_shear * height / (1.875 * 0.75)
        slew_limited = False
        if abs(delta) > max_delta:
            if abs(delta) > 15.0:
                flat_shear = 1.875 * 0.75 * abs(delta) / height
                raise ValueError(f'output coordinate jump requires shear {flat_shear:.6f} even with the flatter transition, '
                                 f'exceeds {self.max_shear:.6f}')
            # Spread a bounded one-off jump (e.g. startup MSP jump on 4pass) across consecutive bands
            # while strictly obeying max_shear and keeping seam continuity exact.
            delta = float(np.copysign(max_delta, delta))
            target = start + delta
            slew_limited = True
        nominal_shear = 1.875 * abs(delta) / height
        shear = nominal_shear
        mix = 0.0
        if nominal_shear > self.max_shear:
            # Both curves peak at t=1/2. Their maximum derivatives are
            # 15/8 and 45/32, so the flatter curve needs 3/4 of the shear.
            flat_shear = nominal_shear * 0.75
            mix = min(1.0, (nominal_shear - self.max_shear) / max(nominal_shear - flat_shear, 1e-12))
            shear = self.max_shear
        t = np.arange(int(height), dtype=np.float64) / height
        weight = t*t*t*(10+t*(-15+6*t))
        if mix:
            # Integral of (45/32)*(1-(2*t-1)**4)**2, with zero first
            # and second derivatives at both ends and the same endpoints.
            u = 2*t-1
            u4 = (u*u)*(u*u)
            flat = 0.5 + (45/64)*u*(1 + u4*(-2/5 + u4/9))
            flat[0] = 0.0
            weight += mix*(flat-weight)
        shifts = start + delta*weight
        self.anchor = anchor
        self.previous = target
        singular_max = (np.sqrt(shear*shear+4)+shear)/2
        return shifts.astype(np.float32), dict(start_shift_px=start, end_shift_px=target,
            anchor_compensation_px=anchor, max_shear=shear,
            nominal_shear=nominal_shear, transition_mix=mix,
            jacobian_determinant=1.0, max_principal_stretch=singular_max,
            min_principal_stretch=1/singular_max, max_nominal_position_lag_px=abs(delta))
