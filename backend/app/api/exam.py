import io
import json
import logging
import os
import re
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, UploadFile, status
from fastapi.responses import Response as FastApiResponse
from fastapi.concurrency import run_in_threadpool
import pandas as pd
from sqlalchemy import delete, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.core.security import (
    create_access_token,
    enforce_exam_device_and_browser_policy,
    get_subject_institute_id,
    require_admin,
    require_student,
    require_teacher,
    require_tenant_institute_id,
)
from app.db.models import (
    Exam,
    ExamAssignment,
    ExamLog,
    ExamSession,
    Institute,
    InstituteSettings,
    Question,
    Response,
    Student,
)
from app.db.session import get_db
from app.services.audit_service import record_audit_log
from app.services.credit_service import consume_institute_credit_atomic
from app.schemas.exam import (
    AnswerSubmit,
    BulkQuestionImportResult,
    GenerateAiMcqsRequest,
    PublishCoachingExamRequest,
    PublishCoachingExamResponse,
    QuestionAdminOut,
    QuestionCreate,
    QuestionOut,
    ResponseOut,
)
from app.services.question_shuffler import generate_student_paper

router = APIRouter(prefix="/exam", tags=["exam"])
logger = logging.getLogger(__name__)
settings = get_settings()


async def _latest_session(
    db: AsyncSession,
    student_id: int,
    subject: dict[str, object],
) -> ExamSession | None:
    session_id = subject.get("session_id")
    if session_id:
        result = await db.execute(
            select(ExamSession).where(
                ExamSession.id == int(session_id),
                ExamSession.student_id == student_id,
            )
        )
        session = result.scalar_one_or_none()
        if session:
            return session

    result = await db.execute(
        select(ExamSession)
        .where(
            ExamSession.student_id == student_id,
            ExamSession.end_time.is_(None),
        )
        .order_by(ExamSession.start_time.desc())
        .limit(1)
    )
    session = result.scalar_one_or_none()
    if session:
        return session

    result = await db.execute(
        select(ExamSession)
        .where(ExamSession.student_id == student_id)
        .order_by(ExamSession.start_time.desc())
        .limit(1)
    )
    return result.scalar_one_or_none()


@router.get("/questions", response_model=list[QuestionOut])
async def get_questions(
    request: Request,
    db: AsyncSession = Depends(get_db),
    subject: dict[str, object] = Depends(require_student),
) -> list[QuestionOut]:
    exam_id = subject.get("exam_id")
    inst_id = get_subject_institute_id(subject)

    if exam_id:
        exam_obj = await db.get(Exam, int(exam_id))
        if exam_obj and exam_obj.proctor_config_json:
            try:
                enforce_exam_device_and_browser_policy(request, json.loads(exam_obj.proctor_config_json))
            except ValueError:
                pass

    questions = []
    if exam_id:
        res = await db.execute(
            select(Question).where(Question.exam_id == int(exam_id)).order_by(Question.id)
        )
        questions = res.scalars().all()

    if not questions and inst_id is not None:
        res = await db.execute(
            select(Question)
            .where(Question.institute_id == int(inst_id))
            .order_by(Question.id)
        )
        questions = res.scalars().all()

    if not questions:
        res = await db.execute(
            select(Question)
            .where(Question.institute_id.is_(None))
            .order_by(Question.id)
        )
        questions = res.scalars().all()
        if not questions:
            res = await db.execute(select(Question).order_by(Question.id))
            questions = res.scalars().all()

    student_id = int(subject.get("student_id", 1))

    # Deterministic shuffling per student
    shuffled = generate_student_paper(questions, student_seed=student_id)
    return [
        QuestionOut(
            id=item["id"],
            question=item["question"],
            options=item["options"],
            option_ids=item["shuffledOrder"],
        )
        for item in shuffled
    ]


@router.get("/session-status")
async def get_exam_session_status(
    db: AsyncSession = Depends(get_db),
    subject: dict[str, object] = Depends(require_student),
) -> dict[str, Any]:
    """Returns authoritative server-side remaining time, deadline and submission status."""
    student_id = int(subject["student_id"])
    now = datetime.now(timezone.utc)
    session = await _latest_session(db, student_id, subject)
    if not session:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No active exam session found for candidate.",
        )

    duration_mins = int(subject.get("duration_minutes") or 60)
    session_start = session.start_time
    if session_start.tzinfo is None:
        session_start = session_start.replace(tzinfo=timezone.utc)
    else:
        session_start = session_start.astimezone(timezone.utc)

    elapsed_seconds = max(0, int((now - session_start).total_seconds()))
    total_seconds = duration_mins * 60
    remaining_seconds = max(0, total_seconds - elapsed_seconds)
    is_submitted = (session.end_time is not None) or (remaining_seconds == 0)

    # Enforce auto-submit timestamp if timer ran out
    if remaining_seconds == 0 and session.end_time is None:
        session.end_time = now
        await db.commit()

    return {
        "session_id": session.id,
        "student_id": student_id,
        "roll_no": str(subject.get("roll_no") or ""),
        "candidate_name": str(subject.get("candidate_name") or ""),
        "start_time": session_start.isoformat(),
        "duration_minutes": duration_mins,
        "server_time": now.isoformat(),
        "elapsed_seconds": elapsed_seconds,
        "remaining_seconds": 0 if is_submitted else remaining_seconds,
        "is_submitted": is_submitted,
        "submitted_at": session.end_time.isoformat() if session.end_time else None,
    }


@router.get("/my-answers")
async def get_my_answers(
    db: AsyncSession = Depends(get_db),
    subject: dict[str, object] = Depends(require_student),
) -> dict[str, Any]:
    """Retrieves all candidate responses directly from database for 100% reload recovery."""
    student_id = int(subject["student_id"])
    result = await db.execute(select(Response).where(Response.student_id == student_id))
    responses = result.scalars().all()
    answers_map = {str(r.question_id): r.selected_option for r in responses}
    return {
        "student_id": student_id,
        "total_answered": len(answers_map),
        "answers": answers_map,
        "synced_at": datetime.now(timezone.utc).isoformat(),
    }


@router.post("/answers", response_model=ResponseOut)
async def submit_answer(
    payload: AnswerSubmit,
    db: AsyncSession = Depends(get_db),
    subject: dict[str, object] = Depends(require_student),
) -> ResponseOut:
    student_id = int(subject["student_id"])

    # 1. Validate session ownership and active status
    session = await _latest_session(db, student_id, subject)
    if session is None or session.student_id != student_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Active exam session not found or unauthorized.",
        )

    # 2. Block answer tampering if session is already finalized/submitted
    if session.end_time is not None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Exam has already been submitted. Answer modifications are rejected.",
        )

    # 3. Enforce server-side examination deadline
    duration_mins = int(subject.get("duration_minutes") or 60)
    grace_seconds = getattr(settings, "AUTO_SUBMIT_GRACE_SECONDS", 60)
    submitted_at = datetime.now(timezone.utc)
    session_start = session.start_time
    if session_start.tzinfo is None:
        session_start = session_start.replace(tzinfo=timezone.utc)
    else:
        session_start = session_start.astimezone(timezone.utc)

    elapsed_seconds = (submitted_at - session_start).total_seconds()
    max_seconds = (duration_mins * 60) + grace_seconds

    if elapsed_seconds > max_seconds:
        session.end_time = submitted_at
        await db.commit()
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Exam time limit has expired. Responses are locked.",
        )

    question = await db.get(Question, payload.question_id)
    if question is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Question not found.",
        )

    result = await db.execute(
        select(Response).where(
            Response.student_id == student_id,
            Response.question_id == payload.question_id,
        )
    )
    response = result.scalar_one_or_none()

    if response:
        response.selected_option = payload.selected_option
        response.timestamp = submitted_at
        if response.session_id is None:
            response.session_id = session.id
        if response.institute_id is None:
            response.institute_id = session.institute_id
        if response.exam_id is None:
            response.exam_id = session.exam_id
        await db.commit()
    else:
        db.add(
            Response(
                institute_id=session.institute_id or get_subject_institute_id(subject),
                exam_id=session.exam_id or subject.get("exam_id"),
                session_id=session.id,
                student_id=student_id,
                question_id=payload.question_id,
                selected_option=payload.selected_option,
                timestamp=submitted_at,
            )
        )
        try:
            await db.commit()
        except IntegrityError:
            await db.rollback()
            existing = (
                await db.execute(
                    select(Response).where(
                        Response.student_id == student_id,
                        Response.question_id == payload.question_id,
                    )
                )
            ).scalar_one_or_none()
            if existing:
                existing.selected_option = payload.selected_option
                existing.timestamp = submitted_at
                await db.commit()

    return ResponseOut(
        question_id=payload.question_id,
        selected_option=payload.selected_option,
        submitted_at=submitted_at,
        saved=True,
    )


@router.post("/timestamp")
async def save_timestamp(
    event: str,
    db: AsyncSession = Depends(get_db),
    subject: dict[str, object] = Depends(require_student),
) -> dict[str, str]:
    student_id = int(subject["student_id"])
    timestamp = datetime.now(timezone.utc)
    normalized_event = event.strip().upper().replace("-", "_").replace(" ", "_")
    session = await _latest_session(db, student_id, subject)

    if normalized_event in {"END", "EXAM_END", "SUBMIT"}:
        if session:
            if session.end_time is not None:
                # Idempotent single finalization: already finalized
                return {
                    "event": normalized_event,
                    "timestamp": session.end_time.isoformat(),
                    "status": "already_submitted",
                }
            session.end_time = timestamp

    db.add(
        ExamLog(
            student_id=student_id,
            session_id=session.id if session else None,
            event_type=normalized_event,
            timestamp=timestamp,
            details=(
                f'{{"source":"exam_timestamp","session_id":'
                f'{session.id if session else "null"}}}'
            ),
        )
    )
    await db.commit()
    return {"event": normalized_event, "timestamp": timestamp.isoformat(), "status": "recorded"}


@router.get("/admin/questions", response_model=list[QuestionAdminOut])
async def list_admin_questions(
    search: str | None = Query(default=None),
    subject_name: str | None = Query(default=None),
    difficulty: str | None = Query(default=None),
    review_status: str | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
    admin: dict[str, object] = Depends(require_teacher),
) -> list[QuestionAdminOut]:
    tenant_id = require_tenant_institute_id(admin)
    stmt = select(Question).order_by(Question.id.desc())
    if tenant_id is not None:
        stmt = stmt.where(Question.institute_id == tenant_id)
    if subject_name:
        stmt = stmt.where(Question.subject_name == subject_name.strip())
    if difficulty:
        stmt = stmt.where(Question.difficulty == difficulty.strip())
    if review_status:
        stmt = stmt.where(Question.review_status == review_status.strip().upper())
    result = await db.execute(stmt)
    questions = result.scalars().all()
    if search:
        term = search.strip().lower()
        questions = [
            q for q in questions
            if term in q.question_text.lower() or (q.topic and term in q.topic.lower())
        ]
    return [
        QuestionAdminOut(
            id=q.id,
            question=q.question_text,
            option_a=q.option_a,
            option_b=q.option_b,
            option_c=q.option_c,
            option_d=q.option_d,
            correct_option=q.correct_option,
            exam_id=q.exam_id,
            subject_name=q.subject_name,
            topic=q.topic,
            difficulty=q.difficulty,
            marks=q.marks,
            negative_marks=q.negative_marks,
            explanation=q.explanation,
            source=q.source,
            review_status=q.review_status,
        )
        for q in questions
    ]


@router.put("/admin/questions/{question_id}", response_model=QuestionAdminOut)
async def update_admin_question(
    question_id: int,
    payload: QuestionCreate,
    subject_name: str | None = Query(default=None),
    topic: str | None = Query(default=None),
    difficulty: str | None = Query(default=None),
    review_status: str | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
    admin: dict[str, object] = Depends(require_teacher),
) -> QuestionAdminOut:
    tenant_id = require_tenant_institute_id(admin)
    q = await db.get(Question, question_id)
    if not q:
        raise HTTPException(status_code=404, detail="Question not found")
    if tenant_id is not None and q.institute_id != tenant_id:
        raise HTTPException(status_code=403, detail="Access denied: Question belongs to another institute.")
    q.question_text = payload.question_text
    q.option_a = payload.option_a
    q.option_b = payload.option_b
    q.option_c = payload.option_c
    q.option_d = payload.option_d
    q.correct_option = payload.correct_option
    if subject_name is not None:
        q.subject_name = subject_name.strip() or None
    if topic is not None:
        q.topic = topic.strip() or None
    if difficulty is not None:
        q.difficulty = difficulty.strip()
    if review_status is not None:
        q.review_status = review_status.strip().upper()
    await db.commit()
    await db.refresh(q)
    return QuestionAdminOut(
        id=q.id,
        question=q.question_text,
        option_a=q.option_a,
        option_b=q.option_b,
        option_c=q.option_c,
        option_d=q.option_d,
        correct_option=q.correct_option,
        exam_id=q.exam_id,
        subject_name=q.subject_name,
        topic=q.topic,
        difficulty=q.difficulty,
        marks=q.marks,
        negative_marks=q.negative_marks,
        explanation=q.explanation,
        source=q.source,
        review_status=q.review_status,
    )


@router.post("/admin/questions", response_model=QuestionAdminOut, status_code=status.HTTP_201_CREATED)
async def create_admin_question(
    payload: QuestionCreate,
    db: AsyncSession = Depends(get_db),
    admin: dict[str, object] = Depends(require_teacher),
) -> QuestionAdminOut:
    tenant_id = require_tenant_institute_id(admin)
    question = Question(
        institute_id=tenant_id,
        created_by_user_id=int(admin["user_id"]) if admin.get("user_id") else None,
        question_text=payload.question_text,
        option_a=payload.option_a,
        option_b=payload.option_b,
        option_c=payload.option_c,
        option_d=payload.option_d,
        correct_option=payload.correct_option,
    )
    db.add(question)
    await db.commit()
    await db.refresh(question)
    return QuestionAdminOut(
        id=question.id,
        question=question.question_text,
        option_a=question.option_a,
        option_b=question.option_b,
        option_c=question.option_c,
        option_d=question.option_d,
        correct_option=question.correct_option,
    )


@router.delete("/admin/questions/all")
async def delete_all_admin_questions(
    db: AsyncSession = Depends(get_db),
    admin: dict[str, object] = Depends(require_admin),
) -> dict[str, str]:
    """Deletes MCQ questions scoped to the caller's institute (or all if Super Admin)."""
    tenant_id = require_tenant_institute_id(admin)
    stmt = delete(Question)
    if tenant_id is not None:
        stmt = stmt.where(Question.institute_id == tenant_id)
    await db.execute(stmt)
    await db.commit()
    return {"status": "cleared", "message": "Objective questions have been deleted."}


@router.delete("/admin/questions/{question_id}")
async def delete_admin_question(
    question_id: int,
    force: bool = Query(default=False),
    db: AsyncSession = Depends(get_db),
    admin: dict[str, object] = Depends(require_teacher),
) -> dict[str, str | int]:
    tenant_id = require_tenant_institute_id(admin)
    question = await db.get(Question, question_id)
    if not question:
        raise HTTPException(status_code=404, detail="Question not found")
    if tenant_id is not None and question.institute_id != tenant_id:
        raise HTTPException(status_code=403, detail="Access denied: Question belongs to another institute.")
    if not force:
        used = (
            await db.execute(select(Response.id).where(Response.question_id == question_id).limit(1))
        ).first()
        if used:
            raise HTTPException(
                status_code=409,
                detail="Question has student responses. Pass force=true to override deletion.",
            )
    await db.delete(question)
    await db.commit()
    return {"status": "deleted", "question_id": question_id}


# ---------------------------------------------------------------------------
# BULK MCQ IMPORT & AUTOMATION SUITE
# ---------------------------------------------------------------------------

def _parse_sheet_to_questions(content: bytes, filename: str) -> tuple[list[dict], list[str]]:
    lower_fn = filename.lower()
    errors: list[str] = []
    try:
        if lower_fn.endswith(".csv"):
            df = pd.read_csv(io.BytesIO(content))
        else:
            df = pd.read_excel(io.BytesIO(content))
    except Exception as e:
        return [], [f"Failed to read file: {e}"]

    df = df.dropna(how="all")
    if df.empty:
        return [], ["The uploaded file is empty."]

    header_map: dict[str, str] = {}
    for col in df.columns:
        norm = re.sub(r"[\s\-_.\t/()]+", "_", str(col).strip().lower()).strip("_")
        if norm in {"question", "question_text", "question_statement", "problem", "q", "statement"}:
            header_map["question"] = col
        elif norm in {"option_a", "optiona", "opt_a", "opta", "a", "option_1", "choice_a"}:
            header_map["option_a"] = col
        elif norm in {"option_b", "optionb", "opt_b", "optb", "b", "option_2", "choice_b"}:
            header_map["option_b"] = col
        elif norm in {"option_c", "optionc", "opt_c", "optc", "c", "option_3", "choice_c"}:
            header_map["option_c"] = col
        elif norm in {"option_d", "optiond", "opt_d", "optd", "d", "option_4", "choice_d"}:
            header_map["option_d"] = col
        elif norm in {"correct_option", "correct_answer", "answer", "ans", "correct", "key", "right_answer"}:
            header_map["correct_option"] = col

    missing = [req for req in ["question", "option_a", "option_b", "option_c", "option_d", "correct_option"] if req not in header_map]
    if missing:
        return [], [f"Missing required columns: {', '.join(missing)}. Please download and use the provided template."]

    parsed: list[dict] = []
    for idx, row in df.iterrows():
        row_num = idx + 2
        q_val = row[header_map["question"]]
        q_text = str(q_val).strip() if pd.notna(q_val) else ""
        if not q_text:
            continue

        opt_a = str(row[header_map["option_a"]]).strip() if pd.notna(row[header_map["option_a"]]) else ""
        opt_b = str(row[header_map["option_b"]]).strip() if pd.notna(row[header_map["option_b"]]) else ""
        opt_c = str(row[header_map["option_c"]]).strip() if pd.notna(row[header_map["option_c"]]) else ""
        opt_d = str(row[header_map["option_d"]]).strip() if pd.notna(row[header_map["option_d"]]) else ""
        raw_ans = str(row[header_map["correct_option"]]).strip() if pd.notna(row[header_map["correct_option"]]) else ""

        if not (opt_a and opt_b and opt_c and opt_d):
            errors.append(f"Row {row_num}: Options A, B, C, and D are all required.")
            continue

        ans_upper = raw_ans.upper()
        correct: str | None = None
        if ans_upper in {"A", "B", "C", "D"}:
            correct = ans_upper
        elif ans_upper in {"1", "OPT 1", "OPTION 1", "OPTION A"}:
            correct = "A"
        elif ans_upper in {"2", "OPT 2", "OPTION 2", "OPTION B"}:
            correct = "B"
        elif ans_upper in {"3", "OPT 3", "OPTION 3", "OPTION C"}:
            correct = "C"
        elif ans_upper in {"4", "OPT 4", "OPTION 4", "OPTION D"}:
            correct = "D"
        else:
            raw_clean = raw_ans.lower()
            if raw_clean == opt_a.lower():
                correct = "A"
            elif raw_clean == opt_b.lower():
                correct = "B"
            elif raw_clean == opt_c.lower():
                correct = "C"
            elif raw_clean == opt_d.lower():
                correct = "D"
            else:
                errors.append(f"Row {row_num}: Answer '{raw_ans}' does not match A, B, C, D or any option text.")
                continue

        parsed.append({
            "question_text": q_text,
            "option_a": opt_a,
            "option_b": opt_b,
            "option_c": opt_c,
            "option_d": opt_d,
            "correct_option": correct,
        })

    return parsed, errors


@router.post("/admin/questions/upload-sheet", response_model=BulkQuestionImportResult)
async def upload_questions_sheet(
    file: UploadFile = File(...),
    db: AsyncSession = Depends(get_db),
    admin: dict[str, object] = Depends(require_teacher),
) -> BulkQuestionImportResult:
    """Imports objective MCQs in bulk from Excel (.xlsx, .xls) or CSV spreadsheet."""
    tenant_id = require_tenant_institute_id(admin)
    filename = file.filename or ""
    if not (filename.lower().endswith(".xlsx") or filename.lower().endswith(".xls") or filename.lower().endswith(".csv")):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="File must be an Excel spreadsheet (.xlsx, .xls) or CSV (.csv).",
        )

    content = await file.read()
    if not content:
        raise HTTPException(status_code=400, detail="Uploaded file is empty.")
    if len(content) > settings.MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="Uploaded file exceeds 10 MB limit.")

    parsed_rows, errors = await run_in_threadpool(_parse_sheet_to_questions, content, filename)

    if not parsed_rows and errors:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"message": "Could not parse questions", "errors": errors},
        )

    new_questions = [
        Question(
            institute_id=tenant_id,
            created_by_user_id=int(admin["user_id"]) if admin.get("user_id") else None,
            question_text=r["question_text"],
            option_a=r["option_a"],
            option_b=r["option_b"],
            option_c=r["option_c"],
            option_d=r["option_d"],
            correct_option=r["correct_option"],
        )
        for r in parsed_rows
    ]

    db.add_all(new_questions)
    await db.commit()

    return BulkQuestionImportResult(
        status="success",
        imported_count=len(new_questions),
        skipped_count=len(errors),
        errors=errors[:20],
    )


@router.post("/admin/questions/bulk", response_model=BulkQuestionImportResult)
async def create_bulk_questions(
    payload: list[QuestionCreate],
    db: AsyncSession = Depends(get_db),
    admin: dict[str, object] = Depends(require_teacher),
) -> BulkQuestionImportResult:
    """Inserts a list of parsed questions into the database in a single transaction."""
    if not payload:
        raise HTTPException(status_code=400, detail="Question list cannot be empty.")

    tenant_id = require_tenant_institute_id(admin)
    new_questions = [
        Question(
            institute_id=tenant_id,
            created_by_user_id=int(admin["user_id"]) if admin.get("user_id") else None,
            question_text=p.question_text,
            option_a=p.option_a,
            option_b=p.option_b,
            option_c=p.option_c,
            option_d=p.option_d,
            correct_option=p.correct_option,
        )
        for p in payload
    ]

    db.add_all(new_questions)
    await db.commit()

    return BulkQuestionImportResult(
        status="success",
        imported_count=len(new_questions),
        skipped_count=0,
    )


@router.get("/admin/questions/sample-template")
async def download_question_template(
    format: str = Query("xlsx"),
    _admin: dict[str, object] = Depends(require_admin),
):
    """Generates a downloadable Excel or CSV question template."""
    sample_data = [
        {
            "Question": "Which data structure follows the LIFO (Last-In-First-Out) principle?",
            "Option A": "Queue",
            "Option B": "Stack",
            "Option C": "Array",
            "Option D": "Linked List",
            "Correct Answer": "B",
        },
        {
            "Question": "What is the average time complexity of searching in a Binary Search Tree?",
            "Option A": "O(1)",
            "Option B": "O(n)",
            "Option C": "O(log n)",
            "Option D": "O(n^2)",
            "Correct Answer": "C",
        },
        {
            "Question": "Which protocol is used for secure communication over the web?",
            "Option A": "HTTP",
            "Option B": "FTP",
            "Option C": "HTTPS",
            "Option D": "SMTP",
            "Correct Answer": "C",
        },
        {
            "Question": "Which SQL keyword is used to sort the result-set in descending order?",
            "Option A": "SORT DESC",
            "Option B": "ORDER BY ... DESC",
            "Option C": "GROUP BY DESC",
            "Option D": "ALIGN DESC",
            "Correct Answer": "B",
        },
        {
            "Question": "Which of the following is volatile primary memory in a computer?",
            "Option A": "ROM",
            "Option B": "Hard Disk Drive",
            "Option C": "RAM",
            "Option D": "SSD",
            "Correct Answer": "C",
        },
    ]

    df = pd.DataFrame(sample_data)

    if format.lower() == "csv":
        csv_buffer = io.StringIO()
        df.to_csv(csv_buffer, index=False)
        return FastApiResponse(
            content=csv_buffer.getvalue(),
            media_type="text/csv",
            headers={"Content-Disposition": 'attachment; filename="mcq_questions_template.csv"'},
        )
    else:
        out = io.BytesIO()
        with pd.ExcelWriter(out, engine="openpyxl") as writer:
            df.to_excel(writer, index=False, sheet_name="MCQs")
        return FastApiResponse(
            content=out.getvalue(),
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": 'attachment; filename="mcq_questions_template.xlsx"'},
        )


def _generate_mcqs_via_gemini(api_key: str, model_name: str, prompt: str) -> str:
    try:
        import google.generativeai as genai_legacy
        genai_legacy.configure(api_key=api_key)
        model = genai_legacy.GenerativeModel(model_name)
        resp = model.generate_content(prompt)
        return getattr(resp, "text", "") or ""
    except ImportError:
        from google import genai
        client = genai.Client(api_key=api_key)
        resp = client.models.generate_content(model=model_name, contents=prompt)
        return getattr(resp, "text", "") or ""


@router.post("/admin/questions/generate-ai-mcqs")
async def generate_ai_mcqs(
    payload: GenerateAiMcqsRequest,
    db: AsyncSession = Depends(get_db),
    admin: dict[str, object] = Depends(require_teacher),
) -> dict:
    """Generates objective MCQs using Gemini AI (with transparent fallback flag)."""
    settings = get_settings()
    tenant_id = require_tenant_institute_id(admin)
    api_key = getattr(settings, "GEMINI_API_KEY", "") or os.environ.get("GEMINI_API_KEY", "")
    questions_list: list[dict] = []
    used_fallback = False

    if api_key and getattr(settings, "GEMINI_REMOTE_ENABLED", True):
        try:
            prompt = (
                f"Generate exactly {payload.count} multiple choice questions (MCQs) for the topic '{payload.topic}' with difficulty '{payload.difficulty}'.\n"
                "Return ONLY a raw JSON array of objects with keys:\n"
                '  "question_text": "question statement",\n'
                '  "option_a": "choice A",\n'
                '  "option_b": "choice B",\n'
                '  "option_c": "choice C",\n'
                '  "option_d": "choice D",\n'
                '  "correct_option": "A", "B", "C", or "D"\n'
                "No markdown, no backticks, only JSON array."
            )
            model_name = getattr(settings, "GEMINI_MODEL", "gemini-flash-latest")
            raw = await run_in_threadpool(_generate_mcqs_via_gemini, api_key, model_name, prompt)
            raw = re.sub(r"^```(?:json)?\s*", "", raw.strip(), flags=re.IGNORECASE)
            raw = re.sub(r"\s*```$", "", raw.strip()).strip()
            loaded = json.loads(raw)
            if isinstance(loaded, list):
                for item in loaded:
                    if "question_text" in item and "option_a" in item and "correct_option" in item:
                        correct = str(item["correct_option"]).strip().upper()
                        if correct in {"A", "B", "C", "D"}:
                            questions_list.append({
                                "question_text": str(item["question_text"]).strip(),
                                "option_a": str(item["option_a"]).strip(),
                                "option_b": str(item["option_b"]).strip(),
                                "option_c": str(item["option_c"]).strip(),
                                "option_d": str(item["option_d"]).strip(),
                                "correct_option": correct,
                            })
        except Exception as e:
            logger.warning(f"Gemini MCQ generation failed: {e}. Falling back to domain generator.")

    if not questions_list:
        used_fallback = True
        templates = [
            ("Which concept in {topic} is primarily used to optimize time performance?", "Caching / Memoization", "Infinite Recursion", "Linear Searching", "Random Delay", "A"),
            ("What is a core advantage of using {topic} in enterprise systems?", "Modularity and maintainability", "Guaranteed zero memory usage", "Elimination of all errors", "Automatic hardware acceleration", "A"),
            ("Which of the following is considered an anti-pattern when designing {topic}?", "Tight coupling of components", "High cohesion", "Graceful exception handling", "Comprehensive logging", "A"),
            ("What is the standard time complexity for searching optimal paths in {topic}?", "O(log n)", "O(n^3)", "O(2^n)", "O(1)", "A"),
            ("Which fundamental protocol or rule governs communication in {topic}?", "Encapsulation & Abstraction", "Uncontrolled Mutation", "Hardcoded Dependencies", "Global Shared State", "A"),
            ("How does asynchronous execution benefit applications working with {topic}?", "Prevents blocking the main thread", "Slows down CPU clock", "Bypasses all security firewalls", "Replaces memory with disk", "A"),
            ("In {topic}, what does idempotency mean?", "An operation can be applied multiple times without changing the result", "An operation runs in O(1) time always", "An operation only works on integers", "An operation cannot be reversed", "A"),
            ("Which testing technique is most effective for validating corner cases in {topic}?", "Boundary Value Analysis", "Manual guessing", "Skipping assertion checks", "Running code once", "A"),
        ]

        import random
        selected_templates = templates[:payload.count]
        for idx, (tmpl, opt1, opt2, opt3, opt4, _correct) in enumerate(selected_templates):
            q_text = tmpl.format(topic=payload.topic.title())
            opts = [opt1, opt2, opt3, opt4]
            random.seed(hash(payload.topic) + idx)
            random.shuffle(opts)
            correct_letter = ["A", "B", "C", "D"][opts.index(opt1)]
            questions_list.append({
                "question_text": q_text,
                "option_a": opts[0],
                "option_b": opts[1],
                "option_c": opts[2],
                "option_d": opts[3],
                "correct_option": correct_letter,
            })

    if payload.save_immediately and questions_list:
        db_items = [
            Question(
                institute_id=tenant_id,
                topic=payload.topic.strip(),
                difficulty=payload.difficulty,
                created_by_user_id=int(admin["user_id"]) if admin.get("user_id") else None,
                question_text=q["question_text"],
                option_a=q["option_a"],
                option_b=q["option_b"],
                option_c=q["option_c"],
                option_d=q["option_d"],
                correct_option=q["correct_option"],
            )
            for q in questions_list
        ]
        db.add_all(db_items)
        await db.commit()

    return {
        "status": "success",
        "topic": payload.topic,
        "count": len(questions_list),
        "saved_to_db": payload.save_immediately,
        "used_fallback": used_fallback,
        "questions": questions_list,
    }


# ---------------------------------------------------------------------------
# COACHING PUBLISH & PERSISTED BRANDED EXAMS
# ---------------------------------------------------------------------------
published_coaching_exams: dict[str, dict] = {}


def _slugify(text: str) -> str:
    s = text.lower().strip()
    s = re.sub(r"[^\w\s-]", "", s)
    s = re.sub(r"[\s_-]+", "-", s).strip("-")
    return s or "exam"


@router.post("/admin/publish-coaching-exam", response_model=PublishCoachingExamResponse)
async def publish_coaching_exam(
    payload: PublishCoachingExamRequest,
    db: AsyncSession = Depends(get_db),
    admin: dict[str, object] = Depends(require_admin),
) -> PublishCoachingExamResponse:
    """Persists and publishes the objective MCQ test for a coaching institute."""
    import secrets
    import urllib.parse
    settings = get_settings()
    base_url = getattr(settings, "FRONTEND_URL", "https://examguard-ai.vercel.app").rstrip("/")
    tenant_id = require_tenant_institute_id(admin)

    # Lock coaching name for non-super-admin coaching accounts
    effective_coaching = (
        str(admin.get("institute_name") or payload.coaching_name).strip()
        if admin.get("role") in {"coaching_admin", "institute_admin"}
        else payload.coaching_name.strip()
    )

    if tenant_id is None and effective_coaching:
        inst_res = await db.execute(
            select(Institute).where(func.lower(Institute.name) == effective_coaching.lower()).limit(1)
        )
        matched_inst = inst_res.scalar_one_or_none()
        if matched_inst:
            tenant_id = matched_inst.id

    coaching_slug = _slugify(effective_coaching)
    exam_slug = _slugify(payload.exam_title)
    unique_suffix = secrets.token_hex(3)
    slug = f"{coaching_slug}-{exam_slug}-{unique_suffix}"
    instructions_text = payload.instructions or "Please keep your camera enabled and avoid switching tabs."

    proctor_cfg_dict = {
        "webcam": True,
        "fullscreen": True,
        "tab_switch": True,
        "multi_face": True,
        "phone_detection": True,
        "gaze_tracking": True,
        "strict_safe_browser": bool(payload.strict_safe_browser),
        "block_mobile": bool(payload.block_mobile),
    }

    persisted_exam = Exam(
        institute_id=tenant_id,
        slug=slug,
        title=payload.exam_title.strip(),
        coaching_name=effective_coaching,
        exam_mode="MCQ",
        duration_minutes=payload.duration_minutes,
        proctor_config_json=json.dumps(proctor_cfg_dict),
        instructions=instructions_text,
        status="LIVE",
        enrollment_mode="OPEN_LINK",
        created_by_user_id=int(admin["user_id"]) if admin.get("user_id") else None,
    )
    db.add(persisted_exam)
    await db.flush()
    await record_audit_log(
        db,
        action="COACHING_EXAM_PUBLISHED",
        resource_type="exam",
        resource_id=persisted_exam.id,
        actor_identifier=str(admin.get("sub") or "admin"),
        actor_role=str(admin.get("role") or "admin"),
        institute_id=tenant_id,
        details={"slug": slug, "duration_minutes": payload.duration_minutes},
    )
    await db.commit()

    exam_data = {
        "id": persisted_exam.id,
        "slug": slug,
        "coaching_name": effective_coaching,
        "exam_title": payload.exam_title.strip(),
        "duration_minutes": payload.duration_minutes,
        "instructions": instructions_text,
        "published_at": persisted_exam.created_at.isoformat() if persisted_exam.created_at else datetime.now(timezone.utc).isoformat(),
    }
    published_coaching_exams[slug] = exam_data

    q_dict = {
        "coaching": effective_coaching,
        "exam": payload.exam_title.strip(),
        "duration": payload.duration_minutes,
        "exam_id": slug,
    }
    if payload.strict_safe_browser and payload.block_mobile:
        q_dict["strict_mode"] = "1"
    else:
        if payload.strict_safe_browser:
            q_dict["strict_seb"] = "1"
        if payload.block_mobile:
            q_dict["block_mobile"] = "1"

    query_params = urllib.parse.urlencode(q_dict)
    shareable_url = f"{base_url}/src/pages/mcq-exam.html?{query_params}"

    if payload.strict_safe_browser or payload.block_mobile:
        policy_parts = []
        if payload.strict_safe_browser:
            policy_parts.append("Safe Exam Browser (SEB) Compulsory")
        if payload.block_mobile:
            policy_parts.append("Laptop/PC Only (Mobile Blocked)")
        device_line = f"🔒 *Security Mode:* Strict Mode Exam ({' + '.join(policy_parts)})"
        instr_line = (
            "⚠️ *Instructions:* Open link on a Laptop/Desktop using Safe Exam Browser, enter your Name & Roll Number to start. Mobile phones and normal browsers are blocked."
            if payload.block_mobile
            else "⚠️ *Instructions:* Open link in Safe Exam Browser, enter your Name & Roll Number to start."
        )
    else:
        device_line = "📱 *Device:* 100% Mobile & PC Friendly"
        instr_line = "⚠️ *Instructions:* Open link, enter your Name & Roll Number to start. Screen lockdown and dynamic identity watermark are active."

    whatsapp_text = (
        f"📝 *Online Proctored Exam Announcement*\n"
        f"🏛️ *Institute:* {effective_coaching}\n"
        f"📚 *Exam:* {payload.exam_title.strip()}\n"
        f"⏱️ *Duration:* {payload.duration_minutes} Minutes\n"
        f"{device_line}\n\n"
        f"👉 *Start Exam Here:* {shareable_url}\n\n"
        f"{instr_line}"
    )
    whatsapp_share_url = f"https://api.whatsapp.com/send?text={urllib.parse.quote(whatsapp_text)}"

    return PublishCoachingExamResponse(
        status="published",
        slug=slug,
        coaching_name=effective_coaching,
        exam_title=payload.exam_title.strip(),
        duration_minutes=payload.duration_minutes,
        shareable_url=shareable_url,
        whatsapp_share_url=whatsapp_share_url,
    )


@router.get("/coaching-exam/{slug}")
async def get_published_coaching_exam(slug: str, db: AsyncSession = Depends(get_db)):
    """Retrieves persisted coaching exam metadata by slug."""
    res = await db.execute(select(Exam).where(Exam.slug == slug))
    exam_row = res.scalar_one_or_none()
    if exam_row:
        proctor_cfg = {}
        if exam_row.proctor_config_json:
            try:
                proctor_cfg = json.loads(exam_row.proctor_config_json)
            except Exception:
                proctor_cfg = {}
        return {
            "id": exam_row.id,
            "slug": exam_row.slug,
            "coaching_name": exam_row.coaching_name,
            "exam_title": exam_row.title,
            "duration_minutes": exam_row.duration_minutes,
            "instructions": exam_row.instructions,
            "status": exam_row.status,
            "proctor_config": proctor_cfg,
            "published_at": exam_row.created_at.isoformat() if exam_row.created_at else None,
        }
    data = published_coaching_exams.get(slug)
    if not data:
        raise HTTPException(status_code=404, detail="Coaching exam link not found or expired.")
    return data


async def _build_coaching_submission_rows(
    db: AsyncSession,
    tenant_id: int | None = None,
    my_institute_name: str | None = None,
) -> list[dict]:
    """Builds candidate submission summaries using batched, tenant-scoped queries."""
    student_stmt = select(Student).order_by(Student.id.desc())
    if tenant_id is not None:
        student_stmt = student_stmt.where(
            or_(Student.institute_id == tenant_id, Student.institute_id.is_(None))
        )
    students = (await db.execute(student_stmt)).scalars().all()
    if not students:
        return []

    student_ids = [s.id for s in students]

    q_stmt = select(Question)
    if tenant_id is not None:
        q_stmt = q_stmt.where(
            or_(Question.institute_id == tenant_id, Question.institute_id.is_(None))
        )
    questions = (await db.execute(q_stmt)).scalars().all()
    q_map = {q.id: q.correct_option for q in questions}
    total_questions = len(questions)

    sessions = (
        await db.execute(
            select(ExamSession)
            .where(ExamSession.student_id.in_(student_ids))
            .order_by(ExamSession.student_id, ExamSession.start_time.desc(), ExamSession.id.desc())
        )
    ).scalars().all()
    latest_session_by_student: dict[int, ExamSession] = {}
    for sess in sessions:
        if sess.student_id not in latest_session_by_student:
            latest_session_by_student[sess.student_id] = sess

    all_responses = (
        await db.execute(select(Response).where(Response.student_id.in_(student_ids)))
    ).scalars().all()
    responses_by_student: dict[int, list[Response]] = {}
    for resp in all_responses:
        responses_by_student.setdefault(resp.student_id, []).append(resp)

    phone_rows = (
        await db.execute(
            select(ExamLog.student_id, func.count(ExamLog.id))
            .where(
                ExamLog.student_id.in_(student_ids),
                ExamLog.event_type.in_(
                    ["MOBILE_PHONE_DETECTED", "MOBILE_DEVICE_DETECTED", "SECONDARY_PHONE_CHEATING"]
                ),
            )
            .group_by(ExamLog.student_id)
        )
    ).all()
    phone_count_by_student = {sid: int(cnt) for sid, cnt in phone_rows}

    rows: list[dict] = []
    my_inst_lower = my_institute_name.strip().lower() if my_institute_name else None
    for s in students:
        session = latest_session_by_student.get(s.id)
        record_inst_id = (session.institute_id if session else None) or s.institute_id
        coaching_label = (session.location if session and session.location else "").strip()

        if tenant_id is not None:
            if record_inst_id is not None:
                if int(record_inst_id) != int(tenant_id):
                    continue
            elif my_inst_lower:
                if not coaching_label or (
                    my_inst_lower not in coaching_label.lower()
                    and coaching_label.lower() not in my_inst_lower
                ):
                    continue
            else:
                continue

        responses = responses_by_student.get(s.id, [])
        answered = len(responses)
        correct = sum(1 for r in responses if q_map.get(r.question_id) == r.selected_option)
        phone_count = phone_count_by_student.get(s.id, 0)
        is_completed = (session is not None and session.end_time is not None) or answered > 0

        rows.append({
            "student": s,
            "session": session,
            "total_questions": total_questions,
            "answered_count": answered,
            "correct_count": correct,
            "score_percentage": round((correct / total_questions * 100), 1) if total_questions > 0 else 0,
            "is_completed": is_completed,
            "phone_violations": phone_count,
        })
    return rows


@router.get("/admin/coaching-submissions")
async def list_coaching_submissions(
    db: AsyncSession = Depends(get_db),
    admin: dict[str, object] = Depends(require_teacher),
):
    """Lists candidate submissions for objective/coaching assessments with strict tenant isolation."""
    tenant_id = require_tenant_institute_id(admin)
    my_institute = str(admin.get("institute_name") or "").strip() or None
    rows = await _build_coaching_submission_rows(db, tenant_id=tenant_id, my_institute_name=my_institute)
    records = []

    for row in rows:
        s = row["student"]
        session = row["session"]
        coaching_label = (session.location if session and session.location else "Direct Online Portal")

        started_at = (
            session.start_time.isoformat()
            if session and session.start_time
            else (s.created_at.isoformat() if s.created_at else None)
        )
        submitted_at = session.end_time.isoformat() if session and session.end_time else None

        records.append({
            "student_id": s.id,
            "name": s.name,
            "roll_no": s.roll_no or "N/A",
            "email": s.email,
            "coaching_name": coaching_label,
            "total_questions": row["total_questions"],
            "answered_count": row["answered_count"],
            "correct_count": row["correct_count"],
            "score_percentage": row["score_percentage"],
            "status": "Completed" if row["is_completed"] else "In Progress",
            "phone_violations": row["phone_violations"],
            "started_at": started_at,
            "submitted_at": submitted_at,
        })

    return records


@router.get("/admin/export-coaching-results")
async def export_coaching_results(
    db: AsyncSession = Depends(get_db),
    admin: dict[str, object] = Depends(require_teacher),
):
    """Exports tenant-scoped candidate results as an in-memory Excel report."""
    tenant_id = require_tenant_institute_id(admin)
    my_institute = str(admin.get("institute_name") or "").strip() or None
    rows = await _build_coaching_submission_rows(db, tenant_id=tenant_id, my_institute_name=my_institute)
    records = []

    for row in rows:
        s = row["student"]
        session = row["session"]
        coaching_label = session.location if session and session.location else "Coaching Portal"

        phone_count = row["phone_violations"]
        is_completed = row["is_completed"]

        started_at = (
            session.start_time.strftime("%Y-%m-%d %H:%M:%S")
            if session and session.start_time
            else (s.created_at.strftime("%Y-%m-%d %H:%M:%S") if s.created_at else "")
        )
        submitted_at = (
            session.end_time.strftime("%Y-%m-%d %H:%M:%S")
            if session and session.end_time
            else (started_at if is_completed else "")
        )

        records.append({
            "Roll Number": s.roll_no or "N/A",
            "Student Name": s.name,
            "Email / Contact": s.email,
            "Coaching / Batch": coaching_label,
            "Total Questions": row["total_questions"],
            "Questions Answered": row["answered_count"],
            "Correct Answers (Score)": row["correct_count"],
            "Score Percentage (%)": row["score_percentage"],
            "Exam Status": "Completed" if is_completed else "In Progress",
            "Secondary Mobile Phone Detected": f"YES ({phone_count} alerts)" if phone_count > 0 else "NO (Clean)",
            "Exam Start Time": started_at,
            "Exam Submission Time": submitted_at,
        })

    df = pd.DataFrame(records)
    out = io.BytesIO()
    with pd.ExcelWriter(out, engine="openpyxl") as writer:
        df.to_excel(writer, index=False, sheet_name="Candidate Results")
    out.seek(0)

    filename = f"ExamGuard_Candidate_Results_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M')}.xlsx"
    return FastApiResponse(
        content=out.getvalue(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Access-Control-Expose-Headers": "Content-Disposition",
        },
    )


def _serialize_student_exam(ex: Exam) -> dict[str, Any]:
    proctor_cfg = {}
    if ex.proctor_config_json:
        try:
            proctor_cfg = json.loads(ex.proctor_config_json)
        except Exception:
            proctor_cfg = {}
    return {
        "id": ex.id,
        "slug": ex.slug,
        "title": ex.title,
        "coaching_name": ex.coaching_name,
        "exam_mode": ex.exam_mode,
        "exam_type": ex.exam_type,
        "duration_minutes": ex.duration_minutes,
        "passing_marks": ex.passing_marks,
        "negative_marking": ex.negative_marking,
        "max_attempts": ex.max_attempts,
        "status": ex.status,
        "results_published": bool(ex.results_published),
        "starts_at": ex.starts_at.isoformat() if ex.starts_at else None,
        "ends_at": ex.ends_at.isoformat() if ex.ends_at else None,
        "instructions": ex.instructions,
        "proctor_config": proctor_cfg,
    }


async def _student_can_access_exam(db: AsyncSession, student: Student, ex: Exam) -> bool:
    if ex.enrollment_mode != "ASSIGNED_ONLY":
        return True
    assigns = (
        await db.execute(select(ExamAssignment).where(ExamAssignment.exam_id == ex.id))
    ).scalars().all()
    for a in assigns:
        if a.student_id == student.id:
            return True
        if a.batch_id is not None and student.batch_id == a.batch_id:
            return True
    if ex.batch_id is not None and student.batch_id == ex.batch_id:
        return True
    if ex.course_id is not None and student.course_id == ex.course_id:
        return True
    return False


@router.get("/student/portal-summary")
async def get_student_portal_summary(
    db: AsyncSession = Depends(get_db),
    subject: dict[str, object] = Depends(require_student),
) -> dict[str, Any]:
    """Returns tenant-scoped profile, categorized exam tabs, and completed sessions for Student Portal."""
    student_id = int(subject["student_id"])
    student = await db.get(Student, student_id)
    if not student:
        raise HTTPException(status_code=404, detail="Student profile not found.")

    inst_id = student.institute_id or get_subject_institute_id(subject)
    institute_name = str(subject.get("coaching_name") or "").strip() or None
    if inst_id is not None and not institute_name:
        inst = await db.get(Institute, int(inst_id))
        if inst:
            institute_name = inst.name

    exam_stmt = select(Exam).where(Exam.status != "CANCELLED").order_by(Exam.id.desc())
    if inst_id is not None:
        exam_stmt = exam_stmt.where(Exam.institute_id == int(inst_id))
    all_exams = (await db.execute(exam_stmt)).scalars().all()

    accessible_exams = [ex for ex in all_exams if await _student_can_access_exam(db, student, ex)]

    all_sessions = (
        await db.execute(
            select(ExamSession)
            .where(ExamSession.student_id == student_id)
            .order_by(ExamSession.start_time.desc())
        )
    ).scalars().all()

    ongoing_exam_ids = {s.exam_id for s in all_sessions if s.end_time is None and s.exam_id is not None}
    completed_exam_ids = {s.exam_id for s in all_sessions if s.end_time is not None and s.exam_id is not None}

    exams_upcoming = [_serialize_student_exam(ex) for ex in accessible_exams if ex.status == "SCHEDULED"]
    exams_available = [_serialize_student_exam(ex) for ex in accessible_exams if ex.status == "LIVE"]
    exams_ongoing = [_serialize_student_exam(ex) for ex in accessible_exams if ex.id in ongoing_exam_ids]
    exams_completed = [
        _serialize_student_exam(ex)
        for ex in accessible_exams
        if ex.status == "ENDED" or ex.id in completed_exam_ids
    ]

    sessions = [s for s in all_sessions if s.end_time is not None]
    q_stmt = select(Question)
    if inst_id is not None:
        q_stmt = q_stmt.where(or_(Question.institute_id == int(inst_id), Question.institute_id.is_(None)))
    questions = (await db.execute(q_stmt)).scalars().all()
    q_map = {q.id: q.correct_option for q in questions}
    total_q = len(questions)

    responses = (
        await db.execute(select(Response).where(Response.student_id == student_id))
    ).scalars().all()
    answered = len(responses)
    correct = sum(1 for r in responses if q_map.get(r.question_id) == r.selected_option)
    pct = round((correct / total_q) * 100, 1) if total_q else None

    return {
        "student": {
            "id": student.id,
            "name": student.name,
            "roll_no": student.roll_no,
            "email": student.email,
            "phone": student.phone,
            "course_id": student.course_id,
            "batch_id": student.batch_id,
        },
        "institute_id": inst_id,
        "institute_name": institute_name,
        "available_exams": exams_available,
        "exams_upcoming": exams_upcoming,
        "exams_available": exams_available,
        "exams_ongoing": exams_ongoing,
        "exams_completed": exams_completed,
        "completed_sessions": [
            {
                "session_id": s.id,
                "exam_id": s.exam_id,
                "location": s.location,
                "status": s.status,
                "answered_count": answered,
                "total_questions": total_q,
                "score_percentage": pct,
                "submitted_at": s.end_time.isoformat() if s.end_time else None,
            }
            for s in sessions
        ],
    }


@router.post("/student/exams/{exam_id}/start")
async def start_student_exam_session(
    exam_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    subject: dict[str, object] = Depends(require_student),
) -> dict[str, Any]:
    student_id = int(subject["student_id"])
    student = await db.get(Student, student_id)
    if not student:
        raise HTTPException(status_code=404, detail="Student not found.")

    exam = await db.get(Exam, exam_id)
    if not exam or (student.institute_id is not None and exam.institute_id != student.institute_id):
        raise HTTPException(status_code=404, detail="Examination not found for your institute.")
    if exam.status != "LIVE":
        raise HTTPException(status_code=403, detail=f"Examination is not currently live (status: {exam.status}).")
    if not await _student_can_access_exam(db, student, exam):
        raise HTTPException(status_code=403, detail="You are not assigned to this examination.")

    proctor_cfg: dict[str, Any] = {}
    if exam.proctor_config_json:
        try:
            proctor_cfg = json.loads(exam.proctor_config_json)
        except Exception:
            proctor_cfg = {}
    enforce_exam_device_and_browser_policy(request, proctor_cfg)

    now_utc = datetime.now(timezone.utc)
    if exam.starts_at:
        sa = exam.starts_at if exam.starts_at.tzinfo else exam.starts_at.replace(tzinfo=timezone.utc)
        if now_utc < sa:
            raise HTTPException(status_code=403, detail="Examination window has not started yet.")
    if exam.ends_at:
        ea = exam.ends_at if exam.ends_at.tzinfo else exam.ends_at.replace(tzinfo=timezone.utc)
        if now_utc > ea:
            raise HTTPException(status_code=403, detail="Examination window has ended.")

    active_sess = (
        await db.execute(
            select(ExamSession)
            .where(
                ExamSession.student_id == student.id,
                ExamSession.exam_id == exam.id,
                ExamSession.end_time.is_(None),
            )
            .order_by(ExamSession.start_time.desc())
            .limit(1)
        )
    ).scalar_one_or_none()

    if not active_sess:
        completed_cnt = (
            await db.execute(
                select(func.count(ExamSession.id)).where(
                    ExamSession.student_id == student.id,
                    ExamSession.exam_id == exam.id,
                    ExamSession.end_time.is_not(None),
                )
            )
        ).scalar_one()
        if int(completed_cnt or 0) >= exam.max_attempts:
            raise HTTPException(
                status_code=409,
                detail=f"Maximum attempts ({exam.max_attempts}) exhausted for this exam.",
            )
        credit_inst_id = exam.institute_id if exam.institute_id is not None else student.institute_id
        consumed = await consume_institute_credit_atomic(db, credit_inst_id)
        active_sess = ExamSession(
            institute_id=exam.institute_id,
            exam_id=exam.id,
            student_id=student.id,
            ip_address="portal-launch",
            location=exam.coaching_name,
            credit_consumed=consumed,
        )
        db.add(active_sess)
        try:
            await db.commit()
        except Exception:
            await db.rollback()
            raise
        await db.refresh(active_sess)

    token = create_access_token(
        {
            "sub": student.roll_no,
            "role": "student",
            "student_id": student.id,
            "institute_id": exam.institute_id,
            "exam_id": exam.id,
            "duration_minutes": exam.duration_minutes,
            "roll_no": student.roll_no,
            "session_id": active_sess.id,
            "candidate_name": student.name,
            "coaching_name": exam.coaching_name,
        }
    )
    proctor_cfg = {}
    if exam.proctor_config_json:
        try:
            proctor_cfg = json.loads(exam.proctor_config_json)
        except Exception:
            proctor_cfg = {}

    launch_page = "exam.html" if exam.exam_mode == "CODING" else "mcq-exam.html"
    return {
        "access_token": token,
        "session_id": active_sess.id,
        "exam_id": exam.id,
        "slug": exam.slug,
        "exam_mode": exam.exam_mode,
        "duration_minutes": exam.duration_minutes,
        "proctor_config": proctor_cfg,
        "launch_url": f"{launch_page}?exam={exam.slug}",
    }


@router.get("/student/results")
async def get_student_results(
    db: AsyncSession = Depends(get_db),
    subject: dict[str, object] = Depends(require_student),
) -> list[dict[str, Any]]:
    student_id = int(subject["student_id"])
    rows = (
        await db.execute(
            select(ExamSession, Exam)
            .outerjoin(Exam, Exam.id == ExamSession.exam_id)
            .where(ExamSession.student_id == student_id, ExamSession.end_time.is_not(None))
            .order_by(ExamSession.end_time.desc())
        )
    ).all()

    resp_rows = (
        await db.execute(
            select(Response, Question)
            .join(Question, Question.id == Response.question_id)
            .where(Response.student_id == student_id)
        )
    ).all()

    out = []
    for sess, ex in rows:
        is_published = bool(ex.results_published) if ex else True
        if not is_published:
            out.append(
                {
                    "session_id": sess.id,
                    "exam_title": ex.title if ex else (sess.location or "Examination"),
                    "results_published": False,
                    "status": "RESULTS_PENDING",
                    "submitted_at": sess.end_time.isoformat() if sess.end_time else None,
                }
            )
            continue

        earned = sum(
            (r.marks_awarded if r.marks_awarded is not None else (q.marks if r.selected_option == q.correct_option else -q.negative_marks))
            for r, q in resp_rows
        )
        max_m = sum(q.marks for _, q in resp_rows)
        pct = round((earned / max_m) * 100.0, 1) if max_m > 0 else 0.0
        out.append(
            {
                "session_id": sess.id,
                "exam_id": ex.id if ex else None,
                "exam_title": ex.title if ex else (sess.location or "Examination"),
                "results_published": True,
                "status": sess.status,
                "score": round(float(earned), 2),
                "max_marks": round(float(max_m), 2),
                "percentage": pct,
                "passed": earned >= (ex.passing_marks if ex else 0.0),
                "trust_score": round(float(sess.trust_score), 1),
                "submitted_at": sess.end_time.isoformat() if sess.end_time else None,
            }
        )
    return out


@router.get("/student/performance")
async def get_student_performance(
    db: AsyncSession = Depends(get_db),
    subject: dict[str, object] = Depends(require_student),
) -> dict[str, Any]:
    student_id = int(subject["student_id"])
    resp_rows = (
        await db.execute(
            select(Response, Question)
            .join(Question, Question.id == Response.question_id)
            .where(Response.student_id == student_id)
        )
    ).all()

    topic_map: dict[str, dict[str, int]] = {}
    correct_total = 0
    for resp, q in resp_rows:
        tname = q.topic or q.subject_name or "General"
        bucket = topic_map.setdefault(tname, {"attempts": 0, "correct": 0})
        bucket["attempts"] += 1
        if resp.selected_option == q.correct_option:
            bucket["correct"] += 1
            correct_total += 1

    topics = [
        {
            "topic": t,
            "attempts": st["attempts"],
            "correct": st["correct"],
            "accuracy_pct": round((st["correct"] / st["attempts"]) * 100.0, 1) if st["attempts"] else 0.0,
        }
        for t, st in topic_map.items()
    ]
    topics.sort(key=lambda x: x["accuracy_pct"])
    overall_acc = round((correct_total / len(resp_rows)) * 100.0, 1) if resp_rows else 0.0
    return {
        "total_answered": len(resp_rows),
        "total_correct": correct_total,
        "overall_accuracy_pct": overall_acc,
        "weak_topics": [t for t in topics if t["accuracy_pct"] < 60.0],
        "strong_topics": [t for t in topics if t["accuracy_pct"] >= 60.0],
        "topics": topics,
    }





