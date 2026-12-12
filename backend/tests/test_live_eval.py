"""Grade signed-in live evaluations against a known document and page in local Supabase."""

import hashlib
import json
import os
import re
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import MagicMock
from urllib.parse import urlparse
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from pypdf import PdfReader
from supabase import create_client

from app.agents import rag_agent
from app.core import database, llm
from app.core.settings import settings
from app.evals import ragas_runner
from app.main import app
from app.services import embedding_service

PAGE_COUNT = 20
RUBRIC_SCORES = {"faithfulness": 1.0, "answer_relevancy": 1.0, "context_recall": 1.0}


def _page_vector(page):
    # Equal page numbers match; distinct pages have negative cosine similarity
    # and are excluded by the real match_document_chunks RPC's zero threshold.
    values = [-1 / (PAGE_COUNT - 1)] * PAGE_COUNT
    values[page - 1] = 1.0
    return values + [0.0] * (3072 - PAGE_COUNT)


def _sign_in(db, url, cleanup):
    credentials = {"email": f"{uuid4()}@example.com", "password": str(uuid4())}
    user = db.auth.admin.create_user({**credentials, "email_confirm": True}).user
    cleanup.callback(db.auth.admin.delete_user, user.id)
    client = create_client(url, os.environ["ANON_KEY"])
    token = client.auth.sign_in_with_password(credentials).session.access_token
    return user.id, {"Authorization": f"Bearer {token}"}


def _index_pages(db, cleanup, owner_id, document_hash, pages):
    doc_id = str(uuid4())
    db.table("documents").insert(
        {
            "id": doc_id,
            "filename": "ledger.pdf",
            "content_hash": document_hash,
            "uploaded_by": owner_id,
            "status": "indexed",
        }
    ).execute()
    cleanup.callback(lambda: db.table("documents").delete().eq("id", doc_id).execute())
    db.table("document_chunks").insert(
        [
            {
                "document_id": doc_id,
                "page_number": page,
                "chunk_index": page - 1,
                "content": content,
                "embedding": _page_vector(page),
            }
            for page, content in pages.items()
        ]
    ).execute()
    return doc_id


@pytest.mark.skipif(
    os.environ.get("AUDITSYS_EVAL_INTEGRATION") != "1",
    reason="requires a disposable local Supabase stack",
)
@pytest.mark.parametrize(
    ("scenario", "expected_hits", "should_pass"),
    [("correct", 20, True), ("wrong_document", 19, False), ("invalid_or_missing", 17, False)],
)
def test_live_eval_expected_page_gate(monkeypatch, tmp_path, scenario, expected_hits, should_pass):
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
    # Keep intentionally failing evaluation reports local to the test.
    summary_file = tmp_path / "step-summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary_file))
    monkeypatch.setattr(rag_agent, "_agent_graph", None)
    monkeypatch.setattr(app.state, "agent_graph", None, raising=False)

    dataset = json.loads(ragas_runner.DEFAULT_DATASET_PATH.read_text())
    fixture = ragas_runner.DEFAULT_DATASET_PATH.with_name("amber-finch-financial-qa-v1.pdf")
    fixture_hash = hashlib.sha256(fixture.read_bytes()).hexdigest()
    assert fixture_hash == dataset["expected_document_sha256"]
    pages = {
        page: pdf_page.extract_text().strip()
        for page, pdf_page in enumerate(PdfReader(fixture).pages, start=1)
    }
    questions = {}
    for page, item in enumerate(dataset["items"], start=1):
        assert item["id"] == f"faq_{page:03}" and item["expected_page"] == page
        questions[item["question"]] = page
    assert len(questions) == len(pages) == PAGE_COUNT

    with ExitStack() as cleanup, TestClient(app) as api:
        database.get_supabase.cache_clear()
        cleanup.callback(database.get_supabase.cache_clear)
        owner_id, owner = _sign_in(db, url, cleanup)
        other_id, other = _sign_in(db, url, cleanup)
        other_secret = f"Private ledger entry {uuid4().hex}."
        _index_pages(db, cleanup, other_id, str(uuid4()), {1: other_secret})
        document = _index_pages(db, cleanup, owner_id, fixture_hash, pages)
        distractors = {page: f"Unrelated inventory receipt number {uuid4().hex}." for page in pages}
        distractor_doc = _index_pages(db, cleanup, owner_id, str(uuid4()), distractors)
        monkeypatch.setattr(settings, "admin_user_ids_raw", owner_id)
        cleanup.callback(
            lambda: db.table("eval_results").delete().eq("user_id", owner_id).execute()
        )

        async def embed(*, input, **_kwargs):
            vector = _page_vector(questions[input])
            return SimpleNamespace(data=[SimpleNamespace(embedding=vector)])

        judged_questions = []
        invented = 'The ledger states "a transfer of 98765 dollars".'

        async def completion(*, messages, **kwargs):
            prompt = messages[-1]["content"]
            assert other_secret not in prompt
            assert kwargs["response_format"] == {"type": "json_object"}
            if prompt.startswith("SOURCES:"):
                page = questions[prompt.split("QUESTION: ")[-1]]
                evidence = pages[page]
                if scenario == "wrong_document" and page == PAGE_COUNT:
                    evidence = distractors[page]
                match = re.search(rf"\[(S\d+)\] \(page {page}\)\n" + re.escape(evidence), prompt)
                assert match and distractors[page] in prompt
                claims = [{"text": evidence, "sources": [match[1]]}]
                if scenario == "invalid_or_missing":
                    if page == 18:
                        claims[0]["sources"] = ["S999"]
                    elif page == 19:
                        claims[0]["text"] = invented
                    elif page == 20:
                        claims = []
                content = json.dumps({"claims": claims, "insufficient_evidence": not claims})
            else:
                sample = json.loads(prompt)
                page = questions[sample["question"]]
                assert set(sample["contexts"]) == {pages[page], distractors[page]}
                if scenario == "invalid_or_missing" and page >= 18:
                    assert all(
                        text not in sample["answer"] for text in ("[1]", invented, pages[page])
                    )
                elif scenario == "wrong_document" and page == PAGE_COUNT:
                    assert sample["answer"] == f"{distractors[page]} [1]"
                else:
                    assert sample["answer"] == f"{pages[page]} [1]"
                judged_questions.append(sample["question"])
                content = json.dumps(RUBRIC_SCORES)
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=content))]
            )

        azure = MagicMock()
        azure.embeddings.create = embed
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
        assert result["scoring_method"] == "azure-rubric-v1"
        assert result["baselines"]["expected_page_coverage"] == 1.0
        assert result["scores"] == {
            **RUBRIC_SCORES,
            "expected_page_coverage": expected_hits / PAGE_COUNT,
        }
        assert result["passed"] is should_pass
        if not should_pass:
            assert "expected_page_coverage" in summary_file.read_text()
        assert judged_questions == list(questions)
        assert [row["id"] for row in result["per_question"]] == [
            item["id"] for item in dataset["items"]
        ]
        for row in result["per_question"]:
            page = questions[row["question"]]
            hit = page <= expected_hits
            expected_sources = [{"document_id": document, "page_number": page}]
            if not hit:
                expected_sources = (
                    [{"document_id": distractor_doc, "page_number": page}]
                    if scenario == "wrong_document"
                    else []
                )
            assert row["context_count"] == 2
            assert row["expected_document_id"] == document and row["expected_page"] == page
            assert row["expected_page_hit"] is hit
            assert row["cited_sources"] == expected_sources and row["citation_count"] == len(
                expected_sources
            )

        (saved,) = db.table("eval_results").select("*").eq("run_id", job_id).execute().data
        assert (
            saved["id"] == job_id
            and saved["user_id"] == owner_id
            and saved["status"] == "completed"
        )
        assert saved["passed"] is should_pass
        for field in ("scores", "baselines", "per_question"):
            assert saved[field] == result[field]
        stored = json.dumps(saved)
        for text in [other_secret, invented, *pages.values(), *distractors.values()]:
            assert json.dumps(text)[1:-1] not in stored
        assert api.get(f"/evals/results/{job_id}", headers=owner).json() == saved
        assert api.get(f"/evals/results/{job_id}", headers=other).status_code == 404
        assert api.get(f"/evals/run/{job_id}", headers=other).status_code == 404
        assert job_id not in api.get("/evals/results", headers=other).text
