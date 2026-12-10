#!/usr/bin/env bash
# Deploy Night Watch to Fly.io and prove it works.
#
# Run this after `flyctl auth login`:
#
#     bash deploy.sh
#
# It creates the app if it does not exist, sets the OpenAI key as a
# secret, deploys, waits for the machine to be healthy, and then replays
# Night 0 against the public URL and compares every graded field.

set -euo pipefail

APP="bytecity-night-watch"
FLY="${FLY:-$HOME/.fly/bin/flyctl}"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$HERE"

say() { printf '\n\033[1m== %s ==\033[0m\n' "$1"; }

say "Who am I"
"$FLY" auth whoami

say "Create the app if it is not there yet"
if ! "$FLY" apps list --json 2>/dev/null | grep -q "\"$APP\""; then
  "$FLY" apps create "$APP" --org personal --region syd
else
  echo "$APP already exists"
fi

say "Set the OpenAI key as a secret"
if [ -n "${OPENAI_API_KEY:-}" ]; then
  "$FLY" secrets set OPENAI_API_KEY="$OPENAI_API_KEY"
else
  echo "OPENAI_API_KEY is not set in this shell."
  echo "The service still works without it: the deterministic parser reads"
  echo "the sample rules exactly, and the LLM is only a fallback."
fi

say "Deploy"
"$FLY" deploy --wait-timeout 300

say "Status"
"$FLY" status

say "Health"
URL="https://$APP.fly.dev"
for i in $(seq 1 30); do
  if curl -fsS "$URL/health" >/dev/null 2>&1; then
    echo "$URL/health -> $(curl -fsS "$URL/health")"
    break
  fi
  echo "waiting for the machine ($i/30)..."
  sleep 3
done

say "Replay Night 0 against the public URL"
"$HERE/.venv/Scripts/python.exe" - "$URL" <<'PYEOF'
import json, sys, urllib.request, urllib.error
from pathlib import Path

url = sys.argv[1].rstrip("/")
night_path = Path(
    r"D:\hackathon\ByteCity\BYTECITY_AIHackathon_RUET_CSEFEST_2K27"
    r"\problem_set\Night_Watch_Night_0.json"
)
if not night_path.exists():
    print("Night 0 file not available; skipping the replay.")
    raise SystemExit(0)

night = json.loads(night_path.read_text(encoding="utf-8"))
graded = ("decision", "reason_codes", "matched_rules", "actions",
          "balance_after", "facts", "explanation")
failures = 0
for delivery in night["deliveries"]:
    req = urllib.request.Request(
        url + "/decide",
        data=json.dumps(delivery["event"]).encode(),
        headers={"content-type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as response:
            status = response.status
            body = json.loads(response.read())
    except urllib.error.HTTPError as exc:
        status = exc.code
        body = json.loads(exc.read())
    want = delivery["body"]
    bad = [k for k in graded if k in want and body.get(k) != want.get(k)]
    if status != delivery["status"]:
        bad.insert(0, f"status {status} != {delivery['status']}")
    if bad:
        failures += 1
        print(f"  seq {delivery['event'].get('seq')}: MISMATCH {bad}")
    else:
        print(f"  seq {delivery['event'].get('seq')}: ok")
print()
print("NIGHT 0 REPLAY:", "ALL MATCH" if not failures else f"{failures} MISMATCHES")
raise SystemExit(1 if failures else 0)
PYEOF

say "Done"
echo "Live URL: $URL"
echo "Health:   $URL/health"
echo "Decide:   POST $URL/decide"
