#!/usr/bin/env python3
"""Names for screenshots nobody gave a path for, and their clean-up: /tmp is often RAM, and nobody else removes them.

Zero third-party dependencies. MIT License.
"""
from __future__ import annotations

import os
import re
import tempfile
import time

KEEP = 30             # newest ones that stay
MAX_AGE_S = 86400.0   # and none longer than this


def new_shot(prefix: str, keep: int = KEEP) -> str:
    """A new empty private PNG called prefix + random part. Older ones of this prefix go, beyond the newest `keep`."""
    root = tempfile.gettempdir()
    ours = re.compile(re.escape(prefix) + r"[A-Za-z0-9_]{8}\.png")
    found = []
    try:
        with os.scandir(root) as it:
            for e in it:
                if ours.fullmatch(e.name) and e.is_file(follow_symlinks=False):
                    st = e.stat(follow_symlinks=False)
                    if st.st_uid == os.getuid():
                        found.append((st.st_mtime, e.path))
    except OSError:
        pass
    found.sort(reverse=True)
    now = time.time()
    for i, (mtime, path) in enumerate(found):
        if i >= keep - 1 or now - mtime > MAX_AGE_S:
            try:
                os.unlink(path)
            except OSError:
                pass
    fd, path = tempfile.mkstemp(prefix=prefix, suffix=".png")
    os.close(fd)
    return path
