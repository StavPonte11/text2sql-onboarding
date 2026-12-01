"""
orchestration.py — Evaluation Orchestration & Monitoring APIs.

New endpoints:
  Schedules:   GET/POST/PUT/DELETE /evaluations/schedules
  Runs:        POST /evaluations/run, GET /evaluations/runs, GET /evaluations/runs/{id}
  Analytics:   GET /evaluations/analytics/trends, /analytics/tables
  Comparison:  GET /evaluations/compare?run1=&run2=
  Alerts:      GET /evaluations/alerts, POST /evaluations/alerts/{id}/ack
  System:      GET /evaluations/system-health
"""

import logging
import threading
from datetime import datetime, timedelta
from typing import Any, Literal

import requests
from core.db.engine import engine, get_session
from core.models.models import (
    AlertSeverity,
    DifficultyLevel,
    EnrichmentVersion,
    EvalResult,
    EvalRun,
    EvalRunRead,
    EvalStatus,
    EvaluationAlert,
    EvaluationAlertRead,
    EvaluationHistoryMetric,
    EvaluationSchedule,
    EvaluationScheduleCreate,
    EvaluationScheduleRead,
    EvaluationScheduleUpdate,
    GoldenQuestion,
    QuestionType,
    Table,
)
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query
from langfuse import observe, propagate_attributes
from pydantic import BaseModel, Field
from sqlalchemy import func
from sqlmodel import Session, select

from app.config import settings
from app.routers.evaluation import (
    BENCHMARK_DATASETS,
    _call_run_new_evaluation,
    _map_and_save_run_metrics,
    execute_single_table_eval,
    save_case_results,
)
from app.services.agent_models import list_agent_models
from app.services.eval_question_trace import fetch_question_trace, langfuse_sources
from app.services.jeen_metadata import (
    fetch_jeen_sql_pairs,
    fetch_jeen_sql_pairs_with_tags,
)
from app.services.langfuse_client import langfuse_client
from app.services.run_score import final_run_score, question_score, results_score
from app.services.time_shift import normalize_time_shift, time_shift_offsets

logger = logging.getLogger(__name__)


# The Text-to-SQL agents an evaluation can run: the current connection-based
# one (chat_with_agent), the Deep Agent (deep_agent on the same agent server),
# or the previous TextToSQL agent (evaluation service PREVIOUS_AGENT_*)
EvalAgent = Literal["current", "deep", "previous"]

RUN_NAME_MAX_LENGTH = 200


def _run_name(name: str | None) -> str | None:
    """A run's name, trimmed; blank means no name."""
    return (name or "").strip() or None


class RunRename(BaseModel):
    name: str | None = Field(default=None, max_length=RUN_NAME_MAX_LENGTH)


router = APIRouter(prefix="/evaluations", tags=["evaluation-orchestration"])


def _run_final_score(
    run: EvalRun, running_results: list[EvalResult] | None = None
) -> tuple[float | None, dict[str, Any] | None]:
    """The run's score and breakdown to show.

    A running run is scored from the results saved so far (`running_results`);
    any other run shows its saved final score (0 when it failed).
    """
    if run.status == EvalStatus.running and running_results is not None:
        return results_score(running_results)
    return final_run_score(run), run.score_breakdown


# ── Constants ──────────────────────────────────────────────────────────────────
REGRESSION_BLOCK_DELTA = 0.10
# The error of a question the LLM rate limit stopped (the evaluation service marks it)
RATE_LIMITED = "rate_limited"
REGRESSION_WARNING_DELTA = 0.05
LOW_SCORE_THRESHOLD = 0.70


# ── Stubbed external calls (same as in evaluation.py) ─────────────────────────


# ── Pipeline ──────────────────────────────────────────────────────────────────


@observe(name="evaluation_pipeline")
def _run_full_pipeline(
    table_ids: list[str],
    run_ids: list[str],
    triggered_by: str = "user",
    connection_id: int | None = None,
):
    """Run evaluation for multiple tables (one run per table)."""
    with propagate_attributes(
        tags=["evaluation_run"],
        metadata={
            "table_ids": ",".join(table_ids),
            "run_ids": ",".join(run_ids),
            "triggered_by": triggered_by,
        },
    ):
        for table_id, run_id in zip(table_ids, run_ids, strict=False):
            with Session(engine) as session:
                run = session.get(EvalRun, run_id)
                if not run:
                    continue
                if run.status == EvalStatus.cancelled:
                    logger.info(
                        f"[Eval] Run {run_id} was cancelled by user; skipping table {table_id}"
                    )
                    continue

                try:
                    # ── Delegate to shared core logic ───────────────────────────
                    score = execute_single_table_eval(
                        table_id, run_id, session, connection_id=connection_id
                    )

                    # Fetch updated run state
                    session.refresh(run)

                    # The run's final score (and the previous run's) decide the alerts
                    final = final_run_score(run) or 0.0
                    # Detect regression vs previous run
                    prev_runs = session.exec(
                        select(EvalRun)
                        .where(
                            EvalRun.table_id == table_id,
                            EvalRun.status == EvalStatus.completed,
                            EvalRun.id != run_id,
                        )
                        .order_by(EvalRun.created_at.desc())
                        .limit(1)
                    ).first()

                    prev_score = (
                        (final_run_score(prev_runs) or 0.0) if prev_runs else 0.0
                    )
                    regression_detected = False
                    regression_delta = None

                    if prev_runs and prev_score:
                        delta = prev_score - final
                        if delta > REGRESSION_BLOCK_DELTA:
                            regression_detected = True
                            regression_delta = round(delta, 4)
                            _create_alert(
                                session,
                                run_id,
                                table_id,
                                "regression",
                                AlertSeverity.critical,
                                f"Score dropped {delta:.1%} (from {prev_score:.2f} → {final:.2f})",
                                {
                                    "previous_score": prev_score,
                                    "current_score": final,
                                    "delta": delta,
                                },
                            )
                        elif delta > REGRESSION_WARNING_DELTA:
                            regression_detected = True
                            regression_delta = round(delta, 4)
                            _create_alert(
                                session,
                                run_id,
                                table_id,
                                "regression",
                                AlertSeverity.warning,
                                f"Score warning: {delta:.1%} drop detected",
                                {
                                    "previous_score": prev_score,
                                    "current_score": final,
                                    "delta": delta,
                                },
                            )

                    # Low score alert
                    if final < LOW_SCORE_THRESHOLD:
                        _create_alert(
                            session,
                            run_id,
                            table_id,
                            "low_score",
                            AlertSeverity.warning,
                            f"Table performance is low ({final:.1%})",
                        )

                    # Finalize run orchestration fields
                    run.regression_detected = regression_detected
                    run.regression_delta = regression_delta
                    session.add(run)

                    # Persist metrics for analytics
                    metrics_to_save = [
                        ("accuracy", score if score is not None else 0.0),
                    ]
                    if run.dimension_averages:
                        for dim_name, dim_val in run.dimension_averages.items():
                            metrics_to_save.append(
                                (dim_name, dim_val if dim_val is not None else 0.0)
                            )
                    if run.failure_breakdown:
                        for fail_type, count in run.failure_breakdown.items():
                            metrics_to_save.append(
                                (fail_type, float(count) if count is not None else 0.0)
                            )

                    for metric_name, m_val in metrics_to_save:
                        metric = EvaluationHistoryMetric(
                            run_id=run_id, metric_name=metric_name, metric_value=m_val
                        )
                        session.add(metric)

                    session.commit()
                except Exception as e:
                    logger.error(
                        f"[Orchestrator] Error evaluating table {table_id} in run {run_id}: {e}",
                        exc_info=True,
                    )
                    try:
                        session.refresh(run)
                        run.status = EvalStatus.failed
                        run.score = 0.0
                        session.add(run)
                        session.commit()
                    except Exception as db_err:
                        logger.error(
                            f"[Orchestrator] Failed to mark run {run_id} as failed: {db_err}"
                        )


def _create_alert(
    session: Session,
    run_id: str | None,
    table_id: str | None,
    alert_type: str,
    severity: AlertSeverity,
    message: str,
    details: dict | None = None,
):
    alert = EvaluationAlert(
        run_id=run_id,
        table_id=table_id,
        alert_type=alert_type,
        severity=severity,
        message=message,
        details=details,
    )
    session.add(alert)
    session.commit()


# ── Runs ──────────────────────────────────────────────────────────────────────


@router.post("/run", response_model=list[EvalRunRead], status_code=202)
def trigger_evaluation_run(
    table_ids: list[str],
    background_tasks: BackgroundTasks,
    triggered_by: str = Query(default="user"),
    connection_id: int | None = Query(default=None),
    session: Session = Depends(get_session),
):
    """Trigger evaluation for one or more tables."""

    if connection_id is None:
        raise HTTPException(
            status_code=400,
            detail="connection_id is required. Please select a catalog connection.",
        )

    # ── Validate all tables before creating any run records ─────────────────
    validation_errors: list[str] = []
    for table_id in table_ids:
        table = session.get(Table, table_id)
        if not table:
            raise HTTPException(status_code=404, detail=f"Table {table_id} not found")

        enrichment = session.exec(
            select(EnrichmentVersion)
            .where(EnrichmentVersion.table_id == table_id)
            .order_by(EnrichmentVersion.version.desc())
        ).first()

        missing: list[str] = []
        if not enrichment or not enrichment.data:
            missing.append("table enrichment / schema description")
        elif not enrichment.data.get("table_description"):
            missing.append("table description (enrichment has no description)")

        questions = session.exec(
            select(GoldenQuestion).where(GoldenQuestion.table_id == table_id)
        ).all()
        if not questions:
            missing.append("golden questions (at least 1 required)")

        if missing:
            validation_errors.append(f"'{table.name}': {', '.join(missing)}")

    if validation_errors:
        raise HTTPException(
            status_code=422,
            detail=f"Cannot run evaluation. The following tables are missing required data — {'; '.join(validation_errors)}",
        )

    # ── All tables passed — create run records ───────────────────────────────
    runs = []
    for table_id in table_ids:
        table = session.get(Table, table_id)
        questions = session.exec(
            select(GoldenQuestion).where(GoldenQuestion.table_id == table_id)
        ).all()
        run = EvalRun(
            table_id=table_id,
            total_questions=len(questions),
            triggered_by=triggered_by,
            connection_id=connection_id,
        )
        session.add(run)
        session.commit()
        session.refresh(run)
        runs.append(run)

    background_tasks.add_task(
        _run_full_pipeline,
        table_ids,
        [r.id for r in runs],
        triggered_by,
        connection_id,
    )
    read_runs = []
    for r in runs:
        t = session.get(Table, r.table_id) if r.table_id else None
        read_runs.append(
            EvalRunRead.model_validate(
                r, update={"table_name": t.name if t else (r.table_id or "Unknown")}
            )
        )
    return read_runs


def _time_shift(values: list[str] | None) -> list[str] | None:
    """The run's chosen time shift days/dates, or HTTP 400 when one is invalid."""
    try:
        return normalize_time_shift(values)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"Time shift: {exc}") from exc


def _jeen_unreachable(
    conn_id: int, conn_name: str | None, error: Exception
) -> HTTPException:
    """
    The run can't start: Jeen metadata couldn't be read. Not "no golden
    questions": evaluating on another set (e.g. the knowledge pairs) instead
    would replace the golden questions without anyone noticing.
    """
    reason = str(error) or type(error).__name__
    return HTTPException(
        status_code=502,
        detail=(
            f"Could not read the golden questions of Connection {conn_id} "
            f"({conn_name or 'selected'}) from Jeen metadata: {reason[:300]}. "
            "Nothing was run; try again when Jeen is reachable."
        ),
    )


def _is_run_cancelled(run_id: str) -> bool:
    with Session(engine) as session:
        run = session.get(EvalRun, run_id)
        return run is not None and run.status == EvalStatus.cancelled


def _save_job_state(run: EvalRun, job: dict, session: Session) -> None:
    """Keep the job id (to stop a question's retries) and the questions waiting out a rate limit."""
    waiting = job.get("rate_limited") or None
    if run.eval_job_id != job.get("job_id") or run.rate_limited != waiting:
        run.eval_job_id = job.get("job_id")
        run.rate_limited = waiting
        session.add(run)
        session.commit()


# One Langfuse dataset sync at a time per dataset (in this process):
# sync_dataset reads, compares and writes the dataset's items without a lock, so
# two runs syncing the same dataset at once could duplicate or delete items
_dataset_sync_locks: dict[str, threading.Lock] = {}
_dataset_sync_locks_guard = threading.Lock()


def _sync_dataset(dataset_name: str, payload: list[dict]) -> None:
    """
    Make the Langfuse dataset hold exactly these questions. It runs in the run's
    background task, not in the request: syncing hundreds of questions takes
    minutes (Langfuse limits its API), and the request returns at once. A failed
    sync is logged; the run goes on with the dataset as it is.
    """
    with _dataset_sync_locks_guard:
        lock = _dataset_sync_locks.setdefault(dataset_name, threading.Lock())
    with lock:
        try:
            langfuse_client.sync_dataset(dataset_name, payload)
        except Exception as e:
            logger.warning(f"[Eval] Dataset sync failed for '{dataset_name}': {e}")


def _run_dataset_pipeline(
    dataset_name: str,
    run_id: str,
    connection_id: int | None = None,
    question_ids: list[str] | None = None,
    sync_payload: list[dict] | None = None,
):
    with Session(engine) as session:
        run = session.get(EvalRun, run_id)
        if not run:
            return

        if run.status == EvalStatus.cancelled:
            logger.info(
                f"[Eval] Run {run_id} was already cancelled before dataset pipeline started."
            )
            return

        if sync_payload:
            _sync_dataset(dataset_name, sync_payload)
            session.refresh(run)
            if run.status == EvalStatus.cancelled:
                logger.info(
                    f"[Eval] Run {run_id} was cancelled while its dataset synced."
                )
                return

        if connection_id is None and run.connection_id is not None:
            connection_id = run.connection_id

        if connection_id is None:
            logger.error(
                f"[Eval] Dataset {dataset_name} evaluation failed: connection_id is required."
            )
            run.status = EvalStatus.failed
            run.score = 0.0
            session.add(run)
            session.commit()
            return

        try:
            req = {
                "dataset_name": dataset_name,
                "connection_id": connection_id,
            }
            if question_ids:
                req["question_ids"] = question_ids
            if run.agent_model:
                req["model"] = run.agent_model
            if run.agent and run.agent != "current":
                req["agent"] = run.agent
            offsets = time_shift_offsets(run.time_shift)
            if offsets:
                req["time_shift_offsets_days"] = offsets
            saved_question_ids: set[str] = set()

            def save_progress(job: dict) -> None:
                """Store each finished question as it comes in, so the report shows it."""
                _save_job_state(run, job, session)
                total = job.get("total_items")
                # A BIRD run starts with 0 questions: only the evaluation
                # service knows how many the benchmark has for this connection
                if (
                    isinstance(total, int)
                    and total > 0
                    and run.total_questions != total
                ):
                    run.total_questions = total
                    session.add(run)
                    session.commit()
                new_ids = save_case_results(
                    run_id,
                    job.get("completed_cases") or [],
                    session,
                    skip_question_ids=saved_question_ids,
                    benchmark=run.triggered_by in BENCHMARK_DATASETS,
                )
                if new_ids:
                    session.commit()
                    saved_question_ids.update(new_ids)

            eval_resp = _call_run_new_evaluation(
                req,
                is_cancelled=lambda: _is_run_cancelled(run_id),
                on_progress=save_progress,
            )

            # Check if run was cancelled while evaluation was in progress
            session.refresh(run)
            if run.status == EvalStatus.cancelled:
                logger.info(
                    f"[Eval] Run {run_id} was cancelled by user; discarding evaluation response."
                )
                return

            _map_and_save_run_metrics(run, eval_resp, session, run_id)
            rate_limited = sum(
                1 for c in eval_resp.cases if (c.error or "").startswith(RATE_LIMITED)
            )
            if rate_limited:
                run.failure_breakdown = {
                    **(run.failure_breakdown or {}),
                    RATE_LIMITED: rate_limited,
                }
            run.rate_limited = None
            run.eval_job_id = None
            session.commit()
        except Exception as e:
            try:
                session.refresh(run)
                if run.status == EvalStatus.cancelled:
                    logger.info(
                        f"[Eval] Run {run_id} was cancelled by user; ignoring exception: {e}"
                    )
                    return
            except Exception:
                pass

            logger.error(
                f"[Eval] Dataset {dataset_name} evaluation failed: {e}",
                exc_info=True,
            )
            try:
                session.refresh(run)
                if run.status != EvalStatus.cancelled:
                    run.status = EvalStatus.failed
                    run.score = 0.0
                    run.fail_rate = 1.0
                    run.pass_rate = 0.0
                    err_msg = str(e)
                    if isinstance(e, requests.ConnectionError):
                        err_msg = (
                            f"Could not reach the evaluation service at "
                            f"{settings.EVALUATION_SERVICE_URL}: {e}"
                        )
                    run.failure_breakdown = {
                        "evaluation_failed": run.total_questions or 1,
                        "error_message": err_msg,
                        "message": err_msg,
                    }
                    session.add(run)
                    session.commit()
            except Exception as db_err:
                logger.error(f"[Eval] Failed to mark run {run_id} as failed: {db_err}")


@router.post("/run-dataset", response_model=EvalRunRead, status_code=202)
async def trigger_dataset_run(
    dataset_name: str,
    background_tasks: BackgroundTasks,
    connection_id: int | None = Query(default=None),
    connection_name: str | None = Query(default=None),
    model: str | None = Query(default=None),
    agent: EvalAgent = Query(default="current"),
    name: str | None = Query(default=None, max_length=RUN_NAME_MAX_LENGTH),
    time_shift: list[str] | None = Query(
        default=None,
        description='Time shift days back ("-7") or dates ("2023-10-07"); omit for the defaults',
    ),
    session: Session = Depends(get_session),
):
    if connection_id is None:
        raise HTTPException(
            status_code=400,
            detail="connection_id is required. Please select a catalog connection.",
        )

    try:
        conn_id = int(connection_id)
        if conn_id <= 0:
            raise ValueError()
    except (ValueError, TypeError):
        raise HTTPException(
            status_code=400,
            detail=f"Invalid connection_id: '{connection_id}'. Must be a positive integer.",
        )

    chosen_time_shift = _time_shift(time_shift)
    conn_name = connection_name if isinstance(connection_name, str) else None

    # Fallback to look up connection name from previous runs if not passed
    if not conn_name and conn_id:
        prev_run = session.exec(
            select(EvalRun)
            .where(EvalRun.connection_id == conn_id)
            .where(EvalRun.connection_name.is_not(None))
        ).first()
        if prev_run:
            conn_name = prev_run.connection_name

    total_q_count = 0
    all_questions_payload: list[dict] = []

    # 1. Sync production dataset if requested
    if dataset_name == "text2sql_production":
        # Fetch golden questions directly from Jeen metadata ONLY
        jeen_pairs: list[dict] = []
        try:
            jeen_pairs = await fetch_jeen_sql_pairs(conn_id)
        except Exception as e:
            logger.warning(
                f"[Eval] Failed to fetch golden questions from Jeen for connection {conn_id}: {e}"
            )
            raise _jeen_unreachable(conn_id, conn_name, e) from e

        if not jeen_pairs:
            raise HTTPException(
                status_code=404,
                detail=f"No golden questions found for Connection {conn_id} ({conn_name or 'selected'}): neither it nor the general set has tests on Jeen metadata's Prompt tab. Add tests there before running an evaluation.",
            )

        existing_db_questions = session.exec(
            select(GoldenQuestion).where(GoldenQuestion.connection_id == conn_id)
        ).all()
        by_question_text = {q.question.strip(): q for q in existing_db_questions}

        conn_questions: list[GoldenQuestion] = []
        for item in jeen_pairs:
            q_text = (item.get("question") or "").strip()
            sql = (
                item.get("sql_statement")
                or item.get("query")
                or item.get("expected_sql")
                or ""
            ).strip()
            if not q_text:
                continue

            if q_text in by_question_text:
                q = by_question_text[q_text]
                if sql and q.expected_sql != sql:
                    q.expected_sql = sql
                    session.add(q)
                conn_questions.append(q)
            else:
                q = GoldenQuestion(
                    connection_id=conn_id,
                    question=q_text,
                    expected_sql=sql,
                    difficulty=DifficultyLevel.simple,
                    question_type=QuestionType.simple,
                )
                session.add(q)
                conn_questions.append(q)

        session.commit()
        for q in conn_questions:
            session.refresh(q)

        all_questions_payload = [
            {
                "question_id": q.id,
                "question_text": q.question,
                "expected_sql": q.expected_sql,
                "connection_id": conn_id,
                "connection_name": conn_name,
                "difficulty": q.difficulty.value
                if hasattr(q.difficulty, "value")
                else str(q.difficulty),
                "question_type": q.question_type.value
                if hasattr(q.question_type, "value")
                else str(q.question_type),
            }
            for q in conn_questions
        ]
        total_q_count = len(conn_questions)

    elif dataset_name == "bird":
        # BIRD-Verified benchmark: the evaluation service loads the questions of
        # the BIRD database this connection holds (matched by connection name)
        # and syncs them to Langfuse itself; the question count is known only
        # once the run completes.
        pass

    else:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown dataset '{dataset_name}'. Use 'text2sql_production' or 'bird'.",
        )

    actual_dataset_to_run = (
        f"text2sql_connection_{conn_id}"
        if dataset_name == "text2sql_production"
        else dataset_name
    )

    # 2. Create the run record
    run = EvalRun(
        table_id=None,
        total_questions=total_q_count,
        triggered_by=dataset_name,
        connection_id=conn_id,
        connection_name=conn_name,
        dataset_id=actual_dataset_to_run,
        # The previous agent has no model choice
        agent_model=(model or None) if agent != "previous" else None,
        agent=agent,
        name=_run_name(name),
        time_shift=chosen_time_shift,
        status=EvalStatus.running,
    )
    session.add(run)
    session.commit()
    session.refresh(run)

    # 3. Queue the task
    # The Langfuse sync runs in the task too: see _sync_dataset
    background_tasks.add_task(
        _run_dataset_pipeline,
        actual_dataset_to_run,
        run.id,
        conn_id,
        sync_payload=all_questions_payload
        if all_questions_payload and langfuse_client.enabled
        else None,
    )

    display_title = (
        f"Production Dataset: {conn_name}"
        if conn_name and dataset_name == "text2sql_production"
        else f"Dataset: {dataset_name} ({conn_name})"
        if conn_name
        else f"Dataset: {dataset_name}"
    )
    return EvalRunRead.model_validate(
        run, update={"table_name": display_title, "connection_name": conn_name}
    )


@router.get("/models")
async def list_evaluation_models():
    """The LLM models an evaluation can run the agent with, and its default."""
    return await list_agent_models()


@router.post("/run-connection", response_model=EvalRunRead, status_code=202)
async def trigger_connection_run(
    background_tasks: BackgroundTasks,
    connection_id: int = Query(...),
    connection_name: str | None = Query(default=None),
    dataset_name: str | None = Query(default=None),
    triggered_by: str = Query(default="user"),
    tags: list[str] | None = Query(default=None),
    question_ids: list[str] | None = Query(
        default=None,
        description="Run only these of the connection's golden questions (ids); with tags, both apply",
    ),
    model: str | None = Query(default=None),
    agent: EvalAgent = Query(default="current"),
    name: str | None = Query(default=None, max_length=RUN_NAME_MAX_LENGTH),
    time_shift: list[str] | None = Query(
        default=None,
        description='Time shift days back ("-7") or dates ("2023-10-07"); omit for the defaults',
    ),
    session: Session = Depends(get_session),
):
    """Evaluate a connection's golden questions: those with any of `tags`, or all."""
    if connection_id is None:
        raise HTTPException(
            status_code=400,
            detail="connection_id is required. Please select a catalog connection.",
        )
    try:
        conn_id = int(connection_id)
        if conn_id <= 0:
            raise ValueError()
    except (ValueError, TypeError):
        raise HTTPException(
            status_code=400,
            detail=f"Invalid connection_id: '{connection_id}'. Must be a positive integer.",
        )

    chosen_time_shift = _time_shift(time_shift)
    conn_name = connection_name if isinstance(connection_name, str) else None
    ds_name = (
        dataset_name
        if isinstance(dataset_name, str) and dataset_name
        else f"text2sql_connection_{conn_id}"
    )
    trig_by = triggered_by if isinstance(triggered_by, str) else "user"

    # 1. Fetch all golden questions for this connection from Jeen metadata
    questions: list[GoldenQuestion] = []
    tags_by_question: dict[str, list[str]] = {}
    try:
        jeen_pairs = await fetch_jeen_sql_pairs_with_tags(conn_id)
        if jeen_pairs:
            tags_by_question = {
                (p.get("question") or "").strip(): p["tags"] for p in jeen_pairs
            }
            existing_db_questions = session.exec(
                select(GoldenQuestion).where(GoldenQuestion.connection_id == conn_id)
            ).all()
            by_question_text = {q.question.strip(): q for q in existing_db_questions}

            for item in jeen_pairs:
                q_text = (item.get("question") or "").strip()
                sql = (
                    item.get("sql_statement")
                    or item.get("query")
                    or item.get("expected_sql")
                    or ""
                ).strip()
                if not q_text:
                    continue

                if q_text in by_question_text:
                    q = by_question_text[q_text]
                    if sql and q.expected_sql != sql:
                        q.expected_sql = sql
                        session.add(q)
                    questions.append(q)
                else:
                    q = GoldenQuestion(
                        connection_id=conn_id,
                        question=q_text,
                        expected_sql=sql,
                        difficulty=DifficultyLevel.simple,
                        question_type=QuestionType.simple,
                    )
                    session.add(q)
                    questions.append(q)

            session.commit()
            for q in questions:
                session.refresh(q)
    except Exception as e:
        logger.warning(
            f"[Eval] Failed to fetch golden questions from Jeen for connection {conn_id}: {e}"
        )
        raise _jeen_unreachable(conn_id, conn_name, e) from e

    if not questions:
        raise HTTPException(
            status_code=404,
            detail=f"No golden questions found for Connection {conn_id} ({conn_name or 'selected'}): neither it nor the general set has tests on Jeen metadata's Prompt tab. Add tests there before running an evaluation.",
        )

    selected_tags = list(dict.fromkeys(t for t in tags or [] if t)) or None
    selected = questions
    if selected_tags:
        selected = [
            q
            for q in questions
            if set(tags_by_question.get(q.question.strip(), [])) & set(selected_tags)
        ]
        if not selected:
            raise HTTPException(
                status_code=404,
                detail=f"No golden questions of Connection {conn_id} have the tags: {', '.join(selected_tags)}.",
            )
    chosen_ids = list(dict.fromkeys(q for q in question_ids or [] if q))
    if chosen_ids:
        known = {q.id for q in selected}
        selected = [q for q in selected if q.id in set(chosen_ids)]
        if not selected:
            raise HTTPException(
                status_code=404,
                detail=(
                    f"None of the chosen questions is one of Connection {conn_id}'s golden questions"
                    + (" with those tags." if selected_tags else ".")
                ),
            )
        missing = [q for q in chosen_ids if q not in known]
        if missing:
            logger.warning(
                f"[Eval] Run of connection {conn_id}: {len(missing)} chosen questions are not its golden questions"
            )
    question_ids = [q.id for q in selected] if (selected_tags or chosen_ids) else None

    # 2. The Langfuse dataset to sync (in the background task, see _sync_dataset).
    # It always holds all of the connection's questions; a tag-filtered run picks
    # some by id.
    payload: list[dict] | None = None
    if questions and langfuse_client.enabled:
        payload = [
            {
                "question_id": q.id,
                "question_text": q.question,
                "expected_sql": q.expected_sql,
                "connection_id": conn_id,
                "connection_name": conn_name,
                "difficulty": q.difficulty.value
                if hasattr(q.difficulty, "value")
                else str(q.difficulty),
                "question_type": q.question_type.value
                if hasattr(q.question_type, "value")
                else str(q.question_type),
            }
            for q in questions
        ]

    # 3. Create run record
    run = EvalRun(
        table_id=None,
        total_questions=len(selected),
        triggered_by=trig_by,
        connection_id=conn_id,
        connection_name=conn_name,
        dataset_id=ds_name,
        question_tags=selected_tags,
        question_ids=question_ids,
        # The previous agent has no model choice
        agent_model=(model or None) if agent != "previous" else None,
        agent=agent,
        name=_run_name(name),
        time_shift=chosen_time_shift,
        status=EvalStatus.running,
    )
    session.add(run)
    session.commit()
    session.refresh(run)

    # 4. Queue background evaluation pipeline
    background_tasks.add_task(
        _run_dataset_pipeline,
        ds_name,
        run.id,
        conn_id,
        question_ids,
        sync_payload=payload,
    )

    display_title = (
        f"Connection: {conn_name} (ID {conn_id})"
        if conn_name
        else f"Connection: {conn_id}"
    )
    return EvalRunRead.model_validate(
        run,
        update={
            "table_name": display_title,
            "connection_name": conn_name,
        },
    )


@router.get("/runs", response_model=list[EvalRunRead])
def list_runs(
    limit: int = Query(default=50, le=200),
    offset: int = Query(default=0),
    status: str | None = Query(default=None),
    table_id: str | None = Query(default=None),
    connection_id: int | None = Query(default=None),
    session: Session = Depends(get_session),
):
    query = (
        select(EvalRun, Table.name)
        .join(Table, EvalRun.table_id == Table.id, isouter=True)
        .order_by(EvalRun.created_at.desc())
        .limit(limit)
        .offset(offset)
    )
    if status:
        query = query.where(EvalRun.status == status)
    if table_id:
        query = query.where(EvalRun.table_id == table_id)
    if connection_id is not None:
        query = query.where(EvalRun.connection_id == connection_id)

    results = session.exec(query).all()
    running_ids = [run.id for run, _ in results if run.status == EvalStatus.running]
    completed_counts: dict[str, int] = {}
    if running_ids:
        completed_counts = dict(
            session.exec(
                select(EvalResult.run_id, func.count())
                .where(EvalResult.run_id.in_(running_ids))
                .group_by(EvalResult.run_id)
            ).all()
        )
    # Finished runs carry their saved final score; only running runs are scored
    # from the results saved so far
    results_by_run: dict[str, list[EvalResult]] = {}
    if running_ids:
        for result in session.exec(
            select(EvalResult).where(EvalResult.run_id.in_(running_ids))
        ).all():
            results_by_run.setdefault(result.run_id, []).append(result)
    runs = []
    for run, table_name in results:
        if table_name:
            t_name = table_name
        elif run.connection_name or run.connection_id is not None:
            c_name = run.connection_name or f"ID {run.connection_id}"
            t_name = f"Connection: {c_name}"
        elif run.triggered_by and run.triggered_by != "user":
            t_name = f"Dataset: {run.triggered_by}"
        else:
            t_name = "Catalog Evaluation"

        final_score, score_breakdown = _run_final_score(run, results_by_run.get(run.id))
        read = EvalRunRead.model_validate(
            run,
            update={
                "final_score": final_score,
                "score_breakdown": score_breakdown,
                "table_name": t_name,
                "connection_name": run.connection_name,
                "completed_questions": completed_counts.get(run.id, 0)
                if run.status == EvalStatus.running
                else None,
            },
        )
        runs.append(read)
    return runs


@router.get("/runs/{run_id}", response_model=EvalRunRead)
def get_run(run_id: str, session: Session = Depends(get_session)):
    result = session.exec(
        select(EvalRun, Table.name)
        .join(Table, EvalRun.table_id == Table.id, isouter=True)
        .where(EvalRun.id == run_id)
    ).first()

    if not result:
        raise HTTPException(status_code=404, detail="Eval run not found")

    run, table_name = result
    if table_name:
        t_name = table_name
    elif run.connection_name or run.connection_id is not None:
        c_name = run.connection_name or f"ID {run.connection_id}"
        t_name = f"Connection: {c_name}"
    elif run.triggered_by and run.triggered_by != "user":
        t_name = f"Dataset: {run.triggered_by}"
    else:
        t_name = "Catalog Evaluation"

    return EvalRunRead.model_validate(
        run,
        update={
            "table_name": t_name,
            "connection_name": run.connection_name,
        },
    )


@router.patch("/runs/{run_id}", response_model=EvalRunRead)
def rename_run(run_id: str, body: RunRename, session: Session = Depends(get_session)):
    """Name (or, with an empty name, unname) a run, while it runs or after."""
    run = session.get(EvalRun, run_id)
    if not run:
        raise HTTPException(status_code=404, detail="Eval run not found")
    run.name = _run_name(body.name)
    session.add(run)
    session.commit()
    return get_run(run_id, session)


@router.post("/runs/{run_id}/stop", response_model=EvalRunRead)
@router.post("/runs/{run_id}/cancel", response_model=EvalRunRead)
def stop_eval_run(run_id: str, session: Session = Depends(get_session)):
    """Stop/cancel an in-progress evaluation run."""
    run = session.get(EvalRun, run_id)
    if not run:
        raise HTTPException(status_code=404, detail="Eval run not found")

    if run.status == EvalStatus.running and run.rerun_question_ids:
        # Stopping a rerun keeps the run as it was before it
        run.rerun_question_ids = None
        run.rate_limited = None
        run.eval_job_id = None
        run.status = EvalStatus.completed
        session.add(run)
        session.commit()
        session.refresh(run)
    elif run.status == EvalStatus.running:
        run.status = EvalStatus.cancelled
        now = datetime.now()
        run.completed_at = now
        duration = (now - run.started_at).total_seconds()
        run.duration_seconds = max(0.0, round(duration, 2))
        run.failure_breakdown = {
            "cancelled": True,
            "message": "Evaluation stopped by user",
        }
        session.add(run)
        session.commit()
        session.refresh(run)

    t_name = run.table_id or "Unknown"
    if run.table_id:
        table = session.get(Table, run.table_id)
        if table:
            t_name = table.name
    elif run.connection_name or run.connection_id is not None:
        c_name = run.connection_name or f"ID {run.connection_id}"
        t_name = f"Connection: {c_name}"
    elif run.triggered_by and run.triggered_by != "user":
        t_name = f"Dataset: {run.triggered_by}"
    else:
        t_name = "Catalog Evaluation"

    return EvalRunRead.model_validate(
        run,
        update={
            "table_name": t_name,
            "connection_name": run.connection_name,
        },
    )


def _clean_question_id(question_id: str) -> str:
    return question_id.split(":")[-1] if ":" in question_id else question_id


@router.post("/runs/{run_id}/questions/{question_id}/stop-retry")
def stop_question_retry(
    run_id: str, question_id: str, session: Session = Depends(get_session)
):
    """Stop a question's LLM rate-limit retries: it is marked rate limited at once."""
    run = session.get(EvalRun, run_id)
    if not run:
        raise HTTPException(status_code=404, detail="Eval run not found")
    waiting = {
        _clean_question_id(w.get("question_id") or ""): w.get("question_id")
        for w in run.rate_limited or []
    }
    item_id = waiting.get(_clean_question_id(question_id))
    if run.status != EvalStatus.running or not run.eval_job_id or not item_id:
        raise HTTPException(
            status_code=409, detail="This question isn't waiting out a rate limit"
        )
    url = (
        f"{settings.EVALUATION_SERVICE_URL}/text-to-sql/evaluation/jobs/"
        f"{run.eval_job_id}/questions/{item_id}/stop-retry"
    )
    try:
        resp = requests.post(url, timeout=30)
    except requests.RequestException as exc:
        raise HTTPException(
            status_code=502, detail=f"Could not reach the evaluation service: {exc}"
        ) from exc
    if resp.status_code in (404, 409):
        raise HTTPException(
            status_code=409,
            detail="This question isn't waiting out a rate limit any more",
        )
    if resp.status_code >= 400:
        raise HTTPException(
            status_code=502,
            detail=f"Evaluation service: HTTP {resp.status_code} {resp.text[:200]}",
        )
    run.rate_limited = [
        w for w in run.rate_limited or [] if w.get("question_id") != item_id
    ] or None
    session.add(run)
    session.commit()
    return {"run_id": run_id, "question_id": question_id, "stopped": True}


class RerunRequest(BaseModel):
    # None: every question the rate limit stopped
    question_ids: list[str] | None = Field(default=None, max_length=500)


def _rate_limited_question_ids(run_id: str, session: Session) -> list[str]:
    return [
        r.question_id
        for r in session.exec(
            select(EvalResult).where(EvalResult.run_id == run_id)
        ).all()
        if (r.error_type or "").startswith(RATE_LIMITED)
    ]


@router.post("/runs/{run_id}/rerun", response_model=EvalRunRead, status_code=202)
def rerun_questions(
    run_id: str,
    background_tasks: BackgroundTasks,
    body: RerunRequest | None = None,
    session: Session = Depends(get_session),
):
    """
    Evaluate some of a finished run's questions again — by default every one the
    LLM rate limit stopped — with the run's agent, model and time shift. Their
    results replace the old ones and the run's score is recomputed.
    """
    run = session.get(EvalRun, run_id)
    if not run:
        raise HTTPException(status_code=404, detail="Eval run not found")
    if run.status == EvalStatus.running:
        raise HTTPException(status_code=409, detail="The run is still running")
    if not run.connection_id or not run.dataset_id:
        raise HTTPException(
            status_code=409, detail="Only connection and dataset runs can be rerun"
        )
    requested = (body.question_ids if body else None) or _rate_limited_question_ids(
        run_id, session
    )
    question_ids = list(dict.fromkeys(_clean_question_id(q) for q in requested if q))
    if not question_ids:
        raise HTTPException(
            status_code=404, detail="No rate-limited questions to rerun in this run"
        )
    run.status = EvalStatus.running
    run.rerun_question_ids = question_ids
    run.rate_limited = None
    session.add(run)
    session.commit()
    session.refresh(run)
    background_tasks.add_task(_rerun_pipeline, run.id, question_ids)
    return EvalRunRead.model_validate(
        run,
        update={
            "table_name": f"Connection: {run.connection_name or run.connection_id}",
            "connection_name": run.connection_name,
        },
    )


def _rerun_still_wanted(run_id: str) -> bool:
    with Session(engine) as session:
        run = session.get(EvalRun, run_id)
        return bool(run and run.status == EvalStatus.running and run.rerun_question_ids)


def _rerun_pipeline(run_id: str, question_ids: list[str]) -> None:
    """Evaluate the questions again and merge their results into the run."""
    with Session(engine) as session:
        run = session.get(EvalRun, run_id)
        if not run:
            return
        req: dict[str, Any] = {
            "dataset_name": run.dataset_id,
            "connection_id": run.connection_id,
            "question_ids": question_ids,
        }
        if run.agent_model:
            req["model"] = run.agent_model
        if run.agent and run.agent != "current":
            req["agent"] = run.agent
        offsets = time_shift_offsets(run.time_shift)
        if offsets:
            req["time_shift_offsets_days"] = offsets
        try:
            eval_resp = _call_run_new_evaluation(
                req,
                is_cancelled=lambda: not _rerun_still_wanted(run_id),
                on_progress=lambda job: _save_job_state(run, job, session),
            )
        except Exception as exc:
            session.refresh(run)
            if run.rerun_question_ids:
                logger.error(
                    f"[Eval] Rerun of run {run_id} failed: {exc}", exc_info=True
                )
                run.rerun_question_ids = None
                run.rate_limited = None
                run.eval_job_id = None
                run.status = EvalStatus.completed
                run.failure_breakdown = {
                    **(run.failure_breakdown or {}),
                    "rerun_error": str(exc)[:500],
                }
                session.add(run)
                session.commit()
            return
        session.refresh(run)
        if not run.rerun_question_ids:
            return  # stopped while it ran
        _merge_rerun_results(run, eval_resp.cases, session)
        session.commit()
        logger.info(
            f"[Eval] Run {run_id}: {len(question_ids)} questions evaluated again"
        )


def _merge_rerun_results(run: EvalRun, cases: list, session: Session) -> None:
    """Replace the rerun questions' results and recompute the run's scores."""
    rerun_ids = {_clean_question_id(c.question_id) for c in cases}
    for old in session.exec(
        select(EvalResult).where(EvalResult.run_id == run.id)
    ).all():
        if old.question_id in rerun_ids:
            session.delete(old)
    session.flush()
    save_case_results(
        run.id, cases, session, benchmark=run.triggered_by in BENCHMARK_DATASETS
    )
    session.flush()
    results = session.exec(select(EvalResult).where(EvalResult.run_id == run.id)).all()
    if results:
        contains = [
            (r.scores or {}).get("contains_accuracy", r.score) or 0.0 for r in results
        ]
        run.score = round(sum(contains) / len(contains), 4)
        passed = sum(1 for r in results if r.status == "pass")
        run.pass_rate = round(passed / len(results), 4)
        run.fail_rate = round(1.0 - run.pass_rate, 4)
        run.final_score, run.score_breakdown = results_score(list(results))
        shifts = [
            (r.scores or {}).get("time_shift")
            for r in results
            if (r.scores or {}).get("time_shift") is not None
        ]
        run.dimension_averages = {
            **(run.dimension_averages or {}),
            "contains_execution_accuracy": run.score,
            **(
                {"time_shift_score": round(sum(shifts) / len(shifts), 4)}
                if shifts
                else {}
            ),
        }
    run.failure_breakdown = {
        **{
            k: v
            for k, v in (run.failure_breakdown or {}).items()
            if k not in (RATE_LIMITED, "rerun_error")
        },
        **(
            {RATE_LIMITED: n}
            if (
                n := sum(
                    1 for r in results if (r.error_type or "").startswith(RATE_LIMITED)
                )
            )
            else {}
        ),
    }
    run.rerun_question_ids = None
    run.rate_limited = None
    run.eval_job_id = None
    run.status = EvalStatus.completed
    run.completed_at = datetime.now()
    session.add(run)


def _connection_run_questions(run: EvalRun, session: Session) -> list[GoldenQuestion]:
    """The golden questions a connection run covers (its tag selection, or all)."""
    query = select(GoldenQuestion).where(
        GoldenQuestion.connection_id == run.connection_id
    )
    if run.question_ids:
        query = query.where(GoldenQuestion.id.in_(run.question_ids))
    return list(session.exec(query).all())


def _question_trace(run: EvalRun, question_id: str) -> tuple[dict | None, str | None]:
    """A question's Langfuse record in a run, or why there is none."""
    # Either Langfuse will do: the configured one or the Langfuse Cloud fallback
    if not langfuse_sources():
        return None, "Langfuse is not configured."
    try:
        trace = fetch_question_trace(
            question_id, run.started_at, run.completed_at or datetime.now()
        )
    except requests.RequestException as e:
        logger.warning(f"[Eval] Langfuse read failed for question {question_id}: {e}")
        return None, "Could not read this question's details from Langfuse."
    if trace is None:
        return None, "Langfuse has no record of this question in this run yet."
    return trace, None


@router.get("/runs/{run_id}/questions/{question_id}")
def get_run_question(
    run_id: str, question_id: str, session: Session = Depends(get_session)
):
    """One question's result in a run, with everything Langfuse recorded for it."""
    run = session.get(EvalRun, run_id)
    question = session.get(GoldenQuestion, question_id)
    result = session.exec(
        select(EvalResult).where(
            EvalResult.run_id == run_id, EvalResult.question_id == question_id
        )
    ).first()
    # A benchmark question (e.g. BIRD) isn't a golden question: its result
    # holds the question as evaluated
    if not run or not (question or (result and result.question)):
        raise HTTPException(status_code=404, detail="Question result not found")
    trace, trace_unavailable_reason = _question_trace(run, question_id)

    return {
        "run_id": run_id,
        "question_id": question_id,
        "question": question.question if question else result.question,
        "expected_sql": question.expected_sql if question else result.expected_sql,
        "score": result.score if result else None,
        "status": result.status if result else None,
        "failure_type": result.error_type if result else None,
        # time shift when the question has one, else contains accuracy
        **dict(
            zip(
                ("final_score", "score_source"),
                question_score(result) if result else (None, None),
                strict=True,
            )
        ),
        "trace": trace,
        "trace_unavailable_reason": trace_unavailable_reason,
    }


def _sql_result(run: dict | None) -> dict | None:
    """A query's result rows, without the run's timing details."""
    if not run:
        return None
    return {
        "success": run.get("success"),
        "error": run.get("error"),
        "columns": run.get("columns") or [],
        "rows": run.get("rows") or [],
        "row_count": run.get("total_rows", run.get("row_count")),
        "truncated": bool(run.get("truncated") or run.get("truncated_by_executor")),
    }


@router.get("/runs/{run_id}/results")
def export_run_results(
    run_id: str,
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=10, ge=1, le=50),
    session: Session = Depends(get_session),
):
    """
    Every finished question of a run with its golden and generated SQL and
    the rows each returned, a page at a time (for scripts outside the app).
    Results come from Langfuse, so a page of 10 takes a few seconds; follow
    next_offset until it is null. Only finished runs: while a run is going,
    new results land between pages and rows would be skipped or repeated.
    """
    run = session.get(EvalRun, run_id)
    if not run:
        raise HTTPException(status_code=404, detail="Eval run not found")
    if run.status == EvalStatus.running:
        raise HTTPException(
            status_code=409,
            detail="The run is still going; export it once it has finished.",
        )
    total = len(
        session.exec(select(EvalResult.id).where(EvalResult.run_id == run_id)).all()
    )
    rows = session.exec(
        select(EvalResult, GoldenQuestion)
        .join(GoldenQuestion, EvalResult.question_id == GoldenQuestion.id)
        .where(EvalResult.run_id == run_id)
        .order_by(EvalResult.question_id)
        .offset(offset)
        .limit(limit)
    ).all()

    results = []
    for result, question in rows:
        trace, unavailable = _question_trace(run, question.id)
        trace = trace or {}
        score, score_source = question_score(result)
        results.append(
            {
                "question_id": question.id,
                "question": question.question,
                "status": result.status,
                "score": score,
                "score_source": score_source,
                "failure_type": result.error_type,
                # None only for results saved before per-metric scores were kept
                "scores": result.scores
                if result.scores is not None
                else {"contains_accuracy": result.score},
                "golden_sql": trace.get("expected_sql") or question.expected_sql,
                "generated_sql": trace.get("generated_sql"),
                # the generated SQL as it ran, when it was rewritten for the engine
                "executed_generated_sql": trace.get("executed_generated_sql"),
                "golden_result": _sql_result(trace.get("expected_run")),
                "generated_result": _sql_result(trace.get("generated_run")),
                "langfuse_url": trace.get("langfuse_url"),
                "details_unavailable_reason": unavailable,
            }
        )

    next_offset = offset + len(rows)
    run_final_score, _ = _run_final_score(
        run,
        session.exec(select(EvalResult).where(EvalResult.run_id == run_id)).all()
        if run.status == EvalStatus.running
        else None,
    )
    return {
        "run_id": run.id,
        "score": run_final_score,
        "connection_id": run.connection_id,
        "connection_name": run.connection_name,
        "name": run.name,
        "agent_model": run.agent_model,
        "agent": run.agent or "current",
        "status": run.status,
        "started_at": run.started_at,
        "total": total,
        "offset": offset,
        "next_offset": next_offset if next_offset < total else None,
        "results": results,
    }


@router.get("/runs/{run_id}/report")
def get_run_report(run_id: str, session: Session = Depends(get_session)):
    """Full structured report — matches the evaluation_pipeline.md format."""
    run = session.get(EvalRun, run_id)
    if not run:
        raise HTTPException(status_code=404, detail="Eval run not found")
    results = session.exec(select(EvalResult).where(EvalResult.run_id == run_id)).all()

    # fetch questions text for each question
    q_ids = [r.question_id for r in results]
    questions = session.exec(
        select(GoldenQuestion).where(GoldenQuestion.id.in_(q_ids))
    ).all()
    question_map = {q.id: q.question for q in questions}

    # Benchmark (BIRD) questions aren't golden questions of the connection, so
    # never fall back to listing the connection's own questions for them
    if (
        not results
        and (run.table_id or run.connection_id)
        and run.triggered_by != "bird"
    ):
        if run.table_id:
            fallback_questions = session.exec(
                select(GoldenQuestion).where(GoldenQuestion.table_id == run.table_id)
            ).all()
        else:
            fallback_questions = _connection_run_questions(run, session)
        is_running = run.status == EvalStatus.running
        err_msg = (
            (run.failure_breakdown or {}).get("error_message")
            or (run.failure_breakdown or {}).get("message")
            or ("evaluation_failed" if run.status == EvalStatus.failed else "failed")
        )
        per_question = [
            {
                "question_id": q.id,
                "question": q.question,
                "score": None if is_running else 0.0,
                "status": "pending" if is_running else "fail",
                "failure_type": None if is_running else err_msg,
                "scores": None,
            }
            for q in fallback_questions
        ]
    else:
        per_question = [
            {
                "question_id": r.question_id,
                "question": question_map.get(r.question_id)
                or r.question
                or r.question_id,
                "score": r.score,
                "status": r.status,
                "failure_type": r.error_type,
                # None for results saved before scores were kept
                "scores": r.scores,
                # time shift when the question has one, else contains accuracy
                **dict(
                    zip(("final_score", "score_source"), question_score(r), strict=True)
                ),
            }
            for r in results
        ]
        if (
            run.status == EvalStatus.running
            and run.connection_id
            and run.triggered_by != "bird"
        ):
            # Finished questions first, then the ones still being evaluated
            done = {r.question_id for r in results}
            per_question += [
                {
                    "question_id": q.id,
                    "question": q.question,
                    "score": None,
                    "status": "pending",
                    "failure_type": None,
                    "scores": None,
                }
                for q in _connection_run_questions(run, session)
                if q.id not in done
            ]

    rerunning = set(run.rerun_question_ids or [])
    if rerunning and run.status == EvalStatus.running:
        for q in per_question:
            if q["question_id"] in rerunning:
                q["status"] = "rerunning"
    rate_limited = (
        [
            {**w, "question_id": _clean_question_id(w.get("question_id") or "")}
            for w in (run.rate_limited or [])
        ]
        if run.status == EvalStatus.running
        else []
    )

    failure_breakdown = run.failure_breakdown or (
        {"evaluation_failed": run.total_questions or len(per_question)}
        if run.status == EvalStatus.failed
        else {}
    )

    score, score_breakdown = _run_final_score(
        run, results if run.status == EvalStatus.running else None
    )
    return {
        "run_id": run_id,
        "table_id": run.table_id,
        "overall_score": run.score,
        # time shift per question when it has one, else contains accuracy, averaged
        "score": score,
        "score_breakdown": score_breakdown,
        "pass_rate": run.pass_rate,
        "fail_rate": run.fail_rate,
        "total_questions": run.total_questions or len(per_question),
        # questions with a result so far (equals total_questions once completed)
        "completed_questions": len(results),
        "duration_seconds": run.duration_seconds,
        "status": run.status,
        "triggered_by": run.triggered_by,
        "name": run.name,
        "agent": run.agent or "current",
        "agent_model": run.agent_model,
        "promotion_run_id": run.promotion_run_id,
        "is_publishable": score is not None and score >= 0.50
        if run.status == EvalStatus.completed
        else False,
        "regression_detected": run.regression_detected,
        "regression_delta": run.regression_delta,
        "failure_breakdown": failure_breakdown,
        "dimension_averages": run.dimension_averages or {},
        "started_at": run.started_at.isoformat(),
        "completed_at": run.completed_at.isoformat() if run.completed_at else None,
        "per_question": per_question,
        # The time shift's days/dates this run chose (None = the defaults)
        "time_shift": run.time_shift,
        # Questions waiting out an LLM rate limit right now
        "rate_limited": rate_limited,
        "rerun_question_ids": run.rerun_question_ids,
        "rate_limited_count": sum(
            1 for r in results if (r.error_type or "").startswith(RATE_LIMITED)
        ),
    }


# ── Schedules ─────────────────────────────────────────────────────────────────


@router.get("/schedules", response_model=list[EvaluationScheduleRead])
def list_schedules(session: Session = Depends(get_session)):
    return session.exec(
        select(EvaluationSchedule).order_by(EvaluationSchedule.created_at.desc())
    ).all()


@router.post("/schedules", response_model=EvaluationScheduleRead, status_code=201)
def create_schedule(
    payload: EvaluationScheduleCreate, session: Session = Depends(get_session)
):
    schedule = EvaluationSchedule(**payload.model_dump())
    session.add(schedule)
    session.commit()
    session.refresh(schedule)
    return schedule


@router.put("/schedules/{schedule_id}", response_model=EvaluationScheduleRead)
def update_schedule(
    schedule_id: str,
    payload: EvaluationScheduleUpdate,
    session: Session = Depends(get_session),
):
    schedule = session.get(EvaluationSchedule, schedule_id)
    if not schedule:
        raise HTTPException(status_code=404, detail="Schedule not found")
    update_data = payload.model_dump(exclude_unset=True)
    for k, v in update_data.items():
        setattr(schedule, k, v)
    session.add(schedule)
    session.commit()
    session.refresh(schedule)
    return schedule


@router.delete("/schedules/{schedule_id}", status_code=204)
def delete_schedule(schedule_id: str, session: Session = Depends(get_session)):
    schedule = session.get(EvaluationSchedule, schedule_id)
    if not schedule:
        raise HTTPException(status_code=404, detail="Schedule not found")
    session.delete(schedule)
    session.commit()


# ── Analytics ─────────────────────────────────────────────────────────────────


@router.get("/analytics/trends")
def get_trends(
    days: int = Query(default=30),
    table_id: str | None = Query(default=None),
    session: Session = Depends(get_session),
):
    """Score and pass_rate over time. Returns one data point per completed run."""
    since = datetime.now() - timedelta(days=days)
    query = (
        select(EvalRun)
        .where(EvalRun.status == EvalStatus.completed, EvalRun.created_at >= since)
        .order_by(EvalRun.created_at.asc())
    )
    if table_id:
        query = query.where(EvalRun.table_id == table_id)

    runs = session.exec(query).all()

    # Group by day for sparkline data
    points = []
    for r in runs:
        # Get table name for each run (could be optimized with a join above)
        table = session.get(Table, r.table_id)
        points.append(
            {
                "run_id": r.id,
                "table_id": r.table_id,
                "table_name": table.name if table else r.table_id,
                "date": r.created_at.strftime("%Y-%m-%d"),
                "timestamp": r.created_at.isoformat(),
                "score": round(r.score, 3),
                "pass_rate": round(r.pass_rate, 3),
                "fail_rate": round(r.fail_rate, 3),
                "regression_detected": r.regression_detected,
            }
        )

    # Aggregate by date
    by_date: dict = {}
    for p in points:
        d = p["date"]
        if d not in by_date:
            by_date[d] = {"date": d, "scores": [], "pass_rates": [], "run_count": 0}
        by_date[d]["scores"].append(p["score"])
        by_date[d]["pass_rates"].append(p["pass_rate"])
        by_date[d]["run_count"] += 1

    daily = []
    for d, v in sorted(by_date.items()):
        daily.append(
            {
                "date": d,
                "avg_score": round(sum(v["scores"]) / len(v["scores"]), 3),
                "avg_pass_rate": round(sum(v["pass_rates"]) / len(v["pass_rates"]), 3),
                "run_count": v["run_count"],
            }
        )

    return {"runs": points, "daily": daily, "total_runs": len(runs)}


@router.get("/analytics/tables")
def get_table_analytics(session: Session = Depends(get_session)):
    """Per-table performance ranking."""
    tables = session.exec(select(Table)).all()
    result = []
    for t in tables:
        runs = session.exec(
            select(EvalRun)
            .where(EvalRun.table_id == t.id, EvalRun.status == EvalStatus.completed)
            .order_by(EvalRun.created_at.desc())
            .limit(10)
        ).all()

        if not runs:
            result.append(
                {
                    "table_id": t.id,
                    "table_name": t.name,
                    "status": t.status,
                    "latest_score": None,
                    "avg_score": None,
                    "pass_rate": None,
                    "run_count": 0,
                    "trend": "stable",
                    "failure_breakdown": {},
                }
            )
            continue

        latest = runs[0]
        scores = [r.score for r in runs]
        avg = round(sum(scores) / len(scores), 3)

        # Trend: compare latest 3 vs previous 3
        trend = "stable"
        if len(scores) >= 4:
            recent_avg = sum(scores[:2]) / 2
            older_avg = sum(scores[2:4]) / 2
            if recent_avg < older_avg - 0.05:
                trend = "declining"
            elif recent_avg > older_avg + 0.05:
                trend = "improving"

        result.append(
            {
                "table_id": t.id,
                "table_name": t.name,
                "status": t.status,
                "latest_score": round(latest.score, 3),
                "avg_score": avg,
                "pass_rate": round(latest.pass_rate, 3),
                "run_count": len(runs),
                "trend": trend,
                "last_run_at": latest.created_at.isoformat(),
                "failure_breakdown": latest.failure_breakdown or {},
            }
        )

    result.sort(key=lambda x: (x["latest_score"] is None, x["latest_score"] or 0))
    return result


@router.get("/compare")
def compare_runs(
    run1: str = Query(...),
    run2: str = Query(...),
    session: Session = Depends(get_session),
):
    """Side-by-side comparison of two eval runs."""
    r1 = session.get(EvalRun, run1)
    r2 = session.get(EvalRun, run2)
    if not r1 or not r2:
        raise HTTPException(status_code=404, detail="One or both runs not found")

    res1 = {
        r.question_id: r
        for r in session.exec(select(EvalResult).where(EvalResult.run_id == run1)).all()
    }
    res2 = {
        r.question_id: r
        for r in session.exec(select(EvalResult).where(EvalResult.run_id == run2)).all()
    }

    all_qids = set(res1) | set(res2)
    regressions = []
    improvements = []

    for qid in all_qids:
        s1 = res1[qid].score if qid in res1 else None
        s2 = res2[qid].score if qid in res2 else None
        if s1 is not None and s2 is not None:
            delta = s2 - s1
            if delta < -0.1:
                regressions.append(
                    {
                        "question_id": qid,
                        "run1_score": s1,
                        "run2_score": s2,
                        "delta": round(delta, 3),
                    }
                )
            elif delta > 0.1:
                improvements.append(
                    {
                        "question_id": qid,
                        "run1_score": s1,
                        "run2_score": s2,
                        "delta": round(delta, 3),
                    }
                )

    score_delta = round(r2.score - r1.score, 4)

    return {
        "run1": {
            "id": r1.id,
            "score": r1.score,
            "pass_rate": r1.pass_rate,
            "created_at": r1.created_at.isoformat(),
            "table_id": r1.table_id,
        },
        "run2": {
            "id": r2.id,
            "score": r2.score,
            "pass_rate": r2.pass_rate,
            "created_at": r2.created_at.isoformat(),
            "table_id": r2.table_id,
        },
        "score_delta": score_delta,
        "pass_rate_delta": round(r2.pass_rate - r1.pass_rate, 4),
        "regression_count": len(regressions),
        "improvement_count": len(improvements),
        "regressions": sorted(regressions, key=lambda x: x["delta"]),
        "improvements": sorted(improvements, key=lambda x: x["delta"], reverse=True),
        "verdict": "regression"
        if score_delta < -0.05
        else "improvement"
        if score_delta > 0.05
        else "stable",
    }


# ── Alerts ────────────────────────────────────────────────────────────────────


@router.get("/alerts", response_model=list[EvaluationAlertRead])
def list_alerts(
    acknowledged: bool | None = Query(default=None),
    limit: int = Query(default=50),
    session: Session = Depends(get_session),
):
    query = (
        select(EvaluationAlert).order_by(EvaluationAlert.created_at.desc()).limit(limit)
    )
    if acknowledged is not None:
        query = query.where(EvaluationAlert.acknowledged == acknowledged)
    return session.exec(query).all()


@router.post("/alerts/{alert_id}/acknowledge", response_model=EvaluationAlertRead)
def acknowledge_alert(alert_id: str, session: Session = Depends(get_session)):
    alert = session.get(EvaluationAlert, alert_id)
    if not alert:
        raise HTTPException(status_code=404, detail="Alert not found")
    alert.acknowledged = True
    session.add(alert)
    session.commit()
    session.refresh(alert)
    return alert


# ── System Health ──────────────────────────────────────────────────────────────


@router.get("/system-health")
def system_health(session: Session = Depends(get_session)):
    """Aggregate system health for the control center dashboard."""
    all_runs = session.exec(
        select(EvalRun)
        .where(EvalRun.status == EvalStatus.completed)
        .order_by(EvalRun.created_at.desc())
        .limit(100)
    ).all()

    unacked_alerts = session.exec(
        select(EvaluationAlert).where(not EvaluationAlert.acknowledged)
    ).all()

    total_tables = session.exec(select(Table)).all()
    production_tables = [t for t in total_tables if t.status == "production"]

    latest_run = all_runs[0] if all_runs else None

    if all_runs:
        valid_scores = [r.score for r in all_runs if r.score is not None]
        global_score = (
            round(sum(valid_scores) / len(valid_scores), 3) if valid_scores else None
        )

        valid_pass_rates = [r.pass_rate for r in all_runs if r.pass_rate is not None]
        global_pass_rate = (
            round(sum(valid_pass_rates) / len(valid_pass_rates), 3)
            if valid_pass_rates
            else None
        )
    else:
        global_score = None
        global_pass_rate = None

    # Top failing tables (lowest avg score)
    table_scores: dict[str, list[float]] = {}
    for r in all_runs:
        if r.table_id is not None and r.score is not None:
            table_scores.setdefault(r.table_id, []).append(r.score)

    failing_tables = []
    for tid, scores in table_scores.items():
        avg = sum(scores) / len(scores)
        if avg < LOW_SCORE_THRESHOLD:
            table = session.get(Table, tid)
            failing_tables.append(
                {
                    "table_id": tid,
                    "table_name": table.name if table else tid[:8],
                    "avg_score": round(avg, 3),
                    "failure_rate": round(1 - avg, 3),
                }
            )

    failing_tables.sort(key=lambda x: x["avg_score"])  # type: ignore[return-value]

    # Recent runs (last 10)
    recent_runs = [
        {
            "run_id": r.id,
            "table_id": r.table_id,
            "score": r.score,
            "pass_rate": r.pass_rate,
            "status": r.status,
            "triggered_by": r.triggered_by,
            "created_at": r.created_at.isoformat(),
            "regression_detected": r.regression_detected,
        }
        for r in all_runs[:10]
    ]

    return {
        "global_score": global_score,
        "global_pass_rate": global_pass_rate,
        "active_alerts": len(unacked_alerts),
        "critical_alerts": sum(
            1 for a in unacked_alerts if a.severity == AlertSeverity.critical
        ),
        "last_evaluation": latest_run.created_at.isoformat() if latest_run else None,
        "total_tables": len(total_tables),
        "production_tables": len(production_tables),
        "total_runs_today": sum(
            1 for r in all_runs if r.created_at.date() == datetime.now().date()
        ),
        "top_failing_tables": failing_tables[:5],
        "recent_runs": recent_runs,
        "system_status": "critical"
        if any(a.severity == AlertSeverity.critical for a in unacked_alerts)
        else "warning"
        if unacked_alerts
        else "healthy",
    }
