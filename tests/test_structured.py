"""Offline tests for `crosstalk run --structured` (M4 slice): provider JSON output, validated session ids in
the private checkpoint, fail-safe parsing. Synthetic fake `claude`/`codex` executables only."""
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_orchestrate as t  # noqa: E402
from test_orchestrate import o  # noqa: E402

CSID = 'c0ffee00-1111-2222-3333-444455556666'
XSID = '0199aaaa-bbbb-7ccc-8ddd-eeeeffff0000'

# The shared fake, with output shaped like the real CLIs when their JSON flags are present.
STRUCTURED_OUT = r'''out = out.replace('@STEP@', step or '')
argv = sys.argv[1:]
if r.get('raw') is not None:
    sys.stdout.write(r['raw'])
elif agent == 'claude' and argv[argv.index('--output-format') + 1] == 'json':
    sys.stdout.write(json.dumps({'type': 'result', 'subtype': 'success', 'is_error': bool(r.get('is_error')),
                                 'result': out, 'session_id': r.get('sid', CSID), 'usage': {'output_tokens': 3}}))
elif agent == 'codex' and '--json' in argv:
    sid = r.get('sid', XSID)
    ev = [{'type': 'thread.started', 'thread_id': sid}] if sid else []
    ev += [{'type': 'turn.started'},
           {'type': 'item.completed', 'item': {'type': 'agent_message', 'text': r.get('interim', 'working')}}]
    ev += r.get('events', [])
    sys.stdout.write(''.join(json.dumps(e) + '\n' for e in ev))
    if not r.get('no_final'):
        Path(argv[argv.index('-o') + 1]).write_text(out)
else:
    sys.stdout.write(out)
'''
FAKE_S = t.FAKE.replace("sys.stdout.write(out.replace('@STEP@', step or ''))\n", STRUCTURED_OUT).replace(
    't0 = time.time()\n', f't0 = time.time()\nCSID, XSID = {CSID!r}, {XSID!r}\n')
assert FAKE_S != t.FAKE and 'thread.started' in FAKE_S


class Structured(t.Base):
    def install(self, *agents):
        for a in agents:
            p = self.bin / a
            p.write_text(FAKE_S.replace('@PY@', sys.executable))
            p.chmod(0o755)
            self.installed.add(a)

    def run_goal(self, **kw):
        return self.coord().start('ship the feature', lead='codex', structured=True, **kw)

    def status_text(self):
        out = []
        o.status(self.project, out=out.append, snap_fn=lambda: self.snap)
        return '\n'.join(out)

    # --- happy path, both providers ---
    def test_flags_sessions_and_status(self):
        self.assertEqual(self.run_goal(), 0, self.lines)
        st = self.state()
        self.assertTrue(st['structured'])
        small, big = st['steps']
        self.assertEqual(small['sessions']['execute'], dict(small['sessions']['execute'], agent='codex', id=XSID))
        self.assertEqual(big['sessions']['execute']['agent'], 'claude')
        self.assertEqual(big['sessions']['execute']['id'], CSID)
        self.assertEqual(big['sessions']['review']['id'], XSID)
        self.assertEqual(st['sessions']['plan']['id'], XSID)
        for c in self.calls(agent='claude'):
            self.assertEqual(c['argv'][c['argv'].index('--output-format') + 1], 'json')
        for c in self.calls(agent='codex'):
            self.assertIn('--json', c['argv'])
            self.assertIn('-o', c['argv'])          # final answer still read from -o
        text = self.status_text()
        self.assertIn('output: structured', text)
        self.assertIn(f'session: execute claude {CSID}', text)
        self.assertIn(f'session: plan codex {XSID}', text)
        raw = (o.run_dir(self.project) / 'state.json').read_text()
        self.assertNotIn('thread.started', raw)      # no raw events persisted
        self.assertNotIn('output_tokens', raw)
        self.assertNotIn('agent_message', raw)

    def test_default_is_text_mode_unchanged(self):
        self.assertEqual(self.coord().start('goal', lead='codex'), 0, self.lines)
        st = self.state()
        self.assertFalse(st['structured'])
        self.assertFalse(any('sessions' in s for s in st['steps']))
        for c in self.calls(agent='claude'):
            self.assertEqual(c['argv'][c['argv'].index('--output-format') + 1], 'text')
        for c in self.calls(agent='codex'):
            self.assertNotIn('--json', c['argv'])
        self.assertNotIn('output: structured', self.status_text())

    def test_dry_run_shows_structured_argv(self):
        self.assertEqual(self.coord().start('goal', lead='codex', dry=True, structured=True), 0)
        text = '\n'.join(self.lines)
        self.assertIn('--structured', text)
        self.assertIn('--output-format json', text)
        self.assertIn('--json', text)
        self.assertFalse(self.calls())
        self.assertIsNone(self.state())

    # --- fail safe ---
    def test_intermediate_codex_event_is_never_verified(self):
        self.update(**{'codex:executor': [{'no_final': True, 'interim': 'SUMMARY: done\nVERIFIED: pass - all'}]})
        self.assertEqual(self.run_goal(), 2, self.lines)
        s = self.state()['steps'][0]
        self.assertNotEqual(s['state'], 'done')
        self.assertEqual(s['sessions']['execute']['id'], XSID)    # still kept for follow-up

    def test_malformed_claude_json_pauses_without_completion(self):
        self.update(**{'claude:executor': [{'raw': 'SUMMARY: done\nVERIFIED: pass - ok\n{not json'}]})
        self.assertEqual(self.run_goal(), 2, self.lines)
        big = self.state()['steps'][1]
        self.assertNotEqual(big['state'], 'done')
        self.assertNotIn('sessions', big)
        self.assertIn('structured output unusable', self.state()['pause_reason'])

    def test_claude_is_error_fails_and_invalid_id_dropped(self):
        self.update(**{'claude:executor': [{'is_error': True, 'sid': '../../etc/passwd',
                                            'out': 'SUMMARY: x\nVERIFIED: pass - ok'}]})
        self.assertEqual(self.run_goal(), 2, self.lines)
        big = self.state()['steps'][1]
        self.assertNotEqual(big['state'], 'done')
        self.assertNotIn('sessions', big)
        self.assertIn('provider error', self.state()['pause_reason'])

    def test_malformed_codex_events_keep_final_but_no_session(self):
        self.update(**{'codex:executor': [{'sid': None, 'events': [{'type': 'thread.started', 'thread_id': 'a b'}]}]})
        self.assertEqual(self.run_goal(), 0, self.lines)
        small = self.state()['steps'][0]
        self.assertEqual(small['state'], 'done')            # -o final answer is authoritative
        self.assertNotIn('sessions', small)
        self.assertTrue(any('no session id recorded' in d for d in self.state()['decisions']))

    def test_conflicting_codex_thread_ids_record_nothing(self):
        self.assertEqual(o.parse_codex_events(
            json.dumps({'type': 'thread.started', 'thread_id': XSID}) + '\n'
            + json.dumps({'type': 'thread.started', 'thread_id': CSID}) + '\n')[0], None)

    # --- quota ---
    def test_claude_json_limit_falls_back_once(self):
        self.update(**{'claude:executor': [{'is_error': True, 'out': "You've hit your usage limit · resets 3pm"}]})
        self.assertEqual(self.run_goal(), 0, self.lines)
        big = self.state()['steps'][1]
        self.assertEqual((big['state'], big['fallbacks'], big['owner']), ('done', 1, 'codex'))
        self.assertIn('claude', self.state()['blocks'])

    def test_codex_turn_failed_limit_detected(self):
        self.update(**{'codex:executor': [{'code': 1, 'no_final': True, 'events': [
            {'type': 'turn.failed', 'error': {'message': "You've hit your usage limit. Try again later."}}]}]})
        self.assertEqual(self.run_goal(), 0, self.lines)
        small = self.state()['steps'][0]
        self.assertEqual((small['fallbacks'], small['owner'], small['state']), (1, 'claude', 'done'))
        self.assertIn('codex', self.state()['blocks'])

    def test_codex_turn_failed_exit0_with_final_message_does_not_pass(self):
        self.update(**{'codex:executor': [{'code': 0, 'events': [
            {'type': 'turn.failed', 'error': {'message': 'stream disconnected before completion'}}]}]})
        self.assertEqual(self.run_goal(), 2, self.lines)
        small = self.state()['steps'][0]
        self.assertNotEqual(small['state'], 'done')         # -o said SUMMARY/VERIFIED pass, the turn failed
        self.assertIn('provider error', self.state()['pause_reason'])
        self.assertIn('stream disconnected', self.state()['pause_reason'])

    def test_codex_turn_failed_without_message_still_fails(self):
        self.update(**{'codex:executor': [{'code': 0, 'events': [{'type': 'turn.failed'}]}]})
        self.assertEqual(self.run_goal(), 2, self.lines)
        self.assertIn('turn.failed', self.state()['pause_reason'])

    def test_malformed_retry_clears_stale_session_id(self):
        self.update(**{'codex:executor:Tweak docs': [{'out': 'no report lines'},       # valid id, unusable reply
                                                     {'sid': None}]})                 # retry: no valid id
        self.assertEqual(self.run_goal(), 2, self.lines)
        self.assertEqual(self.state()['steps'][0]['sessions']['execute']['id'], XSID)
        self.assertEqual(self.coord().resume(), 0, self.lines)
        st = self.state()
        self.assertEqual(st['steps'][0]['state'], 'done')
        self.assertNotIn('sessions', st['steps'][0])        # the superseded attempt's id is not offered
        self.assertTrue(any('cleared the earlier execute session id' in d for d in st['decisions']))
        self.assertNotIn(XSID, '\n'.join(l for l in self.status_text().splitlines() if 'execute codex' in l))

    # --- resume ---
    def test_resume_keeps_structured_and_sessions(self):
        self.update(**{'claude:executor': [{'out': 'SUMMARY: x\nNEXT: none'},
                                           {'out': 'SUMMARY: x\nVERIFIED: pass - ok', 'sid': 'd1d1d1d1-2222'}]})
        self.assertEqual(self.run_goal(), 2, self.lines)
        st = self.state()
        self.assertEqual(st['steps'][0]['state'], 'done')
        first = st['steps'][0]['sessions']['execute']['id']
        n = len(self.calls())
        self.assertEqual(self.coord().resume(), 0, self.lines)
        st = self.state()
        self.assertTrue(st['structured'])
        self.assertEqual(st['steps'][0]['sessions']['execute']['id'], first)   # completed step not replayed
        self.assertEqual(st['steps'][1]['sessions']['execute']['id'], 'd1d1d1d1-2222')
        new = self.calls()[n:]
        self.assertFalse([c for c in new if c['step'] == 'Tweak docs'])
        self.assertTrue(all('json' in c['argv'] or '--json' in c['argv'] for c in new))

    def test_legacy_checkpoint_resumes_in_text_mode(self):
        self.update(**{'claude:executor': [{'out': 'SUMMARY: x\nNEXT: none'}, {}]})
        self.assertEqual(self.coord().start('goal', lead='codex'), 2)
        st = self.state()
        st.pop('structured')
        o.save_state(st)
        self.assertEqual(self.coord().resume(), 0, self.lines)
        self.assertFalse(any('--json' in c['argv'] for c in self.calls(agent='codex')))


class Parsers(unittest.TestCase):
    def test_session_id_validation(self):
        for good in (CSID, XSID, 'abcdEFGH_123'):
            self.assertEqual(o.session_id(good), good)
        for bad in (None, 1, '', 'short', 'a/b/c/d/e/f', '-leading-dash', 'x' * 200, 'abc def ghi', 'ab;rm -rf'):
            self.assertIsNone(o.session_id(bad))

    def test_claude_parser(self):
        ok = json.dumps({'type': 'result', 'result': 'hi', 'session_id': CSID, 'is_error': False})
        self.assertEqual(o.parse_claude_json(ok), ('hi', CSID, False, ''))
        for bad in ('', 'text', '[]', json.dumps({'type': 'assistant'}),
                    json.dumps({'type': 'result', 'result': 5, 'session_id': CSID})):
            self.assertIsNone(o.parse_claude_json(bad)[0])

    def test_codex_parser_ignores_unknown_and_reports_bad(self):
        out = '\n'.join([json.dumps({'type': 'thread.started', 'thread_id': XSID}), 'garbage', '[1]',
                         json.dumps({'type': 'future.event'}), json.dumps({'type': 'error', 'message': 'boom'})])
        tid, errs, problem, failed = o.parse_codex_events(out)
        self.assertEqual((tid, errs, failed), (XSID, ['boom'], False))   # a bare error event is only reported
        self.assertIn('2 malformed', problem)
        self.assertTrue(o.parse_codex_events(json.dumps({'type': 'turn.failed', 'error': {}}))[3])


if __name__ == '__main__':
    unittest.main()
