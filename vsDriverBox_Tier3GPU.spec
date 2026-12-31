# -*- mode: python ; coding: utf-8 -*-
"""Standalone PyInstaller spec for Tier 3 GPU (RTX CUDA / PyTorch) Box build.
Builds into dist_tier3_gpu/vsDriverBox_Tier3GPU without touching the CPU Single-Pass build.
"""
from PyInstaller.utils.hooks import collect_dynamic_libs, collect_submodules

block_cipher = None

added_files = [
    ('src/icon/*.png', 'src/icon'),
    ('src/icon/*.ico', 'src/icon'),
    ('drivers/camera/DLL/*.dll', 'drivers/camera/DLL'),
    ('drivers/printer/DLL/*.dll', 'drivers/printer/DLL'),
    ('calib/*.yaml', 'calib'),
    ('calib/xbx20260902131545/*.yaml', 'calib/xbx20260902131545'),
    ('calib/20261210134404/*.yaml', 'calib/20261210134404'),
    ('translations.yaml', '.'),
]

torch_bins = [
    b for b in collect_dynamic_libs('torch')
    if b[0].lower().endswith('.dll')
]

a = Analysis(
    ['main.py'],
    pathex=[],
    binaries=torch_bins,
    datas=added_files,
    hiddenimports=[
        'drivers.camera.GpuPipeline',
        'drivers.camera.Direct1PassStitcher',
        'drivers.camera.RealtimeBandExtractor',
        'drivers.camera.StreamRealtime',
        'drivers.camera.BandBoundsVerification',
        'drivers.camera.ExactAxisWarp',
        'drivers.camera.AxisCubic',
        'drivers.camera.GridSampler',
        'drivers.camera.LocalSeamGrid',
        'drivers.camera.MachineStep',
        'drivers.camera.OutputCoordinates',
        'drivers.camera.SeamProfile',
        'drivers.camera.SeamRefine',
        'drivers.camera.OverlapHandoff',
        'drivers.camera.OverlapResidual',
        'drivers.camera.ObservedTransfer',
        'drivers.camera.FeatureTransfer',
        'drivers.camera.PackedPhase',
        'drivers.camera.JointClothEdge',
        'drivers.camera.ClothEdgeOverlap',
        'drivers.camera.StripEdgeRegistration',
        'drivers.camera.EarlyMachineYBridge',
        'drivers.camera.EarlyRowsWire',
        'utils.registration_verification',
        'utils.scan_origin_verification',
        'utils.process_performance',
        'scipy.spatial',
        'scipy.spatial._ckdtree',
        'scipy.interpolate',
        'stitch_stream_final',
        'stitch_stream_finalv2',
        'fastcore',
        'torch',
        'torch.nn',
        'torch.nn.functional',
        'torch.fft',
        'torch.cuda',
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=['rthook_tier3_gpu.py'],
    excludes=[
        'torchvision', 'torchaudio', 'torchtext',
        'tensorflow', 'tensorboard',
        'pandas',
        'IPython', 'jedi', 'parso', 'pygments', 'astroid',
        'nbformat', 'jsonschema', 'jsonschema_specifications', 'traitlets',
        'zmq', 'pytest',
    ],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)

# Strip static build-only artifacts (*.lib, *.pdb, headers, torch tests) to save ~2.8 GB!
def _keep_entry(entry):
    dest = entry[0].replace('\\', '/').lower()
    src = entry[1].replace('\\', '/').lower()
    if dest.endswith(('.lib', '.pdb', '.h', '.hpp', '.cuh', '.a')):
        return False
    if src.endswith(('.lib', '.pdb', '.h', '.hpp', '.cuh', '.a')):
        return False
    if any(seg in dest for seg in ('torch/include/', 'torch/share/')):
        return False
    return True

a.binaries = [e for e in a.binaries if _keep_entry(e)]
a.datas = [e for e in a.datas if _keep_entry(e)]

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='vsDriverBox',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon='src/icon/State_Standby.ico',
)

coll = COLLECT(
    exe,
    a.binaries,
    a.zipfiles,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name='vsDriverBox_Tier3GPU',
)
