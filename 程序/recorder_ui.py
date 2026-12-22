"""Shared Windows console controls, shipped in both standalone field kits."""
import json
import re
import subprocess
import threading
import time

from capture_acceptance import disk_reserve


def ask_route(moving=False):
    while True:
        hint = '请填写去程起点和终点' if moving else '定点可只填点名'
        line = input(f'路线（如 洞外100米 到 洞内250米，{hint}，Q 取消）\n'
                     '填好回车开始录制，录制中按 S 停止并保存 > ').strip()
        if line.upper() == 'Q':
            return None
        if not line:
            print('请填写路线。')
            continue
        parts = re.split(r'\s*(?:-+>|→|到|至|,|，|—|=>|～|~|\s+-\s+)\s*', line, maxsplit=1)
        if len(parts) == 1:
            parts = line.split(maxsplit=1)
        if not all(parts) or (moving and len(parts) < 2):
            print('起点和终点不能为空。')
            continue
        return dict(route=line, route_start=parts[0], route_end=parts[-1])


def duration_label(seconds):
    return f'定时 {seconds} 秒' if seconds else '不限时，按 S 停止并保存（无需回车）'


def start(cmd):
    return subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True, encoding='utf-8',
                            errors='replace', creationflags=subprocess.CREATE_NEW_PROCESS_GROUP)


def keyboard():
    import msvcrt
    if msvcrt.kbhit():
        key = msvcrt.getwch()
        if key in ('\x00', '\xe0'):
            msvcrt.getwch()
        else:
            return key
    return ''


def monitor(proc, folder, mark=None):
    # Drain the subprocess even if the log cannot be written.
    def copy_console():
        log = None
        try:
            try:
                log = (folder/'console.log').open('x', encoding='utf-8')
            except OSError as exc:
                print('无法创建控制台日志', exc, flush=True)
            for line in proc.stdout:
                print(line, end='', flush=True)
                if log:
                    try:
                        log.write(line)
                        log.flush()
                    except OSError as exc:
                        print('无法写入控制台日志', exc, flush=True)
                        log = None
        finally:
            if log:
                log.close()

    reader = threading.Thread(target=copy_console)
    reader.start()
    stopping = False
    print('录制窗口请保持打开。按 S 一次即可停止，等待保存完成。', flush=True)
    try:
        while proc.poll() is None:
            try:
                key = keyboard()
                if not key:
                    time.sleep(.025)
                    continue
            except KeyboardInterrupt:
                key = 's'
            if stopping:
                continue
            if key.lower() == 's':
                stopping = True
                try:
                    proc.stdin.write('S')
                    proc.stdin.flush()
                except BrokenPipeError:
                    pass
                print('已请求停止，正在保存最后一段 IQ，请勿关窗。', flush=True)
                if mark:
                    mark('S')
            elif mark:
                mark(key)
    finally:
        # EOF without S tells the subprocess to finalize as incomplete.
        try:
            proc.stdin.close()
        except BrokenPipeError:
            pass
        proc.wait()
        reader.join()
    return proc.returncode


def finish_meta(folder, meta, code):
    meta['exit_code'] = code
    path = folder/'rx'/'summary.json'
    if not path.is_file():
        print('缺少写盘摘要，请保留本轮检查。', flush=True)
        return
    summary = json.loads(path.read_text(encoding='utf-8-sig'))
    reason = summary.get('stop_reason', 'error')
    duration = summary.get('actual_seconds', 0)
    meta.update(actual_seconds=duration, stop_reason=reason)
    if meta.get('recording_mode') == 'manual':
        meta['seconds'] = duration
    reasons = {'manual': '手动停止', 'timer': '定时结束', 'low_disk': '磁盘空间不足，保护停录',
               'no_samples': '设备连续 6 秒无新样本', 'timeout': '采集超时',
               'controller_closed': '控制窗口断开'}
    print(f"{reasons.get(reason, '录制异常')}，实际 {duration:.3f} 秒，"
          f"IQ {summary.get('valid_samples',0)*4/1e9:.3f} GB。", flush=True)
    print('录制未完整结束，保留文件并检查。' if code else '录制文件已保存，开始检查。', folder, flush=True)


def check_window(meta, summary, nominal_rate, faults):
    expected = summary.get('expected_samples', 0)
    if meta.get('recording_mode') == 'manual':
        if (summary.get('recording_mode') != 'manual' or summary.get('stop_reason') != 'manual'
                or expected != summary.get('observed_samples')
                or expected != round(summary.get('actual_rate', 0) * meta['seconds'])
                or summary.get('missing_samples') != expected - summary.get('valid_samples', 0)):
            faults.append('手动停止状态、实际时长或样本计数不一致')
    elif expected != round(nominal_rate * meta['seconds']):
        faults.append('样本窗口长度与任务不符')
