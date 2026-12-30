"""perceptkit 适配层：持久化、上报映射、规则、WakePort。

施工约定（与设计文档一致）：
- 存储：复用 kit 官方参考实现（InMemoryStorage）的**语义**，在每次事务边界把
  全部集合快照落盘到 data/ 下的 sqlite。这样不用手写 45 个方法的 SQL 语义，
  重启后状态还在；代价是"单进程、按事务快照"，不做多进程并发。
- 兜底直发：注入失败→直发；只要直发成功就是 accepted（绝不返回
  enqueue_failed，否则会重投，把额度耗光）。两条都失败才 enqueue_failed。
- bedtime：health_logic 存的是 "HH:MM"，这里换算成"距 00:00 的分钟数"。
"""
from __future__ import annotations

import pickle
import sqlite3
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping, Sequence

from perceptkit import IngestContext, PerceptionKit, ReportEnvelope, WakeReceipt
from perceptkit.conformance.memory import InMemoryStorage
from perceptkit.manifest.minimal import HEALTH_VITALS
from perceptkit.manifest.types import FieldDefinition
from perceptkit.rules.types import EventDefinition, Lifecycle

TZ = "Asia/Shanghai"
TZ_OBJ = ZoneInfo(TZ)

# ---------------------------------------------------------------- 信号声明
# health_sleep 原生没有"入睡时刻"，而我们要按 bedtime 分钟数判晚安。
# 宿主在自己的 manifest 里补一个字段，比另造一个信号更省事，也不绕开校验。
# health_sleep 的 current_policy 是 "none"（只进时间线和日聚合），规则看不到它；
# health_vitals 是 latest，规则能求值，所以把夜间指标挂在这里。
# 🔴 bedtime 用"距 00:00 的分钟数"存，01:30 -> 90，规则才有数字可比。
VITALS_SIGNAL = replace(
    HEALTH_VITALS,
    fields=HEALTH_VITALS.fields
    + (
        FieldDefinition(
            key="sleep_minutes",
            value_type="number",
            unit="minutes",
            privacy_class="sensitive",
            valid_range=(0.0, 1440.0),
            wake_eligible=True,
            query_visibility="on_demand",
        ),
        FieldDefinition(
            key="bedtime_minutes",
            value_type="number",
            unit="minutes",
            privacy_class="sensitive",
            valid_range=(0.0, 1440.0),
            wake_eligible=True,
            query_visibility="on_demand",
            note="距当天 00:00 的分钟数；01:30 -> 90。由宿主从 HH:MM 换算。",
        ),
    ),
)

SIGNALS = {"health_vitals": VITALS_SIGNAL}

# ---------------------------------------------------------------- 规则
# 🔴 必须是 forever：threshold_crossing 要比"上一次的值"，local_day 每天换
# 一个新的状态键，第二天永远是"第一次观测"，规则一次都不会触发。
CHAT_BUDGET_DAY = Lifecycle(
    scope="forever", fire="every", rearm="cooldown", cooldown_seconds=43200.0
)

RULES: tuple[EventDefinition, ...] = (
    EventDefinition(
        definition_id="xavier.sleep_late", version=1, signal="health_vitals",
        condition_type="threshold_crossing", field_name="bedtime_minutes",
        operator="gt", value=120, event_type="sleep_late",
        wake_enabled=True, lifecycle=CHAT_BUDGET_DAY,
    ),
    EventDefinition(
        definition_id="xavier.sleep_short", version=1, signal="health_vitals",
        condition_type="threshold_crossing", field_name="sleep_minutes",
        operator="lt", value=360, event_type="sleep_short",
        wake_enabled=True, lifecycle=CHAT_BUDGET_DAY,
    ),
    EventDefinition(
        definition_id="xavier.spo2_low", version=1, signal="health_vitals",
        condition_type="threshold_crossing", field_name="oxygen_saturation_pct",
        operator="lt", value=94, event_type="spo2_low",
        wake_enabled=True, lifecycle=CHAT_BUDGET_DAY,
    ),
)


# ---------------------------------------------------------------- 存储
_COLLECTIONS = (
    "reports", "observations", "identities", "identity_records", "conflicts",
    "current", "aggregates", "aggregate_generations",
    "active_aggregate_generations", "calendar", "reminders", "sync_state",
    "rule_state", "outbox", "receipts", "retractions",
)


class SqliteStorage(InMemoryStorage):
    """语义照搬 kit 参考实现，事务边界把状态快照进 sqlite。"""

    def __init__(self, db_path: str | Path) -> None:
        super().__init__()
        self._db_path = str(db_path)
        Path(self._db_path).parent.mkdir(parents=True, exist_ok=True)
        conn = self._connect()
        try:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, payload BLOB NOT NULL)"
            )
            conn.commit()
        finally:
            conn.close()
        self._load()

    # -- 落盘 / 恢复 --
    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self._db_path)

    def _load(self) -> None:
        conn = self._connect()
        try:
            rows = dict(conn.execute("SELECT key, payload FROM state").fetchall())
        finally:
            conn.close()
        for name in _COLLECTIONS:
            blob = rows.get(name)
            if blob:
                setattr(self, name, pickle.loads(blob))

    def _persist(self) -> None:
        payload = {name: pickle.dumps(getattr(self, name)) for name in _COLLECTIONS}
        conn = self._connect()
        try:
            conn.executemany(
                "INSERT INTO state(key, payload) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET payload=excluded.payload",
                list(payload.items()),
            )
            conn.commit()
        finally:
            conn.close()

    @contextmanager
    def transaction(self) -> Iterator[None]:
        with super().transaction():
            yield
            # 事务正常退出才落盘；回滚路径由基类恢复快照，这里不写。
            self._persist()

    @contextmanager
    def mutation_transaction(self):
        owner = super().mutation_transaction()
        with owner as value:
            yield value


# ---------------------------------------------------------------- 上报映射
def hhmm_to_minutes(text: str | None) -> float | None:
    """'01:30' -> 90.0；解析不出来返回 None（不猜、不写 0）。"""
    if not text or not isinstance(text, str):
        return None
    parts = text.strip().split(":")
    if len(parts) != 2:
        return None
    try:
        hour, minute = int(parts[0]), int(parts[1])
    except ValueError:
        return None
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return float(hour * 60 + minute)


def _default_occurred_at(day: str) -> str | None:
    """没有采集时刻时，用当天的 08:00（Asia/Shanghai）——不发"现在"。

    发"现在"会让补传的旧记录变成"未来数据"，当前值和规则前值都推不动。
    """
    try:
        base = datetime.fromisoformat(day)
    except (TypeError, ValueError):
        return None
    return base.replace(hour=8, tzinfo=TZ_OBJ).isoformat()


def _iso(value: Any) -> str | None:
    if not value:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _observation(signal: str, occurred_at: Any, value: Mapping[str, Any],
                 source_event_id: str, schema_version: int = 1) -> dict[str, Any]:
    return {
        "signal": signal,
        "signal_schema_version": schema_version,
        "occurred_at": _iso(occurred_at) or datetime.now(timezone.utc).isoformat(),
        "timezone": TZ,
        "availability": "observed",
        "value": dict(value),
        "source_event_id": source_event_id,
    }


def to_percept_report(record: Mapping[str, Any], *, report_id: str,
                      occurred_at: Any | None = None) -> dict[str, Any]:
    """把 health_logic 的一条健康记录翻成 kit 的上报信封。

    bedtime 在这里完成单位换算："01:30" -> 90（分钟），否则规则里的
    ``bedtime_minutes gt 120`` 会拿字符串比较，要么报错要么静默失效。
    """
    day = str(record.get("date") or "")[:10]
    when = (occurred_at or record.get("updated_at") or record.get("created_at")
            or _default_occurred_at(day))
    dedupe = str(record.get("record_id") or day or report_id)
    observations: list[dict[str, Any]] = []

    vitals: dict[str, Any] = {}
    sleep_minutes = record.get("sleep_minutes")
    if isinstance(sleep_minutes, (int, float)):
        vitals["sleep_minutes"] = float(sleep_minutes)
    bedtime = hhmm_to_minutes(record.get("bedtime"))
    if bedtime is not None:
        vitals["bedtime_minutes"] = bedtime
    if isinstance(record.get("resting_hr"), (int, float)):
        vitals["resting_heart_rate"] = float(record["resting_hr"])
    if isinstance(record.get("spo2"), (int, float)):
        vitals["oxygen_saturation_pct"] = float(record["spo2"])
    if vitals:
        observations.append(
            _observation("health_vitals", when, vitals, f"{dedupe}:vitals")
        )

    return {
        "schema_version": 1,
        "report_id": report_id,
        "producer": "xavier_proactive",
        "producer_instance_id": "local",
        "reported_at": _iso(when),
        "observations": observations,
    }


# ---------------------------------------------------------------- WakePort
class XavierWakePort:
    """把事件交给 Xavier 的对话入口。

    幂等按 event_id；注入失败退兜底直发；**直发成功也返回 accepted**。
    """

    def __init__(self, *, inject: Callable[[Any], bool],
                 fallback_send: Callable[[Any], bool] | None = None,
                 logger: Any = None) -> None:
        self._inject = inject
        self._fallback = fallback_send
        self._logger = logger
        self._seen: set[str] = set()

    def wake(self, event: Any, attempt: Any) -> WakeReceipt:
        now = datetime.now(timezone.utc)

        def receipt(status: str, reason: str | None = None) -> WakeReceipt:
            return WakeReceipt(
                event_id=event.event_id, attempt_id=attempt.attempt_id,
                status=status, received_at=now, reason=reason,
            )

        if event.event_id in self._seen:
            return receipt("duplicate")

        try:
            if self._inject(event):
                self._seen.add(event.event_id)
                return receipt("accepted")
            raise RuntimeError("inject returned False")
        except Exception as exc:  # 注入失败，走兜底
            if self._logger:
                self._logger.warning("percept 注入失败，转兜底直发: %s", exc)

        if self._fallback is not None:
            try:
                if self._fallback(event):
                    # 🔴 直发成功必须 accepted：返回 enqueue_failed 会让 kit 重投，
                    # 一会儿又发一次兜底文案，额度被吃掉。
                    self._seen.add(event.event_id)
                    return receipt("accepted", "fallback_sent")
            except Exception as exc:
                if self._logger:
                    self._logger.error("percept 兜底直发也失败: %s", exc)
                return receipt("enqueue_failed", "fallback_error")

        return receipt("enqueue_failed", "no_delivery_path")


# ---------------------------------------------------------------- 组装
def build_kit(*, db_path: str | Path, wake: XavierWakePort | None = None,
              rules: Sequence[EventDefinition] = RULES) -> PerceptionKit:
    return PerceptionKit(
        storage=SqliteStorage(db_path),
        wake=wake,
        signals=SIGNALS,
        definitions=tuple(rules),
        timezone_fallback=TZ,
    )


def make_context(subject_id: str, received_at: datetime | None = None) -> IngestContext:
    return IngestContext(
        subject_id=subject_id,
        received_at=received_at or datetime.now(timezone.utc),
    )


__all__ = [
    "SIGNALS", "RULES", "SqliteStorage", "XavierWakePort",
    "build_kit", "make_context", "hhmm_to_minutes", "to_percept_report",
    "ReportEnvelope",
]
