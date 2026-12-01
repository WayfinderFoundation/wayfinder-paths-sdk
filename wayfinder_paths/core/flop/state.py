"""Per-box FLOP state under `.wayfinder/flop/` (on a Shell this is the persisted user vault).

It records this box's spend, activity and pending faucet claims, so the directory is
0700 and the file 0600. The MCP server and the recurring job both write it, so every
read-modify-write holds an advisory lock on a sibling file.
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

try:
    import fcntl
except ImportError:  # pragma: no cover - not on POSIX: writes are not serialised
    fcntl = None  # type: ignore[assignment]

from wayfinder_paths.runner.paths import find_repo_root

MAX_ACTIVITY_ENTRIES = 200


def state_dir() -> Path:
    override = os.environ.get("WAYFINDER_FLOP_STATE_DIR")
    base = (
        Path(override).expanduser()
        if override
        else find_repo_root() / ".wayfinder" / "flop"
    )
    base.mkdir(parents=True, exist_ok=True)
    base.chmod(0o700)
    return base


def _state_path() -> Path:
    return state_dir() / "state.json"


def read_state() -> dict[str, Any]:
    path = _state_path()
    if not path.exists():
        return {}
    return json.loads(path.read_text())


def write_state(state: dict[str, Any]) -> None:
    path = _state_path()
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name, suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(state, handle, indent=2, sort_keys=True)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


@contextmanager
def _locked() -> Iterator[None]:
    if fcntl is None:
        yield
        return
    path = state_dir() / "state.lock"
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def mutate_state(change: Callable[[dict[str, Any]], Any]) -> Any:
    """Apply `change` to the state in place and save it, with no other writer between
    the read and the write. Returns what `change` returns. Not reentrant."""
    with _locked():
        state = read_state()
        result = change(state)
        write_state(state)
        return result


def update_state(**sections: Any) -> dict[str, Any]:
    def change(state: dict[str, Any]) -> dict[str, Any]:
        state.update(sections)
        return state

    return mutate_state(change)


def record_activity(entry: dict[str, Any]) -> None:
    def change(state: dict[str, Any]) -> None:
        log = state.get("activity", [])
        log.append({"at": int(time.time()), **entry})
        state["activity"] = log[-MAX_ACTIVITY_ENTRIES:]

    mutate_state(change)


def utc_day(now: float | None = None) -> str:
    return time.strftime(
        "%Y-%m-%d", time.gmtime(now if now is not None else time.time())
    )


def spent_today(now: float | None = None) -> int:
    spend = read_state().get("spend", {})
    return int(spend.get(utc_day(now), 0))


def add_spend(raw: int, now: float | None = None) -> int:
    day = utc_day(now)

    def change(state: dict[str, Any]) -> int:
        total = int(state.get("spend", {}).get(day, 0)) + raw
        # Only today's total is kept; older days are of no use to the cap.
        state["spend"] = {day: str(total)}
        if raw > 0:
            state["last_spend_at"] = int(now if now is not None else time.time())
        return total

    return mutate_state(change)


def last_spend_at() -> int:
    """When this box last paid for inference from the account (epoch seconds, 0 if never)."""
    return int(read_state().get("last_spend_at") or 0)
