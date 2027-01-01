"""The watching loop: find the board (inside a window, or a fixed screen area), screenshot it,
recognise the pieces, follow the game, ask the engine, record the game, speak and drive the overlay.

Continuity: when the board leaves view (another tab, a popup) the game pauses instead of ending.
When it comes back the game carries on: missed moves are worked out when possible, and otherwise
play continues in the same game record from what's on screen (a "gap"). A new game starts only
when the starting position is seen steadily after moves have been played."""
from __future__ import annotations

import os
import re
import threading
import time
from collections import OrderedDict
from dataclasses import asdict, dataclass, replace
from pathlib import Path

import numpy as np
from metalmate import mmchess as chess
from PIL import Image
from PySide6.QtCore import QObject, QRect, QTimer, Signal

from . import macos, openings, review, words
from .capture import ScreenGrabber
from .config import (APP_NAME, DB_PATH, DEBUG_DIR, ENGINES_PATH, NOTES, PROFILES_DIR, SNAPSHOT_DIR, Settings,
                     find_stockfish, number)
from .draw import short_eval
from .engine import Analysis, EngineWorker, format_score
from .ending import Ending, last_moves, read_ending, still_there
from .engines import EngineRegistry
from .log import get_logger, log_error
from .overlay import Arrow, screen_scale_for
from .overlay_host import OverlayClient
from .profiles import POOR_MATCH, ProfileStore, mostly_sure, plausibility
from .speech import Speaker, hint_words, move_words
from .storage import GameStore, opponent_from_title
from .tracker import CONFIRM_S, GameTracker, is_continuation
from .vision import (BLANK, MAX_GRID_OFFSET, NOT_A_BOARD, CalibrationError, Features, GridError, calibrate,
                     explain_calibration_failure, extract, find_board, grid_misalignment, highlighted_squares, is_blank,
                     off_by_whole_squares, recognize, refine_grid, shows_board)

TRACE = bool(os.environ.get("METALMATE_TRACE"))  # diagnostic log of every frame and guide update

HIDE_DELAY_MS = 80
RECHECK_MS = 180        # an unexplained frame (a piece mid-move, several quick moves) is looked at again this soon
QUICK_INTERVAL_S = 0.25  # look at least this often while waiting for the opponent's move...
USUAL_INTERVAL_S = 0.5   # ...and all the time, unless the interval was set to more than this (the default)
AWAY_INTERVAL_S = 1.0   # while the window is on another desktop (switching to it is noticed at once anyway)
SMALLEST_BOARD = 150    # points; smaller ones on a page are previews, not where you play
SEARCH_EVERY_S = 2.0    # searching a window for its board takes a moment: wait this long between searches...
SEARCH_AT_MOST_S = 4.0  # ...and a bit longer when the page keeps having none
TEXT_FILE_DELAY_MS = 2500  # a game's text file is written once the moves pause
REMEMBERED = 64         # positions whose finished analysis is kept, for looking back and forth
WINDOW_SETTLE_S = 0.4   # a window that just came into view, moved or resized is read once it's still this long
THUMBNAIL_S = 10.0      # how long a window that only shrank is taken for a Mission Control thumbnail
COVER_READS = 6         # times the words over a covered board are read, looking for the game's result...
COVER_EVERY_S = 0.7     # ...at least this far apart
PAGE_READS = 3          # the same for a page whose title says "Game over"
COVERED_AT_MOST_S = 30  # a board that looks covered for longer just looks different now
RELEARN_AFTER_S = 1.5   # a board that was readable is only learned again after being unreadable this long
STALE_S = 1.5           # unsure of the position this long: clear the arrows rather than show outdated ones
TAKEBACK_PLIES = 6      # moves replaced after a takeback; beyond this it's a new game that starts the same way
AUTO_DEBUG_FRAMES = 5   # frames saved (locally) per session when the board can't be read, for diagnosis
AUTO_DEBUG_KEPT = 20    # ...and how many of those are kept in all
OPPONENT_COLOR = "#f87171"
OTHER_COLORS = ["#60a5fa", "#fbbf24", "#c084fc", "#f472b6"]
PIECE_NAMES = {chess.PAWN: "pawn", chess.KNIGHT: "knight", chess.BISHOP: "bishop",
               chess.ROOK: "rook", chess.QUEEN: "queen", chess.KING: "king"}


@dataclass
class Source:
    kind: str                    # "window" | "screen"
    rel: list | None             # board rect: relative to the window's top-left, or absolute (screen)
    app: str = ""
    title: str = ""
    window_id: int = 0
    pid: int = 0
    profile_id: str | None = None  # the board profile (calibration) used for this source
    win_size: list | None = None   # window size when the board was marked; a change means find it again

    @property
    def name(self) -> str:
        if self.kind != "window":
            return "Screen area"
        return self.title if self.title == macos.PRACTICE_TITLE else self.app

    @property
    def label(self) -> str:
        if self.kind == "window":
            return f"{self.app} — {self.title}" if self.title else self.app
        x, y, w, h = (int(v) for v in self.rel)
        return f"Screen area at ({x}, {y})"

    @property
    def size_text(self) -> str:
        return f"board {int(self.rel[2])}×{int(self.rel[3])}" if self.rel else "board found when visible"

    def same_place(self, other: "Source") -> bool:
        if self.kind != other.kind:
            return False
        if self.kind == "window":
            return self.app == other.app and self.title == other.title
        return [round(v) for v in self.rel] == [round(v) for v in other.rel]

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict | None) -> "Source | None":
        """A source from the settings file; None if it doesn't describe one."""
        if not isinstance(d, dict):
            return None

        def numbers(value, count: int) -> list | None:
            ok = isinstance(value, (list, tuple)) and len(value) == count
            out = [number(v, -1e5, 1e5) for v in value] if ok else [None]
            return None if None in out else out

        kind, rel, size = d.get("kind"), numbers(d.get("rel"), 4), numbers(d.get("win_size"), 2)
        if rel is not None and min(rel[2:]) < 16:
            rel = None
        if kind != "window" and (kind != "screen" or rel is None):
            return None
        text = {k: d[k] if isinstance(d.get(k), str) else "" for k in ("app", "title", "profile_id")}
        ids = {k: int(number(d.get(k), 0, 1 << 31) or 0) for k in ("window_id", "pid")}
        return cls(kind, rel, text["app"], text["title"], ids["window_id"], ids["pid"], text["profile_id"] or None, size)


# Page titles of live games against people: chess.com's play page, and Lichess games whose opponent
# isn't its computer. MetalMate is for bots, practice and analysis, so it stays off there.
_LIVE_GAME = re.compile(r"2 Player Chess - Chess\.com|"
                        r"^(Your turn|Waiting for opponent) - Play (?!Stockfish level).*lichess\.org")


# What sites put in front of a page's title while a game goes on: "(2) " for messages, and whose turn it is.
_TITLE_NEWS = re.compile(r"^(\(\d+\)\s*)?((Your turn|Waiting for opponent|(?P<over>Game over))\s+-\s+)?", re.I)


def page_of(title: str) -> str:
    """A page's title without what changes on it during a game."""
    return _TITLE_NEWS.sub("", title or "")


def says_over(title: str) -> bool:
    """Whether a page's title says that its game is over, as on Lichess. How it ended stands beside the board."""
    return _TITLE_NEWS.match(title or "")["over"] is not None


LIVE_GAME_TEXT = ("This page is for live games against people, so MetalMate is paused here. "
                  "It works in bot games, practice and analysis.")


def live_game_page(title: str) -> bool:
    return bool(_LIVE_GAME.search(title or ""))


def color_name(color: chess.Color) -> str:
    return "White" if color == chess.WHITE else "Black"


class LiveSession(QObject):
    running_changed = Signal(bool)
    position_changed = Signal()
    analysis_changed = Signal()
    status_changed = Signal(str, str)      # text, level (info | ok | warn | error)
    source_changed = Signal()
    library_changed = Signal()
    profiles_changed = Signal()            # board profiles (calibrations)
    engines_changed = Signal()             # installed engines / engine profiles / active profile
    engine_changed = Signal()              # engine status (running, error)
    view_changed = Signal()                # guides / hint / eval / lines / voice toggled
    notice = Signal(str)                   # something the user should know that isn't about this moment
    _cover_read = Signal(int, object, object)  # (game, its record, Ending or None), from the thread that read it

    def __init__(self, settings: Settings) -> None:
        super().__init__()
        self.settings = settings
        self.log = get_logger()
        self.profiles = ProfileStore(PROFILES_DIR)
        self.store = GameStore(DB_PATH, SNAPSHOT_DIR, on_trouble=self._store_trouble)
        self.engines = EngineRegistry(ENGINES_PATH)
        self._ensure_engine()
        self.grabber = ScreenGrabber()
        self._board_camera, self._window_camera = macos.Camera(), macos.Camera()
        self.tracker = GameTracker(confirm=True)  # a new position must show in two screenshots
        self.overlay = OverlayClient()  # drawn by a helper process so it can sit over full-screen apps
        self.overlay.setWindowOpacity(settings.overlay_opacity)
        self.speaker = Speaker(settings)
        self.speaker.speaking_changed.connect(lambda _: self.view_changed.emit())
        self.engine = EngineWorker()
        self.engine.finished.connect(self._on_analysis)
        self.engine.failed.connect(self._on_engine_failed)
        self.engine.ready.connect(self._on_engine_ready)
        self.engine_ok: bool | None = None
        self.engine_text = "Starts when you watch"
        self.engine_name = ""            # what the running engine calls itself
        self._apply_engine()

        self.timer = QTimer(self)
        self.timer.timeout.connect(self.tick)
        self._text_timer = QTimer(self)            # writes the game's text file once the moves pause
        self._text_timer.setSingleShot(True)
        self._text_timer.timeout.connect(self._write_pending_text)
        self._text_due: int | None = None
        self.source = Source.from_dict(settings.source)
        self.white_bottom = settings.white_bottom
        self.guides_visible = settings.guides_mode == "always"  # switched on (or pinned)
        self.peeking = False                                     # guide key held down right now
        self._guides_mode = settings.guides_mode
        self.hint_mode = False
        self.analysis: Analysis | None = None
        self.last_img = None
        self.last_rec = None
        self._read_with = None      # the board profile last_rec was read with
        self._features: tuple = (None, None)   # (picture, what extract() made of it)
        self._tried: dict[str, tuple] = {}     # what was already tried on which picture (see _first_time)
        self._reason: tuple = (None, None)     # (picture, why it can't be learned from)
        self._known: OrderedDict = OrderedDict()  # finished analyses by position
        self._asked = None          # the settings the current analysis was made with
        self._activity = None       # keeps macOS from slowing us down while watching
        self._away = False          # the window is on another desktop, or closed
        self.board_rect = QRect()
        self.window_title = ""
        self.status_text, self.status_level = (
            (f"Ready to watch {self.source.name}. Press Start when your game is on screen.", "info") if self.source
            else ("Pick a window to watch to get started.", "info"))
        self._busy = False
        self._recheck_queued = False
        self._unsure_since: float | None = None   # when the screen stopped matching the tracked game
        self._stale_cleared = False                # arrows cleared because they'd be outdated
        self._detect_backoff = SEARCH_EVERY_S      # seconds between searches for a board that "moved"
        self._same_spot_finds = 0                  # searches that found the board where it already was
        self._debug_saved = 0
        self._covered = False
        self._last_detect = 0.0
        self._last_relearn = 0.0                   # when a known-but-unreadable board was last re-learned
        self._last_pick = 0.0                      # when the saved boards were last tried on this one
        self._last_nudge = 0.0                     # when the board's spot was last fine-tuned
        self._window_seen: tuple | None = None     # the watched window: (id, x, y, w, h, on screen)...
        self._window_since = 0.0                   # ...and since when it's been like that
        self._trace_frames = 0
        self._steady_thumb, self._steady_t = None, 0.0  # last look, to learn boards only when they're still
        self._read_well = None      # the board profile that has read this board without trouble...
        self._trouble_since: float | None = None   # ...and since when it can't
        self._board_lost = False    # the marked area stopped looking like a board: find it again
        self._spots: OrderedDict = OrderedDict()  # page title -> (window size, board rect) where it was read
        self._lost_frames = 0
        self._absent_frames = 0     # frames with no legal-looking board in view
        self.board_absent = False   # paused: the board isn't in view (another tab?)
        self._start_frames = 0      # consecutive frames showing the starting position
        self._away_seen = ("", 0)   # (placement, frames) of something unexplained seen on another tab
        self._away_boards: set[str] = set()   # positions that stood still for a moment there
        self._flashing = False
        self._attention_shown = ""
        self.last_calibration: tuple[str | None, object] = (None, None)  # (failure kind, screenshot)
        self._token = 0
        self._token_ply: dict[int, tuple[int, int]] = {}
        self._announced = -1
        # Recording. A game record can span several "segments" separated by gaps; plies keep
        # counting across them.
        self._game_key = 0              # changes for every new game (evals are keyed by it)
        self.game_id: int | None = None
        self._over_id: int | None = None  # this game's record, once the game ended on the board
        self.segment_start_fen = chess.STARTING_FEN
        self.segment_mid_game = False
        self._ply_base = 0              # plies recorded before the current segment
        self._segment = 0               # current segment number in the game record
        self._past_movers: dict[int, bool] = {}  # who played each ply in earlier segments
        self.history: list[str] = []    # SAN of every move in this game (all segments)
        self.gap_plies: set[int] = set()
        self.engine_marks: dict[int, str] = {}   # ply -> engine label when it changed
        self.evals: dict[int, float] = {}        # ply -> white-POV cp, for the live graph
        self._raw_evals: dict[int, tuple] = {}   # ply -> (cp, mate, best, depth, engine), flushed into the DB
        self._game_title = ""
        self.ending: Ending | None = None        # how the site says the game ended, when the board doesn't show it
        self._seen_since_end = False             # whether the board was readable again after that
        self._glimpse: tuple = (None, [], 0.0)   # a reading of part of the board, the last moves in it, since when
        self._plain_usually: tuple = (None, 0)   # a profile, and how many squares show plainly with it
        self._covered_since: float | None = None
        self._cover_reads, self._cover_at, self._cover_busy = 0, 0.0, False
        self._page_reads = 0
        self._cover_read.connect(self._on_cover_read)
        self._reader_prepared = False
        for note in [*NOTES, *self.profiles.notes, *self.store.notes, *self.engines.notes]:
            self.log.warning(note)
        NOTES.clear()
        self.log.info("session start; screen recording allowed=%s; source=%s; engine profile=%s",
                      macos.screen_capture_allowed(), self.source.name if self.source else None,
                      self.engine_profile.name if self.engine_profile else None)
        self._view_changes = macos.on_view_change(self.look_now)

    # ------------------------------------------------------------ engines

    def _ensure_engine(self) -> None:
        s = self.settings
        path = s.stockfish_path if s.stockfish_path and Path(s.stockfish_path).exists() else find_stockfish()
        self.engines.repair(path)
        made = self.engines.ensure_defaults(path)
        # Older builds shipped an engine inside the app; it's gone, so forget it (Stockfish takes over).
        self.engines.forget_bundled()
        if made and not self.engines.profile(s.active_engine_profile):
            s.active_engine_profile = made
            # carry over older think-time/threads settings into the balanced profile
            prof = self.engines.profile(made)
            if s.think_time_s and abs(s.think_time_s - 0.5) > 1e-6:
                prof.think_time = s.think_time_s
            prof.threads, prof.hash_mb = s.threads or prof.threads, s.hash_mb or prof.hash_mb
            self.engines.update_profile(prof)
            s.save()
        self._use_working_engine()

    def _use_working_engine(self) -> bool:
        """If the engine in use isn't there any more (uninstalled, moved), switch to one that is."""
        current = self.engines.profile(self.settings.active_engine_profile)
        info = self.engines.engine(current.engine_id) if current else None
        if info is not None and info.available:
            return False
        profiles = self.engines.profiles()
        usable = [p for p in profiles if self.engines.engine(p.engine_id).available]
        better = next(iter(usable or (profiles if current is None else [])), None)
        if better is None or better.id == self.settings.active_engine_profile:
            return False
        self.settings.active_engine_profile = better.id
        self.settings.save()
        self.log.info("engine profile “%s” is used from now on", better.name)
        return True

    @property
    def engine_profile(self):
        return self.engines.profile(self.settings.active_engine_profile)

    @property
    def engine_label(self) -> str:
        prof = self.engine_profile
        return prof.name if prof else "No engine"

    def _apply_engine(self) -> None:
        cfg, prof, info = self.engines.config_for(self.settings.active_engine_profile)
        self.engine.configure(cfg)
        if cfg is None:
            self.engine_ok, self.engine_text = False, "No engine set up. Add one under Engines."
        elif self.engine_ok is False:
            # A (new) engine is set up: the old problem no longer applies. If this one fails too,
            # it says so as soon as it's asked to analyse.
            self.engine_ok, self.engine_text = None, ""

    def set_engine_profile(self, profile_id: str) -> None:
        """Switch engine (profile) any time, even mid-game: the new engine gets the whole game."""
        prof = self.engines.profile(profile_id)
        if prof is None or profile_id == self.settings.active_engine_profile:
            return
        self.settings.active_engine_profile = profile_id
        self.settings.save()
        self._apply_engine()
        self.engine_ok, self.engine_text = None, f"Switching to {prof.name}…"
        info = self.engines.engine(prof.engine_id)
        label = prof.name + (f" ({info.uci_name})" if info and info.uci_name else "")
        ply = self.current_ply()
        self.engine_marks[ply] = prof.name
        if self.game_id is not None:
            self.store.add_event(self.game_id, ply, "engine", label)
        self.log.info("engine switched to %s at ply %d", label, ply)
        self.set_status(f"Now using {prof.name}." + (" It has the whole game so far." if ply else ""), "ok")
        self.engines_changed.emit()
        self.engine_changed.emit()
        if self.running or self.tracker.board.move_stack:
            self._position_changed()

    def engines_edited(self) -> None:
        """Engines or profiles were added/removed/edited on the Engines page."""
        if not self.engines.profile(self.settings.active_engine_profile):
            profiles = self.engines.profiles()
            self.settings.active_engine_profile = profiles[0].id if profiles else ""
            self.settings.save()
        self._apply_engine()
        self.engines_changed.emit()
        if self.running:
            self._position_changed()

    # ------------------------------------------------------------ properties

    @property
    def running(self) -> bool:
        return self.timer.isActive()

    @property
    def profile_id(self) -> str | None:
        return self.source.profile_id if self.source else None

    @property
    def profile(self):
        return self.profiles.load(self.profile_id)

    def my_color(self) -> chess.Color:
        if self.settings.my_color == "white":
            return chess.WHITE
        if self.settings.my_color == "black":
            return chess.BLACK
        return chess.WHITE if self.white_bottom else chess.BLACK

    def suggest_now(self, board: chess.Board | None = None) -> bool:
        board = board or self.tracker.board
        return self.settings.suggest_for == "both" or board.turn == self.my_color()

    def current_ply(self) -> int:
        return self._ply_base + len(self.tracker.board.move_stack)

    def marks(self) -> dict[int, str]:
        movers = self._movers()
        return review.marks(self.evals, self.current_ply(), chess.WHITE, movers, self.gap_plies)

    def _movers(self) -> dict[int, bool]:
        """Who played each ply of this game (from the tracked boards)."""
        out = dict(self._past_movers)
        board = self.tracker.board.copy()
        for i in range(len(board.move_stack), 0, -1):
            board.pop()
            out[self._ply_base + i] = board.turn
        return out

    # ---------------------------------------------------------------- status

    def set_status(self, text: str, level: str = "info") -> None:
        if (text, level) != (self.status_text, self.status_level):
            self.status_text, self.status_level = text, level
            if self.source is not None:  # a window's title is private: the log gets only the app's name
                text = text.replace(self.source.label, self.source.name)
            self.log.info("status [%s] %s", level, text)
            text = self.status_text
            self.status_changed.emit(text, level)

    def _on_engine_ready(self, name: str) -> None:
        self.engine_ok, self.engine_name = True, name
        self.engine_text = f"{self.engine_label} · {name}"
        self.engine_changed.emit()

    def _on_engine_failed(self, message: str) -> None:
        if self.engines.repair(find_stockfish()) or self._use_working_engine():
            self._apply_engine()
            self.set_status(f"The engine wasn't there any more. Now using {self.engine_label}.", "warn")
            self.engines_changed.emit()
            self._position_changed()
            return
        self.engine_ok, self.engine_text = False, message
        self.engine_changed.emit()
        self.set_status(message, "error")
        self.overlay.clear(f"Engine problem: see {APP_NAME}")

    # --------------------------------------------------------------- sources

    def set_source(self, source: Source) -> None:
        if self.source is not None and not self.source.same_place(source):
            self._finish_record()
        self.source = source
        if source.profile_id is None:
            # Reuse the calibration last used with this window/app, if any.
            for d in self.settings.recent_sources:
                prev = Source.from_dict(d)
                if prev and prev.same_place(source) and self.profiles.get(prev.profile_id):
                    source.profile_id = prev.profile_id
                    break
        self._save_source()
        self.board_rect = QRect()
        self.source_changed.emit()
        if source.rel is None:
            self.set_status(f"Switch to {source.app}: the board will be found automatically once it's visible.", "info")
        else:
            self.set_status(f"Watching {source.label}." if self.running else f"Ready: {source.label}. Press Start.", "ok")
        if self.running:
            self.tick()

    def set_profile(self, profile_id: str | None) -> None:
        if self.source is None:
            return
        self.source.profile_id = profile_id
        self._save_source()
        self.source_changed.emit()

    def _save_source(self) -> None:
        if self.source is None:
            return
        d = self.source.to_dict()
        self.settings.source = d
        recents = [r for r in self.settings.recent_sources
                   if not (Source.from_dict(r) and Source.from_dict(r).same_place(self.source))]
        self.settings.recent_sources = [d] + recents[:7]
        self.settings.save()

    def resolve(self) -> tuple[QRect | None, str]:
        """Where the board is on screen right now, or why it can't be seen."""
        s = self.source
        if s is None:
            return None, "Pick a window or screen area to watch."
        self._away = False
        if s.kind == "screen":
            if live_game_page(macos.title_at(s.rel)):
                return None, LIVE_GAME_TEXT
            return QRect(*(round(v) for v in s.rel)), ""
        info = macos.window_info(s.window_id) if s.window_id else None
        if info is not None and info.app != s.app and info.pid != s.pid:
            info = None  # window numbers are handed out again after a restart: this one is another app's
        if info is None:
            info = macos.find_window(s.app, s.title)
            if info is None:
                self._away = True
                return None, f"Can't find the {s.app} window. Is it open?"
            s.window_id, s.pid = info.id, info.pid
            self._save_source()
        if info.title != self.window_title:  # another page: its board may be somewhere else
            self.window_title = info.title
            self._last_detect, self._detect_backoff = 0.0, SEARCH_EVERY_S
            size, rel = self._spots.get(page_of(info.title), (None, None))
            if size == [info.w, info.h]:  # a page we've read before, say the game's own tab: same place as then
                s.rel, self._board_lost, self._lost_frames = list(rel), False, 0
        if live_game_page(info.title):
            return None, LIVE_GAME_TEXT
        moving = self._window_moving(info)
        if not info.onscreen:
            self._away = True
            return None, (f"Waiting for {s.app}: switch to the desktop it's on (full-screen apps count). "
                          "The guides will appear there.")
        if moving:
            self._recheck_soon()
            return None, f"{s.app} is coming into view…"
        if s.rel is not None and s.win_size is None:
            s.win_size = [info.w, info.h]
        resized = s.win_size is not None and (abs(info.w - s.win_size[0]) > 2 or abs(info.h - s.win_size[1]) > 2)
        if (s.rel is None or resized or self._board_lost) and not self._detect_board(info):
            return None, f"Looking for the chessboard in {s.app}…"
        x, y, w, h = s.rel
        return QRect(round(info.x + x), round(info.y + y), round(w), round(h)), ""

    def _window_moving(self, info: macos.WindowInfo) -> bool:
        """Whether the window is still arriving: switching desktops, Mission Control, moving, resizing.
        Its picture is stretched or half drawn then, and a board found in it would be in the wrong place."""
        now = time.monotonic()
        seen = (info.id, info.x, info.y, info.w, info.h, info.onscreen)
        if seen != self._window_seen:
            first = self._window_seen is None or self._window_seen[0] != info.id
            self._window_seen, self._window_since = seen, 0.0 if first else now
            self._last_pick = self._last_relearn = self._last_detect = 0.0  # a new look at it: no waiting
        still = now - self._window_since
        if info.w < 320 or info.h < 240:  # no chess window is this small: a Mission Control thumbnail
            return True
        size = self.source.win_size
        if size and info.w < 0.9 * size[0] and abs(info.w / size[0] - info.h / size[1]) < 0.015 \
                and still < THUMBNAIL_S:
            return True
        return still < WINDOW_SETTLE_S

    def _fine_tune(self, img, fit: float) -> None:
        """The board is read, but not with full certainty: line the crop up with the squares exactly."""
        if fit > 2.5 or self.source.kind != "window" or time.monotonic() - self._last_nudge < 2.0 \
                or not self._first_time("fine-tune", img):
            return
        self._last_nudge = time.monotonic()
        h, w = img.shape[:2]
        grid = refine_grid(img, 0, 0, w, h)
        if grid is None:
            return
        x, y, gw, gh = grid
        if 0.008 < max(abs(x), abs(y), abs(gw - w), abs(gh - h)) / (w / 8) <= MAX_GRID_OFFSET:
            f, rel = self.source.rel[2] / w, self.source.rel
            self.source.rel = [rel[0] + x * f, rel[1] + y * f, gw * f, gh * f]

    def _check_still_lined_up(self, img) -> None:
        """An unreadable board whose squares no longer line up with where we look has moved on the
        page (sites move the board when a game starts, a banner appears, the window is resized...).
        Look for it straight away rather than after several frames and the usual pause between searches."""
        if self.source is None or self.source.kind != "window" or self._board_lost \
                or not self._first_time("line up", img):
            return
        off = grid_misalignment(img)
        if off is None or off <= MAX_GRID_OFFSET:
            off = 1.0 if off_by_whole_squares(img) else 0.0
        if off > MAX_GRID_OFFSET:
            self.log.info("board no longer lined up (off by %.2f of a square): looking for it again", off)
            self._board_lost = True
            self._same_spot_finds, self._detect_backoff, self._last_detect = 0, SEARCH_EVERY_S, 0.0

    def _note_lost(self, lost: bool) -> None:
        """Whether this look at the board's spot showed the board. After a few without it the whole window
        is searched: sites move their board when a game starts, and every page has it somewhere else."""
        if self.source is None or self.source.kind != "window":
            return
        if not lost:
            self._lost_frames, self._board_lost = 0, False
            if self.source.rel is not None and self.source.win_size is not None:
                page = page_of(self.window_title)
                self._spots[page] = (list(self.source.win_size), list(self.source.rel))
                self._spots.move_to_end(page)
                while len(self._spots) > 24:
                    self._spots.popitem(last=False)
            return
        self._lost_frames += 1
        if self._lost_frames >= 4 and not self._board_lost:
            self.log.info("board seems to have moved; looking for it again")
            self._board_lost = True

    def _detect_board(self, info: macos.WindowInfo) -> bool:
        """Find the board inside a window picked while it wasn't visible (at most every 2 s; less often
        when searches keep finding it exactly where it was, i.e. it didn't move: then the pieces just
        can't be read, and searching again won't help)."""
        # Searching is slow; in between, and when it finds nothing, keep looking at the last known spot. But
        # not for a board we've never read: whatever shows there now isn't worth a word.
        fallback = self.source.rel is not None and (self.profile is not None or not self._board_lost)
        if time.monotonic() - self._last_detect < self._detect_backoff:
            return fallback
        self._last_detect = time.monotonic()
        img = self._window_camera.window(info.id, small=True)
        # A page that hasn't changed since the last search still has no board on it.
        new = img is not None and self._first_time("search", img)
        found = find_board(img, SMALLEST_BOARD * img.shape[1] / info.w) if new else None
        if TRACE:
            self.log.info("trace search: %s picture, %s", "no" if img is None else "new" if new else "the same",
                          "found a board" if found else "nothing found")
        if found is None:
            self._detect_backoff = min(SEARCH_AT_MOST_S, 1.25 * self._detect_backoff)
            return fallback
        self._tried.pop("search", None)  # a found board may have to be found again
        f = info.w / img.shape[1]
        rel = [v * f for v in found]
        same_spot = self.source.rel is not None and max(abs(a - b) for a, b in zip(rel, self.source.rel)) < 6
        self.source.rel = rel
        self.source.win_size = [info.w, info.h]
        self._board_lost = False
        self._lost_frames = 0
        if same_spot:
            self._same_spot_finds += 1
            self._detect_backoff = min(30.0, SEARCH_EVERY_S * 2 ** self._same_spot_finds)
            self.log.info("board found where it already was (%d times); next search in %.0f s",
                          self._same_spot_finds, self._detect_backoff)
            if self._same_spot_finds >= 2:
                self.set_status("I can see the board but can't read the pieces. If its look changed (piece set, "
                                "colours, size), show the starting position or press Calibrate.", "warn")
            return True
        self._same_spot_finds, self._detect_backoff = 0, SEARCH_EVERY_S
        self.log.info("board located in %s at %s (window %dx%d)", self.source.app,
                      [round(v) for v in self.source.rel], info.w, info.h)
        self._save_source()
        self.source_changed.emit()
        self.set_status(f"Found the board in {self.source.app}.", "ok")
        return True

    # --------------------------------------------------------------- capture

    def _grab(self, rect: QRect):
        if self.source is not None and self.source.kind == "window":
            return self._board_camera.window(self.source.window_id, (rect.x(), rect.y(), rect.width(), rect.height()))
        return self.grabber.grab(rect.x(), rect.y(), rect.width(), rect.height(), screen_scale_for(rect))

    def _first_time(self, what: str, img) -> bool:
        """Whether `what` is tried on this picture for the first time. The camera gives the same picture
        again while nothing changes, and what failed on it once fails again (unless a board was learned)."""
        before, version = self._tried.get(what, (None, None))
        self._tried[what] = (img, self.profiles.version)
        return before is not img or version != self.profiles.version

    def _extract(self, img) -> Features:
        """extract(), once per picture however many questions are asked about it."""
        if self._features[0] is not img:
            self._features = (img, extract(img))
        return self._features[1]

    def _capture(self, rect: QRect, callback, force_hide: bool = False, after=None, on_blank=None) -> None:
        """Screenshot the board, call callback(img), then after(). Window sources are captured on
        their own (our overlay is never in the picture); screen areas need the overlay hidden."""
        hide = (self.source is not None and self.source.kind == "screen" and self.overlay.isVisible()
                and (force_hide or self.settings.hide_overlay_on_capture))
        if hide:
            self.overlay.setWindowOpacity(0.0)

        def run() -> None:
            try:
                img = None
                try:
                    img = self._grab(rect)
                except Exception as exc:
                    self.set_status(f"Screenshot failed: {exc}", "error")
                finally:
                    if hide:
                        self.overlay.setWindowOpacity(self.settings.overlay_opacity)
                if img is None:
                    if not macos.screen_capture_allowed():
                        self.set_status(f"{APP_NAME} needs Screen Recording permission (see Settings).", "error")
                elif img.size and is_blank(img) and macos.screen_capture_allowed():
                    # A window that's hidden (e.g. full-screen Safari on another desktop) or hasn't drawn
                    # yet comes back as a flat frame. That's not a permission problem: wait for it.
                    if on_blank:
                        on_blank()
                    else:
                        self._note_lost(True)  # or an empty part of another page
                        self.set_status(f"Waiting for {self.source.name if self.source else 'the board'} to "
                                        "be on screen.", "info")
                elif img.size:
                    callback(img)
            finally:
                if after:
                    after()

        if hide:
            QTimer.singleShot(HIDE_DELAY_MS, run)
        else:
            run()

    # ------------------------------------------------------------- the loop

    def start(self) -> bool:
        if self.running:
            return True
        if not macos.screen_capture_allowed():
            macos.request_screen_capture()
            self.set_status(f"Allow {APP_NAME} under Screen Recording in System Settings, then relaunch it.", "error")
            return False
        if self.source is None:
            self.set_status("Pick a window or screen area to watch first.", "error")
            return False
        rect, why = self.resolve()
        if rect is not None and self.profile is None:
            img = self._grab(rect)
            picked = self.profiles.pick_best(img, self._extract(img)) if img is not None else None
            if picked is not None:
                self.set_profile(picked[0])
        if rect is not None:
            self.board_rect = rect
            self.overlay.set_board(rect, self.white_bottom)
        self._activity = self._activity or macos.begin_watching("Following your chess game")
        self.timer.start(self._interval_ms())
        self.running_changed.emit(True)
        if rect is None:
            self.set_status(why, "info")
        elif self.profile is None:
            self.set_status("Watching. Show the starting position once and I'll learn this board by itself.", "info")
        else:
            self.set_status(f"Watching {self.source.label}.", "ok")
            if self.settings.guides_mode != "always":
                QTimer.singleShot(1500, self.peek_hint)
        self.log.info("start watching %s (board=%s, visible=%s)", self.source.name, self.profile_id, rect is not None)
        self._position_changed()
        self.tick()
        return True

    def stop(self) -> None:
        self.timer.stop()
        macos.end_watching(self._activity)
        self._activity = None
        self._write_pending_text()
        self.overlay.hide()
        self.speaker.stop()
        self.running_changed.emit(False)
        self.set_status("Stopped. Press Start to keep watching.", "info")

    def toggle_running(self) -> None:
        self.stop() if self.running else self.start()

    def update_interval(self) -> None:
        if self.running:
            self.timer.setInterval(self._interval_ms())

    def _interval_ms(self) -> int:
        """The user's capture interval, but faster while the opponent is to move: that's when the
        guides are needed as soon as possible. During your own turn nothing changes until you move, but
        unless you chose a long interval it looks as often then too: a look at an unchanged board costs
        next to nothing, and a winning move is soon covered by the site's "You won!"."""
        seconds = self.settings.interval_s
        waiting = self.tracker.board.turn != self.my_color() and self.settings.suggest_for == "me"
        if self._away:
            seconds = max(seconds, AWAY_INTERVAL_S)
        elif self.board_absent or self._board_lost:  # some other page, maybe with a video on it
            seconds = max(seconds, USUAL_INTERVAL_S)
        elif waiting or seconds <= USUAL_INTERVAL_S:
            seconds = min(seconds, QUICK_INTERVAL_S)
        return int(seconds * 1000)

    def attention(self) -> str:
        """A message that should appear on the board even while the guides are hidden."""
        if self.running and not self.board_rect.isEmpty() and self.profile is None:
            return "Start a new game: I need to see the starting position once to learn this board"
        return ""

    def _sync_overlay(self) -> None:
        board_ok = (self.running and not self.board_rect.isEmpty() and not self.board_absent
                    and not (self._covered and self.settings.hide_when_covered))
        note = self.attention() if board_ok else ""
        if note != self._attention_shown and not self._flashing:
            self._attention_shown = note
            self.overlay.flash_outline(bool(note))
            if note:
                self.overlay.clear(note)
            else:
                self.overlay.clear()
                self.refresh_overlay()
        visible = board_ok and (self.guides_visible or self.peeking or bool(note) or self._flashing)
        if visible and not self.overlay.isVisible():
            self.overlay.show()
        elif not visible and self.overlay.isVisible():
            self.overlay.hide()

    def _recheck_soon(self) -> None:
        """Look again shortly instead of waiting a whole interval: most unexplained frames are a piece
        caught mid-move or a burst of quick moves, and the next look settles it."""
        if self._recheck_queued or not self.running:
            return
        self._recheck_queued = True

        def again() -> None:
            self._recheck_queued = False
            self.tick()

        QTimer.singleShot(RECHECK_MS, again)

    def _mark_unsure(self) -> None:
        """The screen doesn't match the tracked game. After STALE_S the arrows go: they'd be for a
        position that's no longer on the board."""
        now = time.monotonic()
        if self._unsure_since is None:
            self._unsure_since = now
        elif not self._stale_cleared and now - self._unsure_since >= STALE_S:
            self._stale_cleared = True
            self.overlay.clear("Catching up…")
            if TRACE:
                self.log.info("trace guides cleared: unsure for %.1f s", now - self._unsure_since)

    def _mark_sure(self) -> None:
        self._unsure_since = None
        if self._stale_cleared:
            self._stale_cleared = False
            self.refresh_overlay()

    def look_now(self) -> None:
        """You switched desktops or apps: see right away whether the board is there."""
        if self.running and self.source is not None and self.source.kind == "window":
            self.tick()
            for ms in (150, 400):  # macOS may tell us before the window is there
                QTimer.singleShot(ms, self.tick)

    def tick(self) -> None:
        """One look at the board. Whatever goes wrong in it is logged, and the next look comes as usual."""
        if self._busy or not self.running:
            return
        try:
            self._tick()
        except Exception as exc:
            self._busy = False
            log_error("looking at the board", exc)
            self.set_status("Something went wrong while looking at the board. Trying again…", "warn")

    def _tick(self) -> None:
        rect, why = self.resolve()
        if rect is None:
            self._covered = False
            self.board_rect = QRect()
            self._sync_overlay()
            if why == LIVE_GAME_TEXT:
                self.speaker.stop()
            self.set_status(why, "info")
            if self.timer.interval() != self._interval_ms():
                self.timer.setInterval(self._interval_ms())
            return
        if rect != self.board_rect:
            self.board_rect = rect
            self.overlay.set_board(rect, self.white_bottom)
        if self.source.kind == "window":
            area = (rect.x(), rect.y(), rect.width(), rect.height())
            frac, who = macos.covering(self.source.window_id, area, self.source.pid)
            covered = frac > 0.15
            if covered != self._covered:
                self.log.info("board %s%s", "covered by " if covered else "uncovered", who if covered else "")
            self._covered = covered
        self._sync_overlay()
        self._busy = True
        self._capture(rect, self._process, after=self._after_tick)

    def _after_tick(self) -> None:
        self._busy = False
        if self.running and self.timer.interval() != self._interval_ms():
            self.timer.setInterval(self._interval_ms())
        self._sync_overlay()

    def _process(self, img) -> None:
        seen, self.last_img = img is self.last_img, img
        profile = self.profile
        if profile is None:
            if self._try_saved_boards(img):
                self._recheck_soon()
            elif self._steady(img):
                self._learn_board(img, quiet=True)
            else:
                self._recheck_soon()
            return
        if seen and self._read_with is profile and self.last_rec is not None:
            rec = self.last_rec  # nothing on the board has changed since the last look
        else:
            rec = recognize(img, profile, self._extract(img))
        self.last_rec, self._read_with = rec, profile

        fit = plausibility(rec)
        # All 32 pieces at home but read as something else: that's the starting position seen with the
        # wrong piece shapes (another site's, say).
        misread_start = rec.starting_squares() and rec.start_orientation() is None
        if fit is not None and fit >= POOR_MATCH and not misread_start:
            self._read_well, self._trouble_since = profile, None
        elif self._trouble_since is None:
            self._trouble_since = time.monotonic()
        if misread_start and self._relearn_if_start(img):
            return
        # No legal-looking board in view: another tab, a popup, a page loading. Pause, don't end.
        # A reading that fits badly is no better: those are other piece shapes than the ones we know.
        if fit is None or fit < POOR_MATCH:
            over = self.how_it_ended() is not None
            if not over and self._look_for_the_end(rec, img, read=self._absent_frames >= 1):
                return
            if self._relearn_if_start(img):
                return
            if self._try_saved_boards(img):
                self._recheck_soon()
                return
            self._check_still_lined_up(img)
            self._mark_unsure()
            same_page = page_of(self.window_title) == page_of(self._game_title)
            if TRACE and same_page and self._absent_frames < 8:
                self._keep_trace_frame(img, "covered")
            # Only ever keep pictures of a board: other pages are none of our business.
            if self._absent_frames == 2 and self._debug_saved < AUTO_DEBUG_FRAMES and shows_board(img) and \
                    (not self._game_title or same_page):
                self._debug_saved += 1
                try:
                    self.log.info("unreadable board saved for diagnosis: %s", self.save_debug_snapshot(auto=True))
                except Exception as exc:
                    log_error("saving a picture for diagnosis", exc)
            self._absent_frames += 1
            if self._absent_frames >= 2 and not self.board_absent:
                self.board_absent = True
                self.speaker.stop()
                # (Which other page it is, is nobody's business, not even the log's.)
                self.log.info("board out of view (%s)", "same page" if same_page else "another page")
                if not over:
                    self.set_status(("Something covers the board." if same_page else "The board isn't in view (another tab?).")
                                    + " Your game is paused and carries on when it's back.", "info")
                self._sync_overlay()
            self._note_lost(True)
            return
        self._fine_tune(img, fit)
        if self.board_absent:
            self.board_absent = False
            self.log.info("board back in view")
            self.set_status("Back to your game.", "ok")
        self._absent_frames = 0
        self._same_spot_finds, self._detect_backoff = 0, SEARCH_EVERY_S

        # Looking at a different page of the same window (another tab)? Then only moves that follow
        # from your game count straight away; anything else must stay on screen for a few seconds.
        away = bool(self._game_title) and self.source.kind == "window" \
            and page_of(self.window_title) != page_of(self._game_title)
        needed = max(2, int(3.0 / max(0.1, self.settings.interval_s))) if away else 2

        orientation = rec.start_orientation()
        if orientation is not None:
            self._note_lost(False)
            played = bool(self.tracker.board.move_stack) or bool(self.history)
            if played or orientation != self.white_bottom:
                self._start_frames += 1
                if self._start_frames < needed:  # a page in transition, or a board on another tab
                    self.set_status("Board is changing…" if not away else
                                    "That tab shows a new game; switching to it in a moment…", "info")
                    return
                self._finish_record()
                self._set_white_bottom(orientation)
                self.tracker.reset()
                self._begin_game(chess.STARTING_FEN, mid_game=False)
                self.set_status(f"New game. You're {color_name(self.my_color())}.", "ok")
                self._position_changed()
            elif self._covered:
                self.set_status("The board is covered by another window, so the guides are hidden.", "warn")
            else:
                self.set_status(f"New game: waiting for the first move. You're {color_name(self.my_color())}.", "ok")
            return
        self._start_frames = 0

        before, latest = self.tracker.board.copy(), self.tracker.latest()
        placement = rec.placement(self.white_bottom)
        seen, frames = self._away_seen
        self._away_seen = (placement, frames + 1 if seen == placement else 1)
        if not away:
            self._away_boards.clear()
        elif self._away_seen[1] == 2:
            self._away_boards.add(placement)
        # A board on another page that just sits there (a puzzle, an old game) is no reason to give up a
        # running game. One where somebody moves is.
        playing = bool(self.history) and not self.tracker.board.is_game_over()
        still = away and playing and len(self._away_boards) < 2
        covered = self._partly_covered(rec)  # pieces under a popup haven't left the board
        allow = (not away or self._away_seen[1] >= needed) and not still and not self._board_lost and not covered
        result = self.tracker.update(placement, fallback_turn=self.my_color(), allow_resync=allow,
                                     highlighted=lambda: highlighted_squares(img, self.white_bottom))
        if result.kind in ("pending", "invalid", "changing"):
            if covered and self.how_it_ended() is None \
                    and self._look_for_the_end(rec, img, read=result.kind != "changing"):
                return
            if result.kind != "changing":
                self._check_still_lined_up(img)  # a board read one column off makes no sense, or worse, some
            self._mark_unsure()
            if not away:
                self._recheck_soon()
        else:
            self._mark_sure()
        if says_over(self.window_title) and self.how_it_ended() is None and self.history and not away \
                and self.source.kind == "window":
            self._read_the_page()
        if TRACE:
            self.log.info("trace frame %s %s seen=%s board=%s", result.kind, " ".join(result.moves), placement,
                          self.tracker.board.board_fen())
            if result.kind in ("pending", "invalid", "resync"):
                self._keep_trace_frame(img, result.kind)
        if result.kind in ("moves", "same", "takeback"):
            self._note_lost(False)
            self._plain_usually, self._cover_reads = (profile, int(rec.clear.sum())), 0
            if result.kind == "same":
                self._seen_since_end = True
        if result.kind == "moves":
            self._moves_seen(result, img)
        elif result.kind == "takeback":
            # Taken back, or only looking back: the record keeps these moves until another one is played.
            del self.history[-result.undone:]
            self.log.info("back %d plies, to ply %d", result.undone, self.current_ply())
            self.set_status(f"Went back {result.undone} move{'s' if result.undone != 1 else ''}. Following from here.",
                            "ok")
            self._position_changed()
        elif result.kind == "resync":
            known = None if away else self._known_part(before, latest, placement)
            if known is not None:
                self._continue_after_gap(known)
                self.set_status("Lost track of a few moves, so I carried on in the same game from what's on screen.",
                                "warn")
            else:
                self._finish_record()
                self._begin_game(self.tracker.board.fen(), mid_game=True)
                self.set_status(f"Picked up a game in progress; guessed {color_name(self.tracker.board.turn)} to "
                                "move. If that's wrong, use Sync.", "warn")
            self._position_changed()
        elif result.kind == "invalid":
            self._note_lost(True)
            self.set_status("What's on screen isn't a legal position. Is something covering the board?", "warn")
        elif result.kind == "pending" and still and self._away_seen[1] >= needed:
            self.set_status("There's another board on this page. Your game is kept; I'll follow this one once a move "
                            "is played on it.", "info")
        elif result.kind == "pending" and covered:
            self.set_status("Something covers the board. Your game carries on when it's gone.", "info")
        elif result.kind == "pending":
            self.set_status("Board is changing…", "info")
        elif result.kind == "changing":
            pass  # waiting for a second screenshot to confirm (a quarter of a second)
        elif self._covered:
            self.set_status("The board is covered by another window, so the guides are hidden.", "warn")
        elif self.how_it_ended() is not None:
            self.set_status(self.ending_text(), "ok")
        elif self.status_level != "error":
            turn = self.tracker.board.turn
            self.set_status("Your move." if turn == self.my_color() else "Waiting for your opponent…", "ok")

    def _keep_trace_frame(self, img, why: str) -> None:
        """Keep a screenshot that couldn't be explained, for diagnosis (only when tracing)."""
        if self._trace_frames < 300:
            self._trace_frames += 1
            folder = DEBUG_DIR.parent / "trace-frames"
            folder.mkdir(exist_ok=True)
            Image.fromarray(img).save(folder / f"{time.strftime('%H%M%S')}-{int(time.time() * 1000) % 1000:03d}-{why}.png")

    def _moves_seen(self, result, img) -> None:
        if result.turn_corrected:
            self._turn_corrected(len(result.moves))
        if result.undone:
            del self.history[-result.undone:]
        self._record_moves(len(result.moves), img, result.redone, result.replaced)
        if self.how_it_ended() is not None:
            self.set_status(self.ending_text(), "ok")
        elif result.undone:
            self.set_status("Put right: it was " + ", ".join(result.moves) + ".", "ok")
        elif result.redone == len(result.moves):
            self.set_status("Forward again in the game.", "ok")
        elif result.filled_gap:
            self.set_status(f"Caught up on {len(result.moves)} moves played while the board was out of view.", "ok")
        else:
            self.set_status("Detected " + ", ".join(result.moves), "ok")
        self._announce_opponent(result.moves[result.redone:])
        self._position_changed()
        self._seen_since_end = True
        self._prepare_reader()

    # ------------------------------------------------------------ the end of a game

    def how_it_ended(self) -> Ending | None:
        """The result of this game, from the board or from what the site said; None while it's going on."""
        outcome = self.tracker.board.outcome()
        if outcome is not None:
            return Ending(outcome.result(), outcome.termination.name.replace("_", " ").title())
        return self.ending

    def ending_text(self) -> str:
        end = self.how_it_ended()
        if end is None:
            return ""
        if end.result == "*":
            return "The game was aborted."
        who = "it's a draw" if end.winner is None else "you won!" if end.winner == self.my_color() else "you lost"
        return f"{end.how}: {who}" + ("" if who.endswith("!") else ".")

    def _look_for_the_end(self, rec, img, read: bool) -> bool:
        """The board of a running game can't be made out, perhaps because it just ended: sites put badges on the
        kings then, and a popup over the board. Finds the last move in what still shows, or (if `read`) the
        result in the site's own words. True if a last move was found: nothing else to do with this picture."""
        board, now = self.tracker.board, time.monotonic()
        if not self.history or not still_there(board, rec, self.white_bottom):
            return False
        seen, moves, since = self._glimpse
        if seen is not rec:
            found = last_moves(board, rec, self.white_bottom)
            self._glimpse = seen, moves, since = rec, found, since if found and found == moves else now
        if moves:
            if now - since >= CONFIRM_S:  # as long as every other move has to be there
                self.log.info("the last move was worked out from the part of the board that shows")
                self._glimpse = (None, [], now)
                self._moves_seen(self.tracker.play(moves), img)
            else:
                self._recheck_soon()
            return True
        if read:
            self._read_what_covers(img)
        return False

    def _partly_covered(self, rec) -> bool:
        """Far fewer squares show plainly than usual on this board: something lies over it. (If that doesn't end,
        it isn't covered; it only looks different now.)"""
        profile, usual = self._plain_usually
        if profile is not self.profile or usual - int(rec.clear.sum()) < 8:
            self._covered_since = None
            return False
        now = time.monotonic()
        if self._covered_since is None:
            self._covered_since = now
        return now - self._covered_since < COVERED_AT_MOST_S

    def _prepare_reader(self) -> None:
        """Reading words takes macOS several seconds the first time ever. Better now than when a game ends."""
        if self._reader_prepared:
            return
        self._reader_prepared = True

        def prepare() -> None:
            try:
                words.prepare()
            except Exception as exc:
                log_error("preparing to read words", exc)

        threading.Thread(target=prepare, name="prepare-reader", daemon=True).start()

    def _read_what_covers(self, img) -> None:
        """Something covers the board of the running game: see whether it says how the game ended. macOS reads
        the words, on this Mac; only the result is kept."""
        now = time.monotonic()
        if self._cover_busy or self._cover_reads >= COVER_READS or now - self._cover_at < COVER_EVERY_S \
                or not self._first_time("words", img):
            return
        self._cover_reads, self._cover_at, self._cover_busy = self._cover_reads + 1, now, True
        self._read_words(img)

    def _read_the_page(self) -> None:
        """The page's title says that the game is over, and the board doesn't show why: read it beside the board."""
        now = time.monotonic()
        if self._cover_busy or self._page_reads >= PAGE_READS or now - self._cover_at < COVER_EVERY_S:
            return
        self._page_reads, self._cover_at = self._page_reads + 1, now
        img = macos.capture_window(self.source.window_id)
        if img is not None:
            self._cover_busy = True
            self._read_words(img, whole_page=True)

    def _read_words(self, img, whole_page: bool = False) -> None:
        game, gid, me, now = self._game_key, self.game_id, self.my_color(), time.monotonic()

        def read() -> None:
            ending = None
            try:
                lines = words.read_words(img)
                ending = read_ending(lines, me, whole_page)
                if TRACE:
                    self.log.info("trace words: %d lines in %.2f s", len(lines), time.monotonic() - now)
            except Exception as exc:
                log_error("reading the words over the board", exc)
            self._cover_read.emit(game, gid, ending)

        threading.Thread(target=read, name="read-words", daemon=True).start()

    def _on_cover_read(self, game: int, gid: int | None, ending: Ending | None) -> None:
        self._cover_busy = False
        if ending is None:
            return
        if game != self._game_key:  # a rematch has begun meanwhile
            g = self.store.game(gid) if gid is not None else None
            if g is not None and g.result == "*":
                self.store.finish_game(gid, ending.result, ending.how)
                self._write_text(gid, now=True)
                self.library_changed.emit()
            return
        if self.how_it_ended() is not None:
            return
        self.log.info("the site says how the game ended: %s, %s", ending.result, ending.how)
        if self.last_rec is not None:
            moves = last_moves(self.tracker.board, self.last_rec, self.white_bottom, ending)
            if moves:
                self._moves_seen(self.tracker.play(moves), self.last_img)
                if self.how_it_ended() is not None:  # now the board tells it
                    return
        self.ending, self._seen_since_end = ending, False
        if self.game_id is not None:
            self.store.finish_game(self.game_id, ending.result, ending.how)
            self._write_text(self.game_id, now=True)
        self._position_changed()
        self.set_status(self.ending_text(), "ok")
        self.library_changed.emit()

    # ------------------------------------------------------------ recording

    def _begin_game(self, fen: str, mid_game: bool) -> None:
        self._game_key += 1
        self.game_id = None
        self._over_id = None
        self.segment_start_fen = fen
        self.segment_mid_game = mid_game
        self._ply_base = 0
        self._segment = 0
        self._past_movers = {}
        self.history = []
        self.gap_plies = set()
        self.engine_marks = {0: self.engine_label}
        self.evals = {}
        self._raw_evals = {}
        self._game_title = self.window_title
        self.ending, self._glimpse, self._cover_reads, self._page_reads = None, (None, [], 0.0), 0, 0

    # Backwards-compatible name used by the self-test and older code paths.
    _begin_segment = _begin_game

    def _known_part(self, before: chess.Board, latest: chess.Board, placement: str) -> chess.Board | None:
        """After a jump to `placement`: the board up to which the record still holds, or None if this is
        another game. `before` is where we were, `latest` includes moves taken back or looked back past."""
        if not self.history and not before.move_stack:
            return None
        ahead = latest.move_stack[len(before.move_stack):]
        if is_continuation(latest, placement):  # only looked back; the game went on from its latest move
            replay = before.copy()
            for move in ahead:
                self.history.append(replay.san(move))
                replay.push(move)
            return latest
        if not is_continuation(before, placement) or len(ahead) > TAKEBACK_PLIES:
            return None
        if ahead:
            self._drop_from(self._ply_base + len(before.move_stack) + 1)
        return before

    def _continue_after_gap(self, before: chess.Board) -> None:
        """Same game, new segment: plies keep counting from where we were. `before` is the board
        as tracked up to the gap."""
        board = before.copy()
        for i in range(len(board.move_stack), 0, -1):
            board.pop()
            self._past_movers[self._ply_base + i] = board.turn
        self._ply_base += len(before.move_stack)
        self.gap_plies.add(self._ply_base + 1)
        if self.game_id is not None:
            saved = self.store.start_segment(self.game_id, self._ply_base + 1, self.tracker.board.fen(), "gap")
            self._segment = saved or self._segment + 1  # (it may be impossible to save right now)
            self.store.add_event(self.game_id, self._ply_base, "gap", "moves not seen")
        self.log.info("gap: continuing the same game at ply %d", self._ply_base + 1)

    def _turn_corrected(self, count: int) -> None:
        """The side to move at the start of this segment was guessed wrong; fix the record."""
        board = self.tracker.board.copy()
        for _ in range(count):
            board.pop()
        self.segment_start_fen = board.fen() if self._segment == 0 else self.segment_start_fen
        if self.game_id is not None:
            self.store.set_segment_start(self.game_id, self._segment, board.fen())
        self.log.info("side to move after the jump corrected to %s", color_name(board.turn))

    def _ensure_game(self) -> int | None:
        if self.game_id is None and self.settings.record_games and self.source is not None:
            color = "white" if self.my_color() == chess.WHITE else "black"
            title = self._game_title or self.window_title
            self.game_id = self.store.create_game(self.source.name, color, self.segment_start_fen,
                                                  self.segment_mid_game, opponent_from_title(title, self.source.app),
                                                  title)
            for ply, label in sorted(self.engine_marks.items()):
                self.store.add_event(self.game_id, ply, "engine", label)
            for ply, raw in self._raw_evals.items():
                self.store.set_eval(self.game_id, ply, *raw)
        return self.game_id

    def _last_moves(self, count: int) -> list[tuple[chess.Move, str, str]]:
        """(move, SAN, FEN after it) for the last `count` moves on the tracked board."""
        board = self.tracker.board
        replay = board.copy()
        for _ in range(count):
            replay.pop()
        out = []
        for move in board.move_stack[len(board.move_stack) - count:]:
            san = replay.san(move)
            replay.push(move)
            out.append((move, san, replay.fen()))
        return out

    def _record_moves(self, count: int, img, redone: int = 0, replaced: int = 0) -> None:
        """Record the last `count` moves. The first `redone` of them are in the record already; the others
        take the place of `replaced` moves that were taken back."""
        board = self.tracker.board
        self.history.extend(san for _, san, _ in self._last_moves(count))
        if not self._game_title:
            self._game_title = self.window_title  # the tab this game is being played on
        count -= redone
        if count == 0:
            return
        if self.ending is not None and self._seen_since_end:  # it goes on after all
            self.ending = None
            if self.game_id is not None:
                self.store.finish_game(self.game_id, "*", "")
        if replaced:
            count = self._replace_moves(count, replaced)
        if self.game_id is None and self.settings.record_games:
            # Recording starts now, maybe late (it was just switched on, or saving failed so far).
            count = len(board.move_stack)
            if self._ply_base:  # and there's a gap behind us: the record starts after it
                self._begin_game(board.root().fen(), mid_game=True)
                self.history = [san for _, san, _ in self._last_moves(count)]
        gid = self._ensure_game()
        if gid is None:
            return
        self.store.add_moves(gid, self.current_ply() - count + 1, self._last_moves(count), self._segment)
        ply = self.current_ply()
        if ply <= 30 and not self.segment_mid_game and not self.gap_plies:
            name = openings.name_for(self.segment_start_fen, list(board.move_stack))
            if name:
                self.store.set_opening(gid, name)
        self._maybe_snapshot(img, ply, final=board.is_game_over())
        self._write_text(gid)
        if board.is_game_over():
            self._finish_record()
        self.library_changed.emit()

    def _replace_moves(self, count: int, replaced: int) -> int:
        """The last `count` moves were played instead of `replaced` moves that were taken back. Makes room
        for them in the record and returns how many of the last moves still have to be recorded."""
        gid = self.game_id if self.game_id is not None else self._over_id
        gone = gid is not None and self.store.game(gid) is None
        if replaced > TAKEBACK_PLIES or gone:
            # Nobody takes back that much. More likely the last game's record was only looked at, or its
            # start went by unseen, and this is a new game that begins the same way. Leave the old one be.
            start = self.tracker.board.root().fen()
            self._begin_game(start, mid_game=start != chess.STARTING_FEN)
            count = len(self.tracker.board.move_stack)
            self.history = [san for _, san, _ in self._last_moves(count)]
            self.log.info("a different game from ply %d on: new record", count)
            return count
        self._drop_from(self.current_ply() - count + 1)
        return count

    def _drop_from(self, ply: int) -> None:
        """The moves from `ply` on were taken back and others were played: forget them."""
        gid = self.game_id if self.game_id is not None else self._over_id
        for known in (self.evals, self._raw_evals):
            for p in [p for p in known if p >= ply]:
                del known[p]
        for token in [t for t, (_, p) in self._token_ply.items() if p >= ply]:
            del self._token_ply[token]  # an answer about a position that never happened
        later = [p for p in self.engine_marks if p >= ply]
        if later:
            label = self.engine_marks[max(later)]
            for p in later:
                del self.engine_marks[p]
            self.engine_marks[ply - 1] = label
        if gid is not None:
            self.game_id = gid  # a finished game (say, checkmate taken back) goes on
            self.store.replace_from(gid, ply)
            if ply <= 30:
                self.store.set_opening(gid, "")
        self.log.info("taken back and replaced from ply %d", ply)

    def _write_text(self, gid: int | None, now: bool = False) -> None:
        """Bring the game's text file up to date, once the moves pause (or right `now`)."""
        if self._text_due not in (None, gid):
            self._write_pending_text()
        self._text_due = gid
        if now:
            self._write_pending_text()
        elif gid is not None:
            self._text_timer.start(TEXT_FILE_DELAY_MS)

    def _write_pending_text(self) -> None:
        self._text_timer.stop()
        gid, self._text_due = self._text_due, None
        if gid is None or not self.settings.save_text_games:
            return
        try:
            self.store.write_text(gid, self.settings.text_dir, self.settings.text_format)
        except Exception as exc:  # e.g. the folder is on a disk that's gone
            log_error("writing the game's text file", exc)

    def _store_trouble(self, message: str) -> None:
        """The game library can't be written (disk full, say). Following the game goes on regardless."""
        self.notice.emit(message)

    def _maybe_snapshot(self, img, ply: int, final: bool = False) -> None:
        mode = self.settings.snapshot_mode
        take = (mode == "every"
                or (mode == "every5" and (ply % 10 == 1 or final))
                or (mode == "ends" and (ply == 1 or final)))
        if take and self.game_id is not None and img is not None:
            self.store.add_snapshot(self.game_id, ply, img, self.settings.snapshot_px, self.settings.snapshot_quality)
            self.store.enforce_cap(self.settings.storage_cap_mb)

    def _finish_record(self) -> None:
        gid, self.game_id = self.game_id, None
        if gid is None:
            return
        self._write_pending_text()
        g = self.store.game(gid)
        if g is None:
            return
        if g.ply_count < 2:
            self.store.delete_game(gid, self.settings.text_dir)
        else:
            board = self.tracker.board
            outcome = board.outcome()
            if outcome is not None:
                self.store.finish_game(gid, outcome.result(), outcome.termination.name.replace("_", " ").title())
                self._over_id = gid  # the last move may still be taken back
                self._write_text(gid, now=True)
            else:
                if self.settings.snapshot_mode == "ends" and self.last_img is not None \
                        and self.current_ply() == g.ply_count:  # not while an earlier position is on screen
                    self.game_id = gid
                    self._maybe_snapshot(self.last_img, g.ply_count, final=True)
                    self.game_id = None
        self.library_changed.emit()

    # -------------------------------------------------------------- analysis

    def _analysis_settings(self) -> tuple:
        """What the engine's answer depends on, besides the position."""
        s = self.settings
        cfg, prof, _ = self.engines.config_for(s.active_engine_profile)
        return cfg, prof.think_time if prof else 0, max(1, s.multipv)

    def _wanted(self) -> tuple:
        """When this changes, the current position is worth a new look."""
        s = self.settings
        return *self._analysis_settings(), s.suggest_for, s.my_color, s.analyse_all, s.opponent_hint

    def _position_changed(self) -> None:
        self._asked = self._wanted()
        self._token += 1
        self.analysis = None
        self.speaker.stop()  # a move was played (or the game changed): stop repeating the old one
        board = self.tracker.board
        self._token_ply[self._token] = (self._game_key, self.current_ply())
        for old in [t for t in self._token_ply if t < self._token - 50]:
            del self._token_ply[old]
        self.position_changed.emit()
        if self.how_it_ended() is not None:
            self.overlay.clear(self.ending_text())
            self.analysis_changed.emit()
            return
        mine = self.suggest_now(board)
        prof = self.engine_profile
        if prof and (mine or self.settings.analyse_all or self.settings.opponent_hint):
            known = self._known.get((board.fen(), self._analysis_settings()))
            if known is not None:  # seen before (a move taken back, say): the answer is still good
                self._on_analysis(replace(known, token=self._token, board=board.copy()))
                return
            self.engine.analyse(self._token, board, prof.think_time, max(1, self.settings.multipv))
        self.overlay.clear("Thinking…" if mine else "Opponent to move")
        self.analysis_changed.emit()

    def _on_analysis(self, analysis: Analysis) -> None:
        if not analysis.final:
            # A first look: show it when it's your move, but remember, record and say only the final word.
            if analysis.token == self._token and analysis.lines and self.suggest_now():
                self._show_analysis(analysis)
            return
        key, ply = self._token_ply.pop(analysis.token, (None, None))
        if analysis.lines and analysis.token == self._token:
            self._known[analysis.board.fen(), self._analysis_settings()] = analysis
            while len(self._known) > REMEMBERED:
                self._known.popitem(last=False)
        if analysis.lines and key == self._game_key:
            best = analysis.lines[0]
            w = best.score.white()
            cp, mate = (None, w.mate()) if w.is_mate() else (w.score(), None)
            label = analysis.engine or self.engine_label
            self._raw_evals[ply] = (cp, mate, best.move.uci(), best.depth, label)
            value = review.to_cp(cp, mate)
            if value is not None:
                self.evals[ply] = value
            if self.game_id is not None:
                self.store.set_eval(self.game_id, ply, cp, mate, best.move.uci(), best.depth, label)
        if analysis.token != self._token or not analysis.lines:
            return
        self._show_analysis(analysis)
        self._speak_best()

    def _show_analysis(self, analysis: Analysis) -> None:
        self.analysis = analysis
        self.refresh_overlay()
        self.analysis_changed.emit()
        if self.settings.sound_on_my_turn and self.tracker.board.turn == self.my_color() \
                and self._announced != self._token:
            self._announced = self._token
            macos.play_sound("Tink")

    def _speak_best(self, force: bool = False) -> None:
        s = self.settings
        an, board = self.analysis, self.tracker.board
        if an is None or an.board.fen() != board.fen() or board.turn != self.my_color():
            return
        if not force and (not s.voice_enabled or not self.running):
            return
        if not force and s.voice_only_hidden and (self.guides_visible or self.peeking):
            return
        move = an.lines[0].move
        text = hint_words(board, move) if self.hint_mode else move_words(board, move, s.voice_style)
        self.speaker.say(text, key=(self._token, move.uci(), self.hint_mode), repeats=1 if force else None)

    def _announce_opponent(self, sans: list[str]) -> None:
        if not (self.settings.voice_enabled and self.settings.voice_opponent) or not sans:
            return
        board = self.tracker.board
        if board.turn != self.my_color() or not board.move_stack:
            return
        last = board.pop()
        try:
            text = "They played " + move_words(board, last, self.settings.voice_style)
        finally:
            board.push(last)
        self.speaker.say(text, key=("opp", len(board.move_stack)), repeats=1)

    def speak_now(self) -> None:
        """Say the best move once, right now (shortcut), whatever the voice settings."""
        if self.analysis is None:
            self.set_status("Nothing to say yet: no suggestion for this position.", "info")
            return
        self._speak_best(force=True)

    def refresh_overlay(self) -> None:
        self.overlay.setWindowOpacity(self.settings.overlay_opacity)
        board = self.tracker.board
        an = self.analysis
        if an is None or an.board.fen() != board.fen() or self.ending is not None:
            return
        s = self.settings
        best = an.lines[0]
        w = best.score.white()
        cp = review.to_cp(None if w.is_mate() else w.score(), w.mate() if w.is_mate() else None)
        eval_text = short_eval(None if w.is_mate() else w.score(), w.mate() if w.is_mate() else None)
        san = board.san(best.move)
        arrows: list[Arrow] = []
        if self.suggest_now(board):
            side = color_name(board.turn)
            if self.hint_mode:
                piece = board.piece_at(best.move.from_square)
                arrows = [Arrow(best.move, s.best_color, hint=True)]
                badge = f"{side}: move a {PIECE_NAMES[piece.piece_type]}" if piece else f"{side} to move"
            else:
                for i, line in enumerate(an.lines[: max(1, s.multipv)]):
                    color = s.best_color if i == 0 else OTHER_COLORS[(i - 1) % len(OTHER_COLORS)]
                    arrows.append(Arrow(line.move, color, (0.17 if i == 0 else 0.10) * s.arrow_scale,
                                        215 if i == 0 else 150))
                badge = f"{side}: {san}   {format_score(best.score)}   d{best.depth}"
        elif s.opponent_hint:
            arrows = [Arrow(best.move, OPPONENT_COLOR, 0.07 * s.arrow_scale, 150)]
            badge = f"Opponent's likely reply: {san}"
        else:
            badge = "Opponent to move"
        if TRACE:
            self.log.info("trace guides for %s: %s", board.board_fen(), " ".join(a.move.uci() for a in arrows))
        self.overlay.set_suggestions(arrows, badge if s.show_badge else "", cp, eval_text, s.show_eval_bar)

    # ----------------------------------------------------------------- actions

    def _set_white_bottom(self, white_bottom: bool) -> None:
        self.white_bottom = white_bottom
        self.settings.white_bottom = white_bottom
        self.settings.save()
        if not self.board_rect.isEmpty():
            self.overlay.set_board(self.board_rect, white_bottom)

    def new_game(self) -> None:
        self._finish_record()
        self.tracker.reset()
        self._begin_game(chess.STARTING_FEN, mid_game=False)
        self.set_status("New game: following from the starting position.", "ok")
        self._position_changed()

    def flip(self) -> None:
        self._set_white_bottom(not self.white_bottom)
        if self.last_rec is not None:
            turn = self.tracker.board.turn
            self._finish_record()
            if self.tracker.resync(self.last_rec.placement(self.white_bottom), turn=turn):
                self._begin_game(self.tracker.board.fen(), mid_game=True)
        self.set_status(f"Flipped: {'White' if self.white_bottom else 'Black'} is at the bottom.", "ok")
        self._position_changed()
        self.view_changed.emit()

    def sync(self, turn: chess.Color) -> None:
        rect, why = self.resolve()
        if rect is None or self.profile is None:
            self.set_status(why or "Calibrate this board first.", "error")
            return

        def done(img) -> None:
            self.last_img, self._read_with = img, self.profile
            self.last_rec = recognize(img, self.profile, self._extract(img))
            self._finish_record()
            if self.tracker.resync(self.last_rec.placement(self.white_bottom), turn=turn):
                self._begin_game(self.tracker.board.fen(), mid_game=True)
                self.set_status(f"Synced from the screen, {color_name(turn)} to move.", "ok")
                self._position_changed()
            else:
                self.set_status("Couldn't read a legal position from the screen.", "error")

        self._capture(rect, done, force_hide=True)

    def _fresh_board_crop(self):
        """Find the board again in a fresh screenshot of the whole window and return exactly its 8x8
        squares (also updating where we think it is). None if it can't be found right now."""
        s = self.source
        if s is None or s.kind != "window" or not s.window_id:
            return None
        info = macos.window_info(s.window_id)
        if info is None or not info.onscreen:
            return None
        full = self._window_camera.window(info.id)
        found = find_board(full, SMALLEST_BOARD * full.shape[1] / info.w) if full is not None and full.size else None
        if found is None:
            return None
        rel = [v * info.w / full.shape[1] for v in found]
        if s.rel is None or max(abs(a - b) for a, b in zip(rel, s.rel)) > 1.0:
            self.log.info("board re-located before learning it: %s -> %s",
                          [round(v) for v in s.rel] if s.rel else None, [round(v) for v in rel])
            s.rel, s.win_size = rel, [info.w, info.h]
            self._board_lost, self._lost_frames = False, 0
            self.board_rect = QRect()  # the next look puts the guides on the new spot
            self._save_source()
            self.source_changed.emit()
        x, y, w, h = (int(round(v)) for v in found)
        return full[max(0, y):y + h, max(0, x):x + w].copy()

    def _calibrate_lined_up(self, img):
        """calibrate(), but if the screenshot isn't lined up with the squares (the board moved since it
        was found), find the board again and learn from that instead. Returns (profile, white_bottom, img)."""
        try:
            profile, white_bottom = calibrate(img, self._extract(img))
            return profile, white_bottom, img
        except GridError:
            fresh = self._fresh_board_crop()
            if fresh is None:
                raise
            profile, white_bottom = calibrate(fresh)
            return profile, white_bottom, fresh

    def _steady(self, img) -> bool:
        """Whether the board looks the same as at the previous look (at least 0.2 s ago), everywhere on it.
        Sites animate the pieces at the start of a game (chess.com spins them into place) and with every
        move; learning a board from such a frame would make pieces unreadable afterwards, so boards are only
        learned when they're still."""
        thumb = np.asarray(Image.fromarray(img).convert("L").resize((64, 64), Image.BOX), np.float32)
        prev, prev_t = self._steady_thumb, self._steady_t
        now = time.monotonic()
        if prev is not None and now - prev_t < 0.2:
            return False
        self._steady_thumb, self._steady_t = thumb, now
        return prev is not None and float(np.abs(thumb - prev).max()) < 6.0

    def _try_saved_boards(self, img) -> bool:
        """Switch to a saved board that clearly fits what's on screen, if there is one (at most every 2 s)."""
        if time.monotonic() - self._last_pick < 2.0 or not self._first_time("saved boards", img):
            return False
        self._last_pick = time.monotonic()
        picked = self.profiles.pick_best(img, self._extract(img))
        if picked is None or picked[0] == self.profile_id:
            return False
        self.log.info("this board matches the saved “%s”: using it", self.profiles.get(picked[0]).name)
        self.set_profile(picked[0])
        return True

    def _relearn_if_start(self, img) -> bool:
        """A board we have a profile for, but can't read, that shows the starting position: its look
        changed, or the profile was learned from a bad screenshot. Learn it again (at most every 3 s)."""
        not_a_start, _ = self._tried.get("start", (None, None))
        if not_a_start is img or mostly_sure(self.last_rec) and not self.last_rec.starting_squares():
            return False
        try:
            calibrate(img, self._extract(img))  # quick: fails straight away unless it's the starting position
        except GridError:
            pass            # the starting position, just not lined up: _learn_board finds the board again
        except CalibrationError:
            self._first_time("start", img)
            return False
        if not self._steady(img):
            self._recheck_soon()   # still moving: look again in a moment
            return False
        if self._read_well is self._read_with and time.monotonic() - self._trouble_since < RELEARN_AFTER_S:
            # It was fine a moment ago, so its look hasn't changed: a piece is being moved or held up. In the
            # first moves that looks like the start of a game too.
            self._recheck_soon()
            return False
        if time.monotonic() - self._last_relearn < 3.0:
            return False
        self._last_relearn = time.monotonic()
        self.log.info("can't read a known board that shows the starting position: learning it again")
        ok, _ = self._learn_board(img, quiet=True)
        return ok

    def _learn_board(self, img, quiet: bool) -> tuple[bool, str]:
        """Calibrate from a screenshot. quiet=True is the automatic attempt made while watching."""
        try:
            profile, white_bottom, img = self._calibrate_lined_up(img)
        except CalibrationError as exc:
            if self._reason[0] is not img:
                self._reason = (img, explain_calibration_failure(img, self._extract(img)))
            kind, message = self._reason[1]
            if isinstance(exc, GridError):
                kind, message = "grid", str(exc)
            self.last_calibration = (kind, img)
            if not quiet or kind != getattr(self, "_last_learn_kind", None):
                self.log.info("calibration failed (%s): capture %sx%s std=%.1f", kind, img.shape[1], img.shape[0],
                              float(img.std()))
            if TRACE and kind != getattr(self, "_last_learn_kind", None) and self._trace_frames < 300:
                self._trace_frames += 1
                folder = DEBUG_DIR.parent / "trace-frames"
                folder.mkdir(exist_ok=True)
                Image.fromarray(img).save(folder / f"{time.strftime('%H%M%S')}-learn-{kind}.png")
            self._last_learn_kind = kind
            if kind in (BLANK, NOT_A_BOARD, "grid"):
                self._note_lost(True)  # it may have moved: look for it again
            elif quiet:
                self._check_still_lined_up(img)  # e.g. another tab with its board somewhere else
            if quiet:
                if kind == BLANK:  # the spot is empty; that's only a matter of permission if macOS says so
                    if not macos.screen_capture_allowed():
                        self.set_status(message, "error")
                elif kind == "grid":
                    self.set_status("I can see the starting position but the board seems to have moved. "
                                    "Looking for it…", "info")
                else:
                    self.set_status("Watching. When the board shows the starting position I'll learn it by "
                                    "itself (or press Calibrate then).", "info")
            else:
                self.set_status(message, "error")
            return False, message
        self.last_calibration = (None, img)
        # Update this window's own board, never one learned from another app.
        name = f"{self.source.name} board"
        existing = self.profiles.named(name)
        meta = self.profiles.save(profile, name, img, profile_id=existing.id if existing else None)
        while self.profiles.notes:
            self.log.warning(self.profiles.notes.pop(0))
        self.set_profile(meta.id)
        self.last_img = img
        self._finish_record()
        self._set_white_bottom(white_bottom)
        self.tracker.reset()
        self._begin_game(chess.STARTING_FEN, mid_game=False)
        self.profiles_changed.emit()
        self.log.info("calibrated profile %s (white at bottom=%s)", meta.id, white_bottom)
        verb = "Learned" if quiet else "Calibrated"
        tail = "" if self.running else " Press Start."
        self.set_status(f"{verb} “{meta.name}”. You're {color_name(self.my_color())}.{tail}", "ok")
        self.flash(f"✓ {verb} this board", 2500)
        if self.settings.guides_mode != "always":
            QTimer.singleShot(2700, self.peek_hint)
        self._position_changed()
        return True, meta.name

    def peek_hint(self) -> None:
        from .shortcuts import global_hint
        key = global_hint(self.settings, "toggle_guides")
        if self.running and key and not self.guides_visible:
            verb = "Hold" if self.settings.guides_mode == "peek" else "Press"
            self.flash(f"{verb} {key} to see the best move", 4000, outline=False)

    def calibrate(self, on_done=None) -> None:
        """on_done(ok, message); without on_done (e.g. the C shortcut) feedback appears on the board."""
        rect, why = self.resolve()
        if rect is None:
            self.last_calibration = (None, None)
            if self.source is None:
                self.set_status(why, "error")
                if on_done:
                    on_done(False, why)
                return
            # The board is on another desktop (e.g. full-screen Safari): forget the old calibration and
            # learn it automatically as soon as it's showing the starting position.
            self.log.info("calibrate requested while %s not visible: deferring", self.source.app)
            self.set_profile(None)
            if not self.running:
                self.start()
            self.set_status(f"Got it. Switch to {self.source.app} and start a new game: I'll learn the board "
                            "as soon as it shows the starting position.", "ok")
            if on_done:
                on_done(True, "deferred")
            return

        self.board_rect = rect

        def done(img) -> None:
            ok, message = self._learn_board(img, quiet=False)
            if not ok and on_done is None:
                self.flash("✗ Calibration needs the starting position" if self.last_calibration[0] != BLANK
                           else "✗ Can't see this window (Screen Recording)")
            if on_done:
                on_done(ok, message)

        attempts = [0]

        def blank() -> None:  # not drawn yet / not on screen: try again for a couple of seconds
            attempts[0] += 1
            if attempts[0] < 7:
                QTimer.singleShot(300, lambda: self._capture(rect, done, force_hide=True, on_blank=blank))
                return
            message = f"{self.source.name} isn't showing on screen right now, so there's nothing to calibrate from."
            self.set_status(message, "error")
            if on_done:
                on_done(False, message)

        self._capture(rect, done, force_hide=True, on_blank=blank)

    def flash(self, text: str, ms: int = 3000, outline: bool = True) -> None:
        """Briefly show a message (and the board outline) on the board itself."""
        if self.board_rect.isEmpty():
            return
        self._flashing = True
        self.overlay.set_board(self.board_rect, self.white_bottom)
        self.overlay.flash_outline(outline)
        self.overlay.clear(text)
        self.overlay.show()

        def end() -> None:
            self._flashing = False
            self._attention_shown = "?"  # force _sync_overlay to redraw what belongs there now
            self.overlay.flash_outline(False)
            self.overlay.clear()
            self.refresh_overlay()
            self._sync_overlay()

        QTimer.singleShot(ms, end)

    def toggle_guides(self) -> None:
        from .shortcuts import global_hint
        self.guides_visible = not self.guides_visible
        self._sync_overlay()
        key = global_hint(self.settings, "toggle_guides") or "the guide key"
        mode = self.settings.guides_mode
        if mode == "peek":
            self.set_status("Guides pinned on the board." if self.guides_visible
                            else f"Guides hidden. Hold {key} to peek.", "info")
        elif mode == "toggle":
            self.set_status("Guides on." if self.guides_visible else f"Guides off. Press {key} to show them.", "info")
        else:
            self.set_status("Guides shown." if self.guides_visible else f"Guides hidden. Press {key} to bring them back.",
                            "info")
        self.view_changed.emit()

    def peek(self, on: bool) -> None:
        """Show the guides only while the guide key is held."""
        if on == self.peeking:
            return
        self.peeking = on
        self.refresh_overlay()
        self._sync_overlay()
        self.view_changed.emit()

    def guide_key(self, down: bool) -> None:
        """System-wide guide key: hold to peek, or (toggle / always modes) press to switch on and off."""
        if self.settings.guides_mode == "peek":
            self.peek(down)
        elif down:
            self.toggle_guides()

    def toggle_hint(self) -> None:
        self.hint_mode = not self.hint_mode
        self.refresh_overlay()
        self.set_status("Hint mode: only the piece to move is marked." if self.hint_mode else "Full guides.", "info")
        self.view_changed.emit()

    def toggle_voice(self) -> None:
        self.settings.voice_enabled = not self.settings.voice_enabled
        self.settings.save()
        if self.settings.voice_enabled:
            self.set_status("Voice on: I'll say the best move on your turn.", "info")
            self._speak_best()
        else:
            self.speaker.stop()
            self.set_status("Voice off.", "info")
        self.view_changed.emit()

    def cycle_lines(self) -> None:
        self.settings.multipv = self.settings.multipv + 1 if self.settings.multipv < 3 else 1
        self.settings.save()
        self.set_status(f"Showing {self.settings.multipv} arrow{'s' if self.settings.multipv > 1 else ''}.", "info")
        self._position_changed()
        self.view_changed.emit()

    def toggle_eval(self) -> None:
        self.settings.show_eval_bar = not self.settings.show_eval_bar
        self.settings.save()
        self.refresh_overlay()
        self.view_changed.emit()

    def toggle_suggest_both(self) -> None:
        self.settings.suggest_for = "me" if self.settings.suggest_for == "both" else "both"
        self.settings.save()
        self.set_status("Suggesting for both sides." if self.settings.suggest_for == "both"
                        else "Suggesting for your moves only.", "info")
        self._position_changed()
        self.view_changed.emit()

    def settings_changed(self) -> None:
        """Re-apply everything the Settings page can change."""
        if self.settings.guides_mode != self._guides_mode:  # switched modes: start from that mode's default
            self._guides_mode = self.settings.guides_mode
            self.guides_visible = self._guides_mode == "always"
            self.peeking = False
        if not self.settings.voice_enabled:
            self.speaker.stop()
        self._sync_overlay()
        self.update_interval()
        self.refresh_overlay()
        if self.running and self._asked != self._wanted():  # not for a new colour or volume
            self._position_changed()
        self.view_changed.emit()

    def save_debug_snapshot(self, auto: bool = False) -> Path | None:
        """Keep what MetalMate sees right now. `auto`: saved unasked, and only the newest few are kept."""
        if self.last_img is None:
            return None
        DEBUG_DIR.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S") + f"-{int(time.time() * 1000) % 1000:03d}"
        if auto:
            stamp += "-auto"
            for old in sorted(DEBUG_DIR.glob("*-auto.png"))[:1 - AUTO_DEBUG_KEPT]:
                old.unlink(missing_ok=True)
                old.with_suffix(".txt").unlink(missing_ok=True)
        Image.fromarray(self.last_img).save(DEBUG_DIR / f"{stamp}.png")
        lines = [f"tracked FEN: {self.tracker.board.fen()}", f"white at bottom: {self.white_bottom}",
                 f"source: {self.source.name if self.source else '-'}", f"engine: {self.engine_text}"]
        if self.last_rec is not None and self.profile is not None:
            rec = self.last_rec
            lines += ["recognised (as on screen):", rec.text(), f"empty threshold {self.profile.empty_fill:.3f}",
                      "fill:", "\n".join(" ".join(f"{v:.2f}" for v in row) for row in rec.fill),
                      "margin (low = unsure):",
                      "\n".join(" ".join(f"{min(v, 99):5.1f}" for v in row) for row in rec.margin)]
        (DEBUG_DIR / f"{stamp}.txt").write_text("\n".join(lines) + "\n")
        if not auto:
            self.set_status(f"Saved debug snapshot {stamp}.", "ok")
        return DEBUG_DIR / f"{stamp}.png"

    def shutdown(self) -> None:
        """Quitting: every step is tried, whatever happens to the others."""
        self.timer.stop()
        for what, step in (("the voice", self.speaker.stop), ("the game", self._finish_record),
                           ("the text file", self._write_pending_text), ("the guides", self.overlay.close),
                           ("the engine", self.engine.shutdown), ("the camera", self.grabber.close),
                           ("the library", self.store.close)):
            try:
                step()
            except Exception as exc:
                log_error(f"closing {what}", exc)
