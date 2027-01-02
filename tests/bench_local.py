"""Offline, read-only benchmark of the crosstalk feed + TUI render path.

    python3 tests/bench_local.py                 # repo vs installed, real local logs
    python3 tests/bench_local.py --synthetic     # repeatable fixture in a temp dir (adds append test)
    python3 tests/bench_local.py --target repo --calls 30 --json

Never writes to real logs, never touches the network, never prints log content:
only timings, byte/stat counts, cache sizes and payload sizes.
Each target runs in its own subprocess so RSS and import state are clean.
"""
import argparse
import atexit
import builtins
import glob
import json
import os
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO_SRC = Path(__file__).resolve().parents[1] / 'src'
INSTALLED = sorted(glob.glob(str(Path.home() / '.local/share/uv/tools/crosstalk-agents/lib/python*/site-packages')))


# ---------- synthetic fixture ----------

def _iso(t):
    return time.strftime('%Y-%m-%dT%H:%M:%S.000Z', time.gmtime(t))


def build_fixture(root, codex_lines=20000, claude_files=40, claude_lines=1500):
    now = time.time()
    cx = root / 'codex/sessions/2026/12/15'
    cx.mkdir(parents=True)
    with open(cx / 'rollout-bench.jsonl', 'w') as f:
        for i in range(codex_lines):
            t = _iso(now - 3600 + i * 3600 / codex_lines)
            if i % 3 == 0:
                rec = dict(timestamp=t, type='response_item', payload=dict(type='function_call',
                           arguments=json.dumps(dict(cmd='ls -la x' * 5))))
            elif i % 3 == 1:
                rec = dict(timestamp=t, type='response_item', payload=dict(type='message', role='assistant',
                           content=[dict(type='output_text', text='lorem ipsum ' * 40)]))
            else:
                rec = dict(timestamp=t, type='event_msg', payload=dict(type='token_count',
                           info=dict(last_token_usage=dict(input_tokens=50000)),
                           rate_limits=dict(primary=dict(window_minutes=300, used_percent=10,
                                                         resets_at=int(now + 3600)))))
            f.write(json.dumps(rec) + '\n')
    for k in range(claude_files):
        d = root / f'claude/projects/p{k % 4}'
        d.mkdir(parents=True, exist_ok=True)
        with open(d / f's{k}.jsonl', 'w') as f:
            for i in range(claude_lines):
                t = _iso(now - 3600 + i)
                if i % 2:
                    rec = dict(type='assistant', timestamp=t, message=dict(content=[
                        dict(type='text', text='dolor sit amet ' * 30),
                        dict(type='tool_use', name='Bash', input=dict(command='echo hi'))]))
                else:
                    rec = dict(type='user', timestamp=t, message=dict(content=[
                        dict(type='tool_result', content='x' * 2000)]))
                f.write(json.dumps(rec, separators=(',', ':')) + '\n')
    return cx / 'rollout-bench.jsonl', root / 'claude/projects/p0/s0.jsonl'


# ---------- instrumentation ----------

class Counter:
    def __init__(self):
        self.bytes = self.opens = self.stats = 0


C = Counter()


class _Proxy:
    def __init__(self, f):
        self._f = f

    def read(self, *a):
        b = self._f.read(*a)
        C.bytes += len(b)
        return b

    def readline(self, *a):
        b = self._f.readline(*a)
        C.bytes += len(b)
        return b

    def __iter__(self):
        for ln in self._f:
            C.bytes += len(ln)
            yield ln

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self._f.close()

    def __getattr__(self, n):
        return getattr(self._f, n)


def instrument(*modules):
    real_open, real_stat = builtins.open, os.stat

    def o(*a, **k):
        C.opens += 1
        return _Proxy(real_open(*a, **k))

    def s(*a, **k):
        C.stats += 1
        return real_stat(*a, **k)
    for m in modules:
        m.open = o          # module-global shadow; builtins untouched
    os.stat = s             # getmtime/getsize/exists all go through os.stat


def rss_mb():
    import resource
    r = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return r / (1 << 20) if sys.platform == 'darwin' else r / 1024


def measure(fn, n):
    wall, cpu, by, st = [], [], [], []
    for _ in range(n):
        C.bytes = C.stats = 0
        w, c = time.perf_counter(), time.process_time()
        fn()
        wall.append((time.perf_counter() - w) * 1000)
        cpu.append((time.process_time() - c) * 1000)
        by.append(C.bytes)
        st.append(C.stats)
    q = sorted(wall)
    return dict(ms_med=round(statistics.median(wall), 2), ms_p95=round(q[int(0.95 * (len(q) - 1))], 2),
                cpu_ms_med=round(statistics.median(cpu), 2), bytes_med=int(statistics.median(by)),
                stats_med=int(statistics.median(st)))


# ---------- child ----------

def child(root, calls, synthetic):
    out = {'root': root}
    if synthetic:
        tmp = Path(tempfile.mkdtemp(prefix='ctbench-'))
        atexit.register(shutil.rmtree, tmp, True)      # the fixture is about 70 MB: never leave it behind
        cx_file, cl_file = build_fixture(tmp)
        os.environ['CODEX_HOME'] = str(tmp / 'codex')
        os.environ['CLAUDE_CONFIG_DIR'] = str(tmp / 'claude')
        os.environ['CROSSTALK_CLAUDE_USAGE'] = str(tmp / 'none.json')
    sys.path.insert(0, root)
    t = time.perf_counter()
    from crosstalk import feed, tui
    try:
        from crosstalk import usage
    except ImportError:
        usage = None
    out['import_ms'] = round((time.perf_counter() - t) * 1000, 1)
    out['version_has_usage'] = usage is not None
    instrument(feed, *([usage] if usage else []))

    tl = lambda: feed.timeline(hours=tui.HOURS, limit=400)
    out['cold'] = measure(tl, 1)
    out['warm'] = measure(tl, calls)
    d = tl()
    out['events_returned'] = len(d['events'])
    out['cache'] = dict(claude_files=len(feed._claude_state),
                        claude_events=sum(len(v['events']) for v in feed._claude_state.values()),
                        codex_files=len(getattr(feed, '_codex_state', {})),
                        codex_events=sum(len(s['events']) for s in getattr(feed, '_codex_state', {}).values()))
    if usage:
        out['usage_cold'] = measure(lambda: usage.snapshot(time.time()), 1)
        out['usage_warm'] = measure(lambda: usage.snapshot(time.time()), max(3, calls // 3))

    def frame():
        cols, rows = 120, 40
        h = tui.header(d, cols, True, False)
        body = tui.build_lines(d, cols, True, False)
        foot = tui.footer(d, cols) if hasattr(tui, 'footer') else []
        if usage:
            h[:2] = usage.overlay(h[:2], cols, tui.RGB, snap={'codex': None, 'claude': None})
        frame.chars = len('\n'.join(h + body[-(rows - len(h) - len(foot)):] + foot))
        frame.body = len(body)
    out['render'] = measure(frame, calls)
    out['render']['frame_chars'] = frame.chars
    out['render']['body_lines_built'] = frame.body
    # tui.main redraws on each 3 s fetch, and every 0.5 s while any agent is busy (spinner)
    out['render']['frames_per_min_idle'] = 20
    out['render']['frames_per_min_busy'] = 120
    out['render']['agent_busy_now'] = any(s.get('since') for s in d['status'].values())

    payload = json.dumps(feed.timeline(hours=36, limit=1500))   # what `crosstalk web` /feed sends
    out['web_feed_bytes'] = len(payload)
    out['web_feed_tokens_if_sent_to_model'] = len(payload) // 4
    out['tui_400_text_chars'] = sum(len(e['text']) for e in d['events'])

    if synthetic:   # steady-state with one appended line per call in each log
        def append_then_feed():
            ts = _iso(time.time())
            with builtins.open(cl_file, 'a') as f:
                f.write(json.dumps(dict(type='assistant', timestamp=ts, message=dict(
                    content=[dict(type='text', text='x')])), separators=(',', ':')) + '\n')
            with builtins.open(cx_file, 'a') as f:
                f.write(json.dumps(dict(timestamp=ts, type='event_msg', payload=dict(type='noop'))) + '\n')
            tl()
        out['append_1_line'] = measure(append_then_feed, calls)
    out['rss_mb'] = round(rss_mb(), 1)
    print(json.dumps(out))


# ---------- parent ----------

def run(root, calls, synthetic):
    cmd = [sys.executable, '-I', __file__, '--_child', root, '--calls', str(calls)] + (['--synthetic'] if synthetic else [])
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
    if r.returncode:
        return {'root': root, 'error': r.stderr.strip().splitlines()[-1:]}
    return json.loads(r.stdout.strip().splitlines()[-1])


def table(results):
    keys = [('import_ms', None), ('cold', 'ms_med'), ('cold', 'bytes_med'), ('warm', 'ms_med'), ('warm', 'ms_p95'),
            ('warm', 'cpu_ms_med'), ('warm', 'bytes_med'), ('warm', 'stats_med'), ('append_1_line', 'ms_med'),
            ('append_1_line', 'bytes_med'), ('usage_warm', 'bytes_med'), ('render', 'ms_med'),
            ('render', 'body_lines_built'), ('render', 'frame_chars'), ('cache', 'claude_events'),
            ('cache', 'codex_events'), ('events_returned', None), ('web_feed_tokens_if_sent_to_model', None),
            ('rss_mb', None)]
    names = [r['label'] for r in results]
    print(f'{"metric":32}' + ''.join(f'{n:>16}' for n in names))
    for a, b in keys:
        row = []
        for r in results:
            v = r.get(a)
            v = v.get(b) if isinstance(v, dict) and b else v
            row.append('-' if v is None else str(v))
        print(f'{a + ("." + b if b else ""):32}' + ''.join(f'{x:>16}' for x in row))
    for r in results:
        if 'error' in r:
            print(f'{r["label"]}: error {r["error"]}')


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--target', default='both', help='repo | installed | both | /path/to/site-packages')
    ap.add_argument('--calls', type=int, default=20)
    ap.add_argument('--synthetic', action='store_true')
    ap.add_argument('--json', action='store_true')
    ap.add_argument('--_child')
    a = ap.parse_args()
    if a._child:
        return child(a._child, a.calls, a.synthetic)
    targets = {'repo': [('repo', str(REPO_SRC))], 'installed': [('installed', p) for p in INSTALLED[:1]]}
    targets['both'] = targets['installed'] + targets['repo']
    sel = targets.get(a.target) or [('custom', a.target)]
    res = []
    for label, root in sel:
        r = run(root, a.calls, a.synthetic)
        r['label'] = label
        res.append(r)
    print(json.dumps(res, indent=1)) if a.json else table(res)


if __name__ == '__main__':
    main()
