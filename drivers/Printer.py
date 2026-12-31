# -*- coding: utf-8 -*-
"""
    File        : Printer.py
    Brief       : TCP Printer Driver
    Author      : Jim
    Date        : 2026/5/11
    Note        : TCP data forwarding driver
"""

import socket, threading, struct, queue, time, os, re, json
from datetime import datetime
from utils.clock_trace import event as clock_event, span as clock_span
from utils.rip_trace import RelayTrace
from .HsAutoPrintPort import (
    HPE_ERROR_RECV_TASK_NOT_STOP_OR_FINISH,
    HPE_ERROR_SEND_TASK_NOT_STOP_OR_FINISH,
    HPE_ERROR_WRITE_MEMORY_NOT_ENOUGH,
    HPE_SUCCESS,
    HsAutoPrintPort,
    get_error_name,
)


def normalize_listen_mode(value):
    """Stable RIP transport/header IDs, including previously saved UI labels."""
    modes = {
        'tcp_old': ('TCP/IP', 'TCP/IP-旧头部', 'TCP/IP-旧头(48B)',
                    'TCP/IP - Legacy Header', 'TCP/IP - Legacy (48B)',
                    'TCP/IP - Định dạng đầu cũ', 'TCP/IP - Cũ (48B)'),
        'tcp_new': ('TCP/IP-新头部', 'TCP/IP-新头(280B)',
                    'TCP/IP - New Header', 'TCP/IP - New (280B)',
                    'TCP/IP - Định dạng đầu mới', 'TCP/IP - Mới (280B)'),
        'hot_old': ('热文件夹', 'Hot Folder', 'Thư mục nóng', '热文件夹-旧头部',
                    '热文件夹-旧头(48B)', 'Hot Folder - Legacy Header',
                    'Hot Folder - Legacy (48B)', 'Thư mục nóng - Định dạng đầu cũ',
                    'Thư mục nóng - Cũ (48B)'),
        'hot_new': ('热文件夹-新头部', '热文件夹-新头(280B)',
                    'Hot Folder - New Header', 'Hot Folder - New (280B)',
                    'Thư mục nóng - Định dạng đầu mới', 'Thư mục nóng - Mới (280B)'),
    }
    value = str(value).strip()
    for key, aliases in modes.items():
        if value == key or value in aliases:
            return key
    raise ValueError(f'Unsupported RIP listen mode: {value}')


class Printer(object):
    def __init__(self, 
                 listen_mode="TCP/IP",
                 listen_ip="127.0.0.1", 
                 listen_port=9111, 
                 listen_dir="",
                 poll_interval=100,
                 forward_mode="TCP/IP",
                 target_ip="127.0.0.1", 
                 target_port=9100, 
                 print_length=100000, 
                 buffer_size=10240, 
                 target_delay=500,
                 target_timeout=5,
                 log_cb=None,
                 fatal_error_cb=None):
        """Printer Driver Initialization

        :param listen_mode: Data listening mode (TCP/IP or Hot Folder)
        :param listen_ip: IP to listen for incoming PRN data
        :param listen_port: Port to listen for incoming PRN data
        :param listen_dir: Directory to watch for hot folder mode
        :param poll_interval: Polling interval for hot folder in ms
        :param forward_mode: Forwarding mode (TCP/IP or HS DLL)
        :param target_ip: Target printer/server IP
        :param target_port: Target printer/server Port
        :param print_length: Length of print in mm
        :param buffer_size: Buffer size in KB
        :param target_delay: Delay before forwarding to target in ms
        :param target_timeout: Timeout for target server connection in seconds
        :param log_cb: Callback for logging (e.g. logger.info)
        :param fatal_error_cb: Callback for fatal errors
        """
        super().__init__()
        
        self.log_cb = log_cb
        self.fatal_error_cb = fatal_error_cb
        
        # Configuration
        mode = normalize_listen_mode(listen_mode)
        self.listen_mode = 'TCP/IP' if mode.startswith('tcp_') else '热文件夹'
        self.header_format = 'new' if mode.endswith('_new') else 'old'
        self.listen_ip = listen_ip
        self.listen_port = int(listen_port)
        self.listen_dir = listen_dir
        self.poll_interval = int(poll_interval) / 1000.0 # ms to seconds
        self.forward_mode = forward_mode
        self.target_ip = target_ip
        self.target_port = int(target_port)
        self.print_length = int(print_length)
        self.buffer_size = int(buffer_size) * 1024 # KB to Bytes
        self.target_delay = int(target_delay) / 1000.0 # ms to seconds
        self.target_timeout = float(target_timeout)
        
        # Internal state
        self.running = False
        self.server_socket = None
        self.target_socket = None
        self.target_connected = False
        self.hs_port = None
        self.hs_task_started = False
        self.hs_sent_task_size = 0
        self.hs_lock = threading.RLock()
        self.stop_lock = threading.RLock()
        self.forward_state_lock = threading.Lock()
        self.forward_active = False
        self.trace_lock = threading.Lock()
        self.detected_files_lock = threading.Lock()
        self.trace_jobs = {}
        self.detected_files = {}
        self.next_job_id = 1
        # Increase queue depth to 512, with 1MB chunk size, user-level buffer can reach 512MB
        self.forward_queue = queue.Queue(maxsize=512)
        self.index = 0
        self.HEADER_BYTE_SIZE = 48
        self.PRT_HEADER_BYTE_SIZE = 280
        self.header_size = self.PRT_HEADER_BYTE_SIZE if self.header_format == 'new' else self.HEADER_BYTE_SIZE
        
        # Hot Folder state
        self.next_expected_index = 0
        self.pending_files = {} # {index: file_path}
        self.missing_start_time = None
        self.hot_folder_thread = None
        self.hot_folder_observer_thread = None
        self._enqueued_bytes = 0
        self._sent_bytes = 0
        self._rip_trace = RelayTrace(self)

    def _queue_print_bytes(self, data, prn_index):
        """Keep the wire bytes/chunking unchanged; measure queue backpressure."""
        begin = time.perf_counter_ns()
        offset = self._enqueued_bytes
        self.forward_queue.put(data)
        self._rip_trace.call('queued', data, prn_index)
        self._enqueued_bytes += len(data)
        clock_event('box.printer', 'forward_enqueued', prn_index=prn_index,
                    byte_start=offset, byte_end=self._enqueued_bytes, bytes=len(data),
                    queue_wait_ns=time.perf_counter_ns()-begin,
                    queue_chunks=self.forward_queue.qsize())

    def _log(self, msg, level="info"):
        if self.log_cb:
            self.log_cb(f"Printer: {msg}")

    def _log_error(self, msg):
        if self.log_cb:
            # We assume log_cb can handle error messages if needed, 
            # or just call it as is. Usually callers pass logger.info or similar.
            self.log_cb(f"Printer ERROR: {msg}")

    def _trace(self, event, wall_time_ns=None, monotonic_ns=None, **fields):
        wall_time_ns = time.time_ns() if wall_time_ns is None else wall_time_ns
        monotonic_ns = time.perf_counter_ns() if monotonic_ns is None else monotonic_ns
        record = {
            'event': event,
            'at': datetime.fromtimestamp(wall_time_ns / 1000000000).astimezone().isoformat(timespec='milliseconds'),
            'wall_time_ns': wall_time_ns,
            'monotonic_ns': monotonic_ns,
        }
        record.update(fields)
        self._log(f"PrinterTrace {json.dumps(record, ensure_ascii=False, separators=(',', ':'))}")
        return monotonic_ns

    @staticmethod
    def _elapsed_ms(elapsed_ns):
        return round(elapsed_ns / 1000000, 3)

    def _observe_hot_file(self, filename, file_path, index=None):
        with self.detected_files_lock:
            observation = self.detected_files.get(file_path)
            if observation:
                return observation

            wall_time_ns = time.time_ns()
            monotonic_ns = time.perf_counter_ns()
            try:
                stat_result = os.stat(file_path)
                observed_size = stat_result.st_size
                filesystem_mtime_ns = stat_result.st_mtime_ns
                filesystem_ctime_ns = stat_result.st_ctime_ns
            except OSError:
                observed_size = None
                filesystem_mtime_ns = None
                filesystem_ctime_ns = None

            job_id = self.next_job_id
            self.next_job_id += 1
            observation = {
                'job_id': job_id,
                'filename': filename,
                'file_path': file_path,
                'index': index,
                'detected_ns': monotonic_ns,
                'input_complete_ns': None,
                'output_complete_ns': None,
                'summary_logged': False,
                'expected_size': None,
                'input_bytes': 0,
                'enqueued_bytes': 0,
                'output_bytes': 0,
                'chunks_enqueued': 0,
                'chunks_accepted': 0,
                'source_wait_ns': 0,
                'empty_reads': 0,
                'queue_wait_ns': 0,
                'queue_put_wait_ns': 0,
                'pack_ns': 0,
                'copy_ns': 0,
                'dll_ns': 0,
                'counter_ns': 0,
                'backpressure_ns': 0,
                'send_attempts': 0,
            }
            self.detected_files[file_path] = observation
            with self.trace_lock:
                self.trace_jobs[job_id] = observation
            self._trace(
                'FILE_DETECTED',
                wall_time_ns=wall_time_ns,
                monotonic_ns=monotonic_ns,
                job=job_id,
                file=filename,
                index=index,
                observed_size=observed_size,
                filesystem_mtime_ns=filesystem_mtime_ns,
                filesystem_ctime_ns=filesystem_ctime_ns,
            )
        return observation

    def _enqueue_forward_chunk(self, data, job, chunk_id, offset, kind, is_last, ready_ns):
        item = {
            'data': bytes(data),
            'job_id': job['job_id'],
            'filename': job['filename'],
            'chunk_id': chunk_id,
            'offset': offset,
            'kind': kind,
            'is_last': is_last,
            'ready_ns': ready_ns,
            'metadata_ready': threading.Event(),
        }
        queue_depth = self.forward_queue.qsize()
        put_start_ns = time.perf_counter_ns()
        item['enqueue_start_ns'] = put_start_ns
        self._trace(
            'QUEUE_PUT_BEGIN',
            monotonic_ns=put_start_ns,
            job=job['job_id'],
            chunk=chunk_id,
            file=job['filename'],
            kind=kind,
            bytes=len(data),
            offset=offset,
            queue_depth=queue_depth,
        )
        byte_start = self._enqueued_bytes
        prn_index = job['index'] if job.get('index') is not None else self.next_expected_index
        self.forward_queue.put(item)
        put_end_ns = time.perf_counter_ns()
        put_wait_ns = put_end_ns - put_start_ns
        item['enqueued_ns'] = put_end_ns
        # R3 passive diagnostics: keep relay/clock bookkeeping for every forwarded chunk
        self._rip_trace.call('queued', item['data'], prn_index)
        self._enqueued_bytes += len(data)
        clock_event('box.printer', 'forward_enqueued', prn_index=prn_index,
                    byte_start=byte_start, byte_end=self._enqueued_bytes, bytes=len(data),
                    queue_wait_ns=put_wait_ns,
                    queue_chunks=self.forward_queue.qsize())
        with self.trace_lock:
            job['chunks_enqueued'] += 1
            job['enqueued_bytes'] += len(data)
            job['queue_put_wait_ns'] += put_wait_ns
        item['metadata_ready'].set()
        self._trace(
            'QUEUE_PUT_END',
            monotonic_ns=put_end_ns,
            job=job['job_id'],
            chunk=chunk_id,
            file=job['filename'],
            kind=kind,
            bytes=len(data),
            offset=offset,
            is_last=is_last,
            put_wait_ms=self._elapsed_ms(put_wait_ns),
            queue_depth=self.forward_queue.qsize(),
        )

    def _maybe_log_job_summary(self, job):
        with self.trace_lock:
            if job['summary_logged'] or job['input_complete_ns'] is None or job['output_complete_ns'] is None:
                return
            job['summary_logged'] = True
            summary = dict(job)

        total_ns = summary['output_complete_ns'] - summary['detected_ns']
        input_ns = summary['input_complete_ns'] - summary['detected_ns']
        output_rate = 0 if total_ns <= 0 else summary['output_bytes'] * 1000000000 / total_ns / 1024 / 1024
        input_rate = 0 if input_ns <= 0 else summary['input_bytes'] * 1000000000 / input_ns / 1024 / 1024
        self._trace(
            'FILE_SUMMARY',
            job=summary['job_id'],
            file=summary['filename'],
            expected_size=summary['expected_size'],
            input_bytes=summary['input_bytes'],
            enqueued_bytes=summary['enqueued_bytes'],
            output_bytes=summary['output_bytes'],
            chunks=summary['chunks_accepted'],
            detect_to_input_ms=self._elapsed_ms(input_ns),
            detect_to_output_ms=self._elapsed_ms(total_ns),
            input_mib_s=round(input_rate, 3),
            output_mib_s=round(output_rate, 3),
            source_wait_ms=self._elapsed_ms(summary['source_wait_ns']),
            empty_reads=summary['empty_reads'],
            queue_put_wait_ms=self._elapsed_ms(summary['queue_put_wait_ns']),
            queue_wait_ms=self._elapsed_ms(summary['queue_wait_ns']),
            pack_ms=self._elapsed_ms(summary['pack_ns']),
            copy_ms=self._elapsed_ms(summary['copy_ns']),
            dll_ms=self._elapsed_ms(summary['dll_ns']),
            counter_ms=self._elapsed_ms(summary['counter_ns']),
            backpressure_ms=self._elapsed_ms(summary['backpressure_ns']),
            send_attempts=summary['send_attempts'],
        )

    def _clear_hot_folder(self):
        """Clear all files in the hot folder directory.
        
        :return: None
        :raises: None
        """
        if not self.listen_dir or not os.path.exists(self.listen_dir):
            return
        
        try:
            files = os.listdir(self.listen_dir)
            for filename in files:
                file_path = os.path.join(self.listen_dir, filename)
                try:
                    if os.path.isfile(file_path):
                        os.remove(file_path)
                        self._log(f"Cleared file from hot folder: {filename}")
                except Exception as e:
                    self._log_error(f"Failed to clear file {filename}: {str(e)}")
        except Exception as e:
            self._log_error(f"Failed to clear hot folder: {str(e)}")

    def get_prn_file_size(self, data: bytes) -> int:
        """Parse PRN file header to get total file size

        :param data: PRN file header byte data
        :return: Total file size (Header + Data)
        :raises: ValueError
        :note::
        """
        header = data[:self.HEADER_BYTE_SIZE]
        magic = int.from_bytes(header[0:4], "little")
        if magic != 0x5555:
            raise ValueError("Invalid PRN file magic number")
        bytes_per_line = int.from_bytes(header[12:16], "little")
        height = int.from_bytes(header[16:20], "little")
        channel_num = int.from_bytes(header[28:32], "little")
        header_size = self.HEADER_BYTE_SIZE
        actual_height = height * channel_num
        data_size = bytes_per_line * actual_height
        total_size = header_size + data_size
        return total_size

    def get_prt_file_size(self, data: bytes) -> int:
        """Flora _ImageAttr: six UINT32 fields followed by 64 reserved UINT32s."""
        if len(data) < self.PRT_HEADER_BYTE_SIZE:
            raise ValueError(f'PRT header is incomplete ({len(data)}/{self.PRT_HEADER_BYTE_SIZE} bytes)')
        x_dpi, y_dpi, width, height, bits, colors = struct.unpack_from('<6I', data)
        if not all((x_dpi, y_dpi, width, height, colors)):
            raise ValueError('PRT header contains zero dimensions, resolution, or color count')
        if bits not in (1, 2):
            raise ValueError(f'Unsupported PRT gray level bit depth: {bits}')
        return self.PRT_HEADER_BYTE_SIZE + height * colors * ((width * bits + 7) // 8)

    def _set_prt_header(self, data: bytes, length: int) -> bytearray:
        self.get_prt_file_size(data)
        header = bytearray(data[:self.PRT_HEADER_BYTE_SIZE])
        y_dpi = struct.unpack_from('<I', header, 4)[0]
        struct.pack_into('<I', header, 12, int(length / (25.4 / y_dpi)))
        return header

    def _get_file_size(self, header: bytes) -> int:
        return (self.get_prt_file_size(header) if self.header_format == 'new'
                else self.get_prn_file_size(header))

    def _set_file_header(self, header: bytes, length: int) -> bytearray:
        result = (self._set_prt_header(header, length) if self.header_format == 'new'
                  else self._set_header(header, length))
        self._rip_trace.call('out_header', header, result, self.header_format, self.index - 1)
        return result

    def _record_header(self, header, expected_size, index):
        self._rip_trace.call('header', header, self.header_format, expected_size, index)
        if index != 0:
            self._rip_trace.call('out_header', header, None, self.header_format, index)
        fields = dict(prn_index=index, header_format=self.header_format,
                      header_bytes=self.header_size, expected_bytes=expected_size)
        if self.header_format == 'new':
            values = struct.unpack_from('<6I', header)
            fields.update(zip(('x_dpi', 'y_dpi', 'width', 'height', 'gray_bits', 'colors'), values))
            fields['pass_mode'] = struct.unpack_from('<I', header, 44)[0]
        clock_event('box.printer', 'rip_header', **fields)

    def _set_header(self, data: bytes, length: int) -> bytearray:
        """Modify PRN header's printing height based on set length

        :param data: Original header bytes
        :param length: Target printing length (mm)
        :return: Modified header bytearray
        :raises: None
        :note:: Internally calculates new pixel height based on Y-DPI
        """
        header = bytearray(data[:self.HEADER_BYTE_SIZE])
        if len(header) >= 20:
            y_dpi = struct.unpack('<I', header[8:12])[0]
            new_height = int(length / (25.4 / y_dpi))
            header[16:20] = struct.pack('<I', new_height)
        return header

    def _start_hs_task(self):
        deadline = time.monotonic() + self.target_timeout
        attempt = 0

        while self.running:
            attempt += 1
            attempt_start_ns = time.perf_counter_ns()
            self._trace('HS_TASK_START_BEGIN', attempt=attempt)
            with self.hs_lock:
                error_code = self.hs_port.start_task()
            attempt_end_ns = time.perf_counter_ns()
            self._trace(
                'HS_TASK_START_END',
                monotonic_ns=attempt_end_ns,
                attempt=attempt,
                result=error_code,
                result_name=get_error_name(error_code),
                elapsed_ms=self._elapsed_ms(attempt_end_ns - attempt_start_ns),
            )

            if error_code == HPE_SUCCESS:
                with self.hs_lock:
                    self.hs_task_started = True
                    self.hs_sent_task_size = 0
                self._log("HS DLL send task started")
                return None

            if error_code in (HPE_ERROR_SEND_TASK_NOT_STOP_OR_FINISH, HPE_ERROR_RECV_TASK_NOT_STOP_OR_FINISH):
                with self.hs_lock:
                    self.hs_port.stop_task()
            else:
                return f"StartSendRipTask_Rip failed with code {error_code}: {get_error_name(error_code)}"

            if time.monotonic() >= deadline:
                return f"HS DLL send task start timed out: {get_error_name(error_code)}"

            time.sleep(0.1)

        return None

    def _send_hs_chunk(self, chunk, chunk_info):
        metrics = {'attempts': 0, 'copy_ns': 0, 'dll_ns': 0, 'counter_ns': 0, 'backpressure_ns': 0}
        if not self.hs_task_started:
            error = self._start_hs_task()
            if error or not self.running:
                return error, metrics

        deadline = time.monotonic() + self.target_timeout
        backpressure_start_ns = None

        while self.running:
            metrics['attempts'] += 1
            size_mismatch_error = None
            attempt_start_ns = time.perf_counter_ns()
            self._trace(
                'DLL_SEND_BEGIN',
                monotonic_ns=attempt_start_ns,
                job=chunk_info.get('job_id'),
                chunk=chunk_info.get('chunk_id'),
                file=chunk_info.get('filename'),
                bytes=len(chunk),
                attempt=metrics['attempts'],
            )
            with self.hs_lock:
                error_code, copy_ns, dll_ns = self.hs_port.send_timed(chunk)
                metrics['copy_ns'] += copy_ns
                metrics['dll_ns'] += dll_ns
                if error_code == HPE_SUCCESS:
                    expected_size = self.hs_sent_task_size + len(chunk)
                    counter_start_ns = time.perf_counter_ns()
                    actual_size = self.hs_port.get_all_write_size()
                    counter_ns = time.perf_counter_ns() - counter_start_ns
                    metrics['counter_ns'] += counter_ns
                    metrics['expected_total'] = expected_size
                    metrics['actual_total'] = actual_size
                    if actual_size != expected_size:
                        size_mismatch_error = f"HS DLL write size mismatch: expected {expected_size}, got {actual_size}"
                    else:
                        self.hs_sent_task_size = expected_size
            attempt_end_ns = time.perf_counter_ns()
            self._trace(
                'DLL_SEND_END',
                monotonic_ns=attempt_end_ns,
                job=chunk_info.get('job_id'),
                chunk=chunk_info.get('chunk_id'),
                file=chunk_info.get('filename'),
                bytes=len(chunk),
                attempt=metrics['attempts'],
                result=error_code,
                result_name=get_error_name(error_code),
                copy_ms=self._elapsed_ms(copy_ns),
                dll_ms=self._elapsed_ms(dll_ns),
                elapsed_ms=self._elapsed_ms(attempt_end_ns - attempt_start_ns),
            )
            if error_code == HPE_SUCCESS:
                if size_mismatch_error:
                    return size_mismatch_error, metrics
                if backpressure_start_ns is not None:
                    metrics['backpressure_ns'] = attempt_end_ns - backpressure_start_ns
                    self._trace(
                        'DLL_BACKPRESSURE_END',
                        monotonic_ns=attempt_end_ns,
                        job=chunk_info.get('job_id'),
                        chunk=chunk_info.get('chunk_id'),
                        file=chunk_info.get('filename'),
                        outcome='recovered',
                        attempts=metrics['attempts'],
                        elapsed_ms=self._elapsed_ms(metrics['backpressure_ns']),
                    )
                return None, metrics
            if error_code != HPE_ERROR_WRITE_MEMORY_NOT_ENOUGH:
                return f"SendDataAutoPrintPort_Rip failed with code {error_code}: {get_error_name(error_code)}", metrics

            if backpressure_start_ns is None:
                backpressure_start_ns = attempt_end_ns
                self._trace(
                    'DLL_BACKPRESSURE_BEGIN',
                    monotonic_ns=attempt_end_ns,
                    job=chunk_info.get('job_id'),
                    chunk=chunk_info.get('chunk_id'),
                    file=chunk_info.get('filename'),
                    bytes=len(chunk),
                )
            if time.monotonic() >= deadline:
                metrics['backpressure_ns'] = time.perf_counter_ns() - backpressure_start_ns
                self._trace(
                    'DLL_BACKPRESSURE_END',
                    job=chunk_info.get('job_id'),
                    chunk=chunk_info.get('chunk_id'),
                    file=chunk_info.get('filename'),
                    outcome='timeout',
                    attempts=metrics['attempts'],
                    elapsed_ms=self._elapsed_ms(metrics['backpressure_ns']),
                )
                return 'HS DLL write timed out while waiting for shared-memory space', metrics

            time.sleep(0.05)

        return None, metrics

    def start(self):
        """Start driver: Connect to target server and start local listening service.

        :param: None
        :return: (True, None) for success, (False, error_msg) for failure
        :raises: None
        :note:: Automatically calls stop() on any failure
        """
        self.running = True
        self.index = 0
        self._rip_trace.call('start')
        self._log(f'RIP input: {self.listen_mode}, header={self.header_format} ({self.header_size} bytes)')
        self.hs_task_started = False
        self.hs_sent_task_size = 0
        with self.trace_lock:
            self.trace_jobs.clear()
        with self.detected_files_lock:
            self.detected_files.clear()
            self.next_job_id = 1
        
        # 1. Attempt to connect to target server (Only if mode is TCP/IP)
        if self.forward_mode == "TCP/IP" and not self.target_connected:
            try:
                self.target_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                self.target_socket.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                self.target_socket.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 256 * 1024 * 1024)

                self.target_socket.connect((self.target_ip, self.target_port))
                self.target_socket.settimeout(self.target_timeout)
                self.target_connected = True
                self._log(f"Connected to target server {self.target_ip}:{self.target_port}")
            except Exception as e:
                err_msg = f"打印机连接失败，请检查IP和端口: {str(e)}"
                self.stop(err_msg)
                return False, err_msg
        elif self.forward_mode == "HS DLL":
            try:
                self.hs_port = HsAutoPrintPort()
                error_code = self.hs_port.open()
                if error_code != HPE_SUCCESS:
                    err_msg = f"打开打印共享内存失败，错误代码 {error_code}: {get_error_name(error_code)}"
                    self.stop(err_msg)
                    return False, err_msg

                self.target_connected = True
                hs_buffer_size = self.hs_port.get_buffer_size()
                self._log(f"HS DLL shared memory opened, buffer size: {hs_buffer_size} bytes")
                self._trace(
                    'RUN_CONFIG',
                    listen_mode=self.listen_mode,
                    listen_dir=self.listen_dir,
                    poll_interval_ms=round(self.poll_interval * 1000, 3),
                    forward_mode=self.forward_mode,
                    chunk_bytes=self.buffer_size,
                    queue_chunks=self.forward_queue.maxsize,
                    queue_capacity_bytes=self.forward_queue.maxsize * self.buffer_size,
                    hs_buffer_bytes=hs_buffer_size,
                    target_timeout_s=self.target_timeout,
                )
                if self.buffer_size > hs_buffer_size:
                    self._trace(
                        'CONFIG_WARNING',
                        reason='chunk_larger_than_hs_buffer',
                        chunk_bytes=self.buffer_size,
                        hs_buffer_bytes=hs_buffer_size,
                    )
            except Exception as e:
                err_msg = f"加载打印共享内存 DLL 失败: {str(e)}"
                self.stop(err_msg)
                return False, err_msg

        # 2. Attempt to start local listening service
        if self.listen_mode == "TCP/IP":
            try:
                self.server_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                self.server_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                self.server_socket.bind((self.listen_ip, self.listen_port))
                self.server_socket.settimeout(1.0)
                self.server_socket.listen(1)
                self._log(f"Server started, listening on {self.listen_ip}:{self.listen_port}")

                # Start core background threads
                self.accept_thread = threading.Thread(target=self.server_loop, daemon=True)
                self.accept_thread.start()
            except Exception as e:
                err_msg = f"打印转发服务启动失败，请检查端口占用: {str(e)}"
                self.stop(err_msg)
                return False, err_msg
        elif self.listen_mode == "热文件夹":
             self._log(f"Listen mode set to Hot Folder: {self.listen_dir}")
             if not os.path.exists(self.listen_dir):
                 try:
                     os.makedirs(self.listen_dir)
                 except Exception as e:
                     err_msg = f"无法创建热文件夹目录: {str(e)}"
                     self.stop(err_msg)
                     return False, err_msg
             
             # Clear all files in hot folder before starting monitoring
             self._clear_hot_folder()
             
             self.next_expected_index = 0
             self.pending_files.clear()
             self.missing_start_time = None
             
             self.hot_folder_observer_thread = threading.Thread(target=self.hot_folder_observer_loop, daemon=True)
             self.hot_folder_observer_thread.start()
             self.hot_folder_thread = threading.Thread(target=self.hot_folder_loop, daemon=True)
             self.hot_folder_thread.start()

         # 3. Start forward worker thread
        try:
            self.forward_thread = threading.Thread(target=self.forward_worker, daemon=True)
            self.forward_thread.start()
            
            return True, None
        except Exception as e:
            err_msg = f"转发线程启动失败: {str(e)}"
            self.stop(err_msg)
            return False, err_msg

    def _scan_hot_folder(self):
        observed_files = []
        files = os.listdir(self.listen_dir)

        for filename in files:
            if not filename.lower().endswith(('.prn', '.prt')):
                continue

            match = re.search(r'(\d+)', filename)
            file_path = os.path.join(self.listen_dir, filename)
            index = int(match.group(1)) if match else None
            job = self._observe_hot_file(filename, file_path, index)

            if not match:
                if not job.get('ignored_logged'):
                    job['ignored_logged'] = True
                    self._trace('FILE_IGNORED', job=job['job_id'], file=filename, reason='missing_numeric_index')
                continue

            observed_files.append((filename, file_path, index, job))

        return observed_files

    def hot_folder_observer_loop(self):
        """Observe new print files independently from the sequential file reader."""
        self._log("Hot folder observer thread started")

        while self.running:
            try:
                self._scan_hot_folder()
                time.sleep(self.poll_interval)
            except Exception as e:
                if self.running:
                    self._log_error(f"Hot folder observer error: {str(e)}")
                time.sleep(1.0)

    def hot_folder_loop(self):
        """Main loop for hot folder monitoring and sequential processing"""
        self._log("Hot folder monitor thread started")
        
        while self.running:
            try:
                # 1. Scan directory for new files
                observed_files = self._scan_hot_folder()
                prn_files = [item[0] for item in observed_files]
                
                found_higher_index = False
                
                for filename, file_path, idx, job in observed_files:
                    if idx == self.next_expected_index:
                        # Found the expected file, process it
                        self._log(f"Processing expected file: {filename} (Index: {idx})")
                        clock_event('box.printer', 'prn_detected', prn_index=idx,
                                    path=file_path, poll_ms=self.poll_interval*1000)
                        if not job.get('selected_logged'):
                            job['selected_logged'] = True
                            self._trace(
                                'FILE_SELECTED',
                                job=job['job_id'],
                                file=filename,
                                index=idx,
                                detect_to_select_ms=self._elapsed_ms(time.perf_counter_ns() - job['detected_ns']),
                            )
                        self.missing_start_time = None # Reset timeout
                        
                        if self.process_hot_file(file_path, job):
                            # Delete file after successful processing
                            try:
                                os.remove(file_path)
                                self._log(f"Deleted processed file: {filename}")
                                self._trace('FILE_DELETED', job=job['job_id'], file=filename)
                            except Exception as e:
                                self._log_error(f"Failed to delete file {filename}: {str(e)}")
                            
                            self.next_expected_index += 1
                            # After processing one, re-scan to check pending_files in next iteration
                            break 
                    elif idx > self.next_expected_index:
                        if idx not in self.pending_files:
                            self._log(f"Found future file: {filename} (Index: {idx}), waiting for {self.next_expected_index}")
                            self.pending_files[idx] = file_path
                            self._trace(
                                'FILE_ORDER_WAIT',
                                job=job['job_id'],
                                file=filename,
                                index=idx,
                                expected_index=self.next_expected_index,
                            )
                        found_higher_index = True
                
                # 2. Check for missing file timeout
                if found_higher_index and self.next_expected_index not in [int(re.search(r'(\d+)', f).group(1)) for f in prn_files if re.search(r'(\d+)', f)]:
                    if self.missing_start_time is None:
                        self.missing_start_time = time.time()
                        self._log(f"Started 10s timeout for missing index: {self.next_expected_index}")
                    elif time.time() - self.missing_start_time > 10.0:
                        err_msg = f"热文件夹错误：期待的打印文件编号 {self.next_expected_index} 缺失，已超时 10 秒"
                        self.stop(err_msg)
                        break
                else:
                    # If expected file is present or no higher files, reset timeout
                    self.missing_start_time = None

                # 3. Check pending_files for next expected
                if self.next_expected_index in self.pending_files:
                    # The file was previously seen, check if it still exists
                    pending_path = self.pending_files.pop(self.next_expected_index)
                    if os.path.exists(pending_path):
                        # We'll pick it up in the next scan iteration naturally
                        pass

                time.sleep(self.poll_interval)
                
            except Exception as e:
                if self.running:
                    self._log_error(f"Hot folder loop error: {str(e)}")
                time.sleep(1.0)

    def process_hot_file(self, file_path, job=None):
        """Stream a single PRN file to the forward queue"""
        try:
            started = time.perf_counter_ns()
            read_ns = queue_ns = 0
            rip_wait_ns = 0
            rip_wait_count = 0
            filename = os.path.basename(file_path)
            if job is None:
                match = re.search(r'(\d+)', filename)
                index = int(match.group(1)) if match else None
                job = self._observe_hot_file(filename, file_path, index)
            prn_index = job['index'] if job.get('index') is not None else self.next_expected_index

            with open(file_path, 'rb') as f:
                # 1. Read and parse header
                header = b''
                header_start_ns = time.perf_counter_ns()
                header_source_wait_ns = 0
                header_wait_start_ns = None
                header_empty_reads = 0
                self._trace(
                    'HEADER_WAIT_BEGIN',
                    monotonic_ns=header_start_ns,
                    job=job['job_id'],
                    file=filename,
                    required_bytes=self.header_size,
                )

                while len(header) < self.header_size and self.running:
                    chunk = f.read(self.header_size - len(header))
                    if not chunk:
                        header_empty_reads += 1
                        if header_wait_start_ns is None:
                            header_wait_start_ns = time.perf_counter_ns()
                        time.sleep(0.01)
                        continue
                    if header_wait_start_ns is not None:
                        header_source_wait_ns += time.perf_counter_ns() - header_wait_start_ns
                        header_wait_start_ns = None
                    header += chunk
                
                if not self.running: return False
                
                try:
                    expected_size = self._get_file_size(header)
                except Exception as e:
                    self._log_error(f"Failed to parse {self.header_format} RIP header for {file_path}: {str(e)}")
                    self._trace('FILE_FAILED', job=job['job_id'], file=filename, stage='header_parse', error=str(e))
                    return False

                header_ready_ns = time.perf_counter_ns()
                with self.trace_lock:
                    job['expected_size'] = expected_size
                    job['source_wait_ns'] += header_source_wait_ns
                    job['empty_reads'] += header_empty_reads
                self._trace(
                    'HEADER_READY',
                    monotonic_ns=header_ready_ns,
                    job=job['job_id'],
                    file=filename,
                    header_bytes=len(header),
                    expected_size=expected_size,
                    elapsed_ms=self._elapsed_ms(header_ready_ns - header_start_ns),
                    source_wait_ms=self._elapsed_ms(header_source_wait_ns),
                    empty_reads=header_empty_reads,
                )

                self._log(f"Streaming file {filename}, expected size: {expected_size}")
                # R3 passive RIP diagnostics: header fields + read begin
                self._record_header(header, expected_size, prn_index)
                clock_event('box.printer', 'prn_read_begin', prn_index=prn_index,
                            expected_bytes=expected_size, path=file_path)
                
                # 2. Modify and send header
                self.index += 1
                chunk_id = 0
                if self.index == 1:
                    pack_start_ns = time.perf_counter_ns()
                    modified_header = self._set_file_header(header, self.print_length)
                    pack_ns = time.perf_counter_ns() - pack_start_ns
                    with self.trace_lock:
                        job['pack_ns'] += pack_ns
                    self._trace(
                        'CHUNK_READY',
                        monotonic_ns=header_ready_ns,
                        job=job['job_id'],
                        chunk=chunk_id,
                        file=filename,
                        kind='header',
                        bytes=len(modified_header),
                        offset=0,
                        is_last=expected_size == self.header_size,
                        fill_ms=0,
                        pack_ms=self._elapsed_ms(pack_ns),
                    )
                    queue_begin = time.perf_counter_ns()
                    self._enqueue_forward_chunk(
                        modified_header,
                        job,
                        chunk_id,
                        0,
                        'header',
                        expected_size == self.header_size,
                        header_ready_ns,
                    )
                    queue_ns += time.perf_counter_ns() - queue_begin
                    chunk_id += 1
                
                # 3. Stream body
                curr_pos = self.header_size
                local_buffer = bytearray()
                local_buffer_offset = self.header_size
                fill_start_ns = None
                source_wait_start_ns = None
                source_wait_ns = 0
                empty_reads = 0
                chunk_source_wait_ns = 0
                chunk_empty_reads = 0
                
                while curr_pos < expected_size and self.running:
                    f.seek(curr_pos)
                    read_size = min(expected_size - curr_pos, self.buffer_size)
                    read_begin = time.perf_counter_ns()
                    chunk = f.read(read_size)
                    read_ns += time.perf_counter_ns() - read_begin
                    
                    if not chunk:
                        empty_reads += 1
                        chunk_empty_reads += 1
                        if source_wait_start_ns is None:
                            source_wait_start_ns = time.perf_counter_ns()
                        wait_begin = time.perf_counter_ns()
                        time.sleep(0.02)
                        rip_wait_ns += time.perf_counter_ns() - wait_begin
                        rip_wait_count += 1
                        continue

                    read_end_ns = time.perf_counter_ns()
                    recovered_wait_ns = 0
                    if source_wait_start_ns is not None:
                        recovered_wait_ns = read_end_ns - source_wait_start_ns
                        source_wait_ns += recovered_wait_ns
                        source_wait_start_ns = None

                    if not local_buffer:
                        local_buffer_offset = curr_pos
                        fill_start_ns = read_end_ns
                        chunk_source_wait_ns = 0
                        chunk_empty_reads = 0
                        self._trace(
                            'CHUNK_FILL_START',
                            monotonic_ns=fill_start_ns,
                            job=job['job_id'],
                            chunk=chunk_id,
                            file=filename,
                            offset=local_buffer_offset,
                            target_bytes=min(self.buffer_size, expected_size - local_buffer_offset),
                            wait_before_fill_ms=self._elapsed_ms(recovered_wait_ns),
                        )
                    else:
                        chunk_source_wait_ns += recovered_wait_ns

                    local_buffer.extend(chunk)
                    curr_pos += len(chunk)
                    self._rip_trace.call('body', prn_index, chunk)
                    
                    # Send in buffer_size chunks
                    while len(local_buffer) >= self.buffer_size:
                        pack_start_ns = time.perf_counter_ns()
                        payload = bytes(local_buffer[:self.buffer_size])
                        ready_ns = time.perf_counter_ns()
                        pack_ns = ready_ns - pack_start_ns
                        with self.trace_lock:
                            job['pack_ns'] += pack_ns
                        end_offset = local_buffer_offset + len(payload)
                        is_last = end_offset >= expected_size
                        self._trace(
                            'CHUNK_READY',
                            monotonic_ns=ready_ns,
                            job=job['job_id'],
                            chunk=chunk_id,
                            file=filename,
                            kind='body',
                            bytes=len(payload),
                            offset=local_buffer_offset,
                            is_last=is_last,
                            fill_ms=self._elapsed_ms(ready_ns - fill_start_ns),
                            pack_ms=self._elapsed_ms(pack_ns),
                            source_wait_ms=self._elapsed_ms(chunk_source_wait_ns),
                            empty_reads=chunk_empty_reads,
                        )
                        queue_begin = time.perf_counter_ns()
                        self._enqueue_forward_chunk(payload, job, chunk_id, local_buffer_offset, 'body', is_last, ready_ns)
                        queue_ns += time.perf_counter_ns() - queue_begin
                        del local_buffer[:self.buffer_size]
                        local_buffer_offset = end_offset
                        chunk_id += 1
                        fill_start_ns = None
                        chunk_source_wait_ns = 0
                        chunk_empty_reads = 0
                        if local_buffer:
                            fill_start_ns = read_end_ns
                            self._trace(
                                'CHUNK_FILL_START',
                                monotonic_ns=fill_start_ns,
                                job=job['job_id'],
                                chunk=chunk_id,
                                file=filename,
                                offset=local_buffer_offset,
                                target_bytes=min(self.buffer_size, expected_size - local_buffer_offset),
                                wait_before_fill_ms=0,
                            )
                
                # Flush remaining
                if len(local_buffer) > 0 and self.running:
                    pack_start_ns = time.perf_counter_ns()
                    payload = bytes(local_buffer)
                    ready_ns = time.perf_counter_ns()
                    pack_ns = ready_ns - pack_start_ns
                    with self.trace_lock:
                        job['pack_ns'] += pack_ns
                    self._trace(
                        'CHUNK_READY',
                        monotonic_ns=ready_ns,
                        job=job['job_id'],
                        chunk=chunk_id,
                        file=filename,
                        kind='body_tail',
                        bytes=len(payload),
                        offset=local_buffer_offset,
                        is_last=True,
                        fill_ms=self._elapsed_ms(ready_ns - fill_start_ns),
                        pack_ms=self._elapsed_ms(pack_ns),
                        source_wait_ms=self._elapsed_ms(chunk_source_wait_ns),
                        empty_reads=chunk_empty_reads,
                    )
                    queue_begin = time.perf_counter_ns()
                    self._enqueue_forward_chunk(payload, job, chunk_id, local_buffer_offset, 'body_tail', True, ready_ns)
                    queue_ns += time.perf_counter_ns() - queue_begin
                
                if not self.running: return False
                
                input_complete_ns = time.perf_counter_ns()
                with self.trace_lock:
                    job['input_complete_ns'] = input_complete_ns
                    job['input_bytes'] = expected_size
                    job['source_wait_ns'] += source_wait_ns
                    job['empty_reads'] += empty_reads
                self._trace(
                    'FILE_INPUT_COMPLETE',
                    monotonic_ns=input_complete_ns,
                    job=job['job_id'],
                    file=filename,
                    bytes=expected_size,
                    chunks=job['chunks_enqueued'],
                    source_wait_ms=self._elapsed_ms(job['source_wait_ns']),
                    empty_reads=job['empty_reads'],
                    detect_to_input_ms=self._elapsed_ms(input_complete_ns - job['detected_ns']),
                )
                self._maybe_log_job_summary(job)

                self._log(f"File {filename} streamed successfully")
                # R3 passive RIP diagnostics: completion + queued timing summary
                self._rip_trace.call('complete', prn_index)
                clock_event('box.printer', 'prn_read_queued', prn_index=prn_index,
                            duration_ns=time.perf_counter_ns()-started,
                            read_ns=read_ns, queue_and_copy_ns=queue_ns,
                            rip_growth_wait_ns=rip_wait_ns, rip_growth_wait_count=rip_wait_count,
                            queue_chunks=self.forward_queue.qsize(),
                            meaning='queued_not_sendall_or_physical_print_complete')
                return True
                
        except Exception as e:
            self._log_error(f"Error processing hot file {file_path}: {str(e)}")
            if job:
                self._trace('FILE_FAILED', job=job['job_id'], file=job['filename'], stage='input', error=str(e))
            return False

    def server_loop(self):
        """Main listening loop, serial processing of single connection"""
        while self.running:
            try:
                client_socket, addr = self.server_socket.accept()
                self._rip_trace.call('peer', addr)
                self._log(f"Accepted connection from: {addr[0]}:{addr[1]}")

                try:
                    client_socket.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    client_socket.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 256 * 1024 * 1024)
                    client_socket.settimeout(10.0)

                    while self.running:
                        try:
                            header = b''
                            while len(header) < self.header_size:
                                packet = client_socket.recv(self.header_size - len(header))
                                if not packet:
                                    break
                                header += packet

                            if len(header) < self.header_size:
                                if len(header) > 0:
                                    self.stop(f"Connection lost, header incomplete ({len(header)}/{self.header_size})")
                                break
                        except Exception as e:
                            if self.running:
                                self.stop(f"Header reception exception: {str(e)}")
                            break

                        self.index += 1

                        try:
                            expected_size = self._get_file_size(header)
                        except Exception as e:
                            self.stop(f"Failed to parse {self.header_format} RIP header: {str(e)}")
                            break

                        self._record_header(header, expected_size, self.index - 1)
                        remaining_size = expected_size - self.header_size

                        if self.index == 1:
                            self._queue_print_bytes(self._set_file_header(header, self.print_length), self.index - 1)

                        local_buffer = bytearray()
                        while remaining_size > 0 and self.running:
                            try:
                                read_size = min(remaining_size, self.buffer_size)
                                chunk = client_socket.recv(read_size)
                            except socket.timeout:
                                self.stop(f"Reception timeout: {addr[0]}:{addr[1]}")
                                break
                            except Exception as e:
                                if self.running:
                                    self.stop(f"Body data read exception: {str(e)}")
                                break

                            if not chunk:
                                break

                            remaining_size -= len(chunk)
                            local_buffer.extend(chunk)
                            self._rip_trace.call('body', self.index - 1, chunk)

                            # Accumulate until buffer_size is reached
                            if len(local_buffer) >= self.buffer_size:
                                self._queue_print_bytes(bytes(local_buffer), self.index - 1)
                                local_buffer.clear()

                        # Flush remaining data in local_buffer
                        if len(local_buffer) > 0:
                            self._queue_print_bytes(bytes(local_buffer), self.index - 1)

                        if remaining_size != 0:
                            self.stop(f"Packet #{self.index} transmission interrupted, {remaining_size} bytes remaining")
                            break
                        else:
                            self._rip_trace.call('complete', self.index - 1)
                            self._log(f"Packet #{self.index} received successfully, queue size: {self.forward_queue.qsize()}")

                            client_socket.close() # close client socket actively
                            if self.target_delay > 0:
                                time.sleep(self.target_delay)
                            break

                            #client_socket.close() # close client socket actively
                            #break
                            #接收完一个包后，到recv返回为空（客户端主动关闭socket），需要0.5秒，考虑都打印板卡缓冲负载问题，刚好使用这个时机

                except Exception as e:
                    if self.running:
                        self.stop(f"Client data processing error: {str(e)}")
                finally:
                    client_socket.close()
                    self._log(f"Connection closed: {addr[0]}:{addr[1]}, queue size: {self.forward_queue.qsize()}")
            except socket.timeout:
                continue
            except Exception as e:
                if self.running:
                    self.stop(f"Main listening loop critical exception: {str(e)}")

    def _record_forward_completion(self, chunk_info, metrics, accepted_ns, target):
        job_id = chunk_info.get('job_id')
        queue_wait_ns = metrics.get('queue_wait_ns', 0)
        self._trace(
            'CHUNK_ACCEPTED',
            monotonic_ns=accepted_ns,
            job=job_id,
            chunk=chunk_info.get('chunk_id'),
            file=chunk_info.get('filename'),
            kind=chunk_info.get('kind'),
            bytes=len(chunk_info['data']),
            offset=chunk_info.get('offset'),
            is_last=chunk_info.get('is_last', False),
            target=target,
            queue_wait_ms=self._elapsed_ms(queue_wait_ns),
            copy_ms=self._elapsed_ms(metrics.get('copy_ns', 0)),
            dll_ms=self._elapsed_ms(metrics.get('dll_ns', 0)),
            counter_ms=self._elapsed_ms(metrics.get('counter_ns', 0)),
            backpressure_ms=self._elapsed_ms(metrics.get('backpressure_ns', 0)),
            attempts=metrics.get('attempts', 1),
            expected_total=metrics.get('expected_total'),
            actual_total=metrics.get('actual_total'),
        )
        if job_id is None:
            return

        with self.trace_lock:
            job = self.trace_jobs.get(job_id)
            if not job:
                return

            job['output_bytes'] += len(chunk_info['data'])
            job['chunks_accepted'] += 1
            job['queue_wait_ns'] += queue_wait_ns
            job['copy_ns'] += metrics.get('copy_ns', 0)
            job['dll_ns'] += metrics.get('dll_ns', 0)
            job['counter_ns'] += metrics.get('counter_ns', 0)
            job['backpressure_ns'] += metrics.get('backpressure_ns', 0)
            job['send_attempts'] += metrics.get('attempts', 1)
            if chunk_info.get('is_last'):
                job['output_complete_ns'] = accepted_ns

        if chunk_info.get('is_last'):
            self._trace(
                'FILE_OUTPUT_COMPLETE',
                monotonic_ns=accepted_ns,
                job=job['job_id'],
                file=job['filename'],
                completion='dll_accepted' if target == 'HS DLL' else 'socket_sendall_returned',
                bytes=job['output_bytes'],
                chunks=job['chunks_accepted'],
                detect_to_output_ms=self._elapsed_ms(accepted_ns - job['detected_ns']),
            )
            self._maybe_log_job_summary(job)

    def _trace_incomplete_jobs(self, reason):
        with self.trace_lock:
            jobs = []
            for job in self.trace_jobs.values():
                if job['summary_logged'] or job.get('cancelled_logged'):
                    continue
                job['cancelled_logged'] = True
                jobs.append(dict(job))

        for job in jobs:
            self._trace(
                'FILE_CANCELLED',
                job=job['job_id'],
                file=job['filename'],
                reason=reason or 'driver_stopped_before_completion',
                input_bytes=job['input_bytes'],
                enqueued_bytes=job['enqueued_bytes'],
                output_bytes=job['output_bytes'],
                chunks_enqueued=job['chunks_enqueued'],
                chunks_accepted=job['chunks_accepted'],
            )

    def forward_worker(self):
        """Background thread for forwarding data to the target server"""
        while self.running:
            queue_item = None
            try:
                # Use timeout and poison pill for graceful exit
                queue_item = self.forward_queue.get(block=True, timeout=1.0)
                if queue_item is None:
                    self.forward_queue.task_done()
                    break

                dequeue_ns = time.perf_counter_ns()
                if isinstance(queue_item, dict) and 'data' in queue_item:
                    chunk_info = queue_item
                    chunk = chunk_info['data']
                else:
                    chunk = queue_item
                    chunk_info = {
                        'data': chunk,
                        'job_id': None,
                        'filename': None,
                        'chunk_id': None,
                        'offset': None,
                        'kind': 'legacy',
                        'is_last': False,
                        'ready_ns': dequeue_ns,
                        'enqueued_ns': dequeue_ns,
                    }

                metadata_ready = chunk_info.get('metadata_ready')
                if metadata_ready:
                    metadata_ready.wait()
                with self.trace_lock:
                    enqueued_ns = chunk_info.get('enqueued_ns', chunk_info.get('ready_ns', dequeue_ns))
                queue_wait_ns = max(0, dequeue_ns - enqueued_ns)
                self._trace(
                    'CHUNK_DEQUEUED',
                    monotonic_ns=dequeue_ns,
                    job=chunk_info.get('job_id'),
                    chunk=chunk_info.get('chunk_id'),
                    file=chunk_info.get('filename'),
                    kind=chunk_info.get('kind'),
                    bytes=len(chunk),
                    offset=chunk_info.get('offset'),
                    queue_wait_ms=self._elapsed_ms(queue_wait_ns),
                    ready_to_dequeue_ms=self._elapsed_ms(dequeue_ns - chunk_info.get('ready_ns', dequeue_ns)),
                    queue_depth=self.forward_queue.qsize(),
                )

                with self.forward_state_lock:
                    self.forward_active = True

                if self.forward_mode == "TCP/IP" and self.target_socket:
                    send_start_ns = time.perf_counter_ns()
                    self._trace(
                        'TARGET_SEND_BEGIN',
                        monotonic_ns=send_start_ns,
                        job=chunk_info.get('job_id'),
                        chunk=chunk_info.get('chunk_id'),
                        file=chunk_info.get('filename'),
                        bytes=len(chunk),
                        target='TCP/IP',
                    )
                    with clock_span('box.printer', 'forward_sendall',
                                    byte_start=self._sent_bytes, bytes=len(chunk)):
                        self.target_socket.sendall(chunk)
                    accepted_ns = time.perf_counter_ns()
                    self._sent_bytes += len(chunk)
                    self._rip_trace.call('sent', chunk)
                    metrics = {
                        'attempts': 1,
                        'queue_wait_ns': queue_wait_ns,
                        'dll_ns': accepted_ns - send_start_ns,
                    }
                    self._trace(
                        'TARGET_SEND_END',
                        monotonic_ns=accepted_ns,
                        job=chunk_info.get('job_id'),
                        chunk=chunk_info.get('chunk_id'),
                        file=chunk_info.get('filename'),
                        bytes=len(chunk),
                        target='TCP/IP',
                        elapsed_ms=self._elapsed_ms(accepted_ns - send_start_ns),
                    )
                    self._record_forward_completion(chunk_info, metrics, accepted_ns, 'TCP/IP')
                elif self.forward_mode == "HS DLL":
                    error, metrics = self._send_hs_chunk(chunk, chunk_info)
                    if error:
                        self._trace(
                            'CHUNK_FAILED',
                            job=chunk_info.get('job_id'),
                            chunk=chunk_info.get('chunk_id'),
                            file=chunk_info.get('filename'),
                            bytes=len(chunk),
                            target='HS DLL',
                            error=error,
                        )
                        self.stop(error)
                        break
                    metrics['queue_wait_ns'] = queue_wait_ns
                    self._record_forward_completion(chunk_info, metrics, time.perf_counter_ns(), 'HS DLL')
            except queue.Empty:
                continue
            except Exception as e:
                if self.running:
                    self.stop(f"Data forwarding exception to target server: {str(e)}")
            finally:
                if queue_item is not None:
                    with self.forward_state_lock:
                        self.forward_active = False
                    self.forward_queue.task_done()

    def stop(self, reason=None):
        """Stop driver: Stop listening service and disconnect from target server.

        :param reason: Reason for stopping, if provided records error and triggers fatal error handling
        :return: True for success, False for failure
        :raises: None
        :note:: Records error and triggers fatal error handling if reason is provided
        """
        with self.stop_lock:
            with self.forward_state_lock:
                finish_hs_task = reason is None and not self.forward_active and self.forward_queue.empty()

            self.running = False
            self._rip_trace.call('stop', reason)
            success = True
            self._trace_incomplete_jobs(reason)

            # Send poison pill to wakeup and terminate forward_worker
            try:
                self.forward_queue.put_nowait(None)
            except queue.Full:
                pass

            if reason:
                self._log_error(f"Abnormal stop: {reason}")
                if self.fatal_error_cb:
                    self.fatal_error_cb(reason)

            if self.server_socket:
                try:
                    self.server_socket.close()
                    self.server_socket = None
                except Exception as e:
                    self._log_error(f"Failed to close local server: {str(e)}")
                    success = False

            if self.target_socket:
                try:
                    self.target_socket.close()
                    self.target_socket = None
                    self.target_connected = False
                    self._log("Disconnected from target server")
                except Exception as e:
                    self._log_error(f"Failed to disconnect from target server: {str(e)}")
                    success = False

            if self.hs_port:
                with self.hs_lock:
                    if self.hs_task_started:
                        error_code = self.hs_port.finish_task() if finish_hs_task else self.hs_port.stop_task()
                        if error_code != HPE_SUCCESS:
                            self._log_error(f"Failed to end HS DLL send task: {get_error_name(error_code)}")
                            success = False
                        self.hs_task_started = False

                    error_code = self.hs_port.close()
                    if error_code != HPE_SUCCESS:
                        self._log_error(f"Failed to close HS DLL shared memory: {get_error_name(error_code)}")
                        success = False
                    self.hs_port = None
                    self.hs_sent_task_size = 0
                    self.target_connected = False

            self._log("Driver service stopped completely")

            return success