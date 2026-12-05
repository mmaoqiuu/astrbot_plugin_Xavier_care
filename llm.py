"""LLM 供应商选择。

这个模块只解决一件事：插件自己发起的生成调用（目前是数据共振）不再
必然跟着「当前会话的聊天模型」走，而是可以在面板里单独指定一个便宜
的供应商。没填就完全保持旧行为。

设计取舍：
- 拿不到指定供应商时是否退回会话模型，由 care_llm_fallback_enabled 决定；
- 所有异常都在这里吃掉，调用方拿到 None 就按「这次不生成」处理，
  绝不让选模型这件事影响健康数据的记录。
"""
from __future__ import annotations

from typing import Any

from astrbot.api import logger

PLUGIN_TAG = "[Xavier_care]"


def _provider_id(config: Any) -> str:
    """读取面板里配置的供应商 ID；读不到就当没填。"""
    if config is None:
        return ""
    try:
        value = config.get("care_llm_provider_id", "")
    except Exception:
        return ""
    return str(value or "").strip()


def fallback_enabled(config: Any) -> bool:
    """指定的供应商找不到时，是否退回会话模型。默认 True。"""
    if config is None:
        return True
    try:
        value = config.get("care_llm_fallback_enabled", True)
    except Exception:
        return True
    if value is None:
        return True
    return bool(value)


def pick_provider(
    context: Any,
    umo: str | None = None,
    config: Any = None,
    tag: str = "",
    quiet: bool = False,
) -> Any | None:
    """选取本次生成要用的 provider。

    Args:
        context: AstrBot 的 Star Context。
        umo: unified_msg_origin，没配指定供应商时用它拿会话模型。
        config: 插件配置（GroupedConfig 代理即可）。
        tag: 日志前缀，说明这次是哪个功能在用模型。
        quiet: 面板这类高频调用传 True，避免刷日志。

    Returns:
        provider 实例；返回 None 表示这次不要生成。
    """
    label = f"{PLUGIN_TAG} {tag}" if tag else PLUGIN_TAG
    provider_id = _provider_id(config)

    if provider_id:
        provider = None
        try:
            provider = context.get_provider_by_id(provider_id)
        except Exception:
            logger.exception(f"{label} 按 ID 取供应商失败：{provider_id}")
        if provider is not None:
            if not quiet:
                logger.info(f"{label} 使用指定供应商：{provider_id}")
            return provider

        if not fallback_enabled(config):
            logger.warning(
                f"{label} 未找到供应商 {provider_id}，"
                "且已关闭回退，本次跳过生成（不产生费用）"
            )
            return None
        logger.warning(f"{label} 未找到供应商 {provider_id}，本次退回会话模型")

    # 调用方没给会话时，用推送目标会话兜底，避免落到「默认提供商」
    if not umo and config is not None:
        for key in ("care_target_umo", "push_target_umo"):
            try:
                candidate = str(config.get(key, "") or "").strip()
            except Exception:
                candidate = ""
            if candidate:
                umo = candidate
                break

    try:
        if umo:
            try:
                provider = context.get_using_provider(umo)
            except TypeError:
                provider = context.get_using_provider()
        else:
            provider = context.get_using_provider()
    except Exception:
        logger.exception(f"{label} 取会话模型失败")
        return None
    if provider is not None and not quiet and not provider_id:
        logger.info(f"{label} 使用会话模型")
    return provider
