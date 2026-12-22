# USRP B210 北斗单天线信号采集

| 采集任务 | 启动入口 | 说明 |
|---|---|---|
| B1I 洞外试录和隧道连续往返 | [根目录 START.cmd](START.cmd) | 可记录过洞口、折返等事件，配合 PocketSDR 定位 |
| B1I、B1C、B2a 单录或轮采 | [tri-band 目录](tri-band/) 下的 `START.cmd` | 含 B2a 独立写盘队列、九组定点工况和可选 PRN 抽检 |

## 三频采集版

在 64 位 Windows 安装 64 位 Python 3.8 或更高版本。实采还需 UHD、匹配的镜像及 B210 USB 驱动，天线接 RF A 的 RX2。三频采集主程序只用 Python 标准库，可选的 PRN 抽检需另装 PocketSDR。

完整解压后打开 `tri-band` 中的 `START.cmd`，选 `preflight` 检查设备，再选 `record → TEST`，按实际状态填写，选择频点并输入 `GO`。选择 `ALL` 后按 B1I、B1C、B2a 顺序分段录制，每段需确认，三个频点的录制时间不同。正式定点任务选 `MAIN`，在 LEFT、RIGHT、BOTH 三种状态下分别执行一轮。

| 频点 | 调谐频率 MHz | 数字中频 MHz | 采样率 MS/s | SC16 写入速率 MB/s |
|---|---:|---:|---:|---:|
| B1I | 1559.598 | +1.5 | 8 | 32 |
| B1C | 1575.420 | 0 | 8 | 32 |
| B2a | 1176.450 | 0 | 25 | 100 |

从仓库根目录运行以下 PowerShell 命令可查看计划，并在指定磁盘上做 10 秒合成写盘检查。请把示例目录改成目标盘上已有的可写目录。检查不连接设备，不能替代实机验收。

```powershell
.\tri-band\START.cmd plan
python -X utf8 -B -u .\tri-band\selftest.py --data . --seconds 10
```

默认输出到 `tri-band/DATA`。请在数据目录中填写表单，保留仓库中的空白模板。详见[快速说明](tri-band/00_先读我.txt)和[现场操作手册](tri-band/01_现场操作手册.txt)。

## B1I 动态采集与现场定位版

Windows 现场采集程序，基于 12 月 14 日版本。通过 UHD 接收数字中频 IQ，支持洞外试录、定点开关对照、连续进出隧道、事件对时、写盘检查和副本校验。仅接收。

### 在 Windows 上运行

1. 克隆或完整解压仓库。使用 64 位 Windows、Python 3.12 x64、UHD x64、匹配镜像和 B210 USB 驱动。天线接 RF A 的 RX2，电脑使用 USB 3。
2. 在仓库根目录打开 PowerShell，执行下列命令。已有现场包时也可将原包的 `程序/runtime` 整个复制到同一位置，跳过环境安装。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\START.cmd
```

默认使用 `C:\Program Files\UHD\bin`，自定义安装时先设置 `$env:UHD_BIN` 指向包含 uhd.dll 和 uhd_find_devices.exe 的目录。启动器优先使用现场包的 Python，其次为 .venv，最后使用系统 Python。

**现场定位与导航回放需要 PocketSDR**。将原现场包中匹配的 `pocket_trk.exe` 和所需 DLL 复制到 `程序/receiver/`。仓库保留配置及第三方许可，未包含可执行文件。缺少这些文件时，导航子进程会报错，仍可录制 IQ。菜单 8 默认执行写盘与相关峰检查，不调用导航程序。

### 采集

|菜单|用途|默认时长|
|---|---|---|
|0|检查 UHD 是否发现 B210|—|
|1|洞外静止试录|120 秒|
|2|定点开关对照|480 秒|
|3|室外起步、进洞、折返、出洞及返回，全程同一份录音|900 秒|
|4 / 8|导航回放 / 写盘、捕获和双径抽检|—|
|5 / 6 / 7|封存 / 校验副本 / 离场检查|—|

先选 0 核对序列号，再选 1 试录。按提示填写本地 SSD 目录、时长、记录人、点号、链路及信号来源。没有独立坐标参考时直接回车。输入 `GO` 才开始采集。看到 valid 增长后按实际事件使用数字键，无需回车。菜单 3 按 1 出发、2 进洞、3 折返、4 出洞、5 返回起点、6 补充米标。请将实填表单和实测数据保存在仓库以外，保留仓库中的空表。

采集中心频率 1559.598 MHz，数字中频 +1.5 MHz，8 MS/s，带宽 8 MHz，增益 60 dB，SC16 交织复数。每秒约 32 MB，900 秒约 28.8 GB，另留切片和日志空间。每轮保留完整输出目录，重点检查 `rx/raw.sc16`、`rx/summary.json`、`rx/events.jsonl`、`rx/time_anchor.json` 和 `field.json`。写盘检查通过只代表数据符合采集检查条件，卫星捕获、定位和轨迹精度应分别验证。

### 本地自检

```powershell
.\.venv\Scripts\python.exe -X utf8 -B 程序\selftest.py
```

用合成样本检查数据质量判定及 B1I 码表，无需连接 B210。实机采样、导航解算和现场测量需要另外验证。仓库不含历史录音、轨迹、现场记录、通用 Python 运行时或后续的离线接收算法实验。
