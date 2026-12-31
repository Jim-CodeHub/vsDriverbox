# Vision Driver Box 接口与参数说明

适用版本为 `1.2.1_Beta_22_20261211_MANUAL_START` 的 scan/feed 命名更新版。安装文件沿用原文件名，以交付的 SHA-256 区分构建。

## 1. 坐标和数组

- **走布方向 X 对应 `feed`**。采集记录用 `Step` 表示累计位置，输出灰度图按此方向排列图像行。
- **布幅方向 Y 对应 `scan`**。这是小车扫描方向，采集记录用 `MotionStartPoint`（MSP）表示扫描起点，输出灰度图按此方向排列图像列。
- 标定板的 ChArUco `x_mm` 对应布幅，`y_mm` 对应走布。`board_transposed` 校正帧在内存中为 `[scan 行, feed 列]`。最终 `gray_tar` 为 `[feed 行, scan 列]`，即 NumPy `shape == (height, width)`。
- PLC 驱动的历史 `XaxisPosition` 是小车扫描位置，`YaxisPosition` 是走布位置。这两个寄存器名来自板卡接口。标定网格的取向和符号由两份 YAML 确定。

## 2. 相机采集输入

`LocalImageInfos.json` 保存按采集顺序排列的记录。每条有 `ImagePath`（相对图像路径）和 `Info`。Box 处理同序的一张原始灰度图和以下三个字段。

- `Info.Step` 为板卡给出的累计走布位置，编码器单位。它的差值决定本次走布区间。它与发送协议里表示图像行数的浮点 `step` 属于两个量。
- `Info.MotionStartPoint` 为扫描起点，编码器单位。值为 0 时走现有的启动原点处理。
- `Info.Direction` 为布尔值。`True` 使用正向标定（出厂文件名 `4_final_calib.yaml`），`False` 使用反向标定（出厂文件名 `5_final_calib.yaml`）。当前板卡驱动从 `is_right_to_left()` 读取此位。

## 3. 标定 YAML 与 Box 内部命名

在配置中通过 `calib_file` 和 `calib_file_false` 指定同机同批的正反向 YAML。两份文件的方向模型分别校验，`machine_constants` 的四个键必须成对一致。Box 通过 `MachineGeometry.from_yaml_constants()` 读入并映射这四项，映射只涉及命名。

- `d_step_x` → `feed_step_units_per_calibrated_px`，单位为 Step 编码器单位/标定像素。用于走布落位和相机侧取样行跨度。
- `d_msp_y` → `scan_msp_units_per_calibrated_px`，单位为 MSP 编码器单位/标定像素。用于幅宽落位和 MSP 基准换算。
- `false_x_offset_px` → `reverse_feed_offset_px`，单位为标定像素。用于反向帧的走布原点。
- `false_y_offset_px` → `reverse_scan_offset_px`，单位为标定像素。用于反向帧的扫描原点。

输出打印网格有自己的 `feed_step_units_per_output_row`。现行 300 DPI 链路的默认值为 `846.674511420693`，环境变量名为 `DAODAI_PRINT_ENCODER_UNITS`。Box 按任务内相同原点将累计 Step 换算成行边界，两个边界相减得到本条输出行数。相机侧的标定尺度用于找源像素，打印网格尺度用于确定目标行号。

## 4. 操作员配置

程序读取顺序为用户 `%APPDATA%\VisionDriverBox\.syscfg`、旧位置 `D:\vsDriverbox\.syscfg`、安装目录 `src\.syscfg`。界面导入导出的 `.cfg` 使用 `header = VDB_CFG_V1` 和 `data`。程序保存到用户目录。

- `canvas_start_pos` 是沿 `scan` 轴的手动裁窗起点，单位为标定像素，新装初始值为 7906。实际开窗还使用首帧 MSP 和扫描端基准。现场应填该机器及该幅宽已确认的起点。
- `canvas_end_pos` 是**裁窗宽度**，单位为输出像素。界面按 `int(print_width * dpi / 25.4)` 将毫米幅宽写入该字段。例如 1800 mm 对应 21259 px，1400 mm 对应 16535 px。
- `canvas_start_auto` 控制自动裁窗起点，默认关闭。自动模式按正反向共同有效图像范围居中。旧配置的手动起点在升级时保留。在本版重新勾选自动并保存后，该选择由 `canvas_start_settings_version` 持久化。
- `stitch_left_ref`、`stitch_right_ref` 是左右扫描参考位置，单位为 MSP 编码器单位。与扫描标定尺度一起用于首帧定位。
- 兼容字段 `img_stitch_offset` 指反向**首帧**的扫描锚点偏移，单位为像素。实时启动通常自动推算，诊断可用现有 `BOX_FORCE_X_INVERT` 覆盖。每张反向帧的标定原点偏移对应上节的 `reverse_scan_offset_px`。
- `overlap_offset_pix` 是走布方向预留的取样边缘，默认 500 px。`stream_seam_inset` 是配准参考区内缩，默认 384 px。两者分别参与裁条和重叠配准。
- `data_recv_addr`、`data_recv_port` 是 Box 发灰度条时连接的打印软件地址，出厂默认 `127.0.0.1:9120`。RIP 转发另用 `data_listen_*` 监听设置和 `forward_target_*` 目标设置。

## 5. Box 到打印软件

Box 按序发送完整 `gray_tar` 条。负载为连续行优先的单通道 `uint8` 数据，每包 `width × height` 字节。`width` 沿 scan，`height` 沿 feed。本版直接出图路径中，头部 `step` 的值等于本包高度，类型为 float64。

所有模式使用小端 28 字节基本头 `<IIIIId`。字段依次是标识、包总字节数、宽、高、灰度负载字节数、`step`。TCP 接收端在连接后选择以下协议。

- **Classic**。接收端省略问候字节，包标识为 `0x4D414749`，基本头后紧跟灰度负载。
- **Step**。接收端发 `DAOY1OK!`，包标识为 `0x594D4147`，扩展头 `<dd` 存起止位置。Box 已完成取样的条，使用与打印行网格对应的起止编码器位置，便于配套端按同一行号处理。
- **Ready**。接收端发 `DAOY2OK!`，包标识为 `0x32594D47`，扩展头 `<ddQQ` 存原板卡 Step 区间和半开区间 `[start_row, end_row)`。已发布条下一包从上一包结束行继续。

RIP 属于后续文件转发路径。上述问候和灰度包用于相机数据通道。

## 6. 日志与兼容字段

人读日志使用 feed/scan 命名。结构化 `calibration_selection` 增加 `machine_geometry`，可直接查看四个内部标定值。`band_output_geometry` 增加 `scan_crop_start_px`、`scan_width_px`、`scan_crop_canvas_row0`、`feed_source_columns`。`local_seam_grid` 增加 `scan_stations`、`scan_seam_max_px`、`feed_step_units_per_output_row`。

结构化事件原有的 `machine_constants`、`x_base`、`x_invert`、`canvas_start`、`output_window_row0`、`source_columns`、`x_stations` 等可继续用于旧分析工具。配准明细中 `raw_x`、`canvas_x`、`measured_dx_px` 属于配准画布的 feed 轴，`raw_y_nominal`、`canvas_y`、`measured_dy_px` 属于 scan 轴。它们沿用原来数组坐标定义和正负号。

## 7. 回放与构建

12 月 10 日分别用重标定 4/5 和 CV5 回放各 8 张。12 月 11 日 CV5 在手动和自动裁窗下各回放 10 张。逐包比较原安装版和更新源码及冻结版的灰度负载 SHA-256 和完整 TCP 包头，并在四组中覆盖 Step、Ready 和 Classic 三种协议。一起保存的验收文件按案例记录行高、总行数和哈希。

在 `源码` 下用 Python 3.10 的项目构建环境执行 `python -m PyInstaller --noconfirm --clean vsDriverBox.spec`。再用 Inno Setup 6 编译 `vsDriverBox_Setup.iss`，传入 `/DAppVersion=1.2.1_Beta_22_20261211_MANUAL_START`。默认从 `dist\vsDriverBox` 取冻结程序，默认安装配置由 `src\.syscfg` 提供。
