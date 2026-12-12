"""LangGraph RAG agent: retrieve -> synthesise -> validate."""
from __future__ import annotations

from typing import Any, TypedDict

from loguru import logger

from app.cite.claims import ClaimParseError, SpanIndex, generate_claims, render_answer
from app.cite.spans import spans_from_rows
from app.cite.verify import Verdict, precheck
from app.core.database import get_supabase
from app.core.llm import main_chat_fn
from app.core.settings import settings
from app.guardrails.confidence_gate import confidence_gate, score_confidence
from app.guardrails.input import neutralize_retrieved_text
from app.guardrails.output_validator import validate_output
from app.guardrails.pii_detector import scan_pii
from app.services.embedding_service import get_embedding

MATCH_COUNT = 6
PROMPT_VERSION = "rag-agent-v2"


class AgentState(TypedDict, total=False):
    question: str
    user_id: str | None
    context: dict[str, Any]
    answer: str
    citations: list[dict]
    confidence_score: float
    error: str | None
    validation_passed: bool
    validation_errors: list[str]
    pii_detected: bool


async def retrieve_context(state: AgentState) -> AgentState:
    """pgvector similarity search node, strictly scoped to the caller."""
    question = state["question"]
    user_id = state.get("user_id")
    logger.info("node=retrieve_context question_len={}", len(question))

    if not user_id:
        # Defense in depth: the RPC accepts a null user_id (which would
        # search every tenant's documents). Never allow an unscoped search.
        logger.warning("retrieve_context_blocked user_id=missing")
        return {**state, "context": {"chunks": []}}

    try:
        query_embedding = await get_embedding(question)
        client = get_supabase()
        result = client.rpc(
            "match_document_chunks",
            {
                "query_embedding": query_embedding,
                "match_count": MATCH_COUNT,
                "user_id": user_id,
            },
        ).execute()
        chunks = result.data or []
    except Exception as exc:  # noqa: BLE001 - retrieval failure degrades gracefully
        logger.error("retrieve_context_failed error={}", exc)
        chunks = []

    return {**state, "context": {"chunks": chunks}}


def _uncited(state: AgentState, answer: str) -> AgentState:
    return {**state, "answer": answer, "citations": [], "confidence_score": 0.0}


async def synthesise_answer(state: AgentState) -> AgentState:
    """Generate structured claims and bind their source labels to this retrieval."""
    logger.info("node=synthesise_answer")
    chunks = state.get("context", {}).get("chunks", [])
    index = SpanIndex.from_spans(spans_from_rows(chunks))
    if not index.spans:
        return _uncited(
            state,
            "No grounded evidence was found in the indexed documents for this "
            "question. Upload relevant documents or rephrase the query.",
        )

    try:
        parsed = await generate_claims(
            state["question"],
            index,
            main_chat_fn(),
            transform=lambda text: neutralize_retrieved_text(text)[0],
            retries=0,
            abstain_on_conflict=True,
        )
    except ClaimParseError:
        logger.warning("rag_citations_unparseable")
        return _uncited(state, "The answer could not be produced with verifiable citations.")
    if parsed.insufficient_evidence:
        return _uncited(state, "The retrieved passages do not contain enough evidence to answer.")

    # The parser already discards claims with missing or unknown source labels.
    # Check direct quotations in the selected passages without imposing a
    # particular numeric format on paraphrases (e.g. $12.80m vs $12.8m).
    text_by_id = {span.span_id: span.text for span in index.spans}
    claims = []
    for claim in parsed.claims:
        cited_texts = [text_by_id[sid] for sid in claim.span_ids]
        verdict = precheck(claim, cited_texts, strict_numbers=False)
        if verdict is None or verdict.verdict != Verdict.UNSUPPORTED:
            claims.append(claim)
    if not claims:
        return _uncited(state, "No statement in the answer could be attributed to the evidence.")

    answer, references, _ = render_answer(claims, index, excerpt_chars=0)
    rows = {row["span_id"]: row for row in chunks if row.get("span_id")}
    cited_chunks = [rows[ref["span_id"]] for ref in references]
    confidence_score = await score_confidence(answer, chunks, cited_chunks)
    citations = [
        {
            "index": ref["index"],
            "span_id": ref["span_id"],
            "document_id": ref["document_id"],
            "page_number": ref["page_number"],
            "similarity": chunk.get("similarity"),
        }
        for ref, chunk in zip(references, cited_chunks, strict=True)
    ]
    return {**state, "answer": answer, "citations": citations, "confidence_score": confidence_score}


async def validate_output_node(state: AgentState) -> AgentState:
    """Guardrails node: schema-leak/injection validation, then PII scan."""
    logger.info("node=validate_output")
    answer = state.get("answer", "")

    validation = await validate_output(answer)
    cleaned = validation.cleaned_text or answer

    pii = await scan_pii(cleaned)
    if pii.has_pii:
        cleaned = pii.anonymised_text

    if not validation.passed:
        logger.warning("output_validation_failed errors={}", validation.errors)

    return {
        **state,
        "answer": cleaned,
        "validation_passed": validation.passed,
        "validation_errors": validation.errors,
        "pii_detected": pii.has_pii,
    }


def build_graph():
    """Build LangGraph pipeline. Call once at startup."""
    from langgraph.graph import END, StateGraph

    graph = StateGraph(AgentState)
    graph.add_node("retrieve_context", retrieve_context)
    graph.add_node("synthesise_answer", synthesise_answer)
    graph.add_node("validate_output", validate_output_node)

    graph.set_entry_point("retrieve_context")
    graph.add_edge("retrieve_context", "synthesise_answer")
    graph.add_edge("synthesise_answer", "validate_output")
    graph.add_edge("validate_output", END)

    return graph.compile()


_agent_graph = None


def get_agent_graph():
    """Singleton accessor — build the compiled graph once and reuse it."""
    global _agent_graph
    if _agent_graph is None:
        _agent_graph = build_graph()
    return _agent_graph


async def run_agent(question: str, *, user_id: str) -> AgentState:
    """Run the RAG graph scoped to a user's documents.

    ``user_id`` is mandatory: the retrieval node passes it to the
    match_document_chunks RPC so only the caller's documents are searched.
    """
    graph = get_agent_graph()
    result = await graph.ainvoke({"question": question, "user_id": user_id})
    passes_gate = confidence_gate(result.get("confidence_score", 0.0), settings.confidence_threshold)
    return {**result, "passes_confidence_gate": passes_gate}
