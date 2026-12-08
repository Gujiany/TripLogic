"""Psycopg 异步池与显式初始化。

https://www.psycopg.org/psycopg3/docs/advanced/pool.html
连接使用 autocommit=True 以满足 checkpoint setup 的并发索引要求；业务写入
必须显式使用 conn.transaction()。Windows 启动器须使用 SelectorEventLoop。
"""
import asyncio
import sys
from pathlib import Path

from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from .settings import Settings, get_settings


async def open_pool(settings: Settings) -> AsyncConnectionPool:
    pool = AsyncConnectionPool(settings.require_database(), open=False, min_size=1, max_size=8,
        kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row},
        timeout=10)
    try:
        await pool.open(wait=True, timeout=10)
    except BaseException:
        await pool.close()
        raise
    return pool


async def close_pool(pool: AsyncConnectionPool) -> None:
    await pool.close()


def create_checkpointer(pool: AsyncConnectionPool) -> AsyncPostgresSaver:
    # 同一池内每次操作独立借用连接；不把 SSE 的事务传进检查点组件。
    return AsyncPostgresSaver(pool)


async def init_schema(pool: AsyncConnectionPool) -> None:
    """仅由显式初始化命令调用，部署时勿多实例并行迁移。"""
    sql = (Path(__file__).resolve().parents[1] / "sql/001_init.sql").read_text("utf-8")
    async with pool.connection() as conn:
        async with conn.transaction():
            await conn.execute(sql, prepare=False)
    # setup 自己管理 migration 表；不要套进上面的事务。
    await create_checkpointer(pool).setup()


async def _initialize():
    pool = await open_pool(get_settings())
    try:
        await init_schema(pool)
    finally:
        await close_pool(pool)


if __name__ == "__main__":
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    asyncio.run(_initialize())
