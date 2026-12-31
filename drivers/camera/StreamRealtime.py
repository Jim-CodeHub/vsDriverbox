# -*- coding: utf-8 -*-
"""StreamRealtime.py — 实时打印链路的“校正、帧间配准、当前帧裁条”适配器。

复用 stitch_stream_final.StreamingStitcher 的标定、重叠匹配和位姿修正能力，
但不把拼接大图作为输出。滚动画布只用于相邻帧位置验证；最终打印条带直接
从“完成配准和局部形变修正的当前帧”裁取，杜绝回读画布时混入相邻帧像素。

两套引擎的坐标关系（2026-09-10 用双引擎同帧校正实测，T/F 两个方向均验证，
peak 0.89+）：

    旧引擎条带 (swath 行, travel 列) = 流式条带 (travel 行, swath 列)
    旧 swath 行 r   <-> 流式 swath 列 (SW-1 - r)   【镜像】
    旧 travel 列 c   <-> 流式 travel 行 c (+0/1)    【同向】

局部接缝模式按相机尺度预测取样范围，在相邻曝光的重叠区沿幅宽分别测量接头，
直接从当前配准帧采样到累计 Step 对应的输出行。旧模式仍按整帧观测裁条。

配准参考画布仍有界：转发完即裁掉右侧旧列；它只服务后续相邻帧匹配。
"""
from __future__ import annotations

import os
import sys
from collections import OrderedDict
from dataclasses import asdict, replace

import cv2
import numpy as np

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import stitch_stream_final as S  # noqa: E402
from drivers.camera.OutputCoordinates import ContinuousMachineAnchor
from drivers.camera.MachineStep import MachineStep
from drivers.camera.LocalSeamGrid import LocalSeamGrid, RegisteredBand
from drivers.camera import GridSampler
from utils.clock_trace import event as clock_event, span as clock_span, timed

# 实时模式下没有文件：带 RealtimePath 键的条目走虚拟路径，其余回落原实现
# （离线路径的 JSON 条目没有这个键，行为不变）。
_orig_resolve_image_path = S.resolve_image_path


def _rt_resolve_image_path(data_dir, entry, index):
    rt = entry.get("RealtimePath")
    if rt is not None:
        return str(rt)
    return _orig_resolve_image_path(data_dir, entry, index)


S.resolve_image_path = _rt_resolve_image_path


class _InMemCache:
    """实时用的已校正条带缓存：raw 帧由调用方喂入，按需校正（LRU 4 条）。

    预校正线程：帧到达即后台校正（cv2.remap 释放 GIL，可与逐窗相位相关
    真正并行），push 取用时等待结果——实时路径的关键提速。
    """

    def __init__(self, true_cal, false_cal, prefetch=True):
        self._cals = (true_cal, false_cal)
        refs = [c.scan_reference for c in self._cals]
        if any(r is not None for r in refs):
            if not all(isinstance(r, dict) and r.get('model') == 'board-sensor' and r.get('version') == 1
                       and all(type(r.get(k)) in (int, float) and np.isfinite(r[k]) for k in ('motion_start_point','motion_units_per_mm'))
                       and r['motion_units_per_mm'] > 0 for r in refs):
                raise ValueError("Missing or incompatible stroke reference")
            if not np.isclose(refs[0]['motion_units_per_mm'], refs[1]['motion_units_per_mm'], rtol=1e-8):
                raise ValueError("Calibration pair has different stroke units")
        self._starts = {}
        self._raws = {}
        self._valid_scan_rows = {}
        self._rect = OrderedDict()
        self._futures = {}
        self._pool = None
        from concurrent.futures import ThreadPoolExecutor
        # Independent read-only windows; pose updates still run in frame order.
        # Up to two pairs (adjacent + loop-closure) share this pool concurrently, so
        # size it for both sets of 7 windows on larger machines instead of one set.
        # Small machines keep the same bounded pool; explicit overrides still win.
        default_workers = min(2 * S.WINDOW_COUNT, max(1, (os.cpu_count() or 2) // 2))
        self._window_workers = max(1, min(2 * S.WINDOW_COUNT,
                                    int(os.environ.get('BOX_WINDOW_WORKERS', str(default_workers)))))
        self._window_pool = (ThreadPoolExecutor(max_workers=self._window_workers,
                            thread_name_prefix='rt-window') if self._window_workers > 1 else None)
        self._map_cache = None
        self._gpu = None
        if os.environ.get('BOX_SPEED_TIER', '').strip().lower() == 'tier3_gpu':
            try:
                from drivers.camera import GpuPipeline
                if GpuPipeline.available():
                    self._gpu = GpuPipeline.get_gpu_pipeline()
            except Exception as _ge:
                print(f'[Tier3 GPU] init failed, falling back to CPU: {_ge}')
                self._gpu = None
        if self._gpu is None and os.environ.get('BOX_MAP_CACHE', '1') != '0':
            try:
                import fastcore
                self._map_cache = fastcore.RectificationMapCache(
                    max_bytes=max(0, int(os.environ.get('BOX_MAP_CACHE_MB', '1024'))) * 1024 * 1024)
            except (ImportError, AttributeError):
                pass  # Preserve the existing full rectifier fallback.
        if prefetch:
            from concurrent.futures import ThreadPoolExecutor
            self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix='rt-rectify')

    def _stroke(self, index, direction):
        """Use the R2 stroke only to locate the nonlinear scan scale. Keep pose in the registrar."""
        side = int(not direction)
        c = self._cals[side]
        ref = c.scan_reference
        if not ref:
            return c
        from dataclasses import replace
        start = self._starts[index]
        units, origin = ref["motion_units_per_mm"], ref["motion_start_point"]
        if not np.isfinite(start):
            raise ValueError("Invalid motion start")
        mm = (start - origin) / units
        m = c.source_y_model
        k, v = m.knots_physical_mm, m.knots_source_px
        slope = np.polyfit(k, v, 1)[0]
        shifted = replace(c, source_y_model=replace(m, knots_physical_mm=k + mm,
                                                 knots_source_px=v + slope * mm))
        clock_event('box','stroke_update', index=index, shift_mm=float(mm))
        return shifted

    @timed('box', 'calibration', index_arg=1)
    def _rectify(self, index, image, direction):
        stroke = self._stroke(index, direction)
        reflect = not direction
        if self._gpu is not None:
            from drivers.camera.GpuPipeline import GpuStrip
            rect_gpu, v_bounds = self._gpu.rectify_to_vram(
                index, image, stroke, S.RECTIFY_OPTIONS, reverse_input=reflect)
            self._valid_scan_rows[index] = v_bounds
            return GpuStrip(rect_gpu, self._gpu, index)
        img = image if direction or reflect else cv2.flip(image, 1)
        bounds_box = []
        if self._map_cache is not None:
            import fastcore
            try:
                out = fastcore.rectify_array_fast(img, stroke,
                                                 S.RECTIFY_OPTIONS, map_cache=self._map_cache,
                                                 reverse_input=reflect, valid_bounds_out=bounds_box)
            except (MemoryError, cv2.error):
                self._map_cache = None
                print('[Performance1016] cached remap failed; retrying original uncached path')
        if self._map_cache is None:
            out = S.rectify_image_array(cv2.flip(img,1) if reflect else img, stroke, S.RECTIFY_OPTIONS)
        if len(bounds_box) == 3:
            self._valid_scan_rows[index] = tuple(bounds_box)
        return S.ensure_grayscale(out)

    def measure_subwindows(self, img_a, img_b, a, b, tasks, ox, oy, ow, oh):
        # The texture probe has already chosen its rectangles. Keep OpenCV
        # phase correlation for this sparse, generally low-response case.
        measure_window = S._measure_one_window
        def one(t):
            return measure_window(img_a, img_b, a, b, t[0], t[1], ox, oy, ow, oh)
        if self._window_pool is not None:
            return list(self._window_pool.map(one, tasks))
        return [one(t) for t in tasks]

    def run_windows(self, a, b, tasks, ox, oy, ow, oh):
        # Resolve futures and update LRU on the caller thread, never in workers.
        img_a, img_b = self.get(a), self.get(b)
        measure_window = S._measure_one_window
        options = {}
        fastcore = sys.modules.get('fastcore')
        if fastcore is not None and measure_window is fastcore._measure_one_window_fast:
            from drivers.camera.PackedPhase import correlate, feature
            if self._cals[0].scan_reference:
                options['phase'] = correlate
            if not S.SAT_MASK_ON:
                options['normalize'] = feature

        def measure(task):
            return measure_window(img_a, img_b, a, b, task[0], task[1], ox, oy, ow, oh, **options)
        def solve(windows):
            if self._window_pool is None:
                return [measure(t) for t in windows]
            return list(self._window_pool.map(measure,windows))
        speed_tier = os.environ.get('BOX_SPEED_TIER', '').strip().lower()
        if speed_tier == 'tier3_gpu' and self._gpu is not None and hasattr(img_a, 'gpu') and hasattr(img_b, 'gpu'):
            proposed = self._gpu.run_windows_gpu(img_a.gpu, img_b.gpu, a, b, tasks, ox, oy, ow, oh)
            if proposed is not None and sum(1 for r in proposed if r is not None and S.valid_phase(r)) >= S.MIN_TRUSTED_WINDOWS:
                return proposed
            # Sparse/narrow fallback: download strips lazily and run standard CPU windows
            img_a = img_a.to_cpu()
            img_b = img_b.to_cpu()
        if speed_tier == 'tier2_cpu':
            # Tier 2 Pure CPU fast window phase correlation:
            # Cap window height to 1536 and 2x2 area-downsample before 2D FFT (~6-8x faster),
            # scaling (dx, dy) back by 2.0. Automatically falls back to full-res if < MIN_TRUSTED_WINDOWS.
            from drivers.camera.PackedPhase import correlate as _pp_corr, paired_features as _pp_pf
            _cap_h = int(os.environ.get('BOX_T2_WIN_H', '1536'))
            def _measure_2x(task):
                (rx, ry, rw, rh), wi = task
                if rh > _cap_h:
                    ry = ry + (rh - _cap_h) // 2
                    rh = _cap_h
                pa = S.extract_from_canvas_rect(img_a, a, (rx, ry, rw, rh))
                pb = S.extract_from_canvas_rect(img_b, b, (rx, ry, rw, rh))
                if pa.size == 0 or pb.size == 0 or pa.shape[0] < 64 or pa.shape[1] < 64:
                    return None
                dw, dh = pa.shape[1] // 2, pa.shape[0] // 2
                pa2 = cv2.resize(pa, (dw, dh), interpolation=cv2.INTER_AREA)
                pb2 = cv2.resize(pb, (dw, dh), interpolation=cv2.INTER_AREA)
                fa, fb = _pp_pf(pa2, pb2)
                if fa is None or fb is None:
                    dx = dy = resp = float('nan')
                else:
                    (dx2, dy2), resp = _pp_corr(fa, fb)
                    dx, dy = float(dx2) * 2.0, float(dy2) * 2.0
                gx = cv2.absdiff(pa2[:, 1:], pa2[:, :-1]) if pa2.shape[1] > 1 else None
                gy = cv2.absdiff(pa2[1:], pa2[:-1]) if pa2.shape[0] > 1 else None
                return {
                    'pair': f"{int(a['index'])}_{int(b['index'])}",
                    'a_index': int(a['index']), 'b_index': int(b['index']),
                    'transition': S.transition_label(a, b),
                    'window_index': int(wi),
                    'final_x_band': S.band_label(wi, S.WINDOW_COUNT),
                    'phase_dx_px_pre_rotation': dx,
                    'phase_dy_px_pre_rotation': dy,
                    'phase_response': float(resp),
                    'lane_grad': float(gx.mean(dtype=np.float32)) if gx is not None and gx.size else 0.0,
                    'scan_grad': float(gy.mean(dtype=np.float32)) if gy is not None and gy.size else 0.0,
                    'overlap_w': int(ow), 'overlap_h': int(oh),
                    'a_canvas_x': int(a['canvas_x']), 'a_canvas_y': int(a['canvas_y']),
                    'b_canvas_x': int(b['canvas_x']), 'b_canvas_y': int(b['canvas_y']),
                    'sat_frac': round(max(S.sat_share(pa2), S.sat_share(pb2)), 4),
                    'peak_strength': None, 'rival_ratio': None, 'rival_dist_px': None,
                    'response_flip': None, 'degenerate': 0,
                }
            fast_tasks = [((ox + max(0, (ow - min(ow, max(S.MIN_WINDOW_H, abs(int(b['canvas_x']) - int(a['canvas_x']))))) // 2),
                            y, min(ow, max(S.MIN_WINDOW_H, abs(int(b['canvas_x']) - int(a['canvas_x'])))), h), i)
                          for (_, y, _, h), i in tasks]
            proposed = (list(self._window_pool.map(_measure_2x, fast_tasks))
                        if self._window_pool is not None else [_measure_2x(t) for t in fast_tasks])
            if sum(1 for r in proposed if r is not None and S.valid_phase(r)) >= S.MIN_TRUSTED_WINDOWS:
                return proposed
        span = abs(int(b["canvas_x"]) - int(a["canvas_x"]))
        # A repeat in the same direction provides a closure check. Keep
        # the full adjacent pair and the same seven stations. Reduce only
        # the closure work, preserving native resolution and its fallback.
        if (a["direction"] == b["direction"]
                and ow >= S.MIN_WINDOW_H and span >= 2*S.MIN_WINDOW_H):
            size = min(ow,384)
            length = 1536
            local = [((ox+(ow-size)//2, y+max(0,h-length)//2,size,min(length,h)), i)
                     for (_,y,_,h),i in tasks]
            proposed = solve(local)
            if sum(1 for r in proposed if r is not None and S.valid_phase(r)) >= S.MIN_TRUSTED_WINDOWS:
                return proposed
        if self._cals[0].scan_reference and 2 * S.MIN_WINDOW_H <= span < ow:
            # When structure is concentrated into too few windows, the
            # short proposal measures mostly background. Go straight to
            # full support and the existing independent subwindow check.
            # Use the same contrast levels as that check and the full pass.
            def contrast(image, record, rect):
                patch = S.extract_from_canvas_rect(image,record,rect)
                return cv2.meanStdDev(patch)[1].item() if patch.size else 0.
            levels = [min(contrast(img_a,a,rect),contrast(img_b,b,rect))
                      for rect,_ in tasks]
            strong = sum(v >= 8. for v in levels)
            if not 0 < strong < S.MIN_TRUSTED_WINDOWS:
                start = ox + (ow-span)//2
                proposed = solve([((start,y,span,h),i) for (_,y,_,h),i in tasks])
                if sum(1 for r in proposed if r is not None and S.valid_phase(r)) >= S.MIN_TRUSTED_WINDOWS:
                    return proposed
            tasks = [task for task,v in zip(tasks,levels) if v >= 3.]
        return solve(tasks)

    def put_raw(self, index, image, direction, start=None):
        self._starts[index] = start
        self._raws[index] = image
        if self._pool is not None:
            self._futures[index] = self._pool.submit(self._rectify, index, image, direction)

    def drop_raw(self, index):
        self._raws.pop(index, None)
        self._starts.pop(index, None)
        self._valid_scan_rows.pop(index, None)
        fut = self._futures.pop(index, None)
        if fut is not None and not fut.done():
            fut.cancel()

    def get(self, record):
        index = int(record["index"])
        if index in self._rect:
            img = self._rect.pop(index)
            self._rect[index] = img
            return img
        fut = self._futures.pop(index, None)
        if fut is not None:
            with clock_span('box', 'calibration_future_wait', index=index):
                out = fut.result()
        else:
            direction = bool(record["direction"])
            out = self._rectify(index, self._raws[index], direction)
        self._rect[index] = out
        while len(self._rect) > 4:
            self._rect.popitem(last=False)
        return out

    def close(self):
        if self._pool is not None:
            self._pool.shutdown(wait=True)
            self._pool = None
        if self._window_pool is not None:
            self._window_pool.shutdown(wait=True)
            self._window_pool = None
        self._map_cache = None


class RealtimeBandExtractor(object):
    """实时配准裁条。用法（每帧一次，按到达顺序）：

        rt = RealtimeBandExtractor(true_yaml, false_yaml, ...)
        for frame in frames:
            bands = rt.process_frame(image, step, direction, msp)
            for band, y_step in bands:   # 首帧零MSP直接使用原特殊原点，无未来帧等待
                forward(band, y_step)    # 与旧路径 (fresh, y_step) 同口径
    """

    # 滚动裁剪：当前带右缘之外再保留的画布列数（前进向）
    _KEEP_COLS = 6000
    # 20260922 可变带高：不再把 band 压缩为固定 834 行，按真实步距原样出图
    #（app 侧世界坐标/切片器均按 tar_height/sum_tar_height 动态簿记）。

    def __init__(self, true_yaml, false_yaml, *,
                 seam_inset, canvas_start=None, canvas_width, hold_pix,
                 x_base_L, x_base_R, x_invert=None, reverse_scan_bias_px=None,
                 log_cb=None):
        self._yaml = (os.fspath(true_yaml), os.fspath(false_yaml))
        self._seam_inset = int(seam_inset)
        if canvas_start is None or str(canvas_start).strip().lower() in ("", "auto", "none"):
            self._canvas_start = None
        else:
            self._canvas_start = int(canvas_start)
        self._canvas_width = int(canvas_width)
        self._hold_pix = int(hold_pix)
        self._scan_msp_limits = (int(x_base_L), int(x_base_R))
        if x_invert is None or str(x_invert).strip().lower() in ("", "auto", "none"):
            self._reverse_start_scan_offset_px = None
        else:
            self._reverse_start_scan_offset_px = int(x_invert)
        if reverse_scan_bias_px is None or str(reverse_scan_bias_px).strip().lower() in ("", "auto", "none"):
            self._reverse_scan_bias_px = None
        else:
            self._reverse_scan_bias_px = float(reverse_scan_bias_px)
        self._log_cb = log_cb
        # Diagnostic rollback only; no UI or wire-protocol fields are added.
        self._output_coordinates = os.environ.get('BOX_OUTPUT_COORDINATES', 'continuous_machine')
        if self._output_coordinates not in ('continuous_machine', 'legacy_registered'):
            raise ValueError('BOX_OUTPUT_COORDINATES must be continuous_machine or legacy_registered')
        self._reset_state()

    # ------------------------------------------------------------------ state

    def _reset_state(self):
        if getattr(self, '_cache', None) is not None:
            self._cache.close()
        if getattr(self, '_direct_stitcher', None) is not None:
            self._direct_stitcher.close()
        self._direct_stitcher = None
        self._stitcher = None
        self._feed = None
        self._cache = None
        self._infos = []
        self._index = 0            # 下一个到达的帧号
        self._next_to_register = 0 # 下一个待完成配准并裁条的帧号
        self._step_copy = 0.0      # 上一个累计 Step（真实尺度取样边界）
        self._output_window_row0 = None  # 配准坐标系中的固定横向输出窗口
        self._resolved_canvas_start = self._canvas_start
        self._raw_shape_0 = None
        self.last_auto_canvas_start_info = None
        self._scale_bridge_logged = False
        self._output_bridge = ContinuousMachineAnchor()
        self._recent_feed_dx = {}
        self._capture_warn_counts = {}
        self.last_capture_bounds_warning = None
        default_grid = '1' if self._output_coordinates == 'continuous_machine' else '0'
        self._local_grid = LocalSeamGrid() if os.environ.get('BOX_LOCAL_SEAM_GRID',default_grid)=='1' else None
        if self._local_grid and self._output_coordinates != 'continuous_machine':
            raise ValueError('Local seam grid requires continuous machine coordinates')
        self.last_output_coordinate_info = None
        engine_env = os.environ.get('BOX_STITCH_ENGINE', 'direct1pass').strip().lower()
        tier_env = os.environ.get('BOX_SPEED_TIER', '').strip().lower()
        self._use_direct1pass = (
            engine_env in ('', 'direct1pass', '1pass', 'fast')
            and tier_env not in ('tier2_cpu', 'tier3_gpu')
            and self._output_coordinates == 'continuous_machine'
            and self._local_grid is not None
        )

    def close(self):
        if getattr(self, '_direct_stitcher', None) is not None:
            self._direct_stitcher.close()
            self._direct_stitcher = None
        if getattr(self, '_cache', None) is not None:
            self._cache.close()
            self._cache = None

    def reset(self):
        self._reset_state()

    def _log(self, msg):
        if self._log_cb:
            self._log_cb(str(msg))

    # ------------------------------------------------------------------ feed

    def _init_registrar(self):
        # Execute in the image-processing process, including offline replay;
        # setting the tray/UI process alone does not configure this worker.
        from utils.process_performance import configure_process_performance
        performance = configure_process_performance()
        clock_event('box', 'process_performance', **performance)
        self._log('Box process_performance %s' % performance)
        # Bound nested parallelism in the dedicated camera process; respect
        # an already smaller caller setting. Never alter any geometric option.
        # With window-level parallelism active, fewer OpenCV internal threads per
        # call avoid oversubscribing the CPU; env override is for tuning only.
        target_cv_threads = int(os.environ.get('BOX_OPENCV_THREADS', '4'))
        if cv2.getNumThreads() > target_cv_threads:
            cv2.setNumThreads(max(1, target_cv_threads))
        # 加速内核（数值等价，见 fastcore.py 的对照说明）：实时路径必须在
        # 本进程内安装——Camera 跑在 ProcessProxy 子进程里，主进程装过不算
        try:
            import fastcore
            fastcore.install(use_gpu=False, no_diag=True)
        except Exception as exc:
            self._log("RealtimeBandExtractor: fastcore unavailable (%s); "
                      "using the original (slower) path" % exc)
        # 四项逐机常数与校正模型属于同一次标定，必须从两份 YAML 一起读取并核对。
        machine_constants, pair, digests = S.read_stream_calibration(self._yaml)
        geometry = S.MachineGeometry.from_yaml_constants(machine_constants)
        yaml_reverse_scan_offset_px = float(geometry.reverse_scan_offset_px)
        if self._reverse_scan_bias_px is not None:
            geometry = replace(
                geometry,
                reverse_scan_offset_px=yaml_reverse_scan_offset_px + float(self._reverse_scan_bias_px),
            )
            self._log(
                "RealtimeBandExtractor: manual img_stitch_offset=%+.2f px applied "
                "(reverse_scan_offset_px: yaml=%.4f -> effective=%.4f; coarse scan_origin_recovery bypassed)"
                % (self._reverse_scan_bias_px, yaml_reverse_scan_offset_px, geometry.reverse_scan_offset_px))
        geometry.apply()
        true_cal, false_cal = pair
        calibration_identity = []
        for path, calibration, digest in zip(self._yaml, pair, digests):
            calibration_identity.append(dict(path=os.path.abspath(path), sha256=digest,
                                             shape=list(S.target_grid_shape(calibration))))
        clock_event('box', 'calibration_selection', files=calibration_identity,
                    machine_constants=machine_constants,
                    machine_geometry=asdict(geometry),
                    hold_pix=self._hold_pix, seam_inset=self._seam_inset,
                    canvas_start=self._canvas_start, canvas_width=self._canvas_width,
                    x_base=list(self._scan_msp_limits), x_invert=self._reverse_start_scan_offset_px,
                    scan_msp_limits=list(self._scan_msp_limits),
                    reverse_start_scan_offset_px=self._reverse_start_scan_offset_px,
                    reverse_scan_bias_px=self._reverse_scan_bias_px)
        self._cache = _InMemCache(true_cal, false_cal)
        if self._local_grid is not None:
            self._local_grid.use_stroke = bool(true_cal.scan_reference and false_cal.scan_reference)
            self._local_grid.allow_edge_origin_jump = (self._reverse_scan_bias_px is None)

        self._log('Performance1016 windows=%d opencv_threads=%d map_cache_bytes=%d'
                  % (self._cache._window_workers, cv2.getNumThreads(),
                     self._cache._map_cache.max_bytes if self._cache._map_cache is not None else 0))
        from drivers.camera.ExactAxisWarp import lane_workers
        clock_event('box', 'exact_resampling_profile',
                    axis_exact=os.environ.get('BOX_EXACT_AXIS_REMAP', '1') != '0',
                    direct_crop=os.environ.get('BOX_DIRECT_CROP', '1') != '0',
                    fixed_axis_map=os.environ.get('BOX_FIXED_AXIS_MAP', '1') != '0',
                    axis_workers=lane_workers(), window_workers=self._cache._window_workers,
                    opencv_threads=cv2.getNumThreads())
        self._feed = S.CausalInfoFeed(self._infos)
        # v7 标定自带 cross_term：在线 skew 冷启动归零（双计保护，与离线一致）
        zeroed = S._yaml_requires_online_skew_zero([self._yaml[0], self._yaml[1]])
        if zeroed:
            skew_s, antisym = 0.0, 0.0
        else:
            skew_s, antisym = S.COLD_START_SKEW_S, S.COLD_START_ANTISYM
        self._stitcher = S.StreamingStitcher(
            data_dir='.', feed=self._feed,
            true_calibration=true_cal, false_calibration=false_cal,
            true_yaml=self._yaml[0], false_yaml=self._yaml[1],
            skew_s=skew_s, antisym=antisym,
            subpixel=True, online_fit=True, loop_closure=True, feedback=True,
            rectified_cache=self._cache,
            x_feedback=True, x_loop_mode='adjacent-first',
            subpixel_x=True, x_local_pose=False,
            seam_inset_px=self._seam_inset,
            retain_latest_registered_strip=True,
            materialize_canvas=False,
            allow_scan_origin_recovery=(self._reverse_scan_bias_px is None))
        self._log(
            "RealtimeBandExtractor: registrar ready (yaml machine_constants: "
            "feed_step_units_per_calibrated_px=%.7f, scan_msp_units_per_calibrated_px=%.7f, "
            "reverse_feed_offset_px=%.4f, reverse_scan_offset_px=%.4f, feed_seam_inset_px=%d)"
            % (geometry.feed_step_units_per_calibrated_px, geometry.scan_msp_units_per_calibrated_px,
               geometry.reverse_feed_offset_px, geometry.reverse_scan_offset_px, self._seam_inset))

    def _init_direct1pass(self):
        from utils.process_performance import configure_process_performance
        performance = configure_process_performance()
        clock_event('box', 'process_performance', **performance)
        self._log('Box process_performance %s' % performance)
        from drivers.camera.Direct1PassStitcher import Direct1PassStitcher
        self._direct_stitcher = Direct1PassStitcher(
            self._yaml[0], self._yaml[1],
            canvas_start=self._canvas_start,
            canvas_width=self._canvas_width,
            hold_pix=self._hold_pix,
            x_base_L=self._scan_msp_limits[0],
            x_base_R=self._scan_msp_limits[1],
            x_invert=self._reverse_start_scan_offset_px,
            reverse_scan_bias_px=self._reverse_scan_bias_px,
            log_cb=self._log_cb,
        )
        self._log(
            "RealtimeBandExtractor: [Direct1Pass] 单遍直采+小ROI轻量2D闭环极速引擎已启动（纯CPU；"
            "设 BOX_STITCH_ENGINE=legacy 可随时切回原全图闭环）")

    @timed('box', 'process_frame', self_index='_index')
    def process_frame(self, image, step, direction, msp, *, on_band=None):
        """校正并配准一帧，返回由当前帧直接提取的 [(band, y_step), ...]。"""
        if self._use_direct1pass and self._stitcher is None:
            if self._direct_stitcher is None:
                try:
                    self._init_direct1pass()
                except Exception as exc:
                    self._log(
                        "RealtimeBandExtractor: Direct1Pass init failed (%s); "
                        "falling back to legacy full-frame registrar" % exc)
                    self._use_direct1pass = False
                    self._direct_stitcher = None
            if self._direct_stitcher is not None:
                res = self._direct_stitcher.process_frame(image, step, direction, msp)
                self._resolved_canvas_start = self._direct_stitcher.resolved_canvas_start
                self.last_auto_canvas_start_info = self._direct_stitcher.last_auto_canvas_start_info
                self.last_capture_bounds_warning = self._direct_stitcher.last_capture_bounds_warning
                bands = []
                if res is not None:
                    band, y_step = res
                    bands.append((band, y_step))
                    clock_event('box', 'band_computed', index=self._index,
                                latest_input=self._index, rows=int(band.shape[0]),
                                machine_bounds=getattr(y_step, 'machine_bounds', None))
                    if on_band is not None:
                        on_band(band, y_step)
                self._index += 1
                return bands

        if self._stitcher is None:
            self._init_registrar()
        if self._raw_shape_0 is None:
            self._raw_shape_0 = (int(image.shape[0]), int(image.shape[1]))
        self._infos.append({"Info": {"Step": float(step),
                                     "Direction": bool(direction),
                                     "MotionStartPoint": float(msp)},
                            "RealtimePath": "rt://%d.tif" % self._index})
        self._feed.arrive(self._index)
        self._cache.put_raw(self._index, image, bool(direction), float(msp))

        bands = []
        while self._next_to_register <= self._index:
            ok, _why = self._stitcher.can_place(self._next_to_register)
            if not ok:
                clock_event('box', 'registration_wait_for_input', index=self._next_to_register,
                            latest_input=self._index, reason=str(_why))
                break
            with clock_span('box', 'registration', index=self._next_to_register):
                self._stitcher.push(self._next_to_register)
            record = self._stitcher.records[-1]
            scan_origin = record.get('scan_origin_recovery')
            if scan_origin is not None:
                self._log('Scan origin recovered frame=%d shift=%+.3fpx matching_windows=%d' %
                          (self._next_to_register,scan_origin['shift_px'],len(scan_origin['matches'])))
                clock_event('box','scan_origin_recovered',index=self._next_to_register,**scan_origin)
            if self._next_to_register == 0 and record['zero_msp_special']:
                self._log('Startup zero-MSP: existing special origin used directly; no future-frame wait')
                clock_event('box', 'startup_zero_origin', index=0,
                            latest_input=self._index, repair_method=record['repair_method'])
            elif record['zero_msp_special']:
                self._log('Zero-MSP frame=%d: %s; original machine interval preserved'
                          % (self._next_to_register, record['repair_method']))
                clock_event('box', 'zero_msp_origin', index=self._next_to_register,
                            latest_input=self._index, original_msp=record['original_msp'],
                            repair_method=record['repair_method'],
                            repair_sources=record['repair_sources'])
            verification = record.get('adjacent_residual_validation')
            if verification is not None:
                self._log('Registration independent NCC frame=%d accepted=%s windows=%d residual=%+.4f cost=%.2fms'
                          % (self._next_to_register, verification['accepted'],
                             verification['valid_windows'], verification['proposed_dy_px'],verification['duration_ms']))
                clock_event('box', 'registration_independent_check', index=self._next_to_register,
                            **verification)
            band = self._extract_registered_band(self._next_to_register)
            if band is not None:
                bands.append(band)
                clock_event('box', 'band_computed', index=self._next_to_register,
                            latest_input=self._index, rows=int(band[0].shape[0]),
                            machine_bounds=getattr(band[1], 'machine_bounds', None))
            self._cache.drop_raw(self._next_to_register - 3)
            self._next_to_register += 1
            # Publish a completed band immediately; keep registration in order.
            # The callback only queues the band, never changes geometry/state.
            if band is not None and on_band is not None:
                on_band(*band)
        self._index += 1
        clock_event('box', 'batch_released', input_index=self._index-1, count=len(bands))
        return bands

    def feed_frame(self, image, step, direction, msp):
        """兼容旧调用名；新代码请使用 process_frame。"""
        return self.process_frame(image, step, direction, msp)

    # ------------------------------------------------------------------ band

    @staticmethod
    def compute_auto_x_invert(x_base_L, x_base_R, d_msp_y, true_height, false_y_offset_px=0.0):
        """由标定尺寸与左右扫描基准推算反扫开局(frame 0)首帧偏移，使正/反开局裁到同一布边。"""
        return int(round((float(x_base_R) - float(x_base_L)) / float(d_msp_y)
                         - float(true_height) - float(false_y_offset_px)))

    @staticmethod
    def compute_1d_raw_support(calibration, raw_shape):
        """解析计算一帧原图经标定校正后，完全落在原图有效像素内的横向行区间 [lo, hi)。"""
        import fastcore
        grid = S.build_output_vectors(
            S.normalize_target_full_ranges_mm(calibration.target_full_ranges_mm),
            calibration.target_grid_pixels_per_mm, "board_transposed",
            y_scale=calibration.target_grid_y_scale,
            target_axis_directions=calibration.target_grid_axis_directions,
        )
        _mx, my, _sx, sy = fastcore.separable_maps(calibration, grid, raw_shape)
        sy_min = float(np.min(sy)) if sy is not None else 0.0
        sy_max = float(np.max(sy)) if sy is not None else 0.0
        good = (my >= max(0.0, -sy_min)) & (my <= (float(raw_shape[0]) - 1.0 - max(0.0, sy_max)))
        ix = np.flatnonzero(good)
        if len(ix) == 0:
            return 0, int(len(my)), int(len(my))
        return int(ix[0]), int(ix[-1]) + 1, int(len(my))

    @classmethod
    def compute_auto_canvas_start(cls, true_cal, false_cal, raw_shape,
                                  x_base_L, x_base_R, d_msp_y, false_y_offset_px,
                                  canvas_width):
        """首帧一次性解析计算居中且左右留足余量的画布开始位置（~1.5 ms，零额外 remap）。"""
        import time
        t0 = time.perf_counter()
        t_lo, t_hi, true_H = cls.compute_1d_raw_support(true_cal, raw_shape)
        f_lo, f_hi, _ = cls.compute_1d_raw_support(false_cal, raw_shape)
        auto_x_inv = cls.compute_auto_x_invert(
            x_base_L, x_base_R, d_msp_y, true_H, false_y_offset_px)
        t_span = t_hi - t_lo
        stroke_px = (float(x_base_R) - float(x_base_L)) / float(d_msp_y)
        ref_fallback = False
        eff_x_inv = auto_x_inv
        # 若左右扫描基准与当前采集宽度明显不匹配（例如换了采集幅宽却忘了改右基准），
        # 用当前 raw_shape 有效宽度 + 典型扫描过冲(1000 px)兜底估算反扫位置。
        if not (x_base_R > x_base_L and -1000.0 <= (stroke_px - t_span) <= 6000.0):
            ref_fallback = True
            eff_x_inv = int(round(float(t_span) + 1000.0 - float(true_H) - float(false_y_offset_px)))
        ss_lo = max(t_lo, f_lo - eff_x_inv)
        ss_hi = min(t_hi, f_hi - eff_x_inv)
        base_L = int(float(x_base_L) / float(d_msp_y)) if float(x_base_L) > 0 else 0
        if 0 <= base_L < true_H // 2:
            z0_lo = t_lo + base_L
        else:
            z0_lo = t_lo
        all_lo = max(ss_lo, z0_lo)
        all_hi = ss_hi
        W = int(canvas_width)
        if all_hi - all_lo >= W + 256:
            lo, hi, tier = all_lo, all_hi, "all_including_msp0"
        elif all_hi - all_lo >= W:
            lo, hi, tier = all_lo, all_hi, "tight_msp0"
        elif ss_hi - ss_lo >= W:
            lo, hi, tier = ss_lo, ss_hi, "steady_only"
        else:
            lo, hi, tier = ss_lo, ss_hi, "overflow"
        start = max(0, int(round((lo + hi - W) / 2.0)))
        mm_per_px = float(d_msp_y) / 10000.0
        cost_ms = (time.perf_counter() - t0) * 1000.0
        info = dict(
            canvas_start=start,
            canvas_width=W,
            all_valid=[int(all_lo), int(all_hi)],
            steady_valid=[int(ss_lo), int(ss_hi)],
            margin_left_px=int(start - all_lo),
            margin_right_px=int(all_hi - (start + W)),
            margin_left_mm=round((start - all_lo) * mm_per_px, 1),
            margin_right_mm=round((all_hi - (start + W)) * mm_per_px, 1),
            steady_margin_left_px=int(start - ss_lo),
            steady_margin_right_px=int(ss_hi - (start + W)),
            tier=tier,
            ref_fallback=ref_fallback,
            eff_x_invert=int(eff_x_inv),
            cost_ms=round(cost_ms, 2),
        )
        return start, info

    def _anchor_output_window(self):
        """首帧锚定固定输出窗口（支持自动计算居中画布起点及反扫首帧偏移，后续帧完全固定）。"""
        rec0 = self._stitcher.records[0]
        d0 = bool(rec0["direction"])
        # MSP 编码器单位/像素来自当前两份标定 YAML；Box 不再维护一份
        # 由固定 DPI 推导出的平行尺度。
        scan_msp_units_per_calibrated_px = float(self._stitcher.scan_msp_units_per_calibrated_px)
        true_height = int(self._stitcher.true_shape[0])
        reverse_scan_offset_px = float(S.Y_OFFSET_FALSE_PX or 0.0)
        auto_reverse_start_px = self.compute_auto_x_invert(
            *self._scan_msp_limits, scan_msp_units_per_calibrated_px, true_height, reverse_scan_offset_px)
        use_auto_inv = (self._reverse_start_scan_offset_px is None
                        or os.environ.get("BOX_AUTO_START_OFFSET", "0") == "1")
        reverse_start_px = auto_reverse_start_px if use_auto_inv else int(self._reverse_start_scan_offset_px)
        if not use_auto_inv and not d0 and abs(reverse_start_px - auto_reverse_start_px) > 50:
            self._log(
                "RealtimeBandExtractor: WARNING configured img_stitch_offset=%d differs from "
                "reverse scan start auto value=%d by %+d px (scan_msp_limits=[%d,%d], true_H=%d); "
                "if capture width/machine changed, clear img_stitch_offset for auto or update it"
                % (reverse_start_px, auto_reverse_start_px, reverse_start_px - auto_reverse_start_px,
                   *self._scan_msp_limits, true_height))
        if self._canvas_start is None:
            canvas_start_used, auto_info = self.compute_auto_canvas_start(
                self._stitcher.true_calibration, self._stitcher.false_calibration,
                self._raw_shape_0, *self._scan_msp_limits,
                scan_msp_units_per_calibrated_px, reverse_scan_offset_px, self._canvas_width)
            self._resolved_canvas_start = canvas_start_used
            self.last_auto_canvas_start_info = auto_info
            start_mode = "auto"
            self._log(
                "RealtimeBandExtractor: auto scan_crop_start_px=%d (scan_width_px=%d, valid=%s, "
                "margin_L=%dpx/%.1fmm, margin_R=%dpx/%.1fmm, tier=%s, ref_fallback=%s, cost=%.2fms)"
                % (canvas_start_used, self._canvas_width, auto_info["all_valid"],
                   auto_info["margin_left_px"], auto_info["margin_left_mm"],
                   auto_info["margin_right_px"], auto_info["margin_right_mm"],
                   auto_info["tier"], auto_info["ref_fallback"], auto_info["cost_ms"]))
            if auto_info["ref_fallback"]:
                self._log(
                    "RealtimeBandExtractor: WARNING stitch_left_ref/stitch_right_ref (%d/%d) "
                    "does not match raw_shape=%s; fallback scan-span estimate was used for auto canvas_start"
                    % (*self._scan_msp_limits, self._raw_shape_0))
            if auto_info["tier"] in ("steady_only", "overflow"):
                self._log(
                    "RealtimeBandExtractor: WARNING canvas_width=%d is tight/wider than common valid span %s (tier=%s)"
                    % (self._canvas_width, auto_info["all_valid"], auto_info["tier"]))
        else:
            canvas_start_used = int(self._canvas_start)
            self._resolved_canvas_start = canvas_start_used
            self.last_auto_canvas_start_info = None
            start_mode = "manual"
        base = int(self._scan_msp_limits[0 if d0 else 1] / scan_msp_units_per_calibrated_px)
        align0 = round(float(rec0["original_msp"]) / scan_msp_units_per_calibrated_px) - base
        e0 = align0 + (0 if d0 else reverse_start_px)
        self._output_window_row0 = int(rec0["canvas_y"]) + canvas_start_used + e0
        self._log("RealtimeBandExtractor: scan crop anchored canvas_row0=%d "
                  "(registered_scan_origin_px=%d, scan_crop_start_px=%d [mode=%s], scan_start_alignment_px=%d, "
                  "d0=%s, reverse_start_scan_offset_px=%d [auto=%d, mode=%s])"
                  % (self._output_window_row0, rec0["canvas_y"],
                     canvas_start_used, start_mode, e0, d0, reverse_start_px, auto_reverse_start_px,
                     "auto" if use_auto_inv else "configured"))

    @timed('box', 'crop_band', index_arg=1)
    def _extract_registered_band(self, k):
        """按最终配准位姿直接从第 k 个当前帧提取打印条带。"""
        if self._output_window_row0 is None:
            self._anchor_output_window()
        st = self._stitcher
        rec = st.records[k]
        # Reference-canvas seam cropping must not remove available current-frame
        # pixels needed by a longer 2pass print band. No pad/resize/shift here.
        current = st.take_latest_registered_strip(k, full_frame=True)

        # 相机侧使用 yaml 的实测尺度；以累计 Step 分别取整再相减，保证长距离上
        # 两个累计 Step 端点分别换算到标定像素，再相减取得相机侧的取样行数。
        step = float(self._infos[k]["Info"]["Step"])
        feed_step_units_per_calibrated_px = st.feed_step_units_per_calibrated_px
        source_rows = (int(round(step / feed_step_units_per_calibrated_px))
                       - int(round(self._step_copy / feed_step_units_per_calibrated_px)))
        machine_start = float(self._step_copy)
        self._step_copy = step
        nominal_source_rows = source_rows
        measured_dx = None
        if k > 0 and st.frames:
            frame = st.frames[-1]
            if int(frame.get("index", -1)) == int(k):
                value = frame.get("measured_dx_px")
                if value is not None and np.isfinite(float(value)):
                    measured_dx = float(value)
                    bucket = int(round(nominal_source_rows / 16.0))
                    hist = self._recent_feed_dx.setdefault(bucket, [])
                    hist.append(measured_dx)
                    if len(hist) > 8:
                        del hist[:-8]
                    if self._local_grid is None:
                        source_rows = int(round(float(source_rows) + measured_dx))
                        self._log("RealtimeBandExtractor: measured forward frame=%d nominal=%d residual=%+.3f actual=%d"
                                  % (k, nominal_source_rows, measured_dx, source_rows))
        if source_rows <= 0:
            return None
        if not self._scale_bridge_logged:
            self._log("RealtimeBandExtractor: first source span=%d rows feed_step_units_per_calibrated_px=%.7f local_step_grid=%s"
                      % (source_rows, feed_step_units_per_calibrated_px, self._local_grid is not None))
            self._scale_bridge_logged = True

        sw = int(rec["corrected_width"])           # 条带 swath 向宽度
        r_hi = sw - self._hold_pix
        r_lo = max(0, r_hi - source_rows)
        source_rows = r_hi - r_lo
        # 当前帧内的前进向范围。current 已包含配准反馈、亚像素和局部形变，
        # 保留完整配准帧的尾部；这里只读取当前帧本身，不从参考画布回读。
        c0_local = sw - 1 - r_hi
        c1_local = sw - 1 - r_lo
        if c0_local < 0 or c1_local > current.shape[1]:
            raise RuntimeError(
                "registered band columns [%d,%d) exceed full current frame width %d "
                "(frame=%d, corrected_width=%d, seam_inset=%d, hold_pix=%d, rows=%d)"
                % (c0_local, c1_local, current.shape[1], k, sw,
                   int(rec['seam_inset_px']), self._hold_pix, source_rows))

        window_row0 = int(self._output_window_row0)
        W = self._canvas_width
        row0_local = window_row0 - int(rec["canvas_y"])
        row1_local = row0_local + W
        src_row0 = max(0, row0_local)
        src_row1 = min(current.shape[0], row1_local)
        if src_row1 <= src_row0:
            raise RuntimeError(
                "output window [%d,%d) does not intersect current frame rows [0,%d)"
                % (row0_local, row1_local, current.shape[0]))
        # Continuous-machine output remaps directly from `current` below.
        # Its old transposed copy/padding was immediately discarded. Keep that
        # original extraction for legacy mode and the diagnostic rollback.
        direct_crop = (self._output_coordinates == 'continuous_machine'
                       and os.environ.get('BOX_DIRECT_CROP', '1') != '0')
        copied_width = src_row1 - src_row0
        if not direct_crop:
            block = current[src_row0:src_row1, c0_local:c1_local]
            extracted = block[:, ::-1].T.copy()
            if copied_width == W:
                band = extracted
            else:
                band = np.zeros((source_rows, W), dtype=current.dtype)
                dst0 = max(0, -row0_local)
                band[:, dst0:dst0 + copied_width] = extracted
        if copied_width != W:
            self._log(
                "RealtimeBandExtractor: output window padded from current frame only "
                "(frame=%d, local_rows=[%d,%d), copied=%d/%d)"
                % (k, row0_local, row1_local, copied_width, W))
        valid_info = self._cache._valid_scan_rows.get(k) if self._cache is not None else None
        if valid_info is not None:
            v_lo, v_hi, raw_h = valid_info
            miss_left = max(0, int(v_lo) - int(row0_local))
            miss_right = max(0, int(row1_local) - int(v_hi))
            if miss_left > 0 or miss_right > 0:
                dir_flag = bool(rec["direction"])
                cnt = self._capture_warn_counts.get(dir_flag, 0) + 1
                self._capture_warn_counts[dir_flag] = cnt
                warn_info = dict(
                    index=int(k),
                    direction=dir_flag,
                    raw_height=int(raw_h),
                    valid_local_rows=[int(v_lo), int(v_hi)],
                    window_local_rows=[int(row0_local), int(row1_local)],
                    missing_left_px=int(miss_left),
                    missing_right_px=int(miss_right),
                    warning_count_for_direction=int(cnt),
                )
                self.last_capture_bounds_warning = warn_info
                clock_event('box', 'capture_bounds_warning', **warn_info)
                if cnt == 1 or cnt % 20 == 0:
                    dir_label = "正扫" if dir_flag else "反扫"
                    self._log(
                        "RealtimeBandExtractor: WARNING [采图范围不足防呆] frame=%d (%s) "
                        "输出裁窗 local_rows=[%d,%d) 超出原图有效像素 [%d,%d) "
                        "(左缺 %dpx / 右缺 %dpx, raw_H=%d); "
                        "越界区域已自动置黑(0)防拉丝，打印不中断。"
                        "建议增大该档位相机采集行高，或向布料侧调整反扫起点MSP/画布起点"
                        % (k, dir_label, row0_local, row1_local, v_lo, v_hi,
                           miss_left, miss_right, raw_h))
        # 可变带高真实几何：不重采样到固定834行。source_rows 以YAML尺度和
        # JSON编码器为名义值，再由相邻帧图像观测修正，app侧按实际高度动态簿记。

        output_step = MachineStep(source_rows, machine_start, step)
        if self._output_coordinates == 'continuous_machine':
            compensation = float(rec['skew_model_y_px']) + float(rec['adjacent_y_refine_px'])
            shifts, bridge_info = self._output_bridge.rows(compensation, source_rows)
            if bridge_info['transition_mix']:
                clock_event('box', 'output_coordinate_transition_adjusted', index=k,
                            compensation_px=compensation, native_rows=source_rows, **bridge_info)
                self._log('OutputCoordinates frame=%d flattened transition: nominal shear=%.6f actual shear=%.6f'
                          % (k, bridge_info['nominal_shear'], bridge_info['max_shear']))
            # Same current registered pixels as the validated offline candidate;
            # remap affects output only, never the registrar reference canvas.
            h, w = (source_rows, W) if direct_crop else band.shape
            if self._local_grid is not None:
                # A provisional centre for the overlap search, in source rows.
                # Each lateral station measures its own start in the current frame.
                registration = None
                if st.frames and st.frames[-1].get('index') == k:
                    registration = (bool(rec['direction']), st.frames[-1]['trusted_windows'],
                                    not rec['zero_msp_special'])
                if measured_dx is not None:
                    search_dx = measured_dx
                else:
                    bucket = int(round(nominal_source_rows / 16.0))
                    hist = self._recent_feed_dx.get(bucket)
                    search_dx = float(np.median(hist)) if hist else 0.0
                max_search = max(1, int(0.018 * source_rows))
                search_off = int(np.clip(-round(search_dx), -max_search, max_search))
                source = RegisteredBand(current,c1_local-1,row0_local,shifts,w,
                                        search_offset=search_off,
                                        registration=registration,
                                        wide_scan_recovery=('scan_origin_recovery' in rec or
                                            (k>0 and 'scan_origin_recovery' in st.records[k-1])))
                band,output_step,grid_info = self._local_grid.render(source,machine_start,step)
                clock_event('box','local_seam_grid',index=k,
                            sampler=('cuda_gpu' if grid_info.get('gpu_pipeline') else ('native_cpu' if GridSampler.available(source) else 'numpy_opencv')),
                            scan_stations=grid_info['x_stations'], scan_seam_max_px=grid_info['x_seam_max_px'],
                            feed_step_units_per_output_row=self._local_grid.units,
                            **grid_info)
            else:
                map_x = np.broadcast_to((c1_local-1-np.arange(h,dtype=np.float32))[:,None], (h,w)).copy()
                map_y = row0_local + shifts[:,None] + np.arange(w,dtype=np.float32)[None,:]
                band = cv2.remap(current, map_x, map_y, cv2.INTER_LINEAR,
                                 borderMode=cv2.BORDER_CONSTANT, borderValue=0)
            self.last_output_coordinate_info = dict(index=k, mode=self._output_coordinates,
                                                    compensation_px=compensation, **bridge_info)
            self._log('OutputCoordinates mode=continuous_machine frame=%d scan_correction_px=%+.6f scan_start_shift_px=%+.6f scan_end_shift_px=%+.6f shear=%.7f'
                      % (k, compensation, bridge_info['start_shift_px'], bridge_info['end_shift_px'], bridge_info['max_shear']))
        else:
            self.last_output_coordinate_info = dict(index=k, mode='legacy_registered')

        clock_event('box', 'band_output_geometry', index=k,
                    input_shape=list(current.shape), corrected_width=sw,
                    reference_seam_inset=int(rec['seam_inset_px']),
                    source_columns=[c0_local, c1_local], rows=len(band), native_rows=source_rows,
                    output_width=W, output_window_row0=window_row0,
                    row0_local=row0_local, canvas_y=int(rec['canvas_y']),
                    msp=float(rec['original_msp']), direction=bool(rec['direction']),
                    canvas_start=self._resolved_canvas_start,
                    canvas_start_auto=(self._canvas_start is None),
                    x_base=list(self._scan_msp_limits), x_invert=self._reverse_start_scan_offset_px,
                    scan_crop_start_px=self._resolved_canvas_start, scan_width_px=W,
                    scan_crop_canvas_row0=window_row0, feed_source_columns=[c0_local, c1_local],
                    coordinate_mode=self._output_coordinates)

        # 滚动裁剪：只删右侧（高位）已转发旧列 —— col↔raw_x = col + x_of_col0，
        # 删高位列不改变任何现存坐标，簿记零调整
        # 参考画布只用于后续帧间匹配；裁条完成后限制其长度，输出不依赖它。
        c1_canvas = int(rec["canvas_x"]) + c1_local
        keep_n = c1_canvas + self._KEEP_COLS
        if st._canvas_shape[1] > keep_n:
            # Pair measurements use the calibrated frame cache. Real-time mode
            # only needs the canvas extent/origin to reproduce batch placement.
            st._canvas_shape = st._canvas_shape[0], keep_n
            if st._max_col is not None:
                st._max_col = min(int(st._max_col), keep_n)

        # band 高度 = y_step = source_rows（本pass图像实测推进量），
        # 两者天然一致；app 侧 send_tar 记录 tar_height=band.shape[0]、
        # real_step_by_index=source_rows，匹配世界坐标走 sum_tar_height。
        return band, output_step


# 旧名称仅保留给诊断脚本和外部代码兼容；运行日志和主链路均使用新名称。
StreamRealtime = RealtimeBandExtractor
