"""现场 B1I 单点定位。只读已经落盘的 SC16，不占用 B210。"""
import argparse
import csv
import ctypes as ct
from ctypes import wintypes as wt
from contextlib import contextmanager
from datetime import datetime
import json
import math
import msvcrt
import os
from pathlib import Path
import shutil
import subprocess
import threading
import time
import uuid
from rx_tools import read, save

TOOLS = Path(__file__).resolve().parent / 'receiver'
FS = 8_000_000
CHUNK = 1_000_000
ZERO = bytes(CHUNK)


def coordinates(lat, lon, height):
    lat, lon = float(lat), float(lon)
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        raise ValueError('经纬度超出范围')
    h = None if height in (None, '') else float(height)
    if h is not None and not math.isfinite(h):
        raise ValueError('高程须为有限数值')
    return lat, lon, h


def errors(lat, lon, h, ref):
    if not ref:
        return None, None
    a, b = map(math.radians, (lat, ref['lat']))
    v = math.sin((b-a)/2)**2 + math.cos(a)*math.cos(b)*math.sin(math.radians(lon-ref['lon'])/2)**2
    horizontal = 12_742_017.6 * math.asin(math.sqrt(min(1, max(0, v))))
    vertical = None if ref['h'] is None else h-ref['h']
    return horizontal, vertical


def complete_lines(f):
    while True:
        start = f.tell()
        line = f.readline()
        if not line.endswith(b'\n'):
            f.seek(start)
            return
        yield line.decode('utf-8-sig', errors='replace').rstrip()


class PositionLog:
    def __init__(self, output, dest, reference):
        self.path = output / 'tracking.log'
        self.dest = dest
        self.writer = csv.writer(dest)
        self.writer.writerow('设备秒 GPST 纬度deg 经度deg 椭球高m 解状态 参与星数 水平误差m近似 椭球高差m'.split())
        self.reference = reference
        self.offset = 0
        self.last_time = self.fixes = self.nav = self.obs = 0
        self.last_fix = None
        self.by_second = {}
        self.channels = {}
        self.horizontal = []
        self.vertical = []

    def poll(self):
        if not self.path.is_file():
            return
        with self.path.open('rb') as f:
            f.seek(self.offset)
            for line in complete_lines(f):
                row = line.split(',')
                if len(row) < 2:
                    continue
                if row[0] == '$TIME':
                    self.last_time = max(self.last_time, float(row[1]))
                elif row[0] == '$CH' and len(row) > 8:
                    self.channels[row[4]] = max(self.channels.get(row[4], 0), float(row[7]))
                elif row[0] == '$NAV':
                    self.nav += 1
                elif row[0] == '$OBS':
                    self.obs += 1
                elif row[0] == '$POS' and len(row) >= 13:
                    t, q, ns = float(row[1]), int(row[11]), int(row[12])
                    if q != 5 or ns < 4:
                        continue
                    lat, lon, h = coordinates(*row[8:11])
                    if h is None or not math.isfinite(t):
                        continue
                    horizontal, vertical = errors(lat, lon, h, self.reference)
                    gpst = (f'{int(row[2]):04}-{int(row[3]):02}-{int(row[4]):02} '
                            f'{int(row[5]):02}:{int(row[6]):02}:{float(row[7]):06.3f}')
                    self.writer.writerow([t,gpst,lat,lon,h,q,ns,
                                          '' if horizontal is None else round(horizontal,3),
                                          '' if vertical is None else round(vertical,3)])
                    self.dest.flush()
                    self.fixes += 1
                    self.last_fix = dict(device_s=t, lat=lat, lon=lon, ellipsoid_h_m=h, satellites=ns, gpst=gpst)
                    self.by_second[math.floor(t)] = self.last_fix
                    line = f'[有效定位] {t:.3f}s 纬度 {lat:.9f}° 经度 {lon:.9f}° 椭球高 {h:.3f} m  参与 {ns} 星'
                    if horizontal is not None:
                        self.horizontal.append(horizontal)
                        line += f'  水平误差约 {horizontal:.2f} m'
                    if vertical is not None:
                        self.vertical.append(abs(vertical))
                        line += f'  椭球高差 {vertical:+.2f} m'
                    print(line, flush=True)
            self.offset = f.tell()


def stats(values):
    if not values:
        return None
    s = sorted(values)
    return dict(n=len(s), p50_m=(s[(len(s)-1)//2]+s[len(s)//2])/2,
                p95_nearest_rank_m=s[math.ceil(.95*len(s))-1], max_m=s[-1])


@contextmanager
def outbound_pipe():
    k = ct.WinDLL('kernel32', use_last_error=True)
    k.CreateNamedPipeW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, wt.DWORD, wt.DWORD, wt.DWORD, wt.DWORD, wt.LPVOID]
    k.CreateNamedPipeW.restype = wt.HANDLE
    k.ConnectNamedPipe.argtypes = [wt.HANDLE, wt.LPVOID]
    k.SetNamedPipeHandleState.argtypes = [wt.HANDLE, ct.POINTER(wt.DWORD), wt.LPVOID, wt.LPVOID]
    k.CloseHandle.argtypes = [wt.HANDLE]
    name = r'\\.\pipe\B1I_' + uuid.uuid4().hex
    handle = k.CreateNamedPipeW(name, 2, 1, 1, CHUNK, 4096, 0, None)
    if handle == ct.c_void_p(-1).value:
        raise ct.WinError(ct.get_last_error())
    def connect(proc):
        nonlocal handle
        deadline = time.monotonic()+20
        while not k.ConnectNamedPipe(handle,None):
            err = ct.get_last_error()
            if err == 535:
                break
            if err != 536 or proc.poll() is not None or time.monotonic()>deadline:
                raise OSError(f'定位进程未连上本地 IQ 管道，Windows {err}')
            time.sleep(.03)
        if not k.SetNamedPipeHandleState(handle,ct.byref(wt.DWORD(0)),None,None):
            raise ct.WinError(ct.get_last_error())
        fd = msvcrt.open_osfhandle(handle, os.O_WRONLY | os.O_BINARY)
        handle = None
        return os.fdopen(fd, 'wb', buffering=CHUNK)
    try:
        yield name, connect
    finally:
        if handle is not None:
            k.CloseHandle(handle)


def feed(rx, sink, reader, capture, proc):
    received = filled = timeline = 0
    next_report = next_poll = 0
    with (rx/'raw.sc16').open('rb') as raw, (rx/'events.jsonl').open('rb') as events:
        for_live = capture is not None
        gaps = []
        while True:
            data = raw.read(CHUNK)
            if not data and for_live and capture.poll() is None:
                reader.poll()
                time.sleep(.12)
                continue
            if not data and for_live:
                data = raw.read(CHUNK)
            if len(data)%4:
                raise ValueError('原始数据未对齐复样本')
            # Gap notifications precede the corresponding disk writes at the producer.
            for line in complete_lines(events):
                e = json.loads(line)
                if e['event'] == 'sample_gap':
                    gaps.append((int(e['window_sample']),int(e['missing_samples'])))
            i = 0
            while gaps and gaps[0][0] <= timeline + (len(data)-i)//4:
                pos, size = gaps.pop(0)
                if pos < timeline or size <= 0:
                    raise ValueError('缺样时间轴倒退或缺样数异常')
                size_before = (pos-timeline)*4
                sink.write(data[i:i+size_before])
                i += size_before
                for j in range(0,size*4,CHUNK):
                    sink.write(ZERO[:min(CHUNK,size*4-j)])
                timeline = pos+size
                filled += size
            if not data:
                if gaps:
                    raise ValueError('缺口超出已有数据')
                break
            sink.write(data[i:])
            timeline += (len(data)-i)//4
            received += len(data)//4
            if proc.poll() is not None:
                raise RuntimeError('定位进程提前退出')
            if timeline >= next_poll:
                reader.poll()
                next_poll = timeline+FS//4
            if timeline >= next_report:
                recent = reader.last_fix and reader.last_time-reader.last_fix['device_s'] < 2.0
                print(f'[定位进度] 已送 {timeline/FS:.1f}s  接收机 {reader.last_time:.1f}s  '
                      f'累计导航消息 {reader.nav}  观测 {reader.obs}  有效定位 {reader.fixes}  '
                      f'最近两秒{"有解" if recent else "暂无有效解"}',flush=True)
                next_report = timeline+10*FS
    return received, filled


def survey(folder, output=None, capture=None):
    folder = Path(folder).resolve()
    meta = read(folder/'field.json')
    if meta.get('band') != 'B1I' or meta.get('digital_if_hz') != 1_500_000:
        raise ValueError('需要 B1I +1.5 MHz 数字中频录音')
    rx = folder/'rx'
    out = output or folder/('现场定位_'+datetime.now().strftime('%Y%m%d_%H%M%S_%f'))
    out.mkdir(parents=True)
    ref = meta.get('outdoor_reference') if meta.get('mode')=='CHECK' else None
    result = dict(status='运行中', output_directory=out.name, reference=ref, fix_epochs=0)
    try:
        while not (rx/'raw.sc16').is_file():
            if capture is None or capture.poll() is not None:
                raise ValueError('采集未生成 raw.sc16')
            time.sleep(.15)
        if capture is None:
            sm = read(rx/'summary.json')
            if (abs(sm['actual_rate']-FS)>1 or abs(sm['actual_freq']-1559598000)>2
                or sm['iq_format']!='little-endian int16 I,Q'):
                raise ValueError('原始录音参数与接收机设置不匹配')
        shutil.copyfile(TOOLS/'b210.conf', out/'b210.conf')
        with outbound_pipe() as (name, connect), (out/'console.log').open('wb') as console, (out/'经纬高.csv').open('x',encoding='utf-8-sig',newline='') as dest:
            reader = PositionLog(out,dest,ref)
            cmd = [str(TOOLS/'pocket_trk.exe'),'-sig','B1I','-prn','1-63','-fmt','CS16','-f','8',
                   '-fo','1559.598','-fd','10000','-ti','1','-tscale','1.25','-opt','b210.conf',
                   '-log','tracking.log','-rtcm','observations.rtcm3','-nmea','position.nmea',name]
            save(out/'command.json',cmd)
            print('启动 B1I 单点定位', subprocess.list2cmdline(cmd),flush=True)
            proc = subprocess.Popen(cmd,cwd=out,stdout=console,stderr=subprocess.STDOUT,
                                    creationflags=subprocess.BELOW_NORMAL_PRIORITY_CLASS)
            def timeout_guard():
                # Capture and its raw file remain independent if preview stalls.
                if capture is not None:
                    while capture.poll() is None and not done.wait(1):
                        pass
                if not done.wait(150 if capture else max(150, sm['expected_samples']/FS*3)):
                    proc.kill()
            done = threading.Event()
            threading.Thread(target=timeout_guard,daemon=True).start()
            try:
                with connect(proc) as sink:
                    received, filled = feed(rx,sink,reader,capture,proc)
                if proc.wait(timeout=45):
                    raise RuntimeError('定位子进程退出异常，见 console.log')
                reader.poll()
            finally:
                done.set()
                if proc.poll() is None:
                    proc.kill()
                proc.wait()
        s = read(rx/'summary.json')
        result.update(iq_samples=received, zero_filled_samples=filled,
                      last_time_record_s=reader.last_time,fix_epochs=reader.fixes,
                      last_position=reader.last_fix,max_logged_lock_seconds=reader.channels,
                      nav_rows=reader.nav,obs_rows=reader.obs,horizontal_error=stats(reader.horizontal),
                      absolute_height_error=stats(reader.vertical),preview_seconds=(received+filled)/FS)
        if (not s['window_complete'] or s['valid_samples']!=received or s['expected_samples']!=received+filled
                or reader.last_time < (received+filled)/FS-3 or abs(s['actual_rate']-FS)>1
                or abs(s['actual_freq']-1559598000)>2):
            raise ValueError('采样或定位回放覆盖不完整，保留本轮检查日志')
        nseconds = math.ceil(s['expected_samples']/FS)
        valid_seconds = 0
        with (out/'逐秒定位状态.csv').open('x', encoding='utf-8-sig', newline='') as sf:
            writer = csv.writer(sf)
            writer.writerow('设备秒区间起点 状态 区间内末次解设备秒 纬度deg 经度deg 椭球高m 参与星数'.split())
            for sec in range(nseconds):
                fix = reader.by_second.get(sec)
                if fix is None:
                    writer.writerow([sec,'无有效解','','','','',''])
                else:
                    valid_seconds += 1
                    writer.writerow([sec,'有解',fix['device_s'],fix['lat'],fix['lon'],fix['ellipsoid_h_m'],fix['satellites']])
        last = reader.last_fix
        result.update(status='已完成', valid_seconds=valid_seconds, total_seconds=nseconds,
                      valid_second_pct=100*valid_seconds/nseconds,
                      last_fix=[last[k] for k in ('device_s','lat','lon','satellites')] if last else None)
        print('定位完成。有效历元',reader.fixes,'末次',reader.last_fix or '无解',
              '水平误差统计',result['horizontal_error'] or '无配对独立参考',flush=True)
        return result
    except Exception as exc:
        result.update(status='未完成',error=str(exc))
        raise
    finally:
        save(out/'回放摘要.json',result)


if __name__=='__main__':
    p = argparse.ArgumentParser()
    p.add_argument('folder',type=Path)
    p.add_argument('--output',type=Path)
    args = p.parse_args()
    survey(args.folder,args.output)
