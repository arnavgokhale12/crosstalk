"""ISO 8601 timestamps as Unix seconds, the same on every supported Python."""
import re
from datetime import datetime

# Python 3.9 and 3.10 accept only 3 or 6 fractional digits; logs write up to 9 (nanoseconds) or 1-2.
LAST_TS = 32503680000.0    # 3000-01-01 UTC: later stamps are bogus, and near year 9999 local time overflows


def bounded(t):
    """t if it is a usable Unix time (after 1970, before 3000), else None."""
    return t if isinstance(t, float) and 0 < t < LAST_TS else None


_FRAC = re.compile(r'(\d\d:\d\d:\d\d)\.(\d+)')


def iso_epoch(s):
    """Unix seconds for an ISO 8601 string ('Z' or an offset; any number of fractional digits).
    Raises ValueError or TypeError for anything else, as datetime.fromisoformat does."""
    if not isinstance(s, str):
        raise TypeError('not a string')
    s = s.strip().replace('Z', '+00:00').replace('z', '+00:00')
    s = _FRAC.sub(lambda m: f'{m.group(1)}.{(m.group(2) + "000000")[:6]}', s, count=1)
    return datetime.fromisoformat(s).timestamp()
