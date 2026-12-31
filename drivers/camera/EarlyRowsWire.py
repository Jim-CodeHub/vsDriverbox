"""Send finalized gray rows on the paired 300 DPI machine-Y interface."""
import os
import select
import struct
from time import monotonic
import numpy as np
from drivers.camera.EarlyMachineYBridge import MachineYBridge

GREETING = b'DAOY2OK!'
MAGIC = 0x32594D47
HEADER = struct.Struct('<IIIIId')
INTERVAL = struct.Struct('<ddQQ')
STEP_INTERVAL = struct.Struct('<dd')
STEP_GREETING = b'DAOY1OK!'
CLASSIC_MAGIC = 0x4D414749
STEP_MAGIC = 0x594D4147


def read_protocol(sock, wait):
    """None means no greeting yet. An incomplete or unknown greeting is an error."""
    if not select.select([sock], [], [], wait)[0]:
        return None
    greeting = bytearray()
    deadline = monotonic() + 5
    while len(greeting) < len(GREETING):
        if not select.select([sock], [], [], max(0, deadline-monotonic()))[0]:
            raise TimeoutError(f'Incomplete printer greeting {bytes(greeting)!r}')
        part = sock.recv(len(GREETING)-len(greeting))
        if not part:
            raise ConnectionError(f'Printer closed during greeting {bytes(greeting)!r}')
        greeting.extend(part)
        if not any(value.startswith(greeting) for value in (GREETING, STEP_GREETING)):
            raise ValueError(f'Unknown printer greeting {bytes(greeting)!r}')
    return 'ready' if greeting == GREETING else 'step'


class EarlyRowsSender:
    def __init__(self, protocol='ready', dpi=300):
        units = float(os.environ.get('DAODAI_PRINT_ENCODER_UNITS', '846.674511420693'))
        self.bridge = MachineYBridge(units, eager=True)
        self.sent_rows = 0
        self.direct_mode = None
        self.last_end = None
        self.protocol = protocol
        self.dpi = dpi
        self.origin = None

    def send(self, sock, band, step):
        bounds = getattr(step, 'machine_bounds', None)
        if self.protocol is None:
            # A slow new receiver can still announce itself before the first image.
            self.protocol = read_protocol(sock, 1.0) or 'classic'
        if band.ndim != 2 or band.dtype != np.uint8 or not np.isfinite(float(step)):
            raise ValueError('Invalid camera image or row step')
        ready = getattr(step, 'ready_rows', None)
        direct = ready is not None
        if self.direct_mode is not None and direct != self.direct_mode:
            raise ValueError('Gray coordinate system changed during transmission')
        if direct or self.protocol == 'ready':
            if self.dpi != 300:
                raise ValueError('机器行协议需要 300 DPI')
            if bounds is None or float(step) != len(band):
                raise ValueError('Machine-row transmission requires a calibrated band and its Step interval')
        if direct:
            row0,row1 = ready
            if row0 != self.sent_rows or row1-row0 != len(band) or (
                    self.last_end is not None and abs(bounds[0]-self.last_end)>1e-4):
                raise ValueError('Discontinuous Box-local output')
            gray = band
            status = dict(mapping='local_seam_grid',published_stop=row1)
        elif self.protocol == 'ready':
            row0 = self.bridge.output_next
            gray, status = self.bridge.append(band, bounds, 300)
            row1 = self.bridge.output_next
        else:
            gray = band
            row0, row1 = self.sent_rows, self.sent_rows + len(band)
            status = dict(mapping='camera_native', published_stop=row1)
        if gray is None or len(gray) != row1-row0:
            raise ValueError('Invalid ready gray range')
        h,w = gray.shape
        magic, extension = CLASSIC_MAGIC, b''
        if self.protocol == 'ready':
            magic, extension = MAGIC, INTERVAL.pack(*bounds, row0, row1)
        elif self.protocol == 'step' and bounds is not None:
            wire_bounds = bounds
            if direct:
                # V1 uses this interval to map colors to printing rows. Describe
                # the grid already sampled by Box so that its mapping is identity.
                # Keep the original board readings in the acquisition/clock log.
                if self.origin is None:
                    self.origin = bounds[0]
                wire_bounds = tuple(self.origin + r*self.bridge.units for r in (row0, row1))
            magic, extension = STEP_MAGIC, STEP_INTERVAL.pack(*wire_bounds)
            status.update(wire_bounds=wire_bounds, board_bounds=bounds)
        wire_step = float(h) if direct or self.protocol == 'ready' else float(step)
        head = HEADER.pack(magic, HEADER.size+len(extension)+gray.nbytes, w,h,gray.nbytes,wire_step)
        sock.sendall(head + extension)
        # LocalSeamGrid bands are already C-contiguous; avoid ascontiguousarray
        # overhead while retaining the zero-copy memoryview wire path.
        payload = gray if gray.flags.c_contiguous else np.ascontiguousarray(gray)
        sock.sendall(memoryview(payload).cast('B'))
        self.sent_rows,self.direct_mode,self.last_end = row1,direct,bounds[1] if bounds else None
        status.update(protocol=self.protocol, width=w, rows=h)
        return status
