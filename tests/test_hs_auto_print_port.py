# -*- coding: utf-8 -*-

import ctypes
import os
import time
import unittest

from drivers.HsAutoPrintPort import HPE_ERROR_WRITE_MEMORY_NOT_ENOUGH, HPE_SUCCESS, HsAutoPrintPort
from drivers.Printer import Printer


class HsAutoPrintPortTest(unittest.TestCase):
    BUFFER_SIZE = 64

    def setUp(self):
        dll_path = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "drivers",
            "printer",
            "DLL",
            "KMemMapRipPrint.dll",
        )
        self.server = ctypes.CDLL(dll_path)
        self.server.CreateAutoPrintPort_Print.argtypes = [ctypes.c_int]
        self.server.CreateAutoPrintPort_Print.restype = ctypes.c_int
        self.server.StartRecvRipTask_Print.argtypes = []
        self.server.StartRecvRipTask_Print.restype = ctypes.c_int
        self.server.ReadDataAutoPrintPort_Print.argtypes = [
            ctypes.POINTER(ctypes.c_ubyte),
            ctypes.c_int,
        ]
        self.server.ReadDataAutoPrintPort_Print.restype = ctypes.c_int
        self.server.GetCanReadDataSize_Print.argtypes = []
        self.server.GetCanReadDataSize_Print.restype = ctypes.c_int
        self.server.CloseAutoPrintPort_Print.argtypes = []
        self.server.CloseAutoPrintPort_Print.restype = ctypes.c_int
        self.server_opened = False
        self.client_opened = False
        self.port = HsAutoPrintPort()

        self.assertEqual(self.server.CreateAutoPrintPort_Print(self.BUFFER_SIZE), HPE_SUCCESS)
        self.server_opened = True
        self.assertEqual(self.port.open(), HPE_SUCCESS)
        self.client_opened = True
        self.assertEqual(self.port.start_task(), HPE_SUCCESS)
        self.assertEqual(self.server.StartRecvRipTask_Print(), HPE_SUCCESS)

    def tearDown(self):
        if self.client_opened:
            self.port.stop_task()
            self.port.close()
        if self.server_opened:
            self.server.CloseAutoPrintPort_Print()

    def _read(self, size):
        buffer_ = (ctypes.c_ubyte * size)()
        self.assertEqual(self.server.ReadDataAutoPrintPort_Print(buffer_, size), HPE_SUCCESS)

        return bytes(buffer_)

    def test_receiver_progress_cannot_invalidate_ready_write(self):
        data = bytes(range(16))
        self.assertEqual(self.port.send(data), HPE_SUCCESS)
        self.assertTrue(self.port.can_send(len(data)))
        self.assertEqual(self._read(8), data[:8])
        self.assertEqual(self.port.send(data), HPE_SUCCESS)
        self.assertEqual(self._read(24), data[8:] + data)

    def test_wrap_exact_fill_and_data_integrity(self):
        block_a = bytes(range(48))
        block_b = bytes((100 + index) % 256 for index in range(56))
        self.assertEqual(self.port.send(block_a), HPE_SUCCESS)
        self.assertEqual(self._read(40), block_a[:40])
        self.assertTrue(self.port.can_send(len(block_b)))
        self.assertEqual(self.port.send(block_b), HPE_SUCCESS)
        self.assertEqual(self.server.GetCanReadDataSize_Print(), self.BUFFER_SIZE)
        self.assertFalse(self.port.can_send(1))
        self.assertEqual(self.port.send(b"x"), HPE_ERROR_WRITE_MEMORY_NOT_ENOUGH)
        self.assertEqual(self._read(self.BUFFER_SIZE), block_a[40:] + block_b)

    def test_oversized_write_is_rejected(self):
        data = bytes(range(self.BUFFER_SIZE + 1))
        self.assertFalse(self.port.can_send(len(data)))
        self.assertEqual(self.port.send(data), HPE_ERROR_WRITE_MEMORY_NOT_ENOUGH)

    def test_close_and_reopen_in_same_process(self):
        self.assertEqual(self.port.close(), HPE_SUCCESS)
        self.client_opened = False
        self.assertEqual(self.server.CloseAutoPrintPort_Print(), HPE_SUCCESS)
        self.server_opened = False

        self.assertEqual(self.server.CreateAutoPrintPort_Print(self.BUFFER_SIZE), HPE_SUCCESS)
        self.server_opened = True
        self.assertEqual(self.port.open(), HPE_SUCCESS)
        self.client_opened = True


class PrinterHsForwardingTest(unittest.TestCase):
    def test_start_send_verify_finish_and_close(self):
        dll_path = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "drivers",
            "printer",
            "DLL",
            "KMemMapRipPrint.dll",
        )
        server = ctypes.CDLL(dll_path)
        server.CreateAutoPrintPort_Print.argtypes = [ctypes.c_int]
        server.CreateAutoPrintPort_Print.restype = ctypes.c_int
        server.ReadDataAutoPrintPort_Print.argtypes = [
            ctypes.POINTER(ctypes.c_ubyte),
            ctypes.c_int,
        ]
        server.ReadDataAutoPrintPort_Print.restype = ctypes.c_int
        server.GetCanReadDataSize_Print.argtypes = []
        server.GetCanReadDataSize_Print.restype = ctypes.c_int
        server.CloseAutoPrintPort_Print.argtypes = []
        server.CloseAutoPrintPort_Print.restype = ctypes.c_int
        printer = None

        try:
            self.assertEqual(server.CreateAutoPrintPort_Print(1024), HPE_SUCCESS)
            printer = Printer(
                listen_ip="127.0.0.1",
                listen_port=0,
                forward_mode="HS DLL",
                buffer_size=1,
                target_timeout=1,
            )
            success, error = printer.start()
            self.assertTrue(success, error)

            data = bytes(range(128))
            printer.forward_queue.put(data)
            deadline = time.monotonic() + 2
            while printer.forward_queue.unfinished_tasks and time.monotonic() < deadline:
                time.sleep(0.01)

            self.assertEqual(printer.forward_queue.unfinished_tasks, 0)
            self.assertEqual(server.GetCanReadDataSize_Print(), len(data))
            buffer_ = (ctypes.c_ubyte * len(data))()
            self.assertEqual(server.ReadDataAutoPrintPort_Print(buffer_, len(data)), HPE_SUCCESS)
            self.assertEqual(bytes(buffer_), data)
            self.assertTrue(printer.stop())
            printer = None
        finally:
            if printer:
                printer.stop("test cleanup")
            server.CloseAutoPrintPort_Print()


if __name__ == "__main__":
    unittest.main()
