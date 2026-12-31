"""Security, privacy and fair play: what may be downloaded and from where, what's never logged or run by
itself, names that look like HTML, and staying off live games against people."""
from tests._qt import app, fake_window  # noqa: F401  (offscreen Qt + scratch data folder; must be first)
import hashlib
import io
import json
import os
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import unittest
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from PySide6.QtCore import Qt

from metalmate import config, engines, lockin, macos
from metalmate import mmchess as chess
from metalmate.catalog import CatalogEngine, github
from metalmate.config import Settings
from metalmate.engines import EngineRegistry, InstallError, InstallJob
from metalmate.render import BoardRenderer
from metalmate.session import LIVE_GAME_TEXT, LiveSession, Source
from metalmate.ui.controls import Chip, ElidedLabel, label, tip
from metalmate.vision import calibrate
from tests.test_engines import FAKE

LIVE = "Play Chess Online for Free with Friends - 2 Player Chess - Chess.com"
BOTS = "Play Chess Online Against the Computer - Chess.com"


def script(name: str) -> bytes:
    return f"#!/bin/sh\nexec '{sys.executable}' '{FAKE}' --name '{name}' \"$@\"\n".encode()


class Server:
    """A local web server: paths to bytes, or to (code, headers) for redirects."""

    def __init__(self, test: unittest.TestCase, trusted: bool = True) -> None:
        self.pages, self.asked = {}, []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                outer.asked.append((self.path, dict(self.headers)))
                page = outer.pages.get(self.path)
                if isinstance(page, tuple):
                    self.send_response(page[0])
                    for k, v in page[1].items():
                        self.send_header(k, v)
                    self.end_headers()
                elif page is None:
                    self.send_error(404)
                else:
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(page)))
                    self.end_headers()
                    try:
                        self.wfile.write(page)
                    except OSError:
                        pass

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{server.server_address[1]}"
        threading.Thread(target=server.serve_forever, daemon=True).start()
        test.addCleanup(server.server_close)
        test.addCleanup(server.shutdown)
        if trusted:
            engines.TEST_SERVERS.add(self.url)


class DownloadTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.web = Server(self)
        self.reg = EngineRegistry(self.dir / "engines.json")

    def offer(self, data: bytes, name: str = "fish-macos", **asset) -> None:
        self.web.pages["/fish"] = data
        self.web.pages["/repos/t/fish/releases/latest"] = json.dumps({"tag_name": "v1", "assets": [
            {"name": name, "size": len(data), "browser_download_url": f"{self.web.url}/fish",
             "digest": "sha256:" + hashlib.sha256(data).hexdigest(), **asset}]}).encode()

    def install(self, inner: str = ""):
        entry = CatalogEngine("fish", "Fish", "1", "", None, "", "", "", "", (github("t/fish", universal="macos", inner=inner),))
        job = InstallJob(entry, self.reg, self.dir / "engines", api_base=self.web.url)
        job.start()
        job.wait(30)
        app.processEvents()
        return job.result

    def test_only_known_servers_and_only_https(self):
        for url in ("https://github.com/x/y", "https://ghcr.io/v2/x", "https://formulae.brew.sh/api/x.json"):
            self.assertEqual(engines._check_url(url), url)
        for url in ("http://github.com/x", "https://github.com.evil.example/x", "https://evil.example/github.com",
                    "https://user@evil.example/", "https://github.com:8443/x", "file:///etc/passwd", "ftp://github.com/x"):
            with self.assertRaises(InstallError, msg=url):
                engines._check_url(url)

    def test_a_redirect_to_another_server_is_not_followed(self):
        other = Server(self, trusted=False)
        other.pages["/evil"] = script("Evil")
        self.offer(script("Fish"))
        self.web.pages["/fish"] = (302, {"Location": f"{other.url}/evil"})
        ok, message, _ = self.install()
        self.assertFalse(ok)
        self.assertIn("refused", message)
        self.assertEqual(other.asked, [], "it wasn't even contacted")

    def test_a_token_stays_with_its_server(self):
        other = Server(self)
        other.pages["/file"] = b"data"
        self.web.pages["/file"] = (302, {"Location": f"{other.url}/file"})
        req = engines.urllib.request.Request(f"{self.web.url}/file", headers={"Authorization": "Bearer QQ=="})
        with engines._open(req, 5) as resp:
            self.assertEqual(resp.read(), b"data")
        self.assertIn("Authorization", self.web.asked[0][1])
        self.assertNotIn("Authorization", other.asked[0][1])

    def test_a_download_that_isnt_what_github_says_is_refused(self):
        self.offer(script("Fish"), digest="sha256:" + "0" * 64)
        ok, message, _ = self.install()
        self.assertFalse(ok)
        self.assertIn("checksum", message)
        self.assertEqual(list((self.dir / "engines" / "fish").iterdir()), [], "nothing of it is left")

    def test_a_bigger_download_than_announced_is_refused(self):
        self.offer(script("Fish") + b"#" * 5000, size=20)
        self.assertIn("bigger", self.install()[1])

    def test_archives_cannot_write_outside_their_folder(self):
        def tar(name, **info):
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode="w:gz") as t:
                ti = tarfile.TarInfo(name)
                data = script("Fish")
                ti.size = len(data)
                for k, v in info.items():
                    setattr(ti, k, v)
                t.addfile(ti, io.BytesIO(data))
            return buf.getvalue()

        def zipped(name):
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as z:
                z.writestr(name, script("Fish"))
            return buf.getvalue()

        for name, data in (("m-macos.tar.gz", tar("../../outside")), ("m-macos.zip", zipped("../outside")),
                           ("m-macos.tar.gz", tar("link", type=tarfile.SYMTYPE, linkname="/etc/passwd", size=0)),
                           ("m-macos.tar.gz", b"not an archive")):
            self.offer(data, name)
            ok, message, _ = self.install()
            self.assertFalse(ok, name)
            self.assertRegex(message, "belong|damaged")
        self.assertEqual([p.name for p in self.dir.rglob("outside")], [])

    def test_a_download_that_unpacks_to_far_too_much_is_refused(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("zeros", b"\0" * 200_000)
        self.offer(buf.getvalue(), "m-macos.zip")
        with mock.patch.object(engines, "MAX_UNPACKED", 100_000):
            self.assertIn("too big", self.install()[1])

    def test_names_from_the_internet_stay_in_the_folder(self):
        self.offer(script("Fish"), "../../../macos-evil")
        ok, message, engine_id = self.install()
        self.assertTrue(ok, message)
        path = Path(self.reg.engine(engine_id).path).resolve()
        self.assertIn((self.dir / "engines" / "fish").resolve(), path.parents)

    def test_the_old_version_stays_until_the_new_one_works(self):
        self.offer(script("Fish 1"))
        ok, _, engine_id = self.install()
        self.assertTrue(ok)
        old = Path(self.reg.engine(engine_id).path)
        profiles = [p.id for p in self.reg.profiles()]
        self.offer(b"#!/bin/sh\nexit 1\n")                          # an update that doesn't run
        self.assertFalse(self.install()[0])
        self.assertTrue(old.exists())
        self.assertTrue(self.reg.engine(engine_id).available)
        self.offer(script("Fish 2"))
        ok, _, again = self.install()
        self.assertTrue(ok)
        info = self.reg.engine(engine_id)
        self.assertEqual((again, info.uci_name, [p.id for p in self.reg.profiles()]), (engine_id, "Fish 2", profiles))
        self.assertFalse(old.exists(), "and then it's cleaned up")


@unittest.skipUnless(lockin._rules(False), "macOS's sandbox isn't available here")
class LockedInTest(unittest.TestCase):
    """What an engine can and can't do. The "engine" here is a nosy Python program."""

    def nosy(self, code: str, free: bool = False) -> str:
        out = subprocess.run(lockin.locked_in([sys.executable, "-c", code], free), env=lockin.environment(),
                             capture_output=True, text=True, timeout=30)
        return (out.stdout + out.stderr).strip().splitlines()[-1]

    def test_no_network_unless_allowed(self):
        web = Server(self)
        web.pages["/"] = b"hello"
        code = f"import urllib.request; print(urllib.request.urlopen('{web.url}/').read())"
        self.assertIn("not permitted", self.nosy(code))
        self.assertEqual(web.asked, [])
        self.assertEqual(self.nosy(code, free=True), "b'hello'")

    def test_no_changing_files(self):
        target = Path.home() / ".metalmate-test-file"
        self.addCleanup(target.unlink, missing_ok=True)
        self.assertIn("not permitted", self.nosy(f"open({str(target)!r}, 'w')"))
        self.assertFalse(target.exists())
        self.assertEqual(self.nosy(f"print(len(open({__file__!r}).read()) > 0)"), "True", "reading is fine")

    def test_no_looking_at_the_screen_even_if_allowed_more(self):
        code = "import Quartz; print(Quartz.CGWindowListCopyWindowInfo(Quartz.kCGWindowListOptionAll, 0))"
        for free in (False, True):
            self.assertEqual(self.nosy(code, free), "None")

    @unittest.skipUnless(os.environ.get("CI"), "would open an app on your screen if the lock failed")
    def test_no_opening_web_pages_through_other_apps(self):
        out = subprocess.run(lockin.locked_in(["/usr/bin/open", "-g", "-a", "TextEdit"]), capture_output=True, timeout=30)
        self.assertNotEqual(out.returncode, 0)

    def test_a_missing_engine_is_told_apart_from_a_broken_one(self):
        with self.assertRaises(FileNotFoundError):
            lockin.locked_in(["/nonexistent/engine"])
        with self.assertRaises(PermissionError):
            lockin.locked_in([__file__])

    def test_secrets_in_the_environment_are_not_passed_on(self):
        with mock.patch.dict("os.environ", {"GITHUB_TOKEN": "secret", "DYLD_INSERT_LIBRARIES": "/evil.dylib"}):
            env = lockin.environment()
        self.assertNotIn("GITHUB_TOKEN", env)
        self.assertNotIn("DYLD_INSERT_LIBRARIES", env)

    def test_every_engine_is_started_locked_in(self):
        """Only start_engine (which locks them in) may start one."""
        app_code = Path(config.__file__).parent
        starting = {str(f.relative_to(app_code)): f.read_text().count("popen_uci(") for f in app_code.rglob("*.py")}
        self.assertEqual({f: n for f, n in starting.items() if n}, {"engines.py": 1, "mmchess/engine.py": 1})
        self.assertIn("popen_uci(locked_in(", (app_code / "engines.py").read_text())


class ProgramsTest(unittest.TestCase):
    def test_nothing_in_downloads_is_run_by_itself(self):
        self.assertFalse([g for g in config._STOCKFISH_GLOBS if "Downloads" in g or g.startswith("~")])

    def test_showing_an_engine_in_the_finder_does_not_run_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            engine = Path(tmp) / "stockfish"
            engine.write_text("#!/bin/sh\n")
            engine.chmod(engine.stat().st_mode | stat.S_IXUSR)
            with mock.patch.object(macos.subprocess, "Popen") as run, mock.patch.object(macos, "IS_MAC", True):
                macos.reveal_in_finder(str(engine))
                macos.reveal_in_finder(tmp)
        self.assertEqual([c.args[0] for c in run.call_args_list],
                         [["/usr/bin/open", "-R", str(engine)], ["/usr/bin/open", tmp]])

    def test_helpers_are_started_by_their_full_path(self):
        import re
        for f in (Path(config.__file__).parent).rglob("*.py"):
            for program in re.findall(r"(?:Popen|run)\(\s*\[\s*\"([^\"]+)\"", f.read_text()):
                self.assertTrue(program.startswith("/"), f"{f.name} starts {program}")
            self.assertNotIn("shell=True", f.read_text(), f.name)


class NamesTest(unittest.TestCase):
    def test_names_that_look_like_html_are_shown_as_they_are(self):
        name = "<img src='file:///etc/passwd'><b>Nova</b>"
        for w in (label(name), Chip(name), ElidedLabel(name)):
            self.assertEqual(w.textFormat(), Qt.TextFormat.PlainText)
            self.assertEqual(w.text(), name)
        self.assertNotIn("<img", tip(name))
        self.assertEqual(tip("Nova"), "Nova")


class FairPlayAndPrivacyTest(unittest.TestCase):
    def setUp(self):
        self.s = LiveSession(Settings())
        self.addCleanup(self.s.shutdown)
        self.title, self.window = BOTS, BoardRenderer("green").to_array(chess.Board(), 480)
        fake_window(self, lambda: macos.WindowInfo(7, 1, "Safari", self.title, 0, 0, 480, 480, True), lambda: self.window)
        meta = self.s.profiles.save(calibrate(self.window)[0], "Safari board", self.window)
        self.s.source = Source("window", [0, 0, 480, 480], "Safari", BOTS, 7, 1, meta.id, [480, 480])

    def test_off_on_live_games_against_people(self):
        self.assertIsNotNone(self.s.resolve()[0])
        self.title = LIVE
        self.assertEqual(self.s.resolve(), (None, LIVE_GAME_TEXT))

    def test_a_screen_area_over_a_live_game_is_off_too(self):
        self.s.source = Source("screen", [100, 100, 400, 400])
        for title, on in ((BOTS, True), (LIVE, False), ("", True)):
            with mock.patch.object(macos, "title_at", return_value=title):
                self.assertEqual(self.s.resolve()[0] is not None, on, title)

    def test_the_voice_stops_there(self):
        self.title = LIVE
        with mock.patch.object(type(self.s), "running", True), mock.patch.object(self.s.speaker, "stop") as stop:
            self.s.tick()
        stop.assert_called()

    def test_other_pages_are_not_written_to_the_log(self):
        """Which page you switched to is private, even from the log in your own folder."""
        self.s._game_title = self.s.window_title = BOTS
        self.s.window_title = "My bank - Account 1234"
        self.window = BoardRenderer("green").to_array(chess.Board(), 480)[:, :, ::-1] // 8 + 100
        page = self.window.copy()
        page[:] = 250
        page[100:110, 50:400] = 20
        with self.assertLogs("metalmate") as logged:
            self.s._process(page)
            self.s._process(page)
        text = "\n".join(logged.output)
        self.assertIn("out of view", text)
        self.assertNotIn("bank", text)


if __name__ == "__main__":
    unittest.main()
