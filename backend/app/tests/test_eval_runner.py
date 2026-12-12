"""Live evaluation must grade fresh, caller-scoped retrievals and protect drafts."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

import pytest

from app.agent import graph
from app.evals import azure_rubric
from app.evals import ragas_runner as runner
from app.services import query_service


@pytest.fixture
def suite(tmp_path):
    items = [
        {
            "id": f"q{i}",
            "question": f"Question {i}?",
            "ground_truth": f"Reference {i}",
            "answer": "STORED ANSWER",
            "contexts": ["STORED CONTEXT"],
        }
        for i in range(2)
    ]
    dataset = tmp_path / "financial.json"
    dataset.write_text(json.dumps({"items": items}))
    config = tmp_path / "config.yaml"
    config.write_text(json.dumps({"baselines": {"faithfulness": 0.8}}))
    return {"dataset_path": dataset, "config_path": config}


@pytest.mark.asyncio
@pytest.mark.parametrize("audit_grade", [False, True], ids=["legacy-rag", "audit-grade"])
async def test_live_eval_grades_current_user_graph_and_saves_only_scores(
    suite, monkeypatch, audit_grade
):
    monkeypatch.setattr(query_service.settings, "audit_grade_pipeline", audit_grade)
    states = [
        {
            "answer": "Fresh private draft",
            "spans": [
                SimpleNamespace(text="Authorized span"),
                SimpleNamespace(text="Uncited span"),
            ],
            "context": {"chunks": [{"content": "Authorized chunk"}]},
            "citations": [
                {
                    "document_id": "a36c92e7-b42f-426c-b240-f965cfd4a59f",
                    "page_number": 3,
                    "excerpt": "Private source excerpt",
                }
            ],
        },
        {"answer": "No evidence", "spans": [], "context": {"chunks": []}, "citations": []},
    ]
    legacy = AsyncMock(side_effect=states)
    audit = AsyncMock(side_effect=states)
    monkeypatch.setattr(query_service, "run_agent", legacy)
    monkeypatch.setattr(graph, "run_audit_agent", audit)

    judge = AsyncMock(
        return_value=json.dumps(
            {"faithfulness": 0.8, "context_recall": 0.6, "answer_relevancy": 1.0}
        )
    )
    monkeypatch.setattr(azure_rubric, "verifier_chat_fn", lambda **kwargs: judge)
    db = Mock()
    monkeypatch.setattr(runner, "get_supabase", lambda: db)
    run_id = "780ff993-d07a-40af-8ed6-4eb402dab29e"
    result = await runner.run_eval_suite(
        **suite, user_id="owner", use_live_agent=True, run_id=run_id
    )

    selected, other = (audit, legacy) if audit_grade else (legacy, audit)
    assert selected.await_args_list == [call(f"Question {i}?", user_id="owner") for i in range(2)]
    other.assert_not_awaited()
    contexts = ["Authorized span", "Uncited span"] if audit_grade else ["Authorized chunk"]
    samples = [json.loads(arg.args[0][1]["content"]) for arg in judge.await_args_list]
    assert samples == [
        {
            "question": "Question 0?",
            "ground_truth": "Reference 0",
            "answer": "Fresh private draft",
            "contexts": contexts,
        },
        {
            "question": "Question 1?",
            "ground_truth": "Reference 1",
            "answer": "No evidence",
            "contexts": [],
        },
    ]
    assert result.mode == "live"
    assert result.pipeline == ("audit-grade" if audit_grade else "legacy-rag")
    assert result.scoring_method == "azure-rubric-v1"
    assert result.scores == {"faithfulness": 0.4, "context_recall": 0.3, "answer_relevancy": 1.0}
    assert result.passed is None and result.baselines == {}
    assert [q["context_count"] for q in result.per_question] == [len(contexts), 0]
    assert [q["citation_count"] for q in result.per_question] == [1, 0]
    assert [q["cited_sources"] for q in result.per_question] == [
        [{"document_id": "a36c92e7-b42f-426c-b240-f965cfd4a59f", "page_number": 3}],
        [],
    ]
    db.table.assert_called_once_with("eval_results")
    upsert = db.table.return_value.upsert
    record = upsert.call_args.args[0]
    assert upsert.call_args.kwargs == {"on_conflict": "id"}
    upsert.return_value.execute.assert_called_once_with()
    assert record["id"] == record["run_id"] == result.run_id == run_id
    assert record["user_id"] == "owner" and record["status"] == "completed"
    assert record["per_question"] == result.per_question and record["scores"] == result.scores
    assert record["scoring_method"] == result.scoring_method and "faithfulness" not in record
    assert all(
        value not in json.dumps(record)
        for value in ["Fresh private draft", "Private source excerpt", *contexts]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("user_id", [None, "", "  "])
async def test_live_eval_requires_user_id_before_any_work(user_id):
    with pytest.raises(ValueError, match="user ID is required"):
        await runner.run_eval_suite(use_live_agent=True, user_id=user_id)


@pytest.mark.asyncio
async def test_precomputed_eval_keeps_ragas_inputs_and_baselines(suite, monkeypatch):
    run_graph = AsyncMock()
    monkeypatch.setattr(runner, "run_rag_pipeline", run_graph)
    scorer = Mock(
        return_value={
            "summary": {"faithfulness": 0.7},
            "per_question": [{"id": "q0"}, {"id": "q1"}],
        }
    )
    monkeypatch.setattr(runner, "_score_with_ragas", scorer)
    persist = Mock()
    monkeypatch.setattr(runner, "_persist_to_supabase", persist)

    result = await runner.run_eval_suite(**suite)
    run_graph.assert_not_awaited()
    rows, metrics = scorer.call_args.args
    assert metrics == ["faithfulness"]
    assert all(
        row["answer"] == "STORED ANSWER" and row["contexts"] == ["STORED CONTEXT"] for row in rows
    )
    assert (
        result.mode == "precomputed" and result.scoring_method == "ragas" and result.passed is False
    )
    assert persist.call_args.args[0]["faithfulness"] == 0.7


@pytest.mark.asyncio
async def test_live_eval_surfaces_persistence_failure(suite, monkeypatch):
    monkeypatch.setattr(runner, "run_rag_pipeline", AsyncMock(return_value={"answer": "Draft"}))
    scores = {metric: 0 for metric in azure_rubric.RUBRICS}
    judge = AsyncMock(return_value=json.dumps(scores))
    monkeypatch.setattr(azure_rubric, "verifier_chat_fn", lambda **kwargs: judge)
    monkeypatch.setattr(runner, "_persist_to_supabase", Mock(side_effect=RuntimeError("DB down")))
    with pytest.raises(RuntimeError, match="DB down"):
        await runner.run_eval_suite(**suite, user_id="owner", use_live_agent=True)


@pytest.mark.asyncio
async def test_live_eval_passes_owner_to_retrieval_inside_compiled_graph(suite, monkeypatch):
    from app.agents import rag_agent
    from app.cite.spans import content_hash, span_id_for
    from app.core import llm

    monkeypatch.setattr(runner.settings, "audit_grade_pipeline", False)
    monkeypatch.setattr(runner.settings, "presidio_enabled", False)
    embed = AsyncMock(side_effect=[[0.1], [0.2]])
    monkeypatch.setattr(rag_agent, "get_embedding", embed)
    retrieval = Mock()
    passage = "The ledger records the inventory adjustment."
    text_hash = content_hash(passage)
    retrieval.rpc.return_value.execute.return_value.data = [
        {
            "content": passage,
            "document_id": "deadbeef",
            "page_number": 1,
            "span_id": span_id_for("deadbeef", 1, 0, text_hash),
            "content_hash": text_hash,
        }
    ]
    monkeypatch.setattr(rag_agent, "get_supabase", lambda: retrieval)
    generated = json.dumps({"claims": [{"text": passage, "sources": ["S1"]}]})
    client = Mock()
    client.chat.completions.create = AsyncMock(
        return_value=SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=generated))]
        )
    )
    monkeypatch.setattr(llm, "AsyncAzureOpenAI", lambda **kwargs: client)
    judge = AsyncMock(return_value=json.dumps({name: 1 for name in azure_rubric.RUBRICS}))
    monkeypatch.setattr(azure_rubric, "verifier_chat_fn", lambda **kwargs: judge)
    monkeypatch.setattr(runner, "_persist_to_supabase", Mock())

    result = await runner.run_eval_suite(**suite, user_id="owner", use_live_agent=True)

    assert retrieval.rpc.call_args_list == [
        call(
            "match_document_chunks",
            {"query_embedding": vector, "match_count": rag_agent.MATCH_COUNT, "user_id": "owner"},
        )
        for vector in ([0.1], [0.2])
    ]
    assert client.chat.completions.create.await_count == 2
    for invocation in judge.await_args_list:
        sample = json.loads(invocation.args[0][1]["content"])
        assert sample["answer"] == f"{passage} [1]"
        assert sample["contexts"] == [passage]
    assert [row["citation_count"] for row in result.per_question] == [1, 1]
