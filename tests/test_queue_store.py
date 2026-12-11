"""queue.json behaviour: claiming, backoff, dead letters, and races."""

from __future__ import annotations

import json
import threading
import time

import pytest

from app.queue_store import Job, QueueError, QueueStore


def make_job(job_id: str = "job-1", **overrides) -> Job:
    payload = {
        "id": job_id,
        "submission_id": 1,
        "recipient": "student@example.com",
        "result": "pass",
        "obtained_marks": 78.0,
        "total_marks": 100.0,
        "percentage": 78.0,
    }
    payload.update(overrides)
    return Job(**payload)


def test_enqueue_then_claim(tmp_path):
    store = QueueStore(tmp_path / "queue.json")
    store.enqueue(make_job())

    job = store.claim_next()
    assert job is not None
    assert job.id == "job-1"
    assert job.status == "processing"
    assert job.attempts == 1
    assert job.claimed_at is not None

    assert store.claim_next() is None
    counts = store.counts()
    assert counts["pending"] == 0
    assert counts["processing"] == 1
    assert counts["done"] == 0
    assert counts["dead_letters"] == 0
    assert counts["total"] == 1


def test_complete_marks_done(tmp_path):
    store = QueueStore(tmp_path / "queue.json")
    store.enqueue(make_job())
    store.claim_next()

    done = store.complete("job-1", notification_id=7)
    assert done.status == "done"
    assert done.notification_id == 7
    assert done.completed_at is not None
    assert store.counts()["done"] == 1


def test_backoff_grows_and_is_capped(tmp_path):
    store = QueueStore(
        tmp_path / "queue.json", retry_base_seconds=5, retry_max_seconds=60
    )
    assert store.backoff_seconds(0) == 0
    assert store.backoff_seconds(1) == 5
    assert store.backoff_seconds(2) == 10
    assert store.backoff_seconds(3) == 20
    assert store.backoff_seconds(4) == 40
    assert store.backoff_seconds(9) == 60  # capped


def test_failed_job_waits_out_its_backoff(tmp_path):
    store = QueueStore(
        tmp_path / "queue.json", max_attempts=3, retry_base_seconds=30, retry_max_seconds=30
    )
    store.enqueue(make_job())
    store.claim_next()

    now = time.time()
    retried = store.fail("job-1", "smtp down", now=now)
    assert retried.status == "pending"
    assert retried.attempts == 1
    assert retried.last_error == "smtp down"
    assert retried.next_attempt_at is not None

    # Not eligible yet...
    assert store.claim_next(now=now + 5) is None
    # ...but eligible once the backoff has passed.
    claimed = store.claim_next(now=now + 31)
    assert claimed is not None
    assert claimed.attempts == 2


def test_exhausted_job_moves_to_the_dead_letter_queue(tmp_path):
    store = QueueStore(tmp_path / "queue.json", max_attempts=2, retry_base_seconds=0.01)
    store.enqueue(make_job())

    store.claim_next()
    store.fail("job-1", "first failure")
    store.claim_next(now=time.time() + 1)
    final = store.fail("job-1", "second failure")

    assert final.status == "failed"
    assert final.dead_lettered_at is not None
    assert store.counts()["dead_letters"] == 1
    assert store.counts()["total"] == 0
    assert store.claim_next() is None

    dead = store.dead_letters()
    assert len(dead) == 1
    assert dead[0].id == "job-1"
    assert dead[0].last_error == "second failure"
    assert store.get("job-1") is not None  # still findable by id


def test_requeue_from_the_dead_letter_queue(tmp_path):
    store = QueueStore(tmp_path / "queue.json", max_attempts=1, retry_base_seconds=0.01)
    store.enqueue(make_job())
    store.claim_next()
    store.fail("job-1", "nope")
    assert store.counts()["dead_letters"] == 1

    requeued = store.requeue_dead_letter("job-1")
    assert requeued.status == "pending"
    assert requeued.attempts == 0
    assert requeued.dead_lettered_at is None
    assert store.counts()["dead_letters"] == 0
    assert store.counts()["pending"] == 1

    with pytest.raises(QueueError):
        store.requeue_dead_letter("job-1")


def test_duplicate_job_id_is_refused(tmp_path):
    store = QueueStore(tmp_path / "queue.json")
    store.enqueue(make_job())
    with pytest.raises(QueueError):
        store.enqueue(make_job())


def test_unknown_job_is_reported(tmp_path):
    store = QueueStore(tmp_path / "queue.json")
    with pytest.raises(QueueError):
        store.complete("nope")


def test_claim_is_unique_across_threads(tmp_path):
    store = QueueStore(tmp_path / "queue.json")
    for index in range(20):
        store.enqueue(make_job(f"job-{index}"))

    claimed: list[str] = []
    lock = threading.Lock()

    def worker() -> None:
        while True:
            job = store.claim_next()
            if job is None:
                return
            with lock:
                claimed.append(job.id)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(claimed) == 20
    assert len(set(claimed)) == 20


def test_reclaim_stale_returns_stuck_jobs(tmp_path):
    store = QueueStore(tmp_path / "queue.json")
    store.enqueue(make_job())
    store.claim_next()

    assert store.reclaim_stale(3600) == 0  # freshly claimed, not stale
    assert store.reclaim_stale(0.0001) == 1

    job = store.get("job-1")
    assert job is not None
    assert job.status == "pending"
    assert job.attempts == 1  # the attempt is remembered


def test_seconds_until_next_job(tmp_path):
    store = QueueStore(tmp_path / "queue.json", retry_base_seconds=10, retry_max_seconds=10)
    assert store.seconds_until_next_job() is None

    store.enqueue(make_job())
    assert store.seconds_until_next_job() == 0

    store.claim_next()
    store.fail("job-1", "boom", now=time.time())
    delay = store.seconds_until_next_job()
    assert delay is not None
    assert 8 <= delay <= 10


def test_missing_and_empty_files_are_treated_as_empty_queues(tmp_path):
    store = QueueStore(tmp_path / "queue.json")
    assert store.counts()["total"] == 0
    (tmp_path / "queue.json").write_text("", encoding="utf-8")
    assert store.counts()["total"] == 0


def test_corrupt_queue_file_is_reported_not_overwritten(tmp_path):
    path = tmp_path / "queue.json"
    path.write_text("{not json", encoding="utf-8")
    store = QueueStore(path)
    with pytest.raises(QueueError):
        store.enqueue(make_job())
    assert path.read_text(encoding="utf-8") == "{not json"


def test_queue_file_is_valid_json_with_version(tmp_path):
    path = tmp_path / "queue.json"
    store = QueueStore(path)
    store.enqueue(make_job())
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["version"] == 2
    assert data["jobs"][0]["id"] == "job-1"
    assert data["jobs"][0]["status"] == "pending"
    assert data["dead_letters"] == []
