"""Config + on-disk home for puppet.

Everything lives under ``$PUPPET_HOME`` (default ``~/.puppet``) because puppet is a
general-purpose tool, not tied to any one project:

    ~/.puppet/
      config.json        # {host, port, secret, match, advertise?, feed?}
      history/
        index.json       # capture timeline
        cap-NNNN.html    # captured page HTML
      out/               # large `puppet js` results written to file
      feed/              # the raw page feed (see feed.py); relocatable via config
      feed.json          # feed rules; relocatable via config

One secret authenticates everything: the CLI, the control channel and the feed.
"""

from __future__ import annotations

import fnmatch
import hmac
import json
import os
import secrets
from pathlib import Path

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8787


def root() -> Path:
    return Path(os.environ.get("PUPPET_HOME", str(Path.home() / ".puppet")))


def config_path() -> Path:
    return root() / "config.json"


def load() -> dict:
    """Read config from disk, or return {} if it doesn't exist yet."""
    p = config_path()
    if p.exists():
        return json.loads(p.read_text())
    return {}


def save(cfg: dict) -> None:
    root().mkdir(parents=True, exist_ok=True)
    config_path().write_text(json.dumps(cfg, indent=2) + "\n")


def ensure() -> dict:
    """Load config, generating a secret + defaults on first use."""
    cfg = load()
    cfg.setdefault("host", DEFAULT_HOST)
    cfg.setdefault("port", DEFAULT_PORT)
    if not cfg.get("secret"):
        cfg["secret"] = secrets.token_hex(16)
    save(cfg)
    return cfg


def require() -> dict:
    """Load config for a client call, erroring if the daemon was never initialized."""
    cfg = load()
    if not cfg.get("secret"):
        raise RuntimeError(
            "puppet not initialized — run `puppet init` (or `puppet daemon`) first."
        )
    return cfg


def feed_paths(cfg: dict) -> tuple[Path, Path]:
    """Where the feed stores captures and reads its rules.

    Both default under the puppet home; a project can point them into its own
    tree (``"feed": {"dir": ".../_cache/captures", "rules": ".../capture_config.json"}``)
    so its offline parser reads captures where it always has.
    """
    f = cfg.get("feed") or {}
    d = Path(os.path.expanduser(f.get("dir") or str(root() / "feed")))
    r = Path(os.path.expanduser(f.get("rules") or str(root() / "feed.json")))
    return d, r


def pipeline_paths(cfg: dict) -> tuple[Path, Path]:
    """Stage definitions and the work ledger. Default beside the feed they process
    (stages next to the feed rules, the ledger next to the feed dir), so pointing a
    feed into a project carries its pipeline along."""
    p = cfg.get("pipeline") or {}
    feed_dir, rules = feed_paths(cfg)
    stages = Path(os.path.expanduser(p.get("stages") or str(rules.parent / "pipeline.json")))
    db = Path(os.path.expanduser(p.get("db") or str(feed_dir.parent / "pipeline.db")))
    return stages, db


def control_globs(cfg: dict) -> list[str]:
    """Sites the control channel may drive. Empty by default: nothing is driven, and the
    script injects nowhere, until a site is opted in. (It used to default to *://*/* —
    every page in the browser — which is how a stale install ended up reporting every tab.)"""
    m = cfg.get("match", [])
    return [m] if isinstance(m, str) else list(m or [])


def everywhere(globs: list[str]) -> bool:
    return any(g in ("*://*/*", "<all_urls>", "*") for g in globs)


# ── the kill switch ──────────────────────────────────────────────────────────────────────────
def pause_path() -> Path:
    return root() / "PAUSED"


def paused() -> bool:
    """Daemon-wide pause: while set, no tab is driven and nothing is captured or logged."""
    return pause_path().exists()


def set_paused(on: bool) -> None:
    if on:
        root().mkdir(parents=True, exist_ok=True)
        pause_path().write_text("paused\n")
    else:
        pause_path().unlink(missing_ok=True)


def control_scoped(cfg: dict, url: str | None) -> bool:
    """Whether the control channel (remote JS eval) is enabled on this URL.

    Only the ``match`` globs get it. Feed-only sites still run the script, but just
    to ship pages — they are never driven.
    """
    return bool(url) and any(fnmatch.fnmatch(url, g) for g in control_globs(cfg))


def secret_ok(cfg: dict, got: str | None) -> bool:
    want = cfg.get("secret") or ""
    return bool(want) and got is not None and hmac.compare_digest(got.encode(), want.encode())
