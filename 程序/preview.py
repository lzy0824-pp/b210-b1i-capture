"""Replay helpers for the B1I field kit."""
import csv
from datetime import datetime
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
from rx_tools import read,save

TOOLS=Path(__file__).resolve().parent/'receiver'
FS=8_000_000
BLOCK=4*1024*1024

def prepare(rx,dst,limit):
    summary=read(rx/'summary.json')
    valid=summary['valid_samples']
    total=summary['expected_samples']
    raw=rx/'raw.sc16'
    if (not summary.get('window_complete') or raw.stat().st_size!=valid*4
        or summary['iq_format']!='little-endian int16 I,Q'
        or abs(summary['actual_rate']-FS)>1 or abs(summary['actual_freq']-1559598000)>2):
        raise ValueError('本次导航快检需要完整结束的本包 B1I 格式录音。')
    events=[json.loads(line) for line in (rx/'events.jsonl').read_text('utf-8-sig').splitlines() if line.strip()]
    gaps=[(r['window_sample'],r['missing_samples']) for r in events if r['event']=='sample_gap']
    prev=0
    for pos,n in gaps:
        if pos<prev or n<=0 or pos+n>total:raise ValueError('采样缺口索引异常。')
        prev=pos+n
    if sum(n for _,n in gaps)!=total-valid:raise ValueError('缺口合计与有效样本数不一致。')
    end=min(total,limit*FS)
    if shutil.disk_usage(dst.parent).free<end*4+100_000_000:raise ValueError('导航快检临时空间不足。')
    zeros=bytes(BLOCK)
    now=0
    with raw.open('rb') as source,dst.open('xb') as target:
        for pos,n in [*gaps,(end,0)]:
            if now>=end:break
            remaining=(min(pos,end)-now)*4
            while remaining>0:
                buf=source.read(min(remaining,BLOCK))
                if not buf:raise EOFError('IQ 提前结束')
                target.write(buf)
                remaining-=len(buf)
            remaining=max(0,min(n,end-pos))*4
            while remaining>0:
                size=min(remaining,BLOCK)
                target.write(zeros[:size]); remaining-=size
            now=min(pos+n,end)
    if dst.stat().st_size!=end*4:raise ValueError('回放样本数不符。')
    return end/FS

def replay(folder,output=None):
    from site_pvt import survey
    return survey(folder, output)
