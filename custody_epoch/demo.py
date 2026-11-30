# -*- coding: utf-8 -*-
"""可直接运行的内存演示：跑 S1 手算对照场景并打印当前保管、票余额、
历史引用与独立检查器结论。不做任何 IO 之外的副作用（仅 stdout 打印）。

运行::

    python -I demo.py
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from custody_epoch import CustodyEpochEngine  # noqa: E402
from checker import run_integrity_check  # noqa: E402
import fixtures  # noqa: E402


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

    engine = CustodyEpochEngine(fixtures.S1_FIXTURE)
    print("=" * 72)
    print("S1 手算对照：3 索引 / 3 组 /", len(fixtures.S1_EVENTS), "事件")
    print("=" * 72)
    for i, (event, verdict) in enumerate(zip(fixtures.S1_EVENTS,
                                             engine.apply_all(fixtures.S1_EVENTS)), start=1):
        print(f"#{i:02d} {event['event_type']:<8} {verdict.code:<32} {verdict.message}")

    print("\n--- 当前保管（snapshot）---")
    snap = engine.snapshot()
    for index_id, idx in snap["indices"].items():
        print(f"{index_id}: 责任组={idx['custodian']} 版本=v{idx['version']} "
              f"目录默认保留级={idx['default_retention']}")
    for item_id, item in snap["items"].items():
        traces = ",".join(item["read_only_traces"]) or "-"
        print(f"  {item_id}: {item['retention']:<6} 保管={item['custodian']} "
              f"只读留痕={traces}")

    print("\n--- 每张交接票的余额 ---")
    for b in engine.balances():
        print(f"{b['ticket_id']}: {b['state']:<8} 计划={b['planned']} 已收={b['received']} "
              f"待收={b['pending']} 回退={b['rolled_back']} 余额={b['balance']} "
              f"绑定版本=v{b['dir_version']} 披露>={b['min_disclosure']}")

    print("\n--- 可审计历史引用（I2B：跨代次重新交割的高保留子项）---")
    history = engine.item_history("I2B")
    print(f"当前保管={history['custodian']} 只读留痕={history['read_only_traces']}")
    for e in history["entries"]:
        print(f"  {e['note']} [票 {e['ticket_id']}, 裁决 {e['code']}]")
    print("留痕解释：" + history["trace_explanation"])

    print("\n--- 独立检查器 ---")
    report = run_integrity_check(engine, fixtures.S1_FIXTURE)
    print("结论：", "通过（无重复认领 / 保留级不降 / 取消作用边界均满足）"
          if report.ok else f"发现违规: {report.violations}")
    return 0 if report.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
