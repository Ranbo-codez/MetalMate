"""Minimal stand-in UCI engine for tests: answers instantly with plausible lines.
Prefers captures and checks, so its arrows look sensible enough to eyeball.

    python fake_uci.py [--name NAME] [--prefer-last] [--slow] [--deaf] [--die-once FILE] [--chatty]

--prefer-last reverses its move preference, so two fakes disagree (to test engine switching).
--slow thinks for the whole "movetime", like a real engine, unless it's told to stop.
--deaf (with --slow) ignores "stop".
--chatty thinks for the whole "movetime", printing a line every few milliseconds, and changes its mind halfway.
--die-once crashes the first time it has to think, and creates FILE so that it won't again."""
import os
import queue
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from metalmate import mmchess as chess

NAME = sys.argv[sys.argv.index("--name") + 1] if "--name" in sys.argv else "FakeFish"
REVERSE = "--prefer-last" in sys.argv
SLOW = "--slow" in sys.argv
DEAF = "--deaf" in sys.argv
CHATTY = "--chatty" in sys.argv
DIE_ONCE = Path(sys.argv[sys.argv.index("--die-once") + 1]) if "--die-once" in sys.argv else None


def think(commands: queue.Queue, seconds: float) -> list[str]:
    """Wait like a searching engine. Returns commands that came in meanwhile, to handle afterwards."""
    later, end = [], time.monotonic() + seconds
    while (left := end - time.monotonic()) > 0:
        try:
            raw = commands.get(timeout=left)
        except queue.Empty:
            break
        if raw is None or (raw.strip() == "stop" and not DEAF):
            return later + ([raw] if raw is None else [])
        later.append(raw)
    return later


def main() -> None:
    board = chess.Board()
    multipv = 1
    commands: queue.Queue = queue.Queue()

    def read() -> None:
        for line in sys.stdin:
            commands.put(line)
        commands.put(None)

    threading.Thread(target=read, daemon=True).start()
    waiting: list = []
    while (raw := waiting.pop(0) if waiting else commands.get()) is not None:
        cmd = raw.strip().split()
        if not cmd:
            continue
        if cmd[0] == "uci":
            print(f"id name {NAME}\nid author Tests\n"
                  "option name Threads type spin default 1 min 1 max 64\n"
                  "option name Hash type spin default 16 min 1 max 4096\n"
                  "option name MultiPV type spin default 1 min 1 max 5\n"
                  "option name UCI_LimitStrength type check default false\n"
                  "option name UCI_Elo type spin default 1500 min 1320 max 3190\n"
                  "uciok", flush=True)
        elif cmd[0] == "isready":
            print("readyok", flush=True)
        elif cmd[:3] == ["setoption", "name", "MultiPV"]:
            multipv = int(cmd[-1])
        elif cmd[0] == "position":
            board = chess.Board() if cmd[1] == "startpos" else chess.Board(" ".join(cmd[2:8]))
            if "moves" in cmd:
                for uci in cmd[cmd.index("moves") + 1:]:
                    board.push_uci(uci)
        elif cmd[0] == "go" and DIE_ONCE and not DIE_ONCE.exists():
            DIE_ONCE.touch()
            os._exit(9)
        elif cmd[0] == "go":
            moves = sorted(board.legal_moves, key=lambda m: (not board.is_capture(m), not board.gives_check(m), m.uci()),
                           reverse=REVERSE)
            if CHATTY and "movetime" in cmd:
                seconds = int(cmd[cmd.index("movetime") + 1]) / 1000
                began = time.monotonic()
                while (gone := time.monotonic() - began) < seconds:
                    if gone > seconds / 2:
                        moves = sorted(moves, key=lambda m: m.uci(), reverse=True)
                    for i, m in enumerate(moves[:multipv]):
                        print(f"info depth {int(gone * 50) + 1} multipv {i + 1} score cp {40 - 15 * i} pv {m.uci()}", flush=True)
                    time.sleep(0.005)
            for i, m in enumerate(moves[:multipv]):
                print(f"info depth 12 multipv {i + 1} score cp {40 - 15 * i} pv {m.uci()}", flush=True)
            if SLOW and "movetime" in cmd:
                waiting += think(commands, int(cmd[cmd.index("movetime") + 1]) / 1000)
            print(f"bestmove {moves[0].uci()}" if moves else "bestmove (none)", flush=True)
        elif cmd[0] == "quit":
            break


if __name__ == "__main__":
    main()
