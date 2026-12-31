# -*- coding: utf-8 -*-
"""Tier 3 GPU (CUDA / PyTorch) end-to-end pipeline for Box realtime stitching.

Keeps raw->rectified frames resident in GPU VRAM (4-frame LRU, ~276 MB total) so:
  1) Exact separable calibration (grid_sample on GPU)
  2) Batched 7-window 2D FFT phase correlation (cuFFT on GPU)
  3) SeamProfile optical flow + correction (GPU conv2d / grid_sample)
  4) OverlapResidual refinement + LocalSeamGrid final band sampling (GPU grid_sample)
all execute on GPU without copying 69 MB rectified frames back to CPU.
Only the final uint8 output band (e.g. 834 x 21259 = 17.7 MB) is downloaded D2H once.
"""
from __future__ import annotations

import math
import os
import threading
from collections import OrderedDict

import cv2
import numpy as np

os.environ.setdefault("KMP_DUPLICATE_LIB_OK", "TRUE")

_TORCH = None
_DEVICE = None
_GPU_OK = None
_LOCK = threading.Lock()


def available() -> bool:
    global _TORCH, _DEVICE, _GPU_OK
    if _GPU_OK is not None:
        return _GPU_OK
    with _LOCK:
        if _GPU_OK is not None:
            return _GPU_OK
        try:
            import torch
            if not torch.cuda.is_available():
                _GPU_OK = False
                return False
            torch.cuda.init()
            _TORCH = torch
            _DEVICE = torch.device("cuda")
            _GPU_OK = True
        except Exception as _exc:
            print(f"[Tier3 GPU] CUDA init unavailable: {_exc}")
            _GPU_OK = False
    return _GPU_OK


def _t():
    if not available():
        raise RuntimeError("CUDA not available for GpuPipeline")
    return _TORCH, _DEVICE


# ---------------------------------------------------------------------------
# 1. GPU Rectifier (Separable Calibration -> VRAM resident uint8 tensor)
# ---------------------------------------------------------------------------

class GpuRectifier:
    def __init__(self, max_frames: int = 4):
        self._sep_cache = {}
        self._frames: OrderedDict[int, object] = OrderedDict()
        self._cpu_shadow: OrderedDict[int, np.ndarray] = OrderedDict()
        self._max_frames = max_frames
        self._pin_buf = None
        self._pin_shape = None
        self._sobel_x = None
        self._sobel_y = None
        self._gauss_k = None

    def _get_kernels(self):
        torch, dev = _t()
        if self._sobel_x is None:
            kx = torch.tensor([[-1., 0., 1.], [-2., 0., 2.], [-1., 0., 1.]], device=dev, dtype=torch.float32)
            ky = torch.tensor([[-1., -2., -1.], [0., 0., 0.], [1., 2., 1.]], device=dev, dtype=torch.float32)
            self._sobel_x = kx.view(1, 1, 3, 3)
            self._sobel_y = ky.view(1, 1, 3, 3)
            # Gaussian sigma=1.4, ksize=9 (matches OpenCV sigma=1.4 -> ksize = round(sigma*6)|1 = 9)
            sigma = 1.4
            half = 4
            xs = torch.arange(-half, half + 1, device=dev, dtype=torch.float32)
            g = torch.exp(-0.5 * (xs / sigma) ** 2)
            g = g / g.sum()
            self._gauss_k = g
        return self._sobel_x, self._sobel_y, self._gauss_k

    def _get_gpu_maps(self, cal, opts, image_shape):
        import fastcore
        torch, dev = _t()
        key = (id(cal), image_shape[:2], repr(opts))
        hit = self._sep_cache.get(key)
        if hit is not None:
            return hit
        out_h, out_w, fx, fy, cc_r, cc_c = fastcore._get_separable_cached(cal, opts, image_shape)
        src_h, src_w = image_shape[:2]
        fx_t = torch.from_numpy(np.ascontiguousarray(fx, dtype=np.float32)).to(dev)
        fy_t = torch.from_numpy(np.ascontiguousarray(fy, dtype=np.float32)).to(dev)
        cc_r_t = torch.from_numpy(np.ascontiguousarray(cc_r, dtype=np.float32)).to(dev) if cc_r is not None else None
        cc_c_t = torch.from_numpy(np.ascontiguousarray(cc_c, dtype=np.float32)).to(dev) if cc_c is not None else None

        # Precompute out-of-scan validity bounds on CPU (exact match to fastcore._zero_outside_scan_bounds)
        max_y = float(src_h - 1)
        if cc_c is None:
            good = (fy >= 0.0) & (fy <= max_y)
            active = good
        else:
            c_min, c_max = float(np.min(cc_c)), float(np.max(cc_c))
            good = (fy + c_min >= 0.0) & (fy + c_max <= max_y)
            active = (fy + c_max >= 0.0) & (fy + c_min <= max_y)
        g_ix = np.flatnonzero(good)
        v_lo, v_hi = (int(g_ix[0]), int(g_ix[-1]) + 1) if len(g_ix) else (0, 0)
        a_ix = np.flatnonzero(active)
        ay0, ay1 = (int(a_ix[0]), int(a_ix[-1]) + 1) if len(a_ix) else (0, 0)

        entry = (out_h, out_w, src_h, src_w, fx_t, fy_t, cc_r_t, cc_c_t, v_lo, v_hi, ay0, ay1)
        if len(self._sep_cache) > 16:
            self._sep_cache.clear()
        self._sep_cache[key] = entry
        return entry

    def rectify_to_vram(self, index: int, image: np.ndarray, cal, opts, reverse_input: bool = False):
        """Upload raw image once and rectify into VRAM uint8 tensor (out_h, out_w)."""
        torch, dev = _t()
        import torch.nn.functional as F

        out_h, out_w, src_h, src_w, fx_t, fy_t, cc_r_t, cc_c_t, v_lo, v_hi, ay0, ay1 = (
            self._get_gpu_maps(cal, opts, image.shape)
        )
        # Direct H2D upload (avoids extra 57MB CPU-to-CPU memcpy into pin_buf)
        img_c = np.ascontiguousarray(image)
        src_u8 = torch.from_numpy(img_c).to(dev)
        src = src_u8.to(torch.float32).unsqueeze(0).unsqueeze(0)
        if reverse_input:
            src = torch.flip(src, dims=(3,))

        out_gpu = torch.empty((out_h, out_w), dtype=torch.uint8, device=dev)
        if ay0 > 0:
            out_gpu[:ay0].zero_()
        if ay1 < out_h:
            out_gpu[ay1:].zero_()
        inv_x = 2.0 / max(1, src_w - 1)
        inv_y = 2.0 / max(1, src_h - 1)
        max_x = float(src_w - 1)
        max_y = float(src_h - 1)
        zero_oob = os.environ.get("BOX_ZERO_OUT_OF_SCAN", "1") != "0"

        chunk = 8192
        with torch.no_grad():
            for y0 in range(ay0, ay1, chunk):
                y1 = min(y0 + chunk, ay1)
                ch = y1 - y0
                if cc_r_t is not None:
                    mx = fx_t.unsqueeze(0) + cc_r_t[y0:y1].unsqueeze(1)
                else:
                    mx = fx_t.unsqueeze(0).expand(ch, out_w)
                if cc_c_t is not None:
                    my_raw = fy_t[y0:y1].unsqueeze(1) + cc_c_t.unsqueeze(0)
                else:
                    my_raw = fy_t[y0:y1].unsqueeze(1).expand(ch, out_w)
                gx = torch.clamp(mx, 0.0, max_x) * inv_x - 1.0
                gy = torch.clamp(my_raw, 0.0, max_y) * inv_y - 1.0
                grid = torch.stack((gx, gy), dim=-1).unsqueeze(0)
                sampled = F.grid_sample(src, grid, mode="bilinear", padding_mode="border", align_corners=True)[0, 0]
                if zero_oob and (y0 < v_lo or y1 > v_hi):
                    oob = (my_raw < 0.0) | (my_raw > max_y)
                    sampled = torch.where(oob, torch.zeros((), device=dev, dtype=torch.float32), sampled)
                out_gpu[y0:y1] = sampled.add_(0.5).clamp_(0.0, 255.0).to(torch.uint8)

        self._frames[index] = out_gpu
        self._cpu_shadow.pop(index, None)
        while len(self._frames) > self._max_frames:
            old_idx, _ = self._frames.popitem(last=False)
            self._cpu_shadow.pop(old_idx, None)
        return out_gpu, (v_lo, v_hi, int(src_h))

    def get_gpu(self, index: int):
        return self._frames.get(index)

    def get_cpu_lazy(self, index: int) -> np.ndarray:
        arr = self._cpu_shadow.get(index)
        if arr is not None:
            return arr
        t = self._frames.get(index)
        if t is None:
            return None
        arr = t.cpu().numpy()
        self._cpu_shadow[index] = arr
        return arr

    # -----------------------------------------------------------------------
    # 2. GPU Batched 7-Window Phase Correlation (cuFFT)
    # -----------------------------------------------------------------------

    def run_windows_gpu(self, img_a_gpu, img_b_gpu, a, b, tasks, ox, oy, ow, oh):
        """Batched 2x-downsampled phase correlation for all windows in ONE GPU launch."""
        import stitch_stream_final as S
        torch, dev = _t()
        import torch.nn.functional as F

        if not tasks:
            return []
        span = abs(int(b["canvas_x"]) - int(a["canvas_x"]))
        win_w = min(ow, max(S.MIN_WINDOW_H, span))
        x_start = ox + max(0, (ow - win_w) // 2)
        cap_h = int(os.environ.get("BOX_T3_WIN_H", "1536"))

        ax_off = int(a["canvas_x"])
        ay_off = int(a["canvas_y"])
        bx_off = int(b["canvas_x"])
        by_off = int(b["canvas_y"])
        ha, wa = img_a_gpu.shape
        hb, wb = img_b_gpu.shape

        # Compute uniform batch height (min across windows capped at cap_h, rounded down to even)
        valid_specs = []
        min_rh = cap_h
        for (_, ry, _, rh), wi in tasks:
            use_h = min(rh, cap_h)
            ry_c = ry + (rh - use_h) // 2
            # Clamp to both strips
            a_y0, b_y0 = ry_c - ay_off, ry_c - by_off
            a_x0, b_x0 = x_start - ax_off, x_start - bx_off
            if a_x0 < 0 or b_x0 < 0 or a_x0 + win_w > wa or b_x0 + win_w > wb:
                continue
            if a_y0 < 0 or b_y0 < 0 or a_y0 + use_h > ha or b_y0 + use_h > hb:
                continue
            min_rh = min(min_rh, use_h)
            valid_specs.append((wi, a_x0, a_y0, b_x0, b_y0, use_h))

        min_rh = (min_rh // 2) * 2
        win_w = (win_w // 2) * 2
        if not valid_specs or min_rh < 64 or win_w < 64:
            return None

        kx, ky, _ = self._get_kernels()
        with torch.no_grad():
            pa_list, pb_list = [], []
            for wi, ax0, ay0, bx0, by0, uh in valid_specs:
                dy_trim = (uh - min_rh) // 2
                pa_list.append(img_a_gpu[ay0 + dy_trim:ay0 + dy_trim + min_rh, ax0:ax0 + win_w])
                pb_list.append(img_b_gpu[by0 + dy_trim:by0 + dy_trim + min_rh, bx0:bx0 + win_w])

            # Stack -> (B, 1, H, W) float32, 2x area downsample -> (B, 1, H/2, W/2)
            pa_b = torch.stack(pa_list, dim=0).unsqueeze(1).to(torch.float32)
            pb_b = torch.stack(pb_list, dim=0).unsqueeze(1).to(torch.float32)
            pa2 = F.avg_pool2d(pa_b, kernel_size=2, stride=2)
            pb2 = F.avg_pool2d(pb_b, kernel_size=2, stride=2)

            # Gradients & saturation on GPU
            sat_a = (pa2 >= 254.5).to(torch.float32).mean(dim=(1, 2, 3))
            sat_b = (pb2 >= 254.5).to(torch.float32).mean(dim=(1, 2, 3))
            sat_max = torch.maximum(sat_a, sat_b)
            lane_grad = (pa2[:, :, :, 1:] - pa2[:, :, :, :-1]).abs().mean(dim=(1, 2, 3))
            scan_grad = (pa2[:, :, 1:, :] - pa2[:, :, :-1, :]).abs().mean(dim=(1, 2, 3))

            # Batched Sobel magnitude features
            def sobel_feat(x):
                xp = F.pad(x, (1, 1, 1, 1), mode="reflect")
                gx = F.conv2d(xp, kx)
                gy = F.conv2d(xp, ky)
                mag = torch.hypot(gx, gy)
                mean = mag.mean(dim=(2, 3), keepdim=True)
                mag = mag - mean
                std = mag.square().mean(dim=(2, 3), keepdim=True).sqrt()
                ok = (std.view(-1) >= 1e-3)
                mag = mag / std.clamp_min(1e-6)
                return mag[:, 0], ok

            fa, ok_a = sobel_feat(pa2)
            fb, ok_b = sobel_feat(pb2)
            ok_both = ok_a & ok_b

            # Batched 2D rfft2 -> normalized cross-power spectrum -> irfft2
            B, H, W = fa.shape
            fh = cv2.getOptimalDFTSize(H)
            fw = cv2.getOptimalDFTSize(W)
            if fh != H or fw != W:
                fa_p = F.pad(fa, (0, fw - W, 0, fh - H))
                fb_p = F.pad(fb, (0, fw - W, 0, fh - H))
            else:
                fa_p, fb_p = fa, fb
            Fa = torch.fft.rfft2(fa_p)
            Fb = torch.fft.rfft2(fb_p)
            cross = Fa * torch.conj(Fb)
            cross = cross / cross.abs().clamp_min(1e-7)
            surf = torch.fft.irfft2(cross, s=(fh, fw))  # (B, fh, fw)

            # Peak & 5x5 weighted centroid per window (matches PackedPhase._measure)
            flat_idx = surf.view(B, -1).argmax(dim=1)
            py = flat_idx // fw
            px = flat_idx % fw

            # Gather 5x5 wrapped neighborhood around (py, px)
            offs = torch.arange(-2, 3, device=dev)
            yy = (py[:, None, None] + offs[None, :, None]) % fh
            xx = (px[:, None, None] + offs[None, None, :]) % fw
            b_idx = torch.arange(B, device=dev)[:, None, None]
            roi = surf[b_idx, yy, xx]  # (B, 5, 5)
            mass = roi.sum(dim=(1, 2)) + 1e-12
            sub_x = (roi * offs[None, None, :].to(torch.float32)).sum(dim=(1, 2)) / mass
            sub_y = (roi * offs[None, :, None].to(torch.float32)).sum(dim=(1, 2)) / mass

            # Virtual fftshift -> signed shift (torch.fft.irfft2 already divides by fh*fw!)
            cx = (px + fw // 2) % fw
            cy = (py + fh // 2) % fh
            dx2 = (fw * 0.5 - cx.to(torch.float32) - sub_x)
            dy2 = (fh * 0.5 - cy.to(torch.float32) - sub_y)
            resp = mass

            # Single tiny D2H sync for all B scalars (~0.05 ms!)
            out_scalars = torch.stack([
                dx2 * 2.0, dy2 * 2.0, resp, lane_grad, scan_grad, sat_max, ok_both.to(torch.float32)
            ], dim=1).cpu().numpy()

        rows = []
        trans = S.transition_label(a, b)
        pair_str = f"{int(a['index'])}_{int(b['index'])}"
        for idx_b, (wi, *_) in enumerate(valid_specs):
            dx, dy, r_val, lg, sg, sf, ok_f = out_scalars[idx_b]
            if ok_f < 0.5 or not (math.isfinite(dx) and math.isfinite(dy)):
                dx = dy = r_val = float("nan")
            rows.append({
                "pair": pair_str,
                "a_index": int(a["index"]), "b_index": int(b["index"]),
                "transition": trans,
                "window_index": int(wi),
                "final_x_band": S.band_label(wi, S.WINDOW_COUNT),
                "phase_dx_px_pre_rotation": float(dx),
                "phase_dy_px_pre_rotation": float(dy),
                "phase_response": float(r_val),
                "lane_grad": float(lg),
                "scan_grad": float(sg),
                "overlap_w": int(ow), "overlap_h": int(oh),
                "a_canvas_x": ax_off, "a_canvas_y": ay_off,
                "b_canvas_x": bx_off, "b_canvas_y": by_off,
                "sat_frac": round(float(sf), 4),
                "peak_strength": None, "rival_ratio": None, "rival_dist_px": None,
                "response_flip": None, "degenerate": 0,
            })
        return rows

    def warp_and_shift_gpu(self, strip: "GpuStrip", warp_values, lane_frac: float = 0.0,
                           window_correction_x=None) -> "GpuStrip":
        """Fused GPU equivalent of warp_strip + shift_strip_lane (keeps result in VRAM!)."""
        torch, dev = _t()
        import torch.nn.functional as F

        src_u8 = strip.gpu  # (H, W) uint8 in VRAM
        H, W = src_u8.shape
        has_y = bool(warp_values) and any(abs(float(v)) >= 1e-3 for v in warp_values)
        has_x = abs(float(lane_frac)) >= 1e-3 or (window_correction_x is not None and any(abs(float(v)) >= 1e-3 for v in window_correction_x))
        if not has_y and not has_x:
            return strip

        with torch.no_grad():
            # Build 1D row delta (y warp) and optional 1D row lane-shift (x warp)
            if has_y:
                w_arr = np.asarray(warp_values, dtype=np.float32)
                knots = np.linspace(0.0, float(H - 1), num=len(w_arr), dtype=np.float32)
                dy_np = np.interp(np.arange(H, dtype=np.float32), knots, w_arr).astype(np.float32)
                y_src = torch.arange(H, device=dev, dtype=torch.float32) - torch.from_numpy(dy_np).to(dev)
            else:
                y_src = torch.arange(H, device=dev, dtype=torch.float32)

            if window_correction_x is not None and any(abs(float(v)) >= 1e-3 for v in window_correction_x):
                wx_arr = np.asarray(window_correction_x, dtype=np.float32) + float(lane_frac)
                knots_x = np.linspace(0.0, float(H - 1), num=len(wx_arr), dtype=np.float32)
                dx_np = np.interp(np.arange(H, dtype=np.float32), knots_x, wx_arr).astype(np.float32)
                dx_t = torch.from_numpy(dx_np).to(dev)
            else:
                dx_t = torch.full((H,), float(lane_frac), device=dev, dtype=torch.float32)

            x_base = torch.arange(W, device=dev, dtype=torch.float32)
            inv_x = 2.0 / max(1, W - 1)
            inv_y = 2.0 / max(1, H - 1)
            src_f = src_u8.to(torch.float32).unsqueeze(0).unsqueeze(0)
            out_u8 = torch.empty((H, W), dtype=torch.uint8, device=dev)

            chunk = 4096
            for y0 in range(0, H, chunk):
                y1 = min(y0 + chunk, H)
                ch = y1 - y0
                mx = x_base.unsqueeze(0) - dx_t[y0:y1].unsqueeze(1)
                my = y_src[y0:y1].unsqueeze(1).expand(ch, W)
                gx = mx.clamp(0.0, float(W - 1)) * inv_x - 1.0
                gy = my * inv_y - 1.0  # out-of-range y -> zero via padding_mode='zeros'
                grid = torch.stack((gx, gy), dim=-1).unsqueeze(0)
                sampled = F.grid_sample(src_f, grid, mode="bilinear", padding_mode="zeros", align_corners=True)[0, 0]
                out_u8[y0:y1] = sampled.add_(0.5).clamp_(0.0, 255.0).to(torch.uint8)

        return GpuStrip(out_u8, strip._rectifier, strip.index)

    # -----------------------------------------------------------------------
    # 3. GPU Sampling from Rectified Strip (head, tail, final band)
    # -----------------------------------------------------------------------

    def sample_strip_gpu(self, rect_gpu, first_col: float, row0: float, shifts_t,
                         y_coords_t, width: int, lateral_t=None, lateral_gain_t=None,
                         as_uint8: bool = False, src_f=None,
                         deferred_warp_y=None, deferred_lane_frac: float = 0.0, deferred_warp_x=None):
        """Sample (R, W) band directly from rect_gpu (sh, sw) in VRAM.

        y_coords_t: (R, 1) or (R, W) float32 source-column offset `y`.
        Fuses deferred warp_strip (1D dy(sy)) and shift_strip_lane (lane_frac) directly
        into the single grid_sample coordinate map — zero extra 69MB full-frame remap!
        """
        torch, dev = _t()
        import torch.nn.functional as F

        sh, sw = rect_gpu.shape
        nshift = shifts_t.numel()
        R = y_coords_t.shape[0]
        x_vec = torch.arange(width, device=dev, dtype=torch.float32)

        with torch.no_grad():
            lo = y_coords_t.clamp(0.0, float(nshift - 1))
            i0 = lo.to(torch.long)
            i1 = (i0 + 1).clamp_max(nshift - 1)
            frac = lo - i0.to(torch.float32)
            sh_val = shifts_t[i0] + frac * (shifts_t[i1] - shifts_t[i0])

            sx = float(first_col) - y_coords_t
            if sx.shape[1] == 1:
                sx = sx.expand(R, width)
            sy = (float(row0) + sh_val) + x_vec.unsqueeze(0)
            if lateral_t is not None and lateral_gain_t is not None:
                sy = sy + lateral_gain_t.unsqueeze(1) * lateral_t.unsqueeze(0)

            # Fuse deferred warp_strip (dy along sy) & shift_strip_lane (dx along sx)
            if deferred_warp_x is not None and any(abs(float(v)) >= 1e-3 for v in deferred_warp_x):
                wx = np.asarray(deferred_warp_x, dtype=np.float32) + float(deferred_lane_frac)
                wx_t = torch.from_numpy(wx).to(dev)
                pos = (sy / max(1.0, float(sh - 1)) * (len(wx) - 1)).clamp(0.0, float(len(wx) - 1))
                k0 = pos.to(torch.long)
                k1 = (k0 + 1).clamp_max(len(wx) - 1)
                sx = sx - (wx_t[k0] + (pos - k0.to(torch.float32)) * (wx_t[k1] - wx_t[k0]))
            elif abs(float(deferred_lane_frac)) >= 1e-3:
                sx = sx - float(deferred_lane_frac)

            if deferred_warp_y is not None and any(abs(float(v)) >= 1e-3 for v in deferred_warp_y):
                wy = np.asarray(deferred_warp_y, dtype=np.float32)
                wy_t = torch.from_numpy(wy).to(dev)
                pos = (sy / max(1.0, float(sh - 1)) * (len(wy) - 1)).clamp(0.0, float(len(wy) - 1))
                k0 = pos.to(torch.long)
                k1 = (k0 + 1).clamp_max(len(wy) - 1)
                sy = sy - (wy_t[k0] + (pos - k0.to(torch.float32)) * (wy_t[k1] - wy_t[k0]))

            inv_x = 2.0 / max(1, sw - 1)
            inv_y = 2.0 / max(1, sh - 1)
            gx = sx * inv_x - 1.0
            gy = sy * inv_y - 1.0
            grid = torch.stack((gx, gy), dim=-1).unsqueeze(0)
            src = src_f if src_f is not None else rect_gpu.to(torch.float32).unsqueeze(0).unsqueeze(0)
            res = F.grid_sample(src, grid, mode="bilinear", padding_mode="zeros", align_corners=True)[0, 0]
            if as_uint8:
                return res.add_(0.5).clamp_(0.0, 255.0).to(torch.uint8)
            return res

    # -----------------------------------------------------------------------
    # 4. GPU SeamProfile (profile + correction)
    # -----------------------------------------------------------------------

    def _matches_gpu(self, a_red, b_red, half: int, spacing: int, reach: int, threshold: float, width: int):
        """Exact GPU equivalent of SeamProfile._matches over all 2*reach+1 shifts simultaneously."""
        torch, dev = _t()
        H, count = a_red.shape
        centers = torch.arange(half, count - half, spacing, device=dev, dtype=torch.long)
        if centers.numel() == 0:
            return np.empty(0), np.empty(0)
        template = a_red[reach:-reach]  # (T, count)
        T = template.shape[0]
        n_shifts = 2 * reach + 1

        def pool_1d(x_2d):
            # FP32 on consumer GeForce GPUs is 64x faster than FP64!
            # x_2d is already column-centered (values ~[-128, 128]), so window sums fit cleanly in FP32.
            s = x_2d.sum(dim=-2, dtype=torch.float32)
            # Use F.avg_pool1d * (2*half) instead of cumsum to avoid catastrophic cancellation in FP32!
            w_len = 2 * half
            if s.ndim == 1:
                v = s.view(1, 1, -1)
                pooled = torch.nn.functional.avg_pool1d(v, kernel_size=w_len, stride=spacing) * float(w_len)
                return pooled.view(-1)[:centers.numel()]
            v = s.unsqueeze(1)
            pooled = torch.nn.functional.avg_pool1d(v, kernel_size=w_len, stride=spacing) * float(w_len)
            return pooled[:, 0, :centers.numel()]

        norm = pool_1d(template * template)  # (C,)
        t_sum = pool_1d(template)
        size = float(T * 2 * half)
        valid = (norm - (t_sum * t_sum) / size) >= (0.25 * size)

        # Unfold b_red along dim 0 -> (n_shifts, T, count)
        b_win = b_red.unfold(0, T, 1).permute(0, 2, 1)  # (n_shifts, T, count)
        cross = pool_1d(b_win * template.unsqueeze(0))  # (n_shifts, C)
        b_norm = pool_1d(b_win * b_win)                 # (n_shifts, C)
        cost = (cross / (norm.unsqueeze(0) * b_norm).clamp_min(1e-10).sqrt()).to(torch.float32)  # (S, C)

        row = cost.argmax(dim=0)
        col = torch.arange(centers.numel(), device=dev)
        k = row.clamp(1, 2 * reach - 1)
        l_v, m_v, r_v = cost[k - 1, col], cost[k, col], cost[k + 1, col]
        s_idx = torch.arange(n_shifts, device=dev)[:, None]
        main_mask = (s_idx - k[None, :]).abs() <= 2
        rival = torch.where(main_mask, torch.full_like(cost, -1.0), cost).max(dim=0).values
        valid = valid & (row == k) & (m_v >= threshold) & (rival <= m_v - 0.04)
        denom = (l_v - 2.0 * m_v + r_v).clamp_max(-1e-7)
        move = (k - reach).to(torch.float32) + 0.5 * (l_v - r_v) / denom

        v_mask = valid.cpu().numpy()
        c_np = centers.cpu().numpy()[v_mask] * (width / float(count))
        m_np = move.cpu().numpy()[v_mask]
        return c_np, m_np

    def seam_profile_gpu(self, prev_gpu, head_gpu, center: int):
        """Exact GPU port of SeamProfile.profile(prev, head, center)."""
        from drivers.camera.SeamProfile import _limit
        torch, dev = _t()
        import torch.nn.functional as F

        radius = 56
        halo = 12
        if center - radius - halo < 0 or head_gpu.shape[0] < center + radius + halo or head_gpu.shape[1] < 200:
            return None
        sl0, sl1 = center - radius - halo, center + radius + halo
        ref = prev_gpu[sl0:sl1].to(torch.float32)   # (136, W)
        other = head_gpu[sl0:sl1].to(torch.float32) # (136, W)
        H, width = ref.shape
        c_loc = radius + halo  # 68

        kx, ky, gk = self._get_kernels()
        with torch.no_grad():
            # 1) Coarse 1-D shift matches at width//4
            rows = 42
            reach = 12
            count = (width + 3) // 4
            r0, r1 = c_loc - rows - reach, c_loc + rows + reach
            pair_sub = torch.stack((ref[r0:r1], other[r0:r1]), dim=0).unsqueeze(1)  # (2, 1, 108, W)
            red = F.interpolate(pair_sub, size=(2 * (rows + reach), count), mode="area")[:, 0]
            red = red - red.mean(dim=1, keepdim=True)
            xx, dv = self._matches_gpu(red[0], red[1], 12, 8, reach, 0.5, width)

            # 2) Optical flow at 2x horizontal decimation (1x full vertical!) on GPU
            w2 = (width + 1) // 2
            x_cpu = np.arange(width, dtype=np.float32)
            v_init_cpu = np.zeros(width, dtype=np.float32)
            measured_cpu = np.zeros(width, dtype=bool)
            if len(xx) > 1:
                v_init_cpu = np.interp(x_cpu, xx, dv).astype(np.float32)
                present = np.zeros(width, dtype=np.uint8)
                present[np.clip(xx.round().astype(int), 0, width - 1)] = 1
                measured_cpu = cv2.dilate(present[None, :], np.ones((1, 97), np.uint8))[0].astype(bool)

            v2_cpu = cv2.resize(v_init_cpu[None, :], (w2, 1), interpolation=cv2.INTER_AREA)[0]
            u2 = torch.zeros(w2, device=dev, dtype=torch.float32)
            v2 = torch.from_numpy(v2_cpu).to(dev)
            base_v2 = v2.clone()

            # Downsample horizontally by 2x -> separable Gaussian blur -> Sobel
            pair2 = F.interpolate(torch.stack((ref, other), dim=0).unsqueeze(1), size=(H, w2), mode="area")
            # Separable blur: vertical with gk (sigma=1.4), horizontal with 5-tap (sigma=0.7)
            xs_h = torch.arange(-2, 3, device=dev, dtype=torch.float32)
            gh = torch.exp(-0.5 * (xs_h / 0.7) ** 2)
            gh = gh / gh.sum()
            p_blur = F.conv2d(F.pad(pair2, (0, 0, 4, 4), mode="replicate"), gk.view(1, 1, -1, 1))
            p_blur = F.conv2d(F.pad(p_blur, (2, 2, 0, 0), mode="replicate"), gh.view(1, 1, 1, -1))
            a2, b2 = p_blur[0:1], p_blur[1:2]  # (1, 1, H, w2)

            a_pad = F.pad(a2, (1, 1, 1, 1), mode="replicate")
            gx = (F.conv2d(a_pad, kx) * 0.125)[0, 0, c_loc - radius:c_loc + radius]  # (112, w2)
            gy = (F.conv2d(a_pad, ky) * 0.125)[0, 0, c_loc - radius:c_loc + radius]
            a_crop = a2[0, 0, c_loc - radius:c_loc + radius]

            span2 = 13
            def spread2(vec):
                # vec: (w2,) -> boxFilter radius=span2
                v3 = vec.view(1, 1, -1)
                return F.avg_pool1d(F.pad(v3, (span2, span2), mode="replicate"), kernel_size=2 * span2 + 1, stride=1).view(-1)

            def energy2(f, g):
                return spread2(spread2((f * g).mean(dim=0)))

            p = energy2(gx, gx)
            q = energy2(gx, gy)
            r = energy2(gy, gy)
            reg = 0.18 + 0.0005 * (p + r)
            p = p + reg
            r = r + reg
            det = p * r - q * q

            x2_vec = torch.arange(w2, device=dev, dtype=torch.float32)
            y_vec = torch.arange(c_loc - radius, c_loc + radius, device=dev, dtype=torch.float32).unsqueeze(1)
            inv_x2 = 2.0 / max(1, w2 - 1)
            inv_y2 = 2.0 / max(1, H - 1)

            for _ in range(2):
                mx = (x2_vec + u2).unsqueeze(0).expand(2 * radius, w2)
                my = y_vec + v2.unsqueeze(0)
                grid = torch.stack((mx.clamp(0.0, w2 - 1) * inv_x2 - 1.0,
                                    my.clamp(0.0, H - 1) * inv_y2 - 1.0), dim=-1).unsqueeze(0)
                moved = F.grid_sample(b2, grid, mode="bilinear", padding_mode="border", align_corners=True)[0, 0]
                err = a_crop - moved
                err = err - spread2(err.mean(dim=0)).unsqueeze(0)
                err.clamp_(-48.0, 48.0)
                mx_e = energy2(gx, err) - reg * u2
                my_e = energy2(gy, err) + reg * (base_v2 - v2)
                du = (r * mx_e - q * my_e) / det
                dv_step = (p * my_e - q * mx_e) / det
                u2 = u2 + du.clamp(-0.7, 0.7)
                v2 = v2 + dv_step.clamp(-1.4, 1.4)

            cx2 = (det / r > 1.0).to(torch.float32)
            cy2 = (det / p > 1.0).to(torch.float32)
            # Download only 4 tiny 1D vectors (~160 KB total -> 0.05 ms!)
            out_1d = torch.stack((u2, v2, cx2, cy2), dim=0).cpu().numpy()

        xp = np.arange(w2, dtype=np.float32) * (width / float(w2))
        u = np.interp(x_cpu, xp, out_1d[0] * (width / float(w2))).astype(np.float32)
        v = np.interp(x_cpu, xp, out_1d[1]).astype(np.float32)
        px = np.interp(x_cpu, xp, out_1d[2]) > 0.5
        py = (np.interp(x_cpu, xp, out_1d[3]) > 0.5) | measured_cpu

        def interpolate(a_arr, p_arr, limit):
            ix = np.flatnonzero(p_arr & (np.abs(a_arr) < limit))
            if len(ix) < 32:
                return None
            target = np.arange(len(a_arr))
            d = np.where(p_arr & (np.abs(a_arr) < limit), 0, len(a_arr))
            left = np.minimum.accumulate(d - target) + target
            right = (np.minimum.accumulate((d + target)[::-1]) - target[::-1])[::-1]
            fade = np.clip((320 - np.minimum(left, right)) / 160.0, 0.0, 1.0)
            return np.interp(target, ix, a_arr[ix]) * fade

        dx = interpolate(u, px, 5.0)
        dy = interpolate(v, py, 14.0)
        if dy is None:
            return None
        n_both = int(np.sum(px & py))
        if dx is not None and n_both >= 96:
            return dx, _limit(dy, 0.022), n_both
        n_y = int(np.sum(py & (np.abs(v) < 14.0)))
        if n_y >= 384:
            return None, _limit(dy, 0.022), 0
        return None

    def seam_correction_gpu(self, ref_gpu, new_gpu, center, h, hprev, prior, delta, x_delta,
                            search, pose, prev_pose, rows, release=1.0):
        """Exact GPU port of SeamProfile.correction (4x decimated sample + GPU _matches)."""
        torch, dev = _t()
        import torch.nn.functional as F

        H_ref, width = ref_gpu.shape
        H_new = new_gpu.shape[0]
        stop = min(H_ref, H_new) - center
        if stop <= 56 + 10:
            return np.zeros(width, dtype=np.float32)
        count = (width + 3) // 4
        with torch.no_grad():
            y = torch.arange(56, stop, device=dev, dtype=torch.float32).unsqueeze(1)  # (Ry, 1)
            xs = (torch.arange(count, device=dev, dtype=torch.float32) + 0.5) * (width / float(count)) - 0.5
            xi = xs.round().clamp(0, width - 1).to(torch.long)
            t = y / float(rows)

            prior_t = torch.from_numpy(np.ascontiguousarray(prior, dtype=np.float32)).to(dev)[xi]
            delta_t = torch.from_numpy(np.ascontiguousarray(delta, dtype=np.float32)).to(dev)[xi]
            xd_t = torch.from_numpy(np.ascontiguousarray(x_delta, dtype=np.float32)).to(dev)[xi]
            if np.ndim(prev_pose) > 0:
                pp_t = torch.from_numpy(np.ascontiguousarray(prev_pose, dtype=np.float32)).to(dev)[xi].unsqueeze(0)
            else:
                pp_t = float(prev_pose)

            dx_s = (1.0 - t * t * (3.0 - 2.0 * t)) * xd_t.unsqueeze(0)
            mx_a = xs.unsqueeze(0).expand(y.shape[0], count)
            mx_b = xs.unsqueeze(0) + dx_s
            my_a = y + float(center) + pp_t - (y / float(hprev)) * prior_t.unsqueeze(0)
            my_b = y + float(center + pose - search) + (1.0 - y * (float(release) / float(h))) * delta_t.unsqueeze(0)

            # 4-px horizontal box filter on GPU before sampling
            rf = F.avg_pool2d(F.pad(ref_gpu.to(torch.float32)[None, None], (1, 2, 0, 0), mode="replicate"),
                              kernel_size=(1, 4), stride=1)
            nf = F.avg_pool2d(F.pad(new_gpu.to(torch.float32)[None, None], (1, 2, 0, 0), mode="replicate"),
                              kernel_size=(1, 4), stride=1)
            inv_x = 2.0 / max(1, width - 1)
            ga = torch.stack((mx_a.clamp(0, width - 1) * inv_x - 1.0,
                              my_a.clamp(0, H_ref - 1) * (2.0 / max(1, H_ref - 1)) - 1.0), dim=-1).unsqueeze(0)
            gb = torch.stack((mx_b.clamp(0, width - 1) * inv_x - 1.0,
                              my_b.clamp(0, H_new - 1) * (2.0 / max(1, H_new - 1)) - 1.0), dim=-1).unsqueeze(0)
            a_s = F.grid_sample(rf, ga, mode="bilinear", padding_mode="border", align_corners=True)[0, 0]
            b_s = F.grid_sample(nf, gb, mode="bilinear", padding_mode="border", align_corners=True)[0, 0]
            a_s = a_s - a_s.mean(dim=0, keepdim=True)
            b_s = b_s - b_s.mean(dim=0, keepdim=True)
            sites, offsets = self._matches_gpu(a_s, b_s, 16, 10, 4, 0.65, width)

        good = np.abs(offsets) <= 2.0
        sites, offsets = sites[good], offsets[good]
        if len(sites) < 2:
            return np.zeros(width, dtype=np.float32)
        x = np.arange(width, dtype=np.float32)
        weight = 1.0 - float((56 + stop - 1) * 0.5) * float(release) / float(h)
        s = np.asarray(sites)
        sampled = np.interp(x, s, offsets)
        indices = np.searchsorted(s, x).clip(1, len(s) - 1)
        support = np.minimum(np.abs(s[indices - 1] - x), np.abs(s[indices] - x))
        z = np.clip(2.0 - support / (16.0 * 4.0), 0.0, 1.0) * sampled / (1.0 + weight)
        return cv2.boxFilter(z.astype(np.float32)[None, :], -1, (65, 1))[0]


class GpuStrip:
    """Lightweight GPU-resident rectified strip wrapper compatible with CPU fallbacks.

    Exposes .gpu (CUDA uint8 tensor) for zero-copy GPU stages, while slicing [y0:y1, x0:x1]
    or np.asarray() downloads only the requested slice/array lazily for rare CPU fallbacks.
    Optional deferred (warp_values, lane_frac, window_correction_x) avoids a 69MB full-frame
    GPU remap pass when the consumer is LocalSeamGrid._render_gpu!
    """
    __slots__ = ("gpu", "_rectifier", "index", "shape", "ndim", "dtype", "size",
                 "deferred_warp_y", "deferred_lane_frac", "deferred_warp_x")

    def __init__(self, tensor_u8, rectifier: "GpuRectifier", index: int,
                 deferred_warp_y=None, deferred_lane_frac: float = 0.0, deferred_warp_x=None):
        self.gpu = tensor_u8
        self._rectifier = rectifier
        self.index = index
        self.shape = (int(tensor_u8.shape[0]), int(tensor_u8.shape[1]))
        self.ndim = 2
        self.dtype = np.dtype(np.uint8)
        self.size = self.shape[0] * self.shape[1]
        self.deferred_warp_y = deferred_warp_y
        self.deferred_lane_frac = float(deferred_lane_frac)
        self.deferred_warp_x = deferred_warp_x

    def __len__(self):
        return self.shape[0]

    def materialize_gpu(self):
        if self.deferred_warp_y is None and abs(self.deferred_lane_frac) < 1e-3 and self.deferred_warp_x is None:
            return self.gpu
        mat = self._rectifier.warp_and_shift_gpu(
            GpuStrip(self.gpu, self._rectifier, self.index),
            self.deferred_warp_y, self.deferred_lane_frac, self.deferred_warp_x)
        return mat.gpu

    def __getitem__(self, key):
        sub = self.materialize_gpu()[key]
        return sub.cpu().numpy() if hasattr(sub, "cpu") else sub

    def to_cpu(self) -> np.ndarray:
        if self.deferred_warp_y is None and abs(self.deferred_lane_frac) < 1e-3 and self.deferred_warp_x is None:
            return self._rectifier.get_cpu_lazy(self.index)
        return self.materialize_gpu().cpu().numpy()

    def __array__(self, dtype=None):
        arr = self.to_cpu()
        return arr if dtype is None else arr.astype(dtype, copy=False)


_GLOBAL_GPU = None


def get_gpu_pipeline() -> GpuRectifier:
    global _GLOBAL_GPU
    if _GLOBAL_GPU is None:
        _GLOBAL_GPU = GpuRectifier()
    return _GLOBAL_GPU
