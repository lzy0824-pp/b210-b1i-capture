"""Windows field console for the B1I fixed-point and walking re-test."""
import csv
from datetime import datetime
import hashlib
import json
import msvcrt
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time
from rx_tools import devices, check, read, save

BASE=Path(__file__).resolve().parent
PACK=BASE.parent
FS=8_000_000
DEFAULT=Path.home()/'TunnelData_1214'
TASK={'1':('CHECK',120),'2':('FIXED',480),'3':('WALK',900)}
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
    for label in expected:
        print(label,'已记' if label in labels else '缺少，请在备注中写明')
    if [label for label in labels if label in expected]!=expected:
        print('里程事件或阶段次序未完全匹配，核对重复、漏记并填写事件补充。')
    print('人工逐项核对“截图索引.csv”、模拟器配置、参考位置和实际事件。程序不评定截图内容或位置真值。')
    return quality

def watch(proc,folder,mode):
    def copy_console():
        with (folder/'console.log').open('w',encoding='utf-8') as log:
            for line in proc.stdout:
                print(line,end='',flush=True)
                log.write(line)
                log.flush()
    thread=threading.Thread(target=copy_console)
    thread.start()
    try:
        with (folder/'按键事件.csv').open('x',encoding='utf-8-sig',newline='') as f:
            w=csv.writer(f)
            w.writerow(['采集电脑本地时间含时区','电脑单调时钟ns','类型','事件'])
            event(w,f,'程序','采集程序启动')
            print('看到 valid 增长后按实际发生时刻标记；只按一个数字，不按回车。',KEYS[mode],flush=True)
            while proc.poll() is None:
                if msvcrt.kbhit():
                    k=msvcrt.getwch()
                    if k in KEYS[mode]:event(w,f,'人工',KEYS[mode][k])
                time.sleep(.025)
            event(w,f,'程序','采集程序退出')
    finally:
        if proc.poll() is None:proc.terminate()
        proc.wait()
        thread.join()
    return proc.returncode

def record(choice):
    uhd,serials=devices()
    serial=serials[0] if len(serials)==1 else ask('输入本轮 B210 序列号 '+str(serials))
    if serial not in serials:raise ValueError('序列号未匹配')
    mode,default_sec=TASK[choice]
    root=Path(ask('数据保存目录，请选本地 SSD',str(DEFAULT)).strip('"')).expanduser().resolve()
    root.mkdir(parents=True,exist_ok=True)
    seconds=int(ask('连续录制秒数，须能覆盖全部动作和前后静止时间',str(default_sec)))
    if seconds<5:raise ValueError('时长至少 5 秒')
    reserve=FS*4*(seconds+3+2*(seconds//10+1))+1_000_000_000
    if shutil.disk_usage(root).free<reserve:raise ValueError(f'空间不足，本轮需预留 {reserve/1e9:.1f} GB')
    if mode=='WALK':
        print('从洞外约 100 m 开阔起点开始，同一份 IQ 连续走过洞口、折返、出洞、回到起点。')
    if mode=='CHECK':
        print('在洞外约 100 m 开阔点静止录 60–120 秒。冷启动诊断可另开一轮延长。')
    operator=ask('记录人'); point=ask('起点或固定点编号'); chain=ask('实际接收链路和天线高度')
    reference=None
    source=ask('实际信号来源（天然星、模拟器、混合或未知）','未知')
    if mode=='CHECK' and source=='天然星':
        lat=ask('独立实测 WGS84 天线点纬度（度），无参考直接回车')
        if lat:
            from site_pvt import coordinates
            lat,lon,h=coordinates(lat,ask('独立 WGS84 经度（度）'),ask('同基准椭球高 m；无可靠椭球高直接回车'))
            evidence=ask('独立参考来源或文件编号')
            if not evidence:raise ValueError('请填写参考来源，或下次留空纬度以仅记录定位数值。')
            reference=dict(lat=lat,lon=lon,h=h,source=evidence)
    state=ask('开始时物理支路状态；全程固定双开试录请填 双开，不能确认填 未知','未知')
    if not all([operator,point,chain]):raise ValueError('记录人、点位和链路须填写；不清楚可写未知。')
    name=datetime.now().strftime('%Y%m%d_%H%M%S_%f')+'_'+mode
    folder=root/name
    print(f'输出目录 {folder}\n时长 {seconds}s，原始 IQ 约 {seconds*.032:.2f} GB。')
    if ask('准备好后输入 GO').upper()!='GO':return
    folder.mkdir()
    for template in (PACK/'现场表单').glob('*.csv'):shutil.copy2(template,folder/template.name)
    for d in ['截图','模拟器导出','独立位置参考']:(folder/d).mkdir()
    meta=dict(id=name,mode=mode,band='B1I',serial=serial,operator=operator,point=point,chain=chain,
              package_version='1214-B1I-live',capture_source_sha256=sha(BASE/'capture_acceptance.py'),
              signal_source=source,outdoor_reference=reference,
              start_state=state,seconds=seconds,gain_db=60,digital_if_hz=1500000,host_start=now())
    save(folder/'field.json',meta)
    cmd=[sys.executable,'-X','utf8','-B','-u',str(BASE/'capture_acceptance.py'),'--uhd-bin',str(uhd),
         '--output',str(folder/'rx'),'--frequency','1559598000','--rate',str(FS),'--bandwidth','8000000',
         '--gain','60','--seconds',str(seconds),'--subdevice','A:A','--antenna','RX2','--wire-format','sc16',
         '--full-file','raw.sc16','--serial',serial]
    print(subprocess.list2cmdline(cmd),flush=True)
    save(folder/'command.json',cmd)
    live_results=[]
    with subprocess.Popen(cmd,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,
                          text=True,encoding='utf-8',errors='replace') as proc:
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
            if worker:worker.join()
    meta.update(host_end=now(),exit_code=code)
    save(folder/'field.json',meta)
    audit(folder)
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
    while True:
        print('\n隧道 B1I 现场定位｜0 设备自检  1 洞外约100米定点定位（默认120秒）  2 定点开关  3 室外起步连续往返\n'
              '4 全程定位回放  5 封存一轮  6 校验副本  7 离场检查  8 重做写盘/捕获/双径检查  Q 退出')
        choice=input('输入序号 > ').strip().upper()
        try:
            if choice=='Q':return
            if choice=='0':print('识别结果',devices()[1])
            elif choice in TASK:record(choice)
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
