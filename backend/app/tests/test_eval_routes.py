"""API contracts for authenticated live runs and private result reads."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.api.routes import evals
from app.core.auth import CurrentUser, get_current_user
from app.core.settings import settings
from app.main import app


@pytest.fixture
def api(monkeypatch):
    owner = str(uuid4())
    monkeypatch.setattr(settings, "admin_user_ids_raw", owner)
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: CurrentUser(owner))
    db = MagicMock()
    query = db.table.return_value
    for method in ("insert", "update", "select", "eq", "is_", "in_", "or_", "order", "limit"):
        getattr(query, method).return_value = query
    query.execute = AsyncMock(return_value=SimpleNamespace(data=[]))
    monkeypatch.setattr(evals, "get_async_supabase", AsyncMock(return_value=db))
    return TestClient(app), owner, query


def test_live_job_uses_authenticated_identity_and_persists_job_id(api, monkeypatch):
    client, owner, query = api
    runner = AsyncMock()
    monkeypatch.setattr(evals, "run_eval_suite", runner)

    response = client.post("/evals/run", json={"user_id": str(uuid4()), "use_live_agent": False})

    assert response.status_code == 202
    job = response.json()
    row = query.insert.call_args.args[0]
    assert row["id"] == row["run_id"] == job["job_id"]
    assert row["status"] == job["status"] == "queued"
    assert row["user_id"] == owner and row["mode"] == "live"
    runner.assert_awaited_once_with(run_id=job["job_id"], user_id=owner, use_live_agent=True)
    query.update.assert_called_once_with({"status": "running"})


def test_non_admin_cannot_schedule_a_run(api, monkeypatch):
    client, _, query = api
    monkeypatch.setattr(settings, "admin_user_ids_raw", "")
    assert client.post("/evals/run").status_code == 403
    query.insert.assert_not_called()


def test_job_poll_and_details_scope_live_rows_to_owner(api):
    client, owner, query = api
    run_id = str(uuid4())
    assert client.get(f"/evals/run/{run_id}").status_code == 404
    query.eq.assert_has_calls([call("run_id", run_id), call("user_id", owner)])
    query.eq.reset_mock()

    # Only unowned aggregate rows may be returned as the legacy fallback.
    assert client.get(f"/evals/results/{run_id}").status_code == 404
    query.eq.assert_has_calls([call("run_id", run_id), call("user_id", owner)])
    query.is_.assert_called_once_with("user_id", "null")
    assert "per_question" not in query.select.call_args.args[0]

    assert client.get("/evals/results").status_code == 200
    query.or_.assert_called_once_with(f"user_id.eq.{owner},user_id.is.null")
    assert "per_question" not in query.select.call_args.args[0]


def test_failed_job_records_status_without_exposing_provider_error(api, monkeypatch):
    client, _, query = api
    monkeypatch.setattr(
        evals, "run_eval_suite", AsyncMock(side_effect=RuntimeError("private evidence"))
    )
    job = client.post("/evals/run").json()
    query.update.assert_any_call({"status": "failed"})
    query.execute.return_value = SimpleNamespace(data=[{"status": "failed"}])
    response = client.get(f"/evals/run/{job['job_id']}")
    assert response.status_code == 200 and response.json()["status"] == "failed"
    assert "private evidence" not in response.text
