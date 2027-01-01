"""Boards that change place: sites move them when a game starts, every page has its own spot, and other
tabs have boards too. MetalMate finds the right one and keeps the game."""
from tests._qt import app  # noqa: F401  (offscreen Qt + scratch data folder; must be first)
import time
import unittest
from unittest import mock

import numpy as np

from metalmate import macos
from metalmate import mmchess as chess
from metalmate.session import page_of, says_over
from metalmate.vision import find_board
from tests.test_arriving import BOTS, GREEN, N, WindowTest, X, Y, page


class MovingTest(WindowTest):
    def at(self, board: chess.Board, x: int, y: int = Y, size: int = N) -> np.ndarray:
        """The page with its board somewhere else."""
        img = np.full((700, 1000, 3), 245, np.uint8)
        img[:60] = 40
        img[y:y + size, x:x + size] = GREEN.to_array(board, size)
        return img

    def until(self, done, seconds: float = 6.0) -> bool:
        end = time.monotonic() + seconds
        while time.monotonic() < end and not done():
            self.look()
        return done()

    def test_an_unknown_board_that_moves_by_exactly_one_square(self):
        """The grid lines still match when the spot is off by whole squares, so MetalMate kept looking one
        column beside the board and waited for a starting position it could never see."""
        self.look()
        self.window = self.at(chess.Board(), X + N // 8)
        self.assertTrue(self.until(lambda: self.s.profile is not None), "found again and learned")
        self.assertLess(abs(self.s.source.rel[0] - (X + N // 8)), 2)

    def test_a_game_goes_on_when_the_board_moves_by_exactly_one_square(self):
        """Read one column off, the position looked like another game: wrong arrows, a new record."""
        self.s.set_profile(self.learn("Safari board").id)
        b = chess.Board()
        self.look(2)
        for san in ("e4", "e5", "Nf3"):
            b.push_san(san)
            self.window = page(b)
            self.look(2)
        key = self.s._game_key
        for dx, dy in ((N // 8, 0), (0, N // 8)):
            self.window = self.at(b, X + dx, Y + dy)
            self.assertTrue(self.until(lambda: self.s.last_rec.placement(True) == b.board_fen()
                                       and abs(self.s.source.rel[0] - X - dx) < 2), "found again")
            self.assertEqual((self.s.history, self.s._game_key), (["e4", "e5", "Nf3"], key))

    def test_an_empty_spot_is_not_blamed_on_permission(self):
        """A small preview board on a home page was taken for the board; on the next page its spot was
        empty, which was reported as missing Screen Recording permission, for good."""
        self.s.source.rel = [700, 560, 130, 130]
        self.window = self.at(chess.Board(), 40)
        with mock.patch.object(macos, "screen_capture_allowed", return_value=True):
            self.assertTrue(self.until(lambda: self.s.profile is not None))
        self.assertLess(abs(self.s.source.rel[0] - 40), 2)
        self.assertNotIn("Screen Recording", self.s.status_text)

    def test_the_board_you_play_on_is_found_beside_smaller_ones(self):
        b = chess.Board("r1bqk2r/pppp1ppp/2n2n2/2b1p3/2B1P3/2N2N2/PPPP1PPP/R1BQ1RK1 b kq - 7 5")
        img = self.at(b, 20)
        for y in (80, 320):                            # two clean little boards next to it
            img[y:y + 200, 560:760] = GREEN.to_array(chess.Board(None), 200)
        self.assertLess(max(abs(a - c) for a, c in zip(find_board(img), (20, Y, N, N))), 3)

    def test_another_tab_with_its_own_board_does_not_end_the_game(self):
        self.s.set_profile(self.learn("Safari board").id)
        b = chess.Board()
        self.look(2)
        for san in ("d4", "d5"):
            b.push_san(san)
            self.window = page(b)
            self.look(2)
        key = self.s._game_key
        puzzle = chess.Board("6k1/5ppp/8/8/8/8/5PPP/R5K1 w - - 0 1")
        self.see(title="Chess Puzzles - Chess.com")
        self.window = self.at(puzzle, 400)
        self.s.settings.interval_s = 1.0               # (so that "a few seconds" is a few looks)
        self.assertTrue(self.until(lambda: abs(self.s.source.rel[0] - 400) < 2), "it does see that board")
        self.look(8)
        self.assertEqual((self.s.history, self.s._game_key), (["d4", "d5"], key), "but the game is kept")
        self.see(title=BOTS)
        b.push_san("c4")
        self.window = page(b)
        self.look(3)
        self.assertEqual((self.s.history, self.s._game_key), (["d4", "d5", "c4"], key), "and goes on at once")
        self.assertLess(abs(self.s.source.rel[0] - X), 2)

    def test_another_tab_where_a_game_is_played_is_followed(self):
        self.s.set_profile(self.learn("Safari board").id)
        self.look(2)
        b = chess.Board()
        b.push_san("d4")
        self.window = page(b)
        self.look(2)
        key = self.s._game_key
        other = chess.Board("6k1/5ppp/8/8/8/8/5PPP/R5K1 w - - 0 1")
        self.see(title="Play against a friend's computer")
        self.s.settings.interval_s = 1.0
        self.window = self.at(other, 400)
        self.look(5)
        other.push_san("Ra7")
        self.window = self.at(other, 400)
        self.assertTrue(self.until(lambda: self.s._game_key != key))
        self.assertEqual(self.s.tracker.board.board_fen(), other.board_fen())

    def test_titles_that_change_during_a_game_are_one_page(self):
        game = "Play Stockfish level 3 • lichess.org"
        for news in ("Your turn - ", "Waiting for opponent - ", "(2) ", "(1) Your turn - ", "Game Over - ", ""):
            self.assertEqual(page_of(news + game), game)
            self.assertEqual(says_over(news + game), news == "Game Over - ")
        self.assertFalse(says_over("Game over screens - Wikipedia"))
        self.assertNotEqual(page_of("Chess Puzzles - Chess.com"), page_of(BOTS))


del WindowTest  # only here to build on: it has no tests of its own


if __name__ == "__main__":
    unittest.main()
