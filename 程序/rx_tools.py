"""Windows B210 receive-only field recorder. Python 3.8+, standard library."""
import argparse
from recorder_ui import check_window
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
         "B2a": (1176450000, 25000000, 23000000, 0)}
def stamp():
    return datetime.now().astimezone().isoformat(timespec="seconds")

def save(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

def read(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))

def ask(label, default=None):
    answer = input(label + (f" [{default}]" if default is not None else "") + " > ").strip()
    if answer: return answer
    if default is not None: return str(default)
    raise ValueError("此项必填，未知可填“未知”。")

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
    (root / "evidence").mkdir(exist_ok=True)
    for src in BASE.glob("*.csv"):
        if not (root / src.name).exists(): shutil.copyfile(src, root / src.name)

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
    freq, rate, bw, _ = BANDS[meta["band"]]
    for name, ref, tolerance in (("freq",freq,2), ("rate",rate,1), ("bandwidth",bw,1000), ("gain",meta["gain_db"],0.6)):
        if abs(s.get("actual_"+name, -1e10) - ref) > tolerance: faults.append(name + " 实参与预设不一致")
    check_window(meta, s, rate, faults)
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

