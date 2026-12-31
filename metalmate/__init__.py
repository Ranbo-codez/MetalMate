"""MetalMate: screenshot a chessboard, follow the game, show the engine's best move."""
import os as _os

__version__ = "1.5.0"

# numpy's matrix library would start one thread per processor core and leave them spinning after every
# little multiplication: two seconds of processor time to look at one board. One thread is plenty. It
# reads this when it's loaded, by the import below; the engines we start must not inherit it. (The
# helper that draws the guides doesn't use numpy at all.)
if _os.environ.get("METALMATE_ROLE") != "overlay" and "OPENBLAS_NUM_THREADS" not in _os.environ:
    _os.environ["OPENBLAS_NUM_THREADS"] = "1"
    try:
        import numpy as _numpy  # noqa: F401
    finally:
        del _os.environ["OPENBLAS_NUM_THREADS"]
