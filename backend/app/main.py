"""应用工厂与生命周期；从仓库根运行 uvicorn backend.app.main:app。

官方依据：https://fastapi.tiangolo.com/advanced/events/
数据库/工作流实现由 service_factory 注入，其 async context manager 负责
打开资源并在退出时关闭资源；入口层不创建未经持久化的替代存储。
"""
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager, AsyncExitStack, asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException

from .api import ServiceError, TripService, router
from .schemas import ErrorDetail, ErrorResponse
from .settings import Settings, get_settings

ServiceFactory = Callable[[Settings], AbstractAsyncContextManager[TripService]]


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = app.state.configured_settings or get_settings()
    app.state.settings = settings
    app.state.trip_service = None
    async with AsyncExitStack() as stack:
        try:
            factory = app.state.service_factory
            if factory is None and settings.database_url is not None:
                from .events import create_service
                factory = create_service
            if factory is not None:
                # 工厂初始化失败必须阻止启动；不能报告虚假的 ready。
                app.state.trip_service = await stack.enter_async_context(factory(settings))
            yield
        finally:
            # 先撤销可用状态；AsyncExitStack 随后按反序释放已取得的资源。
            app.state.trip_service = None


def error_response(status_code: int, code: str, message: str, details=None):
    body = ErrorResponse(error=ErrorDetail(code=code, message=message, details=details or {}))
    return JSONResponse(status_code=status_code, content=body.model_dump(mode="json"))


def create_app(*, settings: Settings | None = None,
               service_factory: ServiceFactory | None = None) -> FastAPI:
    app = FastAPI(title=settings.app_name if settings else "TripLogic", lifespan=lifespan)
    app.state.configured_settings = settings
    app.state.service_factory = service_factory
    app.include_router(router)

    @app.exception_handler(ServiceError)
    async def handle_service_error(request: Request, exc: ServiceError):
        return JSONResponse(status_code=exc.status_code,
                            content=ErrorResponse(error=exc.error).model_dump(mode="json"))

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(request: Request, exc: RequestValidationError):
        # FastAPI 默认错误含 input；这里只回传定位、类型和说明，避免回显正文。
        issues = [{"loc": list(item["loc"]), "type": item["type"], "msg": item["msg"]}
                  for item in exc.errors()]
        return error_response(422, "invalid_request", "请求不符合接口契约", {"issues": issues})

    @app.exception_handler(HTTPException)
    async def handle_http_error(request: Request, exc: HTTPException):
        response = error_response(exc.status_code, "http_error", "请求无法处理")
        if exc.headers:
            response.headers.update(exc.headers)
        return response

    @app.exception_handler(Exception)
    async def handle_internal_error(request: Request, exc: Exception):
        # 未处理错误仍为 500；不把数据库 URI、模型响应或用户输入回传客户端。
        return error_response(500, "internal_error", "服务内部错误")

    @app.get("/health/live", tags=["health"])
    async def live():
        return {"status": "alive"}

    @app.get("/health/ready", tags=["health"])
    async def ready():
        if getattr(app.state, "trip_service", None) is None:
            raise ServiceError(503, "service_not_configured", "数据库与工作流服务尚未接入")
        return {"status": "ready"}

    return app


# 导入模块只构建路由，不读取 .env、不打开连接、不访问模型或追踪服务。
app = create_app()


if __name__ == "__main__":
    import asyncio
    import sys
    import uvicorn
    # Psycopg 官方明确不支持 Windows 默认 Proactor loop。此启动方式保证
    # Uvicorn 与连接池使用同一个 Selector loop，不依赖全局策略的隐式行为。
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=8000))
    if sys.platform == "win32":
        asyncio.run(server.serve(), loop_factory=asyncio.SelectorEventLoop)
    else:
        asyncio.run(server.serve())
