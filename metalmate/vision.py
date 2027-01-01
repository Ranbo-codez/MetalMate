"""Board vision: line the 8x8 grid up with a screenshot and recognise the pieces.

Recognition is template based. You calibrate once with the board in the starting
position, which gives a labelled sample of every piece type in whatever piece set
and board theme you use. Each square is reduced to a background-independent
descriptor (the piece's filled silhouette plus its brightness inside it), so a
piece sampled on a light square still matches the same piece on a dark or
highlighted square, and a profile keeps working if the board is resized.
"""
from __future__ import annotations

import functools
import io
import zipfile
import zlib
from dataclasses import dataclass
from pathlib import Path

from metalmate import mmchess as chess
import numpy as np
from PIL import Image

from .files import write_atomic
from .squares import image_to_square, square_to_image  # noqa: F401

CELL = 48            # every square is resampled to CELL x CELL pixels
POOL = 2             # descriptors are average-pooled by this factor (tolerates small misalignment)
CORNER = 0.18        # corner zones are ignored: coordinate labels live there
FRAME = 3            # outer frame (px) ignored: bleed from neighbouring squares if the crop is off
RING = (1, 6)        # band (px from the edge) used to estimate the square's background colour
INNER = (8, 12)      # band (px from the edge) just inside any frame drawn around a square
BG_TOL = 30.0        # RGB distance below which a pixel counts as background
HINT_SHADE = 0.86    # sites mark where a held piece can go by darkening the square this much (dots, rings)
HINT_TOL = 14.0      # RGB distance below which a pixel counts as such a mark
LUM_WEIGHT = 1.5     # brightness vs. silhouette weight in the descriptor
PLAIN_COLOUR = 0.6   # an empty square's colour may be this odd (highlighted) and still show plainly
PLAIN_PIECE = 4.5    # a piece fits this many times better than any other if nothing covers it
PROFILE_VERSION = 1
MOSTLY_EDGES = 0.6   # share of edges in an area from which it can't be a board
CLEAR_LINES = 0.75   # share of a board's inner grid lines that shows on a clearly visible one
MIN_LINES = 0.55     # share of a board's inner grid lines that must be visible to take it for one
TOP_BOARDS = 6       # the best-looking spots that are examined closely
GRID_SAMPLES = 200   # rows (and columns) looked at when lining the grid up; more changes nothing
MAX_GRID_OFFSET = 0.06  # a crop whose grid lines are off by more than this (in squares) isn't lined up

DESCRIPTOR = 2 * (CELL // POOL) ** 2  # numbers in one square's descriptor
PIECES = "PNBRQKpnbrqk"

START_PLACEMENT = chess.STARTING_BOARD_FEN


class CalibrationError(Exception):
    pass


class GridError(CalibrationError):
    """The board is in the starting position but the screenshot isn't lined up with its squares
    (e.g. the board moved on the page since it was found). Learning from it would make every piece
    look wrong later, so find the board again first."""


def _make_masks() -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    c = int(round(CELL * CORNER))
    corners = np.zeros((CELL, CELL), bool)
    corners[:c, :c] = corners[:c, -c:] = corners[-c:, :c] = corners[-c:, -c:] = True

    weight = np.ones((CELL, CELL), np.float32)
    weight[:FRAME, :] = weight[-FRAME:, :] = weight[:, :FRAME] = weight[:, -FRAME:] = 0
    weight[corners] = 0

    a, b = RING
    ring = np.zeros((CELL, CELL), bool)
    ring[a:CELL - a, a:CELL - a] = True
    ring[b:CELL - b, b:CELL - b] = False
    ring &= ~corners

    edge = np.ones((CELL, CELL), bool)
    edge[FRAME:CELL - FRAME, FRAME:CELL - FRAME] = False

    d = np.minimum(np.arange(CELL), np.arange(CELL)[::-1])
    band = np.minimum.outer(d, d)
    return weight, ring, edge, (band >= INNER[0]) & (band < INNER[1])


WEIGHT, RING_MASK, EDGE_MASK, INNER_MASK = _make_masks()
_LUMA = np.array([0.299, 0.587, 0.114], np.float32)


def split_squares(img: np.ndarray, across: int = 8) -> np.ndarray:
    """(H, W, 3) board crop -> its 64 squares as colour planes: (3, 64, CELL, CELL) bytes, row-major
    from the top-left. Planes of bytes keep the arithmetic that follows small and fast."""
    pil = Image.fromarray(img)
    size = across * CELL
    shrinking = pil.width >= size and pil.height >= size
    pil = pil.resize((size, size), Image.BOX if shrinking else Image.BILINEAR)
    a = np.asarray(pil)[:, :, :3]
    return a.reshape(across, CELL, across, CELL, 3).transpose(4, 0, 2, 1, 3).reshape(3, across ** 2, CELL, CELL)


_PARITY = ((np.arange(64) // 8 + np.arange(64) % 8) % 2).astype(bool)  # light/dark pattern, row-major


def _median(a: np.ndarray) -> np.ndarray:
    """Median along the last axis. Sorting whole numbers is several times faster than np.median."""
    a, n = np.sort(a, axis=-1), a.shape[-1]
    return (a[..., (n - 1) // 2].astype(np.float32) + a[..., n // 2]) / 2


def _distance2(planes: np.ndarray, colour: np.ndarray) -> np.ndarray:
    """Squared RGB distance of every pixel in (3, N, ...) planes from each of N colours, (N, 3)."""
    total = None
    for plane, c in zip(planes, np.asarray(colour, np.float32).T):
        d = plane - c.reshape(-1, *[1] * (plane.ndim - 1))
        d *= d
        total = d if total is None else np.add(total, d, out=total)
    return total


def _ring_mode(ring: np.ndarray) -> np.ndarray:
    """Most common colour in each square's edge ring, (3, N, R) -> (N, 3). Works for highlighted squares."""
    r, g, b = (ring >> 4).astype(np.int32)
    keys = r * 256 + g * 16 + b                                       # (N, R)
    n = len(keys)
    counts = np.bincount((keys + 4096 * np.arange(n)[:, None]).ravel(), minlength=4096 * n).reshape(n, 4096)
    common = keys == counts.argmax(axis=1)[:, None]
    return ((ring * common).sum(axis=-1, dtype=np.float32) / common.sum(axis=1)).T


def _backgrounds(squares: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Each square's background colour, and how odd its own colour is: 0 is the board's colour for that kind
    of square, 1 as far from it as the other kind's. Big pieces (chess.com's, say) reach into the edge ring, so a
    per-square median can land on the piece. Instead, read the board's two square colours from all
    squares of each parity and use them wherever enough of the ring still shows that colour; only
    squares that don't (highlights) fall back to their own most common edge colour."""
    ring = squares[:, :, RING_MASK]                                   # (3, 64, R)
    ring_med = _median(ring).T                                        # (64, 3)
    bg = np.empty((64, 3), np.float32)
    for parity in (False, True):
        bg[_PARITY == parity] = np.median(ring_med[_PARITY == parity], axis=0)
    showing = (_distance2(ring, bg) < BG_TOL ** 2).mean(axis=1)
    own = _ring_mode(ring)
    gap = float(np.linalg.norm(bg[0] - bg[1]))                        # (squares 0 and 1 are of both kinds)
    odd = np.linalg.norm(own - bg, axis=1) / gap if gap >= 10 else np.full(64, np.inf)  # or no board at all
    bg[showing < 0.2] = own[showing < 0.2]
    return bg, odd


def highlighted_squares(img: np.ndarray, white_bottom: bool) -> set[chess.Square]:
    """Squares coloured differently from the others of their shade: the last move, on sites that mark it."""
    own = _ring_mode(split_squares(img)[:, :, RING_MASK])
    out = set()
    for parity in (False, True):
        idx = np.flatnonzero(_PARITY == parity)
        off = np.linalg.norm(own[idx] - np.median(own[idx], axis=0), axis=1)
        out |= {image_to_square(i // 8, i % 8, white_bottom) for i in idx[off > BG_TOL].tolist()}
    return out


def _inner_backgrounds(squares: np.ndarray) -> np.ndarray:
    """The colour just inside each square's edge, read from all squares of that colour together. The
    same as the background on plain boards; themed ones frame their squares in another shade."""
    med = _median(squares[:, :, INNER_MASK]).T                        # (64, 3)
    out = np.empty((64, 3), np.float32)
    for parity in (False, True):
        out[_PARITY == parity] = np.median(med[_PARITY == parity], axis=0)
    return out


def _rows_as_bits(mask: np.ndarray) -> np.ndarray:
    """(N, CELL, CELL) booleans -> (N, CELL) whole numbers, one bit per pixel of a row."""
    packed = np.zeros((*mask.shape[:2], 8), np.uint8)
    packed[:, :, :CELL // 8] = np.packbits(mask, axis=-1, bitorder="little")
    return packed.view("<u8")[..., 0]


_EDGE_BITS = _rows_as_bits(EDGE_MASK[None])


def _flood_from_edge(open_: np.ndarray) -> np.ndarray:
    """The pixels reachable from each square's edge through `open_` pixels (up, down, left and right).
    A whole row of pixels is one number here, so spreading sideways is a couple of shifts."""
    bits = _rows_as_bits(open_)
    reach = bits & _EDGE_BITS
    one = np.uint64(1)
    while True:
        before = reach.copy()
        for _ in range(4):
            reach |= ((reach << one) | (reach >> one)) & bits
        for rows in (range(1, CELL), range(CELL - 2, -1, -1)):  # one sweep down, one sweep up
            step = -1 if rows.step > 0 else 1
            for y in rows:
                reach[:, y] |= reach[:, y + step] & bits[:, y]
        if np.array_equal(reach, before):
            break
    out = reach.astype("<u8")[..., None].view(np.uint8)[:, :, :CELL // 8]
    return np.unpackbits(out, axis=-1, bitorder="little").astype(bool)


def _silhouettes(squares: np.ndarray, bg: np.ndarray) -> np.ndarray:
    """Boolean piece masks: everything not flood-reachable from the square's edge through
    background-coloured pixels. Filling from the edge (rather than thresholding) keeps the
    inside of a white piece on a light square, as long as the piece has an outline."""
    d2 = _distance2(squares, bg)                                      # (64, C, C)
    # Textured boards need a looser match; measure the texture only on pixels near the background,
    # so piece pixels in the ring can't inflate it (which used to swallow whole pieces).
    ring = np.sort(d2[:, RING_MASK], axis=1)
    near = (ring < 45 ** 2).sum(axis=1)
    row, last = np.arange(64), np.maximum(near - 1, 0)
    spread = np.where(near > 0, (np.sqrt(ring[row, last // 2]) + np.sqrt(ring[row, (last + 1) // 2])) / 2, 0)
    tol = np.clip(spread * 3, BG_TOL, 45.0)
    similar = d2 < (tol ** 2)[:, None, None]
    similar |= _distance2(squares, _inner_backgrounds(squares)) < BG_TOL ** 2
    # The dots and rings shown while you hold a piece are part of the square, not a piece: a ring
    # around a piece would otherwise turn it into a solid disc.
    similar |= _distance2(squares, HINT_SHADE * bg) < HINT_TOL ** 2
    return ~_flood_from_edge(similar)


def _pool(a: np.ndarray) -> np.ndarray:
    a = sum(a[:, i::POOL] for i in range(POOL))
    return sum(a[:, :, i::POOL] for i in range(POOL)) / POOL ** 2


@dataclass
class Features:
    desc: np.ndarray      # (64, D) descriptors
    fill: np.ndarray      # (64,) fraction of the usable square area covered by a piece
    lum: np.ndarray       # (64,) mean brightness inside the piece (0..1)
    odd: np.ndarray       # (64,) how far the square's colour is from the board's (see _backgrounds)


def extract(img: np.ndarray) -> Features:
    squares = split_squares(img)
    bg, odd = _backgrounds(squares)
    mask = _silhouettes(squares, bg).astype(np.float32) * WEIGHT
    r, g, b = squares
    lum = (r * _LUMA[0] + g * _LUMA[1] + b * _LUMA[2]) / 255.0
    area = mask.sum(axis=(1, 2))
    desc = np.concatenate(
        [_pool(mask).reshape(64, -1), LUM_WEIGHT * _pool(lum * mask).reshape(64, -1)], axis=1
    )
    return Features(
        desc=desc.astype(np.float32),
        fill=area / WEIGHT.sum(),
        lum=(lum * mask).sum(axis=(1, 2)) / np.maximum(area, 1.0),
        odd=odd,
    )


@dataclass
class BoardProfile:
    templates: np.ndarray   # (K, D)
    labels: list[str]       # piece symbol for each template, e.g. "P", "n"
    empty_fill: float       # fill fraction separating empty squares from occupied ones

    def save(self, path: Path) -> None:
        out = io.BytesIO()
        np.savez_compressed(
            out,
            templates=self.templates,
            labels=np.array(self.labels),
            empty_fill=self.empty_fill,
            cell=CELL,
            version=PROFILE_VERSION,
        )
        write_atomic(path, out.getvalue())

    @classmethod
    def load(cls, path: Path) -> "BoardProfile | None":
        """None if the file is missing, damaged or from an incompatible version."""
        try:
            with np.load(io.BytesIO(path.read_bytes()), allow_pickle=False) as d:
                if int(d["version"]) != PROFILE_VERSION or int(d["cell"]) != CELL:
                    return None
                templates, labels = d["templates"].astype(np.float32), [str(s) for s in d["labels"]]
                empty_fill = float(d["empty_fill"])
        except (OSError, KeyError, ValueError, TypeError, EOFError, zipfile.BadZipFile, zlib.error):
            return None
        if templates.shape != (len(labels), DESCRIPTOR) or not set(PIECES) <= set(labels) or \
                not np.isfinite(templates).all() or not 0 < empty_fill < 1:
            return None
        return cls(templates, labels, empty_fill)


@dataclass
class Recognition:
    grid: list[list[str]]   # 8x8 piece symbols as seen on screen ('.' = empty), row 0 = top
    fill: np.ndarray        # (8, 8)
    margin: np.ndarray      # (8, 8) runner-up distance / best distance; near 1 = unsure
    clear: np.ndarray       # (8, 8) whether the square shows plainly: nothing covers it, and no doubt what's on it

    def placement(self, white_bottom: bool) -> str:
        """Board FEN (piece placement only) for the given orientation."""
        board = chess.Board(None)
        for r in range(8):
            for c in range(8):
                sym = self.grid[r][c]
                if sym != ".":
                    board.set_piece_at(image_to_square(r, c, white_bottom), chess.Piece.from_symbol(sym))
        return board.board_fen()

    def starting_squares(self) -> bool:
        """Whether exactly the 32 home squares are occupied, whatever the pieces were read as."""
        return all((s != ".") == (r in (0, 1, 6, 7)) for r, row in enumerate(self.grid) for s in row)

    def start_orientation(self) -> bool | None:
        """If the screen shows the initial position, whether White is at the bottom."""
        for white_bottom in (True, False):
            if self.placement(white_bottom) == START_PLACEMENT:
                return white_bottom
        return None

    def text(self) -> str:
        return "\n".join(" ".join(row) for row in self.grid)


def off_by_whole_squares(img: np.ndarray) -> bool:
    """Whether the board is a whole square (or several) away from a crop that should show just it: an outer
    row or column isn't board. The grid lines still match then, so only the squares' colours tell."""
    if min(img.shape[:2]) < 64:
        return False
    colour = _ring_mode(split_squares(img)[:, :, RING_MASK]).reshape(8, 8, 3)
    parity = _PARITY.reshape(8, 8)
    inner = np.zeros((8, 8), bool)
    inner[1:7, 1:7] = True
    light, dark = (np.median(colour[inner & (parity == p)], axis=0) for p in (False, True))
    gap = float(np.linalg.norm(light - dark))
    if gap < 20:
        return False  # not a board at all
    own = np.where(parity[..., None], dark, light)
    strange = np.linalg.norm(colour - own, axis=-1) > 0.5 * gap
    return any(line.sum() >= 4 for line in (strange[0], strange[7], strange[:, 0], strange[:, 7]))


def grid_misalignment(img: np.ndarray) -> float | None:
    """How far (in squares) the board's grid lines are from where a crop of exactly the 8x8 squares
    puts them; None when no clear grid shows (e.g. a heavily textured board: then we can't tell)."""
    h, w = img.shape[:2]
    found = refine_grid(img, 0, 0, w, h)
    if found is None:
        return None
    x, y, gw, gh = found
    return max(abs(x) / (w / 8), abs(y) / (h / 8), abs(gw - w) / (w / 8), abs(gh - h) / (h / 8))


@functools.lru_cache(maxsize=1)
def _opening_positions() -> dict[bytes, chess.Board]:
    """The starting position and everything one or two moves can make of it, by which squares are
    occupied (White at the bottom, row by row from the top). All 32 pieces are still there, and the
    occupied squares alone tell which position it is."""
    out: dict[bytes, chess.Board] = {}

    def add(board: chess.Board, plies: int) -> None:
        key = np.array([board.piece_at(image_to_square(r, c, True)) is not None for r in range(8) for c in range(8)])
        out.setdefault(key.tobytes(), board.copy())
        if plies:
            for move in list(board.legal_moves):
                board.push(move)
                add(board, plies - 1)
                board.pop()

    add(chess.Board(), 2)
    return out


def calibrate(img: np.ndarray, features: Features | None = None) -> tuple[BoardProfile, bool]:
    """Build a profile from a screenshot of the board in the starting position, or one or two moves
    into the game (playing Black, you may never see the starting position).
    Returns the profile and whether White is at the bottom of the screen."""
    f = features or extract(img)
    fill = f.fill.reshape(8, 8)
    ranked = np.argsort(-f.fill)
    occupied = np.zeros(64, bool)
    occupied[ranked[:32]] = True
    empty_max, occupied_min = float(f.fill[~occupied].max()), float(f.fill[occupied].min())
    # Only a few pieces have left the outer two rows, so those still tell which side is which.
    lum = np.where(occupied, f.lum, np.nan).reshape(8, 8)
    with np.errstate(all="ignore"):
        white_bottom = bool(np.nanmean(lum[6:8]) > np.nanmean(lum[0:2]))
    position = _opening_positions().get((occupied if white_bottom else occupied[::-1]).tobytes())
    if position is None or occupied_min < 0.04 or occupied_min < empty_max * 1.5:
        raise CalibrationError(
            "That doesn't look like the starting position. Make sure the selection covers "
            "exactly the 8x8 squares and every piece is on its starting square, then try again.\n\n"
            f"(occupied-square fill {occupied_min:.3f} vs empty-square fill {empty_max:.3f})"
        )
    off = grid_misalignment(img)
    if off is not None and off > MAX_GRID_OFFSET:
        raise GridError(
            "The selection isn't lined up with the board's squares (it's off by about "
            f"{off:.0%} of a square). Mark the board again with “Choose window…” or select exactly the 8x8 "
            "squares, then try again."
        )

    idx = [int(i) for i in np.flatnonzero(occupied)]
    labels = [position.piece_at(image_to_square(i // 8, i % 8, white_bottom)).symbol() for i in idx]
    threshold = empty_max + 0.35 * (occupied_min - empty_max)
    return BoardProfile(f.desc[idx].copy(), labels, threshold), white_bottom


def recognize(img: np.ndarray, profile: BoardProfile, features: Features | None = None) -> Recognition:
    """Read the pieces. `features` (from extract) saves the work when several profiles are tried."""
    f = features or extract(img)
    t = profile.templates
    d2 = (f.desc ** 2).sum(1)[:, None] - 2 * f.desc @ t.T + (t ** 2).sum(1)[None, :]
    d2 = np.maximum(d2, 0)
    labels = np.array(profile.labels)
    best = d2.argmin(axis=1)
    best_d = d2[np.arange(64), best]
    rival = np.where(labels[None, :] == labels[best][:, None], np.inf, d2).min(axis=1)
    margin = rival / np.maximum(best_d, 1e-6)

    grid = []
    for r in range(8):
        row = []
        for c in range(8):
            i = r * 8 + c
            row.append("." if f.fill[i] < profile.empty_fill else str(labels[best[i]]))
        grid.append(row)
    empty = f.fill < profile.empty_fill
    clear = np.where(empty, f.odd <= PLAIN_COLOUR, margin >= PLAIN_PIECE)
    return Recognition(grid, f.fill.reshape(8, 8), margin.reshape(8, 8), clear.reshape(8, 8))


def _line_strength(lines: np.ndarray) -> np.ndarray:
    """How strong an edge there is between neighbouring pixels along `lines` (N, length, 3): the median
    over the lines, so (length - 1,)."""
    steps = np.abs(np.diff(lines.astype(np.int16), axis=1))
    return _median(steps.sum(axis=-1, dtype=np.int16).T)


def _fit_lines(profile: np.ndarray, start: float, step: float) -> tuple[float, float, float]:
    """Find 9 evenly spaced grid lines in an edge-strength profile near the guess.
    Returns (start, step, strength ratio vs. the profile's median)."""
    p = np.convolve(profile, [0.5, 1.0, 0.5], mode="same")
    steps = np.arange(step * 0.94, step * 1.06, 0.1)[:, None, None]
    starts = np.arange(start - 0.3 * step, start + 0.3 * step, 0.5)[None, :, None]
    k = np.arange(9)[None, None, :]
    # A boundary at continuous coordinate X sits between pixels X-1 and X, i.e. diff index X-1.
    pos = starts + k * steps - 1
    inside = (pos >= 0) & (pos <= len(p) - 1)
    pos = np.where(inside, pos, 0.0)
    left = pos.astype(np.intp)
    share = pos - left
    vals = (p[left] * (1 - share) + p[np.minimum(left + 1, len(p) - 1)] * share) * inside
    score = vals[..., 1:8].sum(-1) + 0.5 * (vals[..., 0] + vals[..., 8])
    i, j = np.unravel_index(score.argmax(), score.shape)
    best_step, best_start = float(steps[i, 0, 0]), float(starts[0, j, 0])
    inner = vals[i, j, 1:8].mean()
    return best_start, best_step, float(inner / max(np.median(p), 1.0))


def refine_grid(img: np.ndarray, x: float, y: float, w: float, h: float) -> tuple[float, float, float, float] | None:
    """Snap a rough board rectangle (in img pixels) onto the real square boundaries.

    Horizontally adjacent squares always alternate colour, so a true vertical grid line
    shows an edge in almost every row: the per-column *median* edge strength peaks there
    and is barely affected by pieces. Same for rows. Every few rows (columns) are enough for
    the median; the positions along them keep the picture's full sharpness.
    Returns None if no clear grid is found.
    """
    r0, r1 = int(max(0, y + 0.05 * h)), int(min(img.shape[0], y + 0.95 * h))
    c0, c1 = int(max(0, x + 0.05 * w)), int(min(img.shape[1], x + 0.95 * w))
    if r1 - r0 < 16 or c1 - c0 < 16:
        return None
    rows = img[r0:r1:max(1, (r1 - r0) // GRID_SAMPLES), :, :3]
    cols = img[:, c0:c1:max(1, (c1 - c0) // GRID_SAMPLES), :3].transpose(1, 0, 2)
    bx, sx, qx = _fit_lines(_line_strength(rows), x, w / 8)
    by, sy, qy = _fit_lines(_line_strength(cols), y, h / 8)
    if min(qx, qy) < 3.0 or abs(sx - sy) > 0.04 * max(sx, sy):
        return None
    return bx, by, 8 * sx, 8 * sy


def _checker_contrast(crop: np.ndarray) -> float:
    """How strongly the squares' background colours alternate like a chessboard.
    ~1 for a real board, ~0 for anything else."""
    bg = _median(split_squares(crop)[:, :, RING_MASK]).T.reshape(8, 8, 3)
    parity = (np.add.outer(np.arange(8), np.arange(8)) % 2).astype(bool)
    a, b = bg[parity], bg[~parity]
    spread = (np.median(np.linalg.norm(a - np.median(a, 0), axis=1))
              + np.median(np.linalg.norm(b - np.median(b, 0), axis=1)))
    gap = np.linalg.norm(np.median(a, 0) - np.median(b, 0))
    return float(gap / (gap + spread + 1e-6))


def shows_board(img: np.ndarray) -> bool:
    """Whether a crop shows a chessboard's grid of alternating squares, readable or not."""
    if min(img.shape[:2]) < 64:
        return False
    found = refine_grid(img, 0, 0, img.shape[1], img.shape[0])
    if found is None:
        return False
    x, y, w, h = (int(round(v)) for v in found)
    crop = img[max(0, y):y + h, max(0, x):x + w]
    return min(crop.shape[:2]) >= 64 and _checker_contrast(crop) > 0.6


def _settle(img: np.ndarray, x: float, y: float, w: float, h: float) -> tuple[float, float]:
    """A spot that fits a board's grid, or the one a whole square beside it, whichever has more squares in
    the board's two colours. With part of the board hidden (by a popup, say) they fit the grid equally well."""
    sx, sy = w / 8, h / 8
    left, top, right, bottom = (int(round(v)) for v in (x - sx, y - sy, x + 9 * sx, y + 9 * sy))
    if min(right - left, bottom - top) < 80:
        return x, y
    H, W = img.shape[:2]
    area = np.zeros((bottom - top, right - left, 3), np.uint8)  # the board and one square more on every side
    t, l, b, r = max(0, top), max(0, left), min(H, bottom), min(W, right)
    area[t - top:b - top, l - left:r - left] = img[t:b, l:r, :3]
    rows, cols = y + sy * np.arange(-1, 9), x + sx * np.arange(-1, 9)
    on_page = np.logical_and.outer((rows > -sy / 2) & (rows < H - sy / 2), (cols > -sx / 2) & (cols < W - sx / 2))
    colour = _ring_mode(split_squares(area, 10)[:, :, RING_MASK])                              # (100, 3)
    parity = np.add.outer(np.arange(10), np.arange(10)).ravel() % 2
    # The board's colours are the ones that are common on squares of one kind and not on the other's. The
    # page around it, or a popup over it, covers both kinds alike.
    bins = (colour // 32).astype(np.int64) @ np.array([64, 8, 1])
    counts = [np.bincount(bins[(parity == p) & on_page.ravel()], minlength=512) for p in (0, 1)]
    own = np.empty((2, 3), np.float32)
    for p in (0, 1):
        shade = (counts[p] - counts[1 - p]).argmax()
        own[p] = colour[(bins == shade) & (parity == p) & on_page.ravel()].mean(axis=0) if counts[p][shade] else 0
    gap = float(np.linalg.norm(own[0] - own[1]))
    if gap < 20:
        return x, y
    fits = (np.linalg.norm(colour - own[parity], axis=1) < 0.5 * gap).reshape(10, 10) & on_page
    shifts = [(0, 0), *((dy, dx) for dy in (-1, 0, 1) for dx in (-1, 0, 1) if dx or dy)]  # as it is, unless better
    dy, dx = max(shifts, key=lambda d: fits[1 + d[0]:9 + d[0], 1 + d[1]:9 + d[1]].sum())
    return x + dx * sx, y + dy * sy


def _by_importance(candidates: list[tuple]) -> list[tuple]:
    """Which of the spots (score, x, y, size), best score first, to examine, and in what order. Pages show
    small boards too (previews, other games); the one being played on is the biggest, even if pieces and
    marks hide more of its lines. But that's only between boards beside each other: of spots on top of each
    other (the same board, a little off in size or place) the one that shows the most lines comes first."""
    spots: list[tuple] = []
    for c in candidates:
        _, x, y, L = c
        if all(max(0, min(x + L, a + m) - max(x, a)) * max(0, min(y + L, b + m) - max(y, b)) < 0.1 * min(L, m) ** 2
               for _, a, b, m in spots):
            spots.append(c)
    clear = sorted((c for c in spots if c[0] >= CLEAR_LINES), key=lambda c: -c[3])
    return (clear + [c for c in spots if c not in clear] + [c for c in candidates if c not in spots])[:TOP_BOARDS]


def find_board(img: np.ndarray, min_board_px: float = 160) -> tuple[float, float, float, float] | None:
    """Locate an 8x8 board anywhere in a screenshot. Returns (x, y, w, h) in img pixels.

    Every internal grid line of a board is an unbroken edge across the whole board (squares
    alternate colour, and pieces stay inside their squares). So for each candidate square size
    we score every position by how much of the 7 vertical and 7 horizontal internal lines are
    edges, using cumulative sums so each candidate costs a handful of lookups.
    """
    h0, w0 = img.shape[:2]
    scale = min(1.0, 560 / max(h0, w0))
    small = np.asarray(
        Image.fromarray(img).resize((max(1, round(w0 * scale)), max(1, round(h0 * scale))), Image.BOX),
        np.int16,
    )[:, :, :3]
    H, W = small.shape[:2]
    # 2-px differences so an anti-aliased boundary still registers on both of its pixels.
    ex = np.zeros((H, W), bool)
    ex[:, 1:-1] = np.abs(small[:, 2:] - small[:, :-2]).sum(-1) > 36
    ey = np.zeros((H, W), bool)
    ey[1:-1, :] = np.abs(small[2:] - small[:-2]).sum(-1) > 36
    cy = np.zeros((H + 1, W), np.float32)   # cy[y, x]: edges in column x above y
    np.cumsum(ex, axis=0, out=cy[1:])
    cx = np.zeros((H, W + 1), np.float32)   # cx[y, x]: edges in row y left of x
    np.cumsum(ey, axis=1, out=cx[:, 1:])

    # Try every size, big ones first. Most sizes and spots are ruled out without looking at them one by
    # one: a spot can't score more than the best runs of edges found anywhere in its columns and rows.
    candidates = []
    s_min = max(6.0, min_board_px * scale / 8)
    for s in np.arange(s_min, min(H, W) / 8 + 0.01, 0.25)[::-1]:
        L = int(round(8 * s))
        ny, nx = H - L + 1, W - L + 1
        if ny <= 0 or nx <= 0:
            continue
        offsets = [int(round(k * s)) for k in range(1, 8)]
        down = cy[L:] - cy[:ny]           # edges on the L pixels below each spot...
        across = cx[:, L:] - cx[:, :nx]   # ...and to the right of it
        col, row = down.max(axis=0), across.max(axis=1)
        best_x = sum(col[o:o + nx] for o in offsets)
        best_y = sum(row[o:o + ny] for o in offsets)
        # With plenty of good spots in hand, only clear ones are still of interest.
        enough = candidates[TOP_BOARDS - 1][0] if len(candidates) >= TOP_BOARDS else 0.0
        need = 14 * L * max(MIN_LINES, min(CLEAR_LINES, enough))
        ys = np.flatnonzero(best_y + best_x.max() >= need)
        xs = np.flatnonzero(best_x + best_y.max() >= need)
        if not len(ys) or not len(xs):
            continue
        if 3 * len(ys) * len(xs) < ny * nx:
            total = sum(down[np.ix_(ys, xs + o)] + across[np.ix_(ys + o, xs)] for o in offsets)
        else:  # nearly everywhere (a page full of pictures): one block is quicker than picking
            ys, xs = np.arange(ys[0], ys[-1] + 1), np.arange(xs[0], xs[-1] + 1)
            (t, b), (l, r) = (ys[0], ys[-1] + 1), (xs[0], xs[-1] + 1)
            total = np.zeros((len(ys), len(xs)), np.float32)
            for o in offsets:
                total += down[t:b, l + o:r + o]
                total += across[t + o:b + o, l:r]
        i, j = divmod(int(total.argmax()), len(xs))
        x0, y0, score = int(xs[j]), int(ys[i]), float(total[i, j]) / (14 * L)
        # On a board the lines are edges and the squares mostly aren't; in a photo or a video everything is.
        if score < MIN_LINES or float(ex[y0:y0 + L, x0:x0 + L].mean()) > MOSTLY_EDGES:
            continue
        candidates.append((score, x0, y0, L))
        candidates.sort(reverse=True)

    for score, x0, y0, L in _by_importance(candidates):
        if _checker_contrast(small[y0:y0 + L, x0:x0 + L].astype(np.uint8)) < 0.3:
            continue  # nothing like a chessboard, even allowing for the shrunken picture
        x, y, side = x0 / scale, y0 / scale, L / scale
        refined = refine_grid(img, x, y, side, side)
        if refined is not None:
            x, y, w, h = refined
        else:
            w = h = side
        x, y = _settle(img, x, y, w, h)
        xi, yi = int(round(x)), int(round(y))
        crop = img[max(0, yi):yi + int(round(h)), max(0, xi):xi + int(round(w))]
        if min(crop.shape[:2]) >= 64 and _checker_contrast(crop) > 0.6:
            return x, y, w, h
    return None


# Why calibration failed, in plain words. `kind` lets the UI offer the right fix.
BLANK, NOT_A_BOARD, NOT_START = "blank", "not_a_board", "not_start"


def is_blank(img: np.ndarray, spread: float = 1.0) -> bool:
    """Whether a screenshot is one flat colour (a window that isn't drawn, or that we may not see)."""
    return float(img[::max(1, img.shape[0] // 96), ::max(1, img.shape[1] // 96)].std()) < spread


def explain_calibration_failure(img: np.ndarray | None, features: Features | None = None) -> tuple[str, str]:
    """Returns (kind, message) for a screenshot that calibrate() rejected."""
    if img is None or img.size == 0 or is_blank(img, 6.0):
        return BLANK, ("The screenshot of that window came back blank, so macOS isn't letting MetalMate see it. "
                       "Allow MetalMate under Screen Recording in System Settings, then relaunch MetalMate "
                       "(macOS only applies that permission after a relaunch).")
    if img.shape[0] < 64 or img.shape[1] < 64 or _checker_contrast(img) < 0.5:
        return NOT_A_BOARD, ("The marked area doesn't line up with a chessboard any more. The page may have "
                             "scrolled, zoomed or resized. Use “Choose window…” to mark the board again.")
    pieces = int(((features or extract(img)).fill > 0.12).sum())
    return NOT_START, (f"I can see about {pieces} pieces, but learning a new board needs the starting position "
                       "(all 32 pieces on their home squares). Start a new game or open an analysis board in the "
                       "starting position. MetalMate will then learn the board by itself, or press Calibrate.")
