import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy import select
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.core.config import get_settings
from app.core.errors import (
    AppError,
    app_error_handler,
    error_payload,
    http_error_handler,
    validation_error_handler,
)
from app.core.security import hash_password
from app.db.session import AsyncSessionLocal
from app.models.user import User
from app.routers.admin import router as admin_router
from app.routers.auth import router as auth_router
from app.routers.eval import router as eval_router
from app.routers.locations import router as locations_router
from app.routers.orders import router as orders_router
from app.routers.payments import router as payments_router
from app.routers.riders import router as riders_router
from app.routers.support import router as support_router
from app.routers.tracking import router as tracking_router
from app.services.dispatch import dispatch_wake_event, process_one_job
from app.services.locations import close_redis_client, get_redis_client, run_offline_sweeper

logger = logging.getLogger("uvicorn.error")


async def run_dispatch_worker() -> None:
    settings = get_settings()
    while True:
        dispatch_wake_event.clear()
        try:
            worked = await process_one_job()
        except Exception:
            logger.exception("Dispatch worker failed")
            worked = False
        if not worked:
            try:
                await asyncio.wait_for(
                    dispatch_wake_event.wait(),
                    timeout=settings.DISPATCH_POLL_SECONDS,
                )
            except TimeoutError:
                pass


@asynccontextmanager
async def lifespan(app: FastAPI):
    del app
    await seed_admin()
    get_redis_client()
    sweeper = asyncio.create_task(run_offline_sweeper())
    dispatch_tasks: list[asyncio.Task] = []
    if get_settings().DISPATCH_WORKER_ENABLED:
        dispatch_tasks = [
            asyncio.create_task(run_dispatch_worker())
            for _ in range(get_settings().DISPATCH_WORKERS)
        ]
    try:
        yield
    finally:
        for task in dispatch_tasks:
            task.cancel()
        if dispatch_tasks:
            await asyncio.gather(*dispatch_tasks, return_exceptions=True)
        sweeper.cancel()
        try:
            await sweeper
        except asyncio.CancelledError:
            pass
        await close_redis_client()


async def seed_admin() -> None:
    settings = get_settings()
    if settings.ADMIN_EMAIL and settings.ADMIN_PASSWORD:
        async with AsyncSessionLocal() as db:
            result = await db.execute(select(User).where(User.email == settings.ADMIN_EMAIL))
            if result.scalar_one_or_none() is None:
                db.add(
                    User(
                        role="admin",
                        email=settings.ADMIN_EMAIL,
                        password_hash=hash_password(settings.ADMIN_PASSWORD),
                        display_name="Administrator",
                    )
                )
                await db.commit()


app = FastAPI(
    lifespan=lifespan,
    title="Tomato Live API",
    openapi_tags=[
        {"name": "auth", "description": "Authentication"},
        {"name": "orders", "description": "Order operations"},
        {"name": "riders", "description": "Rider operations"},
        {"name": "eval", "description": "Evaluation actors"},
    ],
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.add_exception_handler(AppError, app_error_handler)
app.add_exception_handler(RequestValidationError, validation_error_handler)
app.add_exception_handler(StarletteHTTPException, http_error_handler)
app.include_router(auth_router)
app.include_router(eval_router)
app.include_router(orders_router)
app.include_router(payments_router)
app.include_router(locations_router)
app.include_router(riders_router)
app.include_router(tracking_router)
app.include_router(support_router)
app.include_router(admin_router)


def custom_openapi():
    if app.openapi_schema:
        return app.openapi_schema
    from fastapi.openapi.utils import get_openapi

    schema = get_openapi(
        title=app.title,
        version="1.0.0",
        routes=app.routes,
        tags=app.openapi_tags,
    )
    schema["components"]["securitySchemes"] = {
        "BearerAuth": {"type": "http", "scheme": "bearer", "bearerFormat": "JWT"}
    }
    app.openapi_schema = schema
    return app.openapi_schema


app.openapi = custom_openapi


@app.exception_handler(Exception)
async def unhandled_exception_handler(request, exc):
    del request
    logger.exception("Unhandled exception", exc_info=exc)
    return JSONResponse(
        status_code=500,
        content=error_payload("INTERNAL_ERROR", "Internal server error", None),
    )


@app.get("/health", tags=["health"])
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/", include_in_schema=False)
async def root() -> RedirectResponse:
    return RedirectResponse(url="/docs")
