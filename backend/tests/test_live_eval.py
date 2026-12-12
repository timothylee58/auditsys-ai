"""A signed-in evaluation with real retrieval, scoring logic and result persistence."""

import json
import os
import re
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import urlparse
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from supabase import create_client

from app.agents import rag_agent
from app.core import database, llm
from app.core.settings import settings
from app.evals import ragas_runner
from app.main import app
from app.services import embedding_service


@pytest.mark.skipif(
    os.environ.get("AUDITSYS_EVAL_INTEGRATION") != "1",
    reason="requires a disposable local Supabase stack",
)
def test_live_eval_scores_only_the_authenticated_owners_evidence(monkeypatch, tmp_path):
    url = os.environ["API_URL"]
    assert urlparse(url).hostname in {"localhost", "127.0.0.1", "::1"}
    db = create_client(url, os.environ["SERVICE_ROLE_KEY"])
    monkeypatch.setattr(settings, "supabase_url", url)
    monkeypatch.setattr(settings, "supabase_service_key", os.environ["SERVICE_ROLE_KEY"])
    monkeypatch.setattr(settings, "supabase_jwt_secret", os.environ["JWT_SECRET"])
    monkeypatch.setattr(settings, "audit_grade_pipeline", False)
    monkeypatch.setattr(settings, "presidio_enabled", False)
    monkeypatch.setattr(database, "_async_client", None)
    monkeypatch.setattr(ragas_runner, "ML_DIR", tmp_path)
    monkeypatch.setattr(rag_agent, "_agent_graph", None)
    monkeypatch.setattr(app.state, "agent_graph", None, raising=False)
    vector = [1.0] + [0.0] * 3071

    with ExitStack() as cleanup, TestClient(app) as api:
        database.get_supabase.cache_clear()
        cleanup.callback(database.get_supabase.cache_clear)

        def account_with_document(label):
            credentials = {"email": f"{uuid4()}@example.com", "password": str(uuid4())}
            user = db.auth.admin.create_user({**credentials, "email_confirm": True}).user
            cleanup.callback(db.auth.admin.delete_user, user.id)
            browser = create_client(url, os.environ["ANON_KEY"])
            token = browser.auth.sign_in_with_password(credentials).session.access_token
            doc_id = str(uuid4())
            passage = f"The {label} internal ledger records adjustment {uuid4().hex}."
            db.table("documents").insert(
                {
                    "id": doc_id,
                    "filename": "ledger.pdf",
                    "content_hash": doc_id,
                    "uploaded_by": user.id,
                    "status": "indexed",
                }
            ).execute()
            cleanup.callback(lambda: db.table("documents").delete().eq("id", doc_id).execute())
            db.table("document_chunks").insert(
                {
                    "document_id": doc_id,
                    "page_number": 1,
                    "chunk_index": 0,
                    "content": passage,
                    "embedding": vector,
                }
            ).execute()
            return user.id, {"Authorization": f"Bearer {token}"}, doc_id, passage

        owner_id, owner, document, evidence = account_with_document("owner")
        other_id, other, _, other_evidence = account_with_document("other")
        # Retrieval returns both owner pages. Only page 1 supports the model's
        # answer, so returning every retrieved passage as a citation must fail.
        unrelated = "Page two lists the office opening hours."
        db.table("document_chunks").insert(
            {
                "document_id": document,
                "page_number": 2,
                "chunk_index": 1,
                "content": unrelated,
                "embedding": vector,
            }
        ).execute()
        monkeypatch.setattr(settings, "admin_user_ids_raw", owner_id)
        cleanup.callback(
            lambda: db.table("eval_results").delete().eq("user_id", owner_id).execute()
        )
        answer = f"{evidence} [1]"
        expected_scores = {"faithfulness": 1.0, "answer_relevancy": 0.5, "context_recall": 0.25}
        dataset = json.loads(ragas_runner.DEFAULT_DATASET_PATH.read_text())["items"]
        unknown_source, unsupported, abstain = (item["question"] for item in dataset[-3:])
        negative_cases = {unknown_source, unsupported, abstain}
        invented = 'The ledger states "a transfer of 98765 dollars".'
        judged_questions = []

        async def completion(*, messages, **kwargs):
            prompt = messages[-1]["content"]
            assert other_evidence not in prompt
            assert kwargs["response_format"] == {"type": "json_object"}
            if prompt.startswith("SOURCES:"):
                # The model supplies source handles, without inline citation prose.
                source = re.search(r"\[(S\d+)\] \(page 1\)\n" + re.escape(evidence), prompt)
                assert source and unrelated in prompt
                question = prompt.split("QUESTION: ")[-1]
                claims = [{"text": evidence, "sources": [source[1]]}]
                if question == unknown_source:
                    claims = [{"text": evidence, "sources": ["S999"]}]
                elif question == unsupported:
                    claims = [{"text": invented, "sources": [source[1]]}]
                elif question == abstain:
                    claims = []
                content = json.dumps({"claims": claims, "insufficient_evidence": not claims})
            else:
                sample = json.loads(prompt)
                assert set(sample["contexts"]) == {evidence, unrelated}
                if sample["question"] in negative_cases:
                    assert all(text not in sample["answer"] for text in ("[1]", invented, evidence))
                else:
                    assert sample["answer"] == answer
                judged_questions.append(sample["question"])
                content = json.dumps(expected_scores)
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=content))]
            )

        azure = MagicMock()
        azure.embeddings.create = AsyncMock(
            return_value=SimpleNamespace(data=[SimpleNamespace(embedding=vector)])
        )
        azure.chat.completions.create = completion
        for module in (embedding_service, llm):
            monkeypatch.setattr(module, "AsyncAzureOpenAI", lambda **kwargs: azure)

        assert api.post("/evals/run", headers=other).status_code == 403
        response = api.post("/evals/run", headers=owner, json={"user_id": other_id})
        assert response.status_code == 202, response.text
        job = response.json()
        assert job["status"] == "queued"
        job_id = job["job_id"]
        poll = api.get(f"/evals/run/{job_id}", headers=owner)
        assert poll.status_code == 200 and poll.json()["status"] == "completed", poll.text
        result = poll.json()["result"]
        assert result["mode"] == "live" and result["pipeline"] == "legacy-rag"
        assert result["scoring_method"] == "azure-rubric-v1" and result["scores"] == expected_scores
        assert judged_questions == [item["question"] for item in dataset]
        assert [row["id"] for row in result["per_question"]] == [item["id"] for item in dataset]
        for row in result["per_question"]:
            assert row["context_count"] == 2
            expected = (
                []
                if row["question"] in negative_cases
                else [{"document_id": document, "page_number": 1}]
            )
            assert row["cited_sources"] == expected
            assert row["citation_count"] == len(expected)

        (saved,) = db.table("eval_results").select("*").eq("run_id", job_id).execute().data
        assert (
            saved["id"] == job_id
            and saved["user_id"] == owner_id
            and saved["status"] == "completed"
        )
        assert (
            saved["scores"] == expected_scores and saved["per_question"] == result["per_question"]
        )
        for private_text in (answer, evidence, unrelated, other_evidence):
            assert private_text not in json.dumps(saved)
        assert api.get(f"/evals/results/{job_id}", headers=owner).json() == saved
        assert api.get(f"/evals/results/{job_id}", headers=other).status_code == 404
        assert api.get(f"/evals/run/{job_id}", headers=other).status_code == 404
        assert job_id not in api.get("/evals/results", headers=other).text
