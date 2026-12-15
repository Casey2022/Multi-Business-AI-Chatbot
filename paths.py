# paths.py — where the app keeps what it writes: the database and the
# search index.
#
# By default both sit next to the code. On Render that folder is rebuilt
# on every deploy, so owners' edits vanished with each one (the backlog's
# "Persistence on Render"). A Render disk survives deploys; set DATA_DIR to
# where it is mounted (e.g. /var/data) and both files live there instead.
#
# If DATA_DIR is set but the folder isn't there, the app refuses to start.
# A disk that failed to mount looks exactly like an empty folder: writing
# into it would work, then vanish at the next deploy, with nothing to say
# anything was wrong.

import os
from pathlib import Path

HERE = Path(__file__).resolve().parent


class DataDirMissing(RuntimeError):
    pass


def data_dir():
    """The folder for the database and the search index."""
    configured = os.environ.get("DATA_DIR", "").strip()
    if not configured:
        return HERE
    folder = Path(configured)
    if not folder.is_dir():
        raise DataDirMissing(
            f"DATA_DIR is {configured!r}, but there's no such folder. On Render, "
            "check the disk's mount path matches DATA_DIR exactly; until it "
            "does, nothing would be kept across deploys.")
    return folder


def database():
    return data_dir() / "chatbot.db"


def search_index():
    return data_dir() / "chroma_db"
