# -*- coding: utf-8 -*- 

"""
    File        : cfgcxt.py
    Brief       : Global context for configuration and thread synchronization
    Author      : Jim
    Date        : 2026/5/16
    Copyright(c):
    Note        :
"""

import threading
import json
import os
import ctypes
import sys

DEFAULT_CANVAS_START = 7906
CANVAS_START_SETTINGS_VERSION = 1
IMG_STITCH_OFFSET_SETTINGS_VERSION = 1


def parse_stitch_offset_px(value):
    """Parse manual reverse-vs-forward scan offset (px). Empty/auto/none -> None."""
    if value is None:
        return None
    text = str(value).strip()
    if text == "" or text.lower() in ("auto", "none"):
        return None
    val = float(text)
    if not (-5000.0 <= val <= 5000.0):
        raise ValueError("img_stitch_offset out of range [-5000, 5000]")
    return val


def normalize_stitch_offset_settings(data):
    """Migrate legacy reverse-start framing offsets (e.g. 629/788) to Auto ('')."""
    if data.get('img_stitch_offset_settings_version') != IMG_STITCH_OFFSET_SETTINGS_VERSION:
        data['img_stitch_offset'] = ""
    else:
        raw = data.get('img_stitch_offset', "")
        try:
            parsed = parse_stitch_offset_px(raw)
            data['img_stitch_offset'] = "" if parsed is None else str(raw).strip()
        except (TypeError, ValueError):
            data['img_stitch_offset'] = ""
    data['img_stitch_offset_settings_version'] = IMG_STITCH_OFFSET_SETTINGS_VERSION


def manual_canvas_start(value):
    """Legacy configurations sometimes stored an automatic sentinel as the position."""
    try:
        position = int(str(value).strip())
    except (TypeError, ValueError):
        return DEFAULT_CANVAS_START
    return position if position >= 0 else DEFAULT_CANVAS_START


def normalize_canvas_start_settings(data):
    # Earlier packages saved True by default. Require an explicit opt-in
    # under the new settings version, keeping a previously entered position.
    if data.get('canvas_start_settings_version') != CANVAS_START_SETTINGS_VERSION:
        data['canvas_start_auto'] = False
    data.setdefault('canvas_start_auto', False)
    data['canvas_start_settings_version'] = CANVAS_START_SETTINGS_VERSION
    if 'canvas_start_pos' in data:
        data['canvas_start_pos'] = str(manual_canvas_start(data['canvas_start_pos']))
    normalize_stitch_offset_settings(data)


class ConfigContext(object):
    def __init__(self):
        # Default configuration values to ensure consistency across environments
        self.config = {
            "listen_mode": "tcp_old",
            "data_listen_addr": "127.0.0.1",
            "data_listen_port": "9111",
            "data_listen_dir": r"D:\vsDriverbox\hot",
            "hot_poll_interval": "100",
            "forward_mode": "TCP/IP",
            "forward_target_addr": "127.0.0.1",
            "forward_target_port": "9100",
            "forward_target_delay": "300",
            "forward_target_timeout": "5",
            "print_length": "100000",
            "print_width": "1800",
            "buffer_size": "10240",
            "log_dir": r"D:\vsDriverbox\log",
            "log_limit": "10240",
            "log_img_mode": False,
            "log_img_dir": r"D:\vsDriverbox\log\img",
            "cam_buffer_count": "10",
            "data_recv_addr": "127.0.0.1",
            "data_recv_port": "9120",
            "capture_img_len": "100",
            "capture_img_height": "2048",
            # v1.2.1 起固定使用 xbx20260902131545/calib_v3 导出的双向新标定。
            # 两份 YAML 已拷进 calib\，并由 vsDriverBox.spec 一并打包。
            "calib_file": r"calib\4_final_calib.yaml",
            # Reverse-pass calibration. Empty = keep the legacy behaviour of
            # faking the reverse pass by flipping the raw scan axis.
            "calib_file_false": r"calib\5_final_calib.yaml",
            "capture_save_dir": r"D:\vsDriverbox\cap",
            "rip_send_dir": r"D:\vsDriverbox\rip",
            "cap_line_timeout": "5000",
            "cap_frame_timeout": "0",
            "board_comm_addr": "192.168.1.99",
            "board_comm_port": "502",
            "board_comm_timeout": "3000",
            "board_comm_retry": "3",
            "light_serial_port": "COM3",
            "light_baudrate": "19200",
            "light_comm_timeout": "1000",
            "light_brightness": "100",
            "light_use_enabled": True,
            "dpi": "300",
            "cal_sel": "new",
            "stitch_left_ref": "2461790",
            "stitch_right_ref": "29057700",
            "img_stitch_offset": "",
            "img_stitch_offset_settings_version": IMG_STITCH_OFFSET_SETTINGS_VERSION,
            "canvas_start_auto": False,
            "canvas_start_settings_version": CANVAS_START_SETTINGS_VERSION,
            "canvas_start_pos": str(DEFAULT_CANVAS_START),
            "canvas_end_pos": "21259",
            "overlap_offset_pix": "500",
            "stitch_timeout": "60",
            "language": "zh_CN",
            "export_calib_img": False,
            # Close the loop on the seam: measure every strip against the
            # previous one and correct the paste instead of trusting the
            # encoder alone. Off = legacy open-loop paste.
            "seam_refine": True,
            # ---- 流式拼接器（机器常数随标定 YAML，配置只保留策略参数）----
            "stream_seam_inset": "384",
            "stream_workers": "8",
            # 成图后做边缘视差补偿（stitch_stream_finalv2）；无强边时自动退回未补偿图
            "stream_parallax": True,
            # fastcore 加速内核（可分离建图，数值等价）+ 砍纯诊断 FFT；缺省开
            "stream_fast": True,
            "stream_no_diag": True,
            # 最终 warp 走 GPU（需现场装 torch+CUDA；像素与 CPU 可差 <=3/255，
            # 交付验证参考图是 CPU 产物，故缺省关）
            "stream_gpu_warp": False,
            # 实时打印转发路径也走流式拼接引擎（StreamRealtime）；
            # 带口径（宽度/相位/y_step）与旧路径一致，缝质量 C 级。
            # False = 回退旧引擎（SeamRefine 闭环）
            "stream_realtime": True
        }
        # Define synchronization events for business threads
        self.events = {
            'camera': threading.Event(),
            'board': threading.Event(),
            'light': threading.Event()
        }
        
        # Determine persistent config path
        # 1. Installation directory path (read-only default)
        if getattr(sys, 'frozen', False):
            base_dir = os.path.dirname(sys.executable)
        else:
            base_dir = os.path.dirname(os.path.dirname(os.path.dirname(__file__)))
        self.install_config_path = os.path.join(base_dir, "src", ".syscfg")

        # 2. Preferred AppData path (Roaming) for user configuration (Standard Windows practice)
        appdata_dir = os.path.join(os.environ.get('APPDATA', os.path.expanduser('~')), "VisionDriverBox_Beta24_Trial")
        self.user_config_path = os.path.join(appdata_dir, ".syscfg")

    def load(self):
        """Load configuration from disk into memory
        Read only the trial settings and the bundled defaults.
        """
        # Ignore settings owned by the production build.
        paths_to_try = [self.user_config_path, self.install_config_path]
        
        for path in paths_to_try:
            if os.path.exists(path):
                try:
                    with open(path, 'r', encoding='utf-8') as f:
                        data = json.load(f)
                        if isinstance(data, dict) and data:
                            normalize_canvas_start_settings(data)
                            self.config.update(data)
                            # If we successfully loaded from any path, we stop
                            return
                except Exception:
                    continue

    def save(self, new_data):
        """Save new configuration to disk and update memory cache
        Always saves to User AppData to avoid permission issues.
        Uses atomic write (temp file + rename) to prevent corruption.
        """
        self.config.update(new_data)
        temp_path = self.user_config_path + ".tmp"
        try:
            os.makedirs(os.path.dirname(self.user_config_path), exist_ok=True)
            
            # Atomic write: dump to temp file first
            with open(temp_path, 'w', encoding='utf-8') as f:
                json.dump(self.config, f, indent=4, ensure_ascii=False)
            
            # Move temp file to actual config path
            if os.path.exists(self.user_config_path):
                os.remove(self.user_config_path)
            os.rename(temp_path, self.user_config_path)
            
            # Set file as hidden on Windows
            if os.name == 'nt':
                FILE_ATTRIBUTE_HIDDEN = 0x02
                ctypes.windll.kernel32.SetFileAttributesW(self.user_config_path, FILE_ATTRIBUTE_HIDDEN)
            return True
        except Exception as e:
            if os.path.exists(temp_path):
                try: os.remove(temp_path)
                except: pass
            return False

    def notify_all(self):
        """Set all events to notify business threads

        :param: None
        :return: None
        :raises: None
        :note:: Fan-out notification mechanism
        """
        for event in self.events.values():
            event.set()

config_context = ConfigContext()
