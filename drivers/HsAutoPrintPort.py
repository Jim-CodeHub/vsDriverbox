# -*- coding: utf-8 -*-
"""Python binding for the Honson RIP-side shared-memory print port."""

import ctypes
import os
import time


HPE_SUCCESS = 0
HPE_ERROR_WRITE_MEMORY_NOT_ENOUGH = 5
HPE_ERROR_SEND_TASK_NOT_STOP_OR_FINISH = 8
HPE_ERROR_RECV_TASK_NOT_STOP_OR_FINISH = 9

ERROR_NAMES = {
    0: "success",
    1: "create shared memory failed",
    2: "open shared memory failed",
    3: "send data failed",
    4: "receive data failed",
    5: "shared memory has insufficient write space",
    6: "shared memory has no readable data",
    7: "shared memory is not open",
    8: "send task has not stopped or finished",
    9: "receive task has not stopped or finished",
    10: "send task is stopped or not started",
    11: "send task is finished or not started",
    12: "receive task is stopped or not started",
    13: "receive task is finished or not started",
    14: "shared memory was already created",
    15: "shared memory was already opened",
}


class HsAutoPrintPort(object):
    def __init__(self):
        dll_path = os.path.join(
            os.path.dirname(os.path.abspath(__file__)),
            "printer",
            "DLL",
            "KMemMapRipPrint.dll",
        )
        self.lib = ctypes.CDLL(dll_path)
        self._bind()

    def _bind(self):
        self.lib.OpenAutoPrintPort_Rip.argtypes = []
        self.lib.OpenAutoPrintPort_Rip.restype = ctypes.c_int
        self.lib.CloseAutoPrintPort_Rip.argtypes = []
        self.lib.CloseAutoPrintPort_Rip.restype = ctypes.c_int
        self.lib.IsOpendedMemMap.argtypes = []
        self.lib.IsOpendedMemMap.restype = ctypes.c_bool
        self.lib.StartSendRipTask_Rip.argtypes = []
        self.lib.StartSendRipTask_Rip.restype = ctypes.c_int
        self.lib.FinishSendRipTask_Rip.argtypes = []
        self.lib.FinishSendRipTask_Rip.restype = ctypes.c_int
        self.lib.StopSendRipTask_Rip.argtypes = []
        self.lib.StopSendRipTask_Rip.restype = ctypes.c_int
        self.lib.IsCanSendData.argtypes = [ctypes.c_int]
        self.lib.IsCanSendData.restype = ctypes.c_bool
        self.lib.SendDataAutoPrintPort_Rip.argtypes = [
            ctypes.POINTER(ctypes.c_ubyte),
            ctypes.c_int,
        ]
        self.lib.SendDataAutoPrintPort_Rip.restype = ctypes.c_int
        self.lib.GetMemMapBufferSize.argtypes = []
        self.lib.GetMemMapBufferSize.restype = ctypes.c_int
        self.lib.GetMemMapAllWriteSize.argtypes = []
        self.lib.GetMemMapAllWriteSize.restype = ctypes.c_longlong

    def open(self):
        if self.lib.IsOpendedMemMap():
            return HPE_SUCCESS

        return self.lib.OpenAutoPrintPort_Rip()

    def close(self):
        if not self.lib.IsOpendedMemMap():
            return HPE_SUCCESS

        return self.lib.CloseAutoPrintPort_Rip()

    def start_task(self):
        return self.lib.StartSendRipTask_Rip()

    def finish_task(self):
        return self.lib.FinishSendRipTask_Rip()

    def stop_task(self):
        return self.lib.StopSendRipTask_Rip()

    def can_send(self, size):
        return self.lib.IsCanSendData(size)

    def send(self, data):
        error_code, _, _ = self.send_timed(data)

        return error_code

    def send_timed(self, data):
        size = len(data)
        if not size:
            return HPE_SUCCESS, 0, 0

        copy_start_ns = time.perf_counter_ns()
        buffer_ = (ctypes.c_ubyte * size).from_buffer_copy(data)
        copy_elapsed_ns = time.perf_counter_ns() - copy_start_ns

        dll_start_ns = time.perf_counter_ns()
        error_code = self.lib.SendDataAutoPrintPort_Rip(buffer_, size)
        dll_elapsed_ns = time.perf_counter_ns() - dll_start_ns

        return error_code, copy_elapsed_ns, dll_elapsed_ns

    def get_buffer_size(self):
        return self.lib.GetMemMapBufferSize()

    def get_all_write_size(self):
        return self.lib.GetMemMapAllWriteSize()


def get_error_name(error_code):
    return ERROR_NAMES.get(error_code, "unknown error")