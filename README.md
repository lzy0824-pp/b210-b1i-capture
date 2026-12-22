# USRP B210 北斗单天线采集

**默认不限时。选好任务和频点后，只填一行路线，回车开始。走完往返后按 S 停止并保存，无需回车。** 旧版本请重新下载并完整解压到新目录，旧录音单独保留。

| 想录什么 | 启动脚本 | 菜单操作 |
|---|---|---|
| B1I 连续往返，带进洞、折返等按键标记和可选定位 | [根目录 START.cmd](START.cmd) | 输入 `3` |
| B1I、B1C 或 B2a 单频连续往返 | [tri-band/START.cmd](tri-band/START.cmd) | 输入 `3` 录制，`5` 移动往返，再选 `2` B1I、`3` B1C 或 `4` B2a |
| 三频依次轮采 | [tri-band/START.cmd](tri-band/START.cmd) | 在频点菜单选 `1` ALL。每频单独录，按 S 停当前频点，确认保存后输入 GO 再开始下一频，直接回车结束整轮 |

## 现场操作

1. 天线接 RF A 的 RX2，B210 用 USB 3 连接电脑，使用空间充足的本地 SSD。B1I 版选 `0`、三频版选 `2` 检测设备。
2. 按上表选择录制任务。路线一行示例为 `洞外100米 到 洞内250米`，也支持 `A -> B`。往返采样可用折返点作为去程终点。只录定点时可填同一个点名。输入 Q 可取消。
3. 路线回车后自动开始，看到 valid 增长再出发。往返中途无需操作。B1I 版的任务 3 还可按 1 出发、2 进洞、3 折返、4 出洞、5 返回、6 经过米标。这些数字只做标记，不停止录制。
4. 回到起点时，保持采集窗口在前台，切到英文输入法，按一次 **S**。等待“录制文件已保存”和写盘结果，不要直接关闭窗口或拔线。按键后的实际结束时间以最后接收的样本为准。
5. 每段生成独立目录。保留整份录音，包括 `rx/raw.sc16`、`rx/summary.json`、`rx/events.jsonl`、`rx/time_anchor.json`、`quality.json` 和 `field.json`。后者自动记录路线、起点、终点、频点、采样时间与停止原因。新录音不再要求人员、开关证据和生效时间等信息。

B1I 版默认保存到当前用户的 `TunnelData_1214`，三频版默认保存到 `tri-band/DATA`。可在 PowerShell 中指定硬盘目录。需要定时录制时可额外指定正整数 `--seconds`，不指定或填 0 即手动停录。定时任务提前停止会标为未完成。

```powershell
.\START.cmd --data "E:\TunnelData"
.\tri-band\START.cmd menu --data "E:\TunnelData"
.\tri-band\START.cmd menu --data "E:\TunnelData" --seconds 10
```

| 频点 | 调谐 MHz | 数字中频 MHz | 采样 MS/s | 带宽 MHz | SC16 写入 MB/s | 每分钟原始 IQ |
|---|---:|---:|---:|---:|---:|---:|
| B1I | 1559.598 | +1.5 | 8 | 8 | 32 | 1.92 GB |
| B1C | 1575.420 | 0 | 25 | 23 | 100 | 6 GB |
| B2a | 1176.450 | 0 | 25 | 23 | 100 | 6 GB |

默认增益为 60 dB。手动模式在剩余空间不足以安全收尾、连续 6 秒没有新样本或控制管道断开时保护停录并标为未完成。写盘积压、设备或磁盘错误也要保留已写数据并检查日志。写盘 PASS 仅表示通过初检，不能证明已捕获卫星、定位有效或实际支路状态正确。

## 安装和其他功能

64 位 Windows 上安装 UHD x64、匹配镜像和 B210 USB 驱动。默认使用 `C:\Program Files\UHD\bin`，自定义安装时先将 `UHD_BIN` 指向包含 uhd.dll 和 uhd_find_devices.exe 的目录。

- 三频版可在 64 位 Python 3.8 及以上单独运行，使用标准库。三频现场包附带的 Python 放在 `tri-band/runtime` 时会优先使用，GitHub 源码包不含运行时。可选 PRN 抽检需要 PocketSDR。定点任务 MAIN 可选 LEFT、RIGHT、BOTH 或 UNKNOWN，菜单选择只作分类。详见[三频手册](tri-band/01_现场操作手册.txt)。
- B1I 版推荐 Python 3.12 x64。可将旧现场包的 `程序/runtime` 整个复制到相同位置，或在仓库根目录用以下命令安装依赖。现场定位与导航回放还需原包匹配的 `pocket_trk.exe` 和 DLL 放到 `程序/receiver/`，缺少它们仍可录制 IQ。菜单 1 为洞外静止试录，2 为定点开关对照，3 为连续往返，4 为导航回放，5 和 6 为封存与校验，7 为离场检查，8 为捕获与双径抽检。没有确认的开关记录时不自动推定为双开。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\START.cmd
```

## 无设备回归测试

在仓库根目录运行。测试在本机临时目录生成合成 IQ，结束后自动清理。125 秒 B1C 测试约需 12.5 GB 原始数据空间，另留切片及余量。测试模拟设备和按键，不代表真实 USB、射频或定位验收。

```powershell
python -X utf8 -B -u test_manual.py --case B1C --seconds 125
python -X utf8 -B -u test_manual.py --case WALK --seconds 3
python -X utf8 -B -u tri-band\selftest.py --data . --seconds 10
```
