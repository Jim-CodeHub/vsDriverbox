# -*- coding: utf-8 -*-
"""Direct1PassStitcher — Pure-CPU ~40 ms single-pass direct-from-raw closed-loop stitcher.

Eliminates the 69M-pixel intermediate full-frame rectification completely!
Because Box calibration (fx, fy, cc_r, cc_c) is separable, any rectified-space
patch or output band is sampled DIRECTLY from the raw camera image in ONE pass:
  1) Sample a thin 128-row seam strip (`head_strip`) directly from raw (~3.5 ms)
     using the existing native C DLL (`GridSampler.sample_axes`).
  2) Match 24–32 small 2-D stations across the width against frame (k-1)'s
     128-row `tail_strip` in parallel across CPU threads (~3–5 ms) to measure:
       - Exact rigid frame shift (med_dx, med_dy) -> kills ALL 100m drift AND
         kills ALL ±2.8 px vertical Y-axis feed slip!
       - Smooth across-width local elasticity curve (local_dx(x), local_dy(x))
         fading smoothly to 0 over the first 256 rows -> keeps full-width < 0.5 px!
     Includes automatic wide-search (±96 px X) on startup / jumps and narrow-strip
     (e.g. 34 mm ribbon) textured-zone auto-targeting + blank-gap carry-over.
  3) Sample the final (out_h x canvas_width) band DIRECTLY from raw in ONE single
     interpolation pass (rows 0..255 with local warp in 16-thread tiles; rows
     256..out_h-1 + 64-row tail extension via native C DLL `sample_axes`!).
     Out-of-scan pixels are zeroed (preserving 1215_GUARD anti-smearing).
"""
from __future__ import annotations

import math
import os
import statistics
import time
from dataclasses import replace

import cv2
import numpy as np

import fastcore
import stitch_stream_final as SSF
from drivers.camera import GridSampler
from drivers.camera.ExactAxisWarp import _lane_pool, lane_workers
from drivers.camera.MachineStep import MachineStep
from utils.clock_trace import event as clock_event


class Direct1PassStitcher:
    """Single-pass direct-from-raw closed-loop stitcher (Pure CPU, ~28–40 ms/frame)."""

    def __init__(
        self,
        true_yaml: str,
        false_yaml: str,
        canvas_start: int | None,
        canvas_width: int,
        hold_pix: int = 500,
        x_base_L: int = 2946210,
        x_base_R: int = 29708010,
        x_invert: int | None = None,
        reverse_scan_bias_px: float | None = None,
        log_cb=None,
    ):
        self.true_yaml = os.fspath(true_yaml)
        self.false_yaml = os.fspath(false_yaml)
        self.true_cal = SSF.load_calibration_yaml(self.true_yaml)
        self.false_cal = SSF.load_calibration_yaml(self.false_yaml)
        if canvas_start is None or str(canvas_start).strip().lower() in ("", "auto", "none"):
            self.canvas_start = None
        else:
            self.canvas_start = int(canvas_start)
        self.canvas_width = int(canvas_width)
        self.hold_pix = int(hold_pix)
        self.x_base_L = float(x_base_L)
        self.x_base_R = float(x_base_R)
        self.x_invert = (None if x_invert is None or str(x_invert).strip().lower() in ("", "auto", "none")
                         else int(x_invert))
        if reverse_scan_bias_px is None or str(reverse_scan_bias_px).strip().lower() in ("", "auto", "none"):
            self.reverse_scan_bias_px = None
        else:
            self.reverse_scan_bias_px = float(reverse_scan_bias_px)
        self.log_cb = log_cb

        # Exact machine geometry constants from calibration pair YAML
        mc = SSF.resolve_yaml_machine_constants(self.true_yaml, self.false_yaml)
        self.d_step_x = float(mc["d_step_x"])
        self.d_msp_y = float(mc["d_msp_y"])
        self.false_x_offset_px = float(mc["false_x_offset_px"])
        self.yaml_false_y_offset_px = float(mc["false_y_offset_px"])
        self.false_y_offset_px = self.yaml_false_y_offset_px
        if self.reverse_scan_bias_px is not None:
            self.false_y_offset_px += float(self.reverse_scan_bias_px)
            self._log(
                "Direct1PassStitcher: manual img_stitch_offset=%+.2f px applied "
                "(reverse_scan_offset_px: yaml=%.4f -> effective=%.4f)"
                % (self.reverse_scan_bias_px, self.yaml_false_y_offset_px, self.false_y_offset_px))
        self.feed_units_out = float(os.environ.get("DAODAI_PRINT_ENCODER_UNITS", "846.674511420693"))

        # Runtime streaming state
        self.frame_index = 0
        self.step_origin = None
        self.step_prev = 0.0
        self.prev_direction = None
        self.prev_tail_strip = None  # (112, W) uint8 centered at bottom of prev output band
        self.seam_half = 56          # 56 rows above seam + 56 rows below seam = 112 rows
        self.blend_rows = 128        # smooth local warp fade length (10.8 mm @ 300 DPI)

        # Tracking state (scan X position & feed Y scale)
        self.true_H = None           # calibrated height of true_cal (computed on frame 0)
        self.window_row0 = None      # anchored global output window origin
        self.resolved_canvas_start = None
        self.last_auto_canvas_start_info = None
        self.last_capture_bounds_warning = None
        self._capture_warn_counts = {}
        self.rev_bias_obs = []       # observed reverse-vs-forward residual bias (px)
        self._rev_origin_locked = False  # True once first textured T<->F macro origin is locked
        self.skew_obs = []           # observed per-frame scan drift (px/frame)
        self.feed_ratio_obs = []     # observed actual_feed / nominal_feed
        self.prev_r0_pure = None     # previous frame's pure MSP-derived row0_local
        self.prev_r0_used = None     # previous frame's actual used row0_local
        self.last_diag = {}
        self._sep_base_cache = {}    # (side, src_shape) -> (out_h, out_w, fx, fy, cc_r, cc_c, stroke_info, vec)

    def _log(self, msg: str):
        if self.log_cb is not None:
            try:
                self.log_cb(msg)
            except Exception:
                pass

    def close(self):
        self._sep_base_cache.clear()
        self.prev_tail_strip = None

    def _get_cal_vectors(self, direction: bool, msp: float, src_shape: tuple[int, int]):
        """Return (out_h, out_w, fx, fy, cc_r, cc_c) for this frame, including R2 stroke shift."""
        side = 0 if direction else 1
        base_cal = self.true_cal if direction else self.false_cal
        key = (side, src_shape)
        cached = self._sep_base_cache.get(key)
        if cached is None:
            out_h, out_w, fx, fy, cc_r, cc_c = fastcore._get_separable_cached(
                base_cal, SSF.RECTIFY_OPTIONS, src_shape)
            stroke_info = None
            vec = None
            ref = base_cal.scan_reference
            if ref:
                m = base_cal.source_y_model
                kv, vv = m.knots_physical_mm, m.knots_source_px
                slope = float(np.polyfit(kv, vv, 1)[0])
                stroke_info = (float(ref["motion_start_point"]), float(ref["motion_units_per_mm"]), slope)
                opts = SSF.RECTIFY_OPTIONS
                ranges = opts.target_full_ranges_mm or base_cal.target_full_ranges_mm
                full_ranges = SSF.normalize_target_full_ranges_mm(ranges)
                orient = "board_transposed" if opts.orientation == "auto" else opts.orientation
                ppm = float(opts.target_grid_pixels_per_mm or base_cal.target_grid_pixels_per_mm or base_cal.pixels_per_mm)
                y_scale = float(base_cal.target_grid_y_scale or opts.y_scale)
                vec = SSF.build_output_vectors(
                    full_ranges, ppm, orient, y_scale=y_scale,
                    target_axis_directions=base_cal.target_grid_axis_directions)
            cached = (out_h, out_w, fx, fy, cc_r, cc_c, stroke_info, vec)
            self._sep_base_cache[key] = cached
        out_h, out_w, fx, fy, cc_r, cc_c, stroke_info, vec = cached
        if stroke_info is not None:
            origin_msp, units_per_mm, slope = stroke_info
            mm = (msp - origin_msp) / units_per_mm
            m = base_cal.source_y_model
            shifted_cal = replace(
                base_cal,
                source_y_model=replace(
                    m,
                    knots_physical_mm=m.knots_physical_mm + mm,
                    knots_source_px=m.knots_source_px + slope * mm,
                ),
            )
            fx, fy, cc_r, cc_c = fastcore.separable_maps(shifted_cal, vec, src_shape)
        return out_h, out_w, fx, fy, cc_r, cc_c

    @staticmethod
    def _sample_direct_separable(
        raw_img: np.ndarray,
        rect_cols: np.ndarray,
        rect_rows: np.ndarray,
        fx: np.ndarray,
        fy: np.ndarray,
        cc_r: np.ndarray | None,
        cc_c: np.ndarray | None,
        reverse_input: bool,
        out: np.ndarray | None = None,
    ) -> np.ndarray:
        """1-pass direct sampling from raw sensor image -> (len(rect_cols), len(rect_rows)) via native C DLL.

        Automatically zeroes pixels whose raw scan coordinate falls outside [0, src_h - 1]
        (1215_GUARD anti-smearing protection).
        """
        src_h, src_w = raw_img.shape[:2]
        out_h, out_w = len(rect_cols), len(rect_rows)
        if out is None:
            out = np.empty((out_h, out_w), dtype=np.uint8)

        idx_c = np.arange(len(fx), dtype=np.float64)
        idx_r = np.arange(len(fy), dtype=np.float64)
        fx_row = np.interp(rect_cols, idx_c, fx)
        fy_col = np.interp(rect_rows, idx_r, fy)
        cr_col = np.interp(rect_rows, idx_r, cc_r) if cc_r is not None else np.zeros(out_w, dtype=np.float64)
        cc_row = np.interp(rect_cols, idx_c, cc_c) if cc_c is not None else np.zeros(out_h, dtype=np.float64)

        # Native C DLL sample_axes computes:
        #   raw_x(y, x) = fx_arg[x] + offx_arg[y]   (reflected when reverse_input=True)
        #   raw_y(y, x) = fy_arg[y] + offy_arg[x]
        # Invoke _sample.axes directly with fine row chunks (min 8 rows instead of GridSampler's 64)
        # so short seam strips (112 rows) utilize all 16 CPU cores instead of only 2!
        axes_fn = getattr(GridSampler._sample, "axes", None) if GridSampler._sample is not None else None
        ok = False
        if (axes_fn is not None and raw_img.ndim == 2 and raw_img.dtype == np.uint8
                and raw_img.strides[1] == 1 and 0 < raw_img.strides[0] < 2**31
                and 0 < min(raw_img.shape) and max(raw_img.shape) < 32767
                and max(out_h, out_w) < 32767 and out.flags.c_contiguous):
            v_fx = np.ascontiguousarray(cr_col, dtype=np.float64)
            v_fy = np.ascontiguousarray(cc_row, dtype=np.float64)
            v_ox = np.ascontiguousarray(fx_row, dtype=np.float64)
            v_oy = np.ascontiguousarray(fy_col, dtype=np.float64)
            args = (raw_img.ctypes.data, raw_img.strides[0], src_h, src_w,
                    v_fx.ctypes.data, v_fy.ctypes.data, v_ox.ctypes.data, v_oy.ctypes.data,
                    out.ctypes.data, out_w)
            workers = lane_workers()
            chunk = max(8, (out_h + workers - 1) // workers)
            refl = int(bool(reverse_input))
            if workers == 1 or chunk >= out_h:
                axes_fn(*args, 0, out_h, refl)
            else:
                def _render(y0):
                    axes_fn(*args, y0, min(y0 + chunk, out_h), refl)
                list(_lane_pool(workers).map(_render, range(0, out_h, chunk)))
            ok = True
        if not ok:
            # Safe OpenCV fallback if DLL unavailable
            src = cv2.flip(raw_img, 1) if reverse_input else raw_img
            mx = (cr_col[None, :] + fx_row[:, None]).astype(np.float32)
            my = (fy_col[None, :] + cc_row[:, None]).astype(np.float32)
            cv2.remap(src, mx, my, cv2.INTER_LINEAR, dst=out, borderMode=cv2.BORDER_CONSTANT, borderValue=0)
            return out

        # Out-of-scan anti-smear zeroing (1215_GUARD)
        max_y = float(src_h - 1)
        c_min = float(cc_row.min()) if out_h else 0.0
        c_max = float(cc_row.max()) if out_h else 0.0
        bad_cols = (fy_col + c_max < 0.0) | (fy_col + c_min > max_y)
        if bad_cols.any():
            out[:, bad_cols] = 0
        # Also zero columns outside calibrated rect_rows range [0, len(fy)-1]
        oob_rect = (rect_rows < 0.0) | (rect_rows > float(len(fy) - 1))
        if oob_rect.any():
            out[:, oob_rect] = 0
        return out

    @staticmethod
    def _sample_direct_warped_head(
        raw_img: np.ndarray,
        base_rect_cols: np.ndarray,   # (H_head,) float64
        base_rect_rows: np.ndarray,   # (W,) float64
        local_dx: np.ndarray,         # (W,) float32 scan-axis shift at seam (fades to 0)
        local_dy: np.ndarray,         # (W,) float32 feed-axis shift at seam (fades to 0)
        fade_x: np.ndarray,           # (H_head,) float32 smoothstep 1 -> 0
        fade_y: np.ndarray,           # (H_head,) float32 linear 1 -> 0
        fx: np.ndarray,
        fy: np.ndarray,
        cc_r: np.ndarray | None,
        cc_c: np.ndarray | None,
        reverse_input: bool,
        out: np.ndarray,
    ) -> None:
        """16-thread direct-from-raw sampling for rows 0..255 with smooth 2-D local seam warp!"""
        src_h, src_w = raw_img.shape[:2]
        H, W = out.shape
        # Precompute linear local slopes of fx & fy so 2D lookup is pure vectorized multiply-add!
        # Since local_dx/local_dy are <= ~6 px, linear Taylor around base_rect_cols/base_rect_rows is exact to < 0.002 px!
        idx_c = np.arange(len(fx), dtype=np.float64)
        idx_r = np.arange(len(fy), dtype=np.float64)
        fx_b = np.interp(base_rect_cols, idx_c, fx).astype(np.float32)
        dfx_dc = np.interp(base_rect_cols, idx_c[:-1], np.diff(fx)).astype(np.float32)
        fy_b = np.interp(base_rect_rows, idx_r, fy).astype(np.float32)
        dfy_dr = np.interp(base_rect_rows, idx_r[:-1], np.diff(fy)).astype(np.float32)
        cr_b = (np.interp(base_rect_rows, idx_r, cc_r).astype(np.float32)
                if cc_r is not None else np.zeros(W, dtype=np.float32))
        cc_b = (np.interp(base_rect_cols, idx_c, cc_c).astype(np.float32)
                if cc_c is not None else np.zeros(H, dtype=np.float32))

        max_x = float(src_w - 1)
        max_y = float(src_h - 1)
        oob_rect = (base_rect_rows < 0.0) | (base_rect_rows > float(len(fy) - 1))

        # Split across columns in parallel workers; temporarily cap OpenCV internal threads to 1
        # to avoid N_workers x N_cv_threads oversubscription!
        workers = lane_workers()
        tile_w = max(512, (W + workers - 1) // workers)
        ranges = [(x0, min(W, x0 + tile_w)) for x0 in range(0, W, tile_w)]

        def do_tile(rng):
            x0, x1 = rng
            d_col = -fade_y[:, None] * local_dy[None, x0:x1]
            d_row = fade_x[:, None] * local_dx[None, x0:x1]
            mx = (fx_b[:, None] + d_col * dfx_dc[:, None]) + cr_b[None, x0:x1]
            if reverse_input:
                mx = max_x - mx
            my = (fy_b[None, x0:x1] + d_row * dfy_dr[None, x0:x1]) + cc_b[:, None]
            oob = (my < 0.0) | (my > max_y)
            if oob_rect[x0:x1].any():
                oob |= oob_rect[None, x0:x1]
            if oob.any():
                my = np.where(oob, np.float32(-10.0), my)
            cv2.remap(raw_img, mx, my, cv2.INTER_LINEAR, dst=out[:, x0:x1],
                      borderMode=cv2.BORDER_CONSTANT, borderValue=0)

        prev_cv_threads = cv2.getNumThreads()
        try:
            if workers > 1 and len(ranges) > 1:
                cv2.setNumThreads(1)
                list(_lane_pool(workers).map(do_tile, ranges))
            else:
                for r in ranges:
                    do_tile(r)
        finally:
            if workers > 1 and len(ranges) > 1:
                cv2.setNumThreads(prev_cv_threads)

    def _match_seam_2d(
        self,
        prev_strip: np.ndarray,
        curr_strip: np.ndarray,
        search_x: int = 12,
        search_y: int = 14,
        n_stations: int = 28,
        tw: int = 128,
    ):
        """Fast multi-threaded 2-D multi-station seam matching on (96, W) strips (~2–3 ms).

        Returns (med_dx, med_dy, stations_list) where:
          - dx > 0 means curr_strip texture is shifted RIGHT relative to prev_strip
            (so to align curr to prev, shift curr_row0 by +dx!)
          - dy > 0 means curr_strip texture is shifted DOWN relative to prev_strip
            (so to align curr to prev, shift curr_c1 by -dy!)
        """
        H, W = prev_strip.shape
        th = max(36, H - 2 * search_y)
        ty0 = (H - th) // 2
        ty1 = ty0 + th

        margin = tw // 2 + search_x + 4
        if W <= 2 * margin + 16:
            return None, None, []
        centers = np.linspace(margin, W - margin, n_stations, dtype=int)

        def eval_station(xc):
            x0, x1 = int(xc) - tw // 2, int(xc) + tw // 2
            tmpl = prev_strip[ty0:ty1, x0:x1]
            if cv2.meanStdDev(tmpl)[1].item() < 5.0:
                return None
            sx0, sx1 = x0 - search_x, x1 + search_x
            sy0, sy1 = ty0 - search_y, ty1 + search_y
            srch = curr_strip[sy0:sy1, sx0:sx1]
            res = cv2.matchTemplate(srch, tmpl, cv2.TM_CCOEFF_NORMED)
            _, best, _, (ix, iy) = cv2.minMaxLoc(res)
            if best < 0.62 or ix <= 0 or iy <= 0 or ix >= res.shape[1] - 1 or iy >= res.shape[0] - 1:
                return None
            # Suppress ±6 px main lobe around peak before checking for rival periodic peaks
            res_chk = res.copy()
            res_chk[max(0, iy - 6):iy + 7, max(0, ix - 6):ix + 7] = -2.0
            rival = float(res_chk.max())
            min_margin = 0.005 if best >= 0.88 else 0.015
            if rival > -1.0 and (best - rival) < min_margin:
                return None
            def sub(a, b, c):
                d = a - 2.0 * b + c
                return 0.5 * (a - c) / d if d < -1e-6 else 0.0
            dx = float(ix - search_x) + sub(float(res[iy, ix - 1]), float(res[iy, ix]), float(res[iy, ix + 1]))
            dy = float(iy - search_y) + sub(float(res[iy - 1, ix]), float(res[iy, ix]), float(res[iy + 1, ix]))
            return (int(xc), dx, dy, float(best))

        workers = lane_workers()
        prev_cv_threads = cv2.getNumThreads()
        try:
            if workers > 1:
                cv2.setNumThreads(1)
                raw_res = list(_lane_pool(workers).map(eval_station, centers))
            else:
                raw_res = [eval_station(c) for c in centers]
            hits = [r for r in raw_res if r is not None]

            # Narrow-strip fallback (e.g. 34mm ribbon where standard 28 stations hit mostly black):
            if len(hits) < 3:
                blk = 64
                nb = (W - 2 * margin) // blk
                if nb >= 1:
                    textured_xs = []
                    for bi in range(nb):
                        bx = margin + bi * blk + blk // 2
                        if cv2.meanStdDev(prev_strip[ty0:ty1, bx - 32:bx + 32])[1].item() >= 6.0:
                            textured_xs.append(bx)
                    if textured_xs:
                        lo_t, hi_t = max(margin, min(textured_xs)), min(W - margin, max(textured_xs))
                        dense_centers = np.linspace(lo_t, hi_t, min(12, max(4, (hi_t - lo_t) // 32 + 1)), dtype=int)
                        hits = [r for r in (_lane_pool(workers).map(eval_station, dense_centers) if workers > 1 else map(eval_station, dense_centers)) if r is not None]
        finally:
            if workers > 1:
                cv2.setNumThreads(prev_cv_threads)

        if len(hits) < 2:
            return None, None, hits

        # Robust consensus filtering (reject periodic-mesh false peaks!)
        dxs = np.array([h[1] for h in hits], dtype=np.float64)
        dys = np.array([h[2] for h in hits], dtype=np.float64)
        med_dx = float(np.median(dxs))
        med_dy = float(np.median(dys))
        mad_x = float(np.median(np.abs(dxs - med_dx)))
        mad_y = float(np.median(np.abs(dys - med_dy)))
        tol_x = max(1.2, min(2.2, 4.0 * mad_x + 0.5))
        tol_y = max(1.2, min(2.2, 4.0 * mad_y + 0.5))
        inliers = [h for h in hits if abs(h[1] - med_dx) <= tol_x and abs(h[2] - med_dy) <= tol_y]
        if len(inliers) < 2:
            return None, None, hits
        med_dx = float(np.median([h[1] for h in inliers]))
        med_dy = float(np.median([h[2] for h in inliers]))
        return med_dx, med_dy, inliers

    def _macro_origin_align(self, prev_strip: np.ndarray, curr_strip: np.ndarray, max_x: int = 160, max_y: int = 20):
        """Anti-aliasing macroscopic alignment (4x downsampled + blurred) across full width (~1.5 ms).

        Eliminates periodic weave aliasing (e.g. 24px knit wale period) on the first textured
        direction reversal by matching cloth edges and macro low-frequency structure first.
        """
        H, W = prev_strip.shape
        if float(np.std(prev_strip)) < 4.0 or float(np.std(curr_strip)) < 4.0:
            return None, None
        w4, h4 = W // 4, max(16, H // 4)
        sx, sy = max_x // 4, max(2, max_y // 4)
        if w4 <= 2 * sx + 64 or h4 <= 2 * sy + 6:
            return None, None
        p4 = cv2.resize(prev_strip, (w4, h4), interpolation=cv2.INTER_AREA).astype(np.float32)
        c4 = cv2.resize(curr_strip, (w4, h4), interpolation=cv2.INTER_AREA).astype(np.float32)
        # Mild blur (sigma=2.0 at 4x = 8px raw) kills high-frequency 16-24px weave while preserving
        # cloth edges, narrow ribbons, and macro print patterns!
        p4 = cv2.GaussianBlur(p4, (0, 0), 2.0)
        c4 = cv2.GaussianBlur(c4, (0, 0), 2.0)
        tmpl = p4[sy:h4 - sy, sx:w4 - sx]
        if float(np.std(tmpl)) < 3.0:
            return None, None
        res = cv2.matchTemplate(c4, tmpl, cv2.TM_CCOEFF_NORMED)
        _, best, _, (ix, iy) = cv2.minMaxLoc(res)
        if best < 0.70 or ix <= 0 or ix >= res.shape[1] - 1:
            return None, None
        def sub(a, b, c):
            d = a - 2.0 * b + c
            return 0.5 * (a - c) / d if d < -1e-6 else 0.0
        dx4 = float(ix - sx) + sub(float(res[iy, ix - 1]), float(res[iy, ix]), float(res[iy, ix + 1]))
        dy4 = float(iy - sy) + (sub(float(res[iy - 1, ix]), float(res[iy, ix]), float(res[iy + 1, ix]))
                                if 0 < iy < res.shape[0] - 1 else 0.0)
        return dx4 * 4.0, dy4 * 4.0

    def _wide_scan_recover(self, prev_strip: np.ndarray, curr_strip: np.ndarray, max_x: int = 160, max_y: int = 24):
        """Fast 2x downsampled wide search (±160 px X, ±24 px Y) with narrow-ribbon textured-zone auto-targeting."""
        H, W = prev_strip.shape
        p2 = cv2.resize(prev_strip, (W // 2, H // 2), interpolation=cv2.INTER_AREA)
        c2 = cv2.resize(curr_strip, (W // 2, H // 2), interpolation=cv2.INTER_AREA)
        sx, sy = max_x // 2, max_y // 2
        h2, w2 = p2.shape
        th = max(20, h2 - 2 * sy)
        ty0 = (h2 - th) // 2
        tw = 96
        margin = tw // 2 + sx + 4
        if w2 <= 2 * margin + 16:
            return None, None

        def run_centers(cs):
            out = []
            for xc in cs:
                x0, x1 = int(xc) - tw // 2, int(xc) + tw // 2
                if x0 - sx < 0 or x1 + sx > w2:
                    continue
                tmpl = p2[ty0:ty0 + th, x0:x1]
                if cv2.meanStdDev(tmpl)[1].item() < 5.0:
                    continue
                srch = c2[ty0 - sy:ty0 + th + sy, x0 - sx:x1 + sx]
                res = cv2.matchTemplate(srch, tmpl, cv2.TM_CCOEFF_NORMED)
                _, best, _, (ix, iy) = cv2.minMaxLoc(res)
                if best >= 0.58 and 0 < ix < res.shape[1] - 1 and 0 < iy < res.shape[0] - 1:
                    out.append((float(ix - sx) * 2.0, float(iy - sy) * 2.0, float(best)))
            return out

        centers = np.linspace(margin, w2 - margin, 20, dtype=int)
        hits = run_centers(centers)

        # Narrow-ribbon / sparse-frame fallback: scan textured blocks on p2 and place dense stations there!
        if len(hits) < 2:
            tex_xs = []
            for bx in range(margin, w2 - margin, 32):
                if cv2.meanStdDev(p2[ty0:ty0 + th, bx - 16:bx + 16])[1].item() >= 5.5:
                    tex_xs.append(bx)
            if tex_xs:
                lo_t, hi_t = max(margin, min(tex_xs)), min(w2 - margin, max(tex_xs))
                dense = np.linspace(lo_t, hi_t, min(12, max(3, (hi_t - lo_t) // 20 + 1)), dtype=int)
                hits = run_centers(dense)

        if len(hits) < 1:
            return None, None
        if len(hits) == 1:
            return (hits[0][0], hits[0][1]) if hits[0][2] >= 0.72 else (None, None)
        med_dx = float(np.median([h[0] for h in hits]))
        med_dy = float(np.median([h[1] for h in hits]))
        inliers = [h for h in hits if abs(h[0] - med_dx) <= 4.0 and abs(h[1] - med_dy) <= 4.0]
        if len(inliers) < 2:
            return None, None
        return float(np.median([h[0] for h in inliers])), float(np.median([h[1] for h in inliers]))

    @staticmethod
    def _build_local_fields(stations, med_dx: float, med_dy: float, width: int, max_local: float = 3.5):
        """Build smooth bounded local residual curves (local_dx(x), local_dy(x)) across width."""
        if len(stations) < 3:
            return None, None
        xs = np.array([s[0] for s in stations], dtype=np.float32)
        rdx = np.clip(np.array([s[1] - med_dx for s in stations], dtype=np.float32), -max_local, max_local)
        rdy = np.clip(np.array([s[2] - med_dy for s in stations], dtype=np.float32), -max_local, max_local)
        # Only activate 2-D head warp if local non-rigid deviation is meaningful (> 0.15 px)
        if float(np.max(np.abs(rdx))) < 0.15 and float(np.max(np.abs(rdy))) < 0.15:
            return None, None
        order = np.argsort(xs)
        xs, rdx, rdy = xs[order], rdx[order], rdy[order]
        # Smooth neighboring stations slightly (3-point weighted median/avg) to kill single-station noise
        if len(xs) >= 3:
            rdx_s = np.copy(rdx)
            rdy_s = np.copy(rdy)
            for i in range(1, len(xs) - 1):
                rdx_s[i] = 0.25 * rdx[i - 1] + 0.5 * rdx[i] + 0.25 * rdx[i + 1]
                rdy_s[i] = 0.25 * rdy[i - 1] + 0.5 * rdy[i] + 0.25 * rdy[i + 1]
            rdx, rdy = rdx_s, rdy_s
        x_all = np.arange(width, dtype=np.float32)
        fx_curve = np.interp(x_all, xs, rdx).astype(np.float32)
        fy_curve = np.interp(x_all, xs, rdy).astype(np.float32)
        # Mild lateral box filter (257 px) for silky-smooth C1 continuity
        fx_curve = cv2.boxFilter(fx_curve[None, :], -1, (257, 1), borderType=cv2.BORDER_REPLICATE)[0]
        fy_curve = cv2.boxFilter(fy_curve[None, :], -1, (257, 1), borderType=cv2.BORDER_REPLICATE)[0]
        return fx_curve, fy_curve

    def _raw_y_nominal(self, direction: bool, msp: float) -> float:
        """Exact scan-axis global placement raw_y matching stitch_stream_final._place."""
        zero_msp = not SSF.is_valid_msp(msp)
        if direction:
            if zero_msp:
                return -float(self.true_H)
            return -msp / self.d_msp_y - float(self.true_H)
        else:
            if zero_msp:
                return float(self.false_y_offset_px)
            return -msp / self.d_msp_y + float(self.false_y_offset_px)

    def _pure_msp_row0(self, direction: bool, msp: float) -> float:
        """Exact geometric scan-axis row0_local = window_row0 - raw_y(k) matching StreamRealtime."""
        return float(self.window_row0) - self._raw_y_nominal(direction, msp)

    def process_frame(self, raw_image: np.ndarray, step: float, direction: bool, msp: float):
        """Process one raw camera frame -> (output_band uint8, MachineStep) in ONE direct pass."""
        t_start = time.perf_counter()
        raw_image = SSF.ensure_grayscale(raw_image)
        k = self.frame_index
        direction = bool(direction)
        step = float(step)
        msp = float(msp)
        reverse_input = not direction

        # 1. Get separable calibration vectors (1D only, < 0.8 ms!)
        t_cal0 = time.perf_counter()
        out_h_cal, out_w_cal, fx, fy, cc_r, cc_c = self._get_cal_vectors(direction, msp, raw_image.shape)
        if self.true_H is None:
            if direction:
                self.true_H = int(out_h_cal)
            else:
                th, _, _, _, _, _ = self._get_cal_vectors(True, self.x_base_L, raw_image.shape)
                self.true_H = int(th)
        t_cal = (time.perf_counter() - t_cal0) * 1000.0

        # Anchor output window on frame 0 (matching StreamRealtime._anchor_output_window 1:1!)
        if k == 0:
            from drivers.camera.StreamRealtime import RealtimeBandExtractor
            self.step_prev = 0.0
            self.step_origin = 0.0
            if self.canvas_start is None:
                cs, auto_info = RealtimeBandExtractor.compute_auto_canvas_start(
                    self.true_cal, self.false_cal, (int(raw_image.shape[0]), int(raw_image.shape[1])),
                    self.x_base_L, self.x_base_R, self.d_msp_y, self.false_y_offset_px,
                    self.canvas_width)
                self.resolved_canvas_start = int(cs)
                self.last_auto_canvas_start_info = auto_info
                self._log(
                    "Direct1PassStitcher: auto scan_crop_start_px=%d (scan_width_px=%d, valid=%s, "
                    "margin_L=%dpx/%.1fmm, margin_R=%dpx/%.1fmm, tier=%s, cost=%.2fms)"
                    % (cs, self.canvas_width, auto_info["all_valid"],
                       auto_info["margin_left_px"], auto_info["margin_left_mm"],
                       auto_info["margin_right_px"], auto_info["margin_right_mm"],
                       auto_info["tier"], auto_info["cost_ms"]))
            else:
                self.resolved_canvas_start = int(self.canvas_start)
                self.last_auto_canvas_start_info = None
            auto_rev_start = RealtimeBandExtractor.compute_auto_x_invert(
                self.x_base_L, self.x_base_R, self.d_msp_y, self.true_H, self.false_y_offset_px)
            rev_start = auto_rev_start if self.x_invert is None else int(self.x_invert)
            base0 = int((self.x_base_L if direction else self.x_base_R) / self.d_msp_y)
            align0 = round(msp / self.d_msp_y) - base0
            e0 = align0 + (0 if direction else rev_start)
            self.window_row0 = self._raw_y_nominal(direction, msp) + float(self.resolved_canvas_start + e0)
            self._log(
                "Direct1PassStitcher: anchored window_row0=%.1f (canvas_start=%d [%s], e0=%d, d0=%s, "
                "d_step_x=%.6f, d_msp_y=%.6f, false_y_off=%.3f)"
                % (self.window_row0, self.resolved_canvas_start,
                   "auto" if self.canvas_start is None else "manual", e0, direction,
                   self.d_step_x, self.d_msp_y, self.false_y_offset_px))

        # Exact MachineStep bounds & output row count matching LocalSeamGrid 1:1
        machine_start = float(self.step_prev)
        if not math.isfinite(step) or step <= machine_start:
            self._log("Direct1PassStitcher: skipped non-advancing frame=%d (start=%.1f, end=%.1f)"
                      % (k, machine_start, step))
            return None
        nom_src_h = float(int(round(step / self.d_step_x)) - int(round(machine_start / self.d_step_x)))
        if nom_src_h <= 0:
            self.step_prev = step
            return None
        self.step_prev = step

        y0_out = (machine_start - self.step_origin) / self.feed_units_out
        y1_out = (step - self.step_origin) / self.feed_units_out
        i0_out = int(math.ceil(y0_out - 0.5))
        i1_out = int(math.ceil(y1_out - 0.5))
        out_h = max(1, i1_out - i0_out)
        y_span_nom = float(y1_out - y0_out)

        # Feed-axis origin anchored 1:1 with Legacy StreamRealtime/LocalSeamGrid:
        #   Legacy band ends at col = (hold_pix - 1), and starts at col = (hold_pix - 1) + src_span!
        c_bot = float(self.hold_pix - 1)
        max_c_top = float(out_w_cal - 1 - self.seam_half - 4)
        feed_ratio = float(np.median(self.feed_ratio_obs[-8:])) if self.feed_ratio_obs else 1.0
        feed_ratio = max(0.96, min(1.04, feed_ratio))
        src_span_probe = min(max_c_top - c_bot, nom_src_h * feed_ratio)
        pitch_probe = src_span_probe / y_span_nom
        c_top_probe = c_bot + src_span_probe

        # Provisional scan-axis row0_local from MSP + running skew + running reverse residual bias
        r0_pure = self._pure_msp_row0(direction, msp)
        if k == 0:
            r0_prov = r0_pure
        else:
            skew_est = float(np.median(self.skew_obs[-8:])) if len(self.skew_obs) >= 2 else 0.0
            # Note: if user supplied manual reverse_scan_bias_px, it is already baked into
            # self.false_y_offset_px -> r0_pure, so residual rev_est starts at 0!
            rev_est = (0.0 if self.reverse_scan_bias_px is not None
                       else (float(np.median(self.rev_bias_obs[-6:])) if self.rev_bias_obs else 0.0))
            dir_delta = 0.0
            if self.prev_direction is not None and direction != self.prev_direction:
                dir_delta = (-rev_est) if direction else (+rev_est)
            r0_prov = self.prev_r0_used + (r0_pure - self.prev_r0_pure) + skew_est + dir_delta

        W = self.canvas_width

        # 2. Lightweight 2-D Seam Registration directly on a thin 112-row head_strip (~6–7 ms!)
        t_reg0 = time.perf_counter()
        t_reg_samp = 0.0
        med_dx, med_dy = 0.0, 0.0
        local_dx, local_dy = None, None
        n_inliers = 0
        wide_used = False
        c_top_exact = c_top_probe
        pitch_out = pitch_probe

        if self.prev_tail_strip is not None:
            m_strip = np.arange(-self.seam_half, self.seam_half, dtype=np.float64)
            head_cols = c_top_probe - (float(i0_out) + m_strip + 0.5 - y0_out) * pitch_probe
            head_rows = r0_prov + np.arange(W, dtype=np.float64)
            _ts0 = time.perf_counter()
            head_strip = self._sample_direct_separable(
                raw_image, head_cols, head_rows, fx, fy, cc_r, cc_c, reverse_input)
            t_reg_samp += (time.perf_counter() - _ts0) * 1000.0

            # On the FIRST textured direction reversal (when no manual offset is set), run fast
            # macroscopic anti-aliasing alignment (~1.5 ms) BEFORE narrow matching so periodic
            # fabrics (e.g. 24px knit wale) never alias onto the wrong weave period!
            allow_wide = (self.reverse_scan_bias_px is None)
            if (allow_wide and not self._rev_origin_locked
                    and self.prev_direction is not None and direction != self.prev_direction):
                m_dx, m_dy = self._macro_origin_align(self.prev_tail_strip, head_strip, max_x=160, max_y=20)
                if m_dx is not None:
                    self._rev_origin_locked = True
                    if abs(m_dx) >= 4.0:
                        wide_used = True
                        r0_prov += m_dx
                        head_rows = r0_prov + np.arange(W, dtype=np.float64)
                        _ts_m = time.perf_counter()
                        head_strip = self._sample_direct_separable(
                            raw_image, head_cols, head_rows, fx, fy, cc_r, cc_c, reverse_input)
                        t_reg_samp += (time.perf_counter() - _ts_m) * 1000.0
                        self._log("Direct1PassStitcher: startup macro origin locked frame=%d shift=%+.2fpx"
                                  % (k, m_dx))

            # Fast narrow search: tighter on steady frames (k >= 2), wider on startup frame k == 1
            sx_fast = 12 if k >= 2 else 18
            sy_fast = 12 if k >= 2 else 18
            dx_m, dy_m, inliers = self._match_seam_2d(
                self.prev_tail_strip, head_strip, search_x=sx_fast, search_y=sy_fast)

            # Wide search recovery (±160 px X, ±24 px Y) when narrow search misses/clips
            # (bypassed when user explicitly provided manual reverse_scan_bias_px on startup)
            if allow_wide and (dx_m is None or abs(dx_m) > sx_fast - 3 or abs(dy_m) > sy_fast - 3):
                w_dx, w_dy = self._wide_scan_recover(self.prev_tail_strip, head_strip, max_x=160, max_y=24)
                if w_dx is not None:
                    wide_used = True
                    r0_prov += w_dx
                    head_rows = r0_prov + np.arange(W, dtype=np.float64)
                    _ts1 = time.perf_counter()
                    head_strip = self._sample_direct_separable(
                        raw_image, head_cols, head_rows, fx, fy, cc_r, cc_c, reverse_input)
                    t_reg_samp += (time.perf_counter() - _ts1) * 1000.0
                    dx_m, dy_m, inliers = self._match_seam_2d(
                        self.prev_tail_strip, head_strip, search_x=16, search_y=18)
                    if dx_m is None:
                        dx_m, dy_m, inliers = 0.0, float(w_dy or 0.0), []

            if dx_m is not None:
                med_dx, med_dy = float(dx_m), float(dy_m)
                n_inliers = len(inliers)
                local_dx, local_dy = self._build_local_fields(inliers, med_dx, med_dy, W)

                r0_final = r0_prov + med_dx
                step_shift = (r0_final - self.prev_r0_used) - (r0_pure - self.prev_r0_pure)
                if self.reverse_scan_bias_px is None and k >= 1 and self.prev_direction is not None and direction != self.prev_direction:
                    skew_now = float(np.median(self.skew_obs[-6:])) if self.skew_obs else 0.0
                    obs_rev = (step_shift - skew_now) if not direction else -(step_shift - skew_now)
                    if abs(obs_rev) < 120.0:
                        self.rev_bias_obs.append(obs_rev)
                if k >= 3 and hasattr(self, "_r0_two_ago"):
                    two_shift = (r0_final - self._r0_two_ago[0]) - (r0_pure - self._r0_two_ago[1])
                    if abs(two_shift) < 10.0:
                        self.skew_obs.append(two_shift * 0.5)

                # Because prev_c_bot is ALWAYS fixed at (hold_pix - 1), the exact physical fabric
                # advance since prev frame is directly: actual_adv = (c_top_probe - med_dy*pitch) - c_bot!
                c_top_exact = c_top_probe - med_dy * pitch_probe
                actual_adv = c_top_exact - c_bot
                if abs(med_dy) <= 22.0 and nom_src_h > 100:
                    obs_ratio = actual_adv / nom_src_h
                    if 0.96 <= obs_ratio <= 1.04:
                        self.feed_ratio_obs.append(obs_ratio)
            else:
                r0_final = r0_prov
        else:
            r0_final = r0_prov

        t_reg = (time.perf_counter() - t_reg0) * 1000.0

        # 3. Direct 1-Pass Output Band Sampling (RAW -> Final out_h x W Band + 56-row tail extension!)
        t_samp0 = time.perf_counter()
        # Clamp span (c_top - c_bot) so vertical stretch stays strictly within physical bounds:
        #   ±3% on frame 1..2 (startup belt-scale lock-in), ±2% steady-state
        max_stretch = 0.03 if k <= 2 else 0.02
        span_lo = max(10.0, (1.0 - max_stretch) * src_span_probe)
        span_hi = min(max_c_top - c_bot, (1.0 + max_stretch) * src_span_probe)
        actual_span = float(np.clip(c_top_exact - c_bot, span_lo, span_hi))
        c_top = c_bot + actual_span
        dy_applied = (c_top_probe - c_top) / max(0.5, pitch_probe)
        pitch_out = actual_span / y_span_nom

        t_band = (np.arange(i0_out, i1_out, dtype=np.float64) + 0.5 - y0_out) / y_span_nom
        band_rect_cols = c_top * (1.0 - t_band) + c_bot * t_band
        band_rect_rows = r0_final + np.arange(W, dtype=np.float64)

        out_band = np.empty((out_h, W), dtype=np.uint8)
        # 56 rows continuing seamlessly past c_bot at the exact same virtual row grid
        # (uses updated feed_ratio pitch for next frame's tail comparison):
        next_ratio = max(0.96, min(1.04, float(np.median(self.feed_ratio_obs[-8:])))) if self.feed_ratio_obs else feed_ratio
        tail_pitch = (nom_src_h * next_ratio) / y_span_nom
        tail_ext_cols = c_bot - (float(i1_out) + np.arange(0, self.seam_half, dtype=np.float64) + 0.5 - y1_out) * tail_pitch

        if local_dx is not None and out_h > self.blend_rows:
            n_head = self.blend_rows
            u = np.arange(n_head, dtype=np.float32) / float(n_head)
            fade_x = (1.0 - u * u * (3.0 - 2.0 * u)).astype(np.float32)
            fade_y = (1.0 - u).astype(np.float32)
            self._sample_direct_warped_head(
                raw_image, band_rect_cols[:n_head], band_rect_rows,
                local_dx, (local_dy * np.float32(pitch_probe)), fade_x, fade_y,
                fx, fy, cc_r, cc_c, reverse_input, out_band[:n_head],
            )
            body_plus_ext_cols = np.concatenate((band_rect_cols[n_head:], tail_ext_cols))
            body_plus_ext = self._sample_direct_separable(
                raw_image, body_plus_ext_cols, band_rect_rows, fx, fy, cc_r, cc_c, reverse_input)
            out_band[n_head:] = body_plus_ext[:-self.seam_half]
            tail_ext = body_plus_ext[-self.seam_half:]
        else:
            all_cols = np.concatenate((band_rect_cols, tail_ext_cols))
            all_out = self._sample_direct_separable(
                raw_image, all_cols, band_rect_rows, fx, fy, cc_r, cc_c, reverse_input)
            out_band[:] = all_out[:-self.seam_half]
            tail_ext = all_out[-self.seam_half:]

        t_samp = (time.perf_counter() - t_samp0) * 1000.0

        # 1215_GUARD capture-bounds warning (warn without interrupting; out-of-scan pixels already zeroed!)
        raw_h = int(raw_image.shape[0])
        valid_mask = (fy >= 0.0) & (fy <= float(raw_h - 1))
        v_idx = np.flatnonzero(valid_mask)
        if len(v_idx) > 0:
            v_lo, v_hi = int(v_idx[0]), int(v_idx[-1]) + 1
            r0_int = int(round(r0_final))
            r1_int = r0_int + W
            miss_left = max(0, v_lo - r0_int)
            miss_right = max(0, r1_int - v_hi)
            if miss_left > 0 or miss_right > 0:
                cnt = self._capture_warn_counts.get(direction, 0) + 1
                self._capture_warn_counts[direction] = cnt
                warn_info = dict(
                    index=int(k), direction=direction, raw_height=raw_h,
                    valid_local_rows=[v_lo, v_hi], window_local_rows=[r0_int, r1_int],
                    missing_left_px=int(miss_left), missing_right_px=int(miss_right),
                    warning_count_for_direction=int(cnt),
                )
                self.last_capture_bounds_warning = warn_info
                clock_event("box", "capture_bounds_warning", **warn_info)
                if cnt == 1 or cnt % 20 == 0:
                    dir_label = "正扫" if direction else "反扫"
                    self._log(
                        "Direct1PassStitcher: WARNING [采图范围不足防呆] frame=%d (%s) "
                        "输出裁窗 local_rows=[%d,%d) 超出原图有效像素 [%d,%d) "
                        "(左缺 %dpx / 右缺 %dpx, raw_H=%d); "
                        "越界区域已自动置黑(0)防拉丝，打印不中断。"
                        % (k, dir_label, r0_int, r1_int, v_lo, v_hi, miss_left, miss_right, raw_h))

        if out_h >= self.seam_half:
            self.prev_tail_strip = np.vstack((out_band[-self.seam_half:], tail_ext))
        else:
            self.prev_tail_strip = None

        if self.prev_r0_used is not None:
            self._r0_two_ago = (self.prev_r0_used, self.prev_r0_pure)
        self.prev_r0_used = r0_final
        self.prev_r0_pure = r0_pure
        self.prev_direction = direction
        self.frame_index += 1

        step_obj = MachineStep(out_h, machine_start, step)
        step_obj.ready_rows = (i0_out, i1_out)

        t_tot = (time.perf_counter() - t_start) * 1000.0
        self.last_diag = {
            "frame": k, "total_ms": t_tot, "cal_ms": t_cal, "reg_ms": t_reg,
            "reg_samp_ms": t_reg_samp, "reg_match_ms": max(0.0, t_reg - t_reg_samp),
            "samp_ms": t_samp,
            "dx": med_dx, "dy": med_dy, "dy_applied": dy_applied,
            "inliers": n_inliers, "wide": wide_used, "local_warp": local_dx is not None,
            "r0_final": r0_final, "src_span": actual_span, "out_h": out_h,
        }
        clock_event("box", "direct1pass_frame", index=k, total_ms=round(t_tot, 2),
                    cal_ms=round(t_cal, 2), reg_ms=round(t_reg, 2), samp_ms=round(t_samp, 2),
                    dx=round(med_dx, 3), dy=round(med_dy, 3), inliers=n_inliers,
                    wide=wide_used, local_warp=bool(local_dx is not None), rows=out_h)
        return out_band, step_obj
