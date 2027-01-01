"""MetalMate does no more work than it has to: an unchanged board isn't read again, a page without a board
isn't searched over and over, known positions aren't analysed twice, and arrows come early."""
from tests._qt import app, fake_window, new_session  # noqa: F401  (offscreen Qt + scratch data folder; must be first)
import os
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

from metalmate import macos, vision
from metalmate import mmchess as chess
from metalmate import session as session_module
from metalmate.engine import EngineWorker
from metalmate.engines import EngineConfig
from metalmate.overlay_host import OverlayClient
from metalmate.render import BoardRenderer
from metalmate.session import AWAY_INTERVAL_S, QUICK_INTERVAL_S, Source
from metalmate.tracker import GameTracker
from metalmate.vision import calibrate
from tests.test_engines import fake_cmd, wait_for

BOTS = "Play Chess Online Against the Computer - Chess.com"
GREEN = BoardRenderer("green")
ROOT = Path(__file__).resolve().parent.parent


class ThreadsTest(unittest.TestCase):
    def test_reading_a_board_uses_one_core_not_all_of_them(self):
        """numpy's matrix library used to leave a thread spinning on every core after each look at the
        board: two seconds of processor time per look. Measured in a fresh process, like the app's."""
        code = f"""
import os, resource, sys, time
sys.path.insert(0, {str(ROOT)!r})
from metalmate import mmchess as chess, vision
from PySide6.QtWidgets import QApplication
app = QApplication([])
from metalmate.render import BoardRenderer
img = BoardRenderer("green").to_array(chess.Board(), 960)
profile, _ = vision.calibrate(img)
used = lambda: sum(resource.getrusage(resource.RUSAGE_SELF)[:2])
before = used()
for _ in range(5):
    vision.recognize(img, profile)
    time.sleep(0.1)
print((used() - before) / 5 * 1000, os.environ.get("OPENBLAS_NUM_THREADS"))
"""
        env = {k: v for k, v in os.environ.items() if k != "OPENBLAS_NUM_THREADS"}
        out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60, env=env)
        ms, leaked = out.stdout.split()[-2:]
        self.assertLess(float(ms), 150, "processor milliseconds per look")
        self.assertEqual(leaked, "None", "the engines we start don't inherit the limit")

    def test_the_guides_helper_stays_small(self):
        code = "import sys; import metalmate.overlay_host, metalmate.overlay; print('numpy' in sys.modules)"
        out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60, cwd=ROOT,
                             env={**os.environ, "METALMATE_ROLE": "overlay"})
        self.assertEqual(out.stdout.strip(), "False")


class CameraTest(unittest.TestCase):
    def test_the_same_picture_comes_back_while_nothing_changes(self):
        pixels = np.random.default_rng(1).integers(0, 1 << 32, (40, 60), np.uint32)
        camera = macos.Camera()
        first = camera.develop(pixels)
        self.assertIs(camera.develop(pixels.copy()), first)
        changed = pixels.copy()
        changed[39, 59] ^= 1
        self.assertIsNot(camera.develop(changed), first)
        self.assertIsNot(camera.develop(pixels[:20]), first)
        self.assertIsNone(camera.develop(None))
        b, g, r = (first[..., 2 - i].astype(np.uint32) << 8 * i for i in range(3))
        self.assertTrue(((b | g | r) == (pixels & 0xFFFFFF)).all(), "and its colours are right")


class LooksTest(unittest.TestCase):
    def setUp(self):
        self.s = new_session(self)
        self.window, self.title, self.onscreen = GREEN.to_array(chess.Board(), 480), BOTS, True
        fake_window(self, lambda: macos.WindowInfo(7, 1, "Safari", self.title, 0, 0, 480, 480, self.onscreen),
                    lambda: self.window)
        self.meta = self.s.profiles.save(calibrate(self.window)[0], "Safari board", self.window)
        self.s.source = Source("window", [0, 0, 480, 480], "Safari", BOTS, 7, 1, self.meta.id, [480, 480])

    def look(self, times: int) -> None:
        for _ in range(times):
            rect, _ = self.s.resolve()
            if rect is not None:
                self.s._process(self.s._grab(rect))

    def counting(self, name):
        """Count how often the session calls one of the slow functions."""
        real = getattr(session_module, name)
        p = mock.patch.object(session_module, name, side_effect=real)
        self.addCleanup(p.stop)
        return p.start()

    def test_an_unchanged_board_is_read_once(self):
        extract = self.counting("extract")
        self.look(20)
        self.assertEqual(extract.call_count, 1)
        b = chess.Board()
        b.push_san("e4")
        self.window = GREEN.to_array(b, 480)
        self.look(1)
        time.sleep(0.2)
        self.look(1)
        self.assertEqual(self.s.history, ["e4"], "a change is still noticed and confirmed")
        self.assertEqual(extract.call_count, 2)

    def test_a_page_without_a_board_is_not_searched_over_and_over(self):
        self.look(1)
        find, extract = self.counting("find_board"), self.counting("extract")
        self.window = np.full((480, 480, 3), 240, np.uint8)
        self.window[100:140, 40:400] = 30
        with mock.patch.object(session_module, "SEARCH_EVERY_S", 0.0):
            for _ in range(30):
                self.s._detect_backoff = 0.0
                self.look(1)
        self.assertEqual(find.call_count, 1, "the same page still has no board on it")
        self.assertEqual(extract.call_count, 1)

    def test_several_saved_boards_are_tried_on_one_reading(self):
        for i in range(4):
            self.s.profiles.save(calibrate(self.window)[0], f"Board {i}", self.window)
        with mock.patch.object(vision, "extract", side_effect=vision.extract) as extract:
            with mock.patch("metalmate.profiles.extract", extract):
                self.assertIsNotNone(self.s.profiles.pick_best(self.window))
        self.assertEqual(extract.call_count, 1)

    def test_how_often_it_looks(self):
        quick = int(QUICK_INTERVAL_S * 1000)
        self.assertEqual(self.s._interval_ms(), quick)
        self.s.settings.interval_s = 2.0                            # chosen to save battery
        self.assertEqual(self.s._interval_ms(), 2000)               # your move: nothing's urgent
        self.s.tracker.board.push_san("e4")
        self.assertEqual(self.s._interval_ms(), quick)
        self.s.settings.interval_s = 0.5
        self.onscreen = False                                       # on another desktop
        self.s.resolve()
        self.assertEqual(self.s._interval_ms(), int(AWAY_INTERVAL_S * 1000))

    def test_a_new_colour_does_not_restart_the_engine(self):
        with mock.patch.object(type(self.s), "running", True):
            self.s._position_changed()
            token = self.s._token
            self.s.settings.best_color, self.s.settings.overlay_opacity = "#ff0000", 0.5
            self.s.settings_changed()
            self.assertEqual(self.s._token, token)
            self.s.settings.multipv = 1
            self.s.settings_changed()
            self.assertGreater(self.s._token, token, "but more arrows need a new answer")

    def test_known_positions_are_not_analysed_again(self):
        eng = self.s.engines.add_engine("Fake", fake_cmd("Once"))
        self.addCleanup(self.s.engines.remove_engine, eng.id)
        self.s.settings.active_engine_profile = next(p.id for p in self.s.engines.profiles() if p.engine_id == eng.id)
        self.s._apply_engine()
        self.s._position_changed()
        self.assertTrue(wait_for(lambda: self.s.analysis is not None and self.s.analysis.final))
        with mock.patch.object(self.s.engine, "analyse") as analyse:
            self.s._position_changed()                              # back to it, say after a takeback
            self.assertIsNotNone(self.s.analysis, "the arrows are there at once")
            analyse.assert_not_called()
            self.s.tracker.board.push_san("e4")
            self.s._position_changed()
            analyse.assert_called_once()

    def test_the_guides_are_only_told_what_changed(self):
        with mock.patch.object(OverlayClient, "_spawn", return_value=None), \
                mock.patch("metalmate.overlay_host.apply_message") as sent:
            client = OverlayClient()
            for _ in range(5):
                client.setWindowOpacity(0.8)
                client.show()
                client.clear("Thinking…")
            self.assertEqual(sent.call_count, 3)
            client.hide()
            client.show()
            self.assertEqual(sent.call_count, 5)


class BusyPageTest(unittest.TestCase):
    """Pages full of photos or videos have edges everywhere. Searching one took most of a second."""

    def busy(self, width=1512, height=949) -> np.ndarray:
        rng = np.random.default_rng(3)
        img = np.full((height, width, 3), 250, np.uint8)
        img[150:650, 200:1100] = rng.integers(0, 255, (500, 900, 1), np.uint8)
        for _ in range(400):
            x, y = int(rng.integers(0, width - 130)), int(rng.integers(0, height - 15))
            img[y:y + int(rng.integers(4, 13)), x:x + int(rng.integers(15, 120))] = rng.integers(0, 200, 3)
        return img

    def test_searching_it_is_quick(self):
        img = self.busy()
        times = []
        for _ in range(3):
            start = time.process_time()
            self.assertIsNone(vision.find_board(img))
            times.append(time.process_time() - start)
        self.assertLess(min(times), 0.25)

    def test_a_board_on_it_is_still_found(self):
        b = chess.Board("r1bqk2r/pppp1ppp/2n2n2/2b1p3/2B1P3/2N2N2/PPPP1PPP/R1BQ1RK1 b kq - 7 5")
        for x, y, n in ((60, 200, 560), (900, 300, 400)):
            img = self.busy()
            img[y:y + n, x:x + n] = GREEN.to_array(b, n)
            found = vision.find_board(img)
            self.assertIsNotNone(found)
            self.assertLess(max(abs(a - c) for a, c in zip(found, (x, y, n, n))), 3)

    def test_it_is_never_a_square_off(self):
        """Small boards lose their lines when the page is shrunk for the search, and a spot one square away
        then looks as good as the right one."""
        rng = np.random.default_rng(11)
        brown, b = BoardRenderer("brown"), chess.Board()
        for _ in range(14):
            for _ in range(4):
                moves = list(b.legal_moves)
                b.push(moves[int(rng.integers(0, len(moves)))])
            n = int(rng.integers(170, 420))
            x, y = int(rng.integers(0, 1512 - n)), int(rng.integers(0, 949 - n))
            img = np.full((949, 1512, 3), (22, 21, 18), np.uint8)
            img[y:y + n, x:x + n] = brown.to_array(b, n, lastmove=b.peek())
            found = vision.find_board(img, 150)
            self.assertIsNotNone(found, (x, y, n))
            self.assertLess(max(abs(a - c) for a, c in zip(found, (x, y, n, n))), 0.1 * n / 8 + 1, (x, y, n))


class EngineTest(unittest.TestCase):
    def worker(self, *flags):
        w = EngineWorker()
        self.addCleanup(w.shutdown)
        self.got = []
        w.finished.connect(lambda a: self.got.append((time.monotonic(), a)))
        w.configure(EngineConfig((*fake_cmd("Quick"), *flags), 1, 16, 0, (), "Quick"))
        return w

    def test_first_arrows_come_long_before_the_engine_is_done(self):
        w = self.worker("--chatty")
        w.analyse(1, chess.Board(), 0.05, 2)                        # start it, so that's not in the time
        self.assertTrue(wait_for(lambda: self.got and self.got[-1][1].final))
        self.got.clear()
        began = time.monotonic()
        w.analyse(2, chess.Board(), 1.2, 2)
        self.assertTrue(wait_for(lambda: self.got and self.got[-1][1].final))
        first, last = self.got[0], self.got[-1]
        self.assertFalse(first[1].final)
        self.assertEqual(len(first[1].lines), 2)
        self.assertLess(first[0] - began, 0.6)
        self.assertGreater(last[0] - began, 1.0)
        self.assertEqual(len(self.got), 3, "one more when it changed its mind, not one per line it printed")
        self.assertNotEqual(first[1].lines[0].move, last[1].lines[0].move)


class TrackerTest(unittest.TestCase):
    def test_finding_missed_moves_is_quick(self):
        """These used to compare every reachable position as text: 17 ms for a frame that nothing explains."""
        b = chess.Board()
        for san in "e4 e5 Nf3 Nc6 Bb5 a6 Ba4 Nf6 O-O Be7 Re1 b5 Bb3 d6 c3 O-O h3 Nb8 d4 Nbd7".split():
            b.push_san(san)
        tracker = GameTracker()
        tracker.reset(b)
        halfway = b.copy(stack=False)
        halfway.remove_piece_at(chess.parse_square("d4"))
        halfway = halfway.board_fen()
        start = time.perf_counter()
        for _ in range(20):
            self.assertIsNone(tracker._explain(tracker.board, halfway))
        self.assertLess((time.perf_counter() - start) / 20, 0.008)

    def test_a_search_made_in_vain_is_not_repeated(self):
        tracker = GameTracker()
        b = chess.Board()
        for san in ("a3", "a6", "h3", "h6", "b3", "b6", "g3", "g6", "c3", "c6"):
            b.push_san(san)
        self.assertIsNone(tracker.find_path(b.board_fen()))
        start = time.perf_counter()
        self.assertIsNone(tracker.find_path(b.board_fen()))
        self.assertLess(time.perf_counter() - start, 0.01)


if __name__ == "__main__":
    unittest.main()
