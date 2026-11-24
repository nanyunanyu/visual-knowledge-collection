from __future__ import annotations

import threading


def start_daemon(target, args=(), name=None):
    options = {"target": target, "args": args, "daemon": True}
    if name is not None:
        options["name"] = name
    thread = threading.Thread(**options)
    thread.start()
    return thread
