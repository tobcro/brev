"""Start at Login: an entry in ~/.config/autostart that runs Brev with --background.

The entry itself is the setting, so it stays right if the user removes it in
another tool (GNOME Tweaks, for one).
"""

from __future__ import annotations

import logging
import os
import shlex

from gi.repository import GLib

from . import APP_ID

log = logging.getLogger(__name__)


def _path() -> str:
    return os.path.join(GLib.get_user_config_dir(), "autostart", APP_ID + ".desktop")


def _command() -> str:
    """The same launcher install.sh puts in the app grid: bin/brev in this checkout."""
    here = os.path.dirname(os.path.abspath(__file__))
    launcher = os.path.join(os.path.dirname(here), "bin", "brev")
    return shlex.quote(launcher) if os.path.exists(launcher) else "brev"


def is_enabled() -> bool:
    keyfile = GLib.KeyFile()
    try:
        keyfile.load_from_file(_path(), GLib.KeyFileFlags.NONE)
    except GLib.Error:
        return False
    for key in ("Hidden", "X-GNOME-Autostart-enabled"):
        try:
            if keyfile.get_boolean("Desktop Entry", key) == (key == "Hidden"):
                return False
        except GLib.Error:
            pass  # not set
    return True


def set_enabled(enabled: bool) -> bool:
    """Write or remove the entry. Returns False if that failed."""
    path = _path()
    try:
        if not enabled:
            if os.path.exists(path):
                os.remove(path)
            return True
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as entry:
            entry.write("[Desktop Entry]\n"
                        "Type=Application\n"
                        "Name=Brev\n"
                        "Comment=Check for new mail in the background\n"
                        f"Exec={_command()} --background\n"
                        f"Icon={APP_ID}\n"
                        "Terminal=false\n"
                        "X-GNOME-Autostart-enabled=true\n")
        return True
    except OSError as err:
        log.warning("Could not change Start at Login: %s", err)
        return False
