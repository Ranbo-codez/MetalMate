"""Boards seen under real conditions: switching desktops, another site's piece shapes remembered for the
window, pieces being held, themed squares, and pages where MetalMate stays off."""
from tests._qt import app, fake_window, new_session  # noqa: F401  (offscreen Qt + scratch data folder; must be first)
import sys
import time
import unittest
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from metalmate import macos
from metalmate import mmchess as chess
from metalmate.profiles import POOR_MATCH, plausibility, possible_material
from metalmate.render import BoardRenderer
from metalmate.session import Source, live_game_page
from metalmate.tracker import GameTracker
from metalmate.vision import CalibrationError, calibrate, extract, recognize, shows_board

START = chess.STARTING_BOARD_FEN
X, Y, N = 150, 100, 480
BOTS = "Play Chess Online Against the Computer - Chess.com"
GREEN = BoardRenderer("green")


def other_shapes(img: np.ndarray) -> np.ndarray:
    """The same board with another piece set: every square's picture mirrored top to bottom."""
    q = img.shape[0] // 8
    out = img.copy()
    for r in range(8):
        for c in range(8):
            out[r * q:(r + 1) * q, c * q:(c + 1) * q] = img[r * q:(r + 1) * q, c * q:(c + 1) * q][::-1]
    return out


def page(board: chess.Board, draw=None) -> np.ndarray:
    img = np.full((700, 1000, 3), 245, np.uint8)
    img[:60] = 40
    b = GREEN.to_array(board, N)
    img[Y:Y + N, X:X + N] = draw(b) if draw else b
    return img


class WindowTest(unittest.TestCase):
    """A session watching a browser window whose picture the test draws."""

    def setUp(self):
        self.s = new_session(self)
        self.window = page(chess.Board())
        self.info = macos.WindowInfo(7, 1, "Safari", BOTS, 0, 0, 1000, 700, True)
        fake_window(self, lambda: self.info, lambda: self.window)
        self.s.source = Source("window", [X, Y, N, N], app="Safari", title=BOTS, window_id=7, pid=1, profile_id=None)
        self.s.source.win_size = [1000, 700]

    def see(self, **change) -> None:
        d = {k: getattr(self.info, k) for k in ("id", "pid", "app", "title", "x", "y", "w", "h", "onscreen")}
        self.info = macos.WindowInfo(**{**d, **change})

    def look(self, times=1) -> None:
        """What the live loop does every half second."""
        for _ in range(times):
            rect, _ = self.s.resolve()
            if rect is not None:
                self.s._process(self.s._grab(rect))
            time.sleep(0.22)

    def learn(self, name, shape=lambda b: b):
        img = shape(GREEN.to_array(chess.Board(), N))
        return self.s.profiles.save(calibrate(img)[0], name, img)


class ArrivingTest(WindowTest):
    def test_a_window_is_read_once_it_has_arrived(self):
        self.see(onscreen=False)
        self.assertIsNone(self.s.resolve()[0])
        self.see(onscreen=True)
        self.assertIsNone(self.s.resolve()[0], "still sliding in")
        time.sleep(0.45)
        self.assertIsNotNone(self.s.resolve()[0])

    def test_mission_control_does_not_move_the_board(self):
        self.assertIsNotNone(self.s.resolve()[0])
        before = list(self.s.source.rel)
        for size in ((232, 162), (620, 434)):           # thumbnails, small and large
            self.see(w=size[0], h=size[1])
            for _ in range(3):
                self.assertIsNone(self.s.resolve()[0])
                time.sleep(0.22)
        self.see(w=1000, h=700)
        self.s.resolve()
        time.sleep(0.45)
        self.assertIsNotNone(self.s.resolve()[0])
        self.assertLess(max(abs(a - b) for a, b in zip(self.s.source.rel, before)), 2)

    def test_wrong_shapes_remembered_for_this_window(self):
        """Mid-game, with the practice board's shapes on record for the page: the right board is used at once."""
        wrong, right = self.learn("Practice Board board", other_shapes), self.learn("Safari board")
        self.s.set_profile(wrong.id)
        b = chess.Board()
        for san in ("e4", "c5"):
            b.push_san(san)
        self.window = page(b)
        self.look(2)
        self.assertEqual(self.s.profile_id, right.id)
        self.assertEqual(self.s.last_rec.placement(True), b.board_fen())

    def test_learning_a_board_leaves_other_boards_alone(self):
        wrong = self.learn("Practice Board board", other_shapes)
        kept = self.s.profiles.load(wrong.id).templates.copy()
        self.s.set_profile(wrong.id)
        self.look(4)
        self.assertNotEqual(self.s.profile_id, wrong.id)
        self.assertEqual(self.s.last_rec.placement(True), START)
        np.testing.assert_array_equal(self.s.profiles.load(wrong.id).templates, kept)

    def test_a_new_window_does_not_inherit_the_last_board(self):
        self.s.set_profile(self.learn("Practice Board board", other_shapes).id)
        self.s.set_source(Source("window", None, app="Safari", title="Elsewhere", window_id=9, pid=1))
        self.assertIsNone(self.s.profile_id)

    def in_flight(self, before: chess.Board, move: chess.Move, t: float) -> np.ndarray:
        """The page while a site slides a piece: it's `t` of the way (0 to 1) to its square."""
        q = N // 8
        without = before.copy(stack=False)
        piece = without.remove_piece_at(move.from_square)
        only = chess.Board(None)
        only.set_piece_at(move.from_square, piece)
        bare, lifted = GREEN.to_array(chess.Board(None), N).astype(int), GREEN.to_array(only, N).astype(int)
        img, mask = GREEN.to_array(without, N), np.abs(lifted - bare).max(axis=2) > 8
        dx = round(t * q * (chess.square_file(move.to_square) - chess.square_file(move.from_square)))
        dy = round(-t * q * (chess.square_rank(move.to_square) - chess.square_rank(move.from_square)))
        ys, xs = np.nonzero(mask)
        inside = (ys + dy >= 0) & (ys + dy < N) & (xs + dx >= 0) & (xs + dx < N)
        img[ys[inside] + dy, xs[inside] + dx] = lifted[ys[inside], xs[inside]]
        return page(before, lambda _board: img)

    def test_a_piece_in_the_air_is_not_a_new_board(self):
        """In the first moves all 32 pieces are still there, so a frame that can't be read because a piece is
        being moved (or held up) looked like the start of a game on a board to learn: MetalMate learned the
        crooked piece and started the game's record over."""
        self.s.set_profile(self.learn("Safari board").id)
        for sans in (("e4", "c5", "Nf3"), ("Nf3", "d5")):
            self.window = page(chess.Board())
            self.s.new_game()
            self.look(2)
            b, learned, key = chess.Board(), self.s.profile, self.s._game_key
            for san in sans:
                move = b.parse_san(san)
                for t in (0.1, 0.35, 0.8):
                    self.window = self.in_flight(b, move, t)
                    self.look(2)
                b.push(move)
                self.window = page(b)
                self.look(2)
            self.assertIs(self.s.profile, learned, "it still reads with what it learned from the real start")
            self.assertEqual((self.s.history, self.s._game_key), (list(sans), key), "and it's one game")

    def test_off_on_live_games_against_people(self):
        self.assertIsNotNone(self.s.resolve()[0])
        self.see(title="Play Chess Online for FREE - 2 Player Chess - Chess.com")
        rect, why = self.s.resolve()
        self.assertIsNone(rect)
        self.assertIn("people", why)


class ReadingTest(unittest.TestCase):
    def setUp(self):
        self.profile = calibrate(GREEN.to_array(chess.Board(), N))[0]

    def test_marks_shown_while_holding_a_piece(self):
        """Dots on free squares and rings around pieces that can be taken aren't pieces."""
        b = chess.Board("r1bqkbnr/pppp1ppp/2n5/4p3/2B1P3/5N2/PPPP1PPP/RNBQK2R b KQkq - 3 3")
        clean = GREEN.to_array(b, N)
        shade = Image.new("L", (N, N), 0)
        d, q = ImageDraw.Draw(shade), N // 8
        for sq in chess.SQUARES:
            x, y = chess.square_file(sq) * q, (7 - chess.square_rank(sq)) * q
            if b.piece_at(sq):
                d.ellipse([x + 1, y + 1, x + q - 2, y + q - 2], outline=36, width=5)
            else:
                d.ellipse([x + q // 3, y + q // 3, x + 2 * q // 3, y + 2 * q // 3], fill=36)
        a = np.asarray(shade, np.float32)[..., None] / 255
        img = (clean * (1 - a)).astype(np.uint8)
        # Marks are drawn under the pieces.
        bare = GREEN.to_array(chess.Board(None), N).astype(int)
        piece = np.abs(clean.astype(int) - bare).max(axis=2) > 12
        img[piece] = clean[piece]
        rec = recognize(img, self.profile)
        self.assertEqual(rec.placement(True), b.board_fen())
        self.assertGreater(plausibility(rec), POOR_MATCH)

    def test_squares_drawn_with_a_frame(self):
        """Themed boards frame their squares in a lighter shade; the inside is still an empty square."""
        img = GREEN.to_array(chess.Board(), N).astype(np.float32)
        bare, q = GREEN.to_array(chess.Board(None), N).astype(np.float32), N // 8
        for r in range(8):
            for c in range(8):
                if (r + c) % 2 == 0:
                    inside = np.zeros((N, N), bool)
                    inside[r * q + 6:(r + 1) * q - 6, c * q + 6:(c + 1) * q - 6] = True
                    inside &= np.abs(img - bare).max(axis=2) < 12
                    img[inside] -= (22, 20, 30)
        img = np.clip(img, 0, 255).astype(np.uint8)
        self.assertLess(extract(img).fill.reshape(8, 8)[2:6].max(), 0.03)
        profile, white_bottom = calibrate(img)
        self.assertEqual(recognize(img, profile).placement(white_bottom), START)

    def test_learning_a_move_or_two_into_the_game(self):
        """Playing Black, the starting position is gone before MetalMate can look."""
        for sans in (("e4",), ("Nf3",), ("d4", "Nf6"), ("a3", "h5")):
            for white_bottom in (True, False):
                b = chess.Board()
                for san in sans:
                    b.push_san(san)
                profile, found = calibrate(GREEN.to_array(b, N, flipped=not white_bottom))
                self.assertEqual(found, white_bottom, sans)
                later = chess.Board("r1bqk2r/pppp1ppp/2n2n2/2b1p3/2B1P3/2N2N2/PPPP1PPP/R1BQ1RK1 b kq - 7 5")
                rec = recognize(GREEN.to_array(later, N, flipped=not white_bottom), profile)
                self.assertEqual(rec.placement(white_bottom), later.board_fen(), sans)
        with self.assertRaises(CalibrationError):
            calibrate(GREEN.to_array(chess.Board("r1bqk2r/pppp1ppp/2n2n2/2b1p3/2B1P3/2N2N2/PPPP1PPP/R1BQ1RK1 b kq - 7 5"), N))

    def test_only_boards_are_kept_for_diagnosis(self):
        self.assertTrue(shows_board(GREEN.to_array(chess.Board(), N)))
        tiles = np.full((N, N, 3), 38, np.uint8)       # a browser's start page: rows of coloured tiles
        for i, colour in enumerate(((250, 250, 250), (210, 95, 55), (215, 100, 40), (130, 25, 22), (0, 0, 0), (120, 190, 220))):
            x, y = (i % 3) * 160 + 8, (i // 3) * 200 + 30
            tiles[y:y + 180, x:x + 140] = colour
        self.assertFalse(shows_board(tiles))

    def test_other_piece_shapes_fit_badly(self):
        fit = plausibility(recognize(other_shapes(GREEN.to_array(chess.Board(), N)), self.profile))
        self.assertTrue(fit is None or fit < POOR_MATCH, fit)

    def test_positions_engines_refuse(self):
        self.assertTrue(possible_material("rnbqkbnrppppppppPPPPPPPPRNBQKBNR"))
        self.assertTrue(possible_material("rnbqkbnrpppppppqPPPPPPPPRNBQKBNR"), "a promoted queen")
        four_rooks = "rrbqkbrr/pppp1ppp/8/4p3/4P3/8/PPPP1PPP/RNBQKBNR"
        self.assertFalse(possible_material(c for c in four_rooks if c.isalpha()))
        self.assertFalse(GameTracker().resync(four_rooks), "Stockfish quits when it's given this")

    def test_which_pages_are_live_games(self):
        for title in ("Play Chess Online for FREE - 2 Player Chess - Chess.com", "Your turn - Play someone • lichess.org",
                      "Waiting for opponent - Play someone • lichess.org"):
            self.assertTrue(live_game_page(title), title)
        for title in (BOTS, "Your turn - Play Stockfish level 3 • lichess.org", "Analysis board • lichess.org",
                      "Practice Board", "Chess Puzzles - Chess.com", ""):
            self.assertFalse(live_game_page(title), title)


if __name__ == "__main__":
    unittest.main()
