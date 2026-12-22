"""Windows B210 receive-only field recorder. Python 3.8+, standard library."""
import argparse
import recorder_ui as ui
from array import array
import csv
from datetime import datetime
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

BASE = Path(__file__).resolve().parent
# (receiver center, sample rate, analog bandwidth, signal center minus RX center), Hz
BANDS = {"B1I": (1559598000, 8000000, 8000000, 1500000),
         "B1C": (1575420000, 25000000, 23000000, 0),
         "B2a": (1176450000, 25000000, 23000000, 0)}
# Only for replaying recordings made with the previous 8 MS/s preset.
LEGACY_B1C = (1575420000, 8000000, 7000000, 0)


def recording_band(band, summary):
    if (band == "B1C" and summary.get("rate") == LEGACY_B1C[1]
            and summary.get("bandwidth") == LEGACY_B1C[2]
            and "recording_mode" not in summary):
        return LEGACY_B1C
    return BANDS[band]


STATES = {"LEFT": "左开右关", "RIGHT": "左关右开", "BOTH": "左右同开",
          "OFF": "两侧均关", "UNKNOWN": "状态不明", "CHANGE": "过程有切换"}
MODES = {"MAIN": "九组正式定点录音", "TEST": "设备测试", "BG": "背景",
         "LNA": "低噪放附加对照", "MOVE": "移动往返录音", "LONG": "独立稳定性长测"}
MANIFEST = "SHA256.json"

def stamp():
    return datetime.now().astimezone().isoformat(timespec="seconds")

def save(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

def read(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))

def choose(label, options):
    print(label)
    keys = list(options)
    for idx, key in enumerate(keys, 1): print(f"  {idx}. {key}  {options[key]}")
    value = input("输入序号或代号 > ").strip()
    if value in keys: return value
    if value.isdigit() and 1 <= int(value) <= len(keys): return keys[int(value)-1]
    raise ValueError("选项无效，请重选。")

def uhd_bin():
    root = Path(os.environ.get("UHD_BIN", r"C:\Program Files\UHD\bin"))
    if not (root / "uhd.dll").is_file():
        raise ValueError("未找到 uhd.dll。安装 64 位 UHD，或用 UHD_BIN 指向其 bin 目录。")
    return root.resolve()

def devices():
    root = uhd_bin()
    proc = subprocess.run([str(root / "uhd_find_devices.exe"), "--args", "type=b200"],
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=45)
    output = proc.stdout.decode(errors="replace")
    print(output)
    serials = []
    for block in re.split(r"Device Address:", output, flags=re.I):
        match = re.search(r"^\s*serial:\s*([\w-]+)", block, re.M | re.I)
        if match and re.search(r"^\s*product:\s*B210\s*$", block, re.M | re.I):
            serials.append(match.group(1))
    if proc.returncode or not serials:
        raise ValueError("未发现标明 product: B210 的设备。查看上方 UHD 原始输出。")
    return root, serials

def ensure_data(root):
    root.mkdir(parents=True, exist_ok=True)

def plan():
    print("正式矩阵：同一固定点位和接收链，每频可分别录 LEFT / RIGHT / BOTH。默认不限时，按 S 停止。")
    for band, (freq, rate, bw, offset) in BANDS.items():
        print(f"{band:3s} RX={freq} Hz  IF={offset:+d} Hz  Fs={rate}  BW={bw} Hz  "
              f"{rate*60*4/1e9:.2f} GB/分钟")


def check(folder):
    s = read(folder / "rx" / "summary.json")
    meta = read(folder / "field.json")
    iq = folder / "rx" / "raw.sc16"
    size = iq.stat().st_size if iq.is_file() else 0
    valid = s.get("valid_samples", 0)
    expected = s.get("expected_samples", 0)
    pct = 100 * valid / expected if expected else 0.0
    faults, warnings = [], []
    if not (s.get("status") == "complete" and s.get("window_complete")): faults.append("采集窗口未完成")
    if not (size == valid * 4 and 0 < valid <= expected): faults.append("IQ 字节数或样本计数异常")
    if pct < 99: faults.append("完整率低于 99%")
    if not (folder / "rx" / "events.jsonl").is_file(): faults.append("缺事件日志")
    if s.get("events", {}).get("lo_unlocked"): faults.append("本振曾失锁")
    freq, rate, bw, _ = recording_band(meta["band"], s)
    for name, ref, tolerance in (("freq",freq,2), ("rate",rate,1), ("bandwidth",bw,1000), ("gain",meta["gain_db"],0.6)):
        if abs(s.get("actual_"+name, -1e10) - ref) > tolerance: faults.append(name + " 实参与预设不一致")
    ui.check_window(meta, s, rate, faults)
    if s.get("events"): warnings.append("有接收事件，回放时对照 events.jsonl")
    clip = count = 0
    energy = 0
    silent = False
    if size >= 4:
        with iq.open("rb") as f:
            for pos in (0, size//2, max(0,size-65536)):
                f.seek(pos//4*4)
                data = array("h")
                block = f.read(65536)
                data.frombytes(block[:len(block)//4*4])
                if sys.byteorder != "little": data.byteswap()
                if len(data) and len(set(data[::2])) == len(set(data[1::2])) == 1: silent = True
                count += len(data)
                energy += sum(x*x for x in data)
                clip += sum(abs(x) >= 0.99*32768 for x in data)
    if silent: faults.append("抽检发现恒值数据")
    if clip: warnings.append("抽检出现近满幅分量，请检查增益并复录对照")
    rms = round(10*math.log10(energy/count/(32768**2)),2) if energy and count else None
    return dict(result="RETAKE" if faults else ("REVIEW" if clip else "PASS"), completeness_pct=pct,
                bytes=size, missing=s.get("missing_samples"), events=s.get("events", {}),
                sampled_iq_components=count, near_full_scale=clip, rms_dbfs=rms,
                faults=faults, warnings=warnings)

def run_one(root, meta, uhd, serial):
    freq, rate, bw, offset = BANDS[meta["band"]]
    seconds = meta["seconds"]
    needed = ui.disk_reserve(rate, seconds)
    if shutil.disk_usage(root).free < needed: raise ValueError(f"该盘空间不足，本段预留 {needed/1e9:.1f} GB。")
    name = datetime.now().strftime("%Y%m%d_%H%M%S_%f") + "_" + "_".join(meta[k] for k in ("mode","state","band"))
    folder = root / name
    folder.mkdir()
    meta = dict(meta, id=name, serial=serial, host_start=stamp(), digital_if_hz=offset,
                center_hz=freq, sample_rate_sps=rate, bandwidth_hz=bw,
                recording_mode="timed" if seconds else "manual", requested_seconds=seconds or None)
    save(folder / "field.json", meta)
    cmd = [sys.executable, "-X", "utf8", "-B", "-u", str(BASE/"capture_acceptance.py"), "--control-stdin", "--serial", serial,
           "--uhd-bin", str(uhd), "--output", str(folder/"rx"), "--frequency", str(freq),
           "--rate", str(rate), "--bandwidth", str(bw), "--gain", str(meta["gain_db"]),
           "--seconds", str(seconds), "--subdevice", "A:A", "--antenna", "RX2",
           "--wire-format", "sc16", "--full-file", "raw.sc16"]
    print("样本编号",name, "\n命令", subprocess.list2cmdline(cmd), flush=True)
    save(folder / "command.json", cmd)
    with ui.start(cmd) as proc:
        code = ui.monitor(proc, folder)
    meta["host_end"] = stamp()
    ui.finish_meta(folder, meta, code)
    save(folder / "field.json", meta)
    quality = check(folder) if (folder/"rx"/"summary.json").is_file() else {"result":"RETAKE", "faults":["缺摘要"]}
    save(folder / "quality.json",quality)
    print("写盘检查",json.dumps(quality,ensure_ascii=False), flush=True)
    if code or quality["result"] != "PASS":
        print("请保留本段并查看原因。后续频点暂停，可从菜单重录指定频点。")
        return False
    return True


def record(root, seconds=0):
    uhd, serials = devices()
    serial = serials[0] if len(serials)==1 else choose("选择 B210", dict.fromkeys(serials,""))
    ensure_data(root)
    mode = choose("任务", MODES)
    state = "UNKNOWN"
    if mode == "MAIN":
        state = choose("定点工况", {k:STATES[k] for k in ("LEFT","RIGHT","BOTH","UNKNOWN")})
    selection = choose("选择本轮频点", {"ALL":"依次 B1I、B1C、B2a，按 S 停当前频点", **dict.fromkeys(BANDS,"单录")})
    bands = list(BANDS) if selection == "ALL" else [selection]
    print("保存目录", root, "|", ui.duration_label(seconds), "| 增益 60 dB")
    for band in bands:
        _, rate, bw, _ = BANDS[band]
        print(band, f'{rate/1e6:g} MS/s | 带宽 {bw/1e6:g} MHz | {rate*4*60/1e9:.2f} GB/分钟')
    route = ui.ask_route(moving=(mode == "MOVE"))
    if not route: return
    meta = dict(mode=mode, state=state, seconds=seconds, gain_db=60, **route)
    for index, band in enumerate(bands):
        if index and input(f"上一段已保存。输入 GO 再录 {band}，直接回车结束本轮 > ").strip().upper() != "GO":
            break
        if not run_one(root, dict(meta, band=band), uhd, serial): return False
    return True


def audit(root):
    print("PASS 只表示写盘初检通过，分组以所选定点工况为准。")
    groups = {}
    rows = []
    for f in sorted(root.glob("*/field.json")):
        row = {"目录":f.parent.name, "结果":"待复核"}
        rows.append(row)
        try:
            m = read(f)
            route = m.get("route", m.get("point", ""))
            row.update(路线=route, 起点=m.get("route_start",""), 终点=m.get("route_end",""),
                       任务=m["mode"], 频点=m["band"], 工况=m["state"],
                       增益_dB=m["gain_db"], 设备=m["serial"], 实录秒=m.get("actual_seconds",m["seconds"]),
                       停止原因=m.get("stop_reason",""), 采集电脑开始=m["host_start"],
                       采集电脑结束=m.get("host_end",""), IQ=f.parent.name+"/rx/raw.sc16")
            q = check(f.parent)
            row.update(结果=q["result"], 完整率_pct=q["completeness_pct"], 字节=q["bytes"],
                       缺样=q["missing"], 近满幅分量=q["near_full_scale"], 事件=json.dumps(q["events"]))
            print(f.parent.name, q["result"], f'{q["completeness_pct"]:.6f}%', route)
            if m["mode"] == "MAIN":
                group = groups.setdefault((route,m.get("chain","未记录"),m["gain_db"],m["serial"]),set())
                if q["result"]=="PASS" and ("held" not in m or m["held"]=="YES") and m["state"] in ("LEFT","RIGHT","BOTH"):
                    group.add((m["band"],m["state"]))
        except (OSError,ValueError,KeyError) as exc: print(f.parent.name,"待复核",exc)
    if not groups: print("当前目录尚无可统计的正式组。")
    for key, items in groups.items():
        missing = [f"{b}/{s}" for b in BANDS for s in ("LEFT","RIGHT","BOTH") if (b,s) not in items]
        print(key, f"写盘通过 {len(items)}/9，仅按所选工况统计。",
              "缺项", ", ".join(missing) or "无")
    if rows:
        out = root / "采集索引.csv"
        fields = list(dict.fromkeys(k for row in rows for k in row))
        with out.open("w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.DictWriter(handle, fields)
            writer.writeheader()
            writer.writerows(rows)
        print("已更新",out)

def digest(path):
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda:stream.read(4*1024*1024), b""): h.update(block)
    return h.hexdigest()

def manifest(root, verify):
    if not root.is_dir(): raise ValueError("找不到数据文件夹。")
    path = root / MANIFEST
    files = {f.relative_to(root).as_posix():f for f in root.rglob("*") if f.is_file() and f != path}
    if not files: raise ValueError("数据目录为空。")
    if verify:
        expected = read(path)
        bad = sorted(set(expected)^set(files))
        for name in sorted(set(expected)&set(files)):
            print("比对", name, flush=True)
            if digest(files[name]) != expected[name]: bad.append(name)
        if bad: raise ValueError("文件缺失、新增或内容不同：" + ", ".join(bad))
    else:
        hashes = {}
        for name,p in sorted(files.items()):
            print("计算", name, flush=True)
            hashes[name] = digest(p)
        save(path, hashes)
    print("SHA256 核验一致" if verify else "原盘校验清单已生成",len(files),"个文件")

def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("action",choices=("menu","plan","preflight","record","audit","seal","verify","selftest"),nargs="?",default="menu")
    p.add_argument("--data",type=Path,default=BASE/"DATA")
    p.add_argument("--seconds", type=int, default=0, help="默认手动停止。正整数指定每频录制秒数")
    args = p.parse_args()
    if args.seconds < 0: p.error("--seconds 必须为非负整数")
    root = args.data.resolve()
    if args.action == "selftest":
        root.mkdir(parents=True, exist_ok=True)
        return subprocess.call([sys.executable, "-B", "-u", str(BASE/"selftest.py"), "--data", str(root)])
    while True:
        action = args.action
        try:
            if action == "menu":
                print("\n数据位置", root, "|", ui.duration_label(args.seconds))
                action = choose("现场采集菜单",{"plan":"查看矩阵与容量","preflight":"检测 B210",
                    "record":"开始一组接收","audit":"清点记录","seal":"生成原盘哈希",
                    "verify":"核对副本哈希","exit":"退出"})
            if action=="exit": return 0
            if action=="plan": plan()
            if action=="preflight": print("已识别",devices()[1])
            if action=="record" and record(root, args.seconds) is False and args.action!="menu": return 1
            if action=="audit": audit(root)
            if action in ("seal","verify"): manifest(root,action=="verify")
        except (OSError,ValueError,KeyError,subprocess.SubprocessError) as exc:
            print("未完成：",exc,flush=True)
            if args.action!="menu": return 1
        if args.action!="menu": return 0

if __name__=="__main__":
    sys.exit(main())
