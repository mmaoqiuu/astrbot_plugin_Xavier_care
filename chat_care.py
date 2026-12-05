"""Xavier_care 聊天内自然关怀（v1.9.1）。

为什么要多这一条路
------------------
主动推送那条路的闸门里有一道「对话互斥」——她刚说完话的几分钟内不插播。
这道闸门本身是对的（否则会出现「她刚说完，机器人立刻另起一句」的自相矛盾），
但副作用是：她一天里最需要被惦记的时候（正跟你/朋友说着话），关怀反而最
容易被拦下，最后变成「她安静了才收到一条」。

所以补第二条路：不新增任何消息，只把「今天可以顺口提一句」的要点注入到她
这一轮 LLM 请求的系统提示里，由角色自己在回复里自然带出来。

两层内容
--------
1. 语境行（每天照带）：在经期第 N 天 / 距预测经期约 X 天。
   作用是让角色知道「现在是什么日子」，语气自己会软下来，不用她开口提。
2. 可选关怀点（最多 max_items 条）：今天命中的异常里，既没被主动推送推过、
   也不在静默期内的，取原始 hint 压成一句。

去重（防复读机）
----------------
- 同一类型注入后 chat_hint_ttl_hours 小时内不再注入；
- 当天已经被主动推送推过的类型不再注入（推过就不用再念叨一遍）；
- 反向去重：注入过的类型当天不再走主动推送（main 的 monitor tick 查询
  mentioned_types_today() 判断），避免「刚聊过又被单独推一条」；
- 语境行不参与去重：经期期间每天带，天数本身就在变，不会显得重复。

设计取舍
--------
- 不注入任何原始数值（步数 / 血氧 / 心率曲线），那些留给 check_health 工具：
  既省 token，也避免角色变成播报机器人。
- 注入是「软提示」：里面明确写了「可以完全不提」，不强制、不占每日额度、
  不计冷却、不参与主动推送的任何闸门判定。
- 「是否已经提过」用「是否已注入」近似：我们无法判断模型有没有真的说出口，
  所以只要注入了就当作提过，宁少不重复。
- 状态文件原子写入，坏文件一律当空处理——关怀功能不该因为她手机上少一条
  数据而崩掉。
"""
from __future__ import annotations

import json
import os
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from astrbot.api import logger

from . import health_logic

# 状态文件：记录每个要点「上次注入时间」，同时供反向去重查「今天提过哪些」。
STATE_FILE = "chat_hint_state.json"
# 主动推送的日志，用来判断「今天哪些类型已经推过了」。
CARE_LOG_FILE = "care_log.jsonl"

# 经期相关类型不单独作为「关怀点」：经期只走主动推送，聊天注入完全不提，
# 免得每轮心声都在想月经。
PERIOD_TYPES: frozenset[str] = frozenset(
    {"period_started", "period_daily", "period_soon"}
)

HEAD = "【今日关怀备忘｜内部信息，别照念】"
FOOT = (
    "【怎么用】顺着当前话题自然地带一句关心就好，最多带一条；"
    "别为了它另起话题，别写成健康报告，绝对不要说「我监测到 / 数据显示 / "
    "检测到异常」这类词；对方正在说正事、或者情绪不好时，可以完全不提；"
    "同一件事不要反复叮嘱。"
)


ACTIVITY_HEAD = "【今日活动备忘｜内部信息，别照念】"
ACTIVITY_FOOT = (
    "【怎么用】先接住她当前的话，再顺口带一句，最多一次；"
    "不要报步数、不要念数据、不要说「我监测到」；"
    "她说不舒服 / 很忙 / 不想动，就顺着她，别劝、别追问、别重复叮嘱。"
)

# 类型名带档位，便于复用 mentioned / ttl 那套去重。
ACTIVITY_TYPES: frozenset[str] = frozenset(
    {"activity_low", "activity_slight", "activity_high"}
)

_ACTIVITY_HINTS: dict[str, str] = {
    health_logic.ACTIVITY_LOW: (
        "她今天到现在几乎没走动，多半一直宅在床上或家里。"
        "可以自然地问一句要不要一起吃点什么、或者今天想不想出门；"
        "语气轻一点，别像在管她。"
    ),
    health_logic.ACTIVITY_SLIGHT: (
        "她今天只零星走了几步，基本没出门。"
        "可以顺带提一句起来动一动、伸个懒腰、喝口水，"
        "或者问她今天打算做点什么。"
    ),
    health_logic.ACTIVITY_HIGH: (
        "她今天走了很多路，大概率在外面忙或跑了不少地方。"
        "可以心疼一句让她找地方坐下歇歇、泡个脚、早点回家。"
    ),
}


def build_activity_alert(
    health: dict[str, Any] | None,
    now: float | None = None,
    low_max: int = 500,
    slight_max: int = 3000,
    high_min: int = 6000,
    skip_before_hour: int = 12,
) -> dict[str, Any] | None:
    """把当天活动量变成一条「聊天里可以顺口说」的要点。不值得提就返回 None。"""
    try:
        ts = float(now if now is not None else time.time())
        status = health_logic.activity_status(
            health,
            now=datetime.fromtimestamp(ts),
            low_max=low_max,
            slight_max=slight_max,
            high_min=high_min,
            skip_before_hour=skip_before_hour,
        )
        hint = _ACTIVITY_HINTS.get(status)
        if not hint:
            return None
        return {"type": f"activity_{status}", "hint": hint, "activity": True}
    except Exception:
        logger.exception("[Xavier_care] 生成活动备忘失败，本轮跳过")
        return None


# ---------- 时间 / 状态文件 -------------------------------------------------

def date_key(ts: float | None = None) -> str:
    """时间戳 → 本地日期字符串（YYYY-MM-DD）。"""
    t = float(ts if ts is not None else time.time())
    return datetime.fromtimestamp(t).strftime("%Y-%m-%d")


def load_state(path: Path) -> dict[str, Any]:
    """读状态文件。文件不存在、内容损坏都返回空结构，绝不抛异常。"""
    try:
        raw = Path(path).read_text(encoding="utf-8")
        data = json.loads(raw)
        if not isinstance(data, dict):
            return {"mentioned": {}}
        if not isinstance(data.get("mentioned"), dict):
            data["mentioned"] = {}
        return data
    except FileNotFoundError:
        return {"mentioned": {}}
    except Exception:
        logger.exception("[Xavier_care] 读聊天关怀状态失败，按空状态处理")
        return {"mentioned": {}}


def save_state(path: Path, state: dict[str, Any]) -> bool:
    """原子写状态文件（临时文件 + os.replace）。失败只记日志。"""
    try:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(p.name + ".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, p)
        return True
    except Exception:
        logger.exception("[Xavier_care] 写聊天关怀状态失败（不影响本次回复）")
        return False


def prune_mentioned(
    mentioned: dict[str, Any],
    now: float | None = None,
    ttl_hours: float = 6.0,
) -> dict[str, float]:
    """清掉过期记录：既不在 TTL 内、又已经不是今天的，就丢掉。

    注意刻意保留「今天」的记录——哪怕 TTL 只有 1 小时，反向去重也要靠
    「今天提过没有」来判断，不能因为 TTL 过期就把当天记录删了。
    """
    now = float(now if now is not None else time.time())
    ttl_seconds = max(0.0, float(ttl_hours)) * 3600
    today = date_key(now)
    out: dict[str, float] = {}
    for k, v in (mentioned or {}).items():
        try:
            ts = float(v)
        except (TypeError, ValueError):
            continue
        if ts > now:
            ts = now
        if (now - ts) < ttl_seconds or date_key(ts) == today:
            out[str(k)] = ts
    return out


def mentioned_types_today(
    state: dict[str, Any],
    now: float | None = None,
) -> set[str]:
    """今天已经注入过（≈ 已经顺口提过）的类型集合，供反向去重用。"""
    now = float(now if now is not None else time.time())
    today = date_key(now)
    out: set[str] = set()
    for k, v in (state.get("mentioned") or {}).items():
        try:
            ts = float(v)
        except (TypeError, ValueError):
            continue
        if date_key(ts) == today:
            out.add(str(k))
    return out


def pushed_types_today(care_log_path: Path, now: float | None = None) -> set[str]:
    """今天已经「主动推送成功」过的异常类型集合。

    读 care_log.jsonl：只看 ok=True 且 ts 是今天的行。文件不存在/坏行都跳过。
    """
    today = date_key(now)
    path = Path(care_log_path)
    out: set[str] = set()
    try:
        if not path.is_file():
            return out
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                j = json.loads(line)
            except Exception:
                continue
            if not j.get("ok"):
                continue
            if str(j.get("ts", ""))[:10] != today:
                continue
            t = str(j.get("type") or "").strip()
            if t:
                out.add(t)
    except Exception:
        logger.exception("[Xavier_care] 读关怀日志失败，按「今天没推过」处理")
    return out


# ---------- 提示词拼装 -----------------------------------------------------

def pick_points(
    alerts: list[dict[str, Any]] | None,
    mentioned: dict[str, Any] | None,
    pushed: set[str] | None = None,
    now: float | None = None,
    ttl_hours: float = 6.0,
    max_items: int = 2,
) -> list[dict[str, Any]]:
    """挑出可以顺口提一句的关怀点（保持原始顺序，最多 max_items 条）。"""
    now = float(now if now is not None else time.time())
    ttl_seconds = max(0.0, float(ttl_hours)) * 3600
    pushed = pushed or set()
    seen: set[str] = set()
    out: list[dict[str, Any]] = []

    for a in alerts or []:
        if not isinstance(a, dict):
            continue
        t = str(a.get("type") or "").strip()
        hint = str(a.get("hint") or "").strip()
        if not t or not hint or t in seen:
            continue
        if t in PERIOD_TYPES:
            # 经期只在主动推送里说，聊天注入不列点
            continue
        if t in pushed:
            # 今天已经主动推送过：不再念叨
            continue
        try:
            last = float((mentioned or {}).get(t, 0) or 0)
        except (TypeError, ValueError):
            last = 0.0
        if last and (now - last) < ttl_seconds:
            # 静默期内：同一个要点不反复注入
            continue
        seen.add(t)
        out.append({"type": t, "hint": hint})
        if len(out) >= max(1, int(max_items)):
            break
    return out


def build_hint(
    alerts: list[dict[str, Any]] | None,
    period: dict[str, Any] | None,
    mentioned: dict[str, Any] | None = None,
    pushed: set[str] | None = None,
    now: float | None = None,
    ttl_hours: float = 6.0,
    max_items: int = 2,
    soon_days: int = 2,
) -> tuple[str, list[str]]:
    """拼出注入文本。返回 (文本, 本次用到的类型列表)；没内容时返回 ("", [])。

    period / soon_days 仅为兼容旧调用保留：经期不再进聊天注入，只走主动推送。
    """
    lines: list[str] = []
    used: list[str] = []

    for p in pick_points(
        alerts,
        mentioned=mentioned,
        pushed=pushed,
        now=now,
        ttl_hours=ttl_hours,
        max_items=max_items,
    ):
        lines.append(f"- {p['hint']}")
        used.append(p["type"])

    if not lines:
        return "", []
    return "\n".join([HEAD, *lines, FOOT]), used


class ChatCareInjector:
    """把上面的纯逻辑接到配置和状态文件上（每轮回复调用一次）。"""

    def __init__(self, data_dir: Path, config: Any):
        self.data_dir = Path(data_dir)
        self.config = config
        self.state_path = self.data_dir / STATE_FILE
        self.care_log_path = self.data_dir / CARE_LOG_FILE

    # -- 小工具：配置读取容错（配置项缺失/类型不对都不该崩） ----------------
    def _cfg_bool(self, key: str, default: bool) -> bool:
        try:
            v = self.config.get(key)
            return default if v is None else bool(v)
        except Exception:
            return default

    def _cfg_int(self, key: str, default: int) -> int:
        try:
            v = self.config.get(key)
            return default if v is None else int(v)
        except (TypeError, ValueError):
            return default

    def _cfg_float(self, key: str, default: float) -> float:
        try:
            v = self.config.get(key)
            return default if v is None else float(v)
        except (TypeError, ValueError):
            return default

    # -- 对外 ------------------------------------------------------------
    @property
    def enabled(self) -> bool:
        return self._cfg_bool("care_in_chat_enabled", True)

    def mentioned_types_today(self) -> set[str]:
        """今天注入过（≈ 聊到过）的类型，供反向去重。"""
        return mentioned_types_today(load_state(self.state_path))

    def _activity_cfg(self) -> dict[str, int]:
        """活动分档阈值（配置缺项/写错都回落到默认值）。"""
        return {
            "low_max": self._cfg_int("activity_low_max_steps", 500),
            "slight_max": self._cfg_int("activity_slight_max_steps", 3000),
            "high_min": self._cfg_int("activity_high_min_steps", 6000),
            "skip_before_hour": self._cfg_int("activity_skip_before_hour", 12),
        }

    def render(
        self,
        alerts: list[dict[str, Any]] | None,
        period: dict[str, Any] | None,
        health: dict[str, Any] | None = None,
        suppress_activity: bool = False,
    ) -> tuple[str, list[str]]:
        """生成注入文本并记账。返回 (文本, 本次用到的类型)。

        health: 当天数据（health_logic.load_latest 的结果），用于活动备忘。
        suppress_activity: 她这一轮在说不舒服 / 很忙 / 不想动，就别提活动。
        """
        now = time.time()
        ttl = self._cfg_float("chat_hint_ttl_hours", 6.0)
        max_items = self._cfg_int("chat_hint_max_items", 2)

        state = load_state(self.state_path)
        mentioned = prune_mentioned(
            state.get("mentioned") or {}, now=now, ttl_hours=ttl
        )
        pushed = pushed_types_today(self.care_log_path, now=now)

        # 活动备忘：一天只提一次，且不占用普通要点的名额。
        today = date_key(now)
        activity_alert: dict[str, Any] | None = None
        if (
            not suppress_activity
            and self._cfg_bool("activity_guide_enabled", True)
            and str(state.get("activity_date") or "") != today
        ):
            activity_alert = build_activity_alert(
                health, now=now, **self._activity_cfg()
            )

        plain_alerts = [
            a for a in (alerts or []) if not (isinstance(a, dict) and a.get("activity"))
        ]
        text, used = build_hint(
            plain_alerts,
            period,
            mentioned=mentioned,
            pushed=pushed,
            now=now,
            ttl_hours=ttl,
            max_items=max_items,
        )

        if activity_alert:
            block = "\n".join(
                [ACTIVITY_HEAD, f"- {activity_alert['hint']}", ACTIVITY_FOOT]
            )
            text = f"{text}\n\n{block}" if text else block
            used.append(activity_alert["type"])
            state["activity_date"] = today

        # 记账：无论这次文本里有没有点，都把修剪后的 mentioned 落盘，
        # 免得过期记录一直堆在文件里。
        for t in used:
            mentioned[t] = now
        state["mentioned"] = mentioned
        state["last_inject_ts"] = now if text else state.get("last_inject_ts", 0)
        state["last_used"] = used
        save_state(self.state_path, state)
        return text, used
