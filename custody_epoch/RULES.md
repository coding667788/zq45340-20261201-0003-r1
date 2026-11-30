# 档案索引保管组交割 / 回退 —— 字段与裁决规则说明

仅依赖 Python 3.12 标准库；所有数据为测试自建的合成内存对象，单前台进程同步处理，
无网络、并行、子进程、后台任务、临时文件与权限变更。

## 1. 文件清单

| 文件 | 职责 |
| --- | --- |
| `custody_epoch.py` | 裁决引擎：事件状态机、只追加账本、查询面（当前保管 / 历史引用 / 票余额） |
| `checker.py` | 独立检查器：从初始夹具 + 账本自行重放，核对三类不变量并比对快照 |
| `fixtures.py` | 内存夹具 S1 / S2 / S3（均 ≤6 索引、≤4 组、≤20 事件） |
| `test_custody_epoch.py` | 可直接运行的 unittest（26 个用例） |
| `demo.py` | 可直接运行的 S1 手算对照演示，仅向 stdout 打印 |

运行：`python -I test_custody_epoch.py`、`python -I demo.py`。

## 2. 核心实体与字段

### 保管组 group
- `group_id`：组标识。
- `clearance`：组权限保留级（LOW=1 / NORMAL=2 / HIGH=3）。

### 索引（目录）index
- `index_id`、`custodian`（当前责任组）、`version`（目录版本 / 代次，初始 1）。
- `default_retention`：目录默认（低）保护级，**不会被部分接收默认继承给未列出的子项**。

### 子项 item
- `item_id`、`index_id`、`retention`（LOW/NORMAL/HIGH）、`custodian`（活动保管组）。
- `read_only_traces`：只读留痕组集合。仅 **HIGH 子项跨代次收货** 时把旧组写入；
  活动保管组永不在留痕集合内（子项回到某历史组时摘除该组留痕）。

### 交割票 ticket（交接包）
- `ticket_id`、`index_id`、`old_group`、`new_group`。
- `dir_version`：提案当时绑定的目录版本（代次）。
- `item_ids` / `items`：项目清单，每项状态为 PENDING / RECEIVED / ROLLED_BACK。
- `min_disclosure`：最低披露标记（LOW/NORMAL/HIGH）。
- `dual_approval` + `approvers`：两级主管明确批准，`approvers` 必须恰为两个不同主管 id。
- `state`：DRAFT（已提案未验签）→ VERIFIED（旧组验签）→ CLOSED；提案违规不入票。
- 余额字段：`planned / received / pending / rolled_back`，`balance = pending`。

### 事件 event
- `event_type`：PROPOSE / VERIFY / RECEIVE / ROLLBACK。
- `dir_version` 可选：携带时必须等于目录**当前**版本，否则判 STALE；
  版本检查先于票状态检查（故对已关闭票拿旧版本收货仍是 STALE）。
- ROLLBACK 的 `item_ids` 省略时表示撤回本票全部 PENDING 子项。

## 3. 裁决规则（按题面逐条落实）

1. **托管组对整个目录负责；高保留子项可由两级主管明确切出。**
   PROPOSE 必须由当前 `custodian` 发起；旧组当前托管的 HIGH 子项若不在清单内，
   必须带 `dual_approval` 且双主管签批合法，否则 `HIGH_CARVEOUT_WITHOUT_APPROVAL` /
   `BAD_SIGNERS`。
2. **交接包三要素**：目录版本（`dir_version`）、项目清单（`item_ids`）、
   最低披露标记（`min_disclosure`），缺一不可（版本可由引擎补当前值，显式携带则强校验）。
3. **保留级不降（两道闸）**：清单内任一子项 `retention > min_disclosure` 拒绝
   （`ITEM_RETENTION_ABOVE_DISCLOSURE`）；新组 `clearance < min_disclosure` 拒绝
   （`GROUP_CLEARANCE_DENIED`）。
4. **验签后到收货前的紧急回退**：DRAFT 票不存在计划范围，回退拒绝
   （`BAD_TICKET_STATE`）；VERIFIED 票的回退只撤 PENDING 子项，已收货子项一律拒退
   （`BAD_TICKET_STATE`），计划外子项拒退（`NOT_PENDING`）——即**取消作用边界**。
5. **已收货 HIGH 子项只能跨代次重新交割**：同票重复签收判 `DUPLICATE_ITEM_CLAIM`；
   重新交割必须在票关闭（目录版本已递增）后用新版本提案，旧版本操作判 STALE。
6. **旧组只读留痕**：HIGH 子项收货时旧组进入 `read_only_traces`，历史查询
   （`item_history`）返回账本序号引用并附留痕解释；留痕无写入/托管权。
7. **部分接收不默认继承低保护**：未列出的子项保留级与保管权不变；目录责任组仅在
   目录下全部子项都转入新组时才整体移交，否则仍归旧组。
8. **无重复认领**：清单内重复 id、子项已被其他有效票认领、同目录存在开放票时再提案，
   分别判 `DUPLICATE_ITEM_CLAIM` / `OPEN_TICKET_EXISTS`；认领在验签时建立、
   收货 / 回退 / 关票时释放。
9. **空清单**：未显式 `allow_empty` 判 `EMPTY_ITEM_LIST`；显式空清单票验签即关闭，
   目录版本照常递增，不动任何子项。
10. **账本只追加**：每条事件（含被拒绝事件）产生一条带连续序号的 `LedgerEntry`；
    达到 20 事件上限后的事件整体拒收且不入账。拒绝事件绝不改变状态。

## 4. 独立检查器（checker.py）

不信任引擎缓存，用同一初始夹具新建引擎重放全部账本事件，输出 `CheckReport`：

- V1 重放快照与引擎快照逐字段一致（捕捉拒绝事件改状态等 bug）；
- V2 认领表无重复、无悬挂、状态与 PENDING 双向一致（**无重复认领**）；
- V3 逐票复核披露标记 ≥ 子项保留级、组权限 ≥ 披露标记，并独立复算拒绝裁决
  （**保留级不降**）；
- V4 逐条 ROLLBACK 核验作用域仅限本票 PENDING（**取消作用边界**）；
- V5 留痕组永不是活动保管组、组 id 均存在；
- V6 关闭票绑定版本严格小于当前目录版本，版本不可前跳；
- V7 账本序号连续（只追加）。

## 5. 验收场景对照

| 题面要求 | 覆盖位置 |
| --- | --- |
| 部分签收后回退 | S2：T1 收 I1A → 定向回退 I1B → 全量回退 I1C 关闭 |
| 空清单 | S2：T3 未声明被拒；T4 显式空清单验签即关闭 |
| 重复拿旧版本接收 | S3：对已关闭 T1 拿 v1 收货判 STALE；T2 拿 v1 收货不改余额 |
| 3 索引手算状态 | S1：类 docstring 含完整手算表，测试逐字段断言 |
| 高保留切出 / 跨代次重交 | S1：T3 无批准被拒、T4 双批准、T5 跨代次、留痕断言 |
| 检查器反篡改 | `CheckerTamperTests`：快照篡改、悬挂认领、留痕重叠 |
| 上限约束 | `FixtureLimitTests`：7 索引构造拒绝、第 21 事件整体拒收 |
