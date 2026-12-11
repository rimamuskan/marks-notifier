#!/usr/bin/env bash
# End-to-end demo: real HTTP requests against a real uvicorn server, then the
# worker drains queue.json and prints both mails.
#
#   bash scripts/demo.sh
#
# Everything it creates lives under data/ and is wiped on the next run.
set -euo pipefail
cd "$(dirname "$0")/.."

export DATABASE_URL="sqlite:///./data/demo.db"
export QUEUE_FILE="./data/demo-queue.json"
export PASS_MARK_PERCENT="${PASS_MARK_PERCENT:-40}"
export PORT="${PORT:-8010}"
export LOG_LEVEL=WARNING

rm -rf data
mkdir -p data

BASE="http://127.0.0.1:${PORT}"

python3 -m app.web >data/web.log 2>&1 &
SERVER_PID=$!
cleanup() {
  kill "$SERVER_PID" 2>/dev/null || true
  wait "$SERVER_PID" 2>/dev/null || true
}
trap cleanup EXIT

for _ in $(seq 1 100); do
  if curl -sf "$BASE/health" >/dev/null 2>&1; then break; fi
  sleep 0.1
done
if ! curl -sf "$BASE/health" >/dev/null 2>&1; then
  echo "the web server did not start; see data/web.log" >&2
  exit 1
fi

echo "== 1. Swagger is up on $BASE/docs =="
curl -s "$BASE/openapi.json" | python3 -c 'import json,sys; [print(" ", p) for p in sorted(json.load(sys.stdin)["paths"])]'

echo
echo "== 2. POST a pass: 78 / 100, Idempotency-Key: demo-pass =="
curl -s -X POST "$BASE/api/v1/submissions" \
  -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: demo-pass' \
  -d '{"student_name":"Rhea Sharma","student_email":"rhea@example.com","obtained_marks":78,"total_marks":100}' \
  > data/pass.json
python3 -m json.tool data/pass.json

echo
echo "== 3. The same POST again (same key, same body) =="
curl -s -o data/replay.json -D data/replay.headers -X POST "$BASE/api/v1/submissions" \
  -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: demo-pass' \
  -d '{"student_name":"Rhea Sharma","student_email":"rhea@example.com","obtained_marks":78,"total_marks":100}'
grep -iE '^HTTP/|^idempotent-replay' data/replay.headers | sed 's/^/  /'
python3 - <<'PY'
import json

first = json.load(open("data/pass.json"))
replay = json.load(open("data/replay.json"))
print(f"  same submission: {first['id']} == {replay['id']} -> {first['id'] == replay['id']}")
print(f"  same job:        {first['job_id']} == {replay['job_id']} -> {first['job_id'] == replay['job_id']}")
PY

echo
echo "== 4. POST a fail: 31 / 100 =="
curl -s -X POST "$BASE/api/v1/submissions" \
  -H 'Content-Type: application/json' \
  -d '{"student_name":"Arjun Mehta","student_email":"arjun@example.com","obtained_marks":31,"total_marks":100}' \
  > data/fail.json
python3 -m json.tool data/fail.json

echo
echo "== 5. queue.json before the worker runs =="
python3 - <<'PY'
import json

data = json.load(open("data/demo-queue.json"))
print(f"  version {data['version']}, {len(data['jobs'])} job(s), {len(data['dead_letters'])} dead letter(s)")
for job in data["jobs"]:
    print(
        f"  {job['id']}  {job['result']:<4} {job['percentage']:>6.2f}%  "
        f"status={job['status']:<9} attempts={job['attempts']}  to={job['recipient']}"
    )
PY

echo
echo "== 6. The worker drains the queue: python -m app.worker --once =="
python3 -m app.worker --once

echo
echo "== 7. queue.json after the worker =="
python3 - <<'PY'
import json

data = json.load(open("data/demo-queue.json"))
print(f"  {len(data['jobs'])} job(s), {len(data['dead_letters'])} dead letter(s)")
for job in data["jobs"]:
    print(
        f"  {job['id']}  status={job['status']:<6} attempts={job['attempts']}  "
        f"completed_at={job['completed_at']}"
    )
PY

JOB_ID=$(python3 -c 'import json;print(json.load(open("data/pass.json"))["job_id"])')

echo
echo "== 8. Job status: GET /api/v1/jobs/$JOB_ID =="
curl -s "$BASE/api/v1/jobs/$JOB_ID" > data/job.json
python3 - <<'PY'
import json

job = json.load(open("data/job.json"))
print(
    f"  status={job['status']} attempts={job['attempts']} "
    f"result={job['result']} percentage={job['percentage']}"
)
note = job["notification"]
print(f"  notification: {note['status']} via {note['transport']} -> {note['recipient']}")
print(f"  subject: {note['subject']}")
PY

echo
echo "== 9. A mail server that is down: SMTP pointed at a closed port, 1 attempt allowed =="
curl -s -X POST "$BASE/api/v1/submissions" \
  -H 'Content-Type: application/json' \
  -d '{"student_name":"Priya Kulkarni","student_email":"priya@example.com","obtained_marks":62,"total_marks":100}' \
  > data/third.json
env SMTP_HOST=127.0.0.1 SMTP_PORT=1 SMTP_USE_TLS=false WORKER_MAX_ATTEMPTS=1 \
  python3 -m app.worker --once

echo
echo "== 10. The dead-letter queue, then a requeue and a successful send =="
curl -s "$BASE/api/v1/queue/dead-letters" > data/dead.json
python3 - <<'PY'
import json

data = json.load(open("data/dead.json"))
print(f"  {data['count']} dead letter(s)")
for job in data["jobs"]:
    print(
        f"  {job['id']}  status={job['status']}  attempts={job['attempts']}  "
        f"last_error={job['last_error']}"
    )
PY

DEAD_ID=$(python3 -c 'import json;print(json.load(open("data/dead.json"))["jobs"][0]["id"])')
echo "  POST /api/v1/queue/dead-letters/$DEAD_ID/requeue"
curl -s -X POST "$BASE/api/v1/queue/dead-letters/$DEAD_ID/requeue" > data/requeued.json
python3 - <<'PY'
import json

job = json.load(open("data/requeued.json"))
print(f"  now status={job['status']} attempts={job['attempts']}")
PY
echo "  worker runs again with the console mailer:"
python3 -m app.worker --once 2>&1 | grep -E 'console mailer|Subject|done via|worker finished' | sed 's/^/  /'

echo
echo "== 11. What SQL holds now =="
python3 - <<'PY'
import sqlite3

connection = sqlite3.connect("data/demo.db")
print("  submissions: id, name, email, obtained, total, percentage, result, idempotency_key")
for row in connection.execute(
    "SELECT id, student_name, student_email, obtained_marks, total_marks, percentage, result, idempotency_key "
    "FROM submissions ORDER BY id"
):
    print("   ", row)
print("  notifications: id, job_id, recipient, transport, status, subject")
for row in connection.execute(
    "SELECT id, job_id, recipient, transport, status, subject FROM notifications ORDER BY id"
):
    print("   ", row)
connection.close()
PY

echo
echo "== done =="
