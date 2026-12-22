"""Offline field-console regression. Never opens a USRP or a real recording."""
import argparse
import csv
from contextlib import ExitStack
import hashlib
from pathlib import Path
import shutil
import sys
import tempfile
import time
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent
TRI = ROOT/'tri-band'
B1I = ROOT/'程序'
sys.path[:0] = [str(TRI), str(B1I)]
import field
import selftest
import recorder_ui as ui
import capture_acceptance as capture


def simulate_child():
    # Same child entry point and stop pipe as the operator, with an in-memory radio.
    del sys.argv[1]
    class Radio(selftest.SimulatedRadio):
        def __init__(self, unused):
            def arg(name):
                return sys.argv[sys.argv.index('--'+name)+1]
            args = argparse.Namespace(**{k:int(arg(k)) for k in ('seconds','frequency','bandwidth','gain','rate')})
            super().__init__(args, realtime=True)
            self.folder = Path(arg('output'))
        def call(self, name, types, *a):
            super().call(name, types, *a)
            # Fake device time starts at zero. UHD schedules reception at the next whole second.
            if name == 'rx_streamer_issue_stream_cmd' and a[1]._obj.mode == 97:
                self.start += self.device_start
            if name == 'rx_streamer_issue_stream_cmd' and a[1]._obj.mode == 111:
                (self.folder/'sim.sha256').write_text(self.digest.hexdigest(),encoding='ascii')
    with patch.object(capture,'Uhd',Radio):
        sys.exit(capture.main())


def check_controls(root):
    with patch('builtins.input', side_effect=['', 'A', 'A -> B', 'Q', '定点']):
        assert ui.ask_route(True) == dict(route='A -> B', route_start='A', route_end='B')
        assert ui.ask_route(True) is None
        assert ui.ask_route()['route_end'] == '定点'
    old = dict(rate=8_000_000, bandwidth=7_000_000)
    assert field.recording_band('B1C',old)==field.LEGACY_B1C
    assert field.recording_band('B1C',dict(old, recording_mode='manual'))==field.BANDS['B1C']
    print('PASS route retry, cancel, fixed point and legacy B1C metadata')
    for cause, seconds, gap in [('controller_closed',0,0), ('low_disk',0,0),
                                ('manual',5,0), ('manual',0,65536)]:
        folder = root/('stop_'+cause+str(seconds))
        rx = folder/'rx'
        rx.mkdir(parents=True)
        fs = field.BANDS['B1I'][1]
        args = argparse.Namespace(output=rx,serial='SIM',subdevice='A:A',antenna='RX2',
                                  frequency=1559598000,rate=fs,bandwidth=fs,gain=60,seconds=seconds,
                                  wire_format='sc16',peak=None,buffer_full=False,full_file='raw.sc16')
        radio = selftest.SimulatedRadio(args,gap=gap,realtime=False)
        report = {}
        with ExitStack() as stack:
            if cause=='low_disk':
                stack.enter_context(patch.object(capture.shutil,'disk_usage',
                                                 return_value=argparse.Namespace(free=100)))
            def stop():
                return cause if radio.sample>=196608 else None
            capture.collect(args,radio,stack,report,lambda *a,**kw: None,stop)
        assert report['stop_reason']==cause
        assert report['window_complete'] == bool(gap)
        assert (rx/'raw.sc16').stat().st_size==4*report['valid_samples']
        if gap:
            assert report['missing_samples']==gap and report['events']=={'sample_gap':1}
        report['status']='complete' if report['window_complete'] else 'incomplete'
        field.save(rx/'summary.json',report)
        (rx/'events.jsonl').touch()
        field.save(folder/'field.json',dict(band='B1I',gain_db=60,seconds=seconds or report['actual_seconds'],
                                          recording_mode=report['recording_mode']))
        assert field.check(folder)['result']=='RETAKE'
        print('PASS',cause,'timed_s',seconds,'gap',gap,'=> RETAKE')


def run_console(root, seconds, band):
    import field1211
    module = field1211 if band == 'WALK' else field
    preset = 'B1I' if band=='WALK' else band
    freq, fs, bw, _ = field.BANDS[preset]
    if band == 'B1C':
        assert (freq, fs, bw) == (1575420000, 25000000, 23000000)
    assert shutil.disk_usage(root).free > (seconds+12)*fs*4 + 2_000_000_000
    start = ui.start
    def child(cmd):
        assert cmd[cmd.index('--seconds')+1] == '0'
        i = next(i for i,v in enumerate(cmd) if v.endswith('capture_acceptance.py'))
        return start(cmd[:i]+[str(ROOT/'test_manual.py'),'--simulated-child']+cmd[i+1:])

    route = '洞外100米 到 洞内250米'
    prompts = [route] if band=='WALK' else ['MOVE',band,route]
    def answer(prompt):
        val = prompts.pop(0)
        print(prompt, val, flush=True)
        return val

    deadline = time.monotonic()+seconds+30
    commands = [(0.2,'1'),(.35,'2'),(.5,'3'),(.65,'4'),(.8,'5')] if band=='WALK' else []
    commands.append((seconds,'s'))
    raw = None
    def key():
        nonlocal raw
        if time.monotonic()>deadline:
            raise TimeoutError('simulated recorder stalled')
        if raw is None:
            raw = next(root.glob('*/rx/raw.sc16'),None)
        if raw and commands and raw.stat().st_size >= commands[0][0]*fs*4:
            _,k = commands.pop(0)
            print('SIM key',k,'at',round(raw.stat().st_size/(fs*4),3),'s',flush=True)
            return k
        return ''

    with patch.object(module,'devices',return_value=(ROOT,['SIM'])), patch.object(ui,'start',child), \
         patch.object(ui,'keyboard',key), patch('builtins.input',side_effect=answer):
        if band=='WALK':
            import site_pvt
            with patch.object(site_pvt,'survey',return_value={}):
                module.record('3', root)
        else:
            assert module.record(root) is True
            module.audit(root)
    assert not commands and not prompts
    rx = raw.parent
    m = field.read(rx.parent/'field.json')
    summary = field.read(rx/'summary.json')
    assert m['route_start']=='洞外100米' and m['route_end']=='洞内250米'
    assert not {'operator','witness','effective','evidence','source_config','held'}.intersection(m)
    assert m['stop_reason']=='manual' and m['seconds'] >= seconds
    assert summary['window_complete'] and summary['status']=='complete'
    assert (summary['actual_freq'],summary['actual_rate'],summary['actual_bandwidth']) == (freq,fs,bw)
    assert summary['write_queue_peak_blocks'] <= 512
    n = summary['expected_samples']
    assert n == summary['valid_samples'] == summary['observed_samples'] == raw.stat().st_size//4
    assert field.read(rx.parent/'quality.json')['result']=='PASS'
    assert field.digest(raw) == (rx/'sim.sha256').read_text('ascii')
    with raw.open('rb') as f:
        for name, pos in [('start',0), ('middle',(n-fs)//2), ('end',n-fs)]:
            f.seek(4*pos)
            assert hashlib.sha256(f.read(4*fs)).hexdigest()==field.digest(rx/(name+'.sc16'))
    if band=='WALK':
        with (rx.parent/'事件与IQ对齐.csv').open(encoding='utf-8-sig') as f:
            events = [r for r in csv.DictReader(f) if r['事件'] in field1211.KEYS['WALK'].values()]
        assert len(events)==5 and all(r['覆盖状态']=='有样本' for r in events)
        print('5 event times inside IQ:', [r['估计设备相对秒'] for r in events])
    print('PASS',band,'duration',m['seconds'],'s | raw and start/middle/end SHA256 match | route OK')


if __name__=='__main__':
    if '--simulated-child' in sys.argv:
        simulate_child()
    parser = argparse.ArgumentParser()
    parser.add_argument('--seconds',type=int,default=2)
    parser.add_argument('--case',choices=['WALK',*field.BANDS],default='WALK')
    args = parser.parse_args()
    if args.seconds<1:
        parser.error('choose at least 1 s')
    for name in ('capture_acceptance.py','recorder_ui.py'):
        assert (TRI/name).read_bytes()==(B1I/name).read_bytes()
    with tempfile.TemporaryDirectory(dir=ROOT) as tmp:
        check_controls(Path(tmp)/'controls')
        run_console(Path(tmp),args.seconds,args.case)
