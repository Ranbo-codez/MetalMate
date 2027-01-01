"""The words in a picture, read by macOS itself, on this Mac.

It happens in a helper process that ends right after: the reader takes some 100 MB, and nothing that goes
wrong in it can touch the app. The very first time macOS prepares the reader for an app, which takes
several seconds; prepare() gets that over with while nobody's waiting for it."""
from __future__ import annotations

import json
import os
import subprocess
import sys

TIMEOUT_S = 30.0
PREPARE_S = 600.0   # nobody waits for that one, and stopped halfway it would start over the next time
ROLE = "words"


def read_words(img, gently: bool = False) -> list[str]:
    """The lines of text in an RGB picture, from top to bottom; empty if there are none or they can't be read.
    It takes half a second, so call it from a thread of its own."""
    from .overlay_host import ROLE_ENV, helper_command
    h, w = img.shape[:2]
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    done = subprocess.run(helper_command("metalmate.words"), input=b"%d %d %d\n" % (w, h, gently) + img[:, :, :3].tobytes(),
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, cwd=root, timeout=PREPARE_S if gently else TIMEOUT_S,
                          env=dict(os.environ, **{ROLE_ENV: ROLE}))
    return [str(line) for line in json.loads(done.stdout)] if done.returncode == 0 else []


def prepare() -> None:
    """Have macOS set the reader up, at low priority."""
    import numpy as np
    read_words(np.full((64, 64, 3), 255, np.uint8), gently=True)


def reader_main() -> None:
    """Entry point of the helper process: one picture in, its lines of text out."""
    w, h, gently = map(int, sys.stdin.buffer.readline().split())
    if gently:
        os.nice(10)
    pixels = sys.stdin.buffer.read(3 * w * h)
    import objc
    import Quartz
    from Foundation import NSDictionary
    objc.loadBundle("Vision", {}, "/System/Library/Frameworks/Vision.framework", scan_classes=False)
    request = objc.lookUpClass("VNRecognizeTextRequest").alloc().init()
    request.setUsesLanguageCorrection_(False)  # names and results are no dictionary words
    picture = Quartz.CGImageCreate(w, h, 8, 24, 3 * w, Quartz.CGColorSpaceCreateDeviceRGB(), Quartz.kCGImageAlphaNone,
                                   Quartz.CGDataProviderCreateWithCFData(pixels), None, False, Quartz.kCGRenderingIntentDefault)
    handler = objc.lookUpClass("VNImageRequestHandler").alloc().initWithCGImage_options_(picture, NSDictionary.dictionary())
    handler.performRequests_error_([request], None)
    found = [(o.boundingBox(), o.topCandidates_(1)) for o in request.results() or ()]
    found.sort(key=lambda f: -f[0].origin.y - f[0].size.height)
    answer = json.dumps([str(best[0].string()) for _, best in found if best]).encode()
    while answer:
        answer = answer[os.write(1, answer):]
    os._exit(0)


if __name__ == "__main__":
    reader_main()
