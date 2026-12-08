"""参数化 SQL、短事务及会话互斥。业务版本不可变，确认状态保存在 trips。

行锁保护版本指针/命令收据；session advisory lock 覆盖图执行，期间不持有
长事务。检查点和业务提交是两个独立事务，依靠 command_id 幂等衔接。
"""
from contextlib import asynccontextmanager
from uuid import uuid4

import anyio
from psycopg.types.json import Jsonb

from .api import ServiceError
from .schemas import CreateTrip, Preferences, TripVersion, TripView


def _conflict(message="行程版本已更新"):
    return ServiceError(409, "version_conflict", message)


class Repository:
    def __init__(self, pool):
        self.pool = pool

    async def _trip(self, conn, user_id, trip_id, *, lock=False):
        cursor = await conn.execute("SELECT * FROM trips WHERE user_id=%s AND trip_id=%s" +
                                    (" FOR UPDATE" if lock else ""), (user_id, trip_id))
        row = await cursor.fetchone()
        if row is None:
            raise ServiceError(404, "trip_not_found", "行程不存在")
        return row

    @asynccontextmanager
    async def command_lock(self, user_id, trip_id):
        async with self.pool.connection() as conn:
            row = await self._trip(conn, user_id, trip_id)
            key = row["thread_id"]
            cursor = await conn.execute("SELECT pg_try_advisory_lock(hashtextextended(%s, 0)) AS acquired", (key,))
            if not (await cursor.fetchone())["acquired"]:
                raise ServiceError(409, "trip_busy", "该会话正在执行，请稍后恢复")
            try:
                yield
            finally:
                # 断连取消不能跳过解锁，否则借回池中的连接会携带 session 锁。
                with anyio.CancelScope(shield=True):
                    try:
                        await conn.execute("SELECT pg_advisory_unlock(hashtextextended(%s, 0))", (key,))
                    except BaseException:
                        await conn.close()  # 关闭 session 由 PostgreSQL 释放锁，禁止污染连接池。
                        raise

    async def create_trip(self, user_id: str, body: CreateTrip) -> TripView:
        trip_id, thread_id = str(uuid4()), str(uuid4())
        async with self.pool.connection() as conn:
            await conn.execute("INSERT INTO trips(trip_id,user_id,thread_id,request) VALUES (%s,%s,%s,%s)",
                               (trip_id, user_id, thread_id, Jsonb(body.request.model_dump(mode="json"))))
        return TripView(user_id=user_id, thread_id=thread_id, trip_id=trip_id,
                        request=body.request, status="created")

    async def load_trip(self, user_id, trip_id) -> TripView:
        async with self.pool.connection() as conn:
            # 单条 JOIN 保证指针、payload 和确认状态来自同一个语句快照。
            cursor = await conn.execute("""SELECT t.*, v.payload FROM trips t LEFT JOIN trip_versions v
                ON t.current_version_id=v.version_id AND t.trip_id=v.trip_id
                WHERE t.user_id=%s AND t.trip_id=%s""", (user_id, trip_id))
            row = await cursor.fetchone()
        if row is None:
            raise ServiceError(404, "trip_not_found", "行程不存在")
        version = TripVersion.model_validate(row["payload"]) if row["payload"] else None
        if version:
            version.confirmed = row["confirmed_version_id"] == version.version_id
            version.selected_plan_id = row["selected_plan_id"]
        return TripView(user_id=user_id, thread_id=row["thread_id"], trip_id=trip_id,
                        request=row["request"], current_version=version, status="ready" if version else "created")

    async def load_preferences(self, user_id, scope="global") -> Preferences:
        async with self.pool.connection() as conn:
            cursor = await conn.execute("SELECT preferences FROM user_preferences WHERE user_id=%s AND scope=%s",
                                        (user_id, scope))
            row = await cursor.fetchone()
        return Preferences.model_validate(row["preferences"] if row else {})

    async def save_preferences(self, user_id, scope, patch: Preferences) -> Preferences:
        async with self.pool.connection() as conn:
            # JSONB || 在数据库原子合并，避免先读后写丢失并发更新。
            cursor = await conn.execute("""INSERT INTO user_preferences(user_id,scope,preferences)
                VALUES (%s,%s,%s) ON CONFLICT(user_id,scope) DO UPDATE SET
                preferences=user_preferences.preferences || EXCLUDED.preferences, updated_at=now()
                RETURNING preferences""", (user_id, scope, Jsonb(patch.model_dump(exclude_unset=True))))
            return Preferences.model_validate((await cursor.fetchone())["preferences"])

    async def delete_preferences(self, user_id, scope):
        async with self.pool.connection() as conn:
            await conn.execute("DELETE FROM user_preferences WHERE user_id=%s AND scope=%s", (user_id, scope))

    async def commit_version(self, version: TripVersion, expected_version_id, command_id) -> TripVersion:
        async with self.pool.connection() as conn, conn.transaction():
            trip = await self._trip(conn, version.user_id, version.trip_id, lock=True)
            cursor = await conn.execute("SELECT payload FROM trip_versions WHERE trip_id=%s AND command_id=%s",
                                       (version.trip_id, command_id))
            existing = await cursor.fetchone()
            if existing:
                saved = TripVersion.model_validate(existing["payload"])
                if saved != version:
                    raise _conflict("同一命令不能提交不同版本内容")
                return saved
            if trip["thread_id"] != version.thread_id or trip["current_version_id"] != expected_version_id:
                raise _conflict()
            previous_number = 0
            if expected_version_id:
                cur = await conn.execute("SELECT version FROM trip_versions WHERE version_id=%s", (expected_version_id,))
                previous_number = (await cur.fetchone())["version"]
            if version.version != previous_number + 1 or version.confirmed:
                raise _conflict("新版本号或确认状态非法")
            await conn.execute("""INSERT INTO trip_versions(version_id,trip_id,version,command_id,payload)
                VALUES (%s,%s,%s,%s,%s)""", (version.version_id, version.trip_id, version.version,
                command_id, Jsonb(version.model_dump(mode="json"))))
            await conn.execute("""UPDATE trips SET current_version_id=%s,confirmed_version_id=NULL,
                selected_plan_id=%s,request=%s WHERE trip_id=%s""", (version.version_id,
                version.selected_plan_id, Jsonb(version.request.model_dump(mode="json")), version.trip_id))
        return version

    async def confirm_version(self, user_id, trip_id, version_id, plan_id, command_id):
        async with self.pool.connection() as conn, conn.transaction():
            trip = await self._trip(conn, user_id, trip_id, lock=True)
            if trip["current_version_id"] != version_id:
                raise _conflict()
            cursor = await conn.execute("SELECT payload FROM trip_versions WHERE version_id=%s", (version_id,))
            version = TripVersion.model_validate((await cursor.fetchone())["payload"])
            if plan_id not in {p.id for p in version.result.plans} or version.snapshot.data_kind == "live":
                raise _conflict("此方案不允许固定数据确认")
            # 确认重试校验同一 command_id 的选择，避免被另一 plan 偷换。
            confirmations = trip["commands"].get("confirmations", {})
            prior = confirmations.get(command_id)
            if prior and prior != [version_id, plan_id]:
                raise _conflict("同一确认命令不能切换方案")
            confirmations[command_id] = [version_id, plan_id]
            commands = {**trip["commands"], "confirmations": confirmations}
            await conn.execute("UPDATE trips SET confirmed_version_id=%s,selected_plan_id=%s,commands=%s WHERE trip_id=%s",
                               (version_id, plan_id, Jsonb(commands), trip_id))
            version.confirmed, version.selected_plan_id = True, plan_id
            return version

    async def claim_command(self, user_id, trip_id, command_id, digest, run_id, checkpoint_id, *, recovery=False):
        async with self.pool.connection() as conn, conn.transaction():
            trip = await self._trip(conn, user_id, trip_id, lock=True)
            receipts = trip["commands"].get("receipts", {})
            if command_id in receipts:
                if receipts[command_id]["digest"] != digest:
                    raise _conflict("同一 command_id 的内容发生变化")
                return receipts[command_id], True
            running = [key for key, r in receipts.items() if r["status"] == "running"]
            if running and not recovery:
                raise _conflict("有中断命令，请先用原 command_id 重试")
            receipt = {"digest": digest, "run_id": run_id, "checkpoint_id": checkpoint_id, "status": "running"}
            if recovery:
                receipt["recovers"] = running
            receipts[command_id] = receipt
            await conn.execute("UPDATE trips SET commands=%s WHERE trip_id=%s",
                (Jsonb({**trip["commands"], "receipts": receipts}), trip_id))
            return receipt, False

    async def find_command(self, user_id, trip_id, command_id):
        async with self.pool.connection() as conn:
            trip = await self._trip(conn, user_id, trip_id)
            return trip["commands"].get("receipts", {}).get(command_id)

    async def has_pending_commands(self, user_id, trip_id, *, completed_checkpoint_id):
        async with self.pool.connection() as conn:
            trip = await self._trip(conn, user_id, trip_id)
            # 收据仍 running 但 checkpoint 未从基线推进，表示图尚未启动，
            # 必须重试原命令；不能用旧完成态结果“恢复”并吞掉未执行的请求。
            return any(r["status"] == "running" and r["checkpoint_id"] != completed_checkpoint_id
                       for r in trip["commands"].get("receipts", {}).values())

    async def finish_command(self, user_id, trip_id, command_id, outcome):
        async with self.pool.connection() as conn, conn.transaction():
            trip = await self._trip(conn, user_id, trip_id, lock=True)
            commands = trip["commands"]
            commands["receipts"][command_id].update(status="done", outcome=outcome)
            for original in commands["receipts"][command_id].get("recovers", []):
                commands["receipts"][original].update(status="done", outcome=outcome)
            await conn.execute("UPDATE trips SET commands=%s WHERE trip_id=%s", (Jsonb(commands), trip_id))
