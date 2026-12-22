"""
Unit tests for InvestigationOrchestrator and end-to-end multi-agent flow.
"""
import pytest
from unittest.mock import AsyncMock, MagicMock

from backend.agent.investigation.orchestrator import InvestigationOrchestrator
from backend.agent.investigation.planner import MainInvestigationPlanner
from backend.agent.investigation.schemas import (
    EvidenceCard,
    FindingType,
    InvestigationSubtask,
    PlannerEvaluationResult,
    SubtaskStatus,
    WorkerTaskResult,
)
from backend.agent.investigation.worker import LocalInvestigationWorker
from backend.agent.loop.contracts import StopReason


@pytest.mark.asyncio
async def test_investigation_orchestrator_runs_end_to_end():
    # 1. Mock Planner
    mock_planner = MagicMock(spec=MainInvestigationPlanner)
    mock_planner.create_plan = AsyncMock(return_value=[
        InvestigationSubtask(
            id="t1",
            title="Inspect auth tokens",
            description="Find token generation",
        ),
        InvestigationSubtask(
            id="t2",
            title="Inspect token storage",
            description="Find session tables",
            dependencies=["t1"],
        ),
    ])
    mock_planner.evaluate_evidence = AsyncMock(
        return_value=PlannerEvaluationResult(
            sufficient=True,
            reasoning="Token generation and storage tables are both verified.",
            additional_tasks=[],
        )
    )
    mock_planner.synthesize_answer = AsyncMock(
        return_value="User authentication uses JWT access tokens and rotates refresh tokens in Supabase user_sessions table."
    )

    # 2. Mock Worker
    mock_worker = MagicMock(spec=LocalInvestigationWorker)
    res_t1 = WorkerTaskResult(
        task_id="t1",
        status=SubtaskStatus.COMPLETED,
        files_inspected=["authcontroller.js"],
        findings=[
            EvidenceCard(
                id="ev_1",
                task_id="t1",
                file_path="authcontroller.js",
                summary="Generates access and refresh tokens",
            )
        ],
        discovered_next_steps=["user_sessions table schema"],
    )
    res_t2 = WorkerTaskResult(
        task_id="t2",
        status=SubtaskStatus.COMPLETED,
        files_inspected=["supabase.js"],
        findings=[
            EvidenceCard(
                id="ev_2",
                task_id="t2",
                file_path="supabase.js",
                summary="Stores hashed refresh token in user_sessions",
            )
        ],
    )
    res_t3 = WorkerTaskResult(
        task_id="task_discovered_3",
        status=SubtaskStatus.COMPLETED,
        files_inspected=["schema.sql"],
        findings=[
            EvidenceCard(
                id="ev_3",
                task_id="task_discovered_3",
                file_path="schema.sql",
                summary="user_sessions table schema with refresh_token_hash",
            )
        ],
    )
    mock_worker.execute_subtask = AsyncMock(side_effect=[res_t1, res_t2, res_t3])

    events_received = []

    def on_event(ev):
        events_received.append(ev)

    orchestrator = InvestigationOrchestrator(
        planner=mock_planner,
        worker=mock_worker,
        on_event_callback=on_event,
    )

    result = await orchestrator.run("How are tokens stored and rotated?")

    assert result.stop_reason == StopReason.COMPLETED_FOR_VERIFICATION
    assert "JWT access tokens" in result.answer
    assert mock_planner.create_plan.called
    assert mock_worker.execute_subtask.call_count >= 2
    assert mock_planner.synthesize_answer.called
    assert any(e["type"] == "plan-created" for e in events_received)
    assert any(e["type"] == "task-update" for e in events_received)
    assert any(e["type"] == "agent-spawn" for e in events_received)
    assert any(e["type"] == "finding-saved" for e in events_received)


@pytest.mark.asyncio
async def test_no_auto_spawning_when_planner_marks_sufficient():
    """Workers returning discovered_dependencies/next_steps must NOT auto-spawn subagents."""
    mock_planner = MagicMock(spec=MainInvestigationPlanner)
    mock_planner.create_plan = AsyncMock(return_value=[
        InvestigationSubtask(
            id="task_auth_flow",
            title="Investigate authentication flow",
            description="End-to-end auth flow",
            target_entities=["backend/app/security.py"],
        )
    ])
    mock_planner.evaluate_evidence = AsyncMock(
        return_value=PlannerEvaluationResult(
            sufficient=True,
            reasoning="Auth flow is completely covered.",
            additional_tasks=[],
        )
    )
    mock_planner.synthesize_answer = AsyncMock(return_value="JWT auth verified.")

    mock_worker = MagicMock(spec=LocalInvestigationWorker)
    mock_worker.execute_subtask = AsyncMock(return_value=WorkerTaskResult(
        task_id="task_auth_flow",
        status=SubtaskStatus.COMPLETED,
        files_inspected=["backend/app/security.py"],
        files_read=["backend/app/security.py:1-120"],
        findings=[
            EvidenceCard(
                id="ev_1",
                task_id="task_auth_flow",
                file_path="backend/app/security.py",
                summary="Verifies JWT tokens",
                discovered_dependencies=["jwt", "bcrypt", "HTTPException", "backend/app/other.py"],
            )
        ],
        discovered_next_steps=["next area to investigate if any", "check helper module"],
    ))

    events = []
    orchestrator = InvestigationOrchestrator(
        planner=mock_planner,
        worker=mock_worker,
        on_event_callback=events.append,
    )

    result = await orchestrator.run("How does auth work?")

    assert result.stop_reason == StopReason.COMPLETED_FOR_VERIFICATION
    assert mock_worker.execute_subtask.call_count == 1
    assert mock_planner.evaluate_evidence.call_count == 1
    assert not any(e["type"] == "task-discovered" for e in events)


@pytest.mark.asyncio
async def test_planner_spawns_only_approved_non_duplicate_followup():
    """Planner evaluation may approve consolidated follow-up tasks while skipping duplicates."""
    mock_planner = MagicMock(spec=MainInvestigationPlanner)
    mock_planner.create_plan = AsyncMock(return_value=[
        InvestigationSubtask(
            id="task_auth_backend",
            title="Investigate authentication backend",
            description="Inspect backend auth handlers",
            target_entities=["backend/app/security.py"],
        )
    ])
    mock_planner.evaluate_evidence = AsyncMock(side_effect=[
        PlannerEvaluationResult(
            sufficient=False,
            reasoning="Missing session persistence layer.",
            additional_tasks=[
                # Duplicate of existing task by basename
                InvestigationSubtask(
                    id="task_dup_security",
                    title="Inspect security checks",
                    description="Duplicate file target",
                    target_entities=["security.py"],
                ),
                # Legitimate new broad responsibility
                InvestigationSubtask(
                    id="task_session_storage",
                    title="Investigate session persistence and schema",
                    description="Trace DB models and session repository",
                    target_entities=["backend/app/models/session.py"],
                ),
            ],
        ),
        PlannerEvaluationResult(
            sufficient=True,
            reasoning="Session persistence is now verified.",
            additional_tasks=[],
        ),
    ])
    mock_planner.synthesize_answer = AsyncMock(return_value="Complete auth and session analysis.")

    mock_worker = MagicMock(spec=LocalInvestigationWorker)
    mock_worker.execute_subtask = AsyncMock(side_effect=[
        WorkerTaskResult(
            task_id="task_auth_backend",
            status=SubtaskStatus.COMPLETED,
            files_read=["backend/app/security.py:1-90"],
            findings=[
                EvidenceCard(
                    id="ev_1",
                    task_id="task_auth_backend",
                    file_path="backend/app/security.py",
                    summary="Validates access token",
                )
            ],
        ),
        WorkerTaskResult(
            task_id="task_session_storage",
            status=SubtaskStatus.COMPLETED,
            files_read=["backend/app/models/session.py:1-60"],
            findings=[
                EvidenceCard(
                    id="ev_2",
                    task_id="task_session_storage",
                    file_path="backend/app/models/session.py",
                    summary="Persists sessions in Postgres",
                )
            ],
        ),
    ])

    events = []
    orchestrator = InvestigationOrchestrator(
        planner=mock_planner,
        worker=mock_worker,
        on_event_callback=events.append,
    )

    result = await orchestrator.run("How does authentication and session storage work?")

    assert result.stop_reason == StopReason.COMPLETED_FOR_VERIFICATION
    assert mock_worker.execute_subtask.call_count == 2
    assert mock_planner.evaluate_evidence.call_count == 2
    discovered = [e["task"]["id"] for e in events if e["type"] == "task-discovered"]
    assert discovered == ["task_session_storage"]


def test_worker_sanitize_discovery_items():
    """Placeholders, task IDs, external deps, duplicates, and already-read files are filtered."""
    raw_deps = [
        "jwt",
        "bcrypt",
        "HTTPException",
        "status",
        "bodyParser",
        "logger",
        "task_route_mapping",
        "backend/app/security.py",
        "security.py",
        "relatedFunctionOrFile",
        "backend/app/sessions.py",
        "backend/app/sessions.py",
        "   ",
    ]
    cleaned_deps = LocalInvestigationWorker._sanitize_discovery_items(
        raw_deps,
        is_dependency=True,
        files_read=["backend/app/security.py:1-120"],
    )
    assert cleaned_deps == ["backend/app/sessions.py"]

    raw_next = [
        "next area to investigate if any",
        "None",
        "N/A",
        "Check session refresh persistence",
        "check session refresh persistence",
    ]
    cleaned_next = LocalInvestigationWorker._sanitize_discovery_items(raw_next)
    assert cleaned_next == ["Check session refresh persistence"]


def test_state_store_semantic_duplicate_detection():
    """Semantic deduplication catches IDs, normalized titles, and overlapping file basenames."""
    from backend.agent.investigation.state_store import InvestigationStateStore

    store = InvestigationStateStore("inv_test")
    store.create_task(
        task_id="task_server_entry",
        title="Investigate server entry point",
        description="Check express server setup",
        target_entities=["app/Deep-Guard-Backend/server.js"],
    )

    assert store.has_semantic_duplicate(
        InvestigationSubtask(id="task_server_entry", title="Something else", description="d")
    )
    assert store.has_semantic_duplicate(
        InvestigationSubtask(id="t_new", title="Inspect server entry point", description="d")
    )
    assert store.has_semantic_duplicate(
        InvestigationSubtask(id="t_new_2", title="Follow server", description="d", target_entities=["server.js"])
    )
    assert not store.has_semantic_duplicate(
        InvestigationSubtask(
            id="t_db",
            title="Investigate database migrations",
            description="Check schema",
            target_entities=["backend/models/session.py"],
        )
    )
