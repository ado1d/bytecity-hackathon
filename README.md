# Night Watch

A real-time fraud-rule engine for Byte City Bank, built for the RUET CSE
Fest 2K27 AI Hackathon (Mission 01).

The grader streams the events of many simulated "nights" at the service
and compares every response field by field. A night is one `session_id`;
it owns its own ledger, its own history and its own live ruleset, which
the desk may replace mid-night.

## The contract

```
GET  /health   ->  {"status": "ok"}
POST /decide   ->  one event in, one response out
```

Every event type uses `/decide`; the event's `type` says which one it is.
The response for a money event is:

```json
{
  "decision": "HOLD",
  "reason_codes": ["ACCOUNT_TAKEOVER"],
  "matched_rules": ["R-ATO-03"],
  "actions": [],
  "balance_after": 65000,
  "facts": {"f.failed_logins_45m": 2, "counterparty.is_new": true},
  "explanation": "HOLD by R-ATO-03 (ACCOUNT_TAKEOVER); facts: ..."
}
```

## How it is put together

```
POST /decide
  |
  +-- parse and validate the envelope      400 / 409
  +-- admit the event                       duplicate / stale / mismatch
  +-- hand it to the night's worker
        |
        v
  ONE WORKER COROUTINE PER NIGHT  (the single writer)
        |
        +-- buffer[seq] = event, drain in seq order
        +-- gap timer: give up a seq that never arrives
        |
        +-- the decision pipeline (Problem Statement 10.2)
              1  money in        credit it, APPROVE ["NONE"]
              2  frozen account DECLINE ["ACCOUNT_FROZEN"]
              3  funds           DECLINE ["INSUFFICIENT_FUNDS"]
              4  the rule engine facts + features + rules in priority order
              5  hold capacity   APPROVE ["HOLD_CAPACITY_EXCEEDED"]
              6  freeze          actions [{"type": "FREEZE", ...}]
              7  apply the money set balance_after
```

**One worker per night** is the whole concurrency model. A night has a
single writer, so there are no locks, no data races, and the processing
order is exactly the seq order. Two concurrent debits against one
balance cannot race, because the worker applies seq 5 fully before it
starts seq 6. Nights are fully isolated from each other because each has
its own ledger, history and ruleset.

## The rule compiler

The hardest part of the contest. The desk writes rules in English and may
reword them freely, but the *meaning* must not change. The compiler
never fails in a way that produces a 422, because a 422 fails the event
*and* poisons every later event of the night.

```
1  cached compiled rules (by content hash)           ~0ms  exact
2  deterministic parse, all leaves resolved           ~0ms  exact
3  deterministic parse, unresolved leaves = MISSING   ~0ms  safe
4  LLM compile + validate, merged with deterministic   1.5-3.0s
5  LLM compile + validate only                        1.5-3.0s
6  the whole condition as ONE unresolved leaf         ~0ms  always FALSE = safe
7  422 COMPILATION_FAILED                             only if not a ruleset at all
```

Rung 6 is always available, because the parser cannot fail. A leaf that
reads as MISSING never fires a rule, so it cannot produce a wrong
decision.

**An undefined keyword is a MISSING fact, not an error.** This is the
keystone of the whole system: a rule may name something the keyword table
does not define (a risk score, a window the table does not have), and
that leaf simply reads as missing and evaluates false. It is never a
422, and it never poisons the night.

The deterministic parser is tried first, because it is exact and free.
The LLM is asked only about the rules the parser could not read, and the
two are merged leaf by leaf -- **the deterministic parse wins a tie**,
because it is anchored to the keyword table by regex while the model is
guessing. When the parser could not resolve a leaf and the model did,
the model's leaf is better than nothing.

The connective grammar is a closed vocabulary, so it is parsed
deterministically. The precedence is, tightest first:

```
explicit marker (either/both)  >  list marker ("N things:", "all of these:")
                              >  bare "or"               >  bare "and"
```

A looser connective sits higher in the tree, so the loosest connective
present is the one that splits a clause. The `or` of an
"either ... or ..." belongs to the marker and never splits the clause,
which is what keeps "and either X or Y" a nested `any` inside an `all`
rather than a flat `any`.

## The facts and features engine

The response's `facts` object carries every feature and every built-in
fact that an **enabled** rule of the live ruleset reads, computed for
this event, with null for a missing value. It does not echo `event.*`
fields, the facts of a disabled rule, or any fact no rule reads. The
read-set is derived from the compiled rules, so a `RULES_UPDATE` changes
it automatically.

The 49 `f.*` features share a handful of templates that differ only in
the event types they count, the key they share with the current event
(the same account, customer, card, device or payee account), the window,
whether the current event counts, and whether the value is a count, a
sum, a maximum or a number of distinct values.

History is every valid, non-duplicate event already processed in this
night, in seq order. Because `ts` increases with `seq`, seq order is ts
order -- which is exactly what the feature windows need.

## Money, holds and freezes

* Available balance = opening balance - approved debits - reserved holds
  + credits.
* Money coming in is always credited, even into a frozen account.
* A HOLD reserves the money, which lowers the available balance until an
  analyst decides.
* Hold capacity is counted per Dhaka-clock hour, by the hour the *held
  event* happened. Only a final HOLD uses capacity; a HOLD turned into an
  APPROVE at step 5 does not, and capacity never returns within that
  hour.
* An analyst verdict resolves an open hold: FRAUD releases the reserved
  money, LEGIT captures it and credits the receiver of an INTERNAL
  transfer. Every other case has no money effect. A FRAUD verdict on a
  TRANSFER marks the payee as a fraudster whatever we decided about that
  transfer.
* A freeze lasts the rest of the night and cannot be undone. Later
  money-*out* events are declined; money coming in is unaffected.

## Ordering, idempotency and errors

`next_seq` is the single source of truth for where the night is. It
advances by exactly one when a seq turn is resolved:

| Outcome | Does `next_seq` advance? |
|---|---|
| processed (200) | yes |
| 422 `COMPILATION_FAILED` | yes (it takes its turn) |
| expired by the gap timeout | yes (the night must not stall) |
| 400 invalid | no (an invalid event does not take its turn) |

A duplicate replays the **exact bytes** of the first response. A known
seq with a different payload is a 409 `PAYLOAD_MISMATCH`; an event that
arrives after the night moved past its seq is a 409 `STALE_SEQ`.

| Status | Code | When |
|---|---|---|
| 400 | `MALFORMED_JSON` | the body is not a JSON object |
| 400 | `MISSING_FIELD` | a required field is absent or null |
| 400 | `INVALID_FIELD` | a wrong type or an impossible value |
| 400 | `UNKNOWN_TYPE` | the type is not one of the fourteen |
| 400 | `UNKNOWN_SESSION` | no `SESSION_START` for this session |
| 400 | `UNKNOWN_ACCOUNT` | the account is not in `config.accounts` |
| 409 | `PAYLOAD_MISMATCH` | a known seq with a different payload |
| 409 | `STALE_SEQ` | the night moved past this seq |
| 422 | `COMPILATION_FAILED` | a ruleset could not be compiled (nearly unreachable) |

## Running it locally

```bash
python -m venv .venv
.venv/Scripts/pip install -r requirements.txt      # Windows
.venv/Scripts/python -m uvicorn app.main:app --port 8080
```

```bash
curl -s http://127.0.0.1:8080/health
```

## The tests

```bash
.venv/Scripts/python -m pytest tests/ -v
```

| File | What it proves |
|---|---|
| `test_golden.py` | the sample night's rules compile to the published trees, byte for byte |
| `test_mutations.py` | every legal rewording compiles to the same tree |
| `test_adversarial.py` | an undefined concept reads as MISSING, never a 422 |
| `test_features.py` | the windows, keys, counts and missing values of the features |
| `test_pipeline.py` | the decision pipeline, step by step |
| `test_ooo.py` | out-of-order, duplicate, stale and dropped events |
| `test_replay_night0.py` | the sample night replays to the expected answers |
| `test_llm_fallback.py` | the LLM fallback never makes things worse |
| `test_cache.py` | a repeated ruleset is compiled once |
| `test_validation.py` | every error code, and that an invalid event takes no seq turn |
| `test_concurrency.py` | many events at once, many nights at once, and the money race |

`test_replay_night0.py` is the end-to-end ground truth: it replays the
organiser's Night 0 against the service and compares every graded field
of every response.

## Deploying

The service runs on Fly.io, one machine, always on.

```bash
flyctl auth login
bash deploy.sh
```

`deploy.sh` creates the app if it is not there, sets the OpenAI key as a
secret, deploys, waits for the machine to be healthy, and then replays
Night 0 against the public URL and compares every graded field of every
response. If the replay does not match, the script fails.

By hand, the same thing is:

```bash
flyctl auth login
flyctl secrets set OPENAI_API_KEY=sk-...
flyctl deploy
flyctl status
curl -s https://bytecity-night-watch.fly.dev/health
```

`min_machines_running = 1` matters: without it Fly stops the machine when
it is idle and the in-memory state of the night being graded is lost on
every wake.

## The LLM key

The service is fully functional without `OPENAI_API_KEY`. The
deterministic parser reads the sample rules exactly; the LLM is only a
fallback for a phrasing the lexicon has not seen, and the degradation
ladder above means a missing key costs accuracy on those phrasings and
nothing else.
