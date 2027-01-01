"""Explicit local trust for Claude executors. Repository files cannot turn this on."""
import os
import stat
from pathlib import Path


def trust_file():
    return Path.home() / '.config' / 'crosstalk' / 'trusted-executors'


def trusted_project(project):
    """True only when `project` resolves to a line of the owner-only trust file (exact match, no
    parents or children). Environment overrides are ignored here."""
    if not project:
        return False
    try:
        root = Path(project).resolve(strict=True)
        path = trust_file()
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o077 or info.st_size > 16384
                or root in path.resolve().parents):
            return False
        return str(root) in path.read_text(encoding='utf-8').splitlines()
    except (OSError, RuntimeError, ValueError):
        return False


def skip_claude_permissions(project):
    """The trust file enables; the environment can only turn it off (=0), never on."""
    if os.environ.get('CROSSTALK_CLAUDE_SKIP_PERMISSIONS') == '0':
        return False
    return trusted_project(project)
