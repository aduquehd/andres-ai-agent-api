from contextlib import asynccontextmanager

import logfire
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from config import settings
from modules.admin.routers import router as admin_router
from modules.chats.routers import router as chats_router
from modules.utils.redis import close_redis, init_redis
from modules.utils.sentry import init_sentry
from modules.utils.telemetry import configure_telemetry, strip_query_from_server_logs


# Initialize Sentry before creating the FastAPI app
init_sentry()
# Uvicorn has configured its loggers by the time it imports this module.
strip_query_from_server_logs()


@asynccontextmanager
async def lifespan(app: FastAPI):
    await init_redis()
    yield
    await close_redis()


app = FastAPI(lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.frontend_origins_list,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "X-Browser-Id", "Content-Type"],
)

app.include_router(chats_router, prefix="/api/chats")
app.include_router(admin_router)

configure_telemetry(app)
logfire.instrument_asyncpg()


@app.get("/health")
async def health() -> dict:
    return {"status": "ok"}
