"""Numeric legacy row step with optional encoder bounds; safe to pickle."""
class MachineStep(float):
    def __new__(cls, rows, start=None, end=None):
        obj = super().__new__(cls, rows)
        obj.machine_bounds = None if start is None else (float(start), float(end))
        return obj
