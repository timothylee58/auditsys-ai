from unittest.mock import AsyncMock

import pytest

from app.services import query_service


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("cached", "confidence", "validation", "released"),
    [
        (False, 0.99, False, False),
        (True, 0.99, False, False),
        (True, 0.99, None, False),  # Cache entry predating validation metadata
        (True, 0.65, True, False),  # Threshold may have changed since caching
        (False, 0.65, True, False),
        (False, 0.99, True, True),
        (True, 0.99, True, True),
    ],
)
async def test_query_release_checks_validation_and_confidence(
    monkeypatch, cached, confidence, validation, released
):
    draft = "Draft audit finding."
    errors = ["Output failed validation"] if validation is False else []
    payload = {"answer": draft, "citations": [], "validation_errors": errors}
    if validation is not None:
        payload["validation_passed"] = validation

    agent = AsyncMock(return_value={**payload, "confidence_score": confidence})
    cache_entry = {**payload, "confidence": confidence} if cached else None
    write_cache = AsyncMock()
    review = AsyncMock(return_value={"id": "review-1"})
    audit = AsyncMock()
    monkeypatch.setattr(query_service.settings, "confidence_threshold", 0.75)
    monkeypatch.setattr(query_service, "run_agent", agent)
    monkeypatch.setattr(query_service, "_get_cached", AsyncMock(return_value=cache_entry))
    monkeypatch.setattr(query_service, "_set_cached", write_cache)
    monkeypatch.setattr(query_service.review_service, "create_review_item", review)
    monkeypatch.setattr(query_service.audit_service, "record_query", audit)

    result = await query_service.run_query("What is the finding?", user_id="requester")
    expected_answer = draft if released else None
    assert result.answer == expected_answer
    assert result.status == ("answered" if released else "pending_review")
    assert audit.await_args.kwargs["answer"] == expected_answer
    assert audit.await_args.kwargs["validation_passed"] is (validation is True)
    assert audit.await_args.kwargs["validation_errors"] == errors
    assert agent.await_count == int(not cached)
    assert write_cache.await_count == int(released and not cached)
    if released:
        review.assert_not_awaited()
    else:
        assert review.await_args.kwargs["draft_answer"] == draft
        assert result.review_item_id == "review-1"


@pytest.mark.asyncio
async def test_old_cached_answer_is_regenerated_with_current_citations(monkeypatch):
    cached = {"answer": "Old answer", "citations": [], "confidence": 0.99, "validation_passed": True}
    read = AsyncMock(return_value=cached)
    write = AsyncMock()
    citation = {"index": 1, "document_id": "doc-1", "page_number": 3}
    fresh = {
        "answer": "Updated answer [1]",
        "citations": [citation],
        "confidence_score": 0.99,
        "validation_passed": True,
    }
    agent = AsyncMock(return_value=fresh)
    monkeypatch.setattr(query_service.settings, "audit_grade_pipeline", False)
    monkeypatch.setattr(query_service, "get_cached_answer", read)
    monkeypatch.setattr(query_service, "set_cached_answer", write)
    monkeypatch.setattr(query_service, "run_agent", agent)
    monkeypatch.setattr(query_service.audit_service, "record_query", AsyncMock())

    result = await query_service.run_query("What changed?", user_id="requester")
    assert result.sources == [citation]
    record = write.await_args.args[2]
    assert record["prompt_version"] == query_service.PROMPT_VERSION
    read.return_value = record
    repeated = await query_service.run_query("What changed?", user_id="requester")
    assert repeated.answer == result.answer and repeated.sources == result.sources
    agent.assert_awaited_once_with("What changed?", user_id="requester")
