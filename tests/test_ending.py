"""How games end: the last move worked out while badges or a popup cover the board, and results the board
can't show (resigning, time, draws), read from the site's own words."""
from tests._qt import app  # noqa: F401  (offscreen Qt + scratch data folder; must be first)
import threading
import time
import unittest
from unittest import mock

import numpy as np
from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QFont, QImage, QPainter

from metalmate import macos, words
from metalmate import mmchess as chess
from metalmate.ending import Ending, last_moves, read_ending
from metalmate.render import qimage_to_array
from metalmate.vision import calibrate, recognize
from tests.test_arriving import GREEN, N, WindowTest, other_shapes, page

MATE = "e4 e5 Bc4 Nc6 Qh5 Nf6".split()                  # and now Qxf7#
WON = ["You Beat Martin!", "By Checkmate", "Sign Up", "Rematch"]


def after(sans) -> chess.Board:
    b = chess.Board()
    for san in sans:
        b.push_san(san)
    return b


def painted(img: np.ndarray, draw) -> np.ndarray:
    h, w = img.shape[:2]
    q = QImage(np.ascontiguousarray(img).tobytes(), w, h, 3 * w, QImage.Format.Format_RGB888).copy()
    p = QPainter(q)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    draw(p)
    p.end()
    return qimage_to_array(q)


def text(p: QPainter, rect: QRectF, words: str, size: int, colour: str = "#ffffff") -> None:
    font = QFont()
    font.setPixelSize(size)
    font.setBold(True)
    p.setFont(font)
    p.setPen(QColor(colour))
    p.drawText(rect, Qt.AlignmentFlag.AlignCenter, words)


def badges(board: chess.Board, n: int = N) -> np.ndarray:
    """The board as chess.com shows it right after mate: symbols over both kings, words beside them."""
    def draw(p: QPainter) -> None:
        q = n / 8
        for colour, words in ((board.turn, "Checkmate"), (not board.turn, "Winner")):
            sq = board.king(colour)
            x, y = chess.square_file(sq) * q, (7 - chess.square_rank(sq)) * q
            p.fillRect(QRectF(x, y, q, q), QColor("#c0433b" if colour == board.turn else "#8fbf4d"))
            p.setBrush(QColor("#101010" if colour == board.turn else "#ffffff"))
            p.setPen(Qt.PenStyle.NoPen)
            p.drawEllipse(QRectF(x + q * 0.25, y + q * 0.25, q * 0.5, q * 0.5))
            pill = QRectF(min(x + q * 0.4, n - 1.5 * q), max(0, y - q * 0.1), 1.45 * q, q * 0.28)
            p.setBrush(QColor("#ffffff"))
            p.drawRoundedRect(pill, 8, 8)
            text(p, pill, words, int(q * 0.2), "#c0433b")
    return painted(GREEN.to_array(board, n), draw)


def popup(board: chess.Board, lines=("You Beat Martin!", "By Checkmate"), n: int = N) -> np.ndarray:
    """The same a moment later: a popup over the middle of the board."""
    def draw(p: QPainter) -> None:
        k = n / 615
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor("#262421"))
        p.drawRoundedRect(QRectF(87 * k, 141 * k, 433 * k, 333 * k), 10, 10)
        p.setBrush(QColor("#81b64c"))
        p.drawRoundedRect(QRectF(104 * k, 328 * k, 399 * k, 68 * k), 8, 8)
        text(p, QRectF(87 * k, 155 * k, 433 * k, 40 * k), lines[0], int(26 * k))
        text(p, QRectF(87 * k, 200 * k, 433 * k, 28 * k), lines[1], int(18 * k), "#b0b0b0")
        text(p, QRectF(104 * k, 328 * k, 399 * k, 68 * k), "Sign Up", int(24 * k))
    return painted(GREEN.to_array(board, n), draw)


def held(board: chess.Board, square: int, x: float, y: float, n: int = N) -> np.ndarray:
    """The board with the piece on `square` picked up and held at (x, y), in squares from the top left corner."""
    rest, q = board.copy(), n // 8
    rest.remove_piece_at(square)
    full, img = GREEN.to_array(board, n), GREEN.to_array(rest, n).copy()
    r, c = (7 - chess.square_rank(square)) * q, chess.square_file(square) * q
    piece, top, left = full[r:r + q, c:c + q], int((y - 0.5) * q), int((x - 0.5) * q)
    where = (piece != img[r:r + q, c:c + q]).any(axis=2)
    img[top:top + q, left:left + q][where] = piece[where]
    return img


class WorkingItOutTest(unittest.TestCase):
    def setUp(self):
        self.profile = calibrate(GREEN.to_array(chess.Board(), N))[0]

    def guess(self, before, img, *told):
        return [before.san(m) for m in last_moves(before, recognize(img, self.profile), True, *told)[:1]]

    def test_with_badges_on_the_kings(self):
        self.assertEqual(self.guess(after(MATE), badges(after([*MATE, "Qxf7#"]))), ["Qxf7#"])

    def test_with_a_popup_over_the_middle(self):
        self.assertEqual(self.guess(after(MATE), popup(after([*MATE, "Qxf7#"]))), ["Qxf7#"])

    def test_a_label_over_the_piece_that_mated(self):
        """chess.com's "Checkmate" lies over the square beside the king, here the one the queen went to."""
        before = chess.Board("rnb1k2r/pp2p2p/5b2/3p2BK/5q2/1P6/P5PP/RN4NR b - - 0 16")
        done = before.copy()
        done.push_san("Qxg5#")
        img = badges(done)
        q = N // 8
        img[3 * q:4 * q, 6 * q:7 * q] = (255, 255, 255)
        self.assertEqual(self.guess(before, img), ["Qxg5#"])

    def test_the_last_move_before_somebody_resigned(self):
        """It doesn't end the game, but with only badges on the board everything else shows."""
        before = after(MATE)
        done = after([*MATE, "d3"])
        self.assertEqual(self.guess(before, badges(done)), ["d3"])
        self.assertEqual(self.guess(before, popup(done)), [], "under the popup it could be anything")

    def test_a_piece_held_over_the_king_is_no_move(self):
        """The queen is in the hand, between f7 (where it would be mate) and the king on e8."""
        before = after(MATE)
        for x, y in ((4.9, 0.9), (4.6, 0.6), (5.1, 1.0), (5.0, 0.5)):
            self.assertEqual(self.guess(before, held(before, chess.parse_square("h5"), x, y)), [], (x, y))

    def test_a_move_under_the_popup_needs_the_words(self):
        """Only "checkmate" in the site's words, and there being one mate, tell."""
        before = chess.Board("6k1/5ppp/8/8/3q4/8/5PPP/3R2K1 w - - 0 1")
        done = before.copy()
        done.push_san("Rxd4")                                     # no mate: with "mate" nothing may come out
        self.assertEqual(self.guess(before, popup(done)), [])
        before = chess.Board("3r2k1/5ppp/8/8/8/8/5PPP/3R2K1 w - - 0 1")
        done = before.copy()
        done.push_san("Rxd8#")
        hidden = GREEN.to_array(done, N)
        hidden[:N // 8, 2 * N // 8:5 * N // 8] = (38, 36, 33)     # the square it went to isn't visible
        hidden[7 * N // 8:, 2 * N // 8:5 * N // 8] = (38, 36, 33)
        self.assertEqual(self.guess(before, hidden), [])
        self.assertEqual(self.guess(before, hidden, Ending("1-0", "Checkmate")), ["Rxd8#"])
        self.assertEqual(self.guess(before, hidden, Ending("0-1", "Checkmate")), [], "not if Black won")

    def test_a_draw_by_repetition(self):
        """The same position for the third time ends the game like mate does, though not by the board alone."""
        twice = "Nf3 Nf6 Ng1 Ng8 Nf3 Nf6 Ng1".split()
        before, done = after(twice), after([*twice, "Ng8"])
        self.assertEqual(self.guess(before, popup(done, ("Draw", "By Repetition"))), ["Ng8"])
        once = twice[:3]
        self.assertEqual(self.guess(after(once), popup(after([*once, "Ng8"]))), [], "only the second time")

    def test_a_small_badge_on_the_king_that_moved(self):
        """What chess.com's labels turn into: one king's square doesn't show plainly any more, the other's does."""
        before, q = chess.Board("4k3/pp4pp/8/8/8/8/PP4PP/4K3 w - - 0 1"), N // 8
        for san in "Kd1 Kd8 Ke1 Ke8 Kd1 Kd8 Ke1".split():
            before.push_san(san)
        done = before.copy()
        done.push_san("Ke8")

        def badge(p: QPainter) -> None:
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor("#4b4847"))
            p.drawEllipse(QRectF(4.5 * q, 0.02 * q, 0.5 * q, 0.5 * q))
        img = painted(popup(done, ("Draw", "By Repetition")), badge)
        clear = recognize(img, self.profile).clear
        self.assertEqual((bool(clear[0][4]), bool(clear[7][4])), (False, True), "what this test is about")
        self.assertEqual(self.guess(before, img), [])
        self.assertEqual(self.guess(before, img, Ending("1/2-1/2", "Repetition")), ["Ke8"])

    def test_stalemate_under_the_popup(self):
        """Qc7 would be stalemate as well, but there the queen would show."""
        before = chess.Board("k7/8/8/2Q5/8/8/8/6K1 w - - 0 1")
        done = before.copy()
        done.push_san("Qb6")
        covered = popup(done, ("Draw", "By Stalemate"))
        self.assertEqual(self.guess(before, covered), [])
        self.assertEqual(self.guess(before, covered, Ending("1/2-1/2", "Stalemate")), ["Qb6"])
        self.assertEqual(self.guess(before, covered, Ending("1/2-1/2", "Agreement")), [])

    def test_a_move_that_shows_counts_once_the_site_says_its_over(self):
        """h5 and then somebody resigned: while the game may go on, the pawn could still be in the hand."""
        before, done = after(MATE[:5]), after([*MATE[:5], "a6"])
        resigned = popup(done, ("Martin Won", "By Resignation"))
        self.assertEqual(self.guess(before, resigned), [])
        self.assertEqual(self.guess(before, resigned, Ending("0-1", "Resignation")), ["a6"])
        self.assertEqual(self.guess(before, popup(before), Ending("0-1", "Resignation")), [], "nothing was played")

    def test_nothing_is_made_up(self):
        before = after(MATE)
        self.assertEqual(self.guess(before, badges(before)), [], "no move was played")
        quiet = after([*MATE, "d3"])
        self.assertEqual(self.guess(before, popup(quiet)), [], "a move that doesn't end the game")
        two = chess.Board("6k1/5ppp/8/8/8/8/5PPP/R2R2K1 w - - 0 1")           # Ra8 and Rd8 are both mate
        covered = np.full((N, N, 3), (38, 36, 33), np.uint8)
        covered[N // 8:3 * N // 8] = GREEN.to_array(two, N)[N // 8:3 * N // 8]
        self.assertEqual(self.guess(two, covered, Ending("1-0", "Checkmate")), [])

    def test_the_move_before_was_missed_too(self):
        before = after(MATE[:-1])                                  # Black's Nf6 was never seen
        self.assertEqual([m.uci() for m in last_moves(before, recognize(badges(after([*MATE, "Qxf7#"])), self.profile), True)],
                         ["g8f6", "h5f7"])


class WordsTest(unittest.TestCase):
    W, B = chess.WHITE, chess.BLACK

    def test_what_sites_say(self):
        for lines, me, expected in (
                (WON, self.W, ("1-0", "Checkmate")), (WON, self.B, ("0-1", "Checkmate")),
                (["Grook Won", "By Checkmate", "Rematch"], self.W, ("0-1", "Checkmate")),
                (["Martin Won", "By Resignation", "0", "Best"], self.B, ("1-0", "Resignation")),
                (["You Won!", "by timeout"], self.W, ("1-0", "Timeout")),
                (["Game Aborted", "New Game"], self.W, ("*", "Aborted")),
                (["Draw", "By Stalemate"], self.W, ("1/2-1/2", "Stalemate")),
                (["Draw", "by repetition"], self.B, ("1/2-1/2", "Repetition")),
                (["Draw", "Less", "By Repetition", "Ever", "5", "Sign Up"], self.W, ("1/2-1/2", "Repetition")),
                (["1-0", "Checkmate • White is victorious"], self.B, ("1-0", "Checkmate")),
                (["Black resigned • White is victorious"], self.B, ("1-0", "Resignation"))):
            got = read_ending(lines, me)
            self.assertEqual((got.result, got.how), expected, lines)

    def test_words_that_mean_nothing(self):
        for lines in ([], ["Resign", "Draw", "New Game"], ["Martin won"], ["Checkmate", "Winner"], ["Play the bots", "Start"],
                      ["Are you sure you want to resign?", "Yes", "No"], ["10 min", "Time", "Increment"]):
            self.assertIsNone(read_ending(lines, self.W), lines)

    def test_what_lichess_writes_beside_the_board(self):
        """(From its own list of phrases.) Much else is written on a page, so only whole sentences count there."""
        page_text = ["Game Over - Play Stockfish level 1", "1. e4 e5 2. Nf3", "0-1", None, "Rematch", "Time", "1+0 resign"]
        for line, expected in (
                ("White resigned \u2022 Black is victorious", ("0-1", "Resignation")),
                ("Black ran out of time \u2022 White is victorious", ("1-0", "Timeout")),
                ("White ran out of time \u00b7 Draw", ("1/2-1/2", "Timeout")),
                ("Black left the game \u2022 White is victorious", ("1-0", "Abandonment")),
                ("Threefold repetition \u2022 Draw", ("1/2-1/2", "Repetition")),
                ("Fifty moves without progress \u2022 Draw", ("1/2-1/2", "Fifty Moves")),
                ("Insufficient material \u2022 Draw", ("1/2-1/2", "Insufficient Material")),
                ("Checkmate \u2022 Black is victorious", ("0-1", "Checkmate")),
                ("Draw by agreement", ("1/2-1/2", "Agreement")), ("Game aborted", ("*", "Aborted"))):
            for me in (self.W, self.B):
                got = read_ending([line if t is None else t for t in page_text], me, whole_page=True)
                self.assertEqual((got.result, got.how), expected, line)
        for line in ("Alice won", "You won", "Draw", "Resign", "Offer draw"):   # with "Time" and "resign" further down
            self.assertIsNone(read_ending([line if t is None else t for t in page_text], self.W, whole_page=True), line)

    @unittest.skipUnless(macos.AVAILABLE, "macOS reads the words")
    def test_macos_reads_them(self):
        lines = words.read_words(popup(after(MATE), n=960))
        self.assertEqual(read_ending(lines, self.W), Ending("1-0", "Checkmate"), lines)


@unittest.skipUnless(macos.AVAILABLE, "the reader is part of macOS")
class ReaderTest(unittest.TestCase):
    def test_nothing_to_read(self):
        words.prepare()                                            # (a blank picture)
        self.assertEqual(words.read_words(np.full((40, 90, 3), 20, np.uint8)), [])

    def test_a_reader_that_fails_says_nothing(self):
        for command in (["/usr/bin/false"], ["/bin/sh", "-c", "cat >/dev/null; exit 3"]):
            with mock.patch("metalmate.overlay_host.helper_command", return_value=command):
                try:
                    self.assertEqual(words.read_words(popup(after(MATE))), [])
                except BrokenPipeError:
                    pass                                           # the session logs it and goes on


class GameTest(WindowTest):
    """The whole way: a watched window, a game, and what ends up in the library."""

    def setUp(self):
        super().setUp()
        self.s.set_profile(self.learn("Safari board").id)
        self.said: list[str] = []
        p = mock.patch.object(words, "read_words", side_effect=lambda img: list(self.said))
        self.read_words = p.start()
        self.addCleanup(p.stop)
        self.games_before = self.s.store.count()
        self.look(2)

    def play(self, *sans):
        for san in sans:
            self.board = after([*self.s.history, san])
            self.window = page(self.board)
            self.look(2)
        self.assertEqual(self.s.history[-len(sans):], list(sans))

    def record(self):
        g = self.s.store.list_games()[0]
        return g.result, g.termination, [san for _, san in self.s.store.moves(g.id)]

    def until(self, done, seconds=5.0) -> bool:
        end = time.monotonic() + seconds
        while time.monotonic() < end and not done():
            self.look()
            app.processEvents()
        return done()

    def test_a_mate_is_recorded_while_badges_cover_the_kings(self):
        self.play(*MATE)
        self.window = page(chess.Board(), lambda _b: badges(after([*MATE, "Qxf7#"])))
        self.look(3)
        self.assertEqual(self.record(), ("1-0", "Checkmate", [*MATE, "Qxf7#"]))
        self.assertEqual(self.s.status_text, "Checkmate: you won!")
        self.window = page(chess.Board(), lambda _b: popup(after([*MATE, "Qxf7#"])))
        self.look(3)
        self.assertEqual(self.s.status_text, "Checkmate: you won!", "the popup isn't another tab")
        self.read_words.assert_not_called()

    def test_resigning_is_read_from_the_popup(self):
        self.play("e4", "e5")
        self.said = ["Martin Won", "By Resignation", "Rematch"]
        self.window = page(chess.Board(), lambda _b: popup(self.board, ("Martin Won", "By Resignation")))
        self.assertTrue(self.until(lambda: self.s.ending is not None))
        self.assertEqual(self.record(), ("0-1", "Resignation", ["e4", "e5"]))
        self.assertEqual(self.s.status_text, "Resignation: you lost.")
        self.window = page(self.board)                            # popup closed: the last position is there again
        self.look(2)
        self.assertEqual(self.s.status_text, "Resignation: you lost.")
        self.window = page(chess.Board())                         # a rematch is a new game, this one is done
        self.look(3)
        self.assertIsNone(self.s.ending)
        self.play("d4", "d5")
        self.assertEqual([(g.result, g.termination) for g in self.s.store.list_games()][:2], [("*", ""), ("0-1", "Resignation")])

    def test_a_draw_by_repetition_has_its_last_move_and_result(self):
        twice = "e4 e5 Nf3 Nf6 Ng1 Ng8 Nf3 Nf6 Ng1".split()
        self.play(*twice)
        self.said = ["Draw", "By Repetition", "Rematch"]
        self.window = page(chess.Board(), lambda _b: popup(after([*twice, "Ng8"]), ("Draw", "By Repetition")))
        self.assertTrue(self.until(lambda: self.s.ending is not None))
        self.assertEqual(self.record(), ("1/2-1/2", "Repetition", [*twice, "Ng8"]))
        self.assertEqual(self.s.status_text, "Repetition: it's a draw.")

    def test_a_last_move_that_shows_beside_the_popup(self):
        """Nobody can tell whether a6 was let go of, until the site says that the game is over."""
        self.play("e4", "e5", "Nf3")
        self.window = page(chess.Board(), lambda _b: popup(after(["e4", "e5", "Nf3", "a6"])))
        self.look(6)
        self.assertEqual(self.s.history, ["e4", "e5", "Nf3"])
        self.said = ["Martin Won", "By Resignation"]
        self.s._cover_reads = 0
        self.s._first_time("words", None)                         # a new picture, as far as the reader knows
        self.assertTrue(self.until(lambda: self.s.ending is not None))
        self.assertEqual(self.record(), ("0-1", "Resignation", ["e4", "e5", "Nf3", "a6"]))

    def test_a_game_that_goes_on_after_all_has_no_result(self):
        self.play("e4", "e5")
        self.said = ["Draw", "By Agreement"]
        self.window = page(chess.Board(), lambda _b: popup(self.board))
        self.assertTrue(self.until(lambda: self.s.ending is not None))
        self.assertEqual(self.record()[:2], ("1/2-1/2", "Agreement"))
        self.window = page(self.board)
        self.look(2)
        self.play("Nf3")
        self.assertEqual(self.record(), ("*", "", ["e4", "e5", "Nf3"]))

    def test_the_last_move_before_resigning_is_played_once(self):
        """Only badges cover the board: the bot's last move shows, and the picture stays as it is for a while."""
        self.play("e4", "e5", "Nf3")
        self.said = ["Martin Won", "By Resignation"]
        done = after(["e4", "e5", "Nf3", "Nc6"])
        self.window = page(chess.Board(), lambda _b: badges(done))
        with self.assertNoLogs("metalmate", "ERROR"):
            self.assertTrue(self.until(lambda: self.s.history[-1] == "Nc6"))
            self.look(3)
        self.assertEqual(self.s.history, ["e4", "e5", "Nf3", "Nc6"])
        self.window = page(chess.Board(), lambda _b: popup(done))
        self.assertTrue(self.until(lambda: self.s.ending is not None))
        self.assertEqual(self.record(), ("0-1", "Resignation", ["e4", "e5", "Nf3", "Nc6"]))

    def test_the_last_move_is_seen_when_the_popup_closes(self):
        """It was played before the end, so the result stays."""
        self.play("e4", "e5", "Nf3")
        self.said = ["Martin Won", "By Resignation"]
        self.window = page(chess.Board(), lambda _b: popup(after(["e4", "e5", "Nf3", "Nc6"])))
        self.assertTrue(self.until(lambda: self.s.ending is not None))
        self.window = page(after(["e4", "e5", "Nf3", "Nc6"]))
        self.look(3)
        self.assertEqual(self.record(), ("0-1", "Resignation", ["e4", "e5", "Nf3", "Nc6"]))
        self.assertEqual(self.s.status_text, "Resignation: you lost.")
        self.window = page(after(["e4", "e5", "Nf3"]))              # looking back through the game
        self.look(6)
        self.assertEqual(self.record(), ("0-1", "Resignation", ["e4", "e5", "Nf3", "Nc6"]))

    def test_checkmate_in_words_and_only_one_mate(self):
        """The popup is there before MetalMate has looked again, and the mating move lies under it."""
        self.play("e4", "e5", "Bc4", "Nc6", "Qf3", "d6")
        self.said = WON
        done = after([*self.s.history, "Qxf7#"])

        def covered(_b):
            img = popup(done)
            img[: 2 * N // 8, 4 * N // 8:7 * N // 8] = (38, 36, 33)   # f7 and the king
            return img
        self.window = page(chess.Board(), covered)
        self.assertTrue(self.until(lambda: self.s.tracker.board.is_checkmate()))
        self.assertEqual(self.record(), ("1-0", "Checkmate", ["e4", "e5", "Bc4", "Nc6", "Qf3", "d6", "Qxf7#"]))

    def test_checkmate_by_a_move_nobody_saw(self):
        """Two mates would fit: the result is certain, the move isn't, so only the result is noted."""
        self.play("e4", "e5", "Bc4", "Nc6", "Qf3", "Nh6")
        self.said = ["You Won!", "By Checkmate"]
        before = list(self.s.history)
        self.window = page(chess.Board(), lambda _b: popup(self.board))
        with mock.patch("metalmate.session.last_moves", return_value=[]):
            self.assertTrue(self.until(lambda: self.s.ending is not None))
        self.assertEqual(self.record(), ("1-0", "Checkmate", before))

    def test_a_wrong_guess_is_put_right(self):
        """What looked like the last move was another one, and the game goes on."""
        self.play(*MATE)
        self.window = page(chess.Board(), lambda _b: badges(after([*MATE, "Qxf7#"])))
        self.look(3)
        self.assertEqual(self.record()[0], "1-0")
        self.window = page(after([*MATE, "Qf3"]))
        self.look(6)
        self.assertEqual(self.record(), ("*", "", [*MATE, "Qf3"]))

    def test_a_rematch_before_the_words_were_read(self):
        self.play("e4", "e5")
        gid, wait = self.s.game_id, threading.Event()
        self.read_words.side_effect = lambda img: wait.wait(20) and ["You Won!", "By Resignation"]
        self.window = page(chess.Board(), lambda _b: popup(self.board))
        self.assertTrue(self.until(lambda: self.read_words.called))
        self.window = page(chess.Board())
        self.look(3)
        self.assertNotEqual(self.s.game_id, gid)
        wait.set()
        self.assertTrue(self.until(lambda: self.s.store.game(gid).result != "*"))
        g = self.s.store.game(gid)
        self.assertEqual((g.result, g.termination), ("1-0", "Resignation"))
        self.assertIsNone(self.s.ending, "the new game goes on")

    def test_the_next_game_on_a_different_looking_board(self):
        """chess.com's bots have boards of their own: after one game ends, the next may look different."""
        self.play(*MATE)
        self.window = page(chess.Board(), lambda _b: badges(after([*MATE, "Qxf7#"])))
        self.look(3)
        self.window = page(chess.Board(), lambda _b: popup(after([*MATE, "Qxf7#"])))
        self.look(2)
        self.window = page(chess.Board(), other_shapes)
        self.assertTrue(self.until(lambda: self.s.tracker.board.move_stack == [], 8.0), "the new board is learned")
        self.window = page(after(["d4"]), other_shapes)
        self.look(3)
        self.assertEqual(self.s.history, ["d4"])
        self.assertEqual([g.result for g in self.s.store.list_games()][:2], ["*", "1-0"])

    def test_a_popup_that_looks_like_empty_squares(self):
        """A light popup hides pieces without putting others there, and both kings show: it's still the same game."""
        self.play("e4", "e5", "Nf3", "Nc6")

        def light(img):
            q = N // 8
            img = img.copy()
            img[2 * q:6 * q, q:7 * q] = (250, 250, 250)
            return img
        self.said = ["Draw", "By Agreement"]
        self.window = page(self.board, light)
        self.assertTrue(self.until(lambda: self.s.ending is not None))
        self.look(12)
        self.assertEqual(self.record(), ("1/2-1/2", "Agreement", ["e4", "e5", "Nf3", "Nc6"]))
        self.assertEqual(self.s.store.count(), self.games_before + 1, "no second game")
        self.assertEqual(self.s.history, ["e4", "e5", "Nf3", "Nc6"])

    def test_a_reader_that_breaks_is_only_logged(self):
        self.play("e4", "e5")
        self.read_words.side_effect = OSError("no such helper")
        self.window = page(chess.Board(), lambda _b: popup(self.board))
        with self.assertLogs("metalmate", "ERROR"):
            self.assertTrue(self.until(lambda: self.read_words.called and not self.s._cover_busy))
        self.assertIsNone(self.s.ending)
        self.window = page(self.board)
        self.play("Nf3")

    def test_a_result_written_beside_the_board(self):
        """Lichess covers nothing; its title says "Game Over", and how it ended stands beside the board."""
        game = "Play Stockfish level 3 \u2022 lichess.org"
        self.see(title="Your turn - " + game)
        self.look(2)
        self.play("e4")
        self.see(title="Waiting for opponent - " + game)
        self.play("e5")
        self.read_words.assert_not_called()
        self.said = ["0-1", "White resigned \u2022 Black is victorious"]
        self.see(title="Game Over - " + game)
        self.assertTrue(self.until(lambda: self.s.ending is not None))
        self.assertEqual(self.record(), ("0-1", "Resignation", ["e4", "e5"]))
        self.assertEqual(self.read_words.call_args[0][0].shape[:2], (700, 1000), "the whole window")
        self.look(5)
        self.assertEqual(self.read_words.call_count, 1)
        self.assertEqual(self.s.status_text, "Resignation: you lost.")

    def test_a_page_that_is_over_but_doesnt_say_how(self):
        game = "Play Stockfish level 3 \u2022 lichess.org"
        self.see(title="Your turn - " + game)
        self.look(2)
        self.play("e4", "e5")
        self.see(title="Game Over - " + game)
        self.until(lambda: self.read_words.call_count > 3, 4.0)
        self.assertEqual(self.read_words.call_count, 3, "three tries, then it's left alone")
        self.assertEqual(self.record(), ("*", "", ["e4", "e5"]))

    def test_other_pages_are_never_read(self):
        """Words are only looked at over the board of a running game, not on whatever page comes next."""
        self.play("e4", "e5")
        self.see(title="My mail")
        self.window = np.full((700, 1000, 3), 250, np.uint8)
        self.window[200:230, 100:800] = 30
        self.look(6)
        self.read_words.assert_not_called()


del WindowTest  # only here to build on


if __name__ == "__main__":
    unittest.main()
