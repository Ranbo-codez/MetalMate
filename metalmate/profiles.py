"""Saved board calibrations ("board profiles"), one per piece set / board theme."""
from __future__ import annotations

import io
import re
import time
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path

import numpy as np
from PIL import Image

from .files import load_json, save_json, write_atomic
from .vision import BoardProfile, Features, Recognition, extract, recognize


@dataclass
class ProfileMeta:
    id: str
    name: str
    created: float
    updated: float

    @property
    def created_text(self) -> str:
        return time.strftime("%d %b %Y", time.localtime(self.created))


POOR_MATCH = 0.7  # below this the pieces are being read with the wrong shapes, however legal the result looks
GOOD_MATCH = 1.0  # plausibility of a profile that fits the board: about 3; one for another piece set: under 0.5


def possible_material(pieces) -> bool:
    """Whether these pieces ("P", "n"...) can occur in a game: every extra queen, rook, bishop or knight
    is a promoted pawn. Engines refuse anything else (Stockfish quits)."""
    pieces = list(pieces)
    for pawn, start in (("P", {"N": 2, "B": 2, "R": 2, "Q": 1}), ("p", {"n": 2, "b": 2, "r": 2, "q": 1})):
        promoted = sum(max(0, pieces.count(p) - n) for p, n in start.items())
        if pieces.count(pawn) + promoted > 8:
            return False
    return True


def plausibility(rec: Recognition) -> float | None:
    """How believable a recognition is as a real chess position (None = impossible).
    Works for either orientation."""
    flat = [s for row in rec.grid for s in row]
    if flat.count("K") != 1 or flat.count("k") != 1:
        return None
    if flat.count("P") > 8 or flat.count("p") > 8:
        return None
    if sum(s.isupper() for s in flat) > 16 or sum(s.islower() for s in flat) > 16:
        return None
    if any(s in "Pp" for s in rec.grid[0] + rec.grid[7]) or not possible_material(flat):
        return None
    occupied = rec.margin[np.array([[s != "." for s in row] for row in rec.grid])]
    return float(np.mean(np.log(np.clip(occupied, 1.0, 50.0)))) if occupied.size else 0.0


def mostly_sure(rec: Recognition) -> bool:
    """Whether most pieces are recognised beyond doubt. Then the board looks the way it was learned, even if
    the position as a whole makes no sense (a piece in the air, a popup over a corner)."""
    occupied = rec.margin[np.array([[s != "." for s in row] for row in rec.grid])]
    return bool(occupied.size) and float((np.log(np.maximum(occupied, 1.0)) >= GOOD_MATCH).mean()) >= 0.75


class ProfileStore:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)
        self._index_path = root / "index.json"
        self._cache: dict[str, BoardProfile] = {}
        self.version = 0  # goes up whenever a board is learned or deleted
        self.notes: list[str] = []
        self._metas = self._read_index()

    def _read_index(self) -> dict[str, ProfileMeta]:
        """The list of boards. Learned boards the list doesn't know (it was lost or damaged) are added again."""
        metas = {}
        for d in load_json(self._index_path, list, self.notes.append) or []:
            try:
                meta = ProfileMeta(str(d["id"]), str(d["name"]), float(d["created"]), float(d["updated"]))
            except (KeyError, TypeError, ValueError):
                continue
            if re.fullmatch(r"\w+", meta.id):
                metas[meta.id] = meta
        for f in self.root.glob("*.npz"):
            if f.stem not in metas and re.fullmatch(r"\w+", f.stem) and BoardProfile.load(f) is not None:
                metas[f.stem] = ProfileMeta(f.stem, "Recovered board", f.stat().st_mtime, f.stat().st_mtime)
                self.notes.append(f"board {f.stem} was missing from the list; added it again")
        return metas

    def _write_index(self) -> None:
        self.version += 1
        save_json(self._index_path, [asdict(m) for m in self._metas.values()])

    def list(self) -> list[ProfileMeta]:
        return sorted(self._metas.values(), key=lambda m: -m.updated)

    def get(self, profile_id: str | None) -> ProfileMeta | None:
        return self._metas.get(profile_id) if profile_id else None

    def preview_path(self, profile_id: str) -> Path:
        return self.root / f"{profile_id}.jpg"

    def load(self, profile_id: str | None) -> BoardProfile | None:
        if not profile_id or profile_id not in self._metas:
            return None
        if profile_id not in self._cache:
            profile = BoardProfile.load(self.root / f"{profile_id}.npz")
            if profile is None:
                return None
            self._cache[profile_id] = profile
        return self._cache[profile_id]

    def save(self, profile: BoardProfile, name: str, preview: np.ndarray, profile_id: str | None = None) -> ProfileMeta:
        now = time.time()
        if profile_id and profile_id in self._metas:
            meta = self._metas[profile_id]
            meta.updated = now
        else:
            meta = ProfileMeta(uuid.uuid4().hex[:12], name, now, now)
            self._metas[meta.id] = meta
        self._cache[meta.id] = profile  # usable right away, whether or not the disk plays along
        self.version += 1
        try:
            profile.save(self.root / f"{meta.id}.npz")
            img = Image.fromarray(preview)
            img.thumbnail((240, 240))
            jpg = io.BytesIO()
            img.save(jpg, "JPEG", quality=70)
            write_atomic(self.preview_path(meta.id), jpg.getvalue())
            self._write_index()
        except OSError as exc:
            self.notes.append(f"couldn't save the board “{meta.name}”: {exc}")
        return meta

    def rename(self, profile_id: str, name: str) -> None:
        if profile_id in self._metas:
            self._metas[profile_id].name = name
            self._write_index()

    def delete(self, profile_id: str) -> None:
        self._metas.pop(profile_id, None)
        self._cache.pop(profile_id, None)
        for ext in ("npz", "jpg"):
            (self.root / f"{profile_id}.{ext}").unlink(missing_ok=True)
        self._write_index()

    def named(self, name: str) -> ProfileMeta | None:
        return next((m for m in self.list() if m.name == name), None)

    def pick_best(self, img: np.ndarray, features: Features | None = None) -> tuple[str, Recognition] | None:
        """The profile that reads this screenshot as the most believable position, if any really fits."""
        best = None
        features = features or extract(img)
        for meta in self.list():
            profile = self.load(meta.id)
            if profile is None:
                continue
            rec = recognize(img, profile, features)
            score = plausibility(rec)
            if score is not None and score >= GOOD_MATCH and (best is None or score > best[0]):
                best = (score, meta.id, rec)
        return (best[1], best[2]) if best else None
