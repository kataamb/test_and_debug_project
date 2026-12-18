from __future__ import annotations
import time

from fastapi import FastAPI, Request
from fastapi.templating import Jinja2Templates
from fastapi.responses import HTMLResponse
from fastapi.middleware.cors import CORSMiddleware

from api_v1.routers.users import api_v1_users_router

from api_v2.routers.adverts import api_v2_router_adverts
from api_v2.routers.categories import api_v2_router_categories
from api_v2.routers.auth import api_v2_router_auth

from core.create_jwt import JWTManager

import logging
import logging.config
import json
import os
import sys
from pathlib import Path

from fastapi.openapi.docs import get_swagger_ui_html
from fastapi.openapi.utils import get_openapi
from starlette.routing import Route

# OpenTelemetry
from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

# ----------------- Env Flags -----------------
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()
ENABLE_TRACING = os.getenv("ENABLE_TRACING", "false").lower() == "true"
EXTENDED_LOGS = os.getenv("EXTENDED_LOGS", "false").lower() == "true"
OTEL_ENDPOINT = os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://jaeger:4318/v1/traces")

# ----------------- Logging -----------------
def setup_logging():
    config_path = os.getenv('LOG_CONFIG', 'log_config.json')
    if not os.path.exists(config_path):
        print(f"CRITICAL: Log config file not found: {config_path}")
        sys.exit(1)

    with open(config_path, 'r') as f:
        config = json.load(f)

    # Переопределяем уровни логгеров из LOG_LEVEL, чтобы управлять ими при замерах
    if "root" in config:
        config["root"]["level"] = LOG_LEVEL
    if "loggers" in config:
        for name in config["loggers"]:
            config["loggers"][name]["level"] = LOG_LEVEL

    log_dir = Path("/app/logs")
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / "all_logs.log"
    log_file.touch(exist_ok=True)

    logging.config.dictConfig(config)
    logging.info(f"Logging configuration loaded successfully (LOG_LEVEL={LOG_LEVEL}, EXTENDED_LOGS={EXTENDED_LOGS})")

setup_logging()

# ----------------- App -----------------
app = FastAPI()
templates = Jinja2Templates(directory="templates")

# ----------------- OpenTelemetry -----------------
def setup_tracing(fastapi_app: FastAPI):
    if not ENABLE_TRACING:
        logging.info("OpenTelemetry tracing is DISABLED")
        return

    resource = Resource.create({"service.name": "adverts-service"})
    provider = TracerProvider(resource=resource)
    otlp_exporter = OTLPSpanExporter(endpoint=OTEL_ENDPOINT)
    provider.add_span_processor(BatchSpanProcessor(otlp_exporter))
    trace.set_tracer_provider(provider)

    FastAPIInstrumentor.instrument_app(fastapi_app)
    logging.info(f"OpenTelemetry tracing is ENABLED -> {OTEL_ENDPOINT}")

setup_tracing(app)

# ----------------- CORS -----------------
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ----------------- JWT & Request Logging Middleware -----------------
logger = logging.getLogger("uvicorn.error")

@app.middleware("http")
async def add_user_and_log_request(request: Request, call_next):
    start_time = time.perf_counter()

    # 1. Читаем номер терминала/воркера из заголовка (если тесты его передают)
    worker_id = request.headers.get("X-Worker-ID", "-")

    # 2. Достаем пользователя из JWT-токена
    token = request.cookies.get("access_token")
    request.state.user = None
    user_label = "guest"
    if token:
        try:
            payload = JWTManager.decode_token(token)
            request.state.user = {
                "id": payload.get("id"),
                "email": payload.get("sub"),
                "role": payload.get("role"),
            }
            user_label = payload.get("sub") or str(payload.get("id"))
        except Exception:
            request.state.user = None

    # В расширенном режиме дополнительно читаем заголовки и тело запроса
    req_details = ""
    if EXTENDED_LOGS:
        body = await request.body()
        body_preview = body.decode("utf-8", errors="ignore")[:500]
        req_details = f" | headers={dict(request.headers)} | body={body_preview}"

    # 3. Выполняем запрос и считаем время в миллисекундах
    response = await call_next(request)
    duration_ms = (time.perf_counter() - start_time) * 1000

    # 4. Пишем в лог: в расширенном режиме — детально (DEBUG), в обычном — кратко (INFO)
    if EXTENDED_LOGS:
        logger.debug(
            f"[Term:{worker_id}] [User:{user_label}] "
            f"{request.method} {request.url.path} -> {response.status_code} ({duration_ms:.1f} ms){req_details}"
        )
    else:
        logger.info(
            f"[Term:{worker_id}] [User:{user_label}] "
            f"{request.method} {request.url.path} -> {response.status_code} ({duration_ms:.1f} ms)"
        )
    return response

# ----------------- Exception Handlers -----------------
@app.exception_handler(ConnectionRefusedError)
async def database_connection_exception_handler(request: Request, exc: ConnectionRefusedError) -> HTMLResponse:
    return templates.TemplateResponse(
        "database_error.html",
        {"request": request, "error": "База данных недоступна. Попробуйте позже."},
        status_code=503
    )

@app.exception_handler(Exception)
async def general_database_exception_handler(request: Request, exc: Exception) -> HTMLResponse:
    error_name = type(exc).__name__
    db_error_keywords = ["Connection", "Postgres", "Database", "SQL", "Timeout", "Operational", "Interface", "Data"]
    if any(keyword in error_name for keyword in db_error_keywords):
        return templates.TemplateResponse(
            "database_error.html",
            {"request": request, "error": f"Ошибка базы данных: {error_name}"},
            status_code=503
        )
    raise exc

# ----------------- Startup -----------------
@app.on_event("startup")
async def startup_event():
    for route in app.routes:
        if isinstance(route, Route):
            print(f"Path: {route.path}, Methods: {getattr(route, 'methods', None)}")

# ----------------- Routers -----------------
app.include_router(api_v1_users_router)

app.include_router(
    api_v2_router_adverts,
    prefix="/api/v2"
)

app.include_router(
    api_v2_router_categories,
    prefix="/api/v2"
)

app.include_router(
    api_v2_router_auth,
    prefix="/api/v2"
)

# ----------------- Swagger -----------------
@app.get("/api/v0_1/docs", include_in_schema=False)
async def v0_swagger():
    return get_swagger_ui_html(
        openapi_url="/v0-openapi.json",
        title="Legacy API v0 - Swagger UI",
    )

@app.get("/v0-openapi.json", include_in_schema=False)
async def v0_openapi():
    openapi_schema = get_openapi(
        title="Legacy API v0",
        version="0.1.0",
        description="Legacy multipage endpoints",
        routes=app.routes,
    )
    filtered_paths = {path: methods for path, methods in openapi_schema["paths"].items() if path.startswith("/api/v0_1")}
    openapi_schema["paths"] = filtered_paths
    return openapi_schema

@app.get("/api/v1/docs", include_in_schema=False)
async def v1_swagger():
    return get_swagger_ui_html(
        openapi_url="/v1-openapi.json",
        title="REST API v1 - Swagger UI",
    )

@app.get("/v1-openapi.json", include_in_schema=False)
async def v1_openapi():
    openapi_schema = get_openapi(
        title="REST API v1",
        version="1.0.0",
        description="REST API endpoints",
        routes=app.routes,
    )
    filtered_paths = {path: methods for path, methods in openapi_schema["paths"].items() if path.startswith("/api/v1/")}
    openapi_schema["paths"] = filtered_paths
    return openapi_schema
