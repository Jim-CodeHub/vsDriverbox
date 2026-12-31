# -*- coding: utf-8 -*-
"""PyInstaller runtime hook for standalone Tier 3 GPU (CUDA) build."""
import os

os.environ.setdefault("KMP_DUPLICATE_LIB_OK", "TRUE")
os.environ.setdefault("BOX_SPEED_TIER", "tier3_gpu")
os.environ.setdefault("BOX_STITCH_ENGINE", "legacy")
os.environ.setdefault("BOX_APP_VERSION", "1.2.1_R3_20261229_TIER3_GPU")
