"""Offline replay for B1I SC16 recordings made with the field kit."""
import argparse
import csv
from datetime import datetime
import json
from pathlib import Path
from statistics import median

import numpy as np
import wide_check as scan
from field_channel import B1IChannel
from rx_tools import check, read, save

FS = 8_000_000
WINDOW = 320 * 8000
FIXED_LABELS = ['仅左已生效', '双开第一次已生效', '仅右已生效', '双开第二次已生效']


def stages(folder, meta, end):
    mode = meta['mode']
    if mode == 'FIXED':
        marks = folder/'事件与IQ对齐.csv'
        if marks.is_file():
            with marks.open(encoding='utf-8-sig') as f:
                events = [r for r in csv.DictReader(f) if r['事件'] in FIXED_LABELS]
            if ([r['事件'] for r in events] == FIXED_LABELS and
                    all(r['覆盖状态']=='有样本' for r in events)):
                points = [float(r['估计设备相对秒']) for r in events]
                if 0 <= points[0] and points[-1]<end and all(a<b for a,b in zip(points,points[1:])):
                    return list(zip(FIXED_LABELS,points,points[1:]+[end],[False,True,False,True]))
        return [('定点时标待核',0,end,False)]
    both = (mode=='CHECK' and meta.get('start_state','').strip().upper() in ('双开','BOTH','AB双开')) or (
        mode=='MAIN' and meta.get('state')=='BOTH')
    return [('定点双开（人工记录）' if both else '本轮抽检',0,end,both)]


def scan_window(signal):
    x = scan.baseband(signal[:112],1_500_000)
    captures, pairs = [], []
    for prn, (_, phase, fd) in enumerate(scan.blind(x),1):
        hits,_,_ = scan.evaluate_raw(x,prn,phase,fd)
        if hits < 3:
            continue
        captures.append(prn)
        channel = B1IChannel(prn,int(fd),1_500_000)
        for i,block in enumerate(signal[120:].reshape(-1,80000)):
            peaks,_,status,_ = channel.update(block)
            pair = channel.confirmed_pair(peaks,status)
            if pair:
                pairs.append(dict(prn=prn,offset_ms=120+10*i,doppler_hz=int(fd),
                                  separation_us=float(pair[4]),late_early_db=float(pair[7])))
    return captures,pairs


def run(folder, output=None, navigation=False, live_result=None):
    folder = Path(folder).resolve()
    out = output or folder/('自动回放_'+datetime.now().strftime('%Y%m%d_%H%M%S_%f'))
    out.mkdir(parents=True,exist_ok=False)
    result = dict(status='运行中',windows=[],prns=[],dual='未检查')
    if live_result is not None:
        result['navigation']=live_result
    dest = out/'现场判定.json'
    try:
        meta = read(folder/'field.json')
        quality = check(folder)
        result['write'] = quality
        summary = read(folder/'rx/summary.json')
        file_ok=quality['bytes']==summary['valid_samples']*4
        result['file_bytes_match']=file_ok
        print('写盘',quality['result'],'| 实收样本文件字节', '齐全' if file_ok else '不符',
              '| 有效样本完整率',round(quality['completeness_pct'],7),
              '% | 缺样',quality['missing'],'|',quality['bytes'],'字节',flush=True)
        if quality['result']=='RETAKE':
            raise ValueError('写盘未通过：'+'；'.join(quality['faults']))
        if (meta['band']!='B1I' or meta.get('digital_if_hz')!=1500000 or
                summary.get('iq_format')!='little-endian int16 I,Q'):
            raise ValueError('需要本包的 B1I、+1.5 MHz 中频、小端 SC16 I/Q')
        end = summary['expected_samples']
        gaps = []
        for line in (folder/'rx/events.jsonl').read_text('utf-8-sig').splitlines():
            if not line.strip():continue
            e=json.loads(line)
            if e['event']=='sample_gap':
                a,n=e['window_sample'],e['missing_samples']
                if n<=0 or a<0 or a+n>end or (gaps and a<sum(gaps[-1])):
                    raise ValueError('缺口时间轴异常')
                gaps.append((a,n))
        if sum(n for _,n in gaps)!=end-summary['valid_samples']:
            raise ValueError('缺口合计与实收样本数不符')
        periods = stages(folder,meta,end/FS)
        with (folder/'rx/raw.sc16').open('rb') as raw:
            for label,lo,hi,both in periods:
                # Stay within the marked state. Move to a clean interval if the desired window crosses a gap.
                left,right = round(lo*FS),round(hi*FS)
                cursor=left
                spans=[]
                for a,n in gaps+[(right,0)]:
                    if a+n<=left:continue
                    stop=min(a,right)
                    if stop-cursor>=WINDOW:spans.append((cursor,stop-WINDOW))
                    cursor=max(cursor,a+n)
                    if a>=right:break
                if not spans:
                    result['windows'].append(dict(stage=label,both=both,skipped=True))
                    print(label,'无连续 320 ms 可检窗口',flush=True)
                    continue
                targets=(lo+min(2,(hi-lo)/4),(lo+hi)/2,hi-min(2,(hi-lo)/4)-WINDOW/FS)
                starts=set()
                for sec in targets:
                    desired=round(sec*FS)
                    starts.add(min((max(a,min(b,desired)) for a,b in spans),key=lambda t:abs(t-desired)))
                for start in sorted(starts):
                    index=start-sum(n for a,n in gaps if a+n<=start)
                    raw.seek(index*4)
                    data=np.fromfile(raw,'<i2',count=WINDOW*2)
                    if len(data)!=WINDOW*2:raise EOFError('IQ 短读')
                    print(f'{label} {start/FS:.3f}s｜正在搜索 C01–C63',flush=True)
                    prns,pairs=scan_window(data.astype('f').view('F').reshape(320,8000))
                    print('  复验通过',prns or '无','｜同星双径星窗',len(pairs),flush=True)
                    result['windows'].append(dict(stage=label,both=both,device_s=start/FS,
                                                  file_sample=index,prns=prns,pairs=pairs))
        windows=[v for v in result['windows'] if 'prns' in v]
        both_windows=[v for v in windows if v['both']]
        pairs=[p for v in both_windows for p in v['pairs']]
        result['prns']=sorted({p for v in windows for p in v['prns']})
        result['dual']=('检出' if pairs else '已检双开片段未检出') if both_windows else '未取得可核实的定点双开窗口'
        if pairs:
            result['dual_prns']=sorted({p['prn'] for p in pairs})
            result['median_separation_us']=median(p['separation_us'] for p in pairs)
        result['status']='已完成抽检' if windows else '无可检窗口'
        print('B1I 捕获卫星',result['prns'] or '未检出','｜定点双开双径',result['dual'],
              '｜双径 PRN',result.get('dual_prns',[]),'｜时延差中位数 µs',result.get('median_separation_us','—'),flush=True)
        if not result['prns']:
            print('现场提示：抽检未捕获 B1I。先核对模拟器 B1I 发射、支路状态和 RX2 接线，再试录。',flush=True)
        elif both_windows and not pairs:
            print('现场提示：已捕获 B1I，本次双开抽检未分离双径。请核对两路时延、功率和开关回读。',flush=True)
        save(dest,result)
        if navigation:
            from preview import replay
            print('继续全程导航回放并保存逐秒经纬高。',flush=True)
            result['navigation']=replay(folder,out/'导航回放')
    except Exception as exc:
        result['status']='检查未完整结束'
        result['error']=str(exc)
        raise
    finally:
        save(dest,result)
        print('判定文件',dest,flush=True)
    return result


if __name__=='__main__':
    p=argparse.ArgumentParser()
    p.add_argument('folder',type=Path)
    p.add_argument('--output',type=Path)
    p.add_argument('--nav',action='store_true')
    a=p.parse_args()
    run(a.folder,a.output,a.nav)
