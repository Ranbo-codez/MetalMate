"""MetalMate keeps working when things go wrong: damaged files, a full disk, a missing or crashing engine,
errors in the middle of a look, two copies at once."""
from tests._qt import app, fake_window, new_session  # noqa: F401  (offscreen Qt + scratch data folder; must be first)
import json
import logging
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from metalmate import config, files, log, macos
from metalmate import mmchess as chess
from metalmate.config import Settings
from metalmate.engine import EngineWorker
from metalmate.engines import EngineConfig, EngineRegistry
from metalmate.profiles import ProfileStore
from metalmate.render import BoardRenderer
from metalmate.session import Source
from metalmate.storage import GameStore
from metalmate.vision import calibrate
from tests.test_engines import fake_cmd, wait_for

START = chess.STARTING_BOARD_FEN
GREEN = BoardRenderer("green")


class Folder(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="metalmate-test-"))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)


class SmallFilesTest(Folder):
    def test_a_failed_write_leaves_the_old_file(self):
        f = self.dir / "x.json"
        files.save_json(f, {"a": 1})
        with mock.patch.object(os, "replace", side_effect=OSError(28, "No space left on device")):
            with self.assertRaises(OSError):
                files.save_json(f, {"a": 2})
        self.assertEqual(json.loads(f.read_text()), {"a": 1})
        self.assertEqual([p.name for p in self.dir.iterdir()], ["x.json"], "no half-written files left behind")

    def test_only_you_can_read_them(self):
        f = self.dir / "x.json"
        files.save_json(f, {})
        self.assertEqual(f.stat().st_mode & 0o777, 0o600)
        self.assertEqual(config.DATA_DIR.stat().st_mode & 0o777, 0o700)

    def test_a_damaged_file_is_replaced_by_the_last_good_copy_and_kept(self):
        f = self.dir / "x.json"
        files.save_json(f, {"a": 1})
        self.assertEqual(files.load_json(f, dict), {"a": 1})        # good: remembered as the copy
        for damage in (b"", b'{"a": 1', b"[1, 2]", b"\xff\xfe\x00garbage"):
            f.write_bytes(damage)
            notes = []
            self.assertEqual(files.load_json(f, dict, notes.append), {"a": 1}, damage)
            self.assertEqual(len(notes), 1)
        self.assertTrue(list(self.dir.glob("x.damaged-*.json")), "nothing is thrown away")

    def test_two_copies_never_share_a_folder(self):
        mine = files.only_copy(self.dir)
        self.assertNotIsInstance(mine, int)
        code = f"import sys; sys.path.insert(0, {str(Path(__file__).parent.parent)!r})\n" \
               f"from pathlib import Path; from metalmate.files import only_copy\n" \
               f"print(only_copy(Path({str(self.dir)!r})))"
        other = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=30,
                               env={**os.environ, "METALMATE_DATA": str(self.dir)})
        self.assertEqual(other.stdout.strip(), str(os.getpid()), "the second copy is told who has it")
        mine.close()
        again = files.only_copy(self.dir)
        self.assertNotIsInstance(again, int, "free again")
        again.close()


class SettingsTest(unittest.TestCase):
    def test_nonsense_falls_back_to_the_defaults_one_by_one(self):
        good, st = Settings(), Settings.from_raw({
            "settings_version": 4, "interval_s": 0, "multipv": "three", "overlay_opacity": float("nan"),
            "guides_mode": "sometimes", "best_color": "red; background: url(x)", "window_geometry": [1, 2, 3],
            "source": "Safari", "recent_sources": {"a": 1}, "shortcuts": {"new_game": "", "flip": "X", "hint_mode": 5},
            "voice_enabled": "yes", "voice_volume": 1e9, "my_color": "black", "unknown": 1})
        self.assertGreaterEqual(st.interval_s, 0.1)              # 0 would never stop looking
        for name in ("multipv", "overlay_opacity", "guides_mode", "best_color", "window_geometry", "source",
                     "recent_sources", "voice_enabled"):
            self.assertEqual(getattr(st, name), getattr(good, name), name)
        self.assertEqual((st.shortcuts, st.voice_volume, st.my_color), ({"flip": "X"}, 100, "black"))

    def test_good_settings_survive_a_round_trip(self):
        st = Settings(interval_s=0.75, guides_mode="always", window_geometry=[0, 30, 1200, 800], shortcuts={"flip": "Q"},
                      source={"kind": "window"}, recent_sources=[{"kind": "window"}], settings_version=4)
        raw = json.loads(json.dumps(config.asdict(st)))
        self.assertEqual(Settings.from_raw(raw), st)

    def test_a_full_disk_does_not_stop_a_setting_from_applying(self):
        with mock.patch.object(config, "save_json", side_effect=OSError(28, "No space left on device")):
            Settings().save()

    def test_a_damaged_settings_file_starts_with_the_last_good_one(self):
        with mock.patch.object(config, "SETTINGS_PATH", Path(tempfile.mkdtemp()) / "settings.json"):
            Settings(multipv=2, onboarding_done=True).save()
            self.assertEqual(Settings.load().multipv, 2)
            config.SETTINGS_PATH.write_text('{"multipv": 2, "onbo')
            st = Settings.load()
        self.assertEqual((st.multipv, st.onboarding_done), (2, True))

    def test_damaged_sources(self):
        self.assertIsNone(Source.from_dict({"kind": "screen", "rel": None}))
        self.assertIsNone(Source.from_dict({"kind": "screen", "rel": [0, 0, float("inf"), 5]}))
        self.assertIsNone(Source.from_dict({"kind": "camera"}))
        self.assertIsNone(Source.from_dict(["window"]))
        src = Source.from_dict({"kind": "window", "rel": [1, 2, "x", 4], "app": 5, "window_id": "7", "win_size": [1]})
        self.assertEqual((src.rel, src.app, src.window_id, src.win_size), (None, "", 0, None))


class LibraryTest(Folder):
    def store(self, **kw):
        store = GameStore(self.dir / "games.sqlite3", self.dir / "shots", **kw)
        self.addCleanup(store.close)
        return store

    def game(self, store):
        gid = store.create_game("Safari", "white", chess.STARTING_FEN, False, "Nova")
        b = chess.Board()
        moves = []
        for san in ("e4", "e5", "Nf3"):
            m = b.push_san(san)
            moves.append((m, san, b.fen()))
        store.add_moves(gid, 1, moves)
        return gid

    def test_a_damaged_library_goes_back_to_the_last_copy(self):
        store = self.store()
        self.game(store)
        store.close()
        self.store().close()                                      # a normal start makes the copy
        copy = sqlite3.connect(f"file:{self.dir / 'games.backup.sqlite3'}?mode=ro", uri=True)
        self.assertEqual(copy.execute("SELECT COUNT(*) FROM moves").fetchone()[0], 3, "readable by itself")
        copy.close()
        path = self.dir / "games.sqlite3"
        path.write_bytes(b"not a database at all" * 100)
        again = self.store()
        self.assertEqual([len(again.moves(g.id)) for g in again.list_games()], [3])
        self.assertIn("damaged", again.notes[0])
        self.assertIn("last good copy", again.opened_with)
        self.assertTrue(list(self.dir.glob("games.damaged-*.sqlite3")), "and the damaged one is kept")

    def test_a_damaged_library_without_a_copy_starts_a_new_one(self):
        (self.dir / "games.sqlite3").write_bytes(b"junk" * 2000)
        store = self.store()
        self.game(store)
        self.assertEqual(store.count(), 1)

    def test_an_empty_library_never_replaces_the_copy(self):
        store = self.store()
        self.game(store)
        store.close()
        self.store().close()
        copy = (self.dir / "games.backup.sqlite3")
        before = copy.read_bytes()
        os.utime(copy, (1, 1))                                    # old enough to be made again
        (self.dir / "games.sqlite3").unlink()
        self.store()
        self.assertEqual(copy.read_bytes(), before)

    def test_trouble_is_told_once_and_nothing_raises(self):
        told = []
        store = self.store(on_trouble=told.append)
        gid = self.game(store)
        good, store.db = store.db, mock.Mock()
        store.db.execute.side_effect = store.db.executemany.side_effect = sqlite3.OperationalError("disk is full")
        store.add_move(gid, 4, chess.Move.from_uci("b8c6"), "Nc6", START)
        store.set_eval(gid, 4, 10, None, "e2e4", 10)
        self.assertIsNone(store.create_game("Safari", "white", chess.STARTING_FEN, False))
        self.assertEqual(len(told), 1)
        store.db = good
        store.set_notes(gid, "fine again")
        self.assertFalse(store.in_trouble)
        self.assertEqual(store.game(gid).notes, "fine again")

    def test_searching_for_percent_signs(self):
        store = self.store()
        gid = self.game(store)
        store.set_opponent(gid, "100%_bot")
        self.assertEqual(len(store.list_games("0%_b")), 1)
        self.assertEqual(len(store.list_games("%x%")), 0)

    def test_text_file_is_the_same_game(self):
        store = self.store()
        gid = self.game(store)
        store.set_opponent(gid, 'A "quoted"\nname]')
        store.set_eval(gid, 2, 30, None, "e2e4", 10, "FakeFish")
        import io
        text = store.write_text(gid, self.dir / "games", "pgn").read_text()
        game = chess.pgn.read_game(io.StringIO(text))
        self.assertEqual([m.uci() for m in game.mainline_moves()], ["e2e4", "e7e5", "g1f3"])
        self.assertEqual(game.errors, [])
        self.assertEqual(game.headers["Black"], 'A "quoted" name]')


class BoardsTest(Folder):
    def test_boards_come_back_when_their_list_is_lost(self):
        img = GREEN.to_array(chess.Board(), 480)
        store = ProfileStore(self.dir)
        meta = store.save(calibrate(img)[0], "Safari board", img)
        (self.dir / "index.json").unlink()
        self.assertEqual([m.id for m in ProfileStore(self.dir).list()], [meta.id])

    def test_a_damaged_board_is_ignored(self):
        img = GREEN.to_array(chess.Board(), 480)
        meta = ProfileStore(self.dir).save(calibrate(img)[0], "Safari board", img)
        f = self.dir / f"{meta.id}.npz"
        for damage in (b"", b"PK\x03\x04junk", f.read_bytes()[:900]):
            f.write_bytes(damage)
            store = ProfileStore(self.dir)
            self.assertIsNone(store.load(meta.id))
            self.assertIsNone(store.pick_best(img))


class EnginesTest(Folder):
    def test_a_damaged_list_keeps_what_makes_sense(self):
        path = self.dir / "engines.json"
        reg = EngineRegistry(path)
        eng = reg.add_engine("Fake", fake_cmd())
        raw = json.loads(path.read_text())
        raw["engines"] += [{"id": "x"}, {"id": "y", "command": "/bin/sh -c evil"}, 5, {"id": "z", "command": ["evil"]}]
        raw["profiles"] += [{"id": "p", "engine_id": "gone"}, {"id": "q", "engine_id": eng.id, "think_time": "long",
                                                             "threads": -3, "options": [1]}, None]
        path.write_text(json.dumps(raw))
        again = EngineRegistry(path)
        self.assertEqual([e.id for e in again.engines()], [eng.id])
        self.assertEqual(sorted((p.think_time, p.threads, p.options) for p in again.profiles()),
                         [(0.8, 1, {}), (0.8, 2, {})])

    def test_stockfish_that_moved_is_found_again(self):
        old, new = self.dir / "old" / "stockfish", self.dir / "new" / "stockfish"
        for f in (old, new):
            f.parent.mkdir()
            f.write_text("#!/bin/sh\n")
            f.chmod(0o755)
        reg = EngineRegistry(self.dir / "engines.json")
        active = reg.ensure_defaults(str(old))
        self.assertFalse(reg.repair(str(new)), "still there: leave it alone")
        old.unlink()
        self.assertTrue(reg.repair(str(new)))
        self.assertEqual(reg.config_for(active)[0].command, (str(new),))
        self.assertEqual(len(reg.engines()), 1)

    def worker(self):
        w = EngineWorker()
        self.addCleanup(w.shutdown)
        self.got, self.failed = [], []
        w.finished.connect(lambda a: a.final and self.got.append(a))
        w.failed.connect(self.failed.append)
        return w

    def test_an_engine_that_dies_is_started_again_by_itself(self):
        flag = self.dir / "died-once"
        w = self.worker()
        w.configure(EngineConfig((*fake_cmd("Crashy"), "--die-once", str(flag)), 1, 16, 0, (), "Crashy"))
        w.analyse(1, chess.Board(), 0.1, 1)
        self.assertTrue(wait_for(lambda: self.got or self.failed))
        self.assertTrue(flag.exists(), "it did die")
        self.assertEqual((len(self.got), self.failed), (1, []), "and nobody had to notice")

    def test_an_engine_that_always_dies_is_reported(self):
        w = self.worker()
        w.configure(EngineConfig(("/usr/bin/false",), 1, 16, 0, (), "Broken"))
        w.analyse(1, chess.Board(), 0.1, 1)
        self.assertTrue(wait_for(lambda: self.failed))
        self.assertEqual(self.got, [])


class SessionTest(unittest.TestCase):
    def setUp(self):
        self.s = new_session(self, Settings(interval_s=0.1))
        self.board = chess.Board()
        self.title = "Play Chess Online Against the Computer - Chess.com"
        self.info = lambda: macos.WindowInfo(7, 1, "Safari", self.title, 0, 0, 480, 480, True)
        fake_window(self, lambda: self.info(), lambda: GREEN.to_array(self.board, 480))
        p = mock.patch.object(macos, "screen_capture_allowed", return_value=True)
        p.start()
        self.addCleanup(p.stop)
        img = GREEN.to_array(chess.Board(), 480)
        meta = self.s.profiles.save(calibrate(img)[0], "Safari board", img)
        self.s.source = Source("window", [0, 0, 480, 480], "Safari", self.title, 7, 1, meta.id, [480, 480])

    def moves(self):
        return [m.uci() for m in self.s.tracker.board.move_stack]

    def play(self, san):
        self.board.push_san(san)
        self.assertTrue(wait_for(lambda: self.moves() == [m.uci() for m in self.board.move_stack], 5), self.moves())

    def test_an_error_in_one_look_does_not_stop_the_next(self):
        self.assertTrue(self.s.start())
        self.play("e4")
        real, calls = self.s._process, []

        def broken(img):
            calls.append(1)
            if len(calls) < 4:
                raise RuntimeError("boom")
            real(img)

        self.s._process = broken
        with self.assertLogs("metalmate", logging.ERROR) as logged:
            self.play("e5")
        self.assertGreaterEqual(len(calls), 4)
        self.assertEqual(sum("boom" in m for m in logged.output), 1, "logged once, not in every frame")

    def test_the_game_is_followed_when_it_cannot_be_saved(self):
        self.s.start()
        self.play("e4")
        good, self.s.store.db = self.s.store.db, mock.Mock()
        broken = sqlite3.OperationalError("database or disk is full")
        self.s.store.db.execute.side_effect = self.s.store.db.executemany.side_effect = broken
        try:
            self.play("e5")
            self.play("Nf3")
        finally:
            self.s.store.db = good
        self.play("Nc6")
        self.assertEqual(self.s.history, ["e4", "e5", "Nf3", "Nc6"])

    def test_recording_switched_on_mid_game_records_the_whole_game(self):
        self.s.settings.record_games = False
        self.s.start()
        self.play("d4")
        self.play("d5")
        self.assertIsNone(self.s.game_id)
        self.s.settings.record_games = True
        self.play("c4")
        self.assertEqual([san for _, san in self.s.store.moves(self.s.game_id)], ["d4", "d5", "c4"])

    def test_another_apps_window_with_the_same_number_is_not_read(self):
        """Window numbers start over when the Mac restarts, so the saved one may now belong to anything."""
        self.info = lambda: macos.WindowInfo(7, 99, "Mail", "Inbox", 0, 0, 480, 480, True)
        with mock.patch.object(macos, "find_window", return_value=None):
            rect, why = self.s.resolve()
        self.assertIsNone(rect)
        self.assertIn("Safari", why)

    def test_unused_engine_is_replaced_by_one_that_works(self):
        reg = self.s.engines
        gone = reg.add_engine("Gone", ["/nonexistent/engine"])
        works = reg.add_engine("Works", fake_cmd("Works"))
        self.addCleanup(lambda: (reg.remove_engine(gone.id), reg.remove_engine(works.id)))
        self.s.settings.active_engine_profile = next(p.id for p in reg.profiles() if p.engine_id == gone.id)
        with mock.patch("metalmate.session.find_stockfish", return_value=""):
            self.s._on_engine_failed("The engine isn't there any more.")
        self.assertTrue(reg.engine(self.s.engine_profile.engine_id).available)
        self.assertIsNot(self.s.engine_ok, False)


class ErrorsTest(unittest.TestCase):
    def test_uncaught_errors_are_logged_and_counted(self):
        old = sys.excepthook
        self.addCleanup(setattr, sys, "excepthook", old)
        self.addCleanup(setattr, __import__("threading"), "excepthook", __import__("threading").excepthook)
        log.catch_everything()

        def fail():
            try:
                raise ValueError("lost in a slot")
            except ValueError as exc:
                sys.excepthook(ValueError, exc, exc.__traceback__)

        with self.assertLogs("metalmate", logging.ERROR) as logged:
            for _ in range(12):
                fail()
        self.assertEqual(len(logged.output), 2)               # the first with its traceback, then the tenth
        self.assertIn("lost in a slot", logged.output[0])
        self.assertIn("10 times", logged.output[1])


if __name__ == "__main__":
    unittest.main()
