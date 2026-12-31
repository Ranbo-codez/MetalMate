"""A small rotating log in the data folder, so problems on a real setup can be diagnosed. Errors nobody
caught end up here too: in a packaged app they'd otherwise vanish without a trace."""
import faulthandler
import logging
import logging.handlers
import sys
import threading
import traceback

from .config import DATA_DIR

LOG_PATH = DATA_DIR / "metalmate.log"
CRASH_PATH = DATA_DIR / "crash.log"

_seen: dict[str, int] = {}
_crash_file = None  # kept open: it's written to while the process is going down


def get_logger() -> logging.Logger:
    log = logging.getLogger("metalmate")
    if not log.handlers:
        try:
            handler = logging.handlers.RotatingFileHandler(LOG_PATH, maxBytes=1_000_000, backupCount=2,
                                                           encoding="utf-8")
        except OSError:  # no log is no reason not to run
            handler = logging.NullHandler()
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)-5s %(message)s"))
        log.addHandler(handler)
        log.setLevel(logging.INFO)
        log.propagate = False
    return log


def log_error(where: str, exc: BaseException) -> None:
    """Log an unexpected error with its traceback; the same one again only gets counted, so an error in
    every frame can't fill the log."""
    last = traceback.extract_tb(exc.__traceback__)[-1:] if exc.__traceback__ else []
    key = f"{type(exc).__name__} {last[0].filename if last else ''}:{last[0].lineno if last else 0}"
    _seen[key] = n = _seen.get(key, 0) + 1
    if n == 1:
        get_logger().error("%s: %s", where, "".join(traceback.format_exception(exc)).rstrip())
    elif n in (10, 100) or n % 1000 == 0:
        get_logger().error("%s: %s again (%d times)", where, type(exc).__name__, n)


def catch_everything() -> None:
    """From now on, errors nobody handles are logged and the app carries on."""
    global _crash_file

    def report(kind, exc, tb) -> None:
        if issubclass(kind, KeyboardInterrupt):
            sys.__excepthook__(kind, exc, tb)
            return
        log_error("unexpected error", exc.with_traceback(tb) if exc else kind())

    sys.excepthook = report
    threading.excepthook = lambda a: report(a.exc_type, a.exc_value, a.exc_traceback)
    try:
        _crash_file = open(CRASH_PATH, "a")
        faulthandler.enable(_crash_file)
    except OSError:
        pass
