"""本地链路自测：ingest -> dispatch -> WakePort（不依赖 AstrBot）。"""
from __future__ import annotations

import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from percept_adapter import (  # noqa: E402
    ReportEnvelope, XavierWakePort, build_kit, hhmm_to_minutes, make_context,
    to_percept_report,
)

assert hhmm_to_minutes("01:30") == 90.0
assert hhmm_to_minutes("00:00") == 0.0
assert hhmm_to_minutes("bad") is None

calls: list = []


def inject(event) -> bool:
    calls.append(("inject", event.type))
    return True


def fallback(event) -> bool:
    calls.append(("fallback", event.type))
    return True


with tempfile.TemporaryDirectory() as tmp:
    db = Path(tmp) / "percept.sqlite3"
    wake = XavierWakePort(inject=inject, fallback_send=fallback)
    kit = build_kit(db_path=db, wake=wake)

    base = datetime(2026, 12, 10, 8, 0, tzinfo=timezone.utc)
    day1 = {
        "record_id": "r-1", "date": "2026-12-10",
        "sleep_minutes": 420, "bedtime": "01:00",
        "resting_hr": 66, "spo2": 97,
    }
    day2 = {
        "record_id": "r-2", "date": "2026-12-11",
        "sleep_minutes": 300, "bedtime": "02:30",
        "resting_hr": 68, "spo2": 92,
    }
    kit.ingest(ReportEnvelope.parse(to_percept_report(day1, report_id="rep-0")),
               context=make_context("local", base))
    payload = to_percept_report(day2, report_id="rep-1")
    ctx = make_context("local", base.replace(day=11))
    outcome = kit.ingest(ReportEnvelope.parse(payload), context=ctx)
    print("ingest:", getattr(outcome, "status", outcome), "events:", len(outcome.events))

    dispatched = kit.dispatch_pending(worker_id="w1", now=ctx.received_at)
    print("dispatch:", dispatched)
    print("wake calls:", calls)

    # 断点续跑：新实例读同一个 db，事件不应重复产生
    kit2 = build_kit(db_path=db, wake=wake)
    again = kit2.ingest(ReportEnvelope.parse(payload), context=ctx)
    print("replay:", getattr(again, "status", again), "events:", len(again.events))
    print("observations persisted:", len(kit2.storage.observations))

    # 重投不复活：重新打开 db 再 drain 一次，不该再投任何事件
    kit3 = build_kit(db_path=db, wake=XavierWakePort(inject=inject,
                                                     fallback_send=fallback))
    redrain = kit3.dispatch_pending(worker_id="w2", now=ctx.received_at)
    print("redrain delivered:", redrain.delivered, redrain.retrying)
    assert not redrain.delivered and not redrain.retrying, redrain

# 兜底成功必须 accepted（否则 kit 重投 → 兜底文案发两次，额度被吃）
with tempfile.TemporaryDirectory() as tmp2:
    fb_calls: list = []

    def boom(_event) -> bool:
        raise RuntimeError("注入通道挂了")

    def fb_ok(event) -> bool:
        fb_calls.append(event.type)
        return True

    wake2 = XavierWakePort(inject=boom, fallback_send=fb_ok)
    kit4 = build_kit(db_path=Path(tmp2) / "p.db", wake=wake2)
    base = datetime(2026, 12, 10, 8, 0, tzinfo=timezone.utc)
    kit4.ingest(ReportEnvelope.parse(to_percept_report(
        {"record_id": "f-1", "date": "2026-12-10", "sleep_minutes": 420,
         "bedtime": "01:00", "spo2": 97}, report_id="f0")),
        context=make_context("local", base))
    ctx2 = make_context("local", base.replace(day=11))
    kit4.ingest(ReportEnvelope.parse(to_percept_report(
        {"record_id": "f-2", "date": "2026-12-11", "sleep_minutes": 300,
         "bedtime": "02:30", "spo2": 92}, report_id="f1")), context=ctx2)
    out = kit4.dispatch_pending(worker_id="w3", now=ctx2.received_at)
    out2 = kit4.dispatch_pending(worker_id="w4", now=ctx2.received_at)
    print("fallback delivered:", out.delivered, "retrying:", out.retrying,
          "second round:", out2.delivered + out2.retrying, "fb sends:", len(fb_calls))
    assert not out.retrying and not out2.delivered and not out2.retrying, (out, out2)
    assert len(fb_calls) == len(out.delivered), (fb_calls, out)

print("OK")
