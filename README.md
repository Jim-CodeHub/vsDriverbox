# Vision Driver Box 1.2.1_Beta_24_20261212_R2_TRIAL

---

## 本分支（`xcq`）交付说明：1.2.1_R3_20261229_FAST1PASS（单遍直采极速版）

- **源码位置**：本分支根目录（完整 Box 1.2.1_R3_20261229_FAST1PASS 源码，共 119 个文件）。
- **安装包 EXE（205.39 MB）下载**：[vsDriverBox_Setup_1.2.1_R3_20261229_FAST1PASS.exe](https://github.com/Jim-CodeHub/vsDriverbox/releases/download/v1.2.1-R3-FAST1PASS-xcq/vsDriverBox_Setup_1.2.1_R3_20261229_FAST1PASS.exe)
  - 因安装包超过 GitHub 普通文件 100 MB 限制，EXE 托管在本仓库 Release 标签 `v1.2.1-R3-FAST1PASS-xcq` 的附件中，可直接点击上方链接下载，或在该 Release 页面下载。
- **详细版本说明**：见本分支根目录 `版本说明_20261229_单遍极速版.md`。

本目录是 Beta 23 的独立试验分支，仅供离线对比。沿用打印接口、按 Step 累计的行界与标定程序。没有制作覆盖安装包。

## 使用

保留完整程序目录，双击 vsDriverBox.exe。设置页仍然分别指定正向与反向标定。试验版设置独立保存在 %APPDATA%\VisionDriverBox_Beta24_Trial\.syscfg。首次启动读程序目录 src\.syscfg，未继承正式版设置。请核对设备、标定和端口，避免两版同时占用相同端口。

随附的 4_final_calib.yaml 与 5_final_calib.yaml 是新机 20261210134404 同批生成的 R2，只用于该机。其他机器须使用各自成对标定，不能混用。试验目录不带正式安装脚本。

## 试验内容

- 只有相邻曝光的重叠区域有足够纹理且不同横向位置出现方向相反的纵向偏差时，才收紧横向斜率并把一小部分纵向偏差留给下一段核对。全幅同向偏移保留原处理。累计输出距离只取决于 Step。
- 保留原窗口尺寸和图像分辨率，复用频域缓冲区。多个窄纹理窗口共享既有线程池，保持原来选出的区域和测量顺序。
- CPU 取样器合并反扫翻转和标定取样，直接计算接头所需的两个方向偏移。旧版取样库缺少相应入口时自动使用原有路径。具体加速效果以交替回放报告为准。
- 现场供图受采集、磁盘、负载及网络影响。报告区分首包等待、全部相邻整包间隔和连续段。板上标称间距无法代替独立实测的绝对尺寸。

## 从源码构建

在本目录用 64 位 Windows 和对应的 Python 环境。CPU 模块由 tools\native\build_local_seam.ps1 使用 Zig 0.13.0 构建，再用 python -m PyInstaller vsDriverBox.spec 生成独立目录。将 src\.syscfg 配入该目录的 src 子目录。
