# -*- coding: utf-8 -*-
"""合成内存夹具：所有数据均为本模块自建的字典字面量，无文件 / 网络 IO。

规模约束（题面上限：6 索引、4 组、20 事件，禁止放大压测）：
* S1_HANDCALC：3 索引 / 3 组 / 19 事件 —— 小对照，可手算状态；
* S2_ROLLBACK：2 索引 / 3 组 / 16 事件 —— 部分签收后回退、空清单、回退边界；
* S3_STALE：3 索引 / 4 组 / 17 事件 —— 重复拿旧版本接收、重复认领。

事件字段
--------
event_type   PROPOSE / VERIFY / RECEIVE / ROLLBACK
dir_version  交接包携带的目录版本（代次）；省略时不做版本校验
item_ids     交割清单 / 回退目标；ROLLBACK 省略表示撤回本票全部未收货子项
min_disclosure  最低披露标记（LOW=1 / NORMAL=2 / HIGH=3）
dual_approval + approvers  两级主管明确切出高保留子项的批准
allow_empty  空清单交割需显式声明
"""

from custody_epoch import Retention

# --------------------------------------------------------------------------
# 共享权限口径
# --------------------------------------------------------------------------
# 权限口径：G1/G2/G3 均具备 HIGH 权限以承接高保留子项；
# 权限不足的拒绝路径由 S3 的 G4（LOW）单独覆盖。
GROUPS_3 = [
    {"group_id": "G1", "clearance": Retention.HIGH},
    {"group_id": "G2", "clearance": Retention.HIGH},
    {"group_id": "G3", "clearance": Retention.HIGH},
]

GROUPS_4 = GROUPS_3 + [{"group_id": "G4", "clearance": Retention.LOW}]

# ==========================================================================
# S1：3 索引手算对照
# ==========================================================================
S1_FIXTURE = {
    "groups": GROUPS_3,
    "indices": [
        {
            "index_id": "IDX1",
            "custodian": "G1",
            "version": 1,
            "default_retention": Retention.LOW,
            "items": [
                {"item_id": "I1A", "retention": Retention.HIGH},
                {"item_id": "I1B", "retention": Retention.NORMAL},
            ],
        },
        {
            "index_id": "IDX2",
            "custodian": "G1",
            "version": 1,
            "default_retention": Retention.LOW,
            "items": [
                {"item_id": "I2A", "retention": Retention.NORMAL},
                {"item_id": "I2B", "retention": Retention.HIGH},
            ],
        },
        {
            "index_id": "IDX3",
            "custodian": "G2",
            "version": 1,
            "default_retention": Retention.LOW,
            "items": [
                {"item_id": "I3A", "retention": Retention.LOW},
                {"item_id": "I3B", "retention": Retention.NORMAL},
            ],
        },
    ],
}

S1_EVENTS = [
    # --- 票 T1：IDX1 全量正常交割（部分签收后补齐）---
    {"event_type": "PROPOSE", "ticket_id": "T1", "index_id": "IDX1", "old_group": "G1",
     "new_group": "G2", "dir_version": 1, "min_disclosure": Retention.HIGH,
     "item_ids": ["I1A", "I1B"]},
    {"event_type": "VERIFY", "ticket_id": "T1", "group": "G1", "dir_version": 1},
    {"event_type": "RECEIVE", "ticket_id": "T1", "group": "G2", "item_id": "I1A",
     "dir_version": 1},
    {"event_type": "RECEIVE", "ticket_id": "T1", "group": "G2", "item_id": "I1B",
     "dir_version": 1},
    # --- 票 T2：IDX3 全量正常交割 ---
    {"event_type": "PROPOSE", "ticket_id": "T2", "index_id": "IDX3", "old_group": "G2",
     "new_group": "G1", "dir_version": 1, "min_disclosure": Retention.NORMAL,
     "item_ids": ["I3A", "I3B"]},
    {"event_type": "VERIFY", "ticket_id": "T2", "group": "G2", "dir_version": 1},
    {"event_type": "RECEIVE", "ticket_id": "T2", "group": "G1", "item_id": "I3A",
     "dir_version": 1},
    {"event_type": "RECEIVE", "ticket_id": "T2", "group": "G1", "item_id": "I3B",
     "dir_version": 1},
    # --- T3：IDX2 只交 NORMAL 子项，高保留 I2B 切出但无双主管批准 -> 拒绝 ---
    {"event_type": "PROPOSE", "ticket_id": "T3", "index_id": "IDX2", "old_group": "G1",
     "new_group": "G2", "dir_version": 1, "min_disclosure": Retention.NORMAL,
     "item_ids": ["I2A"]},
    # --- T4：同上，补齐两级主管批准 -> 放行；未列出的 I2B 保留级与保管权不变 ---
    {"event_type": "PROPOSE", "ticket_id": "T4", "index_id": "IDX2", "old_group": "G1",
     "new_group": "G2", "dir_version": 1, "min_disclosure": Retention.NORMAL,
     "item_ids": ["I2A"], "dual_approval": True, "approvers": ["SUP_A", "SUP_B"]},
    {"event_type": "VERIFY", "ticket_id": "T4", "group": "G1", "dir_version": 1},
    {"event_type": "RECEIVE", "ticket_id": "T4", "group": "G2", "item_id": "I2A",
     "dir_version": 1},
    # --- T5：IDX2 进入 v2 后，高保留 I2B 跨代次重新交割给 G3 ---
    {"event_type": "PROPOSE", "ticket_id": "T5", "index_id": "IDX2", "old_group": "G1",
     "new_group": "G3", "dir_version": 2, "min_disclosure": Retention.HIGH,
     "item_ids": ["I2B"]},
    {"event_type": "VERIFY", "ticket_id": "T5", "group": "G1", "dir_version": 2},
    {"event_type": "RECEIVE", "ticket_id": "T5", "group": "G3", "item_id": "I2B",
     "dir_version": 2},
    # --- T6：IDX1 进入 v2，G2 想把 HIGH 的 I1A 交回 G1，但披露标记只有 NORMAL -> 拒绝 ---
    {"event_type": "PROPOSE", "ticket_id": "T6", "index_id": "IDX1", "old_group": "G2",
     "new_group": "G1", "dir_version": 2, "min_disclosure": Retention.NORMAL,
     "item_ids": ["I1A"]},
    # --- 重复认领：清单内同一子项写两次 -> 拒绝 ---
    {"event_type": "PROPOSE", "ticket_id": "T7", "index_id": "IDX1", "old_group": "G2",
     "new_group": "G3", "dir_version": 2, "min_disclosure": Retention.HIGH,
     "item_ids": ["I1A", "I1A"]},
    # --- 拿旧版本（v1）对已是 v2 的 IDX1 提案 -> 拒绝 ---
    {"event_type": "PROPOSE", "ticket_id": "T8", "index_id": "IDX1", "old_group": "G2",
     "new_group": "G3", "dir_version": 1, "min_disclosure": Retention.HIGH,
     "item_ids": ["I1A"]},
    # --- 非托管组发起提案 -> 拒绝 ---
    {"event_type": "PROPOSE", "ticket_id": "T9", "index_id": "IDX1", "old_group": "G3",
     "new_group": "G1", "dir_version": 2, "min_disclosure": Retention.HIGH,
     "item_ids": ["I1A"]},
]

# ==========================================================================
# S2：部分签收后回退 + 空清单 + 取消作用边界
# ==========================================================================
S2_FIXTURE = {
    "groups": [
        {"group_id": "G1", "clearance": Retention.HIGH},
        {"group_id": "G2", "clearance": Retention.HIGH},
        {"group_id": "G3", "clearance": Retention.NORMAL},
    ],
    "indices": [
        {
            "index_id": "IDX1",
            "custodian": "G1",
            "version": 1,
            "default_retention": Retention.LOW,
            "items": [
                {"item_id": "I1A", "retention": Retention.HIGH},
                {"item_id": "I1B", "retention": Retention.NORMAL},
                {"item_id": "I1C", "retention": Retention.LOW},
            ],
        },
        {
            "index_id": "IDX2",
            "custodian": "G2",
            "version": 1,
            "default_retention": Retention.LOW,
            "items": [
                {"item_id": "I2A", "retention": Retention.NORMAL},
                {"item_id": "I2B", "retention": Retention.LOW},
                {"item_id": "I2C", "retention": Retention.LOW},
            ],
        },
    ],
}

S2_EVENTS = [
    # --- T1：部分签收 I1A，然后定向回退 I1B（未收货），I1C 仍 PENDING ---
    {"event_type": "PROPOSE", "ticket_id": "T1", "index_id": "IDX1", "old_group": "G1",
     "new_group": "G2", "dir_version": 1, "min_disclosure": Retention.HIGH,
     "item_ids": ["I1A", "I1B", "I1C"]},
    {"event_type": "VERIFY", "ticket_id": "T1", "group": "G1", "dir_version": 1},
    {"event_type": "RECEIVE", "ticket_id": "T1", "group": "G2", "item_id": "I1A",
     "dir_version": 1},
    {"event_type": "ROLLBACK", "ticket_id": "T1", "group": "G1",
     "item_ids": ["I1B"], "dir_version": 1},
    # 已收货的 I1A 不允许回退（取消作用边界）-> 拒绝，票保持 VERIFIED
    {"event_type": "ROLLBACK", "ticket_id": "T1", "group": "G1",
     "item_ids": ["I1A"], "dir_version": 1},
    # 无目标全量回退：撤掉剩余 PENDING 的 I1C，票关闭，IDX1 进入 v2；
    # I1A 留在 G2，I1B/I1C 留在 G1，目录责任组仍是 G1
    {"event_type": "ROLLBACK", "ticket_id": "T1", "group": "G1", "dir_version": 1},
    # 票已关闭后再回退 -> 拒绝（BAD_STATE，事件版本与当前版本一致故非 STALE）
    {"event_type": "ROLLBACK", "ticket_id": "T1", "group": "G1",
     "item_ids": ["I1C"], "dir_version": 2},
    # --- T2：验签前回退 -> 拒绝（计划范围尚不存在）---
    {"event_type": "PROPOSE", "ticket_id": "T2", "index_id": "IDX2", "old_group": "G2",
     "new_group": "G1", "dir_version": 1, "min_disclosure": Retention.NORMAL,
     "item_ids": ["I2A", "I2B"]},
    {"event_type": "ROLLBACK", "ticket_id": "T2", "group": "G2",
     "item_ids": ["I2A"], "dir_version": 1},
    {"event_type": "VERIFY", "ticket_id": "T2", "group": "G2", "dir_version": 1},
    # 回退计划外子项 I2C -> 拒绝，不影响票内余额
    {"event_type": "ROLLBACK", "ticket_id": "T2", "group": "G2",
     "item_ids": ["I2C"], "dir_version": 1},
    # 全量回退关闭 T2：IDX2 进入 v2，所有子项保管权不变
    {"event_type": "ROLLBACK", "ticket_id": "T2", "group": "G2", "dir_version": 1},
    # --- T3：空清单未显式声明 -> 拒绝（此时 IDX2 已无开放票）---
    {"event_type": "PROPOSE", "ticket_id": "T3", "index_id": "IDX2", "old_group": "G2",
     "new_group": "G3", "dir_version": 2, "min_disclosure": Retention.LOW,
     "item_ids": []},
    # --- T4：显式空清单（IDX2 无 HIGH 子项，无需切出批准）-> 验签即关闭 ---
    {"event_type": "PROPOSE", "ticket_id": "T4", "index_id": "IDX2", "old_group": "G2",
     "new_group": "G3", "dir_version": 2, "min_disclosure": Retention.LOW,
     "item_ids": [], "allow_empty": True},
    {"event_type": "VERIFY", "ticket_id": "T4", "group": "G2", "dir_version": 2},
    # T4 关闭后 IDX2 进入 v3，再回退 -> 拒绝
    {"event_type": "ROLLBACK", "ticket_id": "T4", "group": "G2", "dir_version": 3},
]

# ==========================================================================
# S3：重复拿旧版本接收 + 重复认领 + 权限级不足
# ==========================================================================
S3_FIXTURE = {
    "groups": GROUPS_4,
    "indices": [
        {
            "index_id": "IDX1",
            "custodian": "G1",
            "version": 1,
            "default_retention": Retention.LOW,
            "items": [
                {"item_id": "I1A", "retention": Retention.HIGH},
                {"item_id": "I1B", "retention": Retention.NORMAL},
            ],
        },
        {
            "index_id": "IDX2",
            "custodian": "G1",
            "version": 1,
            "default_retention": Retention.LOW,
            "items": [
                {"item_id": "I2A", "retention": Retention.LOW},
            ],
        },
        {
            "index_id": "IDX3",
            "custodian": "G2",
            "version": 1,
            "default_retention": Retention.LOW,
            "items": [
                {"item_id": "I3A", "retention": Retention.NORMAL},
            ],
        },
    ],
}

S3_EVENTS = [
    # --- T1：IDX1 正常全量交割，关闭后目录进入 v2 ---
    {"event_type": "PROPOSE", "ticket_id": "T1", "index_id": "IDX1", "old_group": "G1",
     "new_group": "G2", "dir_version": 1, "min_disclosure": Retention.HIGH,
     "item_ids": ["I1A", "I1B"]},
    {"event_type": "VERIFY", "ticket_id": "T1", "group": "G1", "dir_version": 1},
    {"event_type": "RECEIVE", "ticket_id": "T1", "group": "G2", "item_id": "I1A",
     "dir_version": 1},
    {"event_type": "RECEIVE", "ticket_id": "T1", "group": "G2", "item_id": "I1B",
     "dir_version": 1},
    # 重复拿旧版本（v1）对已关闭票收货 -> STALE（版本检查先于票状态检查）
    {"event_type": "RECEIVE", "ticket_id": "T1", "group": "G2", "item_id": "I1A",
     "dir_version": 1},
    # 不带版本的重复签收 -> 版本检查不触发，按重复认领裁决
    {"event_type": "RECEIVE", "ticket_id": "T1", "group": "G2", "item_id": "I1A"},
    # --- T2：v2 下把 IDX1 两个子项一起交回 G1（含 HIGH 的 I1A，无需切出批准）---
    {"event_type": "PROPOSE", "ticket_id": "T2", "index_id": "IDX1", "old_group": "G2",
     "new_group": "G1", "dir_version": 2, "min_disclosure": Retention.HIGH,
     "item_ids": ["I1A", "I1B"]},
    {"event_type": "VERIFY", "ticket_id": "T2", "group": "G2", "dir_version": 2},
    # 拿旧版本 v1 收货 -> STALE，子项仍 PENDING
    {"event_type": "RECEIVE", "ticket_id": "T2", "group": "G1", "item_id": "I1B",
     "dir_version": 1},
    # 正确版本收货 -> 成功；补齐 I1A 后票关闭，IDX1 进入 v3
    {"event_type": "RECEIVE", "ticket_id": "T2", "group": "G1", "item_id": "I1B",
     "dir_version": 2},
    {"event_type": "RECEIVE", "ticket_id": "T2", "group": "G1", "item_id": "I1A",
     "dir_version": 2},
    # --- T3：开放票期间，同目录再提案 -> 开放票冲突 ---
    {"event_type": "PROPOSE", "ticket_id": "T3", "index_id": "IDX2", "old_group": "G1",
     "new_group": "G2", "dir_version": 1, "min_disclosure": Retention.LOW,
     "item_ids": ["I2A"]},
    {"event_type": "VERIFY", "ticket_id": "T3", "group": "G1", "dir_version": 1},
    {"event_type": "PROPOSE", "ticket_id": "T4", "index_id": "IDX2", "old_group": "G1",
     "new_group": "G3", "dir_version": 1, "min_disclosure": Retention.LOW,
     "item_ids": ["I2A"]},
    # --- T5：G4 权限级 LOW 却想接 NORMAL 子项 -> 保留级不降，拒绝 ---
    {"event_type": "PROPOSE", "ticket_id": "T5", "index_id": "IDX3", "old_group": "G2",
     "new_group": "G4", "dir_version": 1, "min_disclosure": Retention.NORMAL,
     "item_ids": ["I3A"]},
    # --- T6：披露标记 NORMAL 却纳入 HIGH 子项 -> 拒绝（IDX1 经 T2 关闭后已在 v3，责任组回到 G1）---
    {"event_type": "PROPOSE", "ticket_id": "T6", "index_id": "IDX1", "old_group": "G1",
     "new_group": "G3", "dir_version": 3, "min_disclosure": Retention.NORMAL,
     "item_ids": ["I1A"]},
    # --- T7：两级主管签批集合只有一人 -> 拒绝（高保留 I1A 被切出需双主管批准）---
    {"event_type": "PROPOSE", "ticket_id": "T7", "index_id": "IDX1", "old_group": "G1",
     "new_group": "G3", "dir_version": 3, "min_disclosure": Retention.NORMAL,
     "item_ids": ["I1B"], "dual_approval": True, "approvers": ["SUP_A"]},
    # --- T8：未知子项 -> 拒绝 ---
    {"event_type": "PROPOSE", "ticket_id": "T8", "index_id": "IDX1", "old_group": "G1",
     "new_group": "G3", "dir_version": 3, "min_disclosure": Retention.HIGH,
     "item_ids": ["NO_SUCH_ITEM"]},
]
