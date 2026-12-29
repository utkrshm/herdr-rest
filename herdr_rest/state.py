"""Atomic persistence, process locks, and watcher control requests."""

from __future__ import annotations

import errno
import json
import os
import time
from pathlib import Path
from typing import Any

from .config import state_dir
from .utils import atomic_create, atomic_replace


class Registry:
    def __init__(self, directory: Path, filename: str = "registry.json"):
        self.path = directory / filename

    def load(self) -> dict[str, dict[str, Any]]:
        try:
            data = json.loads(self.path.read_text())
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            return {}

        return data if isinstance(data, dict) else {}

    def save(self, data: dict[str, dict[str, Any]]) -> None:
        atomic_replace(self.path, json.dumps(data, indent=2, sort_keys=True) + "\n")


class FileLock:
    def __init__(self, path: Path, blocking: bool = True):
        self.path, self.blocking, self.handle = path, blocking, None

    def __enter__(self) -> "FileLock":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.handle = self.path.open("a+")

        try:
            import fcntl

            flags = fcntl.LOCK_EX | (0 if self.blocking else fcntl.LOCK_NB)
            fcntl.flock(self.handle, flags)
        except (ImportError, BlockingIOError, OSError) as exc:
            if isinstance(exc, OSError) and exc.errno not in (errno.EACCES, errno.EAGAIN):
                raise

            self.handle.close()
            self.handle = None
            raise TimeoutError(f"lock busy: {self.path}") from exc

        return self

    def __exit__(self, *_: object) -> None:
        if self.handle:
            self.handle.close()
            self.handle = None


class Singleton(FileLock):
    def __enter__(self) -> "Singleton":
        super().__enter__()

        self.handle.seek(0)
        self.handle.truncate()
        self.handle.write(str(os.getpid()))
        self.handle.flush()

        return self


def request_focus(env: dict[str, str] | None = None) -> None:
    """Write the current Herdr session's coalesced focus wake request."""
    atomic_create(state_dir(env) / "wake.request", "")


SLEEP_REQUESTS = "sleep-requests"


def request_sleep(pane_id: str, env: dict[str, str] | None = None) -> None:
    """Queue a sleep request for one pane and wake the watcher to handle it."""
    directory = state_dir(env)
    payload = json.dumps({"pane_id": pane_id, "requested_at": time.time()})
    # One file per request, so rapid presses never overwrite each other.
    atomic_create(directory / SLEEP_REQUESTS / f"{time.time_ns()}-{os.getpid()}.json", payload)
    request_focus(env)


def take_sleep_requests(directory: Path) -> list[dict[str, object]]:
    """Consume queued sleep requests, oldest first."""
    requests = []
    try:
        paths = sorted((directory / SLEEP_REQUESTS).glob("*.json"))
    except OSError:
        return []
    for path in paths:
        try:
            data = json.loads(path.read_text())
            path.unlink()
        except FileNotFoundError:
            continue
        except (OSError, json.JSONDecodeError):
            # Drop unreadable requests rather than retrying them forever.
            try:
                path.unlink()
            except OSError:
                pass
            continue
        if isinstance(data, dict):
            requests.append(data)
    return requests


def target_pane(env: dict[str, str] | None = None) -> str | None:
    """Resolve the pane a plugin action was invoked for."""
    env = os.environ if env is None else env
    try:
        context = json.loads(env.get("HERDR_PLUGIN_CONTEXT_JSON") or "{}")
    except json.JSONDecodeError:
        context = {}
    pane = context.get("focused_pane_id") if isinstance(context, dict) else None
    if isinstance(pane, str) and pane:
        return pane
    return env.get("HERDR_PANE_ID") or None
