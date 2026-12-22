"""Windows field console for the B1I fixed-point and walking re-test."""
import csv
from datetime import datetime
import hashlib
import json
import argparse
import recorder_ui as ui
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time
from rx_tools import devices, check, read, save

BASE=Path(__file__).resolve().parent
FS=8_000_000
DEFAULT=Path.home()/'TunnelData_1214'
TASK={'1':'CHECK','2':'FIXED','3':'WALK'}
KEYS={'CHECK':{'1':'静止就绪','2':'接收状态已核实'},
      'FIXED':{'1':'仅左已生效','2':'双开第一次已生效','3':'仅右已生效','4':'双开第二次已生效'},
      'WALK':{'1':'洞外出发','2':'进洞过洞口','3':'实际折返','4':'出洞过洞口','5':'返回起点','6':'经过附加米标'}}

def now():
    return datetime.now().astimezone().isoformat(timespec='milliseconds')

def ask(prompt, default=''):
    value=input(f'{prompt} [{default}] > ').strip()
    return value or default

def event(writer, f, kind, label):
    tick=time.perf_counter_ns()
    stamp=now()
    writer.writerow([stamp,tick,kind,label])
    f.flush()
    print(f'已记 {stamp} {label}',flush=True)

def sha(file):
    with file.open('rb') as stream:
        return hashlib.file_digest(stream,'sha256').hexdigest()

def manifest(folder,verify):
    file=folder/'校验清单.json'
    files=sorted(p for p in folder.rglob('*') if p.is_file() and p!=file)
    if not files or not (folder/'field.json').is_file():raise ValueError('请选择单次录音目录。')
    found={}
    for p in files:
        print('SHA-256',p.relative_to(folder),p.stat().st_size,'字节',flush=True)
        found[p.relative_to(folder).as_posix()]=sha(p)
    if verify:
        if read(file)!=found:raise ValueError('副本文件、数量或哈希与原盘清单不一致。')
        print('副本逐文件校验一致。')
    else:
        tmp=file.with_suffix('.tmp')
        save(tmp,found)
        tmp.replace(file)
        print('已封存。现在复制整轮文件夹，再到副本选“6”。')

def audit(folder):
    meta=read(folder/'field.json')
    quality=check(folder)
    save(folder/'quality.json',quality)
    print('IQ 写盘检查',quality,flush=True)
    with (folder/'按键事件.csv').open(encoding='utf-8-sig') as f:
        events=list(csv.DictReader(f))
    labels=[r['事件'] for r in events]
    if (folder/'rx/time_anchor.json').is_file():
        anchor=read(folder/'rx/time_anchor.json')
        summary=read(folder/'rx/summary.json')
        gaps=[(r['window_sample'],r['missing_samples']) for r in
              map(json.loads,(folder/'rx/events.jsonl').read_text('utf-8-sig').splitlines())
              if r['event']=='sample_gap']
        with (folder/'事件与IQ对齐.csv').open('w',encoding='utf-8-sig',newline='') as f:
            w=csv.writer(f)
            w.writerow(['事件','主机时间','估计设备相对秒','估计文件复样本索引','覆盖状态'])
            for r in events:
                sec=(int(r['电脑单调时钟ns'])-anchor['pc_tick_zero_ns'])/1e9
                pos=round(sec*summary['actual_rate'])
                in_gap=any(a<=pos<a+n for a,n in gaps)
                idx=pos-sum(n for a,n in gaps if a+n<=pos)
                state=('缺口内' if in_gap else '有样本') if 0<=pos<summary['observed_samples'] else '窗口外'
                w.writerow([r['事件'],r['采集电脑本地时间含时区'],round(sec,6),idx if state=='有样本' else '',state])
                if r['类型']=='人工' and state!='有样本':print('注意：',r['事件'],state)
    else:
        print('缺少设备对时锚点，无法将事件自动对齐 IQ。')
    expected=[v for k,v in KEYS[meta['mode']].items() if k!='6']
    marked=[label for label in labels if label in expected]
    if marked and marked!=expected:
        print('部分可选标记未记录或顺序不同。已保留实际按键记录。')
    print('路线',meta.get('route',meta.get('point','未知')))
    return quality

def watch(proc,folder,mode):
    with (folder/'按键事件.csv').open('x',encoding='utf-8-sig',newline='') as f:
        w=csv.writer(f)
        w.writerow(['采集电脑本地时间含时区','电脑单调时钟ns','类型','事件'])
        event(w,f,'程序','采集程序启动')
        print('看到 valid 增长后可按数字标记事件，也可直接录完整趟。',KEYS[mode],flush=True)

        def mark(key):
            if key == 'S':
                event(w,f,'控制','手动停止')
            elif key in KEYS[mode]:
                event(w,f,'人工',KEYS[mode][key])

        result=ui.monitor(proc,folder,mark)
        event(w,f,'程序','采集程序退出')
        return result


def record(choice,root=DEFAULT,seconds=0):
    uhd,serials=devices()
    serial=serials[0] if len(serials)==1 else ask('输入本轮 B210 序列号 '+str(serials))
    if serial not in serials:raise ValueError('序列号未匹配')
    mode=TASK[choice]
    root=root.expanduser().resolve()
    root.mkdir(parents=True,exist_ok=True)
    if seconds<0:raise ValueError('时长不能为负数')
    reserve=ui.disk_reserve(FS,seconds)
    if shutil.disk_usage(root).free<reserve:raise ValueError(f'空间不足，本轮需预留 {reserve/1e9:.1f} GB')
    print(f'{mode} | B1I | {ui.duration_label(seconds)} | 约 1.92 GB/分钟 | 保存到 {root}')
    route=ui.ask_route(moving=(mode=='WALK'))
    if not route:return
    name=datetime.now().strftime('%Y%m%d_%H%M%S_%f')+'_'+mode
    folder=root/name
    print('输出目录',folder)
    folder.mkdir()
    meta=dict(id=name,mode=mode,band='B1I',serial=serial,**route,
              package_version='B1I-manual-stop',capture_source_sha256=sha(BASE/'capture_acceptance.py'),
              recording_mode='timed' if seconds else 'manual',requested_seconds=seconds or None,
              seconds=seconds,gain_db=60,digital_if_hz=1500000,host_start=now())
    save(folder/'field.json',meta)
    cmd=[sys.executable,'-X','utf8','-B','-u',str(BASE/'capture_acceptance.py'),'--uhd-bin',str(uhd),
         '--output',str(folder/'rx'),'--frequency','1559598000','--rate',str(FS),'--bandwidth','8000000',
         '--gain','60','--seconds',str(seconds),'--subdevice','A:A','--antenna','RX2','--wire-format','sc16',
         '--full-file','raw.sc16','--serial',serial,'--control-stdin']
    print(subprocess.list2cmdline(cmd),flush=True)
    save(folder/'command.json',cmd)
    live_results=[]
    with ui.start(cmd) as proc:
        def locate():
            try:
                from site_pvt import survey
                live_results.append(survey(folder,capture=proc))
            except Exception as exc:
                print('现场定位未完整结束：',exc,'。录音继续，结束后可选 4 全程重算。',flush=True)
        worker=None
        if mode in ('CHECK','WALK'):
            worker=threading.Thread(target=locate)
            worker.start()
        try:
            code=watch(proc,folder,mode)
        finally:
            if worker:
                if worker.is_alive():print('接收已结束，正在等待定位预览收尾，请勿关窗。',flush=True)
                worker.join()
    meta['host_end']=now()
    ui.finish_meta(folder,meta,code)
    save(folder/'field.json',meta)
    if (folder/'rx/summary.json').is_file():audit(folder)
    if code:raise RuntimeError('采集未完整结束，请保留本轮。')
    auto_after_capture(folder, live_results[0] if live_results else None)

def auto_after_capture(folder, live_result=None):
    mode=read(folder/'field.json')['mode']
    if mode in ('CHECK','FIXED'):
        from field_replay import run
        run(folder,navigation=(mode=='CHECK' and live_result is None),live_result=live_result)

def location():
    p=Path(ask('输入或拖入一轮录音的文件夹（内有 field.json）').strip('"')).resolve()
    if not (p/'field.json').is_file():raise ValueError('目录没有 field.json')
    return p

def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--data',type=Path,default=DEFAULT)
    parser.add_argument('--seconds',type=int,default=0,help='默认不限时，正整数为可选定时录制')
    args=parser.parse_args()
    if args.seconds<0:parser.error('--seconds 必须为非负整数')
    print('录制方式',ui.duration_label(args.seconds),'保存目录',args.data)
    while True:
        print('\n隧道 B1I 现场定位｜0 设备自检  1 洞外定点定位  2 定点开关  3 室外起步连续往返\n'
              '4 全程定位回放  5 封存一轮  6 校验副本  7 离场检查  8 重做写盘/捕获/双径检查  Q 退出')
        choice=input('输入序号 > ').strip().upper()
        try:
            if choice=='Q':return
            if choice=='0':print('识别结果',devices()[1])
            elif choice in TASK:record(choice,args.data,args.seconds)
            elif choice=='4':
                from preview import replay
                replay(location())
            elif choice in ('5','6'):manifest(location(),choice=='6')
            elif choice=='7':audit(location())
            elif choice=='8':
                from field_replay import run
                run(location())
            else:print('请输入菜单中的序号。')
        except (OSError,ValueError,KeyError,RuntimeError,subprocess.SubprocessError) as exc:
            print('本项未完成：',exc,flush=True)

if __name__=='__main__':
    os.environ['OPENBLAS_NUM_THREADS']='1'
    main()
