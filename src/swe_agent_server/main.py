from contextlib import asynccontextmanager

from fastapi import FastAPI
from redis.asyncio import Redis

from .api import projects, sessions, tasks, users
from .config import settings
from .database import engine, initialize_database


@asynccontextmanager
async def lifespan(app: FastAPI):
    try:
        await initialize_database()
        async with Redis.from_url(settings.redis_url, decode_responses=True) as redis:
            app.state.redis = redis
            yield
    finally:
        await engine.dispose()


app = FastAPI(title="swe-agent-server", version="0.1.0", lifespan=lifespan)
app.include_router(users.router)
app.include_router(projects.router)
app.include_router(sessions.router)
app.include_router(tasks.router)
