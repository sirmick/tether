"""`puppet work`: a reference pipeline worker — the daemon's pull model made concrete.

It claims items over HTTP, hands each to a command, and submits what comes back. Two
modes:

  --exec CMD     run CMD (shell) per item: the item JSON on stdin, a JSON result on
                 stdout — either the output itself, or {"output", "disposition"} /
                 {"error"}. Env: TETHER_STAGE, TETHER_URL, TETHER_FILE.
  --claude       ask Claude Code (`claude -p`, your login, no API key) to do the item's
                 instructions and return JSON matching its schema. A schema rejection is
                 fed back once for a corrected answer.

Nothing here is special to the daemon: any program that speaks the same three calls
(claim, submit, and optionally replay) is a worker, LLM-backed or not.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time

from . import client

CLAUDE_ASK = "Do the task described in the input. Reply with only the JSON object it asks for."


def _prompt(item: dict, feedback: str | None = None) -> str:
    cap = item["capture"]
    parts = [f"You are a worker in a data pipeline (stage '{item['stage']}').",
             f"Task:\n{item.get('instructions') or '(no instructions)'}"]
    if item.get("schema"):
        parts.append("Reply with ONLY a JSON object matching this JSON Schema, no prose:\n"
                     + json.dumps(item["schema"], indent=1))
    else:
        parts.append("Reply with ONLY a JSON object, no prose.")
    parts.append('If the page cannot be processed, reply {"__error": "<why>"}.')
    parts.append(f"Page: {cap.get('url')}\nTitle: {cap.get('title')}\nCaptured: {cap.get('capturedAt')}")
    if item.get("upstream"):
        up = item["upstream"]
        parts.append(f"Earlier stage '{up['stage']}' marked it '{up.get('disposition')}' with:\n"
                     + json.dumps(up.get("output"), indent=1))
    if "content" in item:
        parts.append("Page content:\n<<<\n" + item["content"] + "\n>>>")
    if feedback:
        parts.append(f"Your previous answer was rejected: {feedback}\nReturn a corrected JSON object.")
    return "\n\n".join(parts)


def _json_from(text: str):
    text = text.strip()
    m = re.search(r"```(?:json)?\s*(.+?)```", text, re.S)
    if m:
        text = m.group(1)
    i, j = text.find("{"), text.rfind("}")
    if i < 0 or j < i:
        raise ValueError(f"no JSON object in reply: {text[:200]}")
    return json.loads(text[i:j + 1])


def _run_claude(item, model, timeout, feedback=None):
    cmd = ["claude", "-p", CLAUDE_ASK, "--output-format", "json"]
    if model:
        cmd += ["--model", model]
    p = subprocess.run(cmd, input=_prompt(item, feedback), capture_output=True, text=True,
                       timeout=timeout)
    if p.returncode != 0:
        raise RuntimeError(f"claude exited {p.returncode}: {(p.stderr or p.stdout)[-300:]}")
    outer = json.loads(p.stdout)
    if outer.get("is_error"):
        raise RuntimeError(f"claude error: {outer.get('result')}")
    res = _json_from(outer.get("result") or "")
    if isinstance(res, dict) and "__error" in res:
        return {"error": str(res["__error"])}
    return {"output": res}


def _run_exec(item, cmd, timeout):
    env = dict(os.environ, TETHER_STAGE=item["stage"], TETHER_URL=item["capture"].get("url") or "",
               TETHER_FILE=item["capture"].get("file") or "")
    p = subprocess.run(cmd, shell=True, input=json.dumps(item), capture_output=True, text=True,
                       timeout=timeout, env=env)
    if p.returncode != 0:
        return {"error": f"exit {p.returncode}: {(p.stderr or p.stdout).strip()[-500:]}"}
    res = _json_from(p.stdout)
    if isinstance(res, dict) and ({"output", "disposition", "error"} & set(res)):
        return {k: res.get(k) for k in ("output", "disposition", "error") if k in res}
    return {"output": res}


def _submit(token, res):
    return client._req("POST", "/pipeline/submit", {"token": token, **res})


def run(stage=None, exec_cmd=None, claude=False, model=None, once=False, limit=0,
        timeout=300, worker=None):
    if not exec_cmd and not claude:
        raise RuntimeError("give --exec CMD or --claude")
    worker = worker or ("claude" if claude else "exec") + f"@{os.uname().nodename}:{os.getpid()}"
    done = 0
    while True:
        r = client._req("POST", "/pipeline/claim",
                        {"stage": stage, "n": 1, "wait": 0 if once else 25, "worker": worker},
                        timeout=40)
        items = (r or {}).get("items") or []
        if not items:
            if once:
                break
            continue
        for item in items:
            t0 = time.time()
            label = f"{item['stage']} {item['capture'].get('url')}"
            try:
                res = _run_claude(item, model, timeout) if claude else _run_exec(item, exec_cmd, timeout)
                try:
                    ack = _submit(item["token"], res)
                except client.HTTPError as e:
                    if not claude or "schema" not in str(e):
                        raise
                    res = _run_claude(item, model, timeout, feedback=str(e))
                    ack = _submit(item["token"], res)
                print(f"{ack.get('state', '?'):<8} {time.time() - t0:5.1f}s  {label}"
                      + (f"  [{res.get('error')}]" if res.get("error") else ""), flush=True)
            except Exception as e:  # report, don't die: the next item may be fine
                try:
                    _submit(item["token"], {"error": f"{type(e).__name__}: {e}"[:1000]})
                except Exception:
                    pass
                print(f"error    {time.time() - t0:5.1f}s  {label}  [{e}]", file=sys.stderr, flush=True)
            done += 1
            if limit and done >= limit:
                return done
    return done
