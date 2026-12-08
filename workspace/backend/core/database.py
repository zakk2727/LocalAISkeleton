import os
import json
import asyncpg
from typing import Optional

class Database:
    pool: Optional[asyncpg.Pool] = None

    @classmethod
    async def connect(cls):
        if cls.pool is None:
            dsn = os.getenv(
                "DATABASE_URL",
                "postgresql://platform_dev:secure_dev_password@postgres-sql-db:5432/ai_platform"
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
