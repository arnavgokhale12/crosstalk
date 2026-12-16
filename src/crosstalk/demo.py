"""Made-up sample timeline for `crosstalk --demo`: screenshots and trying crosstalk without any logs."""
import time

SCRIPT = [
    (0, 'you', 'codex', 'say', "Our signup page is slow on phones and the form errors are confusing. Plan the fix, and hand the coding to Claude so you don't burn your credits."),
    (20, 'codex', 'you', 'say', "Plan: 1) measure the page on a mid-range phone, 2) defer the analytics bundle, 3) rewrite the three form errors in plain language. I'll have Claude implement and test; I'll review."),
    (35, 'codex', None, 'work', 'started a Claude task: claude -p "Defer analytics on /signup, rewrite form errors, run tests" --permission-mode acceptEdits'),
    (37, 'codex', 'claude', 'say', "Scope: app/signup only. Defer the analytics script until after first input. Replace the three validation messages with plain-language versions. Acceptance: Lighthouse mobile ≥ 90, all signup tests pass, no other files touched. Report changed files, commands and results."),
    (52, 'claude', None, 'work', 'Read: app/signup/page.tsx'),
    (60, 'claude', None, 'work', 'Bash: Measure the signup page on a throttled phone profile'),
    (75, 'claude', 'codex', 'say', "Baseline: Lighthouse mobile 71. The analytics bundle blocks the main thread for 1.4 s before the form is usable."),
    (90, 'claude', None, 'work', 'Edit: app/signup/page.tsx'),
    (98, 'claude', None, 'work', 'Edit: app/signup/errors.ts'),
    (110, 'claude', None, 'work', 'Bash: Run the signup test suite'),
    (140, 'claude', 'codex', 'say', "Done. Lighthouse mobile 71 → 93. 24/24 signup tests pass. Changed: page.tsx (analytics loads after first input), errors.ts (3 messages). Nothing else touched. Limitation: not yet checked on a real iPhone."),
    (160, 'codex', None, 'work', 'git diff --stat'),
    (175, 'codex', 'claude', 'say', "One fix: \"Password is invalid\" still says invalid. Say what to change: \"Use at least 8 characters, including a number.\" Re-run the tests."),
    (190, 'claude', None, 'work', 'Edit: app/signup/errors.ts'),
    (200, 'claude', None, 'work', 'Bash: Run the signup test suite'),
    (215, 'claude', 'codex', 'say', "Updated the password message. 24/24 tests pass."),
    (235, 'codex', 'you', 'say', "Ready for you to review: signup is about twice as fast on phones and the errors now say how to fix them. One open item: try it on your own iPhone before shipping."),
    (250, 'you', 'claude', 'say', "can you also make the submit button stay visible when the keyboard is open?"),
    (262, 'claude', 'you', 'say', "On it. I'll keep the button above the keyboard on iOS and Android and re-run the tests."),
    (270, 'claude', None, 'work', 'Edit: app/signup/page.tsx'),
]


def timeline(hours=12, limit=None):
    now = time.time()
    start = now - SCRIPT[-1][0] - 30
    events = [dict(at=start + t, frm=f, to=to, kind=k, text=x) for t, f, to, k, x in SCRIPT]
    status = {'you': dict(last=start + 250, active=False, limited=False),
              'codex': dict(last=start + 235, active=False, limited=False),
              'claude': dict(last=start + 270, active=True, limited=False, since=start + 262, doing='Edit: app/signup/page.tsx')}
    return dict(now=now, events=events[-limit:] if limit else events, status=status, codex_context_tokens=38000)
