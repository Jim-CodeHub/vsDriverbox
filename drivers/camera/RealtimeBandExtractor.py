# -*- coding: utf-8 -*-
"""实时“整帧校正 -> 帧间配准 -> 当前帧裁条”入口。

实现暂留在 StreamRealtime 模块以兼容现场旧包和诊断脚本；新业务代码只从本模块
导入 RealtimeBandExtractor，避免继续把实时打印链路误称为“大图拼接”。
"""

from drivers.camera.StreamRealtime import RealtimeBandExtractor

__all__ = ["RealtimeBandExtractor"]
