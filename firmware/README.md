# Neos75 firmware — offline build

源规格为 `../docs/DESIGN.md` 和 `../docs/PROTOCOL.md`；本机地址、限制及上机顺序见
`../docs/FIRMWARE.md`。文件名 release 表示试运行标志策略。V6 已在无 DFU 后缀的 11 月内测底包上完成真机升级，持续压测中出现过一次屏幕掉线，详见[测试记录](../docs/USB_HID.md)。

V6 的 dev、release 和桌面端离线补丁均默认支持[双通道 HID 实时显示](../docs/USB_HID.md)。正常刷写请省略 `--dual-hid`，该选项只用于复现 V5 实验版。普通 V5 和早期 `--ep0-*` 测速版仍通过 BA 显示。

历史正式版按 [版本与底包对应表](../docs/USB_HID.md#手动选择补丁版本) 生成。[`make_patch.py`](make_patch.py) 的 `RELEASES` 记录各版本的能力及允许的镜像摘要。`build_all_releases` 为每个已适配的底包生成离线补丁。[`runtime_legacy.c`](runtime_legacy.c) 保留了项目在 `v1.8.1` 的 V3l 和 `v1.10.1` 的 V4 源码差异，编译时按版本选择。V5 和 V6 使用 [`runtime.c`](runtime.c)。修改后请运行 [跨版本测试](tests/test_release_versions.py)，核对历史镜像、回读、还原及启动应答。

在仓库根目录使用 PowerShell：

```powershell
New-Item -ItemType Directory -Force firmware/.tmp | Out-Null
$env:TEMP = (Resolve-Path firmware/.tmp).Path
$env:TMP = $env:TEMP
python -m venv firmware/.venv
firmware/.venv/Scripts/python -m pip --isolated install --index-url https://pypi.org/simple --no-cache-dir -r firmware/requirements.txt
firmware/.venv/Scripts/python -m pip --isolated install --index-url https://pypi.org/simple --no-cache-dir -r tools/requirements-flash.txt
```

编译器使用官方 Arm GNU Toolchain **14.3.Rel1 / GCC 14.3.1 20250623** Windows 便携版：

<https://developer.arm.com/-/media/Files/downloads/gnu/14.3.rel1/binrel/arm-gnu-toolchain-14.3.rel1-mingw-w64-x86_64-arm-none-eabi.zip>

将包内容解压至 `firmware/toolchain/`，使 `firmware/toolchain/bin/arm-none-eabi-gcc.exe` 存在。
本次下载的 ZIP SHA-256：`864c0c8815857d68a1bbba2e5e2782255bb922845c71c97636004a3d74f60986`。
该目录、虚拟环境、临时目录及所有生成的固件均已忽略；没有安装系统软件。

```powershell
firmware/.venv/Scripts/python -B firmware/make_patch.py
firmware/.venv/Scripts/python -B -m pytest -c firmware/pytest.ini firmware/tests -q
firmware/.venv/Scripts/python -B tools/flash.py --image firmware/build/neos75_rt_dev.bin --dry-run
firmware/.venv/Scripts/python -B tools/flash.py --restore --dry-run
```

原厂固件备份所在的文件夹：环境变量 `NEOS75_BACKUP`，没设则是 `~/Tools/aula_neos75_backup`
（`tools/flash.py` 和 `tools/dfu_restore.py` 也可用 `--backup <文件夹>` 指定）。
换一把键盘要用它自己的备份：`hwtest` 刷前预检会把键盘上的各区和备份逐字节比对。
生成器自动识别并校验三种受支持的原厂固件（均严格校验完整 SHA-256 与全部钩子原字节）：
- 出厂版 `V1.0.3 Sep  6 2026 23:18:16`（完整 App 区 SHA-256 `66679ff2...`，代码区 `0x4AB00`）
- Aula Hub 云端版 `V1.0.3 Sep  6 2026 20:47:09`（完整 App 区 SHA-256 `74f2fa47...`，也接受未填充的云端原文件 `0deb0afc...`，代码区 `0x4AB00`）
- 2026-11 内测版 `V1.0.3 Nov 11 2026 00:21:02`（完整 App 区 SHA-256 `04f51db0...`，兼容工具箱 `dfu-util` 剥离 16 B 后缀的 `c9ee32bb...` 及原始文件 `8c35d5d7...`，代码区 `0x68800`）

普通用户可直接运行一键脚本 `powershell -ExecutionPolicy Bypass -File tools/patch_screen.ps1`（恢复原厂加 `--restore`；离线干跑加 `--dry-run`）。`build/neos75_rt_{dev,release}.json` 记录所有钩子、目标地址表和符号；
`.diff.tsv` 是相对备份的逐字节差异（含 app 偏移和绝对 VA），`.sha256` 是镜像摘要。
输出保留原底包的 DFU 后缀状态。新增代码从 9 月版的 `0x4AB00` 或 11 月版的 `0x68800` 开始，不重定位原代码。
输出在新增代码末尾截断；备份剩余的 FF 尾区未包含在 bin 中，也不在此 bin 的擦写范围内。
`firmware/write_build_tables.py` 可根据最终 build 元数据刷新报告中的钩子、符号与 Runtime 字段表。

Unicorn 执行最终 ELF 对应的 Thumb 机器码。纯逻辑完整模拟；GUI、JPEG 硬件启动和 USB 发送用
显式桩替代，不能据此声称硬件显示已成功。Windows 版 Unicorn 在保留模拟 RAM 时使用已处理的
原生异常；pytest 的 faulthandler 插件会把这些异常打印为 fatal，因此配置禁用了这个插件。
Unicorn 的执行异常、指令预算、状态、字节和栈平衡断言仍全部生效。

测试几乎全是 CPU 密集的 Unicorn 模拟，所以 `pytest.ini` 用 pytest-xdist（在 `requirements.txt` 里）
以 `-n auto --dist worksteal` 把测试分到所有核心；上面那条命令就是并行的。
在 i9-13900HX 上，单进程约 820 s，并行约 140 s。剩下的时间主要花在最长的几个旋钮测试上
（单独跑每个约 50 s，全核满载时约 90 s）。调试单个测试时加 `-n 0` 可在一个进程里跑。

`tools/flash.py` 的非 dry-run 路径要求设备已经处于 DFU，且只打开 `5542:1000` 的接口 0。
它不会调用 HID 进入 DFU。导出不会退出 DFU；写入只有完整回读比较成功才发退出命令。
本阶段只运行以上 dry-run 命令和假后端测试。
