"""Optional PocketSDR spot check of a short recorded IQ excerpt."""
import argparse
from pathlib import Path
import re
import shutil
import subprocess
import sys
from field import BANDS, read, recording_band

def main():
    p = argparse.ArgumentParser(description="对已知 PRN 的三个短窗做捕获抽查，请填写源侧确认的实际 PRN。")
    p.add_argument("iq", type=Path, help="一秒中段 rx/middle.sc16")
    p.add_argument("band", choices=BANDS)
    p.add_argument("prns", help="逗号分隔的北斗 PRN 数字，例如 7,24")
    p.add_argument("--exe", default=shutil.which("pocket_acq") or "pocket_acq.exe")
    p.add_argument("--log", type=Path)
    args = p.parse_args()
    iq = args.iq.resolve()
    exe = shutil.which(args.exe) or args.exe
    if not Path(exe).is_file(): p.error("需要可运行且支持 CS16 的 pocket_acq.exe，用 --exe 指定位置。")
    exe = str(Path(exe).resolve())
    if not re.fullmatch(r"[0-9]{1,2}(,[0-9]{1,2})*",args.prns) or not all(1<=int(n)<=63 for n in args.prns.split(",")):
        p.error("PRN 应为 1–63 之间的整数，可用英文逗号分隔。")
    summary = iq.parent / "summary.json"
    metadata = read(summary) if summary.is_file() else {}
    freq, rate, bw, offset = recording_band(args.band, metadata)
    if (abs(metadata.get('actual_rate',rate)-rate)>1 or abs(metadata.get('actual_freq',freq)-freq)>2):
        p.error("该切片的频率或采样率与所选频点不符。请保留同一轮录音的 summary.json。")
    print(f"抽检 {args.band} | {rate/1e6:g} MS/s | 带宽预设 {bw/1e6:g} MHz")
    if not iq.is_file() or iq.stat().st_size < rate*4*0.9: p.error("需要至少 0.9 秒的此频点 SC16 数据。")
    sig = {"B1I":"B1I", "B1C":"B1CP", "B2a":"B2AP"}[args.band]
    lines = []
    for ms in (100,400,700):
        cmd = [exe,"-sig",sig,"-prn",args.prns,"-fmt","CS16","-f",str(rate/1e6),
               "-fi",str(offset/1e6),"-toff",str(ms),"-tint","20","-d","0,10000",iq.name]
        print(subprocess.list2cmdline(cmd),flush=True)
        r = subprocess.run(cmd,cwd=iq.parent,stdout=subprocess.PIPE,stderr=subprocess.STDOUT)
        output = re.sub(r"\x1b\[[0-9;]*m","",r.stdout.decode(errors="replace"))
        lines.extend([f"{iq}  offset={ms}ms", subprocess.list2cmdline(cmd),output])
        print(output,flush=True)
        if r.returncode or "C/N0=" not in output: print("未得到正常捕获输出"); break
    if args.log:
        with args.log.open("x",encoding="utf-8") as handle: handle.write("\n".join(lines))
    if r.returncode or "C/N0=" not in output: return 1
    print("捕获值是候选；请对照目标 PRN、同点背景与跟踪结果，单个峰不能证明源数。")
    return 0

if __name__=="__main__":
    sys.exit(main())
