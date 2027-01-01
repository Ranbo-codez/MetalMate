"""How a game ended. Sites cover the board a moment after the last move: chess.com first puts badges on the
two kings, then a popup over the middle. So the last move is worked out from the squares that still show
plainly, and the popup's own words tell the result when the board can't: resigning, running out of time,
a draw by agreement."""
from __future__ import annotations

import re
from dataclasses import dataclass

import numpy as np
from metalmate import mmchess as chess

from .squares import image_to_square

ENOUGH_SQUARES = 16  # with fewer showing plainly, too much would fit
NEARLY_ALL = 54      # only badges cover the board: what shows is as good as the whole position


def _plain_squares(rec, white_bottom: bool) -> dict[chess.Square, str]:
    return {image_to_square(int(r), int(c), white_bottom): rec.grid[r][c] for r, c in zip(*np.nonzero(rec.clear))}


def still_there(board: chess.Board, rec, white_bottom: bool) -> bool:
    """Whether the game's board shows around whatever covers it: enough squares, and most of them unchanged."""
    seen = _plain_squares(rec, white_bottom)
    same = sum(str(board.piece_at(sq) or ".") == symbol for sq, symbol in seen.items())
    return len(seen) >= ENOUGH_SQUARES and same >= 0.8 * len(seen)


@dataclass(frozen=True)
class Ending:
    result: str   # "1-0", "0-1", "1/2-1/2", or "*" for an aborted game
    how: str      # "Checkmate", "Resignation", "Timeout"...

    @property
    def winner(self) -> chess.Color | None:
        return {"1-0": chess.WHITE, "0-1": chess.BLACK}.get(self.result)


# Ways to end that the last position has to show. So if the game's board doesn't, a move is missing.
_BY_POSITION = {"Checkmate": chess.Board.is_checkmate, "Stalemate": chess.Board.is_stalemate,
                "Insufficient Material": chess.Board.is_insufficient_material}


def last_moves(board: chess.Board, rec, white_bottom: bool, ending: Ending | None = None) -> list[chess.Move]:
    """The last move of a game whose board is partly covered (or the last two, if the one before was missed as
    well). Empty unless exactly one fits every square that shows plainly.

    What shows has to prove that the move was played. With `ending` the site has said that the game is over:
    then a piece that left its square isn't just being held. And if it ended with, say, checkmate, the last move may
    even lie under the popup, as long as only one is possible that does that."""
    seen = _plain_squares(rec, white_bottom)
    if len(seen) < ENOUGH_SQUARES:
        return []
    b = board.copy()

    def misses() -> int:
        return sum(str(b.piece_at(sq) or ".") != symbol for sq, symbol in seen.items())

    def ways(plies: int, so_far: tuple = ()):
        for move in list(b.legal_moves):
            b.push(move)
            if plies > 1:
                yield from ways(plies - 1, (*so_far, move))
            else:
                yield misses(), (*so_far, move)
            b.pop()

    def after(moves: tuple, ask):
        for move in moves:
            b.push(move)
        answer = ask(b)
        for _ in moves:
            b.pop()
        return answer

    def proven(moves: tuple, miss: int) -> bool:
        """Whether moves that fit better than any other were really played."""
        goal = moves[-1].to_square
        arrived = after(moves, lambda b: seen.get(goal) == str(b.piece_at(goal)))
        over = after(moves, lambda b: b.is_game_over() or b.is_repetition() or b.halfmove_clock >= 100)
        badges = after(moves, lambda b: not any(b.king(colour) in seen for colour in (chess.WHITE, chess.BLACK)))
        # Badges can hide where the piece went. A piece somebody holds over the board can't pass for that: it doesn't
        # cover both kings. And once the site says that the game is over, nobody is holding one.
        left = miss == 0 and all(m.from_square in seen for m in moves) and all(m.to_square in seen for m in moves[:-1])
        return over and arrived or left and (ending is not None or len(seen) >= NEARLY_ALL and (arrived or badges))

    def search(ends=None) -> list[chess.Move]:
        for plies in (1, 2):
            if ends and ending.winner is not None and (b.turn == ending.winner) != (plies == 1):
                continue
            found = [(miss, moves) for miss, moves in ways(plies) if miss <= 1]
            if ends:
                found = [(miss, moves) for miss, moves in found if after(moves, ends)]
            if not found:
                continue
            best = min(miss for miss, _ in found)
            fitting = [moves for miss, moves in found if miss == best]
            if len({tuple((m.from_square, m.to_square) for m in moves) for moves in fitting}) == 1:
                # If they differ only in what a pawn became out of sight, it's the queen.
                moves = min(fitting, key=lambda way: sum(m.promotion not in (None, chess.QUEEN) for m in way))
                if ends or best < unplayed and proven(moves, best):
                    return list(moves)
            if best == 0:
                break
        return []

    unplayed, ends = misses(), _BY_POSITION.get(ending.how) if ending else None
    if ends and not ends(b) and (moves := search(ends)):
        return moves
    return search() if unplayed else []  # 0: nothing that shows has changed


_WAYS = (
    (r"time ?out vs\.? insufficient( mating)? material", "Timeout vs Insufficient Material"),
    (r"check ?mate", "Checkmate"), (r"resign(ation|ed|s)", "Resignation"), (r"abandon(ment|ed)|left the game", "Abandonment"),
    (r"stale ?mate", "Stalemate"), (r"insufficient( mating)? material", "Insufficient Material"),
    (r"repetition", "Repetition"), (r"(50|fifty)[- ]moves?", "Fifty Moves"), (r"agreement", "Agreement"),
    (r"time ?out|on time|time forfeit|out of time", "Timeout"),
)
_ME = re.compile(r"^you (won|win|beat)\b", re.I)
_NOT_ME = re.compile(r"^you (lost|lose)\b", re.I)
_SIDE = re.compile(r"\b(white|black) (?:is victorious|won|wins)\b", re.I)
_SOMEONE = re.compile(r"^(?!you\b)\S.{0,40}? (won|wins)[!.]?$", re.I)
_DRAW = re.compile(r"^(it'?s a |game )?(draw|drawn|stalemate)\b|\W draw$|^½|1/2-1/2", re.I)
_ABORTED = re.compile(r"^game aborted\b", re.I)


def _way(text: str) -> str:
    return next((name for pattern, name in _WAYS if re.search(rf"\b({pattern})\b", text, re.I)), "")


def read_ending(lines: list[str], me: chess.Color, whole_page: bool = False) -> Ending | None:
    """What a site's text says about the end of the game (English), seen by the player of `me`; None if it
    doesn't say. "X won" alone could be anything, so the way it ended has to be there too: soon after it (an
    advert beside the popup may come between), or with `whole_page`, where much else is written, in the same line."""
    won, lost = ("1-0", "0-1") if me == chess.WHITE else ("0-1", "1-0")
    lines = [" ".join(line.split()) for line in lines if line.strip()]
    for i, line in enumerate(lines):
        how = _way(line) or next((w for w in map(_way, [] if whole_page else lines[i + 1:i + 5]) if w), "")
        if _ABORTED.search(line):
            return Ending("*", "Aborted")
        if not how:
            continue
        if side := _SIDE.search(line):
            return Ending("1-0" if side[1].lower() == "white" else "0-1", how)
        if _ME.search(line):
            return Ending(won, how)
        if _DRAW.search(line):
            return Ending("1/2-1/2", how)
        if _NOT_ME.search(line) or _SOMEONE.search(line):
            return Ending(lost, how)
    return None
