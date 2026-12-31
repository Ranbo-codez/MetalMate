"""Import first in every test module: offscreen Qt, one QApplication for all tests, and a
throwaway data folder so tests never touch your real games or settings."""
import os
import sys
import tempfile
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("METALMATE_DATA", tempfile.mkdtemp(prefix="metalmate-test-"))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from metalmate import macos  # noqa: E402  (first: it sets numpy up)
import numpy as np  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

app = QApplication.instance() or QApplication([])


def fake_window(test, info, picture) -> None:
    """For the rest of the test, macOS has just one window: `info()` says where it is and `picture()` what
    it shows (RGB). Everything above that, cameras included, is the real thing."""
    from unittest import mock

    def pixels(_window_id, rect=None):
        img = picture()
        if rect is not None:
            x, y, w, h = (int(round(v)) for v in rect)
            img = img[max(0, y):y + h, max(0, x):x + w]
        if not img.size:
            return None
        bgrx = np.dstack([img[:, :, ::-1], np.full(img.shape[:2], 255, np.uint8)])
        return np.frombuffer(bgrx.tobytes(), np.uint32).reshape(img.shape[:2])

    for name, value in (("AVAILABLE", True), ("window_info", lambda _id: info()), ("_window_pixels", pixels),
                        ("covering", lambda *a: (0.0, ""))):
        p = mock.patch.object(macos, name, value)
        p.start()
        test.addCleanup(p.stop)
