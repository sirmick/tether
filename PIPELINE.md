# The pipeline — replayable processing of feed captures

You browse; matching pages land in the feed. The pipeline turns that stream into
structured results, stage by stage, and lets you re-run any part of it.

**Control is inverted.** The daemon runs no models and holds no API keys. It keeps a
ledger of what needs doing; workers pull items, do the work, and push results:

- an LLM over MCP (`pipeline_claim` → work → `pipeline_submit`) — e.g. a Claude Code
  session told "work the tether queue until it's empty";
- `puppet work --claude [--model haiku]` — a loop around `claude -p` on your login;
- `puppet work --exec CMD` — any program: item JSON on stdin, result JSON on stdout;
- anything else that speaks `POST /pipeline/claim` and `POST /pipeline/submit`.

So cost, model and pace belong to whoever is calling, and a deterministic parser and an
LLM are interchangeable workers for the same stage.

## Concepts

| | |
|---|---|
| **capture** | one feed page, immutable, identified by the sha256 of its HTML. Ingested from the feed's `index.jsonl` (an existing feed is backfilled on first start). Never moved or rewritten. |
| **stage** | a declared unit of work: which captures it applies to, what input workers get, instructions, and a JSON Schema for the output. |
| **version** | a hash of the stage's definition (plus its upstream stage's version), unless you pin `version`. Edit a prompt or schema and every capture is pending again at the new version, as is every stage after it. Old results stay in the ledger. |
| **work row** | `(capture, stage, version) → pending · leased · done · failed`, with the output, a **disposition** (the "mark": `listing`, `irrelevant`, …), attempts and errors. |
| **lease** | claiming gives a token and a deadline (`leaseSec`, default 300). A lapsed lease returns the item to the queue. After `maxAttempts` (default 3) it is failed until replayed. |
| **retry** | a worker submitting `error` puts the item back after `retryDelaySec × attempts` (default 30s). |
| **schema** | output is validated (type, enum, required, properties, items, additionalProperties). A mismatch is rejected *without* consuming the lease, so a model can correct itself. |
| **replay** | reset rows by stage + filters (site, since/until, disposition, states, capture ids). Stages downstream of the reset captures are reset too. |
| **outputs** | done rows in completion order with a cursor (`since`), for whatever consumes them — a grove sink, a CSV, a database. The pipeline knows nothing about consumers. |

## Defining stages

`pipeline.json` (beside the feed rules by default; `"pipeline": {"stages", "db"}` in
`~/.puppet/config.json` to move it), or `pipeline_stages_set` over MCP, or
`puppet pipeline stages FILE`:

```json
{"stages": [
  {"name": "classify", "site": ["fb-marketplace"], "input": "text", "maxChars": 8000,
   "instructions": "Is this page a single vehicle listing, search results, or other?",
   "schema": {"type": "object", "required": ["kind"],
              "properties": {"kind": {"enum": ["listing", "search", "other"]}}},
   "dispositionFrom": "kind"},

  {"name": "vehicle", "after": "classify", "afterDisposition": ["listing"],
   "instructions": "Extract the vehicle facts stated. null for anything not stated.",
   "schema": {"type": "object", "required": ["year", "make", "model", "price_usd"],
              "properties": {"year": {"type": ["integer", "null"]}, "...": {}}}}
]}
```

| field | meaning |
|---|---|
| `site`, `urlRegex` | which captures (feed site names; regex on the URL) |
| `after`, `afterDisposition` | only captures the named earlier stage finished (optionally with one of these dispositions); its output arrives as `upstream` |
| `input` | `text` (HTML → readable text, default), `html`, or `none` (metadata only — read it yourself with `feed_read`) |
| `maxChars` | content truncation (default 30000) |
| `instructions`, `schema` | handed to the worker with every item |
| `dispositionFrom` | take the disposition from this field of the output |
| `leaseSec`, `maxAttempts`, `retryDelaySec`, `version` | as above |

## Day to day

```bash
puppet pipeline                          # counts per stage, dispositions
puppet work --claude --model haiku       # process continuously as captures arrive
puppet pipeline outputs vehicle          # results (pass --since <cursor> for new ones)
puppet pipeline replay classify --site fb-marketplace --since 2026-11-01
puppet pipeline replay vehicle --failed  # retry only the failures
puppet pipeline failures vehicle
```

The status page has a Pipeline panel (counts, replay, retry failed) and a `pipeline`
filter on the log.

## Item shape (what a worker receives)

```json
{"token": "…", "leaseUntil": 1796000000.0, "stage": "vehicle", "version": "fa30bd03ec",
 "instructions": "…", "schema": {…},
 "capture": {"id": "<sha256>", "file": "fb-marketplace/….html.gz", "site": "fb-marketplace",
             "url": "https://…", "title": "…", "capturedAt": "…"},
 "upstream": {"stage": "classify", "disposition": "listing", "output": {"kind": "listing"}},
 "content": "readable page text…", "contentChars": 5120}
```

Submit `{"token", "output", "disposition"?}` or `{"token", "error"}`.
