from collections.abc import AsyncIterator
from datetime import datetime, timezone
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from sqlalchemy import func, inspect, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.config import get_settings
from app.db.models import (
    Base,
    CodingContest,
    CodingProblem,
    CodingTestCase,
    Institute,
    InstituteMembership,
    InstituteSettings,
    Question,
    User,
)

settings = get_settings()


def _normalize_database_url(raw_url: str) -> tuple[str, dict[str, object]]:
    """
    Normalizes DATABASE_URL for async SQLAlchemy with asyncpg / aiosqlite.
    Handles postgres:// and postgresql:// prefixes, SSL parameters, and connect_args.
    """
    raw_url = (raw_url or "").strip()
    if not raw_url:
        raw_url = "sqlite+aiosqlite:///./examguard_prod.db"

    # Normalize driver prefix for async SQLAlchemy
    if raw_url.startswith("postgres://"):
        raw_url = "postgresql+asyncpg://" + raw_url[len("postgres://"):]
    elif raw_url.startswith("postgresql://"):
        raw_url = "postgresql+asyncpg://" + raw_url[len("postgresql://"):]
    elif raw_url.startswith("sqlite:///"):
        raw_url = "sqlite+aiosqlite:///" + raw_url[len("sqlite:///"):]

    connect_args: dict[str, object] = {}

    if raw_url.startswith("sqlite"):
        connect_args["check_same_thread"] = False
        connect_args["timeout"] = 30
        return raw_url, connect_args

    if raw_url.startswith("postgresql+asyncpg://"):
        parsed = urlparse(raw_url)
        query_params = dict(parse_qsl(parsed.query))

        # Handle SSL requirement for Neon / Supabase / Render
        sslmode = query_params.pop("sslmode", None)
        ssl_val = query_params.pop("ssl", None)
        if sslmode in ("require", "verify-ca", "verify-full", "prefer") or ssl_val in ("true", "1", "require"):
            connect_args["ssl"] = "require"

        # Pop any libpq query params that asyncpg does not recognize as connect kwargs
        unsupported_libpq_params = [
            "channel_binding",
            "target_session_attrs",
            "gssencmode",
            "sslrootcert",
            "sslcert",
            "sslkey",
        ]
        for param in unsupported_libpq_params:
            query_params.pop(param, None)

        clean_query = urlencode(query_params)
        clean_url = urlunparse((
            parsed.scheme,
            parsed.netloc,
            parsed.path,
            parsed.params,
            clean_query,
            parsed.fragment,
        ))
        return clean_url, connect_args

    return raw_url, connect_args


database_url, connect_args = _normalize_database_url(settings.DATABASE_URL)
engine_kwargs: dict[str, object] = {
    "echo": settings.DB_ECHO,
    "pool_pre_ping": True,
}

if connect_args:
    engine_kwargs["connect_args"] = connect_args

if database_url.startswith("postgresql+asyncpg://"):
    engine_kwargs.update(
        {
            "pool_size": settings.DB_POOL_SIZE,
            "max_overflow": settings.DB_MAX_OVERFLOW,
            "pool_timeout": settings.DB_POOL_TIMEOUT,
        }
    )

engine = create_async_engine(database_url, **engine_kwargs)
AsyncSessionLocal = async_sessionmaker(
    bind=engine,
    expire_on_commit=False,
    autoflush=False,
    class_=AsyncSession,
)


def _ensure_student_invite_columns(sync_conn) -> None:
    inspector = inspect(sync_conn)
    if "students" not in inspector.get_table_names():
        return

    existing_columns = {
        column["name"] for column in inspector.get_columns("students")
    }
    timestamp_type = (
        "TIMESTAMP WITH TIME ZONE"
        if sync_conn.dialect.name == "postgresql"
        else "DATETIME"
    )
    columns = {
        "invite_token_hash": "VARCHAR(255)",
        "password_hash": "VARCHAR(255)",
        "is_invite_used": (
            "BOOLEAN NOT NULL DEFAULT FALSE"
            if sync_conn.dialect.name == "postgresql"
            else "BOOLEAN NOT NULL DEFAULT 0"
        ),
        "invite_token_expires_at": timestamp_type,
        "invite_sent_at": timestamp_type,
        "invite_accepted_at": timestamp_type,
    }

    for column_name, column_type in columns.items():
        if column_name not in existing_columns:
            sync_conn.exec_driver_sql(
                f"ALTER TABLE students ADD COLUMN {column_name} {column_type}"
            )

    existing_indexes = {
        index["name"] for index in inspector.get_indexes("students")
    }
    if "ix_students_invite_token_hash" not in existing_indexes:
        sync_conn.exec_driver_sql(
            "CREATE UNIQUE INDEX IF NOT EXISTS ix_students_invite_token_hash "
            "ON students (invite_token_hash)"
        )


def _ensure_exam_log_session_column(sync_conn) -> None:
    inspector = inspect(sync_conn)
    if "exam_logs" not in inspector.get_table_names():
        return

    existing_columns = {
        column["name"] for column in inspector.get_columns("exam_logs")
    }
    if "session_id" not in existing_columns:
        sync_conn.exec_driver_sql(
            "ALTER TABLE exam_logs ADD COLUMN session_id "
            "INTEGER REFERENCES exam_sessions(id) ON DELETE SET NULL"
        )

    existing_indexes = {
        index["name"] for index in inspector.get_indexes("exam_logs")
    }
    if "ix_exam_logs_session_id" not in existing_indexes:
        sync_conn.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_exam_logs_session_id "
            "ON exam_logs (session_id)"
        )
    if "ix_exam_logs_session_timestamp" not in existing_indexes:
        sync_conn.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_exam_logs_session_timestamp "
            "ON exam_logs (session_id, timestamp)"
        )


def _ensure_coding_problem_language_column(sync_conn) -> None:
    inspector = inspect(sync_conn)
    if "coding_problems" not in inspector.get_table_names():
        return

    existing_columns = {
        column["name"] for column in inspector.get_columns("coding_problems")
    }
    if "enabled_languages" not in existing_columns:
        sync_conn.exec_driver_sql(
            "ALTER TABLE coding_problems ADD COLUMN enabled_languages "
            "VARCHAR(80) NOT NULL DEFAULT 'python,cpp,java'"
        )
    if "starter_code_c" not in existing_columns:
        sync_conn.exec_driver_sql(
            "ALTER TABLE coding_problems ADD COLUMN starter_code_c TEXT NOT NULL DEFAULT ''"
        )
    if "starter_code_javascript" not in existing_columns:
        sync_conn.exec_driver_sql(
            "ALTER TABLE coding_problems ADD COLUMN starter_code_javascript TEXT NOT NULL DEFAULT ''"
        )


def _add_columns_if_missing(
    sync_conn,
    table_name: str,
    columns: dict[str, str],
    indexes: list[tuple[str, str]] | None = None,
) -> None:
    inspector = inspect(sync_conn)
    if table_name not in inspector.get_table_names():
        return

    existing_columns = {col["name"] for col in inspector.get_columns(table_name)}
    for col_name, col_def in columns.items():
        if col_name not in existing_columns:
            sync_conn.exec_driver_sql(
                f"ALTER TABLE {table_name} ADD COLUMN {col_name} {col_def}"
            )

    if indexes:
        existing_indexes = {idx["name"] for idx in inspector.get_indexes(table_name)}
        for idx_name, idx_cols in indexes:
            if idx_name not in existing_indexes:
                sync_conn.exec_driver_sql(
                    f"CREATE INDEX IF NOT EXISTS {idx_name} ON {table_name} ({idx_cols})"
                )


def _ensure_saas_phase1_columns(sync_conn) -> None:
    is_pg = sync_conn.dialect.name == "postgresql"
    ts_type = "TIMESTAMP WITH TIME ZONE" if is_pg else "DATETIME"
    bool_false = "BOOLEAN NOT NULL DEFAULT FALSE" if is_pg else "BOOLEAN NOT NULL DEFAULT 0"

    _add_columns_if_missing(
        sync_conn,
        "institutes",
        {
            "uuid": "VARCHAR(36)",
            "address": "TEXT",
            "website": "VARCHAR(255)",
            "status": "VARCHAR(20) NOT NULL DEFAULT 'ACTIVE'",
            "max_students": "INTEGER NOT NULL DEFAULT 500",
            "max_teachers": "INTEGER NOT NULL DEFAULT 25",
            "max_exams": "INTEGER NOT NULL DEFAULT 100",
            "deleted_at": ts_type,
        },
    )

    _add_columns_if_missing(
        sync_conn,
        "institute_settings",
        {
            "enable_parent_portal": bool_false,
            "allow_teacher_result_publish": bool_false,
        },
    )

    _add_columns_if_missing(
        sync_conn,
        "users",
        {
            "mfa_enabled": bool_false,
            "mfa_secret": "VARCHAR(128)",
        },
    )

    _add_columns_if_missing(
        sync_conn,
        "exams",
        {
            "exam_type": "VARCHAR(30) NOT NULL DEFAULT 'SCHEDULED'",
            "subject_id": "INTEGER REFERENCES subjects(id) ON DELETE SET NULL",
            "teacher_user_id": "INTEGER REFERENCES users(id) ON DELETE SET NULL",
            "passing_marks": "FLOAT NOT NULL DEFAULT 0.0",
            "randomize_questions": bool_false,
            "randomize_options": bool_false,
            "proctor_config_json": "TEXT",
        },
    )

    _add_columns_if_missing(
        sync_conn,
        "exam_assignments",
        {
            "invigilator_user_id": "INTEGER REFERENCES users(id) ON DELETE CASCADE",
        },
    )

    _add_columns_if_missing(
        sync_conn,
        "students",
        {
            "institute_id": "INTEGER REFERENCES institutes(id) ON DELETE SET NULL",
            "user_id": "INTEGER REFERENCES users(id) ON DELETE SET NULL",
            "batch_id": "INTEGER REFERENCES batches(id) ON DELETE SET NULL",
            "course_id": "INTEGER REFERENCES courses(id) ON DELETE SET NULL",
            "phone": "VARCHAR(30)",
            "status": "VARCHAR(20) NOT NULL DEFAULT 'ACTIVE'",
            "deleted_at": ts_type,
        },
        indexes=[("ix_students_institute_id", "institute_id")],
    )

    _add_columns_if_missing(
        sync_conn,
        "exam_sessions",
        {
            "institute_id": "INTEGER REFERENCES institutes(id) ON DELETE SET NULL",
            "exam_id": "INTEGER REFERENCES exams(id) ON DELETE SET NULL",
            "status": "VARCHAR(30) NOT NULL DEFAULT 'IN_PROGRESS'",
            "trust_score": "FLOAT NOT NULL DEFAULT 100.0",
            "is_frozen": bool_false,
            "freeze_reason": "VARCHAR(255)",
            "consent_accepted_at": ts_type,
        },
        indexes=[
            ("ix_exam_sessions_institute_id", "institute_id"),
            ("ix_exam_sessions_exam_id", "exam_id"),
        ],
    )

    _add_columns_if_missing(
        sync_conn,
        "exam_logs",
        {
            "institute_id": "INTEGER REFERENCES institutes(id) ON DELETE SET NULL",
            "exam_id": "INTEGER REFERENCES exams(id) ON DELETE SET NULL",
            "review_status": "VARCHAR(20) NOT NULL DEFAULT 'PENDING'",
            "reviewed_by_user_id": "INTEGER REFERENCES users(id) ON DELETE SET NULL",
            "reviewed_at": ts_type,
            "invigilator_notes": "TEXT",
            "escalated_to_admin": bool_false,
        },
        indexes=[("ix_exam_logs_institute_timestamp", "institute_id, timestamp")],
    )

    _add_columns_if_missing(
        sync_conn,
        "questions",
        {
            "institute_id": "INTEGER REFERENCES institutes(id) ON DELETE SET NULL",
            "exam_id": "INTEGER REFERENCES exams(id) ON DELETE SET NULL",
            "subject_name": "VARCHAR(120)",
            "topic": "VARCHAR(150)",
            "difficulty": "VARCHAR(20) NOT NULL DEFAULT 'Medium'",
            "question_type": "VARCHAR(30) NOT NULL DEFAULT 'SINGLE_MCQ'",
            "marks": "FLOAT NOT NULL DEFAULT 1.0",
            "negative_marks": "FLOAT NOT NULL DEFAULT 0.0",
            "explanation": "TEXT",
            "tags_json": "TEXT",
            "source": "VARCHAR(20) NOT NULL DEFAULT 'MANUAL'",
            "review_status": "VARCHAR(20) NOT NULL DEFAULT 'APPROVED'",
            "created_by_user_id": "INTEGER REFERENCES users(id) ON DELETE SET NULL",
        },
        indexes=[
            ("ix_questions_institute_id", "institute_id"),
            ("ix_questions_exam_id", "exam_id"),
        ],
    )

    _add_columns_if_missing(
        sync_conn,
        "responses",
        {
            "institute_id": "INTEGER REFERENCES institutes(id) ON DELETE SET NULL",
            "exam_id": "INTEGER REFERENCES exams(id) ON DELETE SET NULL",
            "session_id": "INTEGER REFERENCES exam_sessions(id) ON DELETE CASCADE",
            "marks_awarded": "FLOAT",
        },
        indexes=[
            ("ix_responses_institute_id", "institute_id"),
            ("ix_responses_session_id", "session_id"),
        ],
    )

    _add_columns_if_missing(
        sync_conn,
        "coding_contests",
        {
            "institute_id": "INTEGER REFERENCES institutes(id) ON DELETE SET NULL",
            "created_by_user_id": "INTEGER REFERENCES users(id) ON DELETE SET NULL",
        },
        indexes=[("ix_coding_contests_institute_id", "institute_id")],
    )

    _add_columns_if_missing(
        sync_conn,
        "code_submissions",
        {
            "institute_id": "INTEGER REFERENCES institutes(id) ON DELETE SET NULL",
            "session_id": "INTEGER REFERENCES exam_sessions(id) ON DELETE SET NULL",
        },
        indexes=[("ix_code_submissions_institute_id", "institute_id")],
    )


def _ensure_credit_management_columns(sync_conn) -> None:
    is_pg = sync_conn.dialect.name == "postgresql"
    ts_type = "TIMESTAMP WITH TIME ZONE" if is_pg else "DATETIME"
    bool_false = "BOOLEAN NOT NULL DEFAULT FALSE" if is_pg else "BOOLEAN NOT NULL DEFAULT 0"

    _add_columns_if_missing(
        sync_conn,
        "institutes",
        {
            "test_limit": "INTEGER NOT NULL DEFAULT 0",
            "tests_used": "INTEGER NOT NULL DEFAULT 0",
            "plan_expiry": ts_type,
        },
    )
    sync_conn.exec_driver_sql(
        "UPDATE institutes SET test_limit = 0 WHERE test_limit IS NULL OR test_limit < 0"
    )
    sync_conn.exec_driver_sql(
        "UPDATE institutes SET tests_used = 0 WHERE tests_used IS NULL OR tests_used < 0"
    )

    _add_columns_if_missing(
        sync_conn,
        "exam_sessions",
        {
            "contest_id": "INTEGER REFERENCES coding_contests(id) ON DELETE SET NULL",
            "credit_consumed": bool_false,
            "device_id": "VARCHAR(120)",
        },
        indexes=[
            ("ix_exam_sessions_contest_id", "contest_id"),
            ("ix_exam_sessions_device_id", "device_id"),
        ],
    )

    _add_columns_if_missing(
        sync_conn,
        "questions",
        {
            "is_archived": bool_false,
        },
        indexes=[
            ("ix_questions_is_archived", "is_archived"),
        ],
    )


async def _seed_questions() -> None:
    is_prod = str(settings.ENVIRONMENT or "").strip().lower() in {"production", "prod"}
    if is_prod or not getattr(settings, "SEED_DEMO_DATA", True):
        return
    async with AsyncSessionLocal() as db:
        count = await db.scalar(select(func.count(Question.id)))
        if count:
            return

        db.add_all(
            [
                Question(
                    id=1,
                    question_text="What does CPU stand for?",
                    option_a="Central Processing Unit",
                    option_b="Computer Personal Unit",
                    option_c="Central Program Utility",
                    option_d="Control Processing User",
                    correct_option="A",
                ),
                Question(
                    id=2,
                    question_text="Which keyword is used to define a function in Python?",
                    option_a="func",
                    option_b="def",
                    option_c="function",
                    option_d="method",
                    correct_option="B",
                ),
            ]
        )
        await db.commit()


def _default_contest_window() -> tuple[datetime, datetime]:
    now_local = datetime.now().astimezone()
    start_local = now_local.replace(hour=11, minute=0, second=0, microsecond=0)
    end_local = now_local.replace(hour=12, minute=30, second=0, microsecond=0)
    return start_local.astimezone(timezone.utc), end_local.astimezone(timezone.utc)


async def _seed_coding_contest() -> None:
    is_prod = str(settings.ENVIRONMENT or "").strip().lower() in {"production", "prod"}
    if is_prod or not getattr(settings, "SEED_DEMO_DATA", True):
        return
    async with AsyncSessionLocal() as db:
        count = await db.scalar(select(func.count(CodingContest.id)))
        if count:
            return

        start_time, end_time = _default_contest_window()
        contest = CodingContest(
            title=settings.DEFAULT_CONTEST_TITLE,
            start_time=start_time,
            end_time=end_time,
            is_published=True,
        )
        problem = CodingProblem(
            title="Sum of Two Numbers",
            statement=(
                "Given two integers A and B, read them from standard input and "
                "print their sum."
            ),
            input_format="The input contains two integers A and B separated by whitespace.",
            output_format="Print a single integer: A + B.",
            constraints="-1000000 <= A, B <= 1000000",
            starter_code_python=(
                "import sys\n\n"
                "def solve():\n"
                "    data = sys.stdin.read().strip().split()\n"
                "    a, b = map(int, data[:2])\n"
                "    print(a + b)\n\n"
                "if __name__ == \"__main__\":\n"
                "    solve()\n"
            ),
            starter_code_cpp=(
                "#include <bits/stdc++.h>\n"
                "using namespace std;\n\n"
                "int main() {\n"
                "    long long a, b;\n"
                "    cin >> a >> b;\n"
                "    cout << a + b << '\\n';\n"
                "    return 0;\n"
                "}\n"
            ),
            starter_code_java=(
                "import java.io.*;\n"
                "import java.util.*;\n\n"
                "public class Main {\n"
                "    public static void main(String[] args) throws Exception {\n"
                "        Scanner sc = new Scanner(System.in);\n"
                "        long a = sc.nextLong();\n"
                "        long b = sc.nextLong();\n"
                "        System.out.println(a + b);\n"
                "    }\n"
                "}\n"
            ),
            starter_code_c=(
                "#include <stdio.h>\n\n"
                "int main(void) {\n"
                "    long long a, b;\n"
                "    if (scanf(\"%lld %lld\", &a, &b) == 2) {\n"
                "        printf(\"%lld\\n\", a + b);\n"
                "    }\n"
                "    return 0;\n"
                "}\n"
            ),
            starter_code_javascript=(
                "const fs = require('fs');\n"
                "const tokens = fs.readFileSync(0, 'utf8').trim().split(/\\s+/);\n"
                "if (tokens.length >= 2) {\n"
                "    console.log(Number(tokens[0]) + Number(tokens[1]));\n"
                "}\n"
            ),
            order_index=1,
            max_score=100,
        )
        cases = [
            ("2 3\n", "5\n", True),
            ("100 250\n", "350\n", True),
            ("0 0\n", "0\n", False),
            ("-5 12\n", "7\n", False),
            ("999999 1\n", "1000000\n", False),
            ("-1000000 -1\n", "-1000001\n", False),
            ("42 -42\n", "0\n", False),
            ("123456 654321\n", "777777\n", False),
            ("-700000 300000\n", "-400000\n", False),
            ("1000000 1000000\n", "2000000\n", False),
        ]
        problem.test_cases = [
            CodingTestCase(
                input_data=input_data,
                expected_output=expected_output,
                is_visible=is_visible,
                sort_order=index,
            )
            for index, (input_data, expected_output, is_visible) in enumerate(cases, start=1)
        ]
        contest.problems = [problem]
        db.add(contest)
        await db.commit()


async def _ensure_user_and_settings_for_institute(
    db: AsyncSession,
    inst: Institute,
    role: str,
    global_role: str = "USER",
) -> None:
    if not inst.uuid:
        import uuid as _uuid
        inst.uuid = str(_uuid.uuid4())

    settings_row = await db.get(InstituteSettings, inst.id)
    if not settings_row:
        db.add(InstituteSettings(institute_id=inst.id))

    user_email = (inst.email or f"{inst.username}@institute.examguard.ai").strip().lower()
    user_res = await db.execute(
        select(User).where(
            or_(
                func.lower(User.email) == user_email,
                func.lower(User.username) == inst.username.strip().lower(),
            )
        )
    )
    user = user_res.scalars().first()
    if not user:
        user = User(
            email=user_email,
            username=inst.username.strip().lower(),
            full_name=inst.contact_person or inst.name,
            phone=inst.phone,
            password_hash=inst.password_hash,
            global_role=global_role,
            is_active=inst.is_active,
        )
        db.add(user)
        await db.flush()

    mem_res = await db.execute(
        select(InstituteMembership).where(
            InstituteMembership.institute_id == inst.id,
            InstituteMembership.user_id == user.id,
        )
    )
    if not mem_res.scalar_one_or_none():
        db.add(
            InstituteMembership(
                institute_id=inst.id,
                user_id=user.id,
                role=role,
                is_active=inst.is_active,
            )
        )


async def _seed_super_admin_and_institutes() -> None:
    from app.core.security import hash_secret

    async with AsyncSessionLocal() as db:
        admin_username = settings.ADMIN_USERNAME.strip()
        admin_email = "piyushbarnwal811@gmail.com"

        # 1. Ensure Super Admin account is seeded safely in the database
        existing_admin_res = await db.execute(
            select(Institute).where(
                or_(
                    func.lower(Institute.username) == admin_username.lower(),
                    func.lower(Institute.email) == admin_email.lower(),
                    func.lower(Institute.code) == "SUPER-ADMIN",
                )
            )
        )
        super_admin = existing_admin_res.scalars().first()
        if not super_admin:
            super_admin = Institute(
                name="Master Administration",
                code="SUPER-ADMIN",
                username=admin_username,
                password_hash=hash_secret(settings.ADMIN_PASSWORD),
                contact_person="Piyush Barnwal",
                phone="9876543210",
                email=admin_email,
                is_active=True,
                status="ACTIVE",
            )
            db.add(super_admin)
            try:
                await db.commit()
                await db.refresh(super_admin)
            except IntegrityError:
                await db.rollback()
                super_admin = None

        if super_admin:
            try:
                await _ensure_user_and_settings_for_institute(
                    db, super_admin, role="INSTITUTE_ADMIN", global_role="SUPER_ADMIN"
                )
                await db.commit()
            except IntegrityError:
                await db.rollback()

        # 2. Ensure Seed Coaching (Target Topper Classes) is seeded ONLY in non-production dev/test mode
        is_prod = str(settings.ENVIRONMENT or "").strip().lower() in {"production", "prod"}
        if is_prod or not getattr(settings, "SEED_DEMO_DATA", True):
            return

        existing_topper_res = await db.execute(
            select(Institute).where(
                or_(
                    func.lower(Institute.username) == "targettopper",
                    func.lower(Institute.code) == "TARGET-TOPPER",
                )
            )
        )
        target_topper = existing_topper_res.scalars().first()
        if not target_topper:
            target_topper = Institute(
                name="Target Topper Classes",
                code="TARGET-TOPPER",
                username="targettopper",
                password_hash=hash_secret("topper123"),
                contact_person="Director",
                phone="9876543210",
                email="targettopper@example.com",
                test_limit=500,
                tests_used=0,
                is_active=True,
                status="ACTIVE",
            )
            db.add(target_topper)
            try:
                await db.commit()
                await db.refresh(target_topper)
            except IntegrityError:
                await db.rollback()
                target_topper = None

        if target_topper:
            try:
                await _ensure_user_and_settings_for_institute(
                    db, target_topper, role="INSTITUTE_ADMIN", global_role="USER"
                )
                await db.commit()
            except IntegrityError:
                await db.rollback()


async def _seed_platform_and_plans() -> None:
    from datetime import timedelta, timezone
    from app.db.models import (
        Institute,
        InstituteSubscription,
        PlatformSettings,
        SubscriptionPlan,
    )

    async with AsyncSessionLocal() as db:
        pset = (await db.execute(select(PlatformSettings).where(PlatformSettings.id == 1))).scalar_one_or_none()
        if not pset:
            db.add(
                PlatformSettings(
                    id=1,
                    platform_name="ExamGuard AI",
                    maintenance_mode=False,
                    support_email="support@examguard.ai",
                    feature_flags_json='{"ai_proctoring":true,"coding_judge":true,"parent_portal":true,"razorpay_billing":false}',
                )
            )
            await db.commit()

        default_plans = [
            {
                "name": "Free Trial",
                "code": "TRIAL",
                "description": "14-day evaluation plan for coaching institutes",
                "price_monthly": 0.0,
                "price_quarterly": 0.0,
                "price_annual": 0.0,
                "max_students": 100,
                "max_teachers": 5,
                "max_exams": 10,
                "storage_limit_mb": 512,
                "features_json": '{"ai_proctoring":true,"coding_sandbox":true,"parent_portal":false}',
            },
            {
                "name": "Starter Coaching",
                "code": "STARTER",
                "description": "Ideal for emerging tuition and coaching centres",
                "price_monthly": 2999.0,
                "price_quarterly": 7999.0,
                "price_annual": 29990.0,
                "max_students": 500,
                "max_teachers": 25,
                "max_exams": 100,
                "storage_limit_mb": 5120,
                "features_json": '{"ai_proctoring":true,"coding_sandbox":true,"parent_portal":true}',
            },
            {
                "name": "Professional Institute",
                "code": "PRO",
                "description": "Full-scale online assessment suite for competitive institutes",
                "price_monthly": 7999.0,
                "price_quarterly": 21999.0,
                "price_annual": 79990.0,
                "max_students": 2500,
                "max_teachers": 100,
                "max_exams": 500,
                "storage_limit_mb": 20480,
                "features_json": '{"ai_proctoring":true,"coding_sandbox":true,"parent_portal":true,"custom_branding":true}',
            },
            {
                "name": "University Enterprise",
                "code": "ENTERPRISE",
                "description": "High-concurrency universities and national exam bodies",
                "price_monthly": 19999.0,
                "price_quarterly": 54999.0,
                "price_annual": 199990.0,
                "max_students": 15000,
                "max_teachers": 500,
                "max_exams": 5000,
                "storage_limit_mb": 102400,
                "features_json": '{"ai_proctoring":true,"coding_sandbox":true,"parent_portal":true,"custom_branding":true,"priority_sla":true}',
            },
        ]

        plan_by_code = {}
        for item in default_plans:
            existing = (
                await db.execute(select(SubscriptionPlan).where(SubscriptionPlan.code == item["code"]))
            ).scalar_one_or_none()
            if not existing:
                existing = SubscriptionPlan(**item)
                db.add(existing)
                try:
                    await db.commit()
                    await db.refresh(existing)
                except IntegrityError:
                    await db.rollback()
                    existing = (
                        await db.execute(select(SubscriptionPlan).where(SubscriptionPlan.code == item["code"]))
                    ).scalar_one_or_none()
            if existing:
                plan_by_code[item["code"]] = existing

        # Assign a default starter subscription for any non-super-admin institute without one
        starter_plan = plan_by_code.get("STARTER") or plan_by_code.get("TRIAL")
        if starter_plan:
            institutes = (await db.execute(select(Institute).where(func.upper(Institute.code) != "SUPER-ADMIN"))).scalars().all()
            for inst in institutes:
                sub_exists = (
                    await db.execute(
                        select(InstituteSubscription.id).where(InstituteSubscription.institute_id == inst.id)
                    )
                ).first()
                if not sub_exists:
                    from datetime import datetime
                    now = datetime.now(timezone.utc)
                    db.add(
                        InstituteSubscription(
                            institute_id=inst.id,
                            plan_id=starter_plan.id,
                            billing_cycle="MONTHLY",
                            status="TRIAL",
                            started_at=now,
                            expires_at=now + timedelta(days=30),
                            auto_renew=False,
                        )
                    )
            try:
                await db.commit()
            except IntegrityError:
                await db.rollback()


async def init_db() -> None:
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.run_sync(_ensure_student_invite_columns)
        await conn.run_sync(_ensure_exam_log_session_column)
        await conn.run_sync(_ensure_coding_problem_language_column)
        await conn.run_sync(_ensure_saas_phase1_columns)
        await conn.run_sync(_ensure_credit_management_columns)
    await _seed_super_admin_and_institutes()
    await _seed_platform_and_plans()
    await _seed_questions()
    await _seed_coding_contest()


async def get_db() -> AsyncIterator[AsyncSession]:
    async with AsyncSessionLocal() as db:
        try:
            yield db
        except Exception:
            await db.rollback()
            raise
