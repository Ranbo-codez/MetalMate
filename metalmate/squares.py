"""Where a chess square is on screen: rows and columns of the board as you see it."""
from __future__ import annotations

from metalmate import mmchess as chess


def image_to_square(row: int, col: int, white_bottom: bool) -> chess.Square:
    """Map a screen cell (row 0 = top) to a chess square."""
    if white_bottom:
        return chess.square(col, 7 - row)
    return chess.square(7 - col, row)


def square_to_image(square: chess.Square, white_bottom: bool) -> tuple[int, int]:
    """Inverse of image_to_square: (row, col) on screen."""
    f, r = chess.square_file(square), chess.square_rank(square)
    if white_bottom:
        return 7 - r, f
    return r, 7 - f
