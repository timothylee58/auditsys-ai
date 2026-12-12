"""Tests for the human-in-the-loop review service (Feature 5)."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.schemas.review import (
    ReviewItem,
    ReviewItemList,
    ReviewOverrideRequest,
)
from app.services import review_service

# -- Helpers -------------------------------------------------------------------


def _make_chain_mock(response_data=None, response_count=None):
    """
    Build a mock that supports Supabase's chained-method pattern.
    Each method returns the same mock so .table().select().eq()... works,
    and .execute() returns an AsyncMock with the specified response.
    """
    mock = MagicMock()
    execute_response = MagicMock()
    execute_response.data = response_data
    execute_response.count = response_count

    mock.execute = AsyncMock(return_value=execute_response)

    for method in (
        "table", "rpc", "select", "insert", "update", "delete",
        "eq", "neq", "gte", "lte", "gt", "lt",
        "order", "range", "limit", "single",
    ):
        getattr(mock, method).return_value = mock

    return mock


def _sample_review_row(
    item_id: str = "item-1",
    status: str = "pending",
) -> dict:
    return {
        "id": item_id,
        "session_id": "session-1",
        "user_id": "user-1",
        "query": "What is the compliance rule?",
        "draft_answer": "The rule states...",
        "citations": [{"source": "policy.pdf", "page": 5}],
        "confidence_score": 0.4,
        "status": status,
        "reviewer_id": None,
        "reviewed_at": None,
        "reviewer_action": None,
        "override_answer": None,
        "reviewer_notes": None,
        "created_at": datetime.now(UTC).isoformat(),
    }


# -- Tests: get_pending_reviews -------------------------------------------------


@pytest.mark.asyncio
async def test_get_pending_reviews_returns_list():
    rows = [_sample_review_row("item-1"), _sample_review_row("item-2")]
    chain = _make_chain_mock(response_data=rows, response_count=2)

    with patch("app.services.review_service.get_async_supabase", new=AsyncMock(return_value=chain)):
        result = await review_service.get_pending_reviews(
            reviewer_user_id="reviewer-1",
            page=1,
            page_size=20,
        )

    assert isinstance(result, ReviewItemList)
    assert result.total == 2
    assert result.page == 1
    assert result.has_next is False
    assert len(result.items) == 2
    assert all(isinstance(item, ReviewItem) for item in result.items)


@pytest.mark.asyncio
async def test_get_pending_reviews_empty():
    chain = _make_chain_mock(response_data=[], response_count=0)

    with patch("app.services.review_service.get_async_supabase", new=AsyncMock(return_value=chain)):
        result = await review_service.get_pending_reviews(
            reviewer_user_id="reviewer-1",
        )

    assert result.total == 0
    assert result.items == []
    assert result.has_next is False


# -- Tests: get_review_item -----------------------------------------------------


@pytest.mark.asyncio
async def test_get_review_item_found():
    row = _sample_review_row("item-1")
    chain = _make_chain_mock(response_data=[row])

    with patch("app.services.review_service.get_async_supabase", new=AsyncMock(return_value=chain)):
        result = await review_service.get_review_item("item-1", "reviewer-1")

    assert result is not None
    assert isinstance(result, ReviewItem)
    assert result.id == "item-1"


@pytest.mark.asyncio
async def test_get_review_item_not_found():
    chain = _make_chain_mock(response_data=None)

    with patch("app.services.review_service.get_async_supabase", new=AsyncMock(return_value=chain)):
        result = await review_service.get_review_item("nonexistent", "reviewer-1")

    assert result is None


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["approve", "reject", "override"])
async def test_decision_uses_authenticated_actor(decision):
    chain = _make_chain_mock(response_data=[_sample_review_row()])
    with patch("app.services.review_service.get_async_supabase", new=AsyncMock(return_value=chain)):
        if decision == "approve":
            await review_service.approve_review_item("item-1", "reviewer-1")
        elif decision == "reject":
            await review_service.reject_review_item("item-1", "reviewer-1", "Incorrect")
        else:
            await review_service.override_review_item(
                "item-1", "reviewer-1", ReviewOverrideRequest(corrected_answer="Corrected answer")
            )
    chain.rpc.assert_called_once_with("decide_review_item", {
        "actor": "reviewer-1", "item": "item-1", "decision": decision,
        "notes": "Incorrect" if decision == "reject" else None,
        "corrected_answer": "Corrected answer" if decision == "override" else None,
    })


# -- Tests: get_query_status -----------------------------------------------------


@pytest.mark.asyncio
async def test_get_query_status_approved():
    row = {
        "status": "approved",
        "draft_answer": "The approved answer",
        "override_answer": None,
        "reviewer_notes": None,
    }
    chain = _make_chain_mock(response_data=[row])

    with patch("app.services.review_service.get_async_supabase", new=AsyncMock(return_value=chain)):
        result = await review_service.get_query_status("session-1", "user-1")

    assert result["status"] == "answered"
    assert result["answer"] == "The approved answer"


@pytest.mark.asyncio
async def test_get_query_status_overridden():
    row = {
        "status": "overridden",
        "draft_answer": "Original draft",
        "override_answer": "Corrected answer",
        "reviewer_notes": "Fixed",
    }
    chain = _make_chain_mock(response_data=[row])

    with patch("app.services.review_service.get_async_supabase", new=AsyncMock(return_value=chain)):
        result = await review_service.get_query_status("session-1", "user-1")

    assert result["status"] == "answered"
    assert result["answer"] == "Corrected answer"
    assert result["review_note"] == "Answer provided by compliance reviewer."


@pytest.mark.asyncio
async def test_get_query_status_rejected():
    row = {
        "status": "rejected",
        "draft_answer": "Bad answer",
        "override_answer": None,
        "reviewer_notes": "Inaccurate",
    }
    chain = _make_chain_mock(response_data=[row])

    with patch("app.services.review_service.get_async_supabase", new=AsyncMock(return_value=chain)):
        result = await review_service.get_query_status("session-1", "user-1")

    assert result["status"] == "rejected"
    assert result["answer"] is None
    assert result["review_note"] == "Inaccurate"


@pytest.mark.asyncio
async def test_get_query_status_pending():
    row = {
        "status": "pending",
        "draft_answer": "Waiting for review",
        "override_answer": None,
        "reviewer_notes": None,
    }
    chain = _make_chain_mock(response_data=[row])

    with patch("app.services.review_service.get_async_supabase", new=AsyncMock(return_value=chain)):
        result = await review_service.get_query_status("session-1", "user-1")

    assert result["status"] == "pending_review"


@pytest.mark.asyncio
async def test_get_query_status_not_found():
    chain = _make_chain_mock(response_data=[])

    with patch("app.services.review_service.get_async_supabase", new=AsyncMock(return_value=chain)):
        result = await review_service.get_query_status("session-x", "user-x")

    assert result["status"] == "not_found"
