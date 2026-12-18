# 项目会话状态

## 文档用途

记录本项目跨会话的目标、约束、实现与验证状态、未决事项及下一步。无源码或运行证据支持的内容均标记为待确认。

## 当前目标

- 修复汉森共享内存 DLL 的环形缓冲、同步和关闭重开缺陷。
- 构建 x64 Release DLL，替换当前分支 `drivers/printer/DLL/KMemMapRipPrint.dll`。
- 在当前分支完整接入 HS DLL 转发路径，同时保留 TCP/IP RAW 9100、热文件夹及新旧文件头逻辑。
- 建立可重复的 DLL 与 `Printer` 集成测试。

## 已确认约束

- 打印数据存在两条发送路径：TCP/IP RAW 9100 端口，以及汉森提供的共享内存 DLL。
- 汉森 Demo/备注描述的使用方式为：读取就绪标志，随后持续发送数据。
- 实际运行会报告：`SendDataAutoPrintPort_Rip` 返回值为 `5`。
- 审查证据范围包括当前仓库，以及 `F:\Project backup\DriverBoxStuff\kmemmapripprint(汉森SDK-共享内存DLL源码)\kmemmapripprint`。
- 当前请求是问题审查与归因，不授权直接修改 DLL 或应用实现。
- 用户已在后续明确授权修复 DLL、替换项目 DLL，并在当前分支完成最新实现。

## 实现与验证状态

- 已完整审查当前分支 `drivers/Printer.py`、Git `dll` 分支中的 Python DLL 包装与转发实现，以及汉森 SDK 的接口头文件、Demo、RIP/Printer 两端包装和共享内存实现。
- 已确认返回值 `5` 为 `HPE_ERROR_WRITE_MEMORY_NOT_ENOUGH`，由客户端 DLL 的 `CRipPrintMemMap::WriteBufferData()` 在本地返回，不是服务端返回的响应码。
- 已确认项目携带的 `KMemMapRipPrint.dll` 与汉森源码包 `Bin64`、`Output/dll/64/Release` 中的 DLL 完全相同：长度均为 14848 字节，SHA-256 均为 `A722BA2706DF6E866AD5489C1959D145383813FE08E6FA13D63515B387988BA7`。
- 已使用项目实际 DLL 构造 64 字节共享环形缓冲进行最小复现：写入 16 字节、读取 8 字节后，缓冲实际空闲 56 字节，但 `IsCanSendData(16)` 返回 `False`，`SendDataAutoPrintPort_Rip(..., 16)` 返回 `5`。
- 已复现现场描述的检查/发送竞态：生产者预检查返回 `True`，接收端在两次调用之间读取 8 字节，随后发送返回 `5`。
- 已对仓库自身的 20 个 Python 源文件执行无输出文件的编译语法检查，全部通过；`git diff --check` 通过，本文档无行尾空白。
- 未执行正式 PyInstaller/Inno Setup 打包：本机登记的 Python 3.10 基础路径已失效，隔离运行时也未安装 PyInstaller；项目 `build.bat` 会先删除现有 `setup_exe`，因此未在注定失败的环境中破坏已有安装包。
- 已在汉森 SDK 隔离工作副本中修复环形缓冲容量计算，将可读/可写判断与实际复制、位置更新置于同一个命名互斥量区间，并修复关闭后全局对象未释放、打开失败句柄泄漏等问题。
- 已使用 Visual Studio MSBuild 18.7.8、MSVC v145 构建 x64 Release DLL，最终构建无警告；项目 DLL 已替换，大小为 19968 字节，当前 SHA-256 为 `F4D41FB6EE20188EAB415FB21137734774DAEC2D28B4F3333D5B4C7FE9670A12`。
- 已新增 `drivers/HsAutoPrintPort.py`，按真实 C ABI 绑定 32 位长度、字节指针和 64 位总写入量，并提供错误码语义。
- 已在当前 `drivers/Printer.py` 接入 HS DLL：延迟启动发送任务、以原子发送返回值处理背压、限时重试、成功后核对总写入量、正常空闲停止时完成任务、故障或仍有活动数据时停止任务，并在关闭前串行化 DLL 调用。
- 已将打印 DLL 加入 `vsDriverBox.spec` 的打包数据。
- 已新增 5 项自动测试，覆盖原始竞态回归、回绕/恰好写满/字节完整性、超容量拒绝、同进程关闭重开，以及 `Printer` 启动/发送/校验/完成/关闭；全部通过。
- 已保存可审计的汉森源码补丁 `docs/patches/KMemMapRipPrint-fix.patch`，并验证其可干净应用到转为 UTF-8 BOM 的四个原始源文件。
- 已按用户后续授权，在 `F:\Project backup\DriverBoxStuff\kmemmapripprint(汉森SDK-共享内存DLL源码-已修复)\kmemmapripprint` 建立完整修复源码副本，原汉森 SDK 目录保持不变。
- 已修复汉森 `.vcxproj` 的 PostBuild 路径未加引号问题，使 SDK 位于含空格路径时仍可完成 DLL/导入库复制；对应补丁为 `docs/patches/KMemMapRipPrint-build-path-fix.patch`。
- 已从 F: 修复源码副本重新完成 x64 Release 构建；`Code/x64/Release`、`Bin64`、`Output/dll/64/Release` 与项目当前 DLL 的 SHA-256 完全一致。
- PyInstaller 6.21 已尝试使用隔离 Python 3.12 构建，但项目 `.venv` 中 NumPy/OpenCV/Matplotlib 等为旧 Python 3.9 ABI，构建在分析阶段失败；未生成可交付安装包，现有 `setup_exe` 未触碰。
- 已检查配置界面到 DLL 的完整选通链路：中文、英文、越南文的下拉值均为精确字符串 `HS DLL`；保存时原样写入 `forward_mode`，`main.py` 原样传入 `Printer`，`Printer` 能命中 HS DLL 分支，包装层实际解析到项目 `drivers/printer/DLL/KMemMapRipPrint.dll`，打包清单也包含该 DLL。路由契约检查及 5 项 DLL 集成测试均通过。

## 审查结论

- 确认存在客户端 DLL 缺陷，位置为汉森源码 `RipPrintMemMap.cpp` 的 `IsCanWriteData()`：非空环形缓冲分支计算的是“已占用量是否大于请求量”，而正确条件应为“总容量减已占用量是否大于等于请求量”。
- `IsCanWriteData()` 未持有命名互斥量；`WriteBufferData()` 又在加锁前重复检查，因此“检查可写”与“实际写入”不是原子操作。接收端推进读指针会让错误公式的判断从真变假，直接产生已复现的返回值 `5`。
- 同一公式也可能在实际空闲空间不足时错误返回可写，导致覆盖尚未读取的数据；风险不止是误报错误码，还包括静默数据损坏。
- 汉森 Demo 采用“检查可写 → 读取文件 → 发送”的分离时序，读取文件进一步扩大竞态窗口；因此 Demo 的调用方式不能规避 DLL 内部缺陷。
- 服务端消费速度和单次读取大小会改变复现概率，使问题看似来自接收端；但返回值 `5` 的本地产生路径和充足空间下的确定性复现已经证明：无需假设服务端故障即可完整解释该错误。实际打印服务是否另有缺陷，仍需其应用源码或运行日志才能独立判断。
- DLL 还存在生命周期缺陷：`Exit()` 不清除 `m_bOpened`，导出层关闭后不删除并置空全局对象，导致同一进程关闭后重新打开可能误判已打开并访问已解除映射的指针。
- Git `dll` 分支的 Python 绑定与头文件签名不一致：DLL 的长度参数为 32 位 `int`，包装却声明为 `c_uint64`；导出函数是默认 C 调用约定，包装使用 `windll`。x64 下通常不会直接导致本次错误码 `5`，但应按真实 ABI 修正，尤其不能沿用到 32 位构建。
- Git `dll` 分支在发送失败后仍递增本地写入计数，并在 `stop()` 关闭映射后继续查询 DLL 写入量，存在二次异常或访问无效映射的风险。

## 建议修复

1. 在 DLL 内用 `INT64 used = allWrite - allRead` 作为唯一占用量，校验 `0 <= used <= bufferSize`，并以 `0 < writeSize <= bufferSize - used` 判断可写。
2. 将容量判断与复制、写指针/总写入量更新放在同一次互斥锁持有期间；公开的 `IsCanWriteData()` 可复用同一个“已持锁判断”辅助函数。读取侧也应对称地把可读判断与复制、读指针更新合并为原子操作。
3. 明确拒绝大于共享缓冲容量或非正数的单次请求，避免空缓冲分支无条件允许越界写入。
4. 修复关闭/重开：关闭时解除映射并清空状态，删除全局对象并置空；失败路径完整关闭此前创建的事件、互斥量和映射句柄。
5. Python 包装按头文件绑定 `c_int` 长度、`POINTER(c_ubyte)` 数据和 `c_longlong` 总写入量，并统一 DLL 的调用约定；错误码文档改为正数枚举。
6. 应用层将容量不足视为背压并限时重试；只有成功写入后才累计本地计数，失败后不得继续查询已被关闭的 DLL。正常任务结束调用 `FinishSendRipTask_Rip()`，取消或故障才调用 `StopSendRipTask_Rip()`。
7. 建立空、部分占用、回绕、恰好写满、已满、请求大于容量、检查与写入间发生读取、计数跨多圈、关闭后重开等自动测试；并用序列号或哈希验证接收字节与发送字节完全一致。

## 未决事项

- 修复后 DLL 是否还需要提供 32 位构建，待部署环境确认；当前项目与本次产物均为 x64。
- 实际打印服务是否还存在独立的消费、停止或恢复缺陷，需其应用源码或运行日志才能继续审查。
- 真实打印服务上的长时间连续打印、服务端暂停/停止和故障恢复仍需设备联调验证。
- 正式安装包构建需修复或重建与实际 Python 版本一致的项目虚拟环境。
- 配置修改不会热切换已经运行的 `Printer` 子进程；选择 DLL 后必须停止并重新启动系统才能切换发送路径。
- “加载配置”导入后没有调用 `_on_forward_mode_change()`，因此导入 DLL 模式时地址和端口控件的禁用状态不会立即刷新，但按“确定”保存并重启后实际路由值仍可生效。
- 旧版配置可能使用 `Hs DLL`，当前代码只接受精确值 `HS DLL`，尚未做历史值归一化；通过当前配置界面直接选择不会遇到此问题。

## 下一步

1. 在真实打印服务上执行连续大数据、接收端暂停后恢复、应用正常停止和故障停止验证。
2. 重建可用的 Python 打包环境后运行 `build.bat`，确认安装包携带新打印 DLL。
