"""主动构造最小审计 trace，不依赖全局环境自动采集个人数据。

https://docs.langchain.com/langsmith/mask-inputs-outputs
RunTree 是显式发送 API；仅 tracing_enabled 时创建客户端并 post。
"""
import hashlib
import logging
import re
from dataclasses import dataclass

from langsmith import Client
from langsmith.run_trees import RunTree

from .settings import Settings

logger = logging.getLogger(__name__)
_SAFE = {"run_id", "trip_id", "thread_id", "version_id", "node", "status", "event_type", "error_type"}


def redact_trace_payload(payload: dict) -> dict:
    # 白名单而非黑名单：新增 request/payload 字段默认也不会上传。
    # 自由文本值全部丢弃；状态/节点由代码枚举生成，ID 只取元数据函数的摘要。
    result = {}
    for key, value in payload.items():
        if key not in _SAFE or not isinstance(value, str):
            continue
        if key.endswith("_id") and re.fullmatch(r"[a-f0-9]{64}", value):
            result[key] = value
        elif key == "node" and value in {"load_context", "interpret_command", "review_request",
                "load_candidates", "generate_plans", "save_result", "confirm_version", "terminal"}:
            result[key] = value
        elif key in {"status", "event_type"} and value in {
                "completed", "failed", "running", "ready", "needs_input", "needs_review"}:
            result[key] = value
        elif key == "error_type":
            # 自定义异常类名亦可能携带业务信息；只记录通用失败类型。
            result[key] = "node_error"
    return result


def build_trace_metadata(*, run_id: str, trip_id: str, thread_id: str,
                         version_id: str | None = None) -> dict:
    # 用户自定义的 ID 也可能含个人信息；稳定摘要仍可从本地 ID 复算关联。
    return {key: hashlib.sha256(value.encode()).hexdigest() for key, value in
            {"run_id": run_id, "trip_id": trip_id, "thread_id": thread_id,
             "version_id": version_id}.items() if value is not None}


@dataclass
class Tracing:
    client: Client | None = None
    project: str | None = None

    def record(self, metadata: dict, *, node: str, status: str, error_type: str | None = None):
        if self.client is None:
            return
        safe = redact_trace_payload({**metadata, "node": node, "status": status,
                                     **({"error_type": error_type} if error_type else {})})
        try:
            # 不附带异常原文/stack：它们可能包含 SQL 参数、地址或供应商响应。
            run = RunTree(name="trip_node", run_type="chain", inputs={},
                          extra={"metadata": safe}, ls_client=self.client, project_name=self.project)
            run.post()
            run.end(outputs={}, error="node_failed" if error_type else None)
            run.patch()
        except Exception:
            # 观测服务失败不影响已持久化业务结果；只记稳定文本，不回显凭据。
            logger.warning("LangSmith audit submission failed")


def configure_tracing(settings: Settings) -> Tracing:
    if not settings.tracing_enabled:
        return Tracing()
    return Tracing(Client(api_key=settings.langsmith_api_key.get_secret_value(),
                          hide_inputs=True, hide_outputs=True), settings.langsmith_project)
