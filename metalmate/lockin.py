"""Engines are other people's programs, and macOS lets a program do whatever the app that started it may
do, seeing your screen included. So they run locked in (with macOS's own sandbox): they can read their
files and think. They can't use the network, change files, open anything or look at the screen."""
from __future__ import annotations

import functools
import os
import subprocess
import sys

from .log import get_logger

SANDBOX = "/usr/bin/sandbox-exec"

_NO_SCREEN = """(version 1)
(allow default)
(deny mach-lookup (global-name "com.apple.windowserver") (global-name "com.apple.windowserver.active")
    (global-name "com.apple.screencapture") (global-name "com.apple.replayd") (global-name "com.apple.replaykit"))
"""
_NO_NETWORK = """(deny network*)
(deny file-write*)
(allow file-write* (subpath "/private/var/folders") (subpath "/private/tmp")
    (literal "/dev/null") (literal "/dev/zero") (literal "/dev/tty") (literal "/dev/dtracehelper"))
"""
_NOTHING_ELSE = """(deny lsopen)
(deny appleevent-send)
(deny job-creation)
(deny mach-lookup (global-name "com.apple.pasteboard.1"))
"""


@functools.lru_cache(maxsize=None)
def _rules(free: bool) -> str:
    """The strictest rules this version of macOS understands ("" if it has no sandbox to offer)."""
    if sys.platform != "darwin" or not os.path.exists(SANDBOX):
        return ""
    for rules in ([_NO_SCREEN] if free else [_NO_SCREEN + _NO_NETWORK + _NOTHING_ELSE, _NO_SCREEN + _NO_NETWORK]):
        try:
            if subprocess.run([SANDBOX, "-p", rules, "/usr/bin/true"], capture_output=True, timeout=10).returncode == 0:
                return rules
        except (OSError, subprocess.TimeoutExpired):
            break
    get_logger().warning("this macOS can't lock engines in; they run without protection")
    return ""


def locked_in(command: list[str], free: bool = False) -> list[str]:
    """The command that runs an engine locked in. `free` engines may use the network and change files (some
    need to, like one that thinks on another computer), but still not look at the screen."""
    program = command[0]
    if not os.path.isfile(program):
        raise FileNotFoundError(f"no program at {program}")
    if not os.access(program, os.X_OK):
        raise PermissionError(f"{program} isn't a program")
    rules = _rules(free)
    return [SANDBOX, "-p", rules, *command] if rules else list(command)


def environment() -> dict[str, str]:
    """What an engine gets to know: where things are, not what else is set (keys, tokens...)."""
    keep = {k: os.environ[k] for k in ("HOME", "USER", "TMPDIR", "LANG", "LC_ALL") if k in os.environ}
    return {**keep, "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"}
