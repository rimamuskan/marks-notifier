"""The HTTP surface, as Swagger sees it."""

from __future__ import annotations


def post_marks(client, obtained, total, headers=None, **extra):
    payload = {"obtained_marks": obtained, "total_marks": total, **extra}
    return client.post("/api/v1/submissions", json=payload, headers=headers or {})


def test_openapi_exposes_the_endpoints(client):
    spec = client.get("/openapi.json").json()
    for path in (
        "/api/v1/submissions",
        "/api/v1/submissions/{submission_id}",
        "/api/v1/jobs/{job_id}",
        "/api/v1/queue",
        "/api/v1/queue/dead-letters",
    ):
        assert path in spec["paths"], path
    assert "post" in spec["paths"]["/api/v1/submissions"]
    # The Idempotency-Key header is documented in the schema.
    parameters = spec["paths"]["/api/v1/submissions"]["post"]["parameters"]
    assert any(parameter["name"] == "Idempotency-Key" for parameter in parameters)
    assert client.get("/docs").status_code == 200


def test_passing_submission_is_graded_and_queued(client, queue):
    response = post_marks(
        client, 78, 100, student_name="Rhea Sharma", student_email="rhea@example.com"
    )
    assert response.status_code == 201
    body = response.json()

    assert body["result"] == "pass"
    assert body["percentage"] == 78.0
    assert body["pass_mark_percent"] == 40.0
    assert body["student_email"] == "rhea@example.com"
    assert body["job_id"]

    jobs = queue.list_jobs()
    assert len(jobs) == 1
    job = jobs[0]
    assert job.id == body["job_id"]
    assert job.submission_id == body["id"]
    assert job.status == "pending"
    assert job.result == "pass"
    assert job.recipient == "rhea@example.com"
    assert job.obtained_marks == 78.0


def test_failing_submission_is_graded_and_queued(client, queue):
    response = post_marks(client, 31, 100, student_email="arjun@example.com")
    assert response.status_code == 201
    assert response.json()["result"] == "fail"
    assert response.json()["percentage"] == 31.0
    assert queue.list_jobs()[0].result == "fail"


def test_recipient_falls_back_to_the_configured_default(client, settings, queue):
    response = post_marks(client, 50, 100)
    assert response.status_code == 201
    assert response.json()["student_email"] == settings.default_recipient_email
    assert queue.list_jobs()[0].recipient == settings.default_recipient_email


def test_boundary_marks(client):
    assert post_marks(client, 40, 100).json()["result"] == "pass"
    assert post_marks(client, 39.99, 100).json()["result"] == "fail"


def test_obtained_above_total_is_rejected(client, queue):
    assert post_marks(client, 101, 100).status_code == 422
    assert queue.counts()["total"] == 0


def test_zero_total_is_rejected(client):
    assert post_marks(client, 10, 0).status_code == 422


def test_bad_email_is_rejected(client):
    assert post_marks(client, 50, 100, student_email="not-an-email").status_code == 422


def test_missing_marks_are_rejected(client):
    assert client.post("/api/v1/submissions", json={}).status_code == 422


def test_read_one_submission(client):
    created = post_marks(client, 88, 100).json()
    fetched = client.get(f"/api/v1/submissions/{created['id']}")
    assert fetched.status_code == 200
    assert fetched.json()["id"] == created["id"]
    assert client.get("/api/v1/submissions/9999").status_code == 404


def test_list_submissions_newest_first_and_filterable(client):
    post_marks(client, 90, 100)
    post_marks(client, 10, 100)

    listed = client.get("/api/v1/submissions").json()
    assert len(listed) == 2
    assert listed[0]["percentage"] == 10.0  # newest first

    only_failed = client.get("/api/v1/submissions", params={"result": "fail"}).json()
    assert [row["result"] for row in only_failed] == ["fail"]


# -- idempotency ---------------------------------------------------------


def test_same_key_and_body_replays_the_first_submission(client, queue):
    headers = {"Idempotency-Key": "submit-abc-123"}
    first = post_marks(client, 78, 100, headers=headers, student_email="rhea@example.com")
    second = post_marks(client, 78, 100, headers=headers, student_email="rhea@example.com")

    assert first.status_code == 201
    assert second.status_code == 200
    assert second.headers["Idempotent-Replay"] == "true"
    assert second.json()["id"] == first.json()["id"]
    assert second.json()["job_id"] == first.json()["job_id"]

    # One submission, one mail queued.
    assert len(client.get("/api/v1/submissions").json()) == 1
    assert queue.counts()["total"] == 1


def test_same_key_with_different_marks_is_a_conflict(client, queue):
    headers = {"Idempotency-Key": "submit-xyz-789"}
    assert post_marks(client, 78, 100, headers=headers).status_code == 201

    conflict = post_marks(client, 20, 100, headers=headers)
    assert conflict.status_code == 409
    assert "Idempotency-Key" in conflict.json()["detail"]
    assert queue.counts()["total"] == 1


def test_blank_idempotency_key_is_rejected(client):
    response = post_marks(client, 50, 100, headers={"Idempotency-Key": "   "})
    assert response.status_code == 400


def test_without_a_key_every_post_is_a_new_submission(client, queue):
    post_marks(client, 50, 100)
    post_marks(client, 50, 100)
    assert queue.counts()["total"] == 2


def test_key_is_echoed_on_the_submission(client):
    response = post_marks(client, 50, 100, headers={"Idempotency-Key": "k-1"})
    assert response.json()["idempotency_key"] == "k-1"


# -- job status ----------------------------------------------------------


def test_job_status_before_the_worker_runs(client):
    created = post_marks(client, 78, 100).json()
    job = client.get(f"/api/v1/jobs/{created['job_id']}").json()

    assert job["status"] == "pending"
    assert job["attempts"] == 0
    assert job["submission_id"] == created["id"]
    assert job["result"] == "pass"
    assert job["notification"] is None


def test_unknown_job_is_404(client):
    assert client.get("/api/v1/jobs/does-not-exist").status_code == 404


def test_health_and_queue_endpoints(client):
    post_marks(client, 70, 100)

    health = client.get("/health").json()
    assert health["status"] == "ok"
    assert health["pass_mark_percent"] == 40.0
    assert health["mailer"] == "console"
    assert health["queue_pending"] == 1
    assert health["queue_dead_letters"] == 0

    queue_status = client.get("/api/v1/queue").json()
    assert queue_status["counts"]["pending"] == 1
    assert len(queue_status["jobs"]) == 1
    assert queue_status["jobs"][0]["status"] == "pending"
    assert queue_status["dead_letters"] == []

    assert client.get("/api/v1/queue/dead-letters").json() == {"count": 0, "jobs": []}
