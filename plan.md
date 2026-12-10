# Night Watch — Implementation Plan

RUET CSE Fest 2K27 · Byte City Bank · Mission 01
Service: `POST /decide` · `GET /health` · 48-hour grader window.

## Scoring map (100 marks)

| Dimension | Marks | Owned by |
|---|---|---|
| Facts & features | 18 | `app/facts.py`, `app/features.py` |
| Rule engine | 14 | `app/rules/*` |
| Concurrency | 12 | `app/session.py` worker design |
| Out-of-order | 12 | `app/session.py` buffer + gap timer |
| Consequences / Taka | 12 | `app/pipeline.py`, `app/money.py` |
| Ledger | 10 | `app/money.py` |
| Idempotency | 9 | `app/session.py` `responses` + payload hash |
| Validation | 7 | `app/main.py`, `app/errors.py` |
| Isolation | 6 | `app/session.py` per-session worker |

Plus **Taka saved** = fraud Taka held/declined − 1.5 × legit Taka held/declined.
Declining everything scores 0, so the rule engine must fire *precisely*.

## Architecture

```
POST /decide
  │
  ├─ parse JSON ─────────────────► 400 MALFORMED_JSON
  ├─ validate envelope + fields ─► 400 MISSING_FIELD / INVALID_FIELD / UNKNOWN_TYPE
  ├─ session lookup ─────────────► 400 UNKNOWN_SESSION
  ├─ duplicate? ── hash match ───► replay stored bytes verbatim
  │             └─ hash differs ─► 409 PAYLOAD_MISMATCH
  ├─ seq < next_seq? ────────────► 409 STALE_SEQ
  │
  └─ enqueue (event, future) into session.inbox
        │
        ▼
  PER-SESSION WORKER COROUTINE  (one per session_id — single writer, no locks)
        │
        ├─ buffer[seq] = event; drain() while buffer[next_seq] exists
        ├─ gap timer: next_seq unfilled for gap_timeout_ms (1500ms)
        │              → expire slot, next_seq++
        │
        └─ process(event)  ← strictly serial, in seq order
              ├─ money event?  pipeline §10.2 steps 1-7
              │     1 money-in → credit, APPROVE, ["NONE"]
              │     2 frozen   → DECLINE, ["ACCOUNT_FROZEN"]
              │     3 funds    → DECLINE, ["INSUFFICIENT_FUNDS"]
              │     4 rule engine (facts + features + rules in priority order)
              │     5 hold capacity → APPROVE, ["HOLD_CAPACITY_EXCEEDED"]
              │     6 freeze → actions [{"type":"FREEZE",...}]
              │     7 apply money, balance_after, store response
              └─ non-money → ACK
```

**One worker per session** gives: a single writer per night → no data races, no
per-session lock, deterministic seq-order processing, automatic isolation.
The money race ("two concurrent debits against one balance") resolves because
the worker applies seq 5 fully before starting seq 6. A global lock would
serialize *across* nights and blow the 8s budget under 30 concurrent requests.

**A background drain, not request-driven:** if seq 3 is dropped, a request-driven
design stalls the night until some later request arrives. The worker's own timer
advances the night even with zero traffic.

## Keystones (things that quietly decide the score)

1. **An undefined keyword is a MISSING fact, not an error** (Rule Language
   §1.5, §1.6 item 5). Any fact string outside the keyword table resolves to
   MISSING. This makes a hallucinated keyword survivable and is why 422
   `COMPILATION_FAILED` must be nearly unreachable — a 422 fails the event
   *and* poisons every later event in that night.
2. **`next_seq` advances on 200, 422 and gap-expiry — but NOT on 400.**
   Problem Statement §8.4: an invalid event "does not take its seq's turn".
   Rule Language §1.8: a 422 "does take its seq's turn".
3. **`ts` is strictly increasing with `seq`**, so history-in-seq-order ==
   history-in-ts-order. This is exactly what the feature windows need, and it
   is why one worker is sufficient.
4. **Facts are emitted only for keywords the *live* ruleset reads** — no
   `event.*` echo, no disabled rules' facts, no unread features. Night 0's
   seq 6 emits exactly 4 keys: the 4 keywords R-2 reads.
5. **Duplicate responses replay the exact stored bytes**, never a
   re-serialised dict.

## The rules compiler (highest risk)

### Deterministic-first, LLM fallback, never 422

```
compile(ruleset):
  key = sha256(canonical_json(rules))
  if cached: return cached                          # ~0ms

  det = [deterministic_parse(r.text) for r in rules]

  if all(det, confident):  result = det             # ~0ms, exact
  else:                    result = merge(det, llm_compile(ruleset))   # 1.5-3.0s

  cache[key] = result
  return result
```

**Deterministic confidence** = every leaf resolved to a known keyword *and* the
entire condition text consumed (no unparsed residue).

**Arbitration on disagreement (per leaf):**
- deterministic resolved to a known keyword → **prefer deterministic**
- deterministic unresolved, LLM resolved to a known keyword → **take the LLM's**
- LLM emitted an unknown keyword → keep deterministic, or mark
  `__undefined__:<raw>` → reads as MISSING
- structural (`all`/`any`/`not`) disagreement → prefer deterministic unless it
  is unparsed

### The connective grammar (§1.7 is a closed vocabulary)

Operator phrases are a **fixed, closed set**:
`gte` = "X or more" / "at least X" · `lte` = "X or less" / "no more than X" ·
`gt` = "more than X" · `lt` = "less than X" ·
`neq` = "is not equal to" / "is something other than" ·
`not` = "it is not the case that …" · `is_missing` = "is missing or null" ·
`in`/`not_in` = "is one of" / "is none of" ·
`contains_any` = "contains any of these, ignoring case: …"

The spec **bans** "over/under/above/below/up to/within/between/around/about" and
"Unless". Numbers are always in digits.

**Connective precedence** (tightest first):
explicit marker (either/both) > list marker ("N things:", "all of these:",
"any one of these:") > bare `or` > bare `and`.

**"on top of both of those"** is a *suffix* connective: it binds the right clause
to the group built so far. Handle it at the clause-list level **before** the
general `and`-split, or the nested `any` gets flattened.

### Three parsing traps

1. Splitting on bare `" or "` breaks "50000 Taka or more" → mask operator
   phrases before splitting.
2. Operator regex `(\d+) or more` breaks on "60 minutes ago or less" (number,
   unit, comparator) → capture group + multi-word gap.
3. Generic `event.customer.id` matches before `f.mins_since_sim_swap` →
   **specificity-first ordering, longest-match tiebreak**.

### Lexicon: one entry per keyword

The 49 features collapse to a handful of templates differing only by
(event-type set, key, window, current-event-inclusion, count/sum/max/distinct,
filter). Encode shared fragments as reusable regex parts rather than 49
hand-written monoliths.

The five key phrasings are the danger zone — **"the same customer"**
(`customer.id`) vs "the same account" (`account_id`) vs "the same card"
(`card_id`) vs "the same device" (`device_id`) vs "the same payee account"
(`counterparty.account_id`). Carry the key as a separate slot in the template.

### LLM fallback

- Model **`gpt-5.4-mini-2026-03-17`**, `response_format={"type":"json_schema", ... "strict": true}`,
  `temperature=0`, hard **timeout 3.5–5s** (on timeout → degrade, never hang).
- Inject the **complete** keyword table verbatim as the allow-list.
- Schema: `condition` = `anyOf` of leaf / `all` / `any` / `not`, each with
  `additionalProperties:false`; `then` = `{decision, reason, freeze}` with enums;
  `stop` boolean.
- Prompt must state: *"A rule may mention something the keyword table does not
  define. That is NOT an error — emit it as written and it reads as MISSING.
  Never invent a keyword."*

### Validator (never throws)

1. `id` must match the input rule's id → else reject and retry once.
2. Tree depth ≤ 5 → else reject.
3. Every leaf has exactly `fact`, `op`, `value`; `op` ∈ the 9 legal operators.
4. **`fact` not in the allow-list → do NOT reject.** Rewrite to
   `__undefined__:<raw>` → reads as MISSING.
5. Value type per op, strict (booleans are NOT numbers).
6. **Legal window sets:** `failed_logins` N ∈ {20,30,45,60}; `out_count` N ∈
   {10,15,20,25,30}; `out_sum` N ∈ {15,30,60,90}. Out-of-set → the feature is
   **undefined** → `__undefined__:` marker (MISSING). Never reject.

### Degradation ladder — 422 is the last rung

```
1  cached compiled rules (content hash)               ~0ms  exact
2  deterministic parse, all leaves resolved           ~0ms  exact
3  deterministic parse, unresolved leaves = MISSING   ~0ms  safe
4  LLM compile + validate, merged w/ deterministic     1.5-3.0s
5  LLM compile + validate only                        1.5-3.0s
6  whole condition as ONE unresolved leaf             ~0ms  always FALSE = safe
7  422 COMPILATION_FAILED                              only if not a ruleset at all
```

Rung 6 is always available because the parser cannot fail. A FALSE leaf never
fires a rule — it cannot produce a wrong decision, whereas a 422 fails the event
*and* every later event.

### Cache

Key = **sha256 of the canonicalised ruleset** (`id`, `priority`, `enabled`,
`text`), **not** the `version` string — the version may be unchanged while the
text changes. Store per-session in memory.

## Facts & features engine

**Facts to emit** (§8.2): every feature and every built-in fact that an *enabled
rule of the live ruleset* reads, computed for this event, with null for a
missing value. Do NOT echo `event.*` fields, disabled rules' facts, or unread
features. Each value is graded separately.

Night 0's seq 6 confirms the exact shape — exactly the 4 keywords the live R-2
ruleset reads, nothing more:

```json
"facts": { "f.mins_since_sim_swap": 15, "counterparty.is_new": true,
           "f.out_count_10m": 0, "f.failed_logins_45m": 2 }
```

**Implementation:** compute the read-set from the *compiled* rules (not a static
list) so a RULES_UPDATE changes it automatically.

**Built-in facts (8):**

| Keyword | Meaning |
|---|---|
| `account.balance` | what the customer could still spend from `account_id` just before this event. Money-out only. |
| `txn.hour` | the hour a Dhaka clock showed, 0-23. Money-out only. |
| `txn.geo_is_home` | whether `geo` is exactly `customer.home_geo`. Money-out events that carry a geo; missing on the others. |
| `txn.amount_pct_of_monthly_avg` | `floor(amount * 100 / max(1, avg_monthly_out))`. Money-out only. |
| `counterparty.is_new` | `first_seen is null`. Transfers only. |
| `counterparty.first_seen_days` | days ago, counted on a Dhaka calendar, the customer first paid this payee. Missing if `first_seen` is null. Transfers only. |
| `counterparty.confirmed_fraud` | whether analysts confirmed this payee as a fraudster. Transfers only. |
| `counterparty.mins_since_beneficiary_add` | full minutes since this customer last added this payee as a beneficiary. Missing if never. Transfers only. |

**Feature rules (§1.6):**
1. History = every valid, non-duplicate event already processed **in seq order**.
   Lost/invalid/duplicate events are excluded.
2. A feature sees everything that already happened tonight — including events
   from *before* a RULES_UPDATE that introduced it.
3. A past event counts only if it shares the current event's value at the
   feature's key. If the current event has no value there → the feature is
   MISSING.
4. Window = `ts ∈ [t − W, t]`, **both ends included**. Minutes "since" are whole
   minutes, rounded down.
5. Windows: some include the current event, some don't — per-feature flag.
6. "different values" features count **distinct** values (type-sensitive: `1` ≠ `"1"`).
7. Missing → `null` (not 0). "0 if none" applies only where the table says so.

**Key trap:** `counterparty.*` features are keyed by the *payee* account; most
others by the *customer's* account. Getting `f.cash_count_60m` (customer.id) vs
`f.cashouts_10m` (account_id) backwards silently corrupts every rule using it.

## Money, holds, freezes

- Available balance = opening balance − approved debits − reserved holds + credits.
- APPROVE on money-out → debit. HOLD → reserve (lowers available balance until
  resolved). DECLINE → no change.
- Money in is always credited, even into a frozen account.
- An approved INTERNAL transfer credits the receiving A- account immediately;
  a held one credits only on a LEGIT verdict.
- Hold capacity: `hold_capacity_per_hour` per Dhaka-clock hour, counted by the
  hour the *held event* happened. Only **final** HOLDs consume capacity (a HOLD
  turned into APPROVE at step 5 does not). Capacity never returns within that
  hour.
- ANALYST_VERDICT (`ref_seq`, `verdict`): if the stored decision was HOLD and the
  hold is still open → FRAUD releases the reservation, LEGIT captures it (and
  credits the receiver on INTERNAL). Every other case → no money effect.
  **A FRAUD verdict on a TRANSFER marks `counterparty.confirmed_fraud = true`**
  for that payee from then on, whatever was decided about that transfer.
- FREEZE lasts the rest of the night and cannot be undone. Later money-*out*
  events are declined at step 2; money-*in* is unaffected.

## Ordering, concurrency, idempotency

Per-session state: `next_seq`, `buffer: {seq→event}`, `responses:
{seq→(status, body_bytes, payload_hash)}`, `admitted_hash: {seq→hash}`,
`expired` set, plus balances/holds/freezes/history/live-ruleset.

**`next_seq` is the single source of truth.** It advances by exactly 1 when a
seq's turn is *resolved*: processed (200) → yes; **422 → yes** (§1.8); expired
via gap timeout → yes (the night must not stall on a lost event); **400 → NO**
(§8.4).

**Admission rules for an incoming event with seq `s`:**
1. `responses[s]` exists → compare payload hash → same: **replay the stored body
   verbatim**; different: 409 PAYLOAD_MISMATCH.
2. `s < next_seq` and not in `responses` → 409 STALE_SEQ.
3. `s > next_seq` → buffer and wait.
4. `s == next_seq` → process.

**Payload hash is recorded at admission time**, not processing time, so a
duplicate arriving *while the original is in flight* is still detected as a
duplicate (or a mismatch).

**Gap timer:** per-session, armed on `next_seq` when unfilled, fires at
`gap_timeout_ms` (1500ms) → expire the slot, `next_seq++`, re-arm. Late copies
of dropped events arrive after the slot was given up → STALE_SEQ.

**8s budget:** worst case = 1.5s gap wait + 3.0s LLM + 0.5s processing = 5.0s.
Cap the LLM call at 3.5s.

## Error handling (§8.4)

| Status | Code | When |
|---|---|---|
| 400 | `MALFORMED_JSON` | body not valid JSON / not an object |
| 400 | `MISSING_FIELD` | required field absent or null |
| 400 | `INVALID_FIELD` | wrong type / impossible value |
| 400 | `UNKNOWN_TYPE` | type not in the event types |
| 400 | `UNKNOWN_SESSION` | no SESSION_START for this session_id |
| 400 | `UNKNOWN_ACCOUNT` | money event's `account_id`, or an INTERNAL transfer's `counterparty.account_id`, not in `config.accounts` |
| 409 | `PAYLOAD_MISMATCH` | known seq, different payload |
| 409 | `STALE_SEQ` | arrives after the night moved past its seq |
| 422 | `COMPILATION_FAILED` | could not compile a ruleset (nearly unreachable) |

400 changes no state, is not stored, does not take its seq's turn.
422 takes its seq's turn and is stored.

## Module layout

```
bytecity-night-watch/
  Dockerfile                 # python:3.12-slim, non-root, HEALTHCHECK /health, port 8080
  fly.toml                   # min_machines_running=1
  requirements.txt
  .env.example               # OPENAI_API_KEY=sk-...
  plan.md
  app/
    __init__.py
    main.py                  # FastAPI app, GET /health, POST /decide
    session.py               # ordering, buffering, idempotency, per-session worker
    pipeline.py              # §10.2 steps 1-7
    facts.py                 # built-in facts (8) + event.* path resolution
    features.py              # the 49 f.* features
    keywords.py              # the keyword allow-list (facts + features + outcomes)
    timeutil.py              # Dhaka timezone + window helpers
    money.py                 # balances, holds, freezes, ledger
    errors.py                # 400/409/422 error bodies
    rules/
      keywords.py            # 93-keyword allow-list, {N} families, outcome lexicon
      lexicon.py             # surface-phrase -> keyword regex table
      operators.py           # operator regexes w/ capturing value groups
      splitter.py            # mask-protected top-level splitter
      parser.py              # recursive descent -> condition tree
      outcome.py             # decision / reason / freeze / stop extraction
      llm.py                 # gpt-5.4-mini call + strict JSON schema
      validate.py            # never-throwing validator
      compiler.py            # cache -> deterministic -> LLM -> arbitrate
      cache.py               # ruleset-content-hash -> compiled rules
  tests/
    test_golden.py           # Night 0's 3 rule texts -> 3 known compiled forms
    test_mutations.py        # every legal rewording -> identical tree
    test_adversarial.py      # undefined concepts -> MISSING, not 422
    test_features.py         # feature windows/keys/count-vs-sum-vs-max
    test_pipeline.py         # §10.2 steps 1-7
    test_ooo.py              # out-of-order, duplicate, stale, drop
    test_replay_night0.py    # end-to-end Night 0 replay
```

## Execution order

| # | Task | Done when |
|---|---|---|
| 1 | Scaffold repo, `git init`, remote, venv, `/health` | ✅ pushed, 15 tests green |
| 2 | **Session worker** — inbox, buffer, `next_seq`, gap timer, drain, dedupe | ✅ out-of-order/duplicate/stale/drop tests pass |
| 3 | **Facts engine** — built-ins + `event.*` resolution | built-ins match Night 0 seq-6 values |
| 4 | **Features engine** — the 49 features | feature unit tests pass |
| 5 | **Rule compiler** — keywords, operators, splitter, parser, outcome | golden test: 3 Night-0 rules → exact compiled forms |
| 6 | **Pipeline** — §10.2 steps 1-7, money, holds, freezes, verdicts | Night-0 replay reproduces all 7 expected bodies byte-for-byte |
| 7 | **LLM fallback** — prompt, schema, validator, cache, arbitration | mutation + adversarial tests pass |
| 8 | **Deploy** — Dockerfile, fly.toml, `flyctl auth login`, secrets, deploy | public HTTPS URL answers `/decide` |
| 9 | **Buffer** — fix, README, record the video | submission form filled before lock |

**Hard checkpoint at T-90min:** the service must already be deployed and
answering `/decide` correctly on Night 0. If not, ship the deterministic-only
version (rungs 1-3) and skip the LLM — most marks are still there.

## Deployment (Fly.io)

```toml
# fly.toml
app = "bytecity-night-watch"
primary_region = "syd"          # closest to Dhaka
[build]
  dockerfile = "Dockerfile"
[env]
  PORT = "8080"
[http_service]
  internal_port = 8080
  force_https = true
  auto_stop_machines = "stop"
  auto_start_machines = true
  min_machines_running = 1       # <- never sleep during the 48h window
[[vm]]
  size = "shared-cpu-1x"
  memory = "256mb"
```

```bash
flyctl auth login                    # needs a card for $5/mo Hobby
flyctl secrets set OPENAI_API_KEY=sk-...
flyctl deploy
flyctl status                        # wait for "Running"
curl https://bytecity-night-watch.fly.dev/health
```

`min_machines_running = 1` guarantees the 48-hour uptime; without it Fly sleeps
the machine and **in-memory session state is lost on every wake** — destroying
the night being graded.

**Why not HuggingFace Spaces (verified, not assumed):** Docker Spaces now
require a paid plan; this account's `cpu-basic` quota is 0; `cpu-basic`'s
`gcTimeout` is exactly 172800s = 48h = the evaluation window; HF disk is
ephemeral, killing in-memory session state on every sleep.

## Verification

```bash
cd /d/hackathon/ByteCity/bytecity-night-watch
.venv/Scripts/python.exe -m pytest tests/ -v
```

- `test_golden.py` — Night 0's 3 rule texts → the compiled forms in Rule
  Language §1.7; assert R-1's and R-2's R-ATO-02 produce **byte-identical**
  `when` trees.
- `test_mutations.py` — every legal rewording (outcome-first/last/middle, 1 vs 2
  sentences, `both…and…` / `either…or…` / `N things:` / `all of these:` /
  `any one of these:`, `or more` vs `at least`, `no more than` vs `or less`,
  `is one of` vs `is none of`, singular vs plural outgoing-payment lists) →
  **identical** compiled structure.
- `test_adversarial.py` — texts naming undefined concepts → compiles
  successfully, leaf is MISSING, evaluates FALSE, and under a `not` evaluates
  TRUE. Also `neq`/`not_in` against a missing fact are FALSE.
- `test_features.py` — window boundaries (both ends included), current-event
  inclusion flag, key, count-vs-sum-vs-max, distinct counting, missing→null.
- `test_pipeline.py` — §10.2 steps 1-7 in order; freeze only on DECLINE with
  `freeze:true`; hold capacity per Dhaka hour; INTERNAL transfer crediting;
  hold reserve/release/capture.
- `test_ooo.py` — out-of-order, duplicate replay (byte-identical), duplicate
  with different payload → 409, stale seq → 409, dropped event → gap expiry →
  late copy → STALE_SEQ, 400 does not consume a seq, 422 does.
- `test_replay_night0.py` — replay Night 0's delivery sequence; assert every
  response matches the JSON's expected `status` and `body` exactly.

**Taka sanity check:** Night 0's `saved_reference` is `-22500.0` (= −1.5 × 15000,
the legit transfer that got held). Reproducing that hold is a good end-to-end
signal that the engine is not over-blocking.

## Submission checklist (before lock)

- [ ] Service live on HTTPS, `/health` returns `{"status":"ok"}` with 200
- [ ] Public URL answers `/decide` correctly (replay Night 0 against it)
- [ ] `flyctl status` shows the machine running with `min_machines_running = 1`
- [ ] `OPENAI_API_KEY` set as a Fly secret (never committed)
- [ ] **GitHub repo shared with the organizer account or made public** — it is
      currently private
- [ ] README with architecture, how to run locally, and the rules-language notes
- [ ] Explanation video recorded
- [ ] Submission form: base URL + repo + video link

## Risks and mitigations

| Risk | Likelihood | Mitigation |
|---|---|---|
| The desk phrases a feature in a way the lexicon misses | **High** | LLM fallback + per-leaf arbitration; log unresolved phrases for lexicon patches |
| Key-phrasing confusion ("same customer" vs "same account") | **High** | Encode the key as an explicit slot; unit-test ambiguous pairs side by side |
| Out-of-order handling drifts from the grader's wave model | Medium | Night 0's `[4,3]` wave is the only sample; keep gap timeout generous (1500ms) and make gap expiry the *last* resort |
| Deploy fails late (Docker down / auth missing) | Medium | Checkpoint at T-90min; fall back to deterministic-only and deploy *that* |
| OpenAI key missing/expired at deploy | Low | Deterministic rungs 1-3 make the service fully functional without the LLM |
| LLM call hangs past the 8s budget | Low | Hard 3.5s timeout → degrade to rung 6 |
| Repo stays private → zero score | **High if forgotten** | Share with the organizer account *before* the lock |

## Out of scope

- A frontend (explicitly not judged).
- Any fraud check of our own beyond the desk's rules — "The Desk's Notes" says
  adding your own checks makes answers wrong.
- Persistent storage across restarts (`min_machines_running=1` prevents restarts).
- The onsite final (1-2 Jan 2027).
