"""HTTP 适配层。服务协议是后续工作流/持久化的接入边界，不提供假实现。

当前 X-User-ID 仅用于本地单用户开发，不能视为身份认证；部署前替换
get_user_id 依赖。所有服务方法仍显式传 user_id，避免后续按 trip_id 裸读。
"""
import asyncio
import logging
from collections.abc import AsyncGenerator
from dataclasses import dataclass
from typing import Annotated, Protocol

import anyio
from fastapi import APIRouter, Depends, Header, Query, Request, Response
from sse_starlette.sse import EventSourceResponse

from .schemas import (BookingOptions, BookingRequest, CreateTrip, ErrorDetail, ErrorResponse, Identifier, MapPlace,
                      PlaceLookup, Preferences, PreferenceView, ProgressEvent, TripCommand,
                      TripView)

logger = logging.getLogger(__name__)
router = APIRouter(responses={
    code: {"model": ErrorResponse} for code in (401, 404, 409, 422, 503)
})


class ServiceError(Exception):
    """只携带可公开的信息；原始数据库/模型异常不得用 str(exc) 放入此处。"""
    def __init__(self, status_code: int, code: str, message: str):
        super().__init__(message)
        self.status_code = status_code
        self.error = ErrorDetail(code=code, message=message)


@dataclass
class CommandExecution:
    run_id: str
    events: AsyncGenerator[ProgressEvent, None]


class TripService(Protocol):
    """后续由实际业务服务实现；资源由 main.lifespan 统一打开和关闭。

    prepare_command 必须在返回流之前检查归属、幂等键和基准版本，业务错误
    此时仍可返回 HTTP 状态。迭代器内自行获取并释放数据库事务；不能把
    一个请求依赖中的事务挂在整个 SSE 连接上。断连不表示操作已经回滚。
    """
    async def create_trip(self, user_id: str, body: CreateTrip) -> TripView: ...
    async def get_trip(self, user_id: str, trip_id: str) -> TripView: ...
    async def search_places(self, user_id: str, trip_id: str, query: PlaceLookup) -> list[MapPlace]: ...
    async def get_booking_options(self, user_id: str, trip_id: str, expected_version_id: str) -> BookingOptions: ...
    async def prepare_command(self, user_id: str, trip_id: str,
                              command: TripCommand) -> CommandExecution: ...
    async def get_preferences(self, user_id: str, scope: str) -> PreferenceView: ...
    async def update_preferences(self, user_id: str, scope: str,
                                 patch: Preferences) -> PreferenceView: ...
    async def delete_preferences(self, user_id: str, scope: str) -> None: ...


def get_user_id(x_user_id: Annotated[Identifier | None, Header()] = None) -> str:
    if x_user_id is None:
        raise ServiceError(401, "user_required", "本地开发接口需要 X-User-ID")
    return x_user_id


def get_service(request: Request) -> TripService:
    service = getattr(request.app.state, "trip_service", None)
    if service is None:
        raise ServiceError(503, "service_not_configured", "数据库与工作流服务尚未接入")
    return service


User = Annotated[str, Depends(get_user_id)]
Service = Annotated[TripService, Depends(get_service)]
Scope = Annotated[str, Query(min_length=1, max_length=200, pattern=r"^\S+$")]


@router.post("/trips", response_model=TripView, status_code=201)
async def create_trip(body: CreateTrip, user_id: User, service: Service):
    return await service.create_trip(user_id, body)


@router.get("/trips/{trip_id}", response_model=TripView)
async def get_trip(trip_id: Identifier, user_id: User, service: Service):
    return await service.get_trip(user_id, trip_id)


@router.post("/trips/{trip_id}/booking-options", response_model=BookingOptions)
async def booking_options(trip_id: Identifier, request: BookingRequest, user_id: User, service: Service):
    return await service.get_booking_options(user_id, trip_id, request.expected_version_id)


@router.post("/trips/{trip_id}/places", response_model=list[MapPlace])
async def search_places(trip_id: Identifier, query: PlaceLookup, user_id: User, service: Service):
    return await service.search_places(user_id, trip_id, query)


@router.post("/trips/{trip_id}/commands", response_class=EventSourceResponse,
             responses={200: {"content": {"text/event-stream": {"schema": {"type": "string"}}},
                              "description": "SSE；data 是 ProgressEvent JSON，断连后查询当前行程再恢复"}})
async def submit_command(trip_id: Identifier, command: TripCommand, request: Request,
                         user_id: User, service: Service):
    execution = await service.prepare_command(user_id, trip_id, command)
    from .events import to_sse_event

    async def stream():
        try:
            async for event in execution.events:
                if await request.is_disconnected():
                    return
                # 校验事件身份，防止服务误把别的行程的事件发给当前连接。
                event = ProgressEvent.model_validate(event)
                if event.run_id != execution.run_id or event.trip_id != trip_id:
                    raise ValueError("事件关联 ID 不一致")
                yield to_sse_event(event)
        except asyncio.CancelledError:
            # sse-starlette 在断连/关闭时取消生成器，必须继续传播取消。
            raise
        except Exception:
            # 响应头发出后不能再改 HTTP 状态；公开稳定错误，不泄露原始异常。
            logger.error("SSE execution failed: run_id=%s", execution.run_id)
            error = ProgressEvent(run_id=execution.run_id, trip_id=trip_id,
                                  node="api", event_type="error", status="failed",
                                  payload={"code": "stream_failed", "message": "运行中断，请查询行程状态后恢复"})
            yield to_sse_event(error)
        finally:
            # 显式关闭业务迭代器，执行其 finally 中的连接/锁清理。
            # AnyIO 的断连取消作用域可能持续取消 await；屏蔽清理阶段的取消，
            # 确保业务生成器能释放连接/锁，随后仍传播上面的 CancelledError。
            with anyio.CancelScope(shield=True):
                await execution.events.aclose()

    settings = request.app.state.settings
    return EventSourceResponse(stream(), ping=settings.sse_ping_seconds,
                               send_timeout=settings.sse_send_timeout_seconds,
                               headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@router.get("/preferences", response_model=PreferenceView)
async def get_preferences(user_id: User, service: Service, scope: Scope = "global"):
    return await service.get_preferences(user_id, scope)


@router.patch("/preferences", response_model=PreferenceView)
async def update_preferences(patch: Preferences, user_id: User, service: Service,
                             scope: Scope = "global"):
    # 服务使用 patch.model_dump(exclude_unset=True)，明确 null 表示清除，
    # 未提交字段不变。不能用默认字段覆盖用户已有偏好。
    return await service.update_preferences(user_id, scope, patch)


@router.delete("/preferences", status_code=204, response_class=Response)
async def delete_preferences(user_id: User, service: Service, scope: Scope = "global"):
    await service.delete_preferences(user_id, scope)
    return Response(status_code=204)
