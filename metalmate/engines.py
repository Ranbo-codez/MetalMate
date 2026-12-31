"""Installed engines, engine profiles, and installing engines from the catalog.

An *engine* is a UCI program on disk. A *profile* is how MetalMate uses one: think time,
threads, memory, and an optional strength limit. You switch profiles (and so engines) any time,
including mid-game: the new engine is given the whole game so far."""
from __future__ import annotations

import functools
import glob
import hashlib
import json
import os
import platform
import re
import shutil
import ssl
import stat
import struct
import subprocess
import tarfile
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
from dataclasses import asdict, dataclass, field
from pathlib import Path

from PySide6.QtCore import QObject, Signal

from . import __version__
from . import mmchess as chess
from .catalog import CatalogEngine, Installer, machine_arch
from .config import number
from .files import load_json, save_json
from .lockin import environment, locked_in
from .log import get_logger

USER_AGENT = f"MetalMate/{__version__}"


@dataclass
class EngineInfo:
    id: str
    name: str
    command: list
    source: str = "custom"          # homebrew | download | custom
    catalog_id: str = ""
    version: str = ""
    author: str = ""
    uci_name: str = ""              # what the engine calls itself, e.g. "Stockfish 19"
    added: float = 0.0
    free: bool = False              # may use the network and change files (see lockin)

    @property
    def path(self) -> str:
        return self.command[0] if self.command else ""

    @property
    def available(self) -> bool:
        return bool(self.path) and os.path.isfile(self.path) and os.access(self.path, os.X_OK)


@dataclass
class EngineProfile:
    id: str
    name: str
    engine_id: str
    think_time: float = 0.8
    threads: int = 2
    hash_mb: int = 128
    limit_elo: int = 0              # 0 = full strength; otherwise UCI_LimitStrength + UCI_Elo
    options: dict = field(default_factory=dict)


@dataclass(frozen=True)
class EngineConfig:
    """Everything needed to (re)start an engine; equal configs reuse the running process."""
    command: tuple
    threads: int
    hash_mb: int
    limit_elo: int
    options: tuple
    label: str
    free: bool = False


class ProbeError(Exception):
    pass


def start_engine(command, timeout: float = 15, free: bool = False) -> chess.engine.SimpleEngine:
    """Start a UCI engine, locked in."""
    return chess.engine.SimpleEngine.popen_uci(locked_in(list(command), free), timeout=timeout, env=environment())


def probe(command: list, timeout: float = 15, free: bool = False) -> dict:
    """Start an engine, check it speaks UCI and can think, return its id and options."""
    try:
        engine = start_engine(command, timeout, free)
    except FileNotFoundError:
        raise ProbeError(f"No program at {command[0]}")
    except PermissionError:
        raise ProbeError("macOS won't let that file run (it isn't executable, or it's blocked)")
    except (TimeoutError, chess.engine.EngineError, chess.engine.EngineTerminatedError, OSError) as exc:
        raise ProbeError(f"It didn't respond like a UCI chess engine ({exc.__class__.__name__})")
    try:
        engine.analyse(chess.Board(), chess.engine.Limit(time=0.05))
        return {"name": engine.id.get("name", ""), "author": engine.id.get("author", ""),
                "options": sorted(engine.options)}
    except Exception as exc:
        raise ProbeError(f"It started but couldn't analyse a position ({exc.__class__.__name__})")
    finally:
        try:
            engine.quit()
        except Exception:
            pass


def _locked(fn):
    @functools.wraps(fn)
    def run(self, *args, **kwargs):
        with self._lock:
            return fn(self, *args, **kwargs)
    return run


def _engine_from(d: dict) -> EngineInfo | None:
    """An engine as saved in engines.json, or None if the entry is damaged."""
    command = d.get("command")
    if not (isinstance(d.get("id"), str) and isinstance(command, list) and command
            and all(isinstance(c, str) for c in command) and os.path.isabs(command[0])):
        return None
    info = EngineInfo(d["id"], str(d.get("name") or os.path.basename(command[0])), list(command))
    for key in ("source", "catalog_id", "version", "author", "uci_name"):
        if isinstance(d.get(key), str):
            setattr(info, key, d[key])
    info.added = number(d.get("added"), 0, 1e12) or 0.0
    info.free = d.get("free") is True
    return info


def _profile_from(d: dict) -> EngineProfile | None:
    if not (isinstance(d.get("id"), str) and isinstance(d.get("engine_id"), str)):
        return None
    p = EngineProfile(d["id"], str(d.get("name") or "Profile"), d["engine_id"])
    p.think_time = float(number(d.get("think_time"), 0.05, 3600) or p.think_time)
    p.threads = int(number(d.get("threads"), 1, 1024) or p.threads)
    p.hash_mb = int(number(d.get("hash_mb"), 1, 1 << 20) or p.hash_mb)
    p.limit_elo = int(number(d.get("limit_elo"), 0, 5000) or 0)
    options = d.get("options")
    p.options = {k: v for k, v in options.items() if isinstance(v, (str, int, float, bool))} \
        if isinstance(options, dict) else {}
    return p


class EngineRegistry:
    """engines.json: {"engines": [...], "profiles": [...]}."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.notes: list[str] = []  # what happened while loading, for the log
        self._lock = threading.RLock()  # installs finish on their own thread
        self._engines: dict[str, EngineInfo] = {}
        self._profiles: dict[str, EngineProfile] = {}
        self._dismissed: set[str] = set()  # built-in engines the user removed: don't add them back
        self.load()

    # ---------------------------------------------------------------- disk
    def load(self) -> None:
        raw = load_json(self.path, dict, self.notes.append) or {}

        def entries(key: str) -> list[dict]:
            found = raw.get(key)
            return [d for d in found if isinstance(d, dict)] if isinstance(found, list) else []

        self._engines, self._profiles = {}, {}
        for d in entries("engines"):
            info = _engine_from(d)
            if info is not None:
                self._engines[info.id] = info
            else:
                self.notes.append("left out an engine whose entry made no sense")
        for d in entries("profiles"):
            prof = _profile_from(d)
            if prof is not None and prof.engine_id in self._engines:
                self._profiles[prof.id] = prof
        gone = raw.get("dismissed")
        self._dismissed = {x for x in gone if isinstance(x, str)} if isinstance(gone, list) else set()

    def save(self) -> None:
        with self._lock:
            data = {"engines": [asdict(e) for e in self._engines.values()],
                    "profiles": [asdict(p) for p in self._profiles.values()], "dismissed": sorted(self._dismissed)}
            try:
                save_json(self.path, data)
            except OSError as exc:  # disk full, say: it still applies until MetalMate quits
                get_logger().warning("couldn't save the list of engines: %s", exc)

    # ------------------------------------------------------------- engines
    @_locked
    def engines(self) -> list[EngineInfo]:
        return sorted(self._engines.values(), key=lambda e: e.added)

    def engine(self, engine_id: str | None) -> EngineInfo | None:
        return self._engines.get(engine_id or "")

    @_locked
    def find_by_catalog(self, catalog_id: str) -> EngineInfo | None:
        return next((e for e in self._engines.values() if e.catalog_id == catalog_id), None)

    @_locked
    def find_by_command(self, command: list) -> EngineInfo | None:
        """The engine started by exactly this command (same program, same arguments)."""
        key = [os.path.realpath(command[0]), *command[1:]] if command else []
        return next((e for e in self._engines.values()
                     if e.command and [os.path.realpath(e.command[0]), *e.command[1:]] == key), None)

    @_locked
    def add_engine(self, name: str, command: list, source: str = "custom", catalog_id: str = "",
                   version: str = "", author: str = "", uci_name: str = "", make_profile: bool = True) -> EngineInfo:
        self._dismissed.discard(catalog_id)
        existing = self.find_by_command(command)
        if existing is None and source == "download":  # a newer version of one we downloaded before
            existing = next((e for e in self._engines.values() if e.source == source and e.catalog_id == catalog_id), None)
        if existing:  # re-installed or re-added: refresh what we know about it
            existing.command, existing.uci_name = list(command), uci_name or existing.uci_name
            existing.version = version or existing.version
            self.save()
            return existing
        info = EngineInfo(uuid.uuid4().hex[:10], name, list(command), source, catalog_id, version, author,
                          uci_name, time.time())
        self._engines[info.id] = info
        if make_profile:
            self.add_profile(f"{name} · Balanced", info.id)
        self.save()
        return info

    @_locked
    def remove_engine(self, engine_id: str, engines_dir: Path | None = None) -> None:
        info = self._engines.pop(engine_id, None)
        if info and info.source == "bundled":
            self._dismissed.add(info.catalog_id)
        for p in [p for p in self._profiles.values() if p.engine_id == engine_id]:
            del self._profiles[p.id]
        if info and info.source == "download" and engines_dir is not None:
            folder = Path(info.path).resolve()
            root = engines_dir.resolve()
            while folder.parent != root and root in folder.parents:
                folder = folder.parent
            if folder.parent == root:
                shutil.rmtree(folder, ignore_errors=True)
        self.save()

    @_locked
    def set_free(self, engine_id: str, free: bool) -> None:
        """Whether an engine may use the network and change files."""
        if engine_id in self._engines:
            self._engines[engine_id].free = free
            self.save()

    @_locked
    def rename_engine(self, engine_id: str, name: str) -> None:
        if engine_id in self._engines:
            self._engines[engine_id].name = name
            self.save()

    # ------------------------------------------------------------ profiles
    @_locked
    def profiles(self) -> list[EngineProfile]:
        order = {e.id: i for i, e in enumerate(self.engines())}
        return sorted(self._profiles.values(), key=lambda p: (order.get(p.engine_id, 99), p.think_time, p.name))

    def profile(self, profile_id: str | None) -> EngineProfile | None:
        return self._profiles.get(profile_id or "")

    @_locked
    def add_profile(self, name: str, engine_id: str, think_time: float = 0.8, threads: int = 2, hash_mb: int = 128,
                    limit_elo: int = 0, options: dict | None = None) -> EngineProfile:
        prof = EngineProfile(uuid.uuid4().hex[:10], name, engine_id, think_time, threads, hash_mb, limit_elo,
                             dict(options or {}))
        self._profiles[prof.id] = prof
        self.save()
        return prof

    @_locked
    def update_profile(self, prof: EngineProfile) -> None:
        self._profiles[prof.id] = prof
        self.save()

    @_locked
    def delete_profile(self, profile_id: str) -> None:
        self._profiles.pop(profile_id, None)
        self.save()

    def config_for(self, profile_id: str | None) -> tuple[EngineConfig | None, EngineProfile | None, EngineInfo | None]:
        prof = self.profile(profile_id)
        info = self.engine(prof.engine_id) if prof else None
        if not prof or not info:
            return None, prof, info
        cfg = EngineConfig(tuple(info.command), prof.threads, prof.hash_mb, prof.limit_elo,
                           tuple(sorted(prof.options.items())), prof.name, info.free)
        return cfg, prof, info

    # ------------------------------------------------------------- defaults
    @_locked
    def repair(self, stockfish_path: str) -> bool:
        """Stockfish isn't where it was (updated, moved, installed another way) but there's one at
        `stockfish_path`: use that, with the same profiles. True if anything changed."""
        if not stockfish_path or self.find_by_command([stockfish_path]):
            return False
        lost = [e for e in self._engines.values()
                if e.catalog_id == "stockfish" and e.source != "download" and not e.available]
        for info in lost[:1]:
            info.command, info.uci_name = [stockfish_path], ""
            self.save()
        return bool(lost)

    @_locked
    def forget_bundled(self) -> bool:
        """Remove engines that older MetalMate builds shipped inside the app (and their profiles)."""
        gone = [e.id for e in self._engines.values() if e.source == "bundled"]
        for engine_id in gone:
            info = self._engines.pop(engine_id)
            self._dismissed.discard(info.catalog_id)
            for p in [p for p in self._profiles.values() if p.engine_id == engine_id]:
                del self._profiles[p.id]
        if gone:
            self.save()
        return bool(gone)

    @_locked
    def ensure_defaults(self, stockfish_path: str) -> str | None:
        """First run: register a Stockfish we can find, with three ready-made profiles.
        Returns the profile id to make active (or None if nothing changed)."""
        if not stockfish_path or self.find_by_command([stockfish_path]):
            return None
        source = "homebrew" if "/homebrew/" in stockfish_path or stockfish_path.startswith("/usr/local/") else "custom"
        info = self.add_engine("Stockfish", [stockfish_path], source, "stockfish", make_profile=False)
        self.add_profile("Stockfish · Quick", info.id, think_time=0.3, threads=2, hash_mb=64)
        balanced = self.add_profile("Stockfish · Balanced", info.id, think_time=0.8, threads=2, hash_mb=128)
        self.add_profile("Stockfish · Deep", info.id, think_time=2.5, threads=4, hash_mb=256)
        return balanced.id


# ----------------------------------------------------------------- installing

class InstallError(Exception):
    pass


_SSL: ssl.SSLContext | None = None


def ssl_context() -> ssl.SSLContext:
    """HTTPS that trusts the same certificates as Safari. The Python inside the app has no
    certificate list of its own, so without this every download fails with CERTIFICATE_VERIFY_FAILED."""
    global _SSL
    if _SSL is None:
        try:
            import truststore
            _SSL = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        except Exception:
            _SSL = ssl.create_default_context()
    return _SSL


# Downloads become programs that run on this Mac, so they only come from these servers, over HTTPS,
# wherever a link or a redirect points.
ALLOWED_HOSTS = {"api.github.com", "github.com", "objects.githubusercontent.com", "release-assets.githubusercontent.com",
                 "formulae.brew.sh", "ghcr.io", "pkg-containers.githubusercontent.com"}
TEST_SERVERS: set[str] = set()       # the tests' own local servers, e.g. "http://127.0.0.1:8123"
MAX_ANSWER = 20 * 1024 ** 2          # the longest answer an API may give
MAX_DOWNLOAD = 1024 ** 3             # the biggest engine download...
MAX_UNPACKED = 3 * 1024 ** 3         # ...and what it may unpack to
MAX_FILES = 20_000


def _check_url(url: str) -> str:
    parts = urllib.parse.urlsplit(url)
    trusted = parts.scheme == "https" and parts.hostname in ALLOWED_HOSTS and parts.port in (None, 443)
    if not trusted and f"{parts.scheme}://{parts.netloc}" not in TEST_SERVERS:
        raise InstallError(f"refused to download from {parts.hostname or 'an unknown place'}")
    return url


class _CarefulRedirects(urllib.request.HTTPRedirectHandler):
    max_redirections = 5

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = super().redirect_request(req, fp, code, msg, headers, _check_url(newurl))
        if new is not None and new.host != req.host:
            new.remove_header("Authorization")
        return new


def _open(req: urllib.request.Request | str, timeout: float):
    _check_url(req if isinstance(req, str) else req.full_url)
    opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=ssl_context()), _CarefulRedirects())
    return opener.open(req, timeout=timeout)


def _github_api(url: str, timeout: float = 20) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/vnd.github+json"})
    with _open(req, timeout) as resp:
        text = resp.read(MAX_ANSWER + 1)
    if len(text) > MAX_ANSWER:
        raise InstallError("the server's answer was far too long")
    answer = json.loads(text)
    if not isinstance(answer, dict):
        raise InstallError("the server's answer made no sense")
    return answer


def _safe_name(name) -> str:
    """A file or folder name from the internet, made safe to use as one."""
    return re.sub(r"[^\w.+-]", "_", str(name)).lstrip(".-")[:100] or "engine"


def _unpack_archive(path: Path, folder: Path) -> None:
    """Unpack a .tar.* or .zip into `folder`: nothing outside it, and nothing absurdly big."""
    count = total = 0

    def weigh(size: int) -> None:
        nonlocal count, total
        count, total = count + 1, total + size
        if count > MAX_FILES or total > MAX_UNPACKED:
            raise InstallError("the download is far too big for an engine")

    def check(member: tarfile.TarInfo, dest: str):
        weigh(member.size)
        return tarfile.data_filter(member, dest)

    try:
        if zipfile.is_zipfile(path):
            with zipfile.ZipFile(path) as z:
                for member in z.infolist():
                    weigh(member.file_size)
                    if member.filename.startswith("/") or ".." in Path(member.filename).parts:
                        raise InstallError("the download holds files that don't belong in it")
                z.extractall(folder)
        else:
            with tarfile.open(path) as tar:
                tar.extractall(folder, filter=check)
    except tarfile.FilterError:
        raise InstallError("the download holds files that don't belong in it") from None
    except (tarfile.TarError, zipfile.BadZipFile, EOFError):
        raise InstallError("the download was damaged") from None


# Homebrew names its packages after the macOS they're built for; newest first.
_MACOS_NAMES = (("golden_gate", 27), ("tahoe", 26), ("sequoia", 15), ("sonoma", 14), ("ventura", 13),
                ("monterey", 12))
FORMULA_API = "https://formulae.brew.sh/api/formula"


def _formula(name: str) -> dict:
    info = _github_api(f"{FORMULA_API}/{name}.json")
    version = info.get("versions", {}).get("stable")
    if info.get("name") != name or not isinstance(version, str) or _safe_name(version) != version:
        raise InstallError(f"the description of {name} made no sense")
    return info


def _dependencies(info: dict) -> list[str]:
    names = info.get("dependencies")
    return [n for n in names if isinstance(n, str) and re.fullmatch(r"\w[\w.+@-]*", n)] if isinstance(names, list) else []


def macos_major() -> int:
    try:
        return int(platform.mac_ver()[0].split(".")[0])
    except (ValueError, IndexError):
        return 13


def _bottle_file(info: dict, arch: str | None = None, major: int | None = None) -> tuple[str, str]:
    """URL and SHA-256 of the newest package built for this Mac's macOS or an older one."""
    files = info.get("bottle", {}).get("stable", {}).get("files", {})
    arch = arch or machine_arch()
    major = major or macos_major()
    prefix = "arm64_" if arch == "arm64" else ""
    for name, version in _MACOS_NAMES:
        f = files.get(prefix + name)
        if f and version <= major:
            return f["url"], f["sha256"]
    if "all" in files:
        return files["all"]["url"], files["all"]["sha256"]
    raise InstallError(f"no prebuilt {info.get('name', 'package')} for macOS {major} on this Mac")


def _is_macho(path: Path) -> bool:
    try:
        with open(path, "rb") as f:
            return f.read(4) == b"\xcf\xfa\xed\xfe"
    except OSError:
        return False


_DYLIB_COMMANDS = {0xC, 0xD, 0x80000018, 0x8000001F, 0x80000023}  # load, id, weak, re-export, upward
_PLACEHOLDERS = ("@@HOMEBREW_PREFIX@@/", "@@HOMEBREW_CELLAR@@/")


def _libraries(data: bytes | bytearray):
    """The libraries a binary names that come from its package or another one: (is it the binary's own name,
    where the name starts, how much room it has, the name). Raises struct.error, ValueError or IndexError
    on a damaged file."""
    if struct.unpack_from("<I", data, 0)[0] != 0xFEEDFACF:
        return
    off = 32
    for _ in range(struct.unpack_from("<I", data, 16)[0]):
        cmd, size = struct.unpack_from("<II", data, off)
        if size < 8:
            raise ValueError("a load command without a size")
        if cmd in _DYLIB_COMMANDS:
            start = off + struct.unpack_from("<I", data, off + 8)[0]
            name = bytes(data[start:data.index(0, start)]).decode("utf-8", "replace")
            if name.startswith((*_PLACEHOLDERS, "@rpath/")):
                yield cmd == 0xD, start, off + size - start, name
        off += size


def relink_macho(path: Path) -> list[str]:
    """Point a Homebrew-built binary's libraries (written as @@HOMEBREW_PREFIX@@/... until Homebrew
    installs it) at the package's own lib folder. Returns the library names it now loads from there."""
    data = bytearray(path.read_bytes())
    relinked, changed = [], False
    try:
        for own_name, start, room, name in list(_libraries(data)):
            if not name.startswith(_PLACEHOLDERS):
                continue  # found next to the others as it is
            new = f"@loader_path/../lib/{name.rsplit('/', 1)[1]}".encode()
            if len(new) >= room:
                raise InstallError(f"can't relink {path.name}")
            data[start:start + room] = new + b"\0" * (room - len(new))
            changed = True
            if not own_name:  # the library's own name doesn't need to exist
                relinked.append(name.rsplit("/", 1)[1])
    except (struct.error, ValueError, IndexError):
        raise InstallError(f"{path.name} is damaged") from None
    if changed:
        path.chmod(path.stat().st_mode | stat.S_IWUSR)
        path.write_bytes(bytes(data))
    return relinked


def _binaries(folder: Path) -> list[Path]:
    return [f for f in folder.rglob("*") if not f.is_symlink() and f.is_file() and _is_macho(f)]


def missing_libraries(keg: Path) -> set[str]:
    """Libraries that something in an unpacked package needs and that aren't in it (yet)."""
    out = set()
    for f in _binaries(keg):
        try:
            names = [name.rsplit("/", 1)[1] for own, _, _, name in _libraries(f.read_bytes()) if not own]
        except (struct.error, ValueError, IndexError):
            raise InstallError(f"{f.name} is damaged") from None
        out |= {n for n in names if not (keg / "lib" / n).exists()}
    return out


def relink_package(keg: Path) -> None:
    """Relink every binary in an unpacked bottle, check its libraries are there, and re-sign what
    changed (macOS refuses to run a binary whose signature no longer matches)."""
    for f in _binaries(keg):
        before = f.read_bytes()
        relinked = relink_macho(f)
        if f.read_bytes() != before:
            subprocess.run(["/usr/bin/codesign", "--force", "--sign", "-", str(f)], capture_output=True, check=True)
        for lib in relinked:
            if not (f.parent.parent / "lib" / lib).exists():
                raise InstallError(f"{f.name} needs {lib}, which isn't in the package")
        f.chmod(f.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        subprocess.run(["/usr/bin/xattr", "-d", "com.apple.quarantine", str(f)], capture_output=True)


def _expand_arg(arg: str, keg: Path) -> str:
    """"{keg}" is the package folder; a * picks the matching file (e.g. Leela's network)."""
    if "*" not in arg:
        return arg.replace("{keg}", str(keg))
    head, sep, pattern = arg.replace("{keg}", glob.escape(str(keg))).rpartition("=")
    hits = sorted(glob.glob(pattern))
    if not hits:
        raise InstallError(f"the package has no {os.path.basename(pattern)}")
    return head + sep + hits[-1]


class InstallJob(QObject):
    """Installs one catalog engine in a background thread."""

    progress = Signal(float, str)        # fraction 0..1 (or -1 when unknown), message
    finished = Signal(bool, str, str)    # ok, message, engine id

    def __init__(self, entry: CatalogEngine, registry: EngineRegistry, engines_dir: Path,
                 api_base: str = "https://api.github.com") -> None:
        super().__init__()
        self.entry, self.registry, self.engines_dir, self.api_base = entry, registry, engines_dir, api_base
        self._cancel = threading.Event()
        self._thread: threading.Thread | None = None
        self.result: tuple[bool, str, str] | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name=f"install-{self.entry.id}", daemon=True)
        self._thread.start()

    def cancel(self) -> None:
        self._cancel.set()

    def wait(self, timeout: float | None = None) -> None:
        if self._thread:
            self._thread.join(timeout)

    def _done(self, ok: bool, message: str, engine_id: str = "") -> None:
        self.result = (ok, message, engine_id)
        self.finished.emit(ok, message, engine_id)

    def _run(self) -> None:
        errors = []
        for inst in self.entry.installers_for():
            if self._cancel.is_set():
                return self._done(False, "Cancelled.")
            # A folder of its own, so the version you're using stays as it is until the new one works.
            folder = self.engines_dir / _safe_name(self.entry.id) / _safe_name(f"{self.entry.version}-{uuid.uuid4().hex[:6]}")
            try:
                folder.mkdir(parents=True)
                command = self._bottle(inst, folder) if inst.kind == "bottle" else self._github(inst, folder)
                self.progress.emit(-1, "Checking the engine works…")
                info = probe(command)
                eng = self.registry.add_engine(self.entry.name, command, "download", self.entry.id,
                                               self.entry.version, self.entry.author, info["name"])
                self._tidy(folder)
                return self._done(True, f"{info['name'] or self.entry.name} is ready.", eng.id)
            except (InstallError, ProbeError) as exc:
                errors.append(str(exc))
            except urllib.error.URLError as exc:
                errors.append(f"couldn't reach the server ({getattr(exc, 'reason', exc)})")
            except Exception as exc:  # network trouble, disk full...
                errors.append(f"{exc.__class__.__name__}: {exc}")
            shutil.rmtree(folder, ignore_errors=True)
        if self._cancel.is_set():
            return self._done(False, "Cancelled.")
        if not errors:
            return self._done(False, f"{self.entry.name} doesn't publish a build for this Mac.")
        self._done(False, "Couldn't install: " + " · ".join(errors))

    def _tidy(self, keep: Path) -> None:
        """Remove older downloads of this engine that nothing uses any more."""
        used = [Path(e.path).resolve() for e in self.registry.engines()]
        for old in keep.parent.iterdir():
            if old != keep and old.is_dir() and not any(old.resolve() in p.parents for p in used):
                shutil.rmtree(old, ignore_errors=True)

    # ---- Homebrew's prebuilt packages, without Homebrew
    def _bottle(self, inst: Installer, folder: Path) -> list:
        """Download Homebrew's prebuilt package for an engine (and the libraries it needs) straight
        from Homebrew's servers, then point the engine at those libraries. Homebrew itself isn't needed."""
        self.progress.emit(-1, "Finding the latest version…")
        info = _formula(inst.formula)
        keg = self._pour(info, folder, label=self.entry.name)
        self._add_libraries(info, keg, folder, inst.deps)
        self.progress.emit(-1, "Setting up…")
        relink_package(keg)
        binary = keg / inst.binary
        if not binary.is_file():
            raise InstallError(f"couldn't find {inst.binary} in the package")
        return [str(binary), *(_expand_arg(a, keg) for a in inst.args)]

    def _add_libraries(self, info: dict, keg: Path, folder: Path, always: tuple) -> None:
        """Copy the libraries the engine needs into its package: from the packages in `always`, then, while
        any are missing, from those Homebrew says it depends on (which change from version to version)."""
        waiting, seen = [*always, *_dependencies(info)], set()
        while waiting and (waiting[0] in always or missing_libraries(keg)):
            dep = waiting.pop(0)
            if dep in seen:
                continue
            seen.add(dep)
            if self._cancel.is_set():
                raise InstallError("Cancelled")
            if len(seen) > 25:
                raise InstallError("it needs far too many other packages")
            with tempfile.TemporaryDirectory(dir=folder) as tmp:
                dep_info = _formula(dep)
                dep_keg = self._pour(dep_info, Path(tmp), label=dep)
                (keg / "lib").mkdir(exist_ok=True)
                libs = {lib.name: lib for lib in (dep_keg / "lib").glob("*.dylib")}
                for name in list(libs) if dep in always else []:
                    shutil.copy2(libs[name], keg / "lib" / name, follow_symlinks=False)
                while wanted := missing_libraries(keg) & set(libs):  # and what those need in turn
                    for name in wanted:
                        shutil.copy2(libs[name].resolve(), keg / "lib" / name)
            waiting += _dependencies(dep_info)

    def _pour(self, info: dict, folder: Path, label: str) -> Path:
        """Download and unpack one bottle into folder; returns the package folder (its "keg")."""
        url, sha = _bottle_file(info)
        archive = folder / f"{info['name']}.tar.gz"
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Authorization": "Bearer QQ=="})
        self._download(req, archive, 0, label, sha)
        self.progress.emit(-1, "Unpacking…")
        _unpack_archive(archive, folder)
        archive.unlink()
        keg = folder / info["name"] / info["versions"]["stable"]
        if not keg.is_dir():
            kegs = [p for p in (folder / info["name"]).glob("*") if p.is_dir()]
            if not kegs:
                raise InstallError(f"the {label} package was empty")
            keg = kegs[0]
        return keg

    # ---- GitHub releases
    def _github(self, inst: Installer, folder: Path) -> list:
        pattern = inst.asset_pattern(machine_arch())
        if not pattern:
            raise InstallError("no build for this Mac")
        self.progress.emit(-1, "Finding the latest release…")
        release = _github_api(f"{self.api_base}/repos/{inst.repo}/releases/latest")
        asset = next((a for a in release.get("assets", []) if re.search(pattern, a["name"])), None)
        if asset is None:
            raise InstallError(f"the latest release has no macOS download ({release.get('tag_name', '?')})")
        target = folder / _safe_name(asset["name"])
        # GitHub states a checksum for everything uploaded since mid-2025.
        kind, _, sha = (asset.get("digest") or "").partition(":")
        self._download(asset["browser_download_url"], target, asset.get("size") or 0, self.entry.name,
                       sha if kind == "sha256" else "")
        binary = self._unpack(target, folder, inst.inner)
        binary.chmod(binary.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        subprocess.run(["/usr/bin/xattr", "-d", "com.apple.quarantine", str(binary)], capture_output=True)
        return [str(binary), *inst.args]

    def _download(self, url: str | urllib.request.Request, target: Path, size: int, label: str = "",
                  sha256: str = "") -> None:
        req = url if isinstance(url, urllib.request.Request) else urllib.request.Request(
            url, headers={"User-Agent": USER_AGENT})
        what = f"Downloading {label}…" if label else "Downloading…"
        with _open(req, 60) as resp, open(target, "wb") as out:
            total = size or int(resp.headers.get("Content-Length") or 0)
            got, digest = 0, hashlib.sha256()
            while True:
                if self._cancel.is_set():
                    raise InstallError("Cancelled")
                chunk = resp.read(256 * 1024)
                if not chunk:
                    break
                out.write(chunk)
                digest.update(chunk)
                got += len(chunk)
                if got > (total or MAX_DOWNLOAD) or got > MAX_DOWNLOAD:
                    raise InstallError("the download is bigger than it should be")
                mb = got / 1e6
                self.progress.emit(got / total if total else -1,
                                   f"{what} {mb:.1f} of {total / 1e6:.0f} MB" if total else f"{what} {mb:.1f} MB")
        if total and got != total:
            raise InstallError("the download was incomplete")
        if sha256 and digest.hexdigest() != sha256.lower():
            raise InstallError(f"the {label} download was damaged (checksum mismatch)")

    def _unpack(self, path: Path, folder: Path, inner: str) -> Path:
        if not path.name.lower().endswith((".tar.gz", ".tgz", ".tar", ".tar.xz", ".zip")):
            return path  # a plain executable
        self.progress.emit(-1, "Unpacking…")
        _unpack_archive(path, folder)
        path.unlink()
        candidates = [p for p in folder.rglob("*") if p.is_file()]
        if inner:
            candidates = [p for p in candidates if re.search(inner, p.name)]
        else:
            candidates = [p for p in candidates if p.suffix.lower() not in {".txt", ".md", ".nnue", ".pdf", ".html"}]
        if not candidates:
            raise InstallError("couldn't find the engine inside the download")
        return max(candidates, key=lambda p: p.stat().st_size)
