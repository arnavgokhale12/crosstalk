import argparse
import sys

from . import __version__, feed, tui


COORD = ('run', 'status', 'resume')


def main(argv=None):
    argv = sys.argv[1:] if argv is None else list(argv)
    if argv[:1] and argv[0] in COORD:
        from . import orchestrate      # opt-in coordination; the viewer below stays passive
        sys.exit(orchestrate.main(argv))
    if argv[:1] == ['scout']:
        from . import scout
        sys.exit(scout.main(argv[1:]))
    if argv[:1] == ['report']:
        from . import report           # read-only summary of the run checkpoint; no agent or model call
        sys.exit(report.main(argv[1:]))
    if argv[:1] == ['doctor']:
        from . import doctor           # read-only setup check; agy is queried only with --probe
        sys.exit(doctor.main(argv[1:]))
    if argv[:1] == ['windows']:
        from . import windows          # local 5h quota history and session summaries; no model call
        sys.exit(windows.main(argv[1:]))
    if argv[:1] == ['wake']:
        from . import wake             # opt-in local timer: resumes one paused run once, later
        sys.exit(wake.main(argv[1:]))
    ap = argparse.ArgumentParser(prog='crosstalk', description='Watch Codex CLI and Claude Code work together, live.',
                                 epilog='crosstalk scout "task" [--file PATH] (Antigravity only) · Opt-in coordination (separate from the viewer): crosstalk run "goal" '
                                        '[--lead auto|codex|claude] [--dry-run] [--direct] · crosstalk status · '
                                        'crosstalk resume · crosstalk wake [--at HH:MM | --in 2h] [--background] '
                                        '[--dry-run] | wake status | wake cancel · crosstalk report '
                                        '[--project DIR] [--json] (read-only run summary) · crosstalk doctor '
                                        '[--project DIR] [--json] [--probe] (read-only setup check) · crosstalk windows [--goal TEXT] [--focus TEXT] '
                                        '[--handoff TEXT] [--json] (5h quota history and sessions). See the README, '
                                        '"Coordinated runs", docs/wake.md and docs/report.md.')
    ap.add_argument('mode', nargs='?', default='tui', choices=['tui', 'web', 'dump'],
                    help='tui (default): live view in this terminal · web: browser tab · dump: print recent events')
    ap.add_argument('--hours', type=float, default=12, help='how far back to show (default 12)')
    ap.add_argument('--port', type=int, default=8765, help='port for `crosstalk web` (default 8765)')
    ap.add_argument('--no-open', action='store_true', help="don't open a browser for `crosstalk web`")
    ap.add_argument('--full', action='store_true', help='`dump`: print original text instead of compact lines')
    ap.add_argument('--demo', action='store_true', help='show a made-up sample conversation (no logs read)')
    ap.add_argument('--version', action='version', version=f'crosstalk {__version__}')
    a = ap.parse_args(argv)
    if a.demo:
        from . import demo
        feed.timeline = demo.timeline
    if a.mode == 'web':
        from . import web
        web.serve(port=a.port, hours=a.hours, open_browser=not a.no_open)
    elif a.mode == 'dump':
        from . import compact
        d = feed.timeline(hours=a.hours, limit=60)
        for e in d['events']:
            who = f"{e['frm']} -> {e['to']}" if e['to'] else e['frm']
            c = None if a.full else compact.summary(e)
            if c:
                print(f"{'state':5} {who:16} {c['icon']} {c['line'][:160]}")
            else:
                print(f"{e['kind']:5} {who:16} {e['text'][:140]!r}")
        if d.get('skipped'):
            print(f"note: {d['skipped']} log record(s) skipped (unexpected shape)")
    else:
        if not sys.stdin.isatty():
            sys.exit('crosstalk: run this in an interactive terminal (or use `crosstalk web` / `crosstalk dump`).')
        tui.HOURS = a.hours
        try:
            tui.main()
        except KeyboardInterrupt:
            pass


if __name__ == '__main__':
    main()
