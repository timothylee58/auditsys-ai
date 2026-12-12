"""Organization-scoped review operations and requester-only status polling."""

from typing import Any

from fastapi import HTTPException
from postgrest.exceptions import APIError

from app.core.database import get_async_supabase
from app.schemas.review import ReviewItem, ReviewItemList, ReviewOverrideRequest


async def _execute(request):
    try:
        return await request.execute()
    except APIError as exc:
        # Only translate the deliberate permission/state errors from the migration.
        if exc.code in {"PT403", "PT404", "PT409"}:
            raise HTTPException(status_code=int(exc.code[2:]), detail=exc.message) from exc
        raise


async def get_pending_reviews(
    reviewer_user_id: str, page: int = 1, page_size: int = 20
) -> ReviewItemList:
    client = await get_async_supabase()
    offset = (page - 1) * page_size
    response = await _execute(
        client.rpc("visible_review_items", {"actor": reviewer_user_id}, count="exact")
        .eq("status", "pending")
        .order("created_at")
        .order("id")
        .range(offset, offset + page_size - 1)
    )
    total = response.count or 0
    return ReviewItemList(
        items=response.data,
        total=total,
        page=page,
        page_size=page_size,
        has_next=offset + page_size < total,
    )


async def get_review_item(item_id: str, reviewer_user_id: str) -> ReviewItem | None:
    client = await get_async_supabase()
    result = await _execute(
        client.rpc("visible_review_items", {"actor": reviewer_user_id}).eq("id", item_id)
    )
    return ReviewItem(**result.data[0]) if result.data else None


async def _decide(
    item_id: str,
    reviewer_user_id: str,
    decision: str,
    *,
    notes: str | None = None,
    corrected_answer: str | None = None,
) -> ReviewItem:
    client = await get_async_supabase()
    result = await _execute(
        client.rpc(
            "decide_review_item",
            {
                "actor": reviewer_user_id,
                "item": item_id,
                "decision": decision,
                "notes": notes,
                "corrected_answer": corrected_answer,
            },
        )
    )
    return ReviewItem(**result.data[0])


async def approve_review_item(item_id: str, reviewer_user_id: str) -> ReviewItem:
    return await _decide(item_id, reviewer_user_id, "approve")


async def reject_review_item(
    item_id: str, reviewer_user_id: str, rejection_reason: str
) -> ReviewItem:
    return await _decide(item_id, reviewer_user_id, "reject", notes=rejection_reason)


async def override_review_item(
    item_id: str, reviewer_user_id: str, request: ReviewOverrideRequest
) -> ReviewItem:
    return await _decide(
        item_id,
        reviewer_user_id,
        "override",
        notes=request.notes,
        corrected_answer=request.corrected_answer,
    )


async def get_query_status(
    session_id: str,
    user_id: str,
) -> dict[str, Any]:
    """
    Called by frontend polling GET /query/status/{session_id}.
    Returns current status + answer if approved/overridden.
    """
    supabase = await get_async_supabase()

    response = await (
        supabase.table("review_queue")
        .select("status,draft_answer,override_answer,reviewer_notes")
        .eq("session_id", session_id)
        .eq("user_id", user_id)
        .order("created_at", desc=True)
        .limit(1)
        .execute()
    )

    if not response.data:
        return {"status": "not_found"}

    item = response.data[0]
    status = item["status"]

    if status == "approved":
        return {
            "status": "answered",
            "answer": item["draft_answer"],
            "review_note": "Answer verified by compliance reviewer.",
        }
    elif status == "overridden":
        return {
            "status": "answered",
            "answer": item["override_answer"],
            "review_note": "Answer provided by compliance reviewer.",
        }
    elif status == "rejected":
        return {
            "status": "rejected",
            "answer": None,
            "review_note": item.get("reviewer_notes", "Answer could not be verified."),
        }
    else:
        return {"status": "pending_review"}


async def create_review_item(
    *,
    session_id: str,
    user_id: str,
    query: str,
    draft_answer: str,
    citations: list[dict],
    confidence_score: float,
) -> dict[str, Any]:
    """Legacy wrapper: creates a review item and returns the raw row dict."""
    supabase = await get_async_supabase()
    row = {
        "session_id": session_id,
        "user_id": user_id,
        "query": query,
        "draft_answer": draft_answer,
        "citations": citations,
        "confidence_score": confidence_score,
        "status": "pending",
    }
    response = await _execute(supabase.table("review_queue").insert(row))
    return response.data[0]
