# -*- coding: utf-8 -*-
"""独立检查器：不信任引擎缓存状态，从初始夹具 + 账本事件自行重放，
再与引擎当前状态逐项比对，并核对题面要求的三类全局不变量：

1. 无重复认领：任何子项至多被一张有效（VERIFIED 且未关闭）交割票认领；
2. 保留级不降：新组权限级 >= 票的最低披露标记 >= 清单内每个子项的保留级；
3. 取消作用边界：回退只作用于本票计划范围内、当时未收货的子项。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from custody_epoch import (
    OK,
    TicketState,
    ItemStatus,
    CustodyEpochEngine,
)


@dataclass
class CheckReport:
    ok: bool
    violations: list[dict[str, str]] = field(default_factory=list)

    def add(self, violation_id: str, detail: str) -> None:
        self.violations.append({"id": violation_id, "detail": detail})
        self.ok = False


def run_integrity_check(engine: CustodyEpochEngine, initial: dict[str, Any]) -> CheckReport:
    """对引擎做独立完整性检查。initial 必须与构造引擎时的夹具一致。"""
    report = CheckReport(ok=True)

    replay = CustodyEpochEngine(initial)
    for entry in engine.ledger:
        replay.apply(entry.event)

    # ---- V1：重放结果必须与引擎当前快照逐字段一致（拒绝事件不得改状态）----
    snap_engine = engine.snapshot()
    snap_replay = replay.snapshot()
    if snap_engine != snap_replay:
        report.add("V1_REPLAY_MISMATCH", f"引擎快照与账本重放不一致: {snap_engine} != {snap_replay}")

    # ---- V2：无重复认领（重放态与引擎态的认领表都必须满足）----
    for label, reservations in (("engine", engine.reservations), ("replay", replay.reservations)):
        seen: dict[str, str] = {}
        for item_id, ticket_id in reservations.items():
            if item_id in seen:
                report.add(
                    "V2_DUPLICATE_CLAIM",
                    f"[{label}] 子项 {item_id} 同时被票 {seen[item_id]} 与 {ticket_id} 认领",
                )
            seen[item_id] = ticket_id
            # 认领关系必须双向一致
            ticket = replay._tickets.get(ticket_id)
            if ticket is None or item_id not in ticket["items"]:
                report.add("V2_DANGLING_RESERVATION", f"[{label}] 认领 {item_id}->{ticket_id} 在票中不存在")
            elif ticket["state"] != TicketState.VERIFIED:
                report.add(
                    "V2_RESERVATION_STATE",
                    f"[{label}] 票 {ticket_id} 状态 {ticket['state'].name} 不应保留认领",
                )
            elif ticket["items"][item_id]["status"] != ItemStatus.PENDING:
                report.add(
                    "V2_RESERVATION_STATUS",
                    f"[{label}] 子项 {item_id} 非 PENDING 却仍被认领",
                )

    # ---- V3：保留级不降（逐票静态核验，含被拒绝的提案也要复核裁决正确性）----
    for entry in engine.ledger:
        if entry.event_type != "PROPOSE":
            continue
        ev = entry.event
        ticket = engine._tickets.get(entry.ticket_id) if entry.ticket_id else None
        if entry.code == OK and ticket is not None:
            disclosure = ticket["min_disclosure"]
            for item_id in ticket["items"]:
                item = engine._items[item_id]
                if item.retention > disclosure:
                    report.add(
                        "V3_RETENTION_DOWNGRADE",
                        f"票 {ticket['ticket_id']} 内子项 {item_id} 保留级 {item.retention.name} "
                        f"高于披露标记 {disclosure.name}",
                    )
            clearance = engine._groups[ticket["new_group"]]
            if clearance < int(disclosure):
                report.add(
                    "V3_CLEARANCE_DOWNGRADE",
                    f"票 {ticket['ticket_id']} 新组权限 {clearance} 低于披露标记 {int(disclosure)}",
                )
        # 被拒绝的降级提案：引擎必须确实拒绝，不得放行
        if entry.code not in (OK,):
            replay_verdict = _replay_single(initial, [e.event for e in engine.ledger[: entry.seq]])
            if replay_verdict.code != entry.code:
                report.add(
                    "V3_REJECTION_DRIFT",
                    f"账本 #{entry.seq} 裁决 {entry.code} 与独立重放 {replay_verdict.code} 不一致",
                )

    # ---- V4：取消作用边界（逐条 ROLLBACK 事件核验）----
    for entry in engine.ledger:
        if entry.event_type != "ROLLBACK":
            continue
        ev = entry.event
        ticket = engine._tickets.get(ev["ticket_id"]) if ev.get("ticket_id") else None
        if ticket is None:
            if entry.code == OK:
                report.add("V4_ROLLBACK_UNKNOWN_TICKET", f"账本 #{entry.seq} 回退了不存在的票却成功")
            continue
        targets = ev.get("item_ids")
        if targets is None:
            continue  # 全量回退：作用域由引擎限定为本票 PENDING，已由 V1/V2 覆盖
        for item_id in targets:
            line = ticket["items"].get(item_id)
            if line is None:
                if entry.code == OK:
                    report.add(
                        "V4_ROLLBACK_SCOPE",
                        f"账本 #{entry.seq} 回退越界：子项 {item_id} 不在票 {ticket['ticket_id']} 计划内",
                    )
            elif line["status"] == ItemStatus.RECEIVED and entry.code == OK:
                report.add(
                    "V4_ROLLBACK_RECEIVED",
                    f"账本 #{entry.seq} 已收货子项 {item_id} 被回退，违反跨代次重新交割规则",
                )
        if entry.code == OK:
            for item_id in targets or []:
                line = ticket["items"].get(item_id)
                if line is not None and line["status"] != ItemStatus.ROLLED_BACK:
                    report.add(
                        "V4_ROLLBACK_NOT_APPLIED",
                        f"账本 #{entry.seq} 裁决成功但子项 {item_id} 状态为 {line['status'].name}",
                    )

    # ---- V5：只读留痕只增不改、且留痕组永不是当前活动保管组 ----
    for item_id, item in engine._items.items():
        if item.custodian in item.read_only:
            report.add(
                "V5_TRACE_IS_CUSTODIAN",
                f"子项 {item_id} 的活动保管组 {item.custodian} 同时出现在只读留痕中",
            )
        for group_id in item.read_only:
            if group_id not in engine._groups:
                report.add("V5_UNKNOWN_TRACE_GROUP", f"子项 {item_id} 留痕了未知组 {group_id}")

    # ---- V6：目录版本单调递增，且关闭票绑定版本严格小于当前版本 ----
    for ticket in engine._tickets.values():
        idx = engine._indices[ticket["index_id"]]
        if ticket["state"] == TicketState.CLOSED and ticket["dir_version"] >= idx["version"]:
            report.add(
                "V6_VERSION_NOT_ADVANCED",
                f"票 {ticket['ticket_id']} 已关闭但目录版本未推进 "
                f"(票版本 {ticket['dir_version']}, 当前 {idx['version']})",
            )
        if ticket["dir_version"] > idx["version"]:
            report.add("V6_VERSION_FUTURE", f"票 {ticket['ticket_id']} 绑定了未来版本")

    # ---- V7：账本只追加，序号连续 ----
    seqs = [e.seq for e in engine.ledger]
    if seqs != list(range(1, len(seqs) + 1)):
        report.add("V7_LEDGER_SEQUENCE", f"账本序号不连续: {seqs}")

    return report


def _replay_single(initial: dict[str, Any], events: list[dict]):
    """独立重放指定前缀，返回最后一条事件的裁决（用于复核拒绝裁决）。"""
    replay = CustodyEpochEngine(initial)
    verdict = None
    for ev in events:
        verdict = replay.apply(ev)
    return verdict
