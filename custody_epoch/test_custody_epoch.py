# -*- coding: utf-8 -*-
"""custody_epoch 的 unittest 套件（纯内存、同步、无外部依赖）。

运行方式（隔离模式，无站点包 / 当前目录注入）::

    python -I test_custody_epoch.py
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from custody_epoch import (  # noqa: E402
    CustodyEpochEngine,
    Retention,
    TicketState,
    ItemStatus,
    OK,
    ERR_BAD_SIGNERS,
    ERR_BAD_STATE,
    ERR_DUP_CLAIM,
    ERR_EMPTY_ITEMS,
    ERR_GROUP_CLEARANCE,
    ERR_ITEM_RETENTION,
    ERR_LIMIT,
    ERR_NO_APPROVAL,
    ERR_NOT_CUSTODIAN,
    ERR_NOT_PENDING,
    ERR_OPEN_TICKET,
    ERR_STALE,
    ERR_UNKNOWN_ITEM,
)
from checker import run_integrity_check  # noqa: E402
import fixtures  # noqa: E402


def codes(verdicts):
    return [v.code for v in verdicts]


class FixtureLimitTests(unittest.TestCase):
    """题面上限：<=6 索引、<=4 组、<=20 事件；夹具自身不得超限。"""

    def test_fixtures_within_limits(self):
        for name, fx, events in (
            ("S1", fixtures.S1_FIXTURE, fixtures.S1_EVENTS),
            ("S2", fixtures.S2_FIXTURE, fixtures.S2_EVENTS),
            ("S3", fixtures.S3_FIXTURE, fixtures.S3_EVENTS),
        ):
            self.assertLessEqual(len(fx["indices"]), 6, name)
            self.assertLessEqual(len(fx["groups"]), 4, name)
            self.assertLessEqual(len(events), 20, name)

    def test_construction_rejects_oversized_fixture(self):
        big = {
            "groups": [{"group_id": "G1", "clearance": Retention.LOW}],
            "indices": [
                {
                    "index_id": f"IDX{i}",
                    "custodian": "G1",
                    "default_retention": Retention.LOW,
                    "items": [],
                }
                for i in range(7)
            ],
        }
        with self.assertRaises(ValueError):
            CustodyEpochEngine(big)

    def test_event_cap_enforced(self):
        tiny = {
            "groups": [{"group_id": "G1", "clearance": Retention.LOW}],
            "indices": [
                {"index_id": "IDX1", "custodian": "G1",
                 "default_retention": Retention.LOW, "items": []}
            ],
        }
        engine = CustodyEpochEngine(tiny)
        verdicts = engine.apply_all(
            [{"event_type": "BOGUS"} for _ in range(21)]
        )
        # 前 20 条入账（上限），第 21 条被整体拒绝且不产生账本记录
        self.assertEqual(len(engine.ledger), 20)
        self.assertEqual(len(verdicts), 21)
        self.assertEqual(verdicts[19].code, "UNKNOWN_EVENT")
        self.assertEqual(verdicts[20].code, ERR_LIMIT)


class S1HandCalcTests(unittest.TestCase):
    """3 索引 / 3 组小对照，逐事件手算。

    手算状态表（v 为目录版本，括号为高保留子项的只读留痕）::

        起点  IDX1(v1,G1): I1A HIGH G1, I1B NORMAL G1
              IDX2(v1,G1): I2A NORMAL G1, I2B HIGH G1
              IDX3(v1,G2): I3A LOW G2,  I3B NORMAL G2
        T1 全签 -> IDX1 v2/G2; I1A->G2(留痕G1), I1B->G2
        T2 全签 -> IDX3 v2/G1; I3A,I3B -> G1
        T3 切出 HIGH 的 I2B 无双批准 -> 拒绝，状态不变
        T4 双批准只交 I2A -> IDX2 v2，责任组仍 G1；I2B 未被默认降级/带走
        T5 v2 跨代次交 I2B -> IDX2 v3；I2B->G3(留痕G1)
        T6 披露 NORMAL 却纳入 HIGH -> 拒绝
        T7 清单内重复子项 -> 拒绝
        T8 拿旧版本 v1 提案（当前 v2）-> 拒绝
        T9 非托管组 G3 提案 -> 拒绝
    """

    @classmethod
    def setUpClass(cls):
        cls.engine = CustodyEpochEngine(fixtures.S1_FIXTURE)
        cls.verdicts = cls.engine.apply_all(fixtures.S1_EVENTS)
        cls.report = run_integrity_check(cls.engine, fixtures.S1_FIXTURE)

    def test_verdict_sequence(self):
        self.assertEqual(
            codes(self.verdicts),
            [
                OK, OK, OK, OK,              # T1 提案/验签/两次收货
                OK, OK, OK, OK,              # T2 提案/验签/两次收货
                ERR_NO_APPROVAL,             # T3
                OK, OK, OK,                  # T4
                OK, OK, OK,                  # T5 跨代次
                ERR_ITEM_RETENTION,          # T6
                ERR_DUP_CLAIM,               # T7
                ERR_STALE,                   # T8
                ERR_NOT_CUSTODIAN,           # T9
            ],
        )

    def test_final_custody(self):
        snap = self.engine.snapshot()
        self.assertEqual(snap["indices"]["IDX1"],
                         {"custodian": "G2", "version": 2, "default_retention": "LOW"})
        self.assertEqual(snap["indices"]["IDX2"]["version"], 3)
        self.assertEqual(snap["indices"]["IDX2"]["custodian"], "G1")  # 部分接收，责任组不变
        self.assertEqual(snap["indices"]["IDX3"]["version"], 2)
        self.assertEqual(snap["items"]["I1A"],
                         {"index_id": "IDX1", "retention": "HIGH",
                          "custodian": "G2", "read_only_traces": ["G1"]})
        self.assertEqual(snap["items"]["I1B"]["custodian"], "G2")
        self.assertEqual(snap["items"]["I1B"]["read_only_traces"], [])  # 非 HIGH 不留痕
        self.assertEqual(snap["items"]["I2A"]["custodian"], "G2")
        self.assertEqual(snap["items"]["I2B"],
                         {"index_id": "IDX2", "retention": "HIGH",
                          "custodian": "G3", "read_only_traces": ["G1"]})
        self.assertEqual(snap["items"]["I3A"]["custodian"], "G1")
        self.assertEqual(snap["items"]["I3B"]["custodian"], "G1")

    def test_unlisted_item_keeps_retention_and_custody(self):
        # 部分接收不得把目录的低保护默认继承给未列出的 I2B。
        # 在 T4（只交 I2A）关闭后、T5 跨代次重新交割前重放观察：
        engine = CustodyEpochEngine(fixtures.S1_FIXTURE)
        engine.apply_all(fixtures.S1_EVENTS[:12])  # 截至 T4 收货
        item = engine.snapshot()["items"]["I2B"]
        self.assertEqual(item["retention"], "HIGH")
        self.assertEqual(item["custodian"], "G1")
        self.assertEqual(item["read_only_traces"], [])
        # 已列出的 I2A 正常移交
        self.assertEqual(engine.snapshot()["items"]["I2A"]["custodian"], "G2")

    def test_balances(self):
        balances = {b["ticket_id"]: b for b in self.engine.balances()}
        self.assertEqual(balances["T1"]["planned"], 2)
        self.assertEqual(balances["T1"]["received"], 2)
        self.assertEqual(balances["T1"]["balance"], 0)
        self.assertEqual(balances["T1"]["state"], "CLOSED")
        self.assertEqual(balances["T4"]["rolled_back"], 0)
        self.assertEqual(balances["T4"]["received"], 1)
        self.assertEqual(balances["T5"]["dir_version"], 2)
        # 被拒绝的提案不产生票
        self.assertFalse(self.engine.ticket_balance("T3")["found"])
        self.assertFalse(self.engine.ticket_balance("T9")["found"])

    def test_history_references_and_trace_explanation(self):
        history = self.engine.item_history("I2B")
        self.assertTrue(history["found"])
        self.assertEqual(history["custodian"], "G3")
        self.assertEqual(history["read_only_traces"], ["G1"])
        self.assertIn("只读留痕", history["trace_explanation"])
        # 历史引用指向账本序号（T5 的三条事件：seq 13/14/15）
        self.assertEqual([e["seq"] for e in history["entries"]], [13, 14, 15])
        self.assertTrue(all(e["code"] == OK for e in history["entries"]))
        self.assertFalse(self.engine.item_history("GHOST")["found"])

    def test_ledger_append_only_including_rejections(self):
        self.assertEqual(len(self.engine.ledger), 19)
        self.assertEqual([e.seq for e in self.engine.ledger], list(range(1, 20)))
        rejected = [e for e in self.engine.ledger if e.code != OK]
        self.assertEqual(len(rejected), 5)

    def test_checker_clean(self):
        self.assertTrue(self.report.ok, self.report.violations)


class S2RollbackTests(unittest.TestCase):
    """部分签收后回退、空清单、取消作用边界。"""

    @classmethod
    def setUpClass(cls):
        cls.engine = CustodyEpochEngine(fixtures.S2_FIXTURE)
        cls.verdicts = cls.engine.apply_all(fixtures.S2_EVENTS)
        cls.report = run_integrity_check(cls.engine, fixtures.S2_FIXTURE)

    def test_verdict_sequence(self):
        self.assertEqual(
            codes(self.verdicts),
            [
                OK, OK, OK, OK,              # T1 提案/验签/收货 I1A/回退 I1B
                ERR_BAD_STATE,               # 已收货 I1A 拒绝回退
                OK,                          # 全量回退 I1C，票关闭
                ERR_BAD_STATE,               # 关闭后再回退
                OK,                          # T2 提案
                ERR_BAD_STATE,               # 验签前回退
                OK,                          # T2 验签
                ERR_NOT_PENDING,             # 计划外 I2C
                OK,                          # 全量回退关闭 T2
                ERR_EMPTY_ITEMS,             # T3 空清单未声明
                OK,                          # T4 显式空清单
                OK,                          # T4 验签即关闭
                ERR_BAD_STATE,               # 关闭后回退
            ],
        )

    def test_rollback_balance_and_custody(self):
        t1 = self.engine.ticket_balance("T1")
        self.assertEqual(t1["state"], "CLOSED")
        self.assertEqual((t1["planned"], t1["received"], t1["rolled_back"], t1["balance"]),
                         (3, 1, 2, 0))
        snap = self.engine.snapshot()
        self.assertEqual(snap["items"]["I1A"]["custodian"], "G2")   # 已收货不受回退影响
        self.assertEqual(snap["items"]["I1A"]["read_only_traces"], ["G1"])
        self.assertEqual(snap["items"]["I1B"]["custodian"], "G1")   # 回退子项未转移
        self.assertEqual(snap["items"]["I1C"]["custodian"], "G1")
        self.assertEqual(snap["indices"]["IDX1"]["custodian"], "G1")  # 目录责任组未整体移交
        self.assertEqual(snap["indices"]["IDX1"]["version"], 2)
        self.assertEqual(self.engine.reservations, {})  # 关闭后无悬挂认领

    def test_empty_list_ticket(self):
        t4 = self.engine.ticket_balance("T4")
        self.assertEqual(t4["state"], "CLOSED")
        self.assertEqual(t4["planned"], 0)
        self.assertEqual(t4["balance"], 0)
        self.assertEqual(self.engine.snapshot()["indices"]["IDX2"]["version"], 3)
        # 空清单不改变任何子项保管权
        for iid in ("I2A", "I2B", "I2C"):
            self.assertEqual(self.engine.snapshot()["items"][iid]["custodian"], "G2")

    def test_checker_clean(self):
        self.assertTrue(self.report.ok, self.report.violations)


class S3StaleAndDuplicateTests(unittest.TestCase):
    """重复拿旧版本接收、重复认领、权限级与签批校验。"""

    @classmethod
    def setUpClass(cls):
        cls.engine = CustodyEpochEngine(fixtures.S3_FIXTURE)
        cls.verdicts = cls.engine.apply_all(fixtures.S3_EVENTS)
        cls.report = run_integrity_check(cls.engine, fixtures.S3_FIXTURE)

    def test_verdict_sequence(self):
        self.assertEqual(
            codes(self.verdicts),
            [
                OK, OK, OK, OK,              # T1 正常全流程，IDX1 -> v2
                ERR_STALE,                   # 旧版本 v1 重复收货
                ERR_BAD_STATE,               # 无版本重复签收：先撞票已关闭
                OK, OK,                      # T2 提案/验签
                ERR_STALE,                   # 旧版本收货，子项仍 PENDING
                OK, OK,                      # 正确版本两次收货，T2 关闭 -> v3
                OK, OK,                      # T3 提案/验签（开放中）
                ERR_OPEN_TICKET,             # 同目录重复提案
                ERR_GROUP_CLEARANCE,         # G4 权限不足
                ERR_ITEM_RETENTION,          # 披露标记低于子项保留级
                ERR_BAD_SIGNERS,             # 双主管签批只有一人
                ERR_UNKNOWN_ITEM,            # 幽灵子项
            ],
        )

    def test_duplicate_claim_on_open_ticket(self):
        # 无重复认领：开放票部分签收后，对已签收子项再次签收应判 DUPLICATE_ITEM_CLAIM
        # （用 S2 的三子项票保证第一次收货后票仍处于 VERIFIED）
        engine = CustodyEpochEngine(fixtures.S2_FIXTURE)
        engine.apply_all(fixtures.S2_EVENTS[:3])  # T1 验签后签收 I1A，票仍开放
        self.assertEqual(engine.ticket_balance("T1")["state"], "VERIFIED")
        dup = engine.apply({"event_type": "RECEIVE", "ticket_id": "T1",
                            "group": "G2", "item_id": "I1A", "dir_version": 1})
        self.assertEqual(dup.code, ERR_DUP_CLAIM)
        self.assertEqual(engine.ticket_balance("T1")["received"], 1)

    def test_stale_receive_does_not_mutate(self):
        # 被 STALE 拦截的收货不得改变余额；随后正确版本的两次收货成功
        t2 = self.engine.ticket_balance("T2")
        self.assertEqual(t2["planned"], 2)
        self.assertEqual(t2["received"], 2)
        self.assertEqual(t2["state"], "CLOSED")
        self.assertEqual(self.engine.snapshot()["items"]["I1B"]["custodian"], "G1")
        # I1A 回到 G1 后，G1 的只读留痕被摘除，G2 作为上一代旧组留痕
        i1a = self.engine.snapshot()["items"]["I1A"]
        self.assertEqual(i1a["custodian"], "G1")
        self.assertEqual(i1a["read_only_traces"], ["G2"])

    def test_open_ticket_reservation(self):
        t3 = self.engine.ticket_balance("T3")
        self.assertEqual(t3["state"], "VERIFIED")
        self.assertEqual(t3["balance"], 1)
        self.assertEqual(self.engine.reservations, {"I2A": "T3"})

    def test_checker_clean(self):
        self.assertTrue(self.report.ok, self.report.violations)


class CheckerTamperTests(unittest.TestCase):
    """独立检查器必须能发现被篡改的运行态（不依赖引擎自报）。"""

    def test_snapshot_tamper_detected(self):
        engine = CustodyEpochEngine(fixtures.S1_FIXTURE)
        engine.apply_all(fixtures.S1_EVENTS)
        engine._items["I1A"].custodian = "G4"
        report = run_integrity_check(engine, fixtures.S1_FIXTURE)
        self.assertFalse(report.ok)
        self.assertTrue(any(v["id"] == "V1_REPLAY_MISMATCH" for v in report.violations))

    def test_duplicate_reservation_detected(self):
        engine = CustodyEpochEngine(fixtures.S3_FIXTURE)
        engine.apply_all(fixtures.S3_EVENTS)
        engine._reservations["I1B"] = "T1"  # T1 已关闭，不应保留认领
        report = run_integrity_check(engine, fixtures.S3_FIXTURE)
        self.assertFalse(report.ok)
        self.assertTrue(
            any(v["id"] in ("V2_RESERVATION_STATE", "V2_DANGLING_RESERVATION")
                for v in report.violations)
        )

    def test_trace_custodian_overlap_detected(self):
        engine = CustodyEpochEngine(fixtures.S1_FIXTURE)
        engine.apply_all(fixtures.S1_EVENTS)
        engine._items["I1A"].read_only.add("G2")  # 活动保管组不得出现在留痕中
        report = run_integrity_check(engine, fixtures.S1_FIXTURE)
        self.assertFalse(report.ok)
        self.assertTrue(any(v["id"] == "V5_TRACE_IS_CUSTODIAN" for v in report.violations))


class RuleMiscTests(unittest.TestCase):
    """补充裁决规则：事件载荷不被引擎回写、票状态机、未知票。"""

    def test_event_payload_not_mutated(self):
        engine = CustodyEpochEngine(fixtures.S2_FIXTURE)
        event = dict(fixtures.S2_EVENTS[0])
        before = dict(event)
        engine.apply(event)
        self.assertEqual(event, before)

    def test_verify_unknown_ticket_and_double_verify(self):
        engine = CustodyEpochEngine(fixtures.S2_FIXTURE)
        engine.apply_all(fixtures.S2_EVENTS[:2])  # T1 提案 + 验签
        ghost = engine.apply({"event_type": "VERIFY", "ticket_id": "NOPE", "group": "G1"})
        self.assertEqual(ghost.code, "UNKNOWN_TICKET")
        again = engine.apply({"event_type": "VERIFY", "ticket_id": "T1", "group": "G1"})
        self.assertEqual(again.code, ERR_BAD_STATE)

    def test_receive_by_wrong_group_rejected(self):
        engine = CustodyEpochEngine(fixtures.S2_FIXTURE)
        engine.apply_all(fixtures.S2_EVENTS[:2])
        verdict = engine.apply({
            "event_type": "RECEIVE", "ticket_id": "T1", "group": "G3",
            "item_id": "I1A", "dir_version": 1,
        })
        self.assertEqual(verdict.code, ERR_GROUP_CLEARANCE)
        self.assertEqual(engine.ticket_balance("T1")["received"], 0)

    def test_item_status_enum_used_in_ticket(self):
        engine = CustodyEpochEngine(fixtures.S2_FIXTURE)
        engine.apply_all(fixtures.S2_EVENTS[:4])
        ticket = engine._tickets["T1"]
        self.assertEqual(ticket["items"]["I1A"]["status"], ItemStatus.RECEIVED)
        self.assertEqual(ticket["items"]["I1B"]["status"], ItemStatus.ROLLED_BACK)
        self.assertEqual(ticket["items"]["I1C"]["status"], ItemStatus.PENDING)
        self.assertEqual(ticket["state"], TicketState.VERIFIED)


if __name__ == "__main__":
    unittest.main(verbosity=2)
