"""
Investigation Orchestrator: Planner-Owned, Worker-Execution Model.

Flow:
  Planner -> Initial Workers -> Planner Evaluation -> Optional Additional Workers -> Final Answer

Features:
- Planner is the sole owner of task creation and stopping decisions.
- Workers independently investigate their assigned areas without spawning subagents.
- Semantic deduplication via InvestigationStateStore prevents overlapping responsibilities.
- SSE streaming callback support preserved for UI compatibility.
"""
from __future__ import annotations

import asyncio
import logging
import time
import uuid
from typing import Any, Callable, Dict, List, Optional
from sqlalchemy.orm import Session

from backend.agent.investigation.planner import MainInvestigationPlanner
from backend.agent.investigation.schemas import (
    InvestigationSubtask,
    SubtaskStatus,
    WorkerTaskResult,
)
from backend.agent.investigation.state_store import InvestigationStateStore
from backend.agent.investigation.worker import LocalInvestigationWorker
from backend.agent.loop.contracts import StopReason
from backend.config import settings
from backend.services.qa_loop import QALoopResult
from backend.services.qa_validation import validate_final_answer_against_evidence

logger = logging.getLogger(__name__)


class InvestigationOrchestrator:
    """
    Coordinates multi-phase investigation using Main LLM and Local Worker.
    """

    def __init__(
        self,
        planner: MainInvestigationPlanner,
        worker: LocalInvestigationWorker,
        db: Optional[Session] = None,
        analysis_id: Optional[int] = None,
        max_total_tasks: Optional[int] = None,
        concurrency: Optional[int] = None,
        subtask_timeout: Optional[float] = None,
        on_event_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
    ):
        self.planner = planner
        self.worker = worker
        self.db = db
        self.analysis_id = analysis_id
        self.max_total_tasks = max_total_tasks if max_total_tasks is not None else settings.investigation_max_total_tasks
        self.concurrency = concurrency if concurrency is not None else settings.investigation_concurrency
        self.subtask_timeout = subtask_timeout if subtask_timeout is not None else settings.investigation_subtask_timeout
        self.on_event = on_event_callback

    async def run(self, question: str, repo_summary: str = "") -> QALoopResult:
        """
        Execute end-to-end investigation workflow.
        """
        start_time = time.perf_counter()
        inv_id = f"inv_{uuid.uuid4().hex[:8]}"
        store = InvestigationStateStore(inv_id, db=self.db, analysis_id=self.analysis_id)

        # 1. Main LLM: Decompose question into initial investigation subtasks
        await self._emit_event({
            "type": "investigation-start",
            "investigation_id": inv_id,
            "query": question,
            "main_model": getattr(self.planner, "model", "default"),
            "worker_model": getattr(self.worker, "model", "qwen2.5-coder:3b"),
            "message": "Starting multi-agent repository investigation...",
        })

        planner_llm = getattr(self.planner, "llm_service", None)
        planner_provider = getattr(planner_llm, "provider", "ollama") if planner_llm else "ollama"

        await self._emit_event({
            "type": "agent-spawn",
            "agent_id": "planner-main",
            "role": "Planner & Synthesizer",
            "model": getattr(self.planner, "model", "default"),
            "provider": planner_provider,
            "is_local": True,
            "status": "running",
            "current_task": "Decompose inquiry into verification plan",
        })

        initial_tasks = await self.planner.create_plan(question, repo_summary)
        for t in initial_tasks:
            store.tasks[t.id] = t

        await self._emit_event({
            "type": "plan-created",
            "tasks": [
                {
                    "id": t.id,
                    "title": t.title,
                    "description": t.description,
                    "target_entities": t.target_entities,
                    "search_strategy": t.search_strategy,
                    "expected_output": t.expected_output,
                    "completion_criteria": t.completion_criteria,
                    "status": t.status.value,
                    "dependencies": t.dependencies,
                }
                for t in initial_tasks
            ],
            "message": f"Generated investigation checklist with {len(initial_tasks)} tasks." + (" (Using dynamic fallback plan)" if getattr(self.planner, "last_plan_fallback_used", False) else ""),
        })

        await self._emit_event({
            "type": "agent-update",
            "agent_id": "planner-main",
            "status": "waiting",
            "current_task": "Awaiting worker evidence collection",
        })

        # 2. Planner-owned wave execution loop:
        #    Initial Workers -> Planner Evaluation -> Optional Additional Workers -> Stop when sufficient
        tasks_executed = 0
        total_prompt_tokens = 0
        total_completion_tokens = 0
        all_turns = []

        while tasks_executed < self.max_total_tasks:
            wave_executed = 0

            # Execute all ready tasks in the current planner-approved wave
            while tasks_executed < self.max_total_tasks:
                ready_tasks = store.get_ready_tasks()
                if not ready_tasks:
                    break

                current_task = ready_tasks[0]
                current_task.status = SubtaskStatus.RUNNING
                worker_id = f"worker-{current_task.id}"

                is_worker_local = (getattr(self.worker, "provider", "ollama") != "cloud")
                worker_role = "Local Repository Explorer" if is_worker_local else "Cloud Repository Explorer"

                await self._emit_event({
                    "type": "agent-spawn",
                    "agent_id": worker_id,
                    "role": worker_role,
                    "model": getattr(self.worker, "model", "qwen2.5-coder:3b"),
                    "provider": getattr(self.worker, "provider", "ollama"),
                    "is_local": is_worker_local,
                    "status": "running",
                    "current_task": current_task.title,
                    "task_id": current_task.id,
                    "acceptance_criteria": current_task.completion_criteria or current_task.expected_output,
                })

                await self._emit_event({
                    "type": "task-update",
                    "task_id": current_task.id,
                    "status": "RUNNING",
                    "assigned_agent": worker_id,
                    "message": f"Worker active on: {current_task.title}",
                })

                # Retrieve verified findings from previously completed tasks to prevent redundant investigation
                prior_findings = store.get_all_findings()

                if hasattr(self.worker, "reset_active_state"):
                    self.worker.reset_active_state()

                worker_result = None
                turns = []
                try:
                    worker_res = await asyncio.wait_for(
                        self.worker.execute_subtask(
                            subtask=current_task,
                            user_question=question,
                            repo_context=repo_summary,
                            prior_findings=prior_findings,
                        ),
                        timeout=self.subtask_timeout,
                    )
                    if isinstance(worker_res, tuple) and len(worker_res) == 2:
                        worker_result, turns = worker_res
                    else:
                        worker_result = worker_res
                        turns = []
                except asyncio.TimeoutError:
                    logger.error(f"[InvestigationOrchestrator] Subtask '{current_task.id}' timed out after {self.subtask_timeout}s.")
                    p_read = list(getattr(self.worker, "_active_files_read", []))
                    p_inspected = list(getattr(self.worker, "_active_files_inspected", []))
                    p_findings = list(getattr(self.worker, "_active_findings", []))
                    p_turns = list(getattr(self.worker, "_active_turns", []))
                    turns = p_turns

                    worker_result = WorkerTaskResult(
                        task_id=current_task.id,
                        status=SubtaskStatus.TIMED_OUT,
                        findings=p_findings,
                        files_read=p_read,
                        files_inspected=p_inspected,
                        error=f"Worker execution timed out after {int(self.subtask_timeout)} seconds without completing.",
                        coverage_gaps=["Task execution reached absolute timeout before completing all verification checks."],
                        limitations=["Subtask timed out before completing downstream traces; recorded inspected files preserved."],
                    )
                except Exception as e:
                    logger.exception(f"[InvestigationOrchestrator] Subtask '{current_task.id}' raised unexpected error: {e}")
                    p_read = list(getattr(self.worker, "_active_files_read", []))
                    p_inspected = list(getattr(self.worker, "_active_files_inspected", []))
                    p_findings = list(getattr(self.worker, "_active_findings", []))
                    p_turns = list(getattr(self.worker, "_active_turns", []))
                    turns = p_turns

                    worker_result = WorkerTaskResult(
                        task_id=current_task.id,
                        status=SubtaskStatus.FAILED,
                        findings=p_findings,
                        files_read=p_read,
                        files_inspected=p_inspected,
                        error=f"Worker crashed: {str(e)}",
                        coverage_gaps=[f"Worker error: {str(e)}"],
                        limitations=["Execution halted due to unhandled exception; recorded findings preserved."],
                    )
                finally:
                    if hasattr(self.worker, "reset_active_state"):
                        self.worker.reset_active_state()

                all_turns.extend(turns)
                store.turns_history.extend(turns)
                store.record_worker_result(worker_result)
                tasks_executed += 1
                wave_executed += 1

                total_prompt_tokens += getattr(worker_result, "prompt_tokens", 0)
                total_completion_tokens += getattr(worker_result, "completion_tokens", 0)

                await self._emit_event({
                    "type": "token-update",
                    "prompt_tokens": total_prompt_tokens,
                    "completion_tokens": total_completion_tokens,
                    "total_tokens": total_prompt_tokens + total_completion_tokens,
                    "task_id": current_task.id,
                })

                for f in worker_result.findings:
                    await self._emit_event({
                        "type": "finding-saved",
                        "finding": {
                            "id": f.id,
                            "task_id": f.task_id,
                            "file_path": f.file_path,
                            "line_start": f.line_start,
                            "line_end": f.line_end,
                            "symbol_name": f.symbol_name,
                            "finding_type": f.finding_type.value,
                            "summary": f.summary,
                            "code_excerpt": f.code_excerpt,
                            "confidence": f.confidence,
                        },
                    })

                worker_summary = (
                    f"Inspected {len(worker_result.files_inspected)} files, {len(worker_result.findings)} findings verified."
                    if worker_result.status == SubtaskStatus.COMPLETED
                    else f"Task ended: {worker_result.error or 'Incomplete investigation'}"
                )

                await self._emit_event({
                    "type": "agent-update",
                    "agent_id": worker_id,
                    "status": "completed" if worker_result.status == SubtaskStatus.COMPLETED else "failed",
                    "summary": worker_summary,
                    "files_read": worker_result.files_read,
                    "files_skipped": worker_result.files_skipped,
                    "read_failures": worker_result.read_failures,
                    "coverage_gaps": worker_result.coverage_gaps,
                })

                await self._emit_event({
                    "type": "task-update",
                    "task_id": current_task.id,
                    "status": current_task.status.value,
                    "findings_count": len(worker_result.findings),
                    "files_inspected": worker_result.files_inspected,
                    "files_read": worker_result.files_read,
                    "coverage_gaps": worker_result.coverage_gaps,
                    "reason_failed": worker_result.error,
                })

                await self._emit_event({
                    "type": "memory-update",
                    "agent_id": worker_id,
                    "task_id": current_task.id,
                    "findings_count": len(worker_result.findings),
                    "files_read_count": len(worker_result.files_read),
                    "title": f"Worker returned {len(worker_result.findings)} verified findings and {len(worker_result.files_read)} inspected files to main agent memory",
                    "findings": [
                        {"summary": f.summary, "file_path": f.file_path, "symbol_name": f.symbol_name}
                        for f in worker_result.findings
                    ],
                    "files_read": worker_result.files_read,
                    "coverage_gaps": worker_result.coverage_gaps,
                })

            # Stop if safety budget reached or no worker ran in this wave
            if wave_executed == 0 or tasks_executed >= self.max_total_tasks:
                break

            # Planner Evaluation: Sole authority on whether evidence is sufficient or more tasks are needed
            await self._emit_event({
                "type": "agent-update",
                "agent_id": "planner-main",
                "status": "running",
                "current_task": "Evaluating evidence sufficiency",
            })

            eval_result = await self.planner.evaluate_evidence(
                question=question,
                store=store,
                repo_summary=repo_summary,
            )

            if eval_result.sufficient or not eval_result.additional_tasks:
                logger.info(
                    f"[InvestigationOrchestrator] Planner determined evidence is sufficient "
                    f"after {tasks_executed} tasks. Reason: {eval_result.reasoning}"
                )
                break

            available_slots = self.max_total_tasks - len(store.tasks)
            if available_slots <= 0:
                logger.info(
                    f"[InvestigationOrchestrator] Safety task ceiling reached ({len(store.tasks)}/{self.max_total_tasks}); "
                    f"proceeding to synthesis."
                )
                break

            added_count = 0
            for candidate in eval_result.additional_tasks:
                if added_count >= available_slots:
                    logger.info(
                        f"[InvestigationOrchestrator] Skipping planner follow-up task '{candidate.id}' "
                        f"due to safety ceiling ({self.max_total_tasks})."
                    )
                    break

                if store.has_semantic_duplicate(candidate):
                    logger.info(
                        f"[InvestigationOrchestrator] Skipping duplicate planner follow-up task "
                        f"'{candidate.id}': {candidate.title}"
                    )
                    continue

                # Ensure unique ID in store
                task_id = candidate.id
                if task_id in store.tasks:
                    suffix = 1
                    while f"{task_id}_{suffix}" in store.tasks:
                        suffix += 1
                    task_id = f"{task_id}_{suffix}"

                new_task = store.create_task(
                    task_id=task_id,
                    title=candidate.title,
                    description=candidate.description,
                    target_entities=candidate.target_entities,
                    search_strategy=candidate.search_strategy,
                    expected_output=candidate.expected_output,
                    completion_criteria=candidate.completion_criteria,
                    dependencies=[d for d in candidate.dependencies if d in store.tasks],
                )
                added_count += 1
                logger.info(
                    f"[InvestigationOrchestrator] Planner approved follow-up task '{new_task.id}': "
                    f"{new_task.title} (total tasks: {len(store.tasks)}/{self.max_total_tasks})"
                )
                await self._emit_event({
                    "type": "task-discovered",
                    "task": {
                        "id": new_task.id,
                        "title": new_task.title,
                        "description": new_task.description,
                        "target_entities": new_task.target_entities,
                        "status": new_task.status.value,
                        "dependencies": new_task.dependencies,
                    },
                })

            if added_count == 0:
                logger.info(
                    "[InvestigationOrchestrator] No unique follow-up tasks added after planner evaluation; "
                    "proceeding to synthesis."
                )
                break

            await self._emit_event({
                "type": "agent-update",
                "agent_id": "planner-main",
                "status": "waiting",
                "current_task": f"Awaiting {added_count} planner-approved follow-up worker(s)",
            })

        # Ensure any remaining PENDING tasks whose dependencies were not met are transitioned to BLOCKED
        for task in store.tasks.values():
            if task.status == SubtaskStatus.PENDING:
                task.status = SubtaskStatus.BLOCKED
                task.error = "Unresolved or failed dependencies prevented execution."
                store.coverage_gaps.append(f"Task '{task.title}' was blocked by dependency failure.")
                await self._emit_event({
                    "type": "task-update",
                    "task_id": task.id,
                    "status": "BLOCKED",
                    "reason_failed": task.error,
                })

        # 3. Main LLM: Synthesize final answer from verified evidence dossier
        await self._emit_event({
            "type": "agent-update",
            "agent_id": "planner-main",
            "status": "running",
            "current_task": "Synthesizing final verified response from evidence dossier",
        })

        # Bounded synthesis timeout matching configured subtask timeout; stop waiting if expired without fallback
        synth_timeout = float(getattr(self, "subtask_timeout", 600.0))
        try:
            raw_answer = await asyncio.wait_for(
                self.planner.synthesize_answer(question, store),
                timeout=synth_timeout,
            )
        except asyncio.TimeoutError:
            await self._emit_event({
                "type": "agent-update",
                "agent_id": "planner-main",
                "status": "failed",
                "summary": f"Planner synthesis timed out after {int(synth_timeout)}s. Synthesis halted.",
            })
            raise RuntimeError(f"Planner synthesis timed out after {int(synth_timeout)}s.")
        except Exception as e:
            await self._emit_event({
                "type": "agent-update",
                "agent_id": "planner-main",
                "status": "failed",
                "summary": f"Planner synthesis failed: {str(e)}",
            })
            raise

        await self._emit_event({
            "type": "agent-update",
            "agent_id": "planner-main",
            "status": "completed",
            "summary": "Completed final grounded synthesis.",
        })

        # 4. Phase 5 Verification Gate: Validate factual claims using REAL turns collected during worker execution
        result = QALoopResult(
            answer=raw_answer,
            stop_reason=StopReason.COMPLETED_FOR_VERIFICATION,
            turns=all_turns,
            tool_call_count=len(all_turns),
            files_read=list(store.files_read or store.inspected_files),
        )

        is_valid, feedback, caveated = validate_final_answer_against_evidence(raw_answer, result)
        result.answer = caveated or raw_answer
        elapsed = time.perf_counter() - start_time
        result.latency_ms = {"total": elapsed * 1000}

        return result

    async def _emit_event(self, event_data: Dict[str, Any]) -> None:
        if self.on_event:
            try:
                res = self.on_event(event_data)
                if hasattr(res, "__await__"):
                    await res
            except Exception as e:
                logger.warning(f"[InvestigationOrchestrator] Event emission error: {e}")

