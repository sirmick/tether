"""The event log: one timeline of everything the daemon sees and does.

Clients appearing, navigating and going away; commands issued (and by whom), picked
up, answered or timed out; history captures; feed saves and skips; pins; auth
failures. The status page tails it, `puppet log` prints it, and it is the first
thing to read when "nothing happened".

Kept in memory (bounded) for tailing, and appended to ``events.jsonl`` under the
puppet home so it survives a restart. Values are previews — never whole pages.
"""

from __future__ import annotations

import json
import threading
import time
from collections import deque
from pathlib import Path

MEMORY = 2000
ROTATE_BYTES = 20 * 1024 * 1024
PREVIEW = 300


def preview(v, n: int = PREVIEW) -> str:
    s = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False, default=str)
    return s if len(s) <= n else s[:n] + f"… ({len(s)} chars)"


class EventLog:
    def __init__(self, root: Path):
        self.path = Path(root) / "events.jsonl"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._buf: deque[dict] = deque(maxlen=MEMORY)
        self._next = 1
        self._reload()

    def _reload(self):
        """Resume ids (and the tail) from disk so the UI's `since` cursor stays valid."""
        if not self.path.exists():
            return
        try:
            with self.path.open() as fh:
                tail = deque(fh, maxlen=MEMORY)
            for line in tail:
                try:
                    self._buf.append(json.loads(line))
                except ValueError:
                    continue
            if self._buf:
                self._next = self._buf[-1]["id"] + 1
        except OSError:
            pass

    def emit(self, kind: str, **fields) -> dict:
        with self._lock:
            ev = {"id": self._next, "ts": time.time(), "kind": kind,
                  **{k: v for k, v in fields.items() if v is not None}}
            self._next += 1
            self._buf.append(ev)
            try:
                if self.path.exists() and self.path.stat().st_size > ROTATE_BYTES:
                    self.path.replace(self.path.with_suffix(".jsonl.1"))
                with self.path.open("a") as fh:
                    fh.write(json.dumps(ev, default=str) + "\n")
            except OSError:
                pass
            return ev

    def since(self, after: int = 0, limit: int = 200, kinds: list[str] | None = None) -> list[dict]:
        with self._lock:
            out = [e for e in self._buf if e["id"] > after
                   and (not kinds or any(e["kind"].startswith(k) for k in kinds))]
        return out[-limit:]

    def purge(self, drop, apply: bool = False) -> int:
        """Remove events for which drop(event) is true, from memory and from disk (both the
        live file and the rotated one). Ids are kept, so tailing cursors stay valid."""
        with self._lock:
            n = sum(1 for e in self._buf if drop(e))
            if not apply:
                n_disk = 0
                for path in (self.path, self.path.with_suffix(".jsonl.1")):
                    if path.exists():
                        for line in path.open():
                            try:
                                n_disk += bool(drop(json.loads(line)))
                            except ValueError:
                                pass
                return max(n, n_disk)
            self._buf = deque((e for e in self._buf if not drop(e)), maxlen=MEMORY)
            total = 0
            for path in (self.path, self.path.with_suffix(".jsonl.1")):
                if not path.exists():
                    continue
                kept = []
                for line in path.open():
                    try:
                        if drop(json.loads(line)):
                            total += 1
                            continue
                    except ValueError:
                        pass
                    kept.append(line)
                tmp = path.with_suffix(".tmp")
                tmp.write_text("".join(kept))
                tmp.replace(path)
            return max(n, total)

    def last_id(self) -> int:
        with self._lock:
            return self._next - 1
