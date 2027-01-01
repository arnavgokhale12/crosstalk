"""Opt-in provider priority for one text task. No planner or review turn."""
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from . import orchestrate as coord, procs, scout, usage


def _run_text(agent, path, prompt, timeout):
    with tempfile.TemporaryDirectory(prefix='crosstalk-text-') as folder:
        argv = coord.build_argv(agent, str(Path(path).absolute()), 'researcher', folder)
        if agent == 'codex':
            argv.insert(2, '--skip-git-repo-check')
        proc = procs.run(argv, input=prompt, timeout=timeout, cwd=folder,
                         env=dict(os.environ, **{coord.DEPTH_ENV: '1'}))
    if proc.returncode and coord.provider_limit(proc.returncode, proc.stdout, proc.stderr):
        return None
    if getattr(proc, 'output_cut', False) or getattr(proc, 'output_incomplete', False):
        raise RuntimeError(f'{agent} reply incomplete (output cut or left open); not trusted')
    if proc.returncode or not proc.stdout.strip():
        raise RuntimeError(f'{agent} failed or returned no text')
    return ''.join(c for c in proc.stdout.strip() if c.isprintable() or c in ('\n', '\t'))


def run(prompt, timeout, lead, selected=lambda agent: None):
    from .agy_usage import read_quota
    if os.environ.get(coord.DEPTH_ENV):
        raise RuntimeError('cannot start a cascade inside a coordinated run')
    if shutil.which('agy'):
        entry = read_quota()
        # Unknown telemetry does not justify sending the input to another provider.
        if not entry or entry.get('pct') != 100 or (entry.get('resets_at') or 0) <= time.time():
            selected('agy')
            print('scout via Antigravity', file=sys.stderr)
            return scout._run_agy(prompt, timeout)
    for agent in (coord.other(lead), lead):
        now = time.time()
        snap = usage.snapshot(now)
        health = coord.health(agent, snap, now, {})
        if not coord.workable(health):
            continue
        if agent == lead:
            windows = coord.windows_left(agent, snap, now)
            if any(v is None or v < coord.RESERVE for v in windows.values()):
                continue
        selected(agent)
        print(f'scout via {agent}', file=sys.stderr)
        answer = _run_text(agent, health['path'], prompt, timeout)
        if answer is not None:
            return answer
    raise RuntimeError('no eligible provider, primary reserve protected')
