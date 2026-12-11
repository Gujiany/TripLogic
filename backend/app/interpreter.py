"""DeepSeek JSON 抽取边界；模型不负责确认、写库、费用计算或政策裁决。

依据：https://api-docs.deepseek.com/guides/json_mode/
AsyncOpenAI SDK 客户端由应用生命周期创建并注入，不在每次抽取时新建。
本模块不导入旧 config，不自动调用 API，也不把请求正文或密钥写日志。
"""
import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from openai import (APIConnectionError, APIResponseValidationError, APIStatusError,
                    APITimeoutError, AsyncOpenAI, DefaultAsyncHttpx2Client, Timeout)
from pydantic import Field, model_validator

from .schemas import Contract, QuestionDraft, SuggestedTimeField, TripRequest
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
    suggested_fields: list[SuggestedTimeField] = Field(default_factory=list)

    @model_validator(mode="after")
    def forbid_model_authority(self):
        # 长期偏好必须通过专门接口修改；当次例外使用 trip_overrides。
        # 禁止模型伪造确认状态、长期偏好或猜测锁定 ID。
        forbidden = {"confirmed_fields", "preferences", "locked_ids", "map_places"}
        if forbidden & self.patch.model_fields_set:
            raise ValueError("模型不能声明确认、改写长期偏好或编造锁定和地图地点 ID")
        if len({question.kind for question in self.questions}) != len(self.questions):
            raise ValueError("同类选择题不能重复")
        return self


@dataclass
class Interpreter:
    client: AsyncOpenAI
    settings: Settings

    async def extract(self, message: str, current: TripRequest, *, now: datetime,
                      on_reasoning: Callable[[str], None] | None = None) -> ExtractedCommand:
        settings = self.settings
        if not settings.model_enabled:
            raise InterpretationError("model_not_enabled")
        # 本项目现有供应商为 DeepSeek。不凭协议相似性擅自切换供应商。
        if settings.model_base_url.host != "api.deepseek.com":
            raise InterpretationError("unsupported_model_provider")
        system = (
            "你只抽取差旅需求，返回 json 对象，禁止执行操作。金额为整数分，时间为 +08:00；"
            "patch 仅记录用户明确提供或修改的信息、能由明确地标识别的目的城市及下列时间建议；"
            "不得补猜地址、日期、税费、政策出处。"
            "有歧义写入 clarifications，不替用户决定。此次例外放 trip_overrides。"
            "destination 是用于跨城铁路和航班查询的目的城市，只写城市名。work_address 是门到门接驳的目的地点，"
            "保留用户给出的地标、校区、场馆或具体地址。区县、学校、景区、车站和机场都不能填进 destination。"
            "用户只给明确地标时，可以用常识识别所属城市。用户明确给出目的城市时优先使用该城市；"
            "如果地标与城市冲突，或同名地点无法判断城市，写入 clarifications 请求核对。城市不明确时省略 destination。"
            "具体校区或入口不明确时保留原地点名并追问，不补猜校区、街道或门牌。"
            "输出前检查 destination 是否是城市。例如目的地说的是西湖大学，地点补丁为 "
            '{"destination":"杭州","work_address":"西湖大学"}，并询问校区；'
            "去惠州西湖，destination=惠州，work_address=惠州西湖。"
            "首次生成时以 now 的北京时间解析“下周五”等日期。能确定工作日期但没有会议时段时，"
            "建议该日 10:00–11:00；明确下午则建议 14:00–15:00；只给开始时间可建议一小时。"
            "如果明确当天往返且出发或返回时间未给，在已知工作时段前后各留约三小时，作为当日时间窗建议。"
            "把建议值写入 patch，并在 suggested_fields 列出相应的 work_slots、earliest_departure 或 latest_return。"
            "用户已给出的值优先使用；日期不明确时先询问，不替用户选日期。修改现有行程时只处理本次要求。"
            "禁止生成 preferences、confirmed_fields、locked_ids、map_places。用户要求车票别动时"
            "设置 lock_transport=true，由代码解析当前车票。policy 只有明确版本和出处才 provided。"
            "首次生成时，根据本次需求给出 0 到 3 道选择题；每题只给 kind 和自然的中文 prompt，"
            "由应用提供固定选项。本次取舍未知可问 priority；提到报销但缺上限可问 reimbursement；"
            "当天往返或提前留宿有实际取舍且未说明可问 stay。避免重复询问已经明确的信息。"
            "明确的报销额度写 reimbursement_cap_cents，个人预算另记；有报销不代表有预算数字。"
            "已明确的行程倾向写 trip_overrides，舒适用 ranking=comfort，稳妥用 ranking=reliability，"
            "接驳公交优先用 ground_transport=transit，只坐公交用 transit_only，只驾车或打车用 driving_only，两种都想看用 compare。"
            "当天往返用 stay=same_day，可提前一晚用 stay=overnight_allowed。修改不重复出首轮选择题。"
            "示例 json：{\"intent\":\"modify\",\"patch\":{\"hotel_cap_cents\":45000},"
            "\"lock_transport\":true,\"clarifications\":[]}。以下 schema 是完整输出约束："
            + json.dumps(ExtractedCommand.model_json_schema(), ensure_ascii=False)
        )
        content = json.dumps({"now": now.isoformat(), "current_request": current.model_dump(mode="json"),
                              "user_message": message}, ensure_ascii=False)
        stream_options = ({"stream": True, "extra_body": {"thinking": {"type": "enabled"}}}
                          if on_reasoning is not None else {"stream": False})
        try:
            response = await self.client.chat.completions.create(
                model=settings.model_name, messages=[
                    {"role": "system", "content": system}, {"role": "user", "content": content}],
                response_format={"type": "json_object"}, max_tokens=4096, temperature=0, **stream_options,
            )
            if on_reasoning is not None:
                answer_parts = []
                finish_reason = None
                async with response as stream:
                    async for chunk in stream:
                        if not chunk.choices:
                            continue
                        choice = chunk.choices[0]
                        reasoning = getattr(choice.delta, "reasoning_content", None)
                        if isinstance(reasoning, str) and reasoning:
                            on_reasoning(reasoning)
                        if choice.delta.content:
                            answer_parts.append(choice.delta.content)
                        if choice.finish_reason is not None:
                            finish_reason = choice.finish_reason
                text = "".join(answer_parts)
            else:
                choice = response.choices[0]
                finish_reason = choice.finish_reason
                text = choice.message.content
            if finish_reason != "stop":
                raise InterpretationError("model_output_incomplete")
            if not isinstance(text, str) or not text.strip():
                raise InterpretationError("model_output_empty")
            return ExtractedCommand.model_validate_json(text)
        except APITimeoutError:
            raise InterpretationError("model_timeout") from None
        except APIStatusError:
            raise InterpretationError("model_http_error") from None
        except APIConnectionError:
            raise InterpretationError("model_connection_error") from None
        except InterpretationError:
            raise
        except (APIResponseValidationError, AttributeError, IndexError, TypeError, ValueError):
            # 不修复/猜测无效 JSON，不 eval，不将半截输出当作用户需求。
            raise InterpretationError("model_output_invalid") from None
