"""Text from logs, agents and checkpoints as it may reach a terminal: no escape sequences or control bytes.

Agent output and log lines are data. An ESC sequence in them could move the cursor, rewrite the screen,
set the window title or (in some terminals) write the clipboard, so every such sequence and every other
C0/C1 control character except newline and tab is removed before the text is shown or saved."""
import re

_SEQ = re.compile(r'\x1b(?:\[[0-?]*[ -/]*[@-~]'            # CSI ... final byte
                  r'|[\]PX^_][^\x07\x1b]*(?:\x07|\x1b\\|$)'   # OSC / DCS / SOS / PM / APC ... BEL or ST
                  r'|[ -/]*[0-~])?')                          # other two-byte escapes; a lone ESC
_C1_SEQ = re.compile(r'\x9b[0-?]*[ -/]*[@-~]|[\x9d\x90\x98\x9e\x9f][^\x07\x9c]*(?:\x07|\x9c|$)')
_CTL = re.compile(r'[\x00-\x08\x0b-\x1f\x7f-\x9f]')


_SURROGATE = re.compile('[\ud800-\udfff]')


def strip_controls(text):
    """`text` without terminal escape sequences and control characters (newline and tab are kept)."""
    s = str(text if text is not None else '')
    if _SURROGATE.search(s):                 # a lone surrogate (JSON "\ud800") cannot be written as UTF-8
        s = _SURROGATE.sub('\ufffd', s)
    if s.isprintable() or not _CTL.search(s):
        return s
    return _CTL.sub('', _C1_SEQ.sub('', _SEQ.sub('', s)))


_FMT = r"[\s*_`.:()\[\]'\"–—-]*"       # markdown and punctuation around the value, nothing else
_NOTHING = re.compile(rf"^{_FMT}(?:none|n/?a|no|nothing|nil|null|not blocked|no blockers?){_FMT}$", re.I)


def blocker(value):
    """A report's `BLOCKED:` value, or '' when it says there is nothing blocking ("none", "n/a", ...)."""
    v = (value or '').strip()
    return '' if not v or _NOTHING.match(v) else v      # anything else, even "..." or "-", is a block
