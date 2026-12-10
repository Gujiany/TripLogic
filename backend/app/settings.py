"""本地配置边界；不导入根目录 config，也不在导入时读取任何凭据。

参考：https://docs.pydantic.dev/latest/concepts/pydantic_settings/
"""
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, HttpUrl, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    # 绝对路径保证从仓库根目录或 backend 启动时读取同一个文件。
    # .env 也供供应商脚本使用，所以忽略其中不属于本应用的配置项。
    model_config = SettingsConfigDict(
        env_prefix="TRIPLOGIC_", env_file=Path(__file__).resolve().parents[1] / ".env",
        env_file_encoding="utf-8", extra="ignore", hide_input_in_errors=True,
        env_ignore_empty=True,
    )

    app_name: str = "TripLogic"
    candidate_mode: Literal["synthetic", "live"] = "synthetic"
    hotel_provider: Literal["synthetic", "flyai"] = "synthetic"
    variflight_api_key: SecretStr | None = Field(default=None, validation_alias="VARIFLIGHT_API_KEY")
    amap_maps_api_key: SecretStr | None = Field(default=None, validation_alias="AMAP_MAPS_API_KEY")
    flyai_api_key: SecretStr | None = Field(default=None, validation_alias="FLYAI_API_KEY")
    database_url: SecretStr | None = None
    model_enabled: bool = False
    model_base_url: HttpUrl | None = None
    model_name: str | None = None
    model_api_key: SecretStr | None = None
    tracing_enabled: bool = False
    langsmith_api_key: SecretStr | None = None
    langsmith_project: str | None = None
    sse_ping_seconds: int = Field(default=15, ge=1, le=60)
    sse_send_timeout_seconds: float = Field(default=30, gt=0, le=300)

    @model_validator(mode="after")
    def validate_integrations(self):
        # 此处只验证配置关系，不创建客户端、不探测网络，也不消费模型额度。
        if self.hotel_provider == "flyai" and not (
            self.flyai_api_key and self.flyai_api_key.get_secret_value().strip()
        ):
            raise ValueError("启用 FlyAI 须配置 FLYAI_API_KEY")
        if self.candidate_mode == "live" and not (
            self.model_enabled and self.variflight_api_key and self.amap_maps_api_key
        ):
            raise ValueError("真实候选需要启用模型并配置飞常准和高德 Key")
        if self.database_url is not None:
            value = self.database_url.get_secret_value()
            if not value.startswith(("postgresql://", "postgres://")):
                raise ValueError("database_url 必须使用 PostgreSQL URI")
        if self.model_enabled and not (
            self.model_base_url and self.model_name and self.model_name.strip()
            and self.model_api_key and self.model_api_key.get_secret_value().strip()
        ):
            raise ValueError("启用模型须配置 model_base_url、model_name、model_api_key")
        if self.tracing_enabled and not (
            self.langsmith_project and self.langsmith_project.strip()
            and self.langsmith_api_key and self.langsmith_api_key.get_secret_value().strip()
        ):
            raise ValueError("启用追踪须配置 langsmith_project、langsmith_api_key")
        return self

    def require_database(self) -> str:
        """由后续数据库生命周期调用；未接入存储时不能降级为内存持久化。"""
        if self.database_url is None:
            raise ValueError("数据库服务需要 TRIPLOGIC_DATABASE_URL")
        return self.database_url.get_secret_value()


@lru_cache
def get_settings() -> Settings:
    """每个进程读取一次；测试可传 Settings 或主动调用 cache_clear()。"""
    return Settings()
