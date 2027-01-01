import os
import sys

# The environment can tell Qt and Python to load code from anywhere. An app that may see your screen
# doesn't take such hints (the one that stays is set by the app itself, to its own folder).
if getattr(sys, "frozen", False):
    for name in list(os.environ):
        if name.startswith(("QT_", "QML", "DYLD_", "PYTHON")) and \
                not (name == "QT_PLUGIN_PATH" and os.environ[name].startswith(sys._MEIPASS + os.sep)):
            del os.environ[name]

role = os.environ.get("METALMATE_ROLE")
if role == "overlay":
    from metalmate.overlay_host import host_main  # the background helper that draws the guides

    host_main()
elif role == "words":
    from metalmate.words import reader_main  # the one that reads what a site writes over the board

    reader_main()
else:
    from metalmate.app import main

    main()
