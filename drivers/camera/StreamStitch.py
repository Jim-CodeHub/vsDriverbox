# -*- coding: utf-8 -*-
r"""StreamStitch.py — 把 delivery 的流式拼接器接进 vsDriverbox 的离线拼接。

被合入的三个脚本（与 testdata 里的验证副本逐字节一致，放在**项目根目录**）：
    stitch_stream_final.py     基础拼接（几何的唯一权威实现）
    stitch_stream_finalv2.py   基础拼接 + 边缘视差补偿（一步出成图）
    fastcore.py                加速内核（可分离建图，数值等价）

为什么放在项目根目录而不是 drivers/camera/
------------------------------------------
fastcore 通过**模块名** `import stitch_stream_final` 给拼接器打补丁，并且要在
多进程 worker（Windows spawn，各自重新 import）里重新打补丁。若作为包内模块
（drivers.camera.stitch_stream_final）导入，worker 里 `import stitch_stream_final`
会失败、补丁装不上（已实测）。放在根目录后模块名与 delivery 一致，父进程和
spawn 出的 worker 都能按原名导入同一个模块，脚本零修改即可工作。

设计要点
--------
- **进程内调用**：改写 sys.argv 后直接调 v1 / v2 的 main()，不再套子进程。
  打包成 exe 后 sys.executable 指向 exe 自身，"python 脚本.py" 式的子进程在
  现场会失效；进程内调用在源码 / exe 两种模式下行为一致。v1 自己的
  --workers N 并行管线在主进程里正常 spawn（main.py 已有 freeze_support()）。
- **加速默认开启**（delivery 同款）：fast=True 时先 fastcore.install()
  （可分离建图 + 砍纯诊断 FFT，数值等价，见该文件的对照说明），装不上就
  自动退回原路径并记日志。GPU warp 默认关：CPU warp 确定性更好、不需要
  torch（交付验证的参考图就是 CPU warp 产物；要开有 stream_gpu_warp 键）。
- **两步编排**：先 v1（基础拼接）出 `_base_stitch/`，再 v2 `--from-run` 做
  边缘视差补偿；补偿失败（例如整卷没有贯穿的强边）自动退回未补偿的基础图。
- **逐机常数**从两份标定 YAML 的 `machine_constants` 段读取并交叉核对；界面只保留
  拼接策略参数 `seam_inset`，避免标定值与配置值形成两个真相来源。

用法（进程内）：
    from drivers.camera import StreamStitch
    result = StreamStitch.run_stream_stitch(
        data_dir=r"D:\vsDriverbox\cap\20260903180520",
        true_yaml=r"calib\4_final_calib.yaml",
        false_yaml=r"calib\5_final_calib.yaml",
        log_cb=logger.info)
    canvas = result["canvas"]      # np.ndarray，同旧 stitch_from_json 的返回
"""
from __future__ import annotations

import os
import shutil
import sys

import numpy as np
import yaml
from PIL import Image

Image.MAX_IMAGE_PIXELS = None

DEFAULT_SEAM_INSET = 384
DEFAULT_WORKERS = 8


def resolve_calib_path(path):
    """与 Camera.ImageStitch._resolve_calib_path 相同的相对路径解析。"""
    if not path or os.path.isabs(path) or os.path.exists(path):
        return path
    base = getattr(sys, "_MEIPASS", None) or os.path.dirname(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    candidate = os.path.join(base, path)
    return candidate if os.path.exists(candidate) else path


def validate_calibration_pair(true_yaml, false_yaml):
    """Resolve and validate the two schema-v7 delivery calibrations.

    Realtime extraction and offline streaming must consume one registered pair.
    The four machine constants are part of that pair and must agree; accepting a
    missing/stale side would silently switch the coordinate system mid-chain.

    :return: ``(resolved_true, resolved_false, machine_constants)``
    :raises: FileNotFoundError/RuntimeError with a user-facing reason
    """
    import stitch_stream_final as stitch_core

    true_yaml = resolve_calib_path(true_yaml)
    false_yaml = resolve_calib_path(false_yaml)
    for name, path in (("forward calibration", true_yaml),
                       ("reverse calibration", false_yaml)):
        if not path or not os.path.isfile(path):
            raise FileNotFoundError("%s not found: %r" % (name, path))
    true_real = os.path.normcase(os.path.realpath(true_yaml))
    false_real = os.path.normcase(os.path.realpath(false_yaml))
    if true_real == false_real:
        raise RuntimeError("forward/reverse calibration must be two different YAML files")

    # Direction is encoded by the sensor-column axis after the reverse raw frame
    # is hflipped: the delivery forward model increases, the reverse model
    # decreases.  Checking only the shared machine constants would accept the
    # same file twice or a swapped pair and silently corrupt every other pass.
    docs = []
    for name, path in (("forward", true_yaml), ("reverse", false_yaml)):
        with open(path, "r", encoding="utf-8") as stream:
            doc = yaml.load(stream, Loader=getattr(yaml, "CSafeLoader", yaml.SafeLoader))
        if not isinstance(doc, dict) or int(doc.get("schema_version", 0)) < 7:
            raise RuntimeError("%s calibration is not a schema-v7 YAML: %s" % (name, path))
        model = doc.get("source_x_axis_model") or {}
        knots = np.asarray(model.get("knots_source_px") or (), dtype=np.float64)
        if knots.size < 2 or not np.all(np.isfinite(knots)):
            raise RuntimeError("%s calibration has no valid source_x direction model" % name)
        docs.append((doc, float(np.median(np.diff(knots)))))
    if not (docs[0][1] > 0.0 and docs[1][1] < 0.0):
        raise RuntimeError(
            "calibration direction mismatch: forward source_x must increase and "
            "reverse source_x must decrease (files may be duplicated or swapped)")
    constants = stitch_core.resolve_yaml_machine_constants(true_yaml, false_yaml)
    return true_yaml, false_yaml, constants


class _LineForwarder:
    """把 print() 输出按行转发给 log_cb，让拼接进度进应用日志。"""

    def __init__(self, log_cb):
        self._log_cb = log_cb
        self._buf = ""

    def write(self, s):
        self._buf += s
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            if line.strip() and self._log_cb:
                self._log_cb(line)

    def flush(self):
        if self._buf.strip() and self._log_cb:
            self._log_cb(self._buf)
        self._buf = ""


def _call_cli_main(module, argv, log_cb=None):
    """进程内以 CLI 参数调用脚本的 main()（临时改写 sys.argv）。"""
    old_argv = sys.argv
    stdout = sys.stdout
    try:
        sys.argv = [module.__name__] + [str(a) for a in argv]
        if log_cb is not None:
            sys.stdout = _LineForwarder(log_cb)
        return module.main()
    finally:
        sys.argv = old_argv
        sys.stdout = stdout


def _install_fastcore(no_diag, log_cb=None):
    """装上 fastcore 加速内核（数值等价）；装不上自动退回原路径。"""
    try:
        import fastcore
        fastcore.install(use_gpu=False, no_diag=bool(no_diag))
        return True
    except Exception as exc:
        if log_cb:
            log_cb("StreamStitch: fastcore unavailable (%s); "
                   "falling back to the original path" % exc)
        return False


def run_stream_stitch(data_dir, true_yaml, false_yaml, output_dir=None, *,
                      start=0, end=None, workers=DEFAULT_WORKERS,
                      seam_inset=DEFAULT_SEAM_INSET,
                      x_feedback=True, parallax=True,
                      fast=True, no_diag=True, gpu_warp=False,
                      log_cb=None):
    """离线流式拼接一个采集目录，返回画布与产物路径。

    :param data_dir:    采集目录（.tif 帧 + LocalImageInfos.json）
    :param true_yaml:   Direction=True 标定（相对路径按安装目录解析）
    :param false_yaml:  Direction=False 标定（反转帧，先 hflip）
    :param output_dir:  产物目录；缺省 <data_dir>/stitch_stream
    :param start/end:   起止帧号；end=None 表示最后一帧
    :param workers:     并行进程数（0=串行）
    :param seam_inset:  缝相对条带车道向尾边的位置(px)
    :param x_feedback: 车道向闭环
    :param parallax:    成图后做边缘视差补偿（无强边时自动退回未补偿图）
    :param fast:        fastcore 加速内核（可分离建图，数值等价）
    :param no_diag:     fast 模式下同时砍掉窗口纯诊断 FFT（dx/dy 不变）
    :param gpu_warp:    最终局部形变 warp 走 GPU（需 torch+CUDA；像素与
                        CPU warp 可差 <=3/255，交付验证参考图是 CPU 产物，
                        默认关）
    :param log_cb:      日志回调（接收拼接器的逐行输出）
    :return: dict(canvas=..., tif_path=..., compensated=..., output_dir=...)
    """
    import stitch_stream_final as v1
    import stitch_stream_finalv2 as v2

    data_dir = os.path.abspath(data_dir)
    true_yaml, false_yaml, _machine_constants = validate_calibration_pair(
        true_yaml, false_yaml)
    if not os.path.isdir(data_dir):
        raise FileNotFoundError("stream stitch: data_dir not found: %r" % data_dir)

    if output_dir is None:
        output_dir = os.path.join(data_dir, "stitch_stream")
    output_dir = os.path.abspath(output_dir)
    if os.path.isdir(output_dir):          # 清掉上次运行的残留，
        shutil.rmtree(output_dir)          # 旧 tif/日志会让 --from-run 挑错文件
    base_dir = os.path.join(output_dir, "_base_stitch")
    os.makedirs(base_dir, exist_ok=True)

    if log_cb:
        log_cb("StreamStitch: data=%s true=%s false=%s" %
               (data_dir, os.path.basename(str(true_yaml)),
                os.path.basename(str(false_yaml))))

    # ---- 第 1 步：基础拼接（v1，几何唯一权威实现） ----
    if fast:
        _install_fastcore(no_diag, log_cb=log_cb)
    argv = ["--data-dir", data_dir,
            "--true-yaml", true_yaml,
            "--false-yaml", false_yaml,
            "--output-dir", base_dir,
            "--start", start,
            "--workers", workers,
            "--seam-inset", seam_inset,
            "--no-gpu-warp" if not gpu_warp else "--gpu-warp"]
    if end is not None:
        argv += ["--end", end]
    if x_feedback:
        argv.append("--x-feedback")
    try:
        _call_cli_main(v1, argv, log_cb=log_cb)
    except SystemExit as exc:
        # v1 用 SystemExit 报数据错误（帧数不足等）；它不是 Exception 子类，
        # 不转的话会穿透调用方的 except Exception，表现为线程静默死亡
        raise RuntimeError("stream stitch failed: %s" % exc) from exc

    base_tifs = sorted(f for f in os.listdir(base_dir)
                       if f.startswith("stitched_") and f.endswith("_stream.tif"))
    if not base_tifs:
        raise RuntimeError("stream stitch: no stitched_*.tif produced in %s" % base_dir)

    # ---- 第 2 步：边缘视差补偿（v2 --from-run；失败自动退回基础图） ----
    final_dir = base_dir
    compensated = False
    if parallax:
        try:
            _call_cli_main(v2, ["--from-run", base_dir, "--output-dir", output_dir],
                           log_cb=log_cb)
            final_dir = output_dir
            compensated = True
        except SystemExit as exc:
            if log_cb:
                log_cb("StreamStitch: parallax compensation unavailable "
                       "(%s); keeping the base stitch" % exc)
            _prune_failed_parallax(output_dir)
        except Exception as exc:
            if log_cb:
                log_cb("StreamStitch: parallax compensation failed (%s); "
                       "keeping the base stitch" % exc)
            _prune_failed_parallax(output_dir)

    tif_path = os.path.join(final_dir, base_tifs[0])
    canvas = np.array(Image.open(tif_path))
    if log_cb:
        log_cb("StreamStitch: done %s, canvas %s, compensated=%s" %
               (tif_path, canvas.shape, compensated))
    return dict(canvas=canvas, tif_path=tif_path, compensated=compensated,
                output_dir=output_dir)


def _prune_failed_parallax(output_dir):
    """补偿半途写过 output_dir 的话清掉，保证返回的是干净的基础图。"""
    for f in os.listdir(output_dir):
        if f != "_base_stitch":
            p = os.path.join(output_dir, f)
            if os.path.isfile(p):
                os.remove(p)


def run_offline_realtime_stitch(
    data_dir,
    true_yaml,
    false_yaml,
    *,
    canvas_start=None,
    canvas_width=21259,
    hold_pix=500,
    x_base_L=2946210,
    x_base_R=29708010,
    x_invert=None,
    reverse_scan_bias_px=None,
    seam_inset=DEFAULT_SEAM_INSET,
    log_cb=None,
):
    """离线复现与在线实时打印 100% 同一套引擎（RealtimeBandExtractor）的拼接。

    单遍极速版下自动走 Direct1PassStitcher（纯CPU ~35-50ms/帧）；
    档位3 GPU 版下自动走 StreamRealtime + GpuPipeline（RTX CUDA GPU ~90-115ms/帧）；
    画布起点（含自动起点）、幅宽、手动拼接偏移、防拉丝置黑与在线完全一致，所见即所得。
    """
    import json
    import time
    from pathlib import Path
    import cv2
    import stitch_stream_final as stitch_core
    from drivers.camera.RealtimeBandExtractor import RealtimeBandExtractor

    t0 = time.perf_counter()
    data_path = Path(os.path.abspath(data_dir))
    if not data_path.is_dir():
        raise FileNotFoundError("offline stitch: data_dir not found: %r" % (data_dir,))

    true_yaml, false_yaml, _mc = validate_calibration_pair(true_yaml, false_yaml)

    # Locate LocalImageInfos.json (or first .json in directory)
    json_path = data_path / "LocalImageInfos.json"
    if not json_path.is_file():
        cands = sorted(data_path.glob("*.json"))
        if not cands:
            raise FileNotFoundError("offline stitch: no JSON file found in %s" % data_path)
        json_path = cands[0]

    raw_doc = json.loads(json_path.read_text(encoding="utf-8-sig"))
    entries = raw_doc if isinstance(raw_doc, list) else raw_doc.get("Images", raw_doc.get("images", []))
    if not entries:
        raise RuntimeError("offline stitch: JSON contains no frames: %s" % json_path)

    extractor = RealtimeBandExtractor(
        true_yaml,
        false_yaml,
        seam_inset=int(seam_inset) if seam_inset is not None else DEFAULT_SEAM_INSET,
        canvas_start=canvas_start,
        canvas_width=int(canvas_width),
        hold_pix=int(hold_pix),
        x_base_L=int(x_base_L),
        x_base_R=int(x_base_R),
        x_invert=x_invert,
        reverse_scan_bias_px=reverse_scan_bias_px,
        log_cb=log_cb,
    )

    bands = []
    frame_times = []
    try:
        for idx, entry in enumerate(entries):
            img_path = stitch_core.resolve_image_path(data_path, entry, idx)
            img = cv2.imdecode(np.fromfile(str(img_path), dtype=np.uint8), cv2.IMREAD_GRAYSCALE)
            if img is None:
                raise RuntimeError("offline stitch: failed to read frame %d: %s" % (idx, img_path))
            info = entry["Info"]
            tf0 = time.perf_counter()
            out_list = extractor.process_frame(
                img,
                float(info["Step"]),
                bool(info["Direction"]),
                float(info["MotionStartPoint"]),
            )
            frame_times.append((time.perf_counter() - tf0) * 1000.0)
            for band, _y_step in out_list:
                bands.append(band)
        engine_label = (
            "Direct1Pass(CPU)" if getattr(extractor, "_direct_stitcher", None) is not None
            else ("Tier3_GPU(CUDA)" if (getattr(extractor, "_cache", None) is not None
                                        and getattr(extractor._cache, "_gpu", None) is not None)
                  else "Legacy(CPU)")
        )
        resolved_start = getattr(extractor, "_resolved_canvas_start", canvas_start)
    finally:
        extractor.close()

    if not bands:
        raise RuntimeError("offline stitch: no output bands produced")

    canvas = np.vstack(bands)
    elapsed_s = time.perf_counter() - t0
    steady_ms = float(np.median(frame_times[2:])) if len(frame_times) > 2 else float(np.median(frame_times))
    if log_cb:
        log_cb(
            "OfflineRealtimeStitch: done engine=%s frames=%d canvas=%s "
            "resolved_canvas_start=%s steady_med=%.1fms total=%.2fs"
            % (engine_label, len(entries), canvas.shape, resolved_start, steady_ms, elapsed_s)
        )
    return dict(
        canvas=canvas,
        tif_path=None,
        compensated=False,
        output_dir=str(data_path),
        engine=engine_label,
        frames=len(entries),
        steady_med_ms=round(steady_ms, 2),
        elapsed_s=round(elapsed_s, 2),
        resolved_canvas_start=resolved_start,
    )
