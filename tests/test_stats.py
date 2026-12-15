"""The statistics endpoint, and the summary it is built on."""

from __future__ import annotations


def post_marks(client, obtained, total, **extra):
    payload = {"obtained_marks": obtained, "total_marks": total, **extra}
    return client.post("/api/v1/submissions", json=payload)


def test_stats_are_in_the_openapi_schema(client):
    spec = client.get("/openapi.json").json()
    assert "/api/v1/stats" in spec["paths"]
    assert "get" in spec["paths"]["/api/v1/stats"]
    assert "pass_rate_percent" in spec["components"]["schemas"]["StatsRead"]["properties"]


def test_empty_database_gives_zeros_and_no_extremes(client):
    stats = client.get("/api/v1/stats").json()
    assert stats == {
        "total_submissions": 0,
        "passes": 0,
        "fails": 0,
        "pass_rate_percent": 0.0,
        "average_percentage": 0.0,
        "highest_percentage": None,
        "lowest_percentage": None,
        "pass_mark_percent": 40.0,
    }


def test_stats_count_passes_and_fails(client):
    post_marks(client, 90, 100)
    post_marks(client, 30, 100)
    post_marks(client, 60, 100)

    stats = client.get("/api/v1/stats").json()
    assert stats["total_submissions"] == 3
    assert stats["passes"] == 2
    assert stats["fails"] == 1
    assert stats["pass_rate_percent"] == 66.67
    assert stats["average_percentage"] == 60.0
    assert stats["highest_percentage"] == 90.0
    assert stats["lowest_percentage"] == 30.0


def test_average_and_pass_rate_are_rounded_to_two_decimals(client):
    # 1/3 -> 33.33% and 2/7 -> 28.57%; their mean is exactly 30.95%.
    post_marks(client, 1, 3)
    post_marks(client, 2, 7)

    stats = client.get("/api/v1/stats").json()
    assert stats["passes"] == 0
    assert stats["fails"] == 2
    assert stats["pass_rate_percent"] == 0.0
    assert stats["average_percentage"] == 30.95


def test_pass_rate_is_rounded_not_truncated(client):
    # One pass in three is 33.333...%, which must read as 33.33.
    post_marks(client, 80, 100)
    post_marks(client, 20, 100)
    post_marks(client, 10, 100)

    assert client.get("/api/v1/stats").json()["pass_rate_percent"] == 33.33


def test_stats_follow_the_pass_mark_in_force(tmp_path):
    from fastapi.testclient import TestClient

    from app.config import Settings
    from app.web import create_app

    settings = Settings(
        database_url=f"sqlite:///{tmp_path / 'strict.db'}",
        queue_file=tmp_path / "queue.json",
        pass_mark_percent=70.0,
    )
    with TestClient(create_app(settings)) as strict_client:
        post_marks(strict_client, 65, 100)
        stats = strict_client.get("/api/v1/stats").json()

    assert stats["pass_mark_percent"] == 70.0
    assert stats["passes"] == 0
    assert stats["fails"] == 1


def test_summarise_reads_the_stored_rows(client):
    from app.stats import summarise

    post_marks(client, 50, 100)

    with client.app.state.session_factory() as session:
        summary = summarise(session)

    assert summary.total_submissions == 1
    assert summary.passes == 1
    assert summary.fails == 0
    assert summary.average_percentage == 50.0
