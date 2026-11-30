# -*- coding: utf-8 -*-
"""custody_epoch —— 档案索引保管组交割 / 回退裁决引擎（纯标准库、纯内存）。

领域术语
--------
* 索引（index）：一个目录，由某个保管组托管；目录带有版本（代次 epoch，
  初始为 1）。目录版本在交割票关闭（全部收货 / 回退关闭）后递增。
* 子项（item）：目录内的分项，每个子项有保留级（LOW / NORMAL / HIGH）。
* 交割票（ticket）：一次目录交割的提案，绑定提案当时的目录版本，携带
  目录版本、项目清单和最低披露标记（min_disclosure）。
* 留痕（read_only_trace）：高保留子项被重新交割（跨代次）后，旧保管组
  对该子项保留只读留痕；活动保管权移交给新组，留痕不授予任何写入权。

裁决原则见同目录 RULES.md。所有数据为测试构造的合成内存对象，引擎不做
任何 IO、网络、子进程或后台处理。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import IntEnum
from typing import Any, Optional


# --------------------------------------------------------------------------
# 枚举与裁决码
# --------------------------------------------------------------------------
class Retention(IntEnum):
    """保留 / 披露级，数值越大保护越强（保留级不降）。"""

    LOW = 1
    NORMAL = 2
    HIGH = 3


class TicketState(IntEnum):
    DRAFT = 1        # 已提案，旧组尚未验签
    VERIFIED = 2     # 旧组验签通过，等待新组收货
    CLOSED = 3       # 完成（全部收货）或经回退关闭，目录进入下一代
    REJECTED = 4     # 提案被拒绝（保留级不足 / 切出未授权等），不产生交割


class ItemStatus(IntEnum):
    PENDING = 1      # 交割票内：计划范围内、尚未收货
    RECEIVED = 2     # 已被新组签收
    ROLLED_BACK = 3  # 紧急回退：移出计划，未发生保管权转移


# 裁决码（Adjudication.code 与 LedgerEntry.code 使用同一组常量）
OK = "OK"
ERR_LIMIT = "LIMIT_VIOLATION"              # 超出 6 索引 / 4 组 / 20 事件上限
ERR_UNKNOWN_INDEX = "UNKNOWN_INDEX"
ERR_UNKNOWN_GROUP = "UNKNOWN_GROUP"
ERR_UNKNOWN_TICKET = "UNKNOWN_TICKET"
ERR_UNKNOWN_ITEM = "UNKNOWN_ITEM"
ERR_GROUP_CLEARANCE = "GROUP_CLEARANCE_DENIED"      # 新组权限级低于披露标记
ERR_ITEM_RETENTION = "ITEM_RETENTION_ABOVE_DISCLOSURE"  # 子项保留级高于披露标记
ERR_NOT_CUSTODIAN = "NOT_CURRENT_CUSTODIAN"         # 提案组并非当前托管组
ERR_OPEN_TICKET = "OPEN_TICKET_EXISTS"              # 同目录已有未关闭的票
ERR_STALE = "STALE_DIRECTORY_VERSION"               # 拿旧目录版本操作
ERR_NO_APPROVAL = "HIGH_CARVEOUT_WITHOUT_APPROVAL"  # 高保留子项被切出但无双主管批准
ERR_BAD_STATE = "BAD_TICKET_STATE"                  # 票状态不允许该动作
ERR_DUP_CLAIM = "DUPLICATE_ITEM_CLAIM"              # 子项已在另一张有效票中
ERR_NOT_PENDING = "ITEM_NOT_PENDING"                # 子项不在待收货清单内
ERR_EMPTY_ITEMS = "EMPTY_ITEM_LIST"                 # 清单为空（验收用例之一）
ERR_BAD_SIGNERS = "BAD_SIGNERS"                     # 两级主管签批集合不合法


@dataclass(frozen=True)
class Adjudication:
    """单次事件的裁决结果。ok=True 时状态已按事件语义更新。"""

    code: str
    message: str
    ticket_id: Optional[str] = None

    @property
    def ok(self) -> bool:
        return self.code == OK


@dataclass
class LedgerEntry:
    """只追加账本中的一条记录（含被拒绝的事件，拒绝事件不改状态）。"""

    seq: int
    event_type: str
    code: str
    message: str
    event: dict[str, Any]
    ticket_id: Optional[str] = None
    item_id: Optional[str] = None


@dataclass
class _Item:
    """子项的运行时状态。"""

    item_id: str
    index_id: str
    retention: Retention
    custodian: str
    # 只读留痕组集合：跨代次重新交割后，历任旧组在此留痕（无写入权）
    read_only: set[str] = field(default_factory=set)


# --------------------------------------------------------------------------
# 引擎
# --------------------------------------------------------------------------
class CustodyEpochEngine:
    """对事件序列做同步状态更新的裁决引擎。

    典型用法::

        engine = CustodyEpochEngine(initial)
        for event in events:
            verdict = engine.apply(event)   # 每条事件都入账本
        snapshot = engine.snapshot()        # 当前保管
        history = engine.item_history(...)  # 可审计历史引用
        balances = engine.balances()        # 每张交接票的余额
    """

    MAX_INDICES = 6
    MAX_GROUPS = 4
    MAX_EVENTS = 20

    def __init__(self, initial: dict[str, Any]):
        self._groups: dict[str, int] = {}          # group_id -> 权限保留级
        self._indices: dict[str, dict[str, Any]] = {}
        self._items: dict[str, _Item] = {}
        self._tickets: dict[str, dict[str, Any]] = {}
        self._ticket_seq = 0
        self._reservations: dict[str, str] = {}    # item_id -> ticket_id
        self._ledger: list[LedgerEntry] = []
        self._build_initial(initial)

    # ------------------------------------------------------------------
    # 初始化
    # ------------------------------------------------------------------
    def _build_initial(self, initial: dict[str, Any]) -> None:
        groups = initial.get("groups", [])
        indices = initial.get("indices", [])
        if len(indices) > self.MAX_INDICES:
            raise ValueError(f"{ERR_LIMIT}: 索引数 {len(indices)} > {self.MAX_INDICES}")
        if len(groups) > self.MAX_GROUPS:
            raise ValueError(f"{ERR_LIMIT}: 保管组数 {len(groups)} > {self.MAX_GROUPS}")

        for g in groups:
            self._groups[g["group_id"]] = int(g["clearance"])
        for idx in indices:
            self._indices[idx["index_id"]] = {
                "custodian": idx["custodian"],
                "version": int(idx.get("version", 1)),
                "default_retention": Retention(idx["default_retention"]),
            }
        for idx in indices:
            for raw in idx.get("items", []):
                item_id = raw["item_id"]
                if item_id in self._items:
                    raise ValueError(f"子项 id 重复: {item_id}")
                self._items[item_id] = _Item(
                    item_id=item_id,
                    index_id=idx["index_id"],
                    retention=Retention(raw["retention"]),
                    custodian=idx["custodian"],
                )

    # ------------------------------------------------------------------
    # 对外事件入口
    # ------------------------------------------------------------------
    def apply(self, event: dict[str, Any]) -> Adjudication:
        """处理一条事件；接受或拒绝都会追加账本记录，超出事件上限的整体拒收。"""
        if len(self._ledger) >= self.MAX_EVENTS:
            # 达到上限：不再入账、不改状态，直接返回上限裁决
            return Adjudication(ERR_LIMIT, f"事件数已达上限 {self.MAX_EVENTS}，事件被整体拒收")

        etype = event.get("event_type")
        dispatch = {
            "PROPOSE": self._apply_propose,
            "VERIFY": self._apply_verify,
            "RECEIVE": self._apply_receive,
            "ROLLBACK": self._apply_rollback,
        }
        handler = dispatch.get(etype)
        if handler is None:
            verdict = Adjudication("UNKNOWN_EVENT", f"未知事件类型: {etype!r}")
        else:
            verdict = handler(event)
        self._append(verdict, event)
        return verdict

    def apply_all(self, events: list[dict[str, Any]]) -> list[Adjudication]:
        return [self.apply(e) for e in events]

    # ------------------------------------------------------------------
    # PROPOSE：新组发起目录交割提案（交接包：版本 + 清单 + 最低披露标记）
    # ------------------------------------------------------------------
    def _apply_propose(self, event: dict[str, Any]) -> Adjudication:
        index_id = event["index_id"]
        old_group = event.get("old_group")
        new_group = event["new_group"]
        item_ids = list(event.get("item_ids", []))
        min_disclosure = Retention(event["min_disclosure"])
        dual_approval = bool(event.get("dual_approval", False))

        if index_id not in self._indices:
            return self._fail(ERR_UNKNOWN_INDEX, f"未知索引 {index_id}")
        idx = self._indices[index_id]
        if old_group is not None and old_group not in self._groups:
            return self._fail(ERR_UNKNOWN_GROUP, f"未知旧组 {old_group}")
        if new_group not in self._groups:
            return self._fail(ERR_UNKNOWN_GROUP, f"未知新组 {new_group}")
        if idx["custodian"] != old_group:
            return self._fail(
                ERR_NOT_CUSTODIAN,
                f"{old_group} 不是索引 {index_id} 的当前托管组（当前为 {idx['custodian']}）",
            )
        # 同一目录同时只允许一张未关闭的票
        for t in self._tickets.values():
            if t["index_id"] == index_id and t["state"] in (
                TicketState.DRAFT,
                TicketState.VERIFIED,
            ):
                return self._fail(ERR_OPEN_TICKET, f"索引 {index_id} 已有未关闭交割票 {t['ticket_id']}")
        # 票绑定提案当时的目录版本；携带版本时必须与当前版本一致
        pkg_version = int(event.get("dir_version", idx["version"]))
        if pkg_version != idx["version"]:
            return self._fail(
                ERR_STALE,
                f"交接包版本 {pkg_version} 与目录当前版本 {idx['version']} 不一致",
            )

        # 空清单：允许建票（作为验收边界），但必须显式标记 allow_empty
        if not item_ids:
            if not event.get("allow_empty", False):
                return self._fail(ERR_EMPTY_ITEMS, "项目清单为空；如确为空清单交割需显式 allow_empty")

        seen: set[str] = set()
        for item_id in item_ids:
            if item_id in seen:
                return self._fail(ERR_DUP_CLAIM, f"清单内子项重复: {item_id}")
            seen.add(item_id)
            item = self._items.get(item_id)
            if item is None or item.index_id != index_id:
                return self._fail(ERR_UNKNOWN_ITEM, f"子项 {item_id} 不属于索引 {index_id}")
            # 保留级不降（一）：清单内子项的保留级不得高于最低披露标记
            if item.retention > min_disclosure:
                return self._fail(
                    ERR_ITEM_RETENTION,
                    f"子项 {item_id} 保留级 {item.retention.name} 高于披露标记 {min_disclosure.name}",
                )
            # 无重复认领：子项不能已在另一张有效票的计划范围内
            if item_id in self._reservations:
                return self._fail(ERR_DUP_CLAIM, f"子项 {item_id} 已被交割票 {self._reservations[item_id]} 认领")

        # 高保留子项可由两级主管明确切出：旧组当前托管的 HIGH 子项若未列入清单，
        # 必须具备双主管批准；部分接收不得把低保护默认继承给未列出的子项。
        carved_high = [
            i.item_id
            for i in self._items.values()
            if i.index_id == index_id
            and i.custodian == old_group
            and i.retention == Retention.HIGH
            and i.item_id not in seen
        ]
        if carved_high and not dual_approval:
            return self._fail(
                ERR_NO_APPROVAL,
                f"高保留子项 {carved_high} 被切出但缺少两级主管明确批准",
            )
        if dual_approval:
            signers = event.get("approvers")
            if not self._valid_signers(signers):
                return self._fail(ERR_BAD_SIGNERS, "两级主管批准必须恰好包含两个不同的主管 id")

        # 保留级不降（二）：新组权限级必须达到最低披露标记
        if self._groups[new_group] < int(min_disclosure):
            return self._fail(
                ERR_GROUP_CLEARANCE,
                f"新组 {new_group} 权限级 {self._groups[new_group]} 低于披露标记 {int(min_disclosure)}",
            )

        self._ticket_seq += 1
        ticket_id = event.get("ticket_id") or f"T{self._ticket_seq:03d}"
        if ticket_id in self._tickets:
            return self._fail(ERR_DUP_CLAIM, f"交割票 id 重复: {ticket_id}")
        ticket = {
            "ticket_id": ticket_id,
            "index_id": index_id,
            "old_group": old_group,
            "new_group": new_group,
            "dir_version": pkg_version,
            "min_disclosure": min_disclosure,
            "dual_approval": dual_approval,
            "state": TicketState.DRAFT,
            # item_id -> {"status": ItemStatus}
            "items": {iid: {"status": ItemStatus.PENDING} for iid in item_ids},
        }
        self._tickets[ticket_id] = ticket
        return Adjudication(OK, f"交割票 {ticket_id} 已提案（DRAFT），绑定目录版本 {pkg_version}", ticket_id)

    # ------------------------------------------------------------------
    # VERIFY：旧组验签。验签通过前不存在“计划范围”，故回退必须在验签之后
    # ------------------------------------------------------------------
    def _apply_verify(self, event: dict[str, Any]) -> Adjudication:
        ticket = self._tickets.get(event["ticket_id"])
        if ticket is None:
            return self._fail(ERR_UNKNOWN_TICKET, f"未知交割票 {event['ticket_id']}")
        stale = self._stale_version(event, ticket)
        if stale is not None:
            return stale
        if ticket["state"] != TicketState.DRAFT:
            return self._fail(ERR_BAD_STATE, f"交割票 {ticket['ticket_id']} 状态为 {ticket['state'].name}，不可验签")
        if event.get("group") != ticket["old_group"]:
            return self._fail(ERR_NOT_CUSTODIAN, "只有旧托管组可以验签")

        # 验签时刻重新核验：无重复认领、托管关系未变
        for item_id in ticket["items"]:
            if item_id in self._reservations:
                return self._fail(ERR_DUP_CLAIM, f"子项 {item_id} 已被交割票 {self._reservations[item_id]} 认领")
            item = self._items[item_id]
            if item.custodian != ticket["old_group"]:
                return self._fail(ERR_NOT_CUSTODIAN, f"子项 {item_id} 已不在旧组托管下")

        ticket["state"] = TicketState.VERIFIED
        for item_id in ticket["items"]:
            self._reservations[item_id] = ticket["ticket_id"]

        # 空清单票：验签即关闭（无货可收），目录进入下一代
        if not ticket["items"]:
            self._close_ticket(ticket, "空清单交割票验签即关闭")
        return Adjudication(OK, f"交割票 {ticket['ticket_id']} 验签通过（VERIFIED）", ticket["ticket_id"])

    # ------------------------------------------------------------------
    # RECEIVE：新组收货。可部分签收；重复认领与旧版本接收均被拒绝
    # ------------------------------------------------------------------
    def _apply_receive(self, event: dict[str, Any]) -> Adjudication:
        ticket = self._tickets.get(event["ticket_id"])
        if ticket is None:
            return self._fail(ERR_UNKNOWN_TICKET, f"未知交割票 {event['ticket_id']}")
        # 版本检查先于票状态检查：拿旧版本接收一律按 STALE 裁决
        stale = self._stale_version(event, ticket)
        if stale is not None:
            return stale
        if ticket["state"] != TicketState.VERIFIED:
            return self._fail(
                ERR_BAD_STATE,
                f"交割票 {ticket['ticket_id']} 状态为 {ticket['state'].name}，不可收货",
            )
        if event.get("group") != ticket["new_group"]:
            return self._fail(ERR_GROUP_CLEARANCE, "只有新托管组可以签收")

        item_id = event["item_id"]
        entry = ticket["items"].get(item_id)
        if entry is None:
            # 已收货高保留子项只允许跨代次重新交割：同票计划外认领一律拒绝
            return self._fail(ERR_NOT_PENDING, f"子项 {item_id} 不在本票待收货清单内")
        if entry["status"] == ItemStatus.RECEIVED:
            return self._fail(ERR_DUP_CLAIM, f"子项 {item_id} 已签收，禁止重复认领")
        if entry["status"] != ItemStatus.PENDING:
            return self._fail(ERR_NOT_PENDING, f"子项 {item_id} 状态为 {entry['status'].name}，不可签收")

        item = self._items[item_id]
        # 收货即跨代次：高保留子项的旧组转为只读留痕，新组取得活动保管权；
        # 低 / 中保留子项不建立留痕（留痕规则仅针对高保留子项）。
        if item.retention == Retention.HIGH and item.custodian != ticket["new_group"]:
            item.read_only.add(ticket["old_group"])
        # 活动保管组不得同时出现在只读留痕中（子项跨代次回到某历史组时摘除其留痕）
        item.read_only.discard(ticket["new_group"])
        item.custodian = ticket["new_group"]
        entry["status"] = ItemStatus.RECEIVED
        self._reservations.pop(item_id, None)

        if all(e["status"] == ItemStatus.RECEIVED for e in ticket["items"].values()):
            self._close_ticket(ticket, "全部子项签收完成")
        return Adjudication(OK, f"子项 {item_id} 已由 {ticket['new_group']} 签收", ticket["ticket_id"])

    # ------------------------------------------------------------------
    # ROLLBACK：紧急回退。只撤计划范围内未收货的子项；已收货子项不动
    # ------------------------------------------------------------------
    def _apply_rollback(self, event: dict[str, Any]) -> Adjudication:
        ticket = self._tickets.get(event["ticket_id"])
        if ticket is None:
            return self._fail(ERR_UNKNOWN_TICKET, f"未知交割票 {event['ticket_id']}")
        stale = self._stale_version(event, ticket)
        if stale is not None:
            return stale
        if ticket["state"] == TicketState.DRAFT:
            return self._fail(ERR_BAD_STATE, "旧组验签前不存在计划范围，不可回退")
        if ticket["state"] != TicketState.VERIFIED:
            return self._fail(ERR_BAD_STATE, f"交割票 {ticket['ticket_id']} 已关闭，不可回退")
        if event.get("group") != ticket["old_group"]:
            return self._fail(ERR_NOT_CUSTODIAN, "紧急回退只能由旧托管组发起")

        targets = event.get("item_ids")
        if targets is None:
            # 省略 item_ids：撤本票全部未收货子项
            targets = [
                iid
                for iid, e in ticket["items"].items()
                if e["status"] == ItemStatus.PENDING
            ]
        if not targets:
            return self._fail(ERR_NOT_PENDING, "回退目标为空：没有计划范围内未收货的子项")

        affected: list[str] = []
        for item_id in targets:
            entry = ticket["items"].get(item_id)
            if entry is None:
                # 取消作用边界：计划外子项（含已收货子项）不在回退作用域内
                return self._fail(ERR_NOT_PENDING, f"子项 {item_id} 不在本票计划范围内，回退不得越界")
            if entry["status"] != ItemStatus.PENDING:
                # 已收货的高保留子项只允许跨代次重新交割，不能回退
                return self._fail(
                    ERR_BAD_STATE,
                    f"子项 {item_id} 已收货（{entry['status'].name}），只能跨代次重新交割，不得回退",
                )
            entry["status"] = ItemStatus.ROLLED_BACK
            self._reservations.pop(item_id, None)
            affected.append(item_id)

        # 票内不再有待收货子项则关闭（已收货子项保持收货结果），目录进入下一代
        if not any(e["status"] == ItemStatus.PENDING for e in ticket["items"].values()):
            self._close_ticket(ticket, f"紧急回退 {len(affected)} 个子项后关闭")
        return Adjudication(OK, f"已回退未收货子项 {affected}", ticket["ticket_id"])

    # ------------------------------------------------------------------
    # 内部工具
    # ------------------------------------------------------------------
    def _close_ticket(self, ticket: dict[str, Any], note: str) -> None:
        ticket["state"] = TicketState.CLOSED
        ticket["close_note"] = note
        for item_id in list(ticket["items"]):
            self._reservations.pop(item_id, None)
        # 目录责任组：仅当目录下全部子项都已转入新组时才整体移交；
        # 部分签收 / 回退关闭时目录仍由旧组负责（未列出子项不被默认带走）。
        idx = self._indices[ticket["index_id"]]
        index_items = [i for i in self._items.values() if i.index_id == ticket["index_id"]]
        if index_items and all(i.custodian == ticket["new_group"] for i in index_items):
            idx["custodian"] = ticket["new_group"]
        # 目录版本（代次）递增：后续拿旧版本的任何操作都判 STALE
        idx["version"] += 1

    @staticmethod
    def _valid_signers(signers: Any) -> bool:
        return (
            isinstance(signers, (list, tuple, set))
            and len(set(signers)) == 2
            and all(isinstance(s, str) and s for s in signers)
        )

    def _stale_version(self, event: dict[str, Any], ticket: dict[str, Any]) -> Optional[Adjudication]:
        """旧版本裁决：事件携带的目录版本必须等于目录当前版本。

        票关闭后目录版本已递增，因此任何拿旧版本（含票绑定的历史版本）
        发起的收货 / 回退 / 验签都在此被拦截，且版本检查先于票状态检查。
        """
        if "dir_version" not in event:
            return None
        current = self._indices[ticket["index_id"]]["version"]
        if int(event["dir_version"]) != current:
            return Adjudication(
                ERR_STALE,
                f"事件携带版本 {event['dir_version']} 与目录当前版本 {current} 不一致"
                f"（票 {ticket['ticket_id']} 绑定版本 {ticket['dir_version']}）",
                ticket["ticket_id"],
            )
        return None

    @staticmethod
    def _fail(code: str, message: str, ticket_id: Optional[str] = None) -> Adjudication:
        return Adjudication(code, message, ticket_id)

    def _append(self, verdict: Adjudication, event: dict[str, Any]) -> None:
        self._ledger.append(
            LedgerEntry(
                seq=len(self._ledger) + 1,
                event_type=str(event.get("event_type")),
                code=verdict.code,
                message=verdict.message,
                # 拷贝载荷，保证引擎持有事件时不受调用方后续修改影响
                event=dict(event),
                ticket_id=verdict.ticket_id or event.get("ticket_id"),
                item_id=event.get("item_id"),
            )
        )

    # ------------------------------------------------------------------
    # 查询面：当前保管 / 历史引用 / 票余额
    # ------------------------------------------------------------------
    def snapshot(self) -> dict[str, Any]:
        """当前保管状态：索引代次与每个子项的活动保管组、只读留痕。"""
        out: dict[str, Any] = {"indices": {}, "items": {}}
        for index_id, idx in self._indices.items():
            out["indices"][index_id] = {
                "custodian": idx["custodian"],
                "version": idx["version"],
                "default_retention": idx["default_retention"].name,
            }
        for item_id, item in self._items.items():
            out["items"][item_id] = {
                "index_id": item.index_id,
                "retention": item.retention.name,
                "custodian": item.custodian,
                "read_only_traces": sorted(item.read_only),
            }
        return out

    def item_history(self, item_id: str) -> dict[str, Any]:
        """可审计的历史引用：返回账本序号引用，并解释旧组的只读留痕。"""
        item = self._items.get(item_id)
        if item is None:
            return {"item_id": item_id, "found": False, "entries": [], "read_only_traces": []}
        entries = [
            {
                "seq": e.seq,
                "event_type": e.event_type,
                "code": e.code,
                "ticket_id": e.ticket_id,
                "note": self._history_note(e, item),
            }
            for e in self._ledger
            if e.item_id == item_id
            or (e.ticket_id and item_id in self._tickets.get(e.ticket_id, {}).get("items", {}))
        ]
        return {
            "item_id": item_id,
            "found": True,
            "index_id": item.index_id,
            "retention": item.retention.name,
            "custodian": item.custodian,
            "read_only_traces": sorted(item.read_only),
            "trace_explanation": (
                "read_only_traces 中的保管组只保留只读留痕：可审计查询，无写入/托管权；"
                "活动保管权属于 custodian。高保留子项跨代次重新交割后旧组在此留痕。"
            ),
            "entries": entries,
        }

    @staticmethod
    def _history_note(entry: LedgerEntry, item: _Item) -> str:
        if entry.event_type == "RECEIVE" and entry.code == OK:
            return f"账本 #{entry.seq}：签收，保管权转移给新组；旧组转为只读留痕（如适用）"
        if entry.event_type == "ROLLBACK" and entry.code == OK:
            return f"账本 #{entry.seq}：紧急回退，未收货子项撤回，保管权未转移"
        if entry.event_type == "PROPOSE":
            return f"账本 #{entry.seq}：列入交割计划（裁决 {entry.code}）"
        return f"账本 #{entry.seq}：{entry.event_type}（裁决 {entry.code}）"

    def ticket_balance(self, ticket_id: str) -> dict[str, Any]:
        """单张交接票的余额：计划 / 已收 / 待收 / 已回退。"""
        ticket = self._tickets.get(ticket_id)
        if ticket is None:
            return {"ticket_id": ticket_id, "found": False}
        counts = {ItemStatus.PENDING: 0, ItemStatus.RECEIVED: 0, ItemStatus.ROLLED_BACK: 0}
        for e in ticket["items"].values():
            counts[e["status"]] += 1
        return {
            "ticket_id": ticket_id,
            "found": True,
            "index_id": ticket["index_id"],
            "state": ticket["state"].name,
            "dir_version": ticket["dir_version"],
            "min_disclosure": ticket["min_disclosure"].name,
            "old_group": ticket["old_group"],
            "new_group": ticket["new_group"],
            "planned": len(ticket["items"]),
            "received": counts[ItemStatus.RECEIVED],
            "pending": counts[ItemStatus.PENDING],
            "rolled_back": counts[ItemStatus.ROLLED_BACK],
            # 余额 = 尚未结清（待收货）的子项数
            "balance": counts[ItemStatus.PENDING],
        }

    def balances(self) -> list[dict[str, Any]]:
        return [self.ticket_balance(tid) for tid in self._tickets]

    @property
    def ledger(self) -> list[LedgerEntry]:
        return list(self._ledger)

    @property
    def reservations(self) -> dict[str, str]:
        """当前被有效交割票认领的子项（独立检查器核对无重复认领用）。"""
        return dict(self._reservations)
