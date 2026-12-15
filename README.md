# Marks Notifier

Two processes, one SQLite database, one JSON queue.

A teacher posts a student's marks in Swagger. The **web server** decides pass or
fail, saves the submission in SQL, and drops a job into `queue.json`. A separate
**worker** picks the job up and sends the congratulations or unfortunately mail.

```
                 POST /api/v1/submissions
  Swagger  ──────────────────────────────►  web server (FastAPI)
  or curl       obtained_marks,                    │
                total_marks, email                 │ 1. grade: percentage >= 40% ?
                                                   │ 2. INSERT into submissions
                                                   │ 3. append job to queue.json
                                                   ▼
                                            queue.json  (pending job)
                                                   │
                                                   │ 4. claim job (flock, status -> processing)
                                                   ▼
                                            worker (python -m app.worker)
                                                   │ 5. build mail, send via SMTP or console
                                                   │ 6. INSERT into notifications
                                                   ▼
                                            queue.json (status -> done)
```

The HTTP response never waits on SMTP: it returns the verdict and the job id
immediately, and `GET /api/v1/jobs/{job_id}` tells you when the mail went out.

## Quickstart

```bash
python3 -m pip install -r requirements.txt

python3 -m app.web        # terminal 1: http://127.0.0.1:8000/docs
python3 -m app.worker     # terminal 2: picks jobs off the queue
```

Open <http://127.0.0.1:8000/docs>, expand `POST /api/v1/submissions`, press
**Try it out**, and send:

```json
{ "student_name": "Rhea Sharma", "student_email": "rhea@example.com",
  "obtained_marks": 78, "total_marks": 100 }
```

The response says `"result": "pass"`. A second later the worker prints the mail
to its console. Send `31 / 100` and you get the unfortunately mail instead.

With curl:

```bash
curl -X POST http://127.0.0.1:8000/api/v1/submissions \
  -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: rhea-midterm-1' \
  -d '{"student_name":"Rhea Sharma","student_email":"rhea@example.com","obtained_marks":78,"total_marks":100}'
```

```json
{
  "id": 1,
  "job_id": "5ffd44d6-3b31-446c-9d4f-04c485e508f4",
  "student_name": "Rhea Sharma",
  "student_email": "rhea@example.com",
  "obtained_marks": 78.0,
  "total_marks": 100.0,
  "percentage": 78.0,
  "result": "pass",
  "pass_mark_percent": 40.0,
  "idempotency_key": "rhea-midterm-1",
  "created_at": "2026-12-11T18:05:30.734075Z"
}
```

## The demo

```bash
bash scripts/demo.sh
```

It starts a real server on port 8010, posts a pass and a fail, replays the pass
with the same idempotency key, runs the worker, asks for the job status, forces
a send failure so the job lands in the dead-letter queue, requeues it, and
prints what SQL holds. The full transcript is in
[docs/demo-run.txt](docs/demo-run.txt).

## Endpoints

| Method | Path | What it does |
| --- | --- | --- |
| POST | `/api/v1/submissions` | Grade the marks, store them, queue the mail. Honours `Idempotency-Key`. |
| GET | `/api/v1/submissions` | List submissions, newest first (`?result=pass`, `?limit=`, `?offset=`). |
| GET | `/api/v1/submissions/{id}` | One submission. |
| GET | `/api/v1/jobs/{job_id}` | Where that mail got to: status, attempts, next retry, notification. |
| GET | `/api/v1/queue` | The queue file as JSON: counts, recent jobs, dead letters. |
| GET | `/api/v1/queue/dead-letters` | Jobs that used up their retries. |
| GET | `/api/v1/stats` | Totals across every submission: passes, fails, pass rate, average percentage. |
| POST | `/api/v1/queue/dead-letters/{job_id}/requeue` | Put one back in the queue with a fresh attempt budget. |
| GET | `/health` | Liveness, pass mark, pending and dead-letter counts. |

Swagger UI: `/docs`. Raw schema: `/openapi.json`.

## Configuration

Every setting is an environment variable with a working default, so a fresh
clone runs with nothing configured. `.env.example` lists them all.

| Variable | Default | Meaning |
| --- | --- | --- |
| `DATABASE_URL` | `sqlite:///./data/marks.db` | Any SQLAlchemy URL. SQLite needs no setup. |
| `QUEUE_FILE` | `./data/queue.json` | Where the web server writes jobs. |
| `PASS_MARK_PERCENT` | `40` | Pass when `percentage >=` this. |
| `DEFAULT_RECIPIENT_EMAIL` | `student@example.com` | Used when a submission carries no email. |
| `WORKER_POLL_SECONDS` | `2` | How often an idle worker looks at the queue. |
| `WORKER_MAX_ATTEMPTS` | `3` | Attempts before a job goes to the dead-letter queue. |
| `WORKER_RETRY_BASE_SECONDS` | `5` | First retry delay; doubles each attempt. |
| `WORKER_RETRY_MAX_SECONDS` | `300` | Cap on the retry delay. |
| `WORKER_STALE_SECONDS` | `300` | A job stuck in `processing` longer than this is handed back. |
| `SMTP_HOST` | *(empty)* | Empty means print mails to the console. |
| `SMTP_PORT` | `587` | 587 uses STARTTLS, 465 uses SSL. |
| `SMTP_USERNAME` / `SMTP_PASSWORD` | *(empty)* | Login, when the server needs one. |
| `SMTP_USE_TLS` / `SMTP_USE_SSL` | `true` / `false` | STARTTLS or implicit SSL. Not both. |
| `MAIL_FROM` | `no-reply@marks-notifier.local` | Sender address. Falls back to `SMTP_USERNAME`. |
| `HOST` / `PORT` | `127.0.0.1` / `8000` | Where the web server listens. |

To send real mail, set `SMTP_HOST`, `SMTP_PORT`, `SMTP_USERNAME`,
`SMTP_PASSWORD` and `MAIL_FROM` for the worker process. Nothing else changes.

## How it works

### Grading

`app/grading.py`. Percentage is rounded to two decimals (`ROUND_HALF_UP`) and
the verdict uses that rounded number, so the percentage in the mail always
agrees with the verdict: 39.995% rounds to 40.00% and passes a 40% pass mark.
Marks that cannot describe a real result (`total_marks` of 0, negative marks,
`obtained_marks > total_marks`) are rejected with a 422 before anything is
stored or queued.

### queue.json

One JSON document, version 2:

```json
{
  "version": 2,
  "jobs": [
    {
      "id": "5ffd44d6-3b31-446c-9d4f-04c485e508f4",
      "submission_id": 1,
      "recipient": "rhea@example.com",
      "student_name": "Rhea Sharma",
      "result": "pass",
      "obtained_marks": 78.0,
      "total_marks": 100.0,
      "percentage": 78.0,
      "status": "pending",
      "attempts": 0,
      "created_at": "2026-12-11T18:05:30.734075Z",
      "claimed_at": null,
      "completed_at": null,
      "next_attempt_at": null,
      "dead_lettered_at": null,
      "last_error": null,
      "notification_id": null
    }
  ],
  "dead_letters": []
}
```

A job carries everything the worker needs, so the worker never has to read the
database to send a mail. Three things keep the file safe with more than one
process:

* every read-modify-write holds an exclusive `flock` on `queue.json.lock`, so
  two workers cannot claim the same job (there is a test that starts four
  threads on twenty jobs and checks all twenty are claimed exactly once);
* writes go to a temp file and are moved into place with `os.replace`, which is
  atomic on POSIX, so a crash cannot leave a half-written queue;
* a corrupt file raises a clear error instead of being silently overwritten.

Statuses: `pending` → `processing` → `done`, or `failed` once it is dead-lettered.

### Retries with backoff

A failed send goes back to `pending` with `next_attempt_at = now + 5s * 2^(attempts-1)`,
capped at `WORKER_RETRY_MAX_SECONDS`. `claim_next` skips jobs whose backoff has
not elapsed, and the worker sleeps no longer than the next job needs, so it does
not spin. After `WORKER_MAX_ATTEMPTS` the job moves to `dead_letters` with the
last error attached.

### Dead-letter queue

Dead letters live in the same file under `dead_letters`, so there is one lock
and one source of truth. `GET /api/v1/queue/dead-letters` lists them with the
error that stopped them, and `POST /api/v1/queue/dead-letters/{job_id}/requeue`
resets the attempt count and puts the job back. That is the "mail server was
down for an hour, send the mails now" path.

### Idempotency

`POST /api/v1/submissions` accepts an `Idempotency-Key` header. The key is
stored on the submission with a unique index and a hash of the request body:

* same key, same body → `200` with the original submission, header
  `Idempotent-Replay: true`, and **no second job** (so no second mail);
* same key, different marks → `409`, because that is a client bug worth seeing;
* no key → every POST is a new submission, as before.

The unique index means two identical requests racing each other cannot both
win: the loser gets a replay of the winner's row instead of a second mail.

### Statistics

`GET /api/v1/stats` adds the `submissions` table up: how many were graded, how
many passed and failed, the pass rate, the average percentage, and the best and
worst percentage seen. The figures come from SQL aggregates (`count`, `avg`,
`max`, `min`), so the call stays cheap however many rows are stored. Both the
pass rate and the average are rounded to two decimals with the same
`ROUND_HALF_UP` rule the verdict uses, and an empty table answers with zeros and
`null` extremes rather than a 404. `pass_mark_percent` is the threshold a new
submission would be graded against right now.

### Worker

`python -m app.worker` loops: claim, send, record the attempt in
`notifications`, mark done or retry. Flags: `--once` (drain and exit),
`--max-jobs N`, `--poll S`, `--idle-timeout S`, `--reclaim-after S`.
`SIGINT`/`SIGTERM` finish the job in hand and exit cleanly.

Delivery is **at-least-once**: if the process dies after SMTP accepted the mail
but before the job was marked done, that mail can go out twice. For a marks
notification a duplicate beats a student never hearing back. The
`notifications` row is keyed by `job_id`, so retries update it instead of
piling up duplicates.

### Database

| Table | Rows |
| --- | --- |
| `submissions` | one per graded submission: marks, percentage, verdict, threshold used, `job_id`, optional `idempotency_key` |
| `notifications` | one per job: recipient, subject, body, transport (`smtp`/`console`), status, error |

`pass_mark_percent` is copied onto each submission so an old verdict still makes
sense after the threshold changes. There is no migration tool yet: if the
schema changes, delete `data/` (or add Alembic).

## Tests

```bash
python3 -m pytest
```

66 tests: the grading rule and its boundaries, the queue (claiming, backoff,
dead letters, requeue, corrupt files, four threads racing), the API
(validation, idempotent replay and 409, job status, health), the statistics
summary and endpoint (empty table, pass rate and average rounding, the pass mark
in force), and the worker (console and SMTP transports, retry after backoff,
dead-lettering, requeue and resend).

## Layout

```
app/
  config.py       settings from env vars
  db.py           engine, session factory, table creation
  models.py       Submission, Notification
  grading.py      the pass/fail rule
  queue_store.py  queue.json: locking, atomic writes, backoff, dead letters
  mailer.py       mail text, SMTP or console
  web.py          FastAPI app: Swagger + endpoints
  worker.py       the worker loop and its CLI
  schemas.py      request/response models shown in Swagger
  stats.py        totals, pass rate and averages over the submissions
tests/            pytest suite
scripts/demo.sh   the end-to-end demo
docs/demo-run.txt recorded output of that demo
```

## Decisions and limits

Settled defaults, all overridable: SQLite, a 40% pass mark, console mail until
SMTP details exist. Open questions worth a decision:

* **Who receives the mail?** The POST can carry `student_email`; when it does
  not, `DEFAULT_RECIPIENT_EMAIL` is used. If marks should go to a class mailing
  list or to the teacher instead, that is a config change, not a code change.
* **Should the pass mark differ per assessment?** Right now it is one server-wide
  value, snapshotted per submission. Per-exam thresholds would mean a column on
  the request.
* **Scale.** One JSON file with `flock` is honest and easy to inspect up to
  thousands of jobs a day on one host. Beyond that, move the queue to Redis or
  Postgres with `SELECT ... FOR UPDATE SKIP LOCKED`; `QueueStore` is the only
  class that would change.
  
