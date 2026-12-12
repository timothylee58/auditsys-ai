"""Run against a disposable local Supabase project with both migrations applied."""

import json
import os
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import urlparse
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from supabase import create_client

from app.agents import rag_agent
from app.cite.spans import content_hash, span_id_for
from app.core import database, llm
from app.core.settings import settings
from app.main import app


@pytest.mark.skipif(
    os.environ.get("AUDITSYS_REVIEW_INTEGRATION") != "1",
    reason="requires a disposable local Supabase stack",
)
@pytest.mark.parametrize(
    ("similarity", "finding", "valid"),
    [
        (0.1, "The control requires a second signature on this expense report.", True),
        (
            1.0,
            "The control requires recording the internal document_id on this expense report.",
            False,
        ),
    ],
    ids=["low-confidence", "high-confidence-failed-validation"],
)
def test_two_user_review_boundary(monkeypatch, similarity, finding, valid):
    url = os.environ["API_URL"]
    assert urlparse(url).hostname in {"localhost", "127.0.0.1", "::1"}
    admin = create_client(url, os.environ["SERVICE_ROLE_KEY"])
    monkeypatch.setattr(settings, "supabase_url", url)
    monkeypatch.setattr(settings, "supabase_service_key", os.environ["SERVICE_ROLE_KEY"])
    monkeypatch.setattr(settings, "supabase_jwt_secret", os.environ["JWT_SECRET"])
    monkeypatch.setattr(database, "_async_client", None)
    monkeypatch.setattr(settings, "confidence_threshold", 0.75)
    monkeypatch.setattr(settings, "presidio_enabled", False)
    document_id = str(uuid4())
    draft = f"{finding} [1]"

    # Supply deterministic evidence and a model completion. The graph still
    # computes confidence, parses citations and validates the actual draft.
    async def retrieve(state):
        text_hash = content_hash(finding)
        chunk = {
            "document_id": document_id,
            "span_id": span_id_for(document_id, 1, 0, text_hash),
            "content_hash": text_hash,
            "source": "policy.pdf",
            "page_number": 1,
            "chunk_index": 0,
            "content": finding,
            "score": similarity,
            "similarity": similarity,
        }
        return {**state, "context": {"chunks": [chunk]}}

    model = MagicMock()
    generated = json.dumps({"claims": [{"text": finding, "sources": ["S1"]}]})
    model.chat.completions.create = AsyncMock(
        return_value=SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=generated))]
        )
    )
    monkeypatch.setattr(rag_agent, "retrieve_context", retrieve)
    monkeypatch.setattr(llm, "AsyncAzureOpenAI", lambda **kwargs: model)
    monkeypatch.setattr(rag_agent, "_agent_graph", None)
    monkeypatch.setattr("app.services.query_service._get_cached", AsyncMock(return_value=None))
    monkeypatch.setattr("app.core.rate_limit.enforce_rate_limit", AsyncMock())

    with ExitStack() as cleanup, TestClient(app) as api:
        org_a, org_b = (str(uuid4()) for _ in range(2))
        for org in (org_a, org_b):
            admin.table("organizations").insert({"id": org, "name": "Integration test"}).execute()
            cleanup.callback(
                lambda org=org: admin.table("organizations").delete().eq("id", org).execute()
            )

        def account():
            credentials = {"email": f"{uuid4()}@example.com", "password": str(uuid4())}
            uid = admin.auth.admin.create_user({**credentials, "email_confirm": True}).user.id
            cleanup.callback(admin.auth.admin.delete_user, uid)
            browser = create_client(url, os.environ["ANON_KEY"])
            token = browser.auth.sign_in_with_password(credentials).session.access_token
            return uid, {"Authorization": f"Bearer {token}"}

        owner_id, owner = account()
        reviewer_id, reviewer = account()
        cleanup.callback(
            lambda: admin.table("review_queue").delete().eq("user_id", owner_id).execute()
        )

        missing = api.post("/query", headers=owner, json={"question": "What is the finding?"})
        assert missing.status_code == 403 and draft not in missing.text
        admin.table("organization_members").insert(
            [
                {"user_id": owner_id, "organization_id": org_a, "role": "member"},
                {"user_id": reviewer_id, "organization_id": org_b, "role": "reviewer"},
            ]
        ).execute()

        def submit():
            response = api.post("/query", headers=owner, json={"question": "What is the finding?"})
            assert response.status_code == 202, response.text
            assert response.json()["answer"] is None and draft not in response.text
            if not valid:
                assert response.json()["confidence_score"] == 1.0
            return response.json()["review_item_id"], "/query/status/" + response.json()[
                "session_id"
            ]

        item, poll = submit()
        detail = f"/review-queue/{item}"
        pending = api.get(poll, headers=owner)
        assert pending.json()["status"] == "pending_review"
        assert pending.json()["answer"] is None and finding not in pending.text
        assert api.get(poll, headers=reviewer).json()["status"] == "not_found"
        audit = api.get("/audit-log", headers=owner)
        assert audit.status_code == 200 and finding not in audit.text
        (event,) = audit.json()["entries"]
        assert event["review_item_id"] == item and event["answer"] is None
        assert event["validation_passed"] is valid
        assert bool(event["validation_errors"]) is (not valid)
        assert api.get("/review-queue", headers=owner).status_code == 403
        assert api.get(detail, headers=owner).status_code == 403

        def queue(headers):
            result = api.get("/review-queue", headers=headers)
            assert result.status_code == 200, result.text
            return result.json()

        assert queue(reviewer)["total"] == 0
        assert api.get(detail, headers=reviewer).status_code == 404
        decisions = {
            "approve": {},
            "reject": {"reason": "Incorrect"},
            "override": {
                "corrected_answer": "The verified correction.",
            },
        }
        for action, body in decisions.items():
            assert api.post(f"{detail}/{action}", headers=owner, json=body).status_code == 403
            assert api.post(f"{detail}/{action}", headers=reviewer, json=body).status_code == 404

        # Membership changes apply immediately even with the original bearer token.
        admin.table("organization_members").update({"organization_id": org_a}).eq(
            "user_id", reviewer_id
        ).execute()
        assert queue(reviewer)["items"][0]["id"] == item
        assert api.get(detail, headers=reviewer).json()["draft_answer"] == draft
        admin.table("organization_members").update({"role": "reviewer"}).eq(
            "user_id", owner_id
        ).execute()
        assert queue(owner)["total"] == 0
        assert api.post(f"{detail}/approve", headers=owner).status_code == 404

        for action, body in decisions.items():
            if action != "approve":
                item, poll = submit()
                detail = f"/review-queue/{item}"
            result = api.post(f"{detail}/{action}", headers=reviewer, json=body)
            assert result.status_code == 200, result.text
            assert api.post(f"{detail}/approve", headers=reviewer).status_code == 409
            outcome = api.get(poll, headers=owner).json()
            expected = {"approve": draft, "reject": None, "override": "The verified correction."}
            assert outcome["answer"] == expected[action]
            assert outcome["status"] == ("rejected" if action == "reject" else "answered")
            assert api.get(poll, headers=reviewer).json()["status"] == "not_found"
            events = admin.table("audit_log").select("status").eq("review_item_id", item).execute()
            assert sorted(row["status"] for row in events.data) == [
                "pending_review",
                f"review_{action}",
            ]
