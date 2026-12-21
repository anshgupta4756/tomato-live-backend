import logging

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.core.errors import (
    AppError,
    app_error_handler,
    error_payload,
    http_error_handler,
    validation_error_handler,
)

logger = logging.getLogger("uvicorn.error")

app = FastAPI(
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
