from contextlib import asynccontextmanager
import html
import logging
import re
import uuid

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from app.api import (
    admin,
    admin_portal,
    auth,
    contest,
    exam,
    invigilator,
    invigilator_ws,
    notifications,
    parent,
    proctor,
    questions,
    ratings,
    super_admin,
    teacher,
    tracking,
)
from app.config import BACKEND_DIR, PROJECT_DIR, get_settings, is_production_env, validate_runtime_security
from app.db.session import init_db

settings = get_settings()
logger = logging.getLogger(__name__)
_IS_PROD = is_production_env(settings)


@asynccontextmanager
async def lifespan(app: FastAPI):
    issues = validate_runtime_security(settings)
    for issue in issues:
        logger.warning("Security hardening notice (%s): %s", settings.ENVIRONMENT, issue)
    await init_db()
    yield


app = FastAPI(
    title=settings.APP_NAME,
    version="0.2.0",
    description="Multi-tenant FastAPI backend for ExamGuard AI online exam & proctoring SaaS.",
    lifespan=lifespan,
    docs_url=None if _IS_PROD else "/docs",
    redoc_url=None if _IS_PROD else "/redoc",
    openapi_url=None if _IS_PROD else "/openapi.json",
)

cors_origins = settings.CORS_ORIGINS or (["https://examguard-ai.vercel.app"] if _IS_PROD else ["*"])
allow_wildcard = ("*" in cors_origins) and (not _IS_PROD)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"] if allow_wildcard else [o for o in cors_origins if o != "*"],
    allow_credentials=not allow_wildcard,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=[
        "Authorization",
        "Content-Type",
        "X-Requested-With",
        "X-Safe-Exam-Browser-ConfigKeyHash",
        "X-Safe-Exam-Browser-RequestHash",
        "X-SafeExamBrowser",
        "X-ExamGuard-Browser",
    ],
    expose_headers=["Content-Disposition"],
)


@app.middleware("http")
async def security_headers_middleware(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("X-Permitted-Cross-Domain-Policies", "none")
    response.headers.setdefault(
        "Permissions-Policy",
        "camera=(self), microphone=(self), geolocation=(self)",
    )
    response.headers.setdefault(
        "Content-Security-Policy",
        (
            "default-src 'self' https:; "
            "script-src 'self' 'unsafe-inline' 'wasm-unsafe-eval' blob: https://cdn.jsdelivr.net https://cdnjs.cloudflare.com https://cdn.tailwindcss.com; "
            "worker-src 'self' blob:; "
            "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
            "font-src 'self' https://fonts.gstatic.com data:; "
            "img-src 'self' data: blob: https:; "
            "connect-src 'self' https: wss: blob: http://localhost:* http://127.0.0.1:* ws://localhost:* ws://127.0.0.1:*; "
            "frame-ancestors 'none'; base-uri 'self';"
        ),
    )
    if _IS_PROD or request.url.scheme == "https":
        response.headers.setdefault(
            "Strict-Transport-Security",
            "max-age=31536000; includeSubDomains",
        )
    return response


@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    request_id = str(uuid.uuid4())[:12]
    logger.exception("Unhandled error [%s] on %s %s", request_id, request.method, request.url.path)
    is_prod = is_production_env(settings)
    detail = (
        f"Internal server error (ref: {request_id})"
        if is_prod
        else str(exc)
    )
    response = JSONResponse(
        status_code=500,
        content={"detail": detail, "request_id": request_id},
    )
    req_origin = (request.headers.get("origin") or "").strip()
    if allow_wildcard:
        response.headers["Access-Control-Allow-Origin"] = "*"
    elif req_origin and req_origin in cors_origins:
        response.headers["Access-Control-Allow-Origin"] = req_origin
        response.headers["Vary"] = "Origin"
    return response


@app.get("/")
async def health_check() -> dict[str, str]:
    return {"status": "ok", "app": settings.APP_NAME}


@app.get("/api/health")
async def api_health_check() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/api/ping")
async def ping() -> dict[str, str]:
    return {"status": "ok", "message": "Server is awake"}


frontend_dir = PROJECT_DIR / "frontend"
if frontend_dir.exists():
    app.mount("/frontend", StaticFiles(directory=frontend_dir, html=True), name="frontend")


def _resolve_asset(filename: str):
    backend_asset = BACKEND_DIR / "assets" / filename
    if backend_asset.exists():
        return backend_asset
    project_asset = PROJECT_DIR / "assets" / filename
    if project_asset.exists():
        return project_asset
    return None


# Safe browser download endpoint
@app.get("/api/download/safe-browser")
async def download_safe_browser():
    file_path = _resolve_asset("ExamGuardSafeBrowser.exe")
    if not file_path:
        raise HTTPException(status_code=404, detail="Safe browser installer not found")
    return FileResponse(path=file_path, filename="ExamGuardSafeBrowser.exe", media_type="application/octet-stream")


# SEB config download endpoint
@app.get("/api/download/seb-config")
async def download_seb_config(token: str | None = None, url: str | None = None):
    base = getattr(settings, "FRONTEND_URL", "https://examguard-ai.vercel.app").rstrip("/")
    start_url = f"{base}/exam?token={token}" if token else f"{base}/exam"
    if url:
        cleaned = url.strip()
        if cleaned.startswith("https://") or cleaned.startswith("http://localhost") or cleaned.startswith("http://127.0.0.1"):
            start_url = cleaned

    safe_url = html.escape(start_url, quote=True)
    content = f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>startURL</key>
  <string>{safe_url}</string>
  <key>sendBrowserExamKey</key>
  <true/>
  <key>allowQuit</key>
  <true/>
  <key>ignoreExitKeys</key>
  <true/>
  <key>browserMediaCaptureCamera</key>
  <true/>
  <key>browserMediaCaptureMicrophone</key>
  <true/>
  <key>allowSpellCheck</key>
  <false/>
  <key>enableBrowserWindowWebView</key>
  <true/>
  <key>showTaskBar</key>
  <true/>
  <key>showReloadButton</key>
  <true/>
</dict>
</plist>
"""

    return Response(
        content=content,
        media_type="application/x-safe-exam-browser-config",
        headers={"Content-Disposition": 'attachment; filename="ExamConfig.seb"'},
    )


app.include_router(auth.router, prefix="/api")
app.include_router(contest.router, prefix="/api")
app.include_router(exam.router, prefix="/api")
app.include_router(questions.router, prefix="/api")
app.include_router(tracking.router, prefix="/api")
app.include_router(admin.router, prefix="/api")
app.include_router(admin_portal.router, prefix="/api")
app.include_router(super_admin.router, prefix="/api")
app.include_router(teacher.router, prefix="/api")
app.include_router(invigilator.router, prefix="/api")
app.include_router(parent.router, prefix="/api")
app.include_router(notifications.router, prefix="/api")
app.include_router(proctor.router, prefix="/api")
app.include_router(ratings.router, prefix="/api")
app.include_router(invigilator_ws.router, prefix="/api")
app.include_router(invigilator_ws.rest_router, prefix="/api")
