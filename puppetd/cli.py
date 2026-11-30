"""The ``puppet`` CLI.

``puppet js`` is the only real verb; everything else is sugar over it or a
control/observe command. See PUPPET.md for the locked semantics.
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

from . import client, config

# Results larger than this are written to a file instead of stdout.
FILE_THRESHOLD = 50_000

HELP = """puppet — drive a logged-in browser tab from the CLI, and feed raw pages to disk

  puppet daemon [--host H] [--port P] [--notify]
                                        start the daemon (run this first); --notify
                                        fires a desktop notification per feed capture
  puppet init                           create config + secret without serving
  puppet status                         is a tab connected? what URL?
  puppet pin [tabid|--release]          claim one tab for this session (see status
                                        -> tab_detail for ids). Recommended before a
                                        long run when several tabs are open.
  puppet install                        print the userscript install URL (the status
                                        page is the same URL at / instead)
  puppet userscript [--daemon URL]      print the .user.js to install in Firefox
  puppet pause | resume                 the kill switch: nothing driven, captured or logged
  puppet purge [--apply]                forget pages recorded outside the current scope

  puppet js '<code>'                    eval JS in the active tab, return JSON
  puppet click <selector>               click first match
  puppet fill <selector> <value>        set an input's value
  puppet goto <url>                     navigate the tab
  puppet wait <selector> [ms]           wait until selector appears

  puppet history last                   last capture (HTML written to a file)
  puppet history list                   recent captures
  puppet history get <id>               one capture by id

  puppet feed [N]                       last N feed captures (default 20)
  puppet log [N] [-f] [--kind a,b]      the event log: clients, commands, captures,
                                        feed, pins, auth failures. -f follows it.

  puppet pipeline [status]              stages and counts (pending/leased/done/failed)
  puppet pipeline stages [FILE]         show stage definitions, or load them from FILE
  puppet pipeline replay STAGE [--site S] [--since ISO] [--disposition D] [--failed]
  puppet pipeline outputs STAGE [--since SEQ] [N]
  puppet pipeline failures STAGE
  puppet work [--stage S] (--exec CMD | --claude [--model M]) [--once] [--limit N]
                                        run a worker: claim items, process, submit

  --timeout S   override the js wait (default 30s)
"""


def out(obj):
    print(json.dumps(obj, indent=2, ensure_ascii=False))


def _opt(rest, name, default=None):
    """Pop ``--name value`` out of a list of args, returning (value, remaining)."""
    if name in rest:
        i = rest.index(name)
        val = rest[i + 1] if i + 1 < len(rest) else None
        return val, rest[:i] + rest[i + 2:]
    return default, rest


# --------------------------------------------------------------------- js core
def _run_js(code: str, timeout: float, *, nowait_hint: str | None = None):
    res = client.js(code, timeout=timeout)
    if res is None:
        out({"ok": False, "error": "empty response"})
        sys.exit(1)
    if not res.get("ok"):
        # A navigation destroys the page mid-eval, so its result never returns.
        if nowait_hint and "timeout" in str(res.get("error", "")):
            print(nowait_hint)
            return
        out(res)
        sys.exit(1)
    _emit_value(res.get("value"))


def _emit_value(val):
    if isinstance(val, str):
        text, looks_html = val, val.lstrip()[:1] == "<"
    else:
        text, looks_html = json.dumps(val, indent=2, ensure_ascii=False), False
    if len(text) > FILE_THRESHOLD:
        out_dir = config.root() / "out"
        out_dir.mkdir(parents=True, exist_ok=True)
        ext = "html" if looks_html else ("txt" if isinstance(val, str) else "json")
        path = out_dir / f"js-{time.strftime('%Y%m%d-%H%M%S')}-{time.time_ns() % 1000:03d}.{ext}"
        path.write_text(text, encoding="utf-8")
        print(f"{path}  ({len(text)} bytes)")
        print(text[:500] + ("\n…" if len(text) > 500 else ""))
    else:
        print(text)


def _q(s: str) -> str:
    """JSON-encode a string for safe embedding into JS source."""
    return json.dumps(s)


# ------------------------------------------------------------------- commands
def _install_url(cfg) -> str:
    from . import userscript

    adv = cfg.get("advertise") or cfg["host"]
    if adv in ("0.0.0.0", "", "::"):
        adv = "127.0.0.1"
    return userscript.install_url(f"http://{adv}:{cfg['port']}", cfg["secret"])


def cmd_daemon(rest):
    from . import daemon
    from .store import Store

    cfg = config.ensure()
    host, rest = _opt(rest, "--host", cfg["host"])
    port, rest = _opt(rest, "--port", cfg["port"])
    notify = "--notify" in rest
    cfg["host"], cfg["port"] = host, int(port)
    config.save(cfg)

    store = Store(config.root())
    feed = daemon.make_feed(cfg, desktop_notify=notify or None)
    print(f"puppet daemon on http://{host}:{cfg['port']}  (home: {config.root()})")
    globs = config.control_globs(cfg)
    print(f"  control on: {', '.join(globs) or '(nothing — add sites to \"match\" in the config)'}")
    if config.everywhere(globs):
        print("  WARNING:    control is enabled on EVERY site; list only the sites you mean in \"match\"")
    if config.paused():
        print("  PAUSED:     nothing is driven or captured until `puppet resume`")
    print(f"  feed:       {feed.root}  (rules: {feed.rules_path}, "
          f"{len(feed.rules().get('sites') or [])} sites)")
    print(f"  page:       {_install_url(cfg).replace('/tether.user.js?', '/?')}")
    print(f"  install:    {_install_url(cfg)}")
    mcp = _install_url(cfg).split("/tether.user.js")[0] + "/mcp"
    print(f"  mcp:        claude mcp add --transport http tether {mcp} "
          f"--header \"X-Puppet-Secret: {cfg['secret']}\"")
    try:
        daemon.serve(host, cfg["port"], store, cfg["secret"], feed)
    except KeyboardInterrupt:
        print("\nbye")


def cmd_init():
    cfg = config.ensure()
    print(f"initialized {config.config_path()}")
    print(f"  host:   {cfg['host']}")
    print(f"  port:   {cfg['port']}")
    print(f"  secret: {cfg['secret']}")


def cmd_userscript(rest):
    from . import daemon, userscript

    cfg = config.require()
    adv = cfg.get("advertise") or cfg["host"]
    daemon_url, rest = _opt(rest, "--daemon", f"http://{adv}:{cfg['port']}")
    match, rest = _opt(rest, "--match", cfg.get("match", []))
    if match != cfg.get("match"):
        cfg["match"] = match
        config.save(cfg)
    print(userscript.build(daemon_url, cfg["secret"], match,
                           daemon.make_feed(cfg).scopes()))


def cmd_js(rest):
    timeout, rest = _opt(rest, "--timeout", "30")
    if not rest:
        print("usage: puppet js '<code>'", file=sys.stderr)
        sys.exit(2)
    _run_js(rest[0], float(timeout))


def cmd_click(rest):
    sel = rest[0]
    code = (
        f"var el=document.querySelector({_q(sel)});"
        f"if(!el)throw new Error('no element: '+{_q(sel)});"
        "el.scrollIntoView();el.click();return true;"
    )
    _run_js(code, 10)


def cmd_fill(rest):
    sel, val = rest[0], rest[1]
    code = (
        f"var el=document.querySelector({_q(sel)});"
        f"if(!el)throw new Error('no element: '+{_q(sel)});"
        f"el.focus();el.value={_q(val)};"
        "el.dispatchEvent(new Event('input',{bubbles:true}));"
        "el.dispatchEvent(new Event('change',{bubbles:true}));return true;"
    )
    _run_js(code, 10)


def cmd_goto(rest):
    timeout, rest = _opt(rest, "--timeout", "30")
    res = client.navigate(rest[0], float(timeout))
    out(res)
    if not res.get("ok"):
        sys.exit(1)


def cmd_wait(rest):
    sel = rest[0]
    ms = rest[1] if len(rest) > 1 else "15000"
    code = f"return !!(await waitFor({_q(sel)}, {int(ms)}));"
    _run_js(code, int(ms) / 1000 + 5)


def cmd_history(rest):
    sub = rest[0] if rest else "last"
    if sub == "last":
        e = client.history_last()
        if not e:
            print("no captures yet")
            return
        out(e)
    elif sub == "list":
        for e in client.history_list():
            print(f"{e['id']:>4}  {e.get('ts','')}  {e.get('url','')}")
    elif sub == "get":
        out(client.history_get(int(rest[1])))
    else:
        print(f"unknown: history {sub}", file=sys.stderr)
        sys.exit(2)


def cmd_feed(rest):
    n = int(rest[0]) if rest else 20
    for e in client.feed_recent(n):
        print(f"{e.get('capturedAt', '')[:19]}  {e.get('site', ''):<16} "
              f"{e.get('bytes', 0)/1000:>6.0f} KB  {e.get('url', '')}")


def _fmt_event(e) -> str:
    t = time.strftime("%H:%M:%S", time.localtime(e["ts"]))
    rest = {k: v for k, v in e.items() if k not in ("id", "ts", "kind")}
    body = "  ".join(f"{k}={v}" for k, v in rest.items())
    return f"{t}  {e['kind']:<16} {body}"


def cmd_log(rest):
    follow = "-f" in rest
    kinds, rest = _opt([r for r in rest if r != "-f"], "--kind", "")
    n = int(rest[0]) if rest else 50
    r = client.events(0, n, kinds)
    for e in r["events"]:
        print(_fmt_event(e), flush=True)
    cursor = r["last"]
    while follow:
        time.sleep(1)
        r = client.events(cursor, 500, kinds)
        for e in r["events"]:
            print(_fmt_event(e), flush=True)
        cursor = max(cursor, r["last"]) if r["last"] >= cursor else r["last"]


def cmd_pipeline(rest):
    sub = rest[0] if rest else "status"
    rest = rest[1:]
    if sub == "status":
        st = client._req("GET", "/pipeline")
        print(f"{st['captures']} captures · stages from {st['stagesFile']}")
        for s in st["stages"]:
            after = f" after {s['after']}" if s.get("after") else ""
            disp = "  " + ", ".join(f"{k}:{v}" for k, v in s["dispositions"].items()) if s["dispositions"] else ""
            print(f"  {s['name']:<16} v{s['version']:<11} eligible {s['eligible']:>5}  pending {s['pending']:>5}"
                  f"  leased {s['leased']:>3}  done {s['done']:>5}  failed {s['failed']:>4}{after}{disp}")
    elif sub == "stages":
        if rest:
            doc = json.loads(Path(rest[0]).read_text())
            out(client._req("POST", "/pipeline/stages", doc))
        else:
            out(client._req("GET", "/pipeline/stages"))
    elif sub == "replay":
        stage, rest = rest[0], rest[1:]
        body = {"stage": stage}
        for k in ("site", "since", "until", "disposition"):
            v, rest = _opt(rest, f"--{k}")
            if v:
                body[k] = v
        if "--failed" in rest:
            body["states"] = ["failed"]
        out(client._req("POST", "/pipeline/replay", body))
    elif sub == "outputs":
        stage, rest = rest[0], rest[1:]
        since, rest = _opt(rest, "--since", "0")
        n = rest[0] if rest else "50"
        out(client._req("GET", f"/pipeline/outputs?stage={stage}&since={since}&n={n}"))
    elif sub == "failures":
        out(client._req("GET", f"/pipeline/failures?stage={rest[0]}"))
    else:
        print(f"unknown: pipeline {sub}", file=sys.stderr)
        sys.exit(2)


def cmd_work(rest):
    from . import worker

    stage, rest = _opt(rest, "--stage")
    exec_cmd, rest = _opt(rest, "--exec")
    model, rest = _opt(rest, "--model")
    limit, rest = _opt(rest, "--limit", "0")
    tmo, rest = _opt(rest, "--item-timeout", "300")
    n = worker.run(stage=stage, exec_cmd=exec_cmd, claude="--claude" in rest, model=model,
                   once="--once" in rest, limit=int(limit), timeout=float(tmo))
    print(f"{n} items processed", file=sys.stderr)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(HELP)
        return
    cmd, rest = argv[0], argv[1:]
    try:
        if cmd == "daemon":
            cmd_daemon(rest)
        elif cmd == "init":
            cmd_init()
        elif cmd == "install":
            print(_install_url(config.require()))
        elif cmd in ("pause", "resume"):
            out(client._req("POST", "/pause", {"on": cmd == "pause"}))
        elif cmd == "purge":
            out(client._req("POST", "/purge", {"apply": "--apply" in rest}))
        elif cmd == "feed":
            cmd_feed(rest)
        elif cmd == "pipeline":
            cmd_pipeline(rest)
        elif cmd == "work":
            try:
                cmd_work(rest)
            except KeyboardInterrupt:
                pass
        elif cmd == "log":
            try:
                cmd_log(rest)
            except KeyboardInterrupt:
                pass
        elif cmd == "userscript":
            cmd_userscript(rest)
        elif cmd == "status":
            out(client.status())
        elif cmd == "pin":
            # `puppet pin`            -> pin whichever tab is active now
            # `puppet pin <tabid>`    -> pin that tab
            # `puppet pin --release`  -> clear
            if rest and rest[0] in ("--release", "-r", "none"):
                out(client.pin(None))
            else:
                tid = rest[0] if rest else (client.status() or {}).get("active_tab")
                out(client.pin(tid))
        elif cmd == "js":
            cmd_js(rest)
        elif cmd == "click":
            cmd_click(rest)
        elif cmd == "fill":
            cmd_fill(rest)
        elif cmd == "goto":
            cmd_goto(rest)
        elif cmd == "wait":
            cmd_wait(rest)
        elif cmd == "history":
            cmd_history(rest)
        else:
            print(f"unknown command: {cmd}\n", file=sys.stderr)
            print(HELP)
            sys.exit(2)
    except client.HTTPError as e:
        print(f"error: {e}", file=sys.stderr)
        sys.exit(1)
    except client.DaemonDown as e:
        print(str(e), file=sys.stderr)
        sys.exit(1)
    except (RuntimeError, IndexError) as e:
        print(f"error: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
