import os
import json
import asyncpg
from typing import Optional, Any

from dotenv import load_dotenv

# Anchor to the canonical .env regardless of CWD (utils/ -> /ai-platform/).
_ENV_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env")
load_dotenv(_ENV_PATH)

PG_HOST = os.getenv("PG_HOST")
PG_PORT = int(os.environ.get("PG_PORT", "5432"))
PG_DB = os.getenv("PG_DB")
PG_USER = os.getenv("PG_USER")
PG_PASS = os.getenv("PG_PASS")
PG_CONNECT_TIMEOUT = int(os.environ.get("PG_CONNECT_TIMEOUT", "5"))
PG_STATEMENT_TIMEOUT_MS = int(os.environ.get("PG_STATEMENT_TIMEOUT_MS", "30000"))

class Database:
    pool: Optional[asyncpg.Pool] = None

    @classmethod
    async def connect(cls):
        if cls.pool is None:
            dsn = os.getenv(
                "DATABASE_URL",
                f"postgresql://{PG_USER}:{PG_PASS}@{PG_HOST}:{PG_PORT}/{PG_DB}"
            )
            cls.pool = await asyncpg.create_pool(
                dsn=dsn,
                min_size=2,
                max_size=10,
                init=cls._init_connection
            )

    @staticmethod
    async def _init_connection(conn: asyncpg.Connection):
        await conn.set_type_codec(
            "jsonb",
            encoder=json.dumps,
            decoder=json.loads,
            schema="pg_catalog"
        )

    @classmethod
    async def disconnect(cls):
        if cls.pool:
            await cls.pool.close()
            cls.pool = None
            
    @classmethod
    async def execute(cls, query: str, *args: Any) -> str:
        if cls.pool is None:
            await cls.connect()
        async with cls.pool.acquire() as conn:
            return await conn.execute(query, *args)

    @classmethod
    async def fetch(cls, query: str, *args: Any) -> List[asyncpg.Record]:
        if cls.pool is None:
            await cls.connect()
        async with cls.pool.acquire() as conn:
            return await conn.fetch(query, *args)

    @classmethod
    async def fetchrow(cls, query: str, *args: Any) -> Optional[asyncpg.Record]:
        if cls.pool is None:
            await cls.connect()
        async with cls.pool.acquire() as conn:
            return await conn.fetchrow(query, *args)

db = Database()
