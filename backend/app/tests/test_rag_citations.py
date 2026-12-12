"""Regression coverage for legacy RAG's model-to-source citation contract."""

import json
from unittest.mock import AsyncMock

import pytest

from app.agents import rag_agent
from app.cite.spans import content_hash


def evidence(span_id, doc_id, text):
    return {
        "span_id": span_id,
        "content_hash": content_hash(text),
        "document_id": doc_id,
        "page_number": 1,
        "content": text,
        "similarity": 0.9,
        "score": 0.9,
        "source": "audit.pdf",
    }


@pytest.fixture
def chunks():
    # The old free-text citation marker was identical for these two documents.
    return [
        evidence("expenses", "f00dbabe-0001", "Operating expenses rose by 5 percent."),
        evidence("revenue", "f00dbabe-0002", "Revenue was USD 12.80 million this year."),
    ]


async def synthesise(monkeypatch, chunks, raw):
    model = AsyncMock(return_value=raw)
    monkeypatch.setattr(rag_agent, "main_chat_fn", lambda: model)
    result = await rag_agent.synthesise_answer(
        {"question": "What was the revenue?", "context": {"chunks": chunks}}
    )
    return result, model


@pytest.mark.asyncio
async def test_cites_only_selected_chunk_with_repeated_or_ambiguous_doc_page(chunks, monkeypatch):
    claims = [
        {"text": "Revenue was $12.8m.", "sources": ["S2"]},
        {"text": "This was reported for the current year.", "sources": ["S2", "S2"]},
        {"text": "Unattributed statement", "sources": []},
        {"text": "Unknown source", "sources": ["S999"]},
    ]
    result, model = await synthesise(monkeypatch, chunks, json.dumps({"claims": claims}))

    assert result["answer"] == "Revenue was $12.8m. [1] This was reported for the current year. [1]"
    assert result["citations"] == [
        {
            "index": 1,
            "span_id": "revenue",
            "document_id": "f00dbabe-0002",
            "page_number": 1,
            "similarity": 0.9,
        }
    ]
    model.assert_awaited_once()
    prompt = model.await_args.args[0][-1]["content"]
    assert "[S1] (page 1)\n" + chunks[0]["content"] in prompt
    assert "[S2] (page 1)\n" + chunks[1]["content"] in prompt
    assert "f00dbabe" not in prompt


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raw",
    [
        "Revenue was $12.8m (doc:f00dbabe p.1).",
        json.dumps({"claims": [{"text": "Revenue rose.", "sources": ["S3"]}]}),
        json.dumps({"claims": [{"text": "Revenue rose.", "sources": []}]}),
        json.dumps({"claims": [{"text": 'The filing says "doubled revenue".', "sources": ["S2"]}]}),
        json.dumps(
            {"insufficient_evidence": True, "claims": [{"text": "Revenue rose.", "sources": ["S2"]}]}
        ),
    ],
)
async def test_uncited_or_unusable_response_does_not_credit_retrieved_chunks(chunks, monkeypatch, raw):
    result, model = await synthesise(monkeypatch, chunks, raw)
    assert result["citations"] == [] and result["confidence_score"] == 0.0
    model.assert_awaited_once()


@pytest.mark.asyncio
async def test_corrupted_evidence_is_never_offered_to_the_model(chunks, monkeypatch):
    chunk = {**chunks[0], "content": "Text no longer matches the stored hash"}
    result, model = await synthesise(monkeypatch, [chunk], "")
    model.assert_not_awaited()
    assert result["citations"] == [] and result["confidence_score"] == 0.0
