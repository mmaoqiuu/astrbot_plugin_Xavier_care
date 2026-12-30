"""配置分组兼容层。

面板上的配置现在是嵌套结构（基础 / 接收 / 闸门 / 规则 / 聊天 / 镜像 / 维护），
但业务代码仍沿用原来的平铺键名。这个模块负责两件事：

1. 把旧版平铺配置迁移进新分组，迁移前留一份备份；
2. 提供一个只读优先、写入回分组的代理，让 ``config.get("check_interval")``
   这类旧写法继续可用。

迁移只执行一次，靠顶层 ``_config_version`` 标记。旧键在 schema 里保留为
invisible，避免 AstrBot 在加载时把旧版自定义值当成未知键删掉。
"""
from __future__ import annotations

import logging
import shutil
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# 分组 -> 该组包含的键。顺序同时决定配置面板里的字段顺序。
# 面板只有三块：日常关怀 / 连接与会话 / 高级阈值（收起来）。
GROUP_FIELDS: dict[str, tuple[str, ...]] = {
    "care": (
        "perceptkit_enabled",
        "perceptkit_shadow_mode",
        "monitor_enabled",
        "daily_push_limit",
        "quiet_hours_start",
        "quiet_hours_end",
        "care_in_chat_enabled",
        "min_push_interval_minutes",
        "dialog_guard_minutes",
        "activity_guide_enabled",
    ),
    "conn": (
        "listen_port",
        "public_host",
        "auth_token",
        "push_target_umo",
        "care_target_umo",
        "retention_days",
        "care_llm_provider_id",
        "care_llm_fallback_enabled",
    ),
    "advanced": (
        "check_interval",
        "fallback_care",
        "care_guard_enabled",
        "group_cooldown_hours_sleep",
        "group_cooldown_hours_fatigue",
        "group_cooldown_hours_night",
        "group_cooldown_hours_period",
        "group_cooldown_hours_forecast",
        "group_cooldown_hours_hr",
        "baseline_days",
        "rule_resting_hr_high",
        "resting_hr_z",
        "rule_sleep_low",
        "sleep_short_min",
        "rule_hrv_low",
        "hrv_z",
        "rule_spo2_low",
        "spo2_threshold",
        "hr_spike_enabled",
        "rule_late_night",
        "late_night_bedtime_min",
        "rule_late_night_realtime",
        "late_night_start_time",
        "late_night_end_time",
        "late_night_hr_ratio",
        "rule_period_started",
        "period_daily_care",
        "period_daily_step_threshold",
        "rule_period_soon",
        "period_soon_days",
        "period_soon_max_stale_days",
        "chat_hint_max_items",
        "chat_hint_ttl_hours",
        "chat_hint_dedup_push",
        "activity_low_max_steps",
        "activity_slight_max_steps",
        "activity_high_min_steps",
        "activity_skip_before_hour",
        "care_log_enabled",
    ),
}

# v3 及以前的分组结构，只用于把旧值搬进新分组。
LEGACY_GROUPS: dict[str, tuple[str, ...]] = {
    "basic": (
        "monitor_enabled",
        "care_in_chat_enabled",
        "check_interval",
        "quiet_hours_start",
        "quiet_hours_end",
        "fallback_care",
    ),
    "receive": (
        "listen_port",
        "public_host",
        "auth_token",
        "push_target_umo",
        "retention_days",
    ),
    "guard": (
        "care_guard_enabled",
        "daily_push_limit",
        "min_push_interval_minutes",
        "dialog_guard_minutes",
        "group_cooldown_hours_sleep",
        "group_cooldown_hours_fatigue",
        "group_cooldown_hours_night",
        "group_cooldown_hours_period",
        "group_cooldown_hours_forecast",
        "group_cooldown_hours_hr",
    ),
    "rules": (
        "baseline_days",
        "rule_resting_hr_high",
        "resting_hr_z",
        "rule_sleep_low",
        "sleep_short_min",
        "rule_hrv_low",
        "hrv_z",
        "rule_spo2_low",
        "spo2_threshold",
        "hr_spike_enabled",
        "rule_late_night",
        "late_night_bedtime_min",
        "rule_late_night_realtime",
        "late_night_start_time",
        "late_night_end_time",
        "late_night_hr_ratio",
        "rule_period_started",
        "period_daily_care",
        "period_daily_step_threshold",
        "rule_period_soon",
        "period_soon_days",
        "period_soon_max_stale_days",
    ),
    "chat": (
        "chat_hint_max_items",
        "chat_hint_ttl_hours",
        "chat_hint_dedup_push",
        "activity_guide_enabled",
        "activity_low_max_steps",
        "activity_slight_max_steps",
        "activity_high_min_steps",
        "activity_skip_before_hour",
    ),
    # 旧版 mirror 分组已废弃，只认其中的会话键做迁移。
    "mirror": ("mirror_target_umo",),
    "llm": (
        "care_llm_provider_id",
        "care_llm_fallback_enabled",
    ),
    "misc": ("care_log_enabled",),
}

KEY_TO_PATH: dict[str, tuple[str, str]] = {
    key: (group, key)
    for group, keys in GROUP_FIELDS.items()
    for key in keys
}

# 旧键 -> 「旧分组, 键」；旧分组名已经不在 schema 里，只用于迁移。
LEGACY_PATH: dict[str, tuple[str, str]] = {
    key: (group, key)
    for group, keys in LEGACY_GROUPS.items()
    for key in keys
}

# schema 里保留的隐藏兼容区：旧版平铺键全部搬进了这个分组。
LEGACY_GROUP_SECTION = "legacy_compat"

# 旧键名 -> 新键名。只用于兼容读取和一次性迁移。
ALIASES: dict[str, str] = {
    "mirror_target_umo": "care_target_umo",
    "quiet_start": "quiet_hours_start",
    "quiet_end": "quiet_hours_end",
    "rule_period_daily": "period_daily_care",
    # v6：感知链开关改名
    "percept_enabled": "perceptkit_enabled",
    "percept_dry_run": "perceptkit_shadow_mode",
}

# 旧版默认值。迁移时只复制「和默认值不同」的项，避免把旧默认值覆盖到
# 用户刚在新分组里改过的值上。
DEFAULTS: dict[str, Any] = {
    "monitor_enabled": True,
    "care_in_chat_enabled": True,
    "activity_guide_enabled": True,
    "activity_low_max_steps": 500,
    "activity_slight_max_steps": 3000,
    "activity_high_min_steps": 6000,
    "activity_skip_before_hour": 12,
    "check_interval": 900,
    "quiet_hours_start": 23,
    "quiet_hours_end": 7,
    "fallback_care": "怎么又不舒服了？过来，跟我说说。",
    "listen_port": 8787,
    "auth_token": "",
    "push_target_umo": "",
    "retention_days": 180,
    "care_guard_enabled": True,
    "daily_push_limit": 2,
    "min_push_interval_minutes": 180,
    "dialog_guard_minutes": 5,
    "group_cooldown_hours_sleep": 12.0,
    "group_cooldown_hours_fatigue": 12.0,
    "group_cooldown_hours_night": 2.0,
    "group_cooldown_hours_period": 20.0,
    "group_cooldown_hours_forecast": 168.0,
    "group_cooldown_hours_hr": 12.0,
    "baseline_days": 7,
    "rule_resting_hr_high": True,
    "resting_hr_z": 2.0,
    "rule_sleep_low": True,
    "sleep_short_min": 90,
    "rule_hrv_low": False,
    "hrv_z": 1.5,
    "rule_spo2_low": True,
    "spo2_threshold": 95,
    "hr_spike_enabled": False,
    "rule_late_night": True,
    "late_night_bedtime_min": 30,
    "rule_late_night_realtime": True,
    "late_night_start_time": "01:00",
    "late_night_end_time": "05:00",
    "late_night_hr_ratio": 1.15,
    "rule_period_started": True,
    "period_daily_care": True,
    "period_daily_step_threshold": 7000,
    "rule_period_soon": True,
    "period_soon_days": 2,
    "period_soon_max_stale_days": 5,
    "chat_hint_max_items": 2,
    "chat_hint_ttl_hours": 6.0,
    "chat_hint_dedup_push": True,
    "care_target_umo": "",
    "care_log_enabled": True,
    "care_llm_provider_id": "",
    "care_llm_fallback_enabled": True,
    # v6 感知链开关
    "perceptkit_enabled": True,
    "perceptkit_shadow_mode": True,
    # 旧别名默认值
    "quiet_start": 23,
    "quiet_end": 7,
    "rule_period_daily": True,
}

CONFIG_VERSION = "6"


def _nested_default(key: str) -> Any:
    target = ALIASES.get(key, key)
    return DEFAULTS.get(target)


def _backup_config(raw: Any) -> None:
    """迁移前把旧配置文件复制一份；失败不影响启动。"""
    try:
        path = Path(str(getattr(raw, "config_path", "") or ""))
        if not path.is_file():
            return
        backup = path.with_name(path.name + ".v1.bak")
        if not backup.exists():
            shutil.copy2(path, backup)
    except Exception:
        logger.warning("[Xavier_care] 配置备份失败，继续迁移", exc_info=True)


def _legacy_sources(raw: Any, key: str) -> list[Any]:
    """按优先级收集旧位置的候选值：旧分组 > 隐藏兼容区 > 顶层平铺。"""
    values: list[Any] = []
    old_group = LEGACY_PATH.get(key)
    if old_group:
        section = raw.get(old_group[0])
        if isinstance(section, dict) and key in section:
            values.append(section[key])
    compat = raw.get(LEGACY_GROUP_SECTION)
    if isinstance(compat, dict) and key in compat:
        values.append(compat[key])
    if key in raw:
        values.append(raw[key])
    return values


def _copy_legacy_values(raw: Any) -> None:
    for legacy_key, target_key in {**{k: k for k in KEY_TO_PATH}, **ALIASES}.items():
        candidates = _legacy_sources(raw, legacy_key)

        group, subkey = KEY_TO_PATH.get(target_key, ("", ""))
        if not group:
            continue
        section = raw.get(group)

        # v6：改名项旧值可能仍留在同一个新分组里（例如旧 schema 的 care.percept_enabled），
        # 优先把它搬到新键，再删掉旧键。
        if legacy_key != target_key and isinstance(section, dict) and legacy_key in section:
            candidates.insert(0, section[legacy_key])
        if not isinstance(section, dict):
            section = {}
            raw[group] = section

        # 新分组里已经是非默认值，说明用户已经改过，优先保留新值。
        if subkey in section and section[subkey] != _nested_default(target_key):
            continue

        for value in candidates:
            if value is None or value == DEFAULTS.get(legacy_key):
                continue
            section[subkey] = value
            break

        # 搬完就把旧键从现分组里清掉，避免残留在面板看不到的地方。
        if legacy_key != target_key:
            section.pop(legacy_key, None)

    # 镜像功能已整块删除：残留的 mirror_* 平铺键一并清掉。
    for key in [k for k in list(raw.keys()) if str(k).startswith("mirror_")]:
        try:
            del raw[key]
        except Exception:
            logger.warning("[Xavier_care] 删除旧配置项 %s 失败", key)

    # 旧分组整体搬完后从配置里摘掉，避免留下看不见的死字段。
    for old_group in LEGACY_GROUPS:
        if old_group in raw:
            try:
                del raw[old_group]
            except Exception:
                logger.warning("[Xavier_care] 删除旧配置分组 %s 失败", old_group)


def migrate_and_wrap(raw: Any) -> "GroupedConfig":
    """迁移旧配置并返回兼容代理；重复调用不会重复迁移。"""
    if str(raw.get("_config_version") or "") != CONFIG_VERSION:
        # 全新配置或旧值都等于新默认值时，没有可迁移内容，不留无意义备份。
        changed = any(
            key in raw and raw.get(key) != value
            for key, value in DEFAULTS.items()
        )
        if changed:
            _backup_config(raw)
        _copy_legacy_values(raw)
        raw["_config_version"] = CONFIG_VERSION
        try:
            raw.save_config()
        except Exception:
            logger.warning("[Xavier_care] 配置迁移写回失败，本次仍按新结构运行", exc_info=True)
    return GroupedConfig(raw)


class GroupedConfig:
    """把嵌套配置伪装成原来的平铺配置。"""

    def __init__(self, raw: Any):
        object.__setattr__(self, "_raw", raw)

    def _lookup(self, key: str) -> tuple[Any, bool]:
        target = ALIASES.get(key, key)
        path = KEY_TO_PATH.get(target)
        if path:
            group, subkey = path
            section = self._raw.get(group)
            if isinstance(section, dict) and subkey in section:
                return section[subkey], True
        compat = self._raw.get(LEGACY_GROUP_SECTION)
        if isinstance(compat, dict) and target in compat:
            return compat[target], True
        if target in self._raw:
            return self._raw[target], True
        if key in self._raw:
            return self._raw[key], True
        return None, False

    def get(self, key: str, default: Any = None) -> Any:
        value, found = self._lookup(key)
        return value if found else default

    def __getitem__(self, key: str) -> Any:
        value, found = self._lookup(key)
        if not found:
            raise KeyError(key)
        return value

    def __setitem__(self, key: str, value: Any) -> None:
        target = ALIASES.get(key, key)
        path = KEY_TO_PATH.get(target)
        if not path:
            self._raw[key] = value
            return
        group, subkey = path
        section = self._raw.get(group)
        if not isinstance(section, dict):
            section = {}
            self._raw[group] = section
        section[subkey] = value

    def __contains__(self, key: str) -> bool:
        _, found = self._lookup(str(key))
        return found

    def __iter__(self):
        return iter(self._raw)

    def __len__(self) -> int:
        return len(self._raw)

    def keys(self):
        return self._raw.keys()

    def items(self):
        return self._raw.items()

    def values(self):
        return self._raw.values()

    def update(self, *args, **kwargs) -> None:
        self._raw.update(*args, **kwargs)

    def setdefault(self, key: str, default: Any = None) -> Any:
        value, found = self._lookup(key)
        if found:
            return value
        self[key] = default
        return default

    def save_config(self, *args, **kwargs):
        return self._raw.save_config(*args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._raw, name)

    def __repr__(self) -> str:
        return f"GroupedConfig({self._raw!r})"
