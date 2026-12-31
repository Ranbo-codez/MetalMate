"""Settings, data locations, first-run migration from Chess Helper, and Stockfish discovery."""
from __future__ import annotations

import contextlib
import glob
import math
import os
import re
import shutil
import sys
import tempfile
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

from .files import load_json, save_json

APP_NAME = "MetalMate"
ROOT = Path(__file__).resolve().parent.parent
LEGACY_NAME = "Chess Helper"
NOTES: list[str] = []  # things worth logging that happened before there was a log (damaged files...)


def _support_dir(name: str) -> Path:
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / name
    return Path.home() / f".{name.lower().replace(' ', '_')}"


def _bring_along(legacy: Path, base: Path) -> None:
    """First launch after the rename: copy games, boards and settings. All of them or, if something goes
    wrong halfway, nothing (the old folder stays as it is either way)."""
    half = base.with_name(base.name + ".copying")
    shutil.rmtree(half, ignore_errors=True)
    try:
        shutil.copytree(legacy, half, ignore=shutil.ignore_patterns("*.log*", "debug"))
        half.rename(base)
    except OSError as exc:
        shutil.rmtree(half, ignore_errors=True)
        NOTES.append(f"couldn't copy the data of {LEGACY_NAME}: {exc}")


def _data_dir() -> Path:
    override = os.environ.get("METALMATE_DATA")
    base = Path(override) if override else _support_dir(APP_NAME)
    if not override and not base.exists():
        legacy = _support_dir(LEGACY_NAME)
        if legacy.exists():
            _bring_along(legacy, base)
    try:
        base.mkdir(parents=True, exist_ok=True)
        if not os.access(base, os.W_OK | os.X_OK):
            raise PermissionError(f"{base} isn't writable")
    except OSError as exc:  # keep working, for this session only
        NOTES.append(f"the data folder can't be used, so nothing will be kept: {exc}")
        return Path(tempfile.mkdtemp(prefix="metalmate-"))
    with contextlib.suppress(OSError):
        base.chmod(0o700)  # games, settings and board pictures are nobody else's business
    return base


DATA_DIR = _data_dir()
SETTINGS_PATH = DATA_DIR / "settings.json"
PROFILES_DIR = DATA_DIR / "profiles"          # board calibrations
ENGINES_PATH = DATA_DIR / "engines.json"      # installed engines + engine profiles
ENGINES_DIR = DATA_DIR / "engines"            # engines downloaded by MetalMate
SNAPSHOT_DIR = DATA_DIR / "snapshots"
DEBUG_DIR = DATA_DIR / "debug"
DB_PATH = DATA_DIR / "games.sqlite3"
# With a data folder of its own (tests), nothing MetalMate writes may reach the real documents.
_DOCUMENTS = DATA_DIR if os.environ.get("METALMATE_DATA") else Path.home() / "Documents"
DEFAULT_TEXT_DIR = _DOCUMENTS / "MetalMate Games"
LEGACY_TEXT_DIR = _DOCUMENTS / "Chess Helper Games"

# Where package managers and installers put Stockfish. Apps launched from Finder get a minimal PATH, so
# these are listed explicitly. Downloads is left out on purpose: a program must never be started just
# because a file with the right name landed there. ("Add from file…" takes any engine you choose.)
_STOCKFISH_GLOBS = [
    "/opt/homebrew/bin/stockfish",
    "/usr/local/bin/stockfish",
    "/opt/local/bin/stockfish",
    "/usr/games/stockfish",
    "/Applications/*/stockfish/stockfish*",
    "/Applications/stockfish*/stockfish*",
]
_NOT_BINARIES = {".gz", ".tar", ".zip", ".md", ".txt", ".cff"}


def find_stockfish() -> str:
    for pattern in _STOCKFISH_GLOBS:
        for path in sorted(glob.glob(pattern)):
            p = Path(path)
            if p.is_file() and os.access(p, os.X_OK) and p.suffix.lower() not in _NOT_BINARIES:
                return str(p)
    found = shutil.which("stockfish") or ""  # started from a terminal: wherever its PATH says
    return found if os.path.isabs(found) else ""


SETTINGS_VERSION = 4

# What a settings file may hold. Anything else (a damaged or hand-edited file) falls back to the default.
_CHOICES = {
    "my_color": ("auto", "white", "black"), "suggest_for": ("me", "both"), "guides_mode": ("peek", "toggle", "always"),
    "voice_style": ("natural", "squares", "san"), "text_format": ("txt", "pgn"),
    "snapshot_mode": ("every", "every5", "ends", "off"),
    "shortcut_mode": ("ctrl_shift", "ctrl_opt", "cmd_shift", "alone", "off"),
}
_RANGES = {
    "multipv": (1, 5), "interval_s": (0.1, 60.0), "overlay_opacity": (0.1, 1.0), "arrow_scale": (0.3, 3.0),
    "voice_rate": (60, 500), "voice_volume": (0, 100), "voice_repeats": (0, 100), "voice_gap_s": (0.3, 120.0),
    "snapshot_px": (64, 1024), "snapshot_quality": (10, 95), "storage_cap_mb": (1, 100_000),
    "threads": (1, 1024), "hash_mb": (1, 1 << 20), "think_time_s": (0.01, 3600.0),
}


def number(value, lo: float, hi: float):
    """`value` kept between lo and hi, or None if it isn't a number."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return min(max(value, lo), hi)


def _checked(name: str, value, default):
    """A setting as read from the file, or None if it makes no sense."""
    if name in _RANGES:
        v = number(value, *_RANGES[name])
        return v if v is None else type(default)(v)
    if name in _CHOICES:
        return value if value in _CHOICES[name] else None
    if name == "best_color":
        return value if isinstance(value, str) and re.fullmatch(r"#[0-9a-fA-F]{6}", value) else None
    if name == "window_geometry":
        ok = isinstance(value, list) and len(value) == 4 and all(number(v, -1e6, 1e6) is not None for v in value)
        return [int(v) for v in value] if ok and value[2] > 0 and value[3] > 0 else None
    if name == "source":
        return value if isinstance(value, dict) else None
    if name == "recent_sources":
        return [v for v in value if isinstance(v, dict)] if isinstance(value, list) else None
    if name == "shortcuts":
        return {k: v for k, v in value.items() if isinstance(v, str) and re.fullmatch("[A-Za-z0-9]", v)} \
            if isinstance(value, dict) else None
    return value if type(value) is type(default) else None


@dataclass
class Settings:
    # engine (the engine itself, threads, think time... live in engine profiles)
    active_engine_profile: str = ""
    analyse_all: bool = True          # also analyse the opponent's turns (eval graph, blunder marks)
    multipv: int = 3                  # arrows shown (best moves)
    # watching
    interval_s: float = 0.5
    my_color: str = "auto"            # auto | white | black
    suggest_for: str = "me"           # me | both
    snap_to_grid: bool = True
    hide_overlay_on_capture: bool = True   # screen-area sources only
    hide_when_covered: bool = True
    white_bottom: bool = True
    auto_start: bool = True           # start watching on launch when the board is already known
    # guides on the board
    guides_mode: str = "peek"         # peek: hold the key | toggle: press to turn on/off | always: on, key hides
    overlay_opacity: float = 0.9
    arrow_scale: float = 1.0
    best_color: str = "#2ecc71"
    show_badge: bool = True
    show_eval_bar: bool = True
    opponent_hint: bool = True        # thin red arrow for the opponent's expected move
    # voice
    voice_enabled: bool = False
    voice_name: str = ""              # "" = system default voice
    voice_rate: int = 185             # words per minute
    voice_volume: int = 80            # percent
    voice_repeats: int = 0            # 0 = keep repeating until the move is played
    voice_gap_s: float = 4.0          # pause between repeats
    voice_style: str = "natural"      # natural ("Knight to f3") | squares ("g1 to f3") | san ("N f3")
    voice_opponent: bool = False      # also announce the opponent's moves
    voice_only_hidden: bool = False   # only speak while the guides are hidden
    # recording
    record_games: bool = True
    save_text_games: bool = True      # each game as a text file (PGN inside)
    text_games_dir: str = ""          # "" = ~/Documents/MetalMate Games
    text_format: str = "txt"          # txt | pgn
    snapshot_mode: str = "off"        # every | every5 | ends | off
    snapshot_px: int = 192
    snapshot_quality: int = 55
    storage_cap_mb: int = 200
    # app
    show_splash: bool = True
    onboarding_done: bool = False
    window_geometry: list | None = None
    sound_on_my_turn: bool = False
    show_in_menu_bar: bool = True
    shortcut_mode: str = "ctrl_shift"  # ctrl_shift | ctrl_opt | cmd_shift | alone | off  (system-wide)
    shortcuts: dict = field(default_factory=dict)  # action -> key, overrides the defaults
    # sources
    source: dict | None = None
    recent_sources: list = field(default_factory=list)
    # kept only to migrate older settings into an engine profile
    stockfish_path: str = ""
    threads: int = 2
    hash_mb: int = 128
    think_time_s: float = 0.5
    settings_version: int = SETTINGS_VERSION

    @property
    def text_dir(self) -> Path:
        return Path(self.text_games_dir).expanduser() if self.text_games_dir else DEFAULT_TEXT_DIR

    @classmethod
    def load(cls) -> "Settings":
        return cls.from_raw(load_json(SETTINGS_PATH, dict, NOTES.append) or {"settings_version": SETTINGS_VERSION})

    @classmethod
    def from_raw(cls, raw: dict) -> "Settings":
        version = raw.get("settings_version", 1)
        version = version if isinstance(version, int) else 1
        if version < 2:  # games as text files instead of screenshots, quicker updates
            raw["snapshot_mode"] = "off"
            raw["interval_s"] = min(number(raw.get("interval_s"), 0.1, 60.0) or 0.5, 0.5)
        if version < 3 and raw.get("shortcut_mode", "ctrl_opt") == "ctrl_opt":  # Control+Shift shortcuts
            raw["shortcut_mode"] = "ctrl_shift"
        if version < 4:  # MetalMate: existing users already did the setup
            raw["onboarding_done"] = bool(raw.get("source"))
            if not raw.get("text_games_dir") and LEGACY_TEXT_DIR.exists() and not DEFAULT_TEXT_DIR.exists():
                try:
                    LEGACY_TEXT_DIR.rename(DEFAULT_TEXT_DIR)
                except OSError:
                    raw["text_games_dir"] = str(LEGACY_TEXT_DIR)
            if raw.get("best_color") == "#2ecc40":
                raw["best_color"] = "#2ecc71"
        raw["settings_version"] = SETTINGS_VERSION
        out = cls()
        for f in fields(cls):
            if raw.get(f.name) is not None:
                value = _checked(f.name, raw[f.name], getattr(out, f.name))
                if value is None:
                    NOTES.append(f"setting {f.name} made no sense; using the default")
                else:
                    setattr(out, f.name, value)
        return out

    def save(self) -> None:
        try:
            save_json(SETTINGS_PATH, asdict(self))
        except OSError as exc:  # disk full, say: the change still applies for now
            from .log import get_logger
            get_logger().warning("couldn't save the settings: %s", exc)
