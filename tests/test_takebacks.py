"""Taking moves back, and looking at an earlier position (which looks exactly the same on screen):
the tracked position is right either way, and the record only changes once a different move is played."""
from tests._qt import app  # noqa: F401  (offscreen Qt + scratch data folder; must be first)
import random
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from metalmate import mmchess as chess

from metalmate import openings
from metalmate.config import Settings
from metalmate.engine import Analysis, Line
from metalmate.render import BoardRenderer
from metalmate.session import LiveSession, Source
from metalmate.tracker import GameTracker
from metalmate.vision import calibrate, highlighted_squares

FAKE = str(Path(__file__).with_name("fake_uci.py"))
# Castling both ways, en passant and an under-promotion to a knight.
GAME = ("e4 d5 e5 f5 exf6 Nc6 fxg7 Qd6 gxh8=N Bd7 Nf3 O-O-O Bc4 e6 O-O Nge7 "
        "d4 Kb8 Nc3 a6 Be3 Ka7").split()


def game(sans):
    b = chess.Board()
    for san in sans.split() if isinstance(sans, str) else sans:
        b.push_san(san)
    return b


def back(board, plies):
    b = board.copy()
    for _ in range(plies):
        b.pop()
    return b


class Clock:
    def __init__(self) -> None:
        self.t = 50.0

    def __call__(self) -> float:
        return self.t


class TrackerTakebackTest(unittest.TestCase):
    def follow(self, sans):
        t = GameTracker()
        b = chess.Board()
        for san in sans.split() if isinstance(sans, str) else sans:
            b.push_san(san)
            self.assertEqual(t.update(b.board_fen()).kind, "moves")
        return t, b

    def show(self, t, board, **kwargs):
        """Hold a position on screen until the tracker has made up its mind."""
        for _ in range(4):
            res = t.update(board.board_fen(), **kwargs)
            if res.kind != "pending":
                break
        return res

    def test_any_takeback_restores_the_exact_position(self):
        """Side to move, castling rights, en passant and move numbers, not just where the pieces are."""
        for length in range(2, len(GAME) + 1):
            for plies in range(1, min(6, length - 1) + 1):
                t, b = self.follow(GAME[:length])
                res = self.show(t, back(b, plies))
                self.assertEqual((res.kind, res.undone), ("takeback", plies), (length, plies))
                self.assertEqual(t.board.fen(), back(b, plies).fen(), (length, plies))

    def test_one_move_taken_back_leaves_the_right_side_to_move(self):
        t, b = self.follow("e4 e5 Nf3")
        self.show(t, back(b, 1))
        self.assertEqual(t.board.turn, chess.WHITE)

    def test_a_pair_of_knight_moves_taken_back_is_not_two_new_moves(self):
        t, b = self.follow("e4 e5 Nf3 Nc6")
        self.assertEqual(self.show(t, back(b, 2)).kind, "takeback")
        self.assertEqual([m.uci() for m in t.board.move_stack], ["e2e4", "e7e5"])
        self.assertEqual(t.log, ["1. e4", "e5"])

    def test_pieces_really_moving_back_are_moves(self):
        """The same picture, but the site marks the last move: a knight that went home by itself."""
        t, b = self.follow("e4 e5 Nf3 Nc6")
        b.push_san("Ng1"), b.push_san("Nb8")
        last = b.peek()
        res = self.show(t, b, highlighted=lambda: {last.from_square, last.to_square})
        self.assertEqual((res.kind, res.moves), ("moves", ["Ng1", "Nb8"]))
        self.assertEqual(t.board.fen(), b.fen())

    def test_seen_one_at_a_time_moving_back_needs_no_marks(self):
        t, b = self.follow("e4 e5 Nf3 Nc6 Ng1 Nb8 Nf3 Nc6")
        self.assertEqual(t.board.fen(), b.fen())

    def test_forward_again_continues_the_same_line(self):
        t, b = self.follow("e4 e5 Nf3 Nc6 Bb5 a6 Ba4 Nf6 O-O Be7")
        self.show(t, back(b, 9))                    # clicked far back in the move list...
        self.assertEqual(t.board.fen(), back(b, 9).fen())
        res = self.show(t, back(b, 4))
        self.assertEqual((res.kind, res.redone, res.replaced), ("moves", 5, 0))
        b.push_san("Re1")                           # ...and returned after another move was played
        res = self.show(t, b)
        self.assertEqual((res.moves, res.redone, res.replaced), (["Ba4", "Nf6", "O-O", "Be7", "Re1"], 4, 0))
        self.assertEqual(t.board.fen(), b.fen())

    def test_several_moves_missed_while_looking_back(self):
        t, b = self.follow("e4 e5 Nf3 Nc6 Bb5 a6")
        self.show(t, back(b, 3))
        for san in "Ba4 Nf6 O-O".split():
            b.push_san(san)
        res = self.show(t, b)
        self.assertEqual((res.kind, res.redone, res.replaced, len(res.moves)), ("moves", 3, 0, 6))
        self.assertEqual(t.board.fen(), b.fen())

    def test_a_different_move_replaces_what_was_taken_back(self):
        t, b = self.follow("e4 e5 Nf3 Nc6 Bb5 a6")
        b = back(b, 2)
        self.show(t, b)
        b.push_san("Bc4")
        res = self.show(t, b)
        self.assertEqual((res.moves, res.redone, res.replaced), (["Bc4"], 0, 2))
        b.push_san("a6")
        self.assertEqual(self.show(t, b).replaced, 0, "only the first different move replaces anything")
        self.assertEqual(t.board.fen(), b.fen())

    def test_the_last_move_was_another_one(self):
        """A piece held still over a square looks like a move there. Then it's put somewhere else."""
        for real in (["Qh5"], ["Nf3"], ["Nf3", "Nc6"]):
            t, b = self.follow("e4 e5 Qf3")
            b.pop()
            for san in real:
                b.push_san(san)
            res = self.show(t, b)
            self.assertEqual((res.kind, res.moves, res.undone, res.replaced), ("moves", real, 1, 1))
            self.assertEqual(t.board.fen(), b.fen())
        t, _ = self.follow("e4 e5 Qf3 Nc6")                       # noticed only after the reply
        b = game("e4 e5 Nf3 Nc6")
        res = self.show(t, b)
        self.assertEqual((res.moves, res.undone, res.replaced, t.board.fen()), (["Nf3", "Nc6"], 2, 2, b.fen()))

    def test_same_move_then_a_different_reply(self):
        t, b = self.follow("e4 e5 Nf3 Nc6")
        self.show(t, back(b, 2))
        b = back(b, 1)
        b.push_san("d6")
        res = self.show(t, b)
        self.assertEqual((res.moves, res.redone, res.replaced), (["Nf3", "d6"], 1, 1))

    def test_a_piece_held_over_its_old_square_is_not_a_takeback(self):
        clock = Clock()
        t = GameTracker(confirm=True, clock=clock)
        b = chess.Board()
        for san in "e4 e5 Nf3".split():
            b.push_san(san)
            for _ in range(2):
                t.update(b.board_fen())
                clock.t += 0.2
        held = back(b, 1).board_fen()               # the knight, picked up and passing over g1
        kinds = []
        for _ in range(2):
            kinds.append(t.update(held).kind)
            clock.t += 0.18
        self.assertNotIn("takeback", kinds)
        self.assertEqual(t.update(b.board_fen()).kind, "same")
        kinds = []
        for _ in range(4):                          # but one that stays put is
            kinds.append(t.update(held).kind)
            clock.t += 0.18
        self.assertEqual(kinds, ["changing", "pending", "pending", "takeback"])
        self.assertEqual(t.board.fen(), back(b, 1).fen())

    def test_another_tab_does_not_take_moves_back(self):
        t, b = self.follow("e4 e5 Nf3 Nc6")
        self.assertEqual(self.show(t, back(b, 2), allow_resync=False).kind, "pending")
        self.assertEqual(t.board.fen(), b.fen())

    def test_random_games_with_takebacks_stay_in_step(self):
        for seed in range(12):
            rnd = random.Random(seed)
            t, truth = GameTracker(), chess.Board()
            for _ in range(60):
                if truth.is_game_over():
                    break
                if len(truth.move_stack) > 4 and rnd.random() < 0.25:
                    for _ in range(rnd.choice((1, 2, 2, 2, 4))):
                        truth.pop()
                    self.show(t, truth)
                else:
                    truth.push(rnd.choice(list(truth.legal_moves)))
                    self.show(t, truth)
                if t.board.fen() != truth.fen():
                    # The one honest ambiguity: a single move that gives the very same picture.
                    self.assertEqual(t.board.board_fen(), truth.board_fen(), seed)
                    t.reset(truth)


class HighlightTest(unittest.TestCase):
    def test_finds_the_last_move_on_every_theme(self):
        b = game("e4 e5 Nf3 Nc6 Ng1 Nb8")
        last = b.peek()
        for theme in ("green", "brown", "blue"):
            r = BoardRenderer(theme)
            for flipped in (False, True):
                img = r.to_array(b, 400, lastmove=b.peek(), flipped=flipped)
                self.assertEqual(highlighted_squares(img, not flipped), {last.from_square, last.to_square}, (theme, flipped))
                self.assertEqual(highlighted_squares(r.to_array(b, 400, flipped=flipped), not flipped), set())


class SessionTakebackTest(unittest.TestCase):
    def setUp(self):
        st = Settings()
        st.save_text_games = False
        st.snapshot_mode = "every"
        st.analyse_all = True
        self.s = LiveSession(st)
        self.addCleanup(self.s.shutdown)
        eng = self.s.engines.add_engine("Alpha", [sys.executable, FAKE, "--name", "AlphaFish"])
        self.s.set_engine_profile([p for p in self.s.engines.profiles() if p.engine_id == eng.id][0].id)
        self.s.engine.analyse = lambda *a: None      # evaluations are fed by hand
        self.r = BoardRenderer("green")
        start_img = self.r.to_array(chess.Board(), 400)
        profile, _ = calibrate(start_img)
        meta = self.s.profiles.save(profile, "test board", start_img)
        self.s.source = Source("window", [0, 0, 400, 400], app="Safari", title="Game", window_id=1, pid=1,
                               profile_id=meta.id)
        self.s.timer.start(10_000_000)
        self.s.window_title = "Game"
        self.s.tracker.confirm = False
        self.ids = {g.id for g in self.s.store.list_games()}

    def show(self, board, times=2):
        img = self.r.to_array(board, 400, lastmove=board.peek() if board.move_stack else None)
        for _ in range(times):
            self.s._process(img)
        self.evaluate(len(board.move_stack) * 10)

    def evaluate(self, cp):
        board = self.s.tracker.board
        if board.is_game_over():
            return
        move = next(iter(board.legal_moves))
        line = Line([move], chess.engine.PovScore(chess.engine.Cp(cp), chess.WHITE), 12)
        self.s._on_analysis(Analysis(self.s._token, board.copy(), [line], "AlphaFish", "Alpha"))

    def play(self, sans, board=None):
        b = board or chess.Board()
        if board is None:
            self.show(b)
        for san in sans.split():
            b.push_san(san)
            self.show(b)
        return b

    def new_games(self):
        return [g for g in self.s.store.list_games() if g.id not in self.ids]

    def recorded(self, gid):
        return [san for _, san in self.s.store.moves(gid)]

    def test_take_back_and_play_something_else(self):
        s = self.s
        b = self.play("e4 e5 Nf3 Nc6 Bb5 a6")
        gid = s.game_id
        b = back(b, 2)
        self.show(b)
        self.assertEqual(s.history, "e4 e5 Nf3 Nc6".split())
        self.assertEqual(s.tracker.board.fen(), b.fen())
        self.assertEqual(s.game_id, gid)
        self.play("Bc4 Bc5 c3", b)
        self.assertEqual(s.game_id, gid)
        self.assertEqual(s.history, "e4 e5 Nf3 Nc6 Bc4 Bc5 c3".split())
        self.assertEqual(self.recorded(gid), s.history)
        self.assertEqual(s.store.game(gid).ply_count, 7)
        self.assertEqual(s.store.replay(gid).boards[-1].fen(), b.fen())
        self.assertEqual([p for p, _ in s.store.snapshots(gid)], [1, 2, 3, 4, 5, 6, 7])
        self.assertEqual(s.store.evals(gid), {p: p * 10.0 for p in range(1, 8)})
        self.assertEqual(len(self.new_games()), 1)

    def test_a_piece_that_went_elsewhere_after_all(self):
        """Qf3 was only the queen being held there: the record gets the move that was really played."""
        b = self.play("e4 e5 Qf3")
        gid = self.s.game_id
        b.pop()
        b.push_san("Qh5")
        self.show(b, 8)
        self.play("Nc6 Bc4", b)
        self.assertEqual(self.recorded(gid), "e4 e5 Qh5 Nc6 Bc4".split())
        self.assertEqual(self.s.history, "e4 e5 Qh5 Nc6 Bc4".split())
        self.assertEqual((self.s.game_id, self.s.gap_plies), (gid, set()), "the same game, without a gap")

    def test_shorter_after_the_takeback(self):
        """Nothing of the moves taken back stays behind when the new line is shorter."""
        s = self.s
        b = self.play("e4 e5 Nf3 Nc6 Bb5 a6")
        gid = s.game_id
        files = [path for _, path in s.store.snapshots(gid)]
        b = back(b, 4)
        self.show(b)
        self.play("d4", b)
        self.assertEqual(self.recorded(gid), ["e4", "e5", "d4"])
        self.assertEqual(s.store.game(gid).ply_count, 3)
        self.assertEqual(max(s.store.evals(gid)), 3)
        self.assertEqual(max(s.evals), 3)
        self.assertEqual([p for p, _ in s.store.snapshots(gid)], [1, 2, 3])
        self.assertEqual([f.exists() for f in files], [True] * 3 + [False] * 3)
        self.assertEqual(s.store.game(gid).opening, openings.name_for(chess.STARTING_FEN, b.move_stack))

    def test_looking_back_changes_nothing_in_the_record(self):
        s = self.s
        b = self.play("e4 e5 Nf3 Nc6 Bb5 a6 Ba4 Nf6 O-O Be7")
        gid = s.game_id
        before = (s.store.moves(gid), s.store.evals(gid), s.store.snapshots(gid), s.store.events(gid))
        for plies in (1, 2, 3, 8, 5, 1, 0):
            self.show(back(b, plies))
            self.assertEqual(s.tracker.board.fen(), back(b, plies).fen())
            self.assertEqual(len(s.history), 10 - plies)
        self.assertEqual((s.store.moves(gid), s.store.evals(gid), s.store.snapshots(gid), s.store.events(gid)), before)
        self.show(back(b, 6))                        # the game ends while an earlier position is on screen
        s._finish_record()
        self.assertEqual(self.recorded(gid), "e4 e5 Nf3 Nc6 Bb5 a6 Ba4 Nf6 O-O Be7".split())
        self.assertEqual(len(self.new_games()), 1)

    LONG = "c3 Nf6 d4 exd4 cxd4 Bb4+ Nc3 Nxe4 O-O".split()  # nine plies: too many to work out

    def test_a_gap_while_looking_back_continues_after_the_latest_move(self):
        s = self.s
        b = self.play("e4 e5 Nf3 Nc6 Bc4 Bc5")
        gid = s.game_id
        self.show(back(b, 3))
        for san in self.LONG:
            b.push_san(san)
        self.show(b, times=3)
        self.assertEqual(s.game_id, gid)
        self.assertEqual(s.history, "e4 e5 Nf3 Nc6 Bc4 Bc5".split())
        self.assertEqual(s.gap_plies, {7})
        b.push_san("Nxc3")
        self.show(b)
        self.assertEqual(self.recorded(gid), "e4 e5 Nf3 Nc6 Bc4 Bc5 Nxc3".split())
        self.assertEqual(s.store.replay(gid).gaps, {7})
        self.assertEqual(len(self.new_games()), 1)

    def test_a_gap_after_a_takeback_drops_what_was_taken_back(self):
        s = self.s
        b = self.play("e4 e5 Nf3 Nc6 Bc4 Bc5 a4 a5")  # a pawn move that can't still be ahead
        gid = s.game_id
        b = back(b, 2)
        self.show(b)
        for san in self.LONG:
            b.push_san(san)
        self.show(b, times=3)
        self.assertEqual(s.game_id, gid)
        self.assertEqual(self.recorded(gid), "e4 e5 Nf3 Nc6 Bc4 Bc5".split())
        self.assertEqual(s.store.game(gid).ply_count, 6)
        self.assertEqual(s.gap_plies, {7})

    def test_no_final_picture_of_an_earlier_position(self):
        s = self.s
        s.settings.snapshot_mode = "ends"
        b = self.play("e4 e5 Nf3 Nc6 Bb5 a6")
        gid = s.game_id
        self.show(back(b, 4))
        s._finish_record()
        self.assertEqual([p for p, _ in s.store.snapshots(gid)], [1])

    def test_retreating_knights_are_recorded_as_moves(self):
        b = self.play("e4 e5 Nf3 Nc6")
        b.push_san("Ng1"), b.push_san("Nb8")
        self.show(b)
        self.assertEqual(self.s.history, "e4 e5 Nf3 Nc6 Ng1 Nb8".split())
        self.assertEqual(self.s.tracker.board.fen(), b.fen())

    def test_taking_back_checkmate_reopens_the_game(self):
        s = self.s
        b = self.play("e4 e5 Bc4 Nc6 Qh5 Nf6 Qxf7#")
        gid = self.new_games()[0].id
        self.assertEqual(s.store.game(gid).result, "1-0")
        self.show(back(b, 1))
        self.assertEqual(s.store.game(gid).result, "1-0", "maybe only looking back")
        self.show(b)
        self.assertEqual([g.id for g in self.new_games()], [gid], "forward again isn't a new game")
        b = back(b, 2)
        self.show(b)
        self.play("g6 Qf3", b)
        self.assertEqual(s.game_id, gid)
        self.assertEqual(s.store.game(gid).result, "*")
        self.assertEqual(self.recorded(gid), "e4 e5 Bc4 Nc6 Qh5 g6 Qf3".split())
        self.assertEqual(len(self.new_games()), 1)

    def test_a_new_game_that_starts_the_same_way_keeps_the_old_one(self):
        """The next game's starting position went by unseen, so its first move looks like a big step
        back in the old game. The old game must not be overwritten."""
        s = self.s
        old = "e4 e5 Nf3 Nc6 Bb5 a6 Ba4 Nf6 O-O Be7"
        self.play(old)
        first = s.game_id
        b = game("e4")
        self.show(b)
        self.play("c5 Nf3 d6", b)
        self.assertNotEqual(s.game_id, first)
        self.assertEqual(self.recorded(first), old.split())
        self.assertEqual(self.recorded(s.game_id), "e4 c5 Nf3 d6".split())
        self.assertEqual(s.history, "e4 c5 Nf3 d6".split())
        self.assertEqual(s.store.replay(s.game_id).boards[-1].fen(), b.fen())
        self.assertFalse(s.store.game(s.game_id).mid_game)

    def test_an_engine_chosen_during_moves_taken_back_is_still_marked(self):
        s = self.s
        b = self.play("e4 e5 Nf3 Nc6")
        gid = s.game_id
        s.engine_marks[4] = "Beta"
        s.store.add_event(gid, 4, "engine", "Beta")
        b = back(b, 2)
        self.show(b)
        self.play("Bc4", b)
        self.assertEqual(s.engine_marks[2], "Beta")
        self.assertEqual(max(s.engine_marks), 2)
        self.assertEqual(s.store.events(gid)[-1], (2, "engine", "Beta"))


if __name__ == "__main__":
    unittest.main()
