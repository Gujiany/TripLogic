"""DeepSeek JSON 抽取边界；模型不负责确认、写库、费用计算或政策裁决。

依据：https://api-docs.deepseek.com/guides/json_mode/
AsyncOpenAI SDK 客户端由应用生命周期创建并注入，不在每次抽取时新建。
本模块不导入旧 config，不自动调用 API，也不把请求正文或密钥写日志。
"""
import json
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from openai import (APIConnectionError, APIResponseValidationError, APIStatusError,
                    APITimeoutError, AsyncOpenAI, DefaultAsyncHttpx2Client, Timeout)
from pydantic import Field, ValidationError, model_validator

from .schemas import Contract, QuestionDraft, TripRequest, TripVersion, PlanResult, PlanStatus
from .settings import Settings


class InterpretationError(ValueError):
    """只含稳定错误码，避免 HTTP 异常携带 URL、响应正文或凭据。"""


def create_model_client(settings: Settings) -> AsyncOpenAI:
    """只配置 SDK，不发送请求；调用方须 async with 或 await client.close()。

    DeepSeek 官方使用兼容的 Chat Completions 接口。显式关闭 SDK 重试，
    保持原调用次数语义；工作流是否恢复由用户/检查点决定。
    SDK 的默认底层传输仍是 HTTP 客户端，通过 SDK 导出的适配器禁用重定向。
    """
    if not settings.model_enabled:
        raise InterpretationError("model_not_enabled")
    if settings.model_base_url.host != "api.deepseek.com" or settings.model_base_url.scheme != "https":
        raise InterpretationError("unsupported_model_provider")
    return AsyncOpenAI(api_key=settings.model_api_key.get_secret_value(),
                       base_url=str(settings.model_base_url), max_retries=0,
                       timeout=Timeout(45, connect=5),
                       http_client=DefaultAsyncHttpx2Client(follow_redirects=False))


class ExtractedCommand(Contract):
    intent: Literal["generate", "modify"]
    patch: TripRequest
    lock_transport: bool = False
    clarifications: list[str] = Field(default_factory=list)
    questions: list[QuestionDraft] = Field(default_factory=list, max_length=3)

    @model_validator(mode="after")
    def forbid_model_authority(self):
        # 长期偏好必须通过专门接口修改；当次例外使用 trip_overrides。
        # 禁止模型伪造确认状态、长期偏好或猜测锁定 ID。
        forbidden = {"confirmed_fields", "preferences", "locked_ids"}
        if forbidden & self.patch.model_fields_set:
            raise ValueError("模型不能声明确认、改写长期偏好或编造锁定 ID")
        if len({question.kind for question in self.questions}) != len(self.questions):
            raise ValueError("同类选择题不能重复")
        return self


@dataclass
class Interpreter:
    client: AsyncOpenAI
    settings: Settings

    async def extract(self, message: str, current: TripRequest, *, now: datetime) -> ExtractedCommand:
        settings = self.settings
        if not settings.model_enabled:
            raise InterpretationError("model_not_enabled")
        # 本项目现有供应商为 DeepSeek。不凭协议相似性擅自切换供应商。
        if settings.model_base_url.host != "api.deepseek.com":
            raise InterpretationError("unsupported_model_provider")
        system = (
            "你只抽取差旅需求，返回 json 对象，禁止执行操作。金额为整数分，时间为 +08:00；"
            "仅包含用户明确提供或修改的 patch 字段；不得补猜地址、日期、税费、政策出处。"
            "有歧义写入 clarifications，不替用户决定。此次例外放 trip_overrides。"
            "禁止生成 preferences、confirmed_fields、locked_ids。用户要求车票别动时"
            "设置 lock_transport=true，由代码解析当前车票。policy 只有明确版本和出处才 provided。"
            "首次生成时，根据本次需求给出 0 到 3 道选择题；每题只给 kind 和自然的中文 prompt，"
            "由应用提供固定选项。本次取舍未知可问 priority；提到报销但缺上限可问 reimbursement；"
            "当天往返或提前留宿有实际取舍且未说明可问 stay。避免重复询问已经明确的信息。"
            "明确的报销额度写 reimbursement_cap_cents，个人预算另记；有报销不代表有预算数字。"
            "已明确的行程倾向写 trip_overrides，舒适用 ranking=comfort，稳妥用 ranking=reliability，"
            "当天往返用 stay=same_day，可提前一晚用 stay=overnight_allowed。修改不重复出首轮选择题。"
            "示例 json：{\"intent\":\"modify\",\"patch\":{\"hotel_cap_cents\":45000},"
            "\"lock_transport\":true,\"clarifications\":[]}。以下 schema 是完整输出约束："
            + json.dumps(ExtractedCommand.model_json_schema(), ensure_ascii=False)
        )
        content = json.dumps({"now": now.isoformat(), "current_request": current.model_dump(mode="json"),
                              "user_message": message}, ensure_ascii=False)
        try:
            response = await self.client.chat.completions.create(
                model=settings.model_name, messages=[
                    {"role": "system", "content": system}, {"role": "user", "content": content}],
                response_format={"type": "json_object"}, stream=False,
                max_tokens=4096, temperature=0,
            )
        except APITimeoutError:
            raise InterpretationError("model_timeout") from None
        except APIStatusError:
            raise InterpretationError("model_http_error") from None
        except APIConnectionError:
            raise InterpretationError("model_connection_error") from None
        except (APIResponseValidationError, json.JSONDecodeError, ValidationError):
            raise InterpretationError("model_output_invalid") from None
        try:
            choice = response.choices[0]
            if choice.finish_reason != "stop":
                raise InterpretationError("model_output_incomplete")
            text = choice.message.content
            if not isinstance(text, str) or not text.strip():
                raise InterpretationError("model_output_empty")
            return ExtractedCommand.model_validate_json(text)
        except (AttributeError, IndexError, TypeError, ValueError) as exc:
            if isinstance(exc, InterpretationError):
                raise
            # 不修复/猜测无效 JSON，不 eval，不将半截输出当作用户需求。
            raise InterpretationError("model_output_invalid") from None


async def extract_command(interpreter: Interpreter, message: str, current: TripRequest,
                          *, now: datetime) -> ExtractedCommand:
    return await interpreter.extract(message, current, now=now)


async def extract_request_patch(interpreter: Interpreter, message: str, current: TripRequest,
                                *, now: datetime) -> TripRequest:
    return (await extract_command(interpreter, message, current, now=now)).patch


def explain_result(result: PlanResult, previous: TripVersion | None = None) -> str:
    """由已计算字段解释，避免二次模型调用杜撰价格；可直接用于审核页面。"""
    if result.status == PlanStatus.RECOMMENDED:
        return (f"找到 {len(result.plans)} 个可选择方案；酒店按参考价推荐，完整总价及逐晚政策合规性尚未验证。"
                "可保存并确认采用安排；确认不代表下单或库存保证，最终房型、含税价与库存以飞猪页面为准。")
    if result.status == PlanStatus.FEASIBLE:
        best = result.plans[0]
        return (f"固定候选中找到 {len(result.plans)} 个可行方案；首选总价 {best.total_cents // 100}"
                f".{best.total_cents % 100:02d} 元，含已知票价、逐晚房费及市内估价；"
                "不含餐饮及个人消费。合成数据仅供评审，不代表真实库存或已预订。")
    reasons = result.missing or result.conflicts or [result.status.value]
    preserved = " 原版本和确认状态保持不变。" if previous else ""
    return "本次未生成可提交方案，需处理：" + "、".join(reasons) + "。" + preserved
