"""Compact telemetry: one state-change line per completed agent turn, full text on demand. Offline."""
import contextlib
import io
import json
import re
import sys
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from crosstalk import cli, compact, feed, tui  # noqa: E402

ANSI = re.compile(r'\x1b\[[0-9;?]*[A-Za-z]')
T0 = datetime(2026, 12, 17, 22, 30).timestamp()

ENVELOPE = ('[crosstalk run] ROLE: executor\nProject: /tmp/p\nGoal: fix the parser\n'
            'Your role: you implement exactly the current step\nRules: you were started by `crosstalk run`.\n'
            'Current step: Add regression tests (small)\nInstructions: write tests\n')
RESTART = ENVELOPE + ('A previous attempt at this step was interrupted and may have left partial changes.\n'
                      'Handoff: step 2 files changed so far: tests/test_x.py\n')


def ev(frm, to, text, at=T0, kind='say'):
    return dict(at=at, frm=frm, to=to, kind=kind, text=text)


def vis(lines):
    return [ANSI.sub('', ln) for ln in lines]


class Summary(unittest.TestCase):
    def test_user_messages_stay_full(self):
        self.assertIsNone(compact.summary(ev('you', 'claude', 'please fix the parser')))
        self.assertIsNone(compact.summary(ev('you', 'codex', 'VERIFIED: pass')))

    def test_handoffs_stay_full(self):
        for frm, to in (('codex', 'claude'), ('claude', 'codex'), ('agy', 'codex'), ('codex', 'agy')):
            self.assertIsNone(compact.summary(ev(frm, to, 'SUMMARY: done\nVERIFIED: pass - tests ok')), (frm, to))

    def test_lead_transfer_ack_stays_full(self):
        self.assertIsNone(compact.summary(ev('claude', 'script', 'ACK: lead\nI accept the lead role.')))

    def test_work_and_limits_are_not_turns(self):
        self.assertIsNone(compact.summary(ev('codex', None, 'pytest -q', kind='work')))
        self.assertIsNone(compact.summary(ev('codex', None, 'You have hit your usage limit', kind='limit')))

    def test_plain_reply_never_claims_success(self):
        c = compact.summary(ev('claude', 'you', 'All done! Everything works great.\nMore detail here.'))
        self.assertEqual(c['state'], 'replied')
        head = c['line'].split(' — ')[0].lower()
        for word in ('pass', 'success', 'verified', 'done', '✓'):
            self.assertNotIn(word, head)
        self.assertIn('no verification reported', c['line'])
        self.assertIn('Claude turn ended', c['line'])
        self.assertIn('All done!', c['line'])     # the agent's own words appear only as a quoted snippet

    def test_reported_pass_is_labelled_agent_reported(self):
        c = compact.summary(ev('codex', 'script', 'SUMMARY: added tests\nVERIFIED: pass - 12 tests ran\nNEXT: none'))
        self.assertEqual(c['state'], 'reported-pass')
        self.assertIn('agent-reported', c['line'])
        self.assertIn('not independently checked', c['line'])
        self.assertIn('added tests', c['line'])
        self.assertTrue(c['line'].startswith('Codex turn ended'))

    def test_pass_with_failure_words_is_unclear(self):
        c = compact.summary(ev('claude', 'script', 'SUMMARY: x\nVERIFIED: pass, but 2 tests failed'))
        self.assertEqual(c['state'], 'unclear')
        self.assertNotIn('reported pass', c['line'])

    def test_fail_blocked_and_empty_verified(self):
        self.assertEqual(compact.summary(ev('claude', 'you', 'VERIFIED: fail - 3 errors'))['state'], 'fail')
        b = compact.summary(ev('codex', 'you', 'BLOCKED: needs a credential'))
        self.assertEqual(b['state'], 'blocked')
        self.assertIn('needs a credential', b['line'])
        self.assertEqual(compact.summary(ev('claude', 'you', 'SUMMARY: x\nVERIFIED:'))['state'], 'unclear')

    def test_review_verdicts(self):
        self.assertEqual(compact.summary(ev('codex', 'script', 'VERDICT: pass\nNOTES: fine'))['state'], 'review-pass')
        self.assertEqual(compact.summary(ev('codex', 'script', 'VERDICT: fail\nNOTES: no'))['state'], 'review-fail')

    def test_envelope_hides_raw_prompt(self):
        c = compact.summary(ev('script', 'claude', ENVELOPE))
        self.assertEqual(c['state'], 'envelope')
        self.assertIn('executor', c['line'])
        self.assertIn('Add regression tests', c['line'])
        self.assertNotIn('Rules', c['line'])
        self.assertNotIn('[crosstalk run]', c['line'])

    def test_restart_envelope(self):
        c = compact.summary(ev('script', 'codex', RESTART))
        self.assertEqual(c['state'], 'restart')
        self.assertEqual(c['icon'], '↻')
        self.assertIn('restarted', c['line'])
        self.assertNotIn('Handoff:', c['line'])

    def test_script_prompt_is_compacted(self):
        c = compact.summary(ev('script', 'claude', 'You are a read-only local research worker started by '
                                'ready_queue.\nRules: use only Read.\nJob id: crm-offer\nGoal: draft an offer\n'))
        self.assertEqual(c['state'], 'envelope')
        self.assertEqual(c['line'], 'Script sent prompt → Claude · crm-offer · draft an offer')
        self.assertIn('first line', compact.summary(ev('script', 'codex', 'first line\nsecond'))['line'])

    def test_envelope_from_codex_is_compacted_even_though_agent_to_agent(self):
        self.assertEqual(compact.summary(ev('codex', 'claude', ENVELOPE))['state'], 'envelope')

    def test_annotate_preserves_original_text(self):
        events = [ev('you', 'claude', 'hi'), ev('claude', 'you', 'long\nreply ' * 50)]
        out = compact.annotate(events)
        self.assertNotIn('c', out[0])
        self.assertIn('c', out[1])
        self.assertEqual(out[1]['text'], events[1]['text'])
        self.assertNotIn('c', events[1])          # inputs are not mutated
        json.dumps(out)                            # served as-is by /feed


class Phase(unittest.TestCase):
    def test_progress_between_agents_is_compacted_final_is_not(self):
        mid = dict(ev('claude', 'codex', 'Next I am writing tests.\nmore'), phase='progress')
        c = compact.summary(mid)
        self.assertEqual(c['state'], 'progress')
        self.assertEqual(c['line'], 'Claude update — Next I am writing tests.')
        self.assertIsNone(compact.summary(dict(ev('claude', 'codex', 'SUMMARY: done'), phase='final')))
        self.assertIsNone(compact.summary(ev('claude', 'codex', 'no phase recorded')))

    def test_progress_to_you_is_an_update_not_an_outcome(self):
        c = compact.summary(dict(ev('codex', 'you', 'VERIFIED: pass'), phase='progress'))
        self.assertEqual(c['state'], 'progress')
        self.assertNotIn('pass', c['line'].split(' — ')[0])

    def test_claude_parser_records_phase(self):
        def rec(stop, text):
            return json.dumps(dict(type='assistant', timestamp='2026-12-17T22:30:00Z',
                                   message=dict(stop_reason=stop, content=[dict(type='text', text=text)])),
                              separators=(',', ':'))
        st = dict(offset=0, events=[], headless=None, seen_user=True, turn=None, last_at=0.0, sid='s')
        feed._parse_claude([rec('tool_use', 'working'), rec('end_turn', 'answer'), rec(None, 'unknown')], st)
        self.assertEqual([e.get('phase') for e in st['events']], ['progress', 'final', None])

    def test_codex_parser_records_phase(self):
        def rec(phase):
            p = dict(type='message', role='assistant', content=[dict(type='output_text', text=phase or 'x')])
            if phase:
                p['phase'] = phase
            return json.dumps(dict(timestamp='2026-12-17T22:30:00Z', type='response_item', payload=p))
        st = dict(events=[], turns={}, tokens=None)
        feed._parse_codex([rec('commentary'), rec('final_answer'), rec(None)], st)
        self.assertEqual([e.get('phase') for e in st['events']], ['progress', 'final', None])


class CodexEnvelopeAttribution(unittest.TestCase):
    def test_crosstalk_prompt_in_codex_is_not_you(self):
        def rec(role, text):
            kind = 'input_text' if role == 'user' else 'output_text'
            return json.dumps(dict(timestamp='2026-12-17T22:30:00Z', type='response_item',
                                   payload=dict(type='message', role=role, content=[dict(type=kind, text=text)])))
        st = dict(events=[], turns={}, tokens=None)
        feed._parse_codex([rec('user', ENVELOPE), rec('assistant', 'SUMMARY: ok\nVERIFIED: pass - ran it')], st)
        self.assertEqual([(e['frm'], e['to']) for e in st['events']], [('script', 'codex'), ('codex', 'script')])
        st = dict(events=[], turns={}, tokens=None)
        feed._parse_codex([rec('user', 'a real question')], st)
        self.assertEqual(st['events'][0]['frm'], 'you')


class Terminal(unittest.TestCase):
    EVENTS = [ev('you', 'claude', 'Please fix the parser\nand add tests', T0),
              ev('script', 'claude', ENVELOPE, T0 + 60),
              ev('claude', 'script', 'I changed parser.py.\nSUMMARY: fixed parser\nVERIFIED: pass - 5 tests', T0 + 120),
              ev('codex', 'claude', 'Can you review the diff?\nSecond line of the handoff', T0 + 180),
              ev('claude', 'you', 'Looks fine to me.\n' + 'detail line\n' * 30, T0 + 240)]

    def test_compact_lines(self):
        rows = vis(tui.build_lines(dict(events=self.EVENTS), 100, True, False, compact=True))
        text = '\n'.join(rows)
        self.assertIn('Please fix the parser', text)           # user message in full
        self.assertIn('and add tests', text)
        self.assertIn('Second line of the handoff', text)      # handoff in full
        self.assertNotIn('Rules:', text)                       # raw envelope hidden
        self.assertNotIn('detail line', text)                  # long reply collapsed
        state = [r for r in rows if 'turn ended' in r]
        self.assertEqual(len(state), 2)
        self.assertIn('10:32 PM', state[0])
        self.assertIn('agent-reported', state[0])
        self.assertIn('10:34 PM', state[1])
        self.assertIn('no verification reported', state[1])
        self.assertTrue(any('sent executor prompt' in r for r in rows))

    def test_full_mode_shows_original(self):
        text = '\n'.join(vis(tui.build_lines(dict(events=self.EVENTS), 100, True, False, compact=False)))
        self.assertIn('Rules:', text)
        self.assertIn('detail line', text)
        self.assertNotIn('turn ended', text)

    def test_key_toggles_and_default_is_compact(self):
        self.assertTrue(tui.COMPACT_DEFAULT)
        self.assertEqual(list(tui.keys('c')), ['compact'])
        vs = dict(show_work=True, only_hand=False, scroll=0, compact=True)
        tui.apply_key('compact', vs, 10)
        self.assertFalse(vs['compact'])
        tui.apply_key('compact', vs, 10)
        self.assertTrue(vs['compact'])

    def test_body_cache_follows_mode(self):
        body, d = tui.Body(), dict(events=self.EVENTS)
        a, _ = body.get(d, 100, True, False, True)
        b, _ = body.get(d, 100, True, False, False)
        self.assertLess(len(a), len(b))

    def test_header_shows_mode(self):
        d = dict(events=[], status={}, codex_context_tokens=None)
        with mock.patch.object(tui, 'agents_line', return_value='agents'):
            self.assertIn('[c] full', vis(tui.header(d, 120, True, False, T0, None, True))[1])
            self.assertIn('[c] compact', vis(tui.header(d, 120, True, False, T0, None, False))[1])


class Browser(unittest.TestCase):
    def test_page_defaults_to_compact_and_expands(self):
        page = (Path(__file__).resolve().parents[1] / 'src/crosstalk/index.html').read_text() + (Path(__file__).resolve().parents[1] / 'src/crosstalk/app.js').read_text()   # the page and its script
        self.assertRegex(page, r'id=compact checked')
        self.assertIn('class=orig hidden', page)
        self.assertIn('aria-expanded', page)


class Dump(unittest.TestCase):
    def run_dump(self, *extra):
        data = dict(events=Terminal.EVENTS, status={}, now=T0 + 300, codex_context_tokens=None)
        buf = io.StringIO()
        with mock.patch.object(feed, 'timeline', return_value=data), contextlib.redirect_stdout(buf):
            cli.main(['dump', *extra])
        return buf.getvalue()

    def test_dump_compact_and_full(self):
        out = self.run_dump()
        self.assertIn('turn ended', out)
        self.assertNotIn('Rules:', out)
        full = self.run_dump('--full')
        self.assertNotIn('turn ended', full)
        self.assertIn('[crosstalk run]', full)


if __name__ == '__main__':
    unittest.main()
