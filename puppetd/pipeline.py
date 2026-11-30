"""The pipeline: a replayable work ledger over feed captures, with inverted control.

The daemon never runs an LLM. It knows which captures exist, which stages apply to
them, and what state each (capture, stage, version) is in. Workers — an LLM over MCP,
a script over HTTP, `puppet work` wrapping a command — *pull* items, do the work, and
submit results. That keeps the daemon small and model-agnostic, and lets whoever is
calling decide cost, model and pace.

Concepts
--------
capture   one feed page, immutable, identified by the sha256 of its HTML. Ingested
          from the feed's index.jsonl (tailed by byte offset, so existing feeds are
          backfilled on first run). Never moved or rewritten.
stage     a declared unit of work in pipeline.json: which captures it applies to
          (site / urlRegex / after another stage's disposition), what input form
          workers get, instructions, and an optional JSON Schema for the output.
version   explicit, or by default a hash of the stage's definition — so editing a
          prompt or schema makes every capture pending again at the new version.
          Old results stay in the ledger under their old version.
work row  (capture, stage, version) -> pending | leased | done | failed, with the
          output JSON, a `disposition` label (the "mark": e.g. listing / irrelevant),
          attempts, and errors.
retry     a submitted `error` returns the item to pending after retryDelaySec x attempts.
lease     a claim hands out items with a token and a deadline. Submit before it
          lapses; a lapsed lease returns the item to the queue (attempts count, and
          after `maxAttempts` the item is failed until replayed). Output that fails
          the schema is rejected *without* consuming the lease, so a model can fix it.
replay    delete rows matching filters (stage, site, time range, disposition,
          state, capture ids) — they are pending again.
outputs   done rows in completion order with a cursor, for downstream consumers
          (a grove sink, a CSV, anything). The pipeline knows nothing about them.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import threading
import time
import uuid
from pathlib import Path

from .feed import Feed, html_to_text

DEFAULT_STAGES = {
    "stages": [
        # Example:
        # {"name": "classify", "site": ["fb-marketplace"], "input": "text", "maxChars": 20000,
        #  "instructions": "Is this a single vehicle listing, a search results page, or other?",
        #  "schema": {"type": "object", "required": ["kind"],
        #             "properties": {"kind": {"enum": ["listing", "search", "other"]}}},
        #  "dispositionFrom": "kind"},
        # {"name": "extract", "after": "classify", "afterDisposition": ["listing"], ...}
    ]
}

VERSIONED_KEYS = ("site", "urlRegex", "after", "afterDisposition", "input", "maxChars",
                  "instructions", "schema", "dispositionFrom")

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS captures (
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  id TEXT UNIQUE NOT NULL,          -- sha256 of the HTML
  file TEXT NOT NULL, site TEXT, url TEXT, title TEXT, captured_at TEXT, text_hash TEXT
);
CREATE TABLE IF NOT EXISTS work (
  capture TEXT NOT NULL, stage TEXT NOT NULL, version TEXT NOT NULL,
  state TEXT NOT NULL,              -- pending | leased | done | failed
  token TEXT, worker TEXT, lease_until REAL, attempts INTEGER NOT NULL DEFAULT 0,
  output TEXT, disposition TEXT, error TEXT, updated_at REAL, done_seq INTEGER,
  PRIMARY KEY (capture, stage, version)
);
CREATE INDEX IF NOT EXISTS work_token ON work(token);
CREATE INDEX IF NOT EXISTS work_done ON work(stage, version, done_seq);
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
"""


class PipelineError(Exception):
    pass


def stage_version(st: dict, upstream_version: str | None = None) -> str:
    """Explicit, or a hash of the definition — plus the upstream stage's version, so a
    change anywhere up the chain re-queues everything below it."""
    if st.get("version"):
        return str(st["version"])
    key = json.dumps({**{k: st.get(k) for k in VERSIONED_KEYS}, "_up": upstream_version},
                     sort_keys=True)
    return hashlib.sha256(key.encode()).hexdigest()[:10]


def validate(value, schema: dict | None, path: str = "$") -> list[str]:
    """A small JSON Schema subset: type, enum, required, properties, items,
    additionalProperties=false. Enough to keep a model's output honest."""
    if not schema:
        return []
    errs = []
    types = {"object": dict, "array": list, "string": str, "integer": int,
             "number": (int, float), "boolean": bool, "null": type(None)}
    t = schema.get("type")
    if t:
        allowed = t if isinstance(t, list) else [t]
        ok = any(isinstance(value, types[x]) and not (x in ("integer", "number")
                 and isinstance(value, bool)) for x in allowed if x in types)
        if not ok:
            return [f"{path}: expected {t}, got {type(value).__name__}"]
    if "enum" in schema and value not in schema["enum"]:
        errs.append(f"{path}: {value!r} not one of {schema['enum']}")
    if isinstance(value, dict):
        for k in schema.get("required", []):
            if k not in value:
                errs.append(f"{path}: missing required '{k}'")
        props = schema.get("properties", {})
        for k, v in value.items():
            if k in props:
                errs += validate(v, props[k], f"{path}.{k}")
            elif schema.get("additionalProperties") is False:
                errs.append(f"{path}: unexpected property '{k}'")
    if isinstance(value, list) and "items" in schema:
        for i, v in enumerate(value):
            errs += validate(v, schema["items"], f"{path}[{i}]")
    return errs


class Pipeline:
    def __init__(self, feed: Feed, stages_path: Path, db_path: Path, events=None):
        self.feed = feed
        self.stages_path = Path(stages_path)
        self.events = events
        db_path = Path(db_path)
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(db_path), check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._db.executescript(SCHEMA_SQL)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._cond = threading.Condition()   # guards the db; wakes long-polling claims

    def _emit(self, kind, **kw):
        if self.events:
            self.events.emit(kind, **kw)

    # ------------------------------------------------------------------ stages
    def stages(self) -> list[dict]:
        if not self.stages_path.exists():
            self.stages_path.parent.mkdir(parents=True, exist_ok=True)
            self.stages_path.write_text(json.dumps(DEFAULT_STAGES, indent=2) + "\n")
        try:
            raw = json.loads(self.stages_path.read_text())
        except ValueError as e:
            raise PipelineError(f"{self.stages_path} is not valid JSON: {e}")
        out, versions = [], {}
        for st in raw.get("stages", []):
            st = dict(st)
            st["version"] = stage_version(st, versions.get(st.get("after")))
            versions[st["name"]] = st["version"]
            out.append(st)
        return out

    def stage(self, name: str) -> dict:
        for st in self.stages():
            if st["name"] == name:
                return st
        raise PipelineError(f"no such stage: {name}")

    def set_stages(self, doc: dict) -> list[dict]:
        if not isinstance(doc, dict) or not isinstance(doc.get("stages"), list):
            raise PipelineError("expected {\"stages\": [...]}")
        names = set()
        for st in doc["stages"]:
            if not isinstance(st, dict) or not st.get("name"):
                raise PipelineError("every stage needs a 'name'")
            if st["name"] in names:
                raise PipelineError(f"duplicate stage name: {st['name']}")
            names.add(st["name"])
            if st.get("after") and st["after"] not in names:
                raise PipelineError(f"stage {st['name']}: 'after' must name an earlier stage")
            if st.get("urlRegex"):
                try:
                    re.compile(st["urlRegex"])
                except re.error as e:
                    raise PipelineError(f"stage {st['name']}: bad urlRegex: {e}")
            if st.get("input", "text") not in ("text", "html", "none"):
                raise PipelineError(f"stage {st['name']}: input must be text, html or none")
        tmp = self.stages_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(doc, indent=2) + "\n")
        tmp.replace(self.stages_path)
        stages = self.stages()
        self._emit("pipeline.stages", stages=",".join(f"{s['name']}@{s['version']}" for s in stages))
        with self._cond:
            self._cond.notify_all()
        return stages

    # ------------------------------------------------------------------ ingest
    def sync(self) -> int:
        """Ingest new lines of the feed's index.jsonl (byte-offset cursor)."""
        idx = self.feed.root / "index.jsonl"
        if not idx.exists():
            return 0
        added = 0
        with self._cond:
            row = self._db.execute("SELECT v FROM meta WHERE k='index_offset'").fetchone()
            off = int(row["v"]) if row else 0
            size = idx.stat().st_size
            if size < off:  # index rewritten/truncated: rescan (ids dedupe)
                off = 0
            with idx.open("rb") as fh:
                fh.seek(off)
                for line in fh:
                    if not line.endswith(b"\n"):
                        break  # partial write in progress; pick it up next time
                    off += len(line)
                    try:
                        m = json.loads(line)
                    except ValueError:
                        continue
                    cid = m.get("sha256")
                    if not cid or not m.get("file"):
                        continue
                    cur = self._db.execute(
                        "INSERT OR IGNORE INTO captures(id, file, site, url, title, captured_at, text_hash)"
                        " VALUES (?,?,?,?,?,?,?)",
                        (cid, m["file"], m.get("site"), m.get("url"), m.get("title"),
                         m.get("capturedAt"), m.get("textHash")))
                    added += cur.rowcount
            self._db.execute("INSERT OR REPLACE INTO meta(k, v) VALUES ('index_offset', ?)", (str(off),))
            if added:
                self._cond.notify_all()
        if added:
            self._emit("pipeline.ingest", added=added)
        return added

    # --------------------------------------------------------------- selection
    def _applies(self, st: dict, cap: sqlite3.Row) -> bool:
        sites = st.get("site")
        if sites:
            sites = [sites] if isinstance(sites, str) else sites
            if cap["site"] not in sites:
                return False
        if st.get("urlRegex") and not re.search(st["urlRegex"], cap["url"] or ""):
            return False
        return True

    def _upstream(self, st: dict, stages: dict) -> dict[str, sqlite3.Row]:
        """capture id -> done row of the `after` stage (current version)."""
        if not st.get("after"):
            return {}
        up = stages.get(st["after"])
        if not up:
            raise PipelineError(f"stage {st['name']}: unknown 'after' stage {st['after']}")
        rows = self._db.execute(
            "SELECT * FROM work WHERE stage=? AND version=? AND state='done'",
            (up["name"], up["version"])).fetchall()
        want = st.get("afterDisposition")
        return {r["capture"]: r for r in rows if not want or r["disposition"] in want}

    def _eligible(self, st: dict, stages: dict) -> list[sqlite3.Row]:
        caps = self._db.execute("SELECT * FROM captures ORDER BY seq").fetchall()
        caps = [c for c in caps if self._applies(st, c)]
        if st.get("after"):
            up = self._upstream(st, stages)
            caps = [c for c in caps if c["id"] in up]
        return caps

    # ------------------------------------------------------------------- claim
    def claim(self, stage: str | None = None, n: int = 1, worker: str | None = None,
              wait: float = 0, lease: float | None = None) -> list[dict]:
        """Lease up to n items (from one stage, or the first stage with work).

        wait > 0 long-polls until work appears (max 60s)."""
        self.sync()
        deadline = time.time() + min(max(wait, 0), 60)
        while True:
            with self._cond:
                items = self._claim_now(stage, max(1, min(int(n), 50)), worker, lease)
                if items or time.time() >= deadline:
                    return items
                self._cond.wait(min(2.0, max(0.05, deadline - time.time())))
            self.sync()

    def _claim_now(self, stage, n, worker, lease) -> list[dict]:
        stages = {s["name"]: s for s in self.stages()}
        order = [stages[stage]] if stage else list(stages.values())
        if stage and stage not in stages:
            raise PipelineError(f"no such stage: {stage}")
        now = time.time()
        out = []
        for st in order:
            rows = {r["capture"]: r for r in self._db.execute(
                "SELECT * FROM work WHERE stage=? AND version=?", (st["name"], st["version"]))}
            max_attempts = int(st.get("maxAttempts", 3))
            lease_s = float(lease or st.get("leaseSec", 300))
            up = self._upstream(st, stages) if st.get("after") else {}
            for cap in self._eligible(st, stages):
                if len(out) >= n:
                    break
                w = rows.get(cap["id"])
                if w is not None:
                    if w["state"] in ("done", "failed"):
                        continue
                    # leased: until the lease lapses; pending after an error: until its
                    # retry delay has passed (lease_until doubles as "not before").
                    if w["state"] in ("leased", "pending") and (w["lease_until"] or 0) > now:
                        continue
                    if w["attempts"] >= max_attempts:
                        self._db.execute(
                            "UPDATE work SET state='failed', token=NULL, updated_at=?,"
                            " error=COALESCE(error, 'lease expired') || ' (gave up after ' || attempts || ' attempts)'"
                            " WHERE capture=? AND stage=? AND version=?",
                            (now, cap["id"], st["name"], st["version"]))
                        self._emit("pipeline.failed", stage=st["name"], capture=cap["id"][:12],
                                   url=cap["url"], error="max attempts")
                        continue
                token = uuid.uuid4().hex
                self._db.execute(
                    "INSERT INTO work(capture, stage, version, state, token, worker, lease_until, attempts, updated_at)"
                    " VALUES (?,?,?,'leased',?,?,?,1,?)"
                    " ON CONFLICT(capture, stage, version) DO UPDATE SET state='leased', token=excluded.token,"
                    " worker=excluded.worker, lease_until=excluded.lease_until,"
                    " attempts=work.attempts+1, updated_at=excluded.updated_at",
                    (cap["id"], st["name"], st["version"], token, worker, now + lease_s, now))
                out.append(self._item(st, cap, token, now + lease_s, up.get(cap["id"])))
            if out:
                self._emit("pipeline.claim", stage=st["name"], n=len(out), worker=worker)
                break
        return out

    def _item(self, st, cap, token, lease_until, upstream) -> dict:
        item = {
            "token": token, "leaseUntil": lease_until,
            "stage": st["name"], "version": st["version"],
            "instructions": st.get("instructions"), "schema": st.get("schema"),
            "capture": {"id": cap["id"], "file": cap["file"], "site": cap["site"], "url": cap["url"],
                        "title": cap["title"], "capturedAt": cap["captured_at"]},
        }
        if upstream is not None:
            item["upstream"] = {"stage": st["after"], "disposition": upstream["disposition"],
                                "output": json.loads(upstream["output"]) if upstream["output"] else None}
        mode = st.get("input", "text")
        if mode != "none":
            try:
                html, _ = self.feed.read(cap["file"])
            except FileNotFoundError:
                item["contentError"] = "capture file missing"
                return item
            body = html if mode == "html" else html_to_text(html)
            limit = int(st.get("maxChars", 30000))
            item["contentChars"] = len(body)
            item["content"] = body if len(body) <= limit else body[:limit] + f"\n… ({len(body)} chars total)"
        return item

    # ------------------------------------------------------------------ submit
    def submit(self, token: str, output=None, disposition: str | None = None,
               error: str | None = None) -> dict:
        with self._cond:
            w = self._db.execute("SELECT * FROM work WHERE token=? AND state='leased'", (token,)).fetchone()
            if w is None:
                raise PipelineError("unknown or expired lease (the item may have been re-claimed)")
            st = next((s for s in self.stages() if s["name"] == w["stage"]), None)
            now = time.time()
            if error:
                final = st is None or w["attempts"] >= int(st.get("maxAttempts", 3))
                # Back off before a retry, so a crashing worker or a flaky page doesn't
                # burn every attempt in a second.
                retry_at = None if final else now + float((st or {}).get("retryDelaySec", 30)) * w["attempts"]
                self._db.execute(
                    "UPDATE work SET state=?, token=NULL, lease_until=?, error=?, updated_at=?"
                    " WHERE capture=? AND stage=? AND version=?",
                    ("failed" if final else "pending", retry_at, str(error)[:2000], now,
                     w["capture"], w["stage"], w["version"]))
                self._emit("pipeline.failed" if final else "pipeline.retry", stage=w["stage"],
                           capture=w["capture"][:12], error=str(error)[:200])
                self._cond.notify_all()
                return {"ok": True, "state": "failed" if final else "pending"}
            if st is not None and st["version"] != w["version"]:
                raise PipelineError("stage definition changed since this item was claimed; "
                                    "claim again for the new version")
            errs = validate(output, (st or {}).get("schema"))
            if errs:
                # Keep the lease: the worker can correct and resubmit.
                raise PipelineError("output does not match the stage schema: " + "; ".join(errs[:10]))
            if disposition is None and st and st.get("dispositionFrom") and isinstance(output, dict):
                d = output.get(st["dispositionFrom"])
                disposition = d if isinstance(d, str) else None
            seq = int((self._db.execute("SELECT v FROM meta WHERE k='done_seq'").fetchone() or {"v": 0})["v"]) + 1
            self._db.execute("INSERT OR REPLACE INTO meta(k, v) VALUES ('done_seq', ?)", (str(seq),))
            self._db.execute(
                "UPDATE work SET state='done', token=NULL, lease_until=NULL, output=?, disposition=?,"
                " error=NULL, updated_at=?, done_seq=? WHERE capture=? AND stage=? AND version=?",
                (json.dumps(output), disposition, now, seq, w["capture"], w["stage"], w["version"]))
            self._cond.notify_all()  # downstream stages may now have work
        cap = self._db.execute("SELECT url FROM captures WHERE id=?", (w["capture"],)).fetchone()
        self._emit("pipeline.done", stage=w["stage"], capture=w["capture"][:12],
                   disposition=disposition, url=cap["url"] if cap else None)
        return {"ok": True, "state": "done", "seq": seq}

    # ------------------------------------------------------------------ replay
    def replay(self, stage: str, site: str | None = None, since: str | None = None,
               until: str | None = None, disposition: str | None = None,
               states: list[str] | None = None, captures: list[str] | None = None,
               all_versions: bool = False) -> dict:
        st = self.stage(stage)
        q = ("DELETE FROM work WHERE stage=?" + ("" if all_versions else " AND version=?") +
             " AND capture IN (SELECT id FROM captures WHERE 1=1")
        args: list = [stage] + ([] if all_versions else [st["version"]])
        if site:
            q += " AND site=?"; args.append(site)
        if since:
            q += " AND captured_at>=?"; args.append(since)
        if until:
            q += " AND captured_at<?"; args.append(until)
        if captures:
            q += " AND (" + " OR ".join("id LIKE ?" for _ in captures) + ")"
            args += [c + "%" for c in captures]
        q += ")"
        if disposition:
            q += " AND disposition=?"; args.append(disposition)
        states = states or ["done", "failed"]
        q += " AND state IN (" + ",".join("?" for _ in states) + ")"
        args += states
        with self._cond:
            # Collect the affected captures first, so downstream results built on the
            # old answers can be reset too.
            affected = [r["capture"] for r in self._db.execute(
                q.replace("DELETE FROM work", "SELECT capture FROM work", 1), args)]
            n = self._db.execute(q, args).rowcount
            cascaded = self._reset_downstream(stage, affected)
            self._cond.notify_all()
        self._emit("pipeline.replay", stage=stage, n=n, site=site, since=since,
                   disposition=disposition, states=",".join(states), downstream=cascaded or None)
        return {"ok": True, "reset": n, "downstream": cascaded}

    def _reset_downstream(self, stage: str, captures: list[str]) -> int:
        if not captures:
            return 0
        total = 0
        for st in self.stages():
            if st.get("after") != stage:
                continue
            for i in range(0, len(captures), 500):
                chunk = captures[i:i + 500]
                total += self._db.execute(
                    "DELETE FROM work WHERE stage=? AND capture IN (" + ",".join("?" * len(chunk)) + ")",
                    [st["name"], *chunk]).rowcount
            total += self._reset_downstream(st["name"], captures)
        return total

    # ----------------------------------------------------------------- reading
    def outputs(self, stage: str, since: int = 0, n: int = 100,
                disposition: str | None = None) -> dict:
        st = self.stage(stage)
        q = ("SELECT w.*, c.url, c.site, c.title, c.file, c.captured_at FROM work w"
             " JOIN captures c ON c.id = w.capture"
             " WHERE w.stage=? AND w.version=? AND w.state='done' AND w.done_seq>?")
        args: list = [stage, st["version"], int(since)]
        if disposition:
            q += " AND w.disposition=?"; args.append(disposition)
        q += " ORDER BY w.done_seq LIMIT ?"
        args.append(max(1, min(int(n), 1000)))
        rows = self._db.execute(q, args).fetchall()
        items = [{"seq": r["done_seq"], "capture": r["capture"], "url": r["url"], "site": r["site"],
                  "title": r["title"], "file": r["file"], "capturedAt": r["captured_at"],
                  "disposition": r["disposition"], "output": json.loads(r["output"]) if r["output"] else None}
                 for r in rows]
        return {"stage": stage, "version": st["version"], "items": items,
                "cursor": items[-1]["seq"] if items else int(since)}

    def failures(self, stage: str, n: int = 50) -> list[dict]:
        st = self.stage(stage)
        rows = self._db.execute(
            "SELECT w.capture, w.error, w.attempts, c.url FROM work w JOIN captures c ON c.id=w.capture"
            " WHERE w.stage=? AND w.version=? AND w.state='failed' ORDER BY w.updated_at DESC LIMIT ?",
            (stage, st["version"], int(n))).fetchall()
        return [dict(r) for r in rows]

    def status(self) -> dict:
        self.sync()
        with self._cond:
            stages = {s["name"]: s for s in self.stages()}
            now = time.time()
            out = []
            for st in stages.values():
                eligible = self._eligible(st, stages)
                ids = {c["id"] for c in eligible}
                counts = {"done": 0, "failed": 0, "leased": 0}
                disp: dict[str, int] = {}
                for r in self._db.execute("SELECT capture, state, lease_until, disposition FROM work"
                                          " WHERE stage=? AND version=?", (st["name"], st["version"])):
                    if r["capture"] not in ids:
                        continue
                    if r["state"] == "done":
                        counts["done"] += 1
                        if r["disposition"]:
                            disp[r["disposition"]] = disp.get(r["disposition"], 0) + 1
                    elif r["state"] == "failed":
                        counts["failed"] += 1
                    elif r["state"] == "leased" and (r["lease_until"] or 0) > now:
                        counts["leased"] += 1
                counts["pending"] = len(ids) - counts["done"] - counts["failed"] - counts["leased"]
                out.append({"name": st["name"], "version": st["version"], "after": st.get("after"),
                            "input": st.get("input", "text"),
                            "site": st.get("site"), "urlRegex": st.get("urlRegex"),
                            "eligible": len(ids), **counts, "dispositions": disp})
            total = self._db.execute("SELECT COUNT(*) n FROM captures").fetchone()["n"]
        return {"captures": total, "stages": out, "stagesFile": str(self.stages_path)}
