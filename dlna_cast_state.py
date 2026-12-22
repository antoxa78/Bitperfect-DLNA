#!/usr/bin/env python3
"""Tiny shared state file so a manual DLNA cast can temporarily pause the fooyin bridge."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Optional


def override_path() -> Path:
    runtime = os.environ.get("XDG_RUNTIME_DIR") or "/tmp"
    return Path(runtime) / "bitperfect-dlna-manual.json"


def write_override(url: str, mode: str, pid: Optional[int] = None) -> None:
    path = override_path()
    payload = {
        "pid": os.getpid() if pid is None else int(pid),
        "url": url,
        "mode": mode,
        "created": time.time(),
    }
    try:
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload), encoding="utf-8")
        tmp.replace(path)
    except Exception:
        pass


def read_override() -> Optional[dict]:
    try:
        data = json.loads(override_path().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def clear_override(pid: Optional[int] = None) -> None:
    try:
        path = override_path()
        if pid is not None:
            data = read_override()
            if data is not None and int(data.get("pid") or -1) != int(pid):
                return
        path.unlink(missing_ok=True)
    except Exception:
        pass


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
