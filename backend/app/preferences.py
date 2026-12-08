"""纯偏好规则。没有数据库副作用，单次操作不会隐式训练或改写长期偏好。"""
from .schemas import Preferences


def validate_preference_patch(patch: dict | Preferences) -> Preferences:
    """保留 fields_set：未提交不变，显式 null 清除该项，any 表示明确不限。"""
    return Preferences.model_validate(patch)


def merge_preferences(long_term: Preferences, overrides: Preferences) -> Preferences:
    # 不可直接 overrides.model_dump()，否则默认 None/[] 会覆盖已有长期值。
    merged = long_term.model_dump()
    merged.update(overrides.model_dump(exclude_unset=True))
    return Preferences.model_validate(merged)
