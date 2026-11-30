# noticeledger —— 整改告知时限与合规例外裁定

纯 Python 3.12 标准库实现。所有数据均为调用方构造的合成内存对象，
函数在单一前台进程内同步执行；无网络、并行、子进程、后台任务、
临时文件与系统权限变更。

## 运行方式

```powershell
# 单元测试（27 个用例，含独立穷举交叉校对）
python -m unittest -v test_noticeledger

# 内存示例：打印 7 个场景的裁定结果与 verify 结论
python -m noticeledger.example
```

## 目录

| 文件 | 职责 |
| --- | --- |
| `noticeledger/ledger.py` | 数据结构、工作日/到期日、例外快照、争用穷举、`adjudicate`、`verify` |
| `noticeledger/fixtures.py` | 7 组合成内存夹具（均在题面上限内） |
| `noticeledger/example.py` | 可直接运行的同步示例 |
| `test_noticeledger.py` | 可直接运行的 unittest |

## 字段说明

### WorkOrder 工单
`id` 编号；`loc` 受理地代码（决定取哪一层地方假期）；`created` 创建日。

### Obligation 义务
`id` 义务号；`work_order_id` 所属工单（同一工单可在两个 `branch` 下
各触发一项义务）；`branch` 分支；`matter` 事项；`category` 义务类别
（例外按类别免除）；`severity` 严重等级，整数越小越严重（1 最高）；
`created` 创建日；`offset_days` 受理地工作日偏移（非负）；
`archived_on` 归档日，`None` 表示未归档。

### Notice 告知
`id` 告知号；`branch`、`matter` 只能冲抵同分支同事项的义务；
`issued` 发送日。告知全局只能使用一次。

### Signature / AuditException 例外
`Signature(role, signed_on)` 为一次角色签字。例外需要**两种不同角色**
都签署才生效。`AuditException` 含：`id`、免除的 `category`、
闭开区间 `[start, end)`、签字元组、可选 `revoke_on` 撤销生效日。

### LedgerContext 输入上下文
`work_orders / obligations / notices / exceptions / holidays`。
`holidays` 为分层假期字典：键 `None` 是全局层，其余键为受理地代码；
义务受理地的非工作日 = 全局层 ∪ 受理地层，再叠加周六周日。
构造时强制校验：义务 ≤ 8、告知 ≤ 8、单场景跨度 ≤ 40 天等夹具上限。

### LedgerEntry / LedgerPlan 输出
每条义务一个 `LedgerEntry`：到期日 `due`、状态 `status`、
适用的告知号/例外号、原因码 `reason_code` 与中文原因。
`LedgerPlan.evidence` 记录每个 `(分支, 事项)` 争用组的候选匹配数、
最大配对数、可行解数、获胜字典序键与最终分配，作为优先级证据。

## 裁决规则

1. **工作日到期偏移**：从创建日次日起计 `offset_days` 个工作日；
   周末与全局/受理地分层假期均跳过。偏移为 0 时到期日即创建日。
2. **告知冲抵资格**：必须同分支、同事项、发送日不早于义务创建日；
   一条告知至多使用一次。发送日 ≤ 到期日为按时（`FULFILLED_ON_TIME`），
   否则为逾期履约（`FULFILLED_LATE`），逾期天数 = 发送日 − 到期日。
3. **争用分配（同分支同事项为一组）**：先穷举全部合法单射匹配，
   限定在**最大可配对数**的可行解上，再按字典序比较三级目标：
   1. 按严重等级由高到低（`severity` 数值升序）依次最大化按时履约数；
   2. 最小化总逾期天数；
   3. 按义务号升序排列所用告知号（未配对位置排在所有告知号之后，
      等价于逐位贪心取最小可用告知号）。
4. **审计例外**：双角色在快照时点均已签署，且义务到期日落入
   有效闭开区间 `[start, min(end, revoke_on))`，类别相同，方可免除
   （状态 `EXEMPT`）。撤销在生效日即截断；截断后 `start ≥ 右端`
   则区间消失。多条同时适用取编号字典序最小者。
5. **归档快照**：已归档义务以 `archived_on` 为快照时点，归档之后的
   补签与撤销都不改变结论；新告知一律不能作用于已归档义务
   （原因码 `ARCHIVED_NOTICE_BARRED`）。未归档义务以输入数据中的
   最晚日期为当前时点。
6. **未履约原因码**：`NO_ELIGIBLE_NOTICE`（无合格告知）、
   `CONTENTION_LOST`（有合格告知但争用落败）、
   `ARCHIVED_NOTICE_BARRED`（归档阻断）。

## verify(plan) 复核

`verify(ctx, plan)` 独立重算并返回 `VerifyReport(ok, violations, checked)`，
检查五类问题：

| 违规码 | 检查内容 |
| --- | --- |
| `SAME_NOTICE_REUSE` | 同一条告知是否被多个义务复用 |
| `NOTICE_ELIGIBILITY` | 分支/事项一致性、发送日不早于创建日、归档阻断、按时/逾期状态 |
| `SIGNATURE_COVERAGE` | 双角色签字覆盖、闭开区间与撤销截断、类别一致 |
| `OBLIGATION_COVERAGE` | 条目完整、无重复无遗漏 |
| `PRIORITY_EVIDENCE` | 重新穷举，核对最大配对数与三级字典序目标、例外适用结论 |

## 验收场景（fixtures.py）

| 场景 | 覆盖点 |
| --- | --- |
| `H_holiday_boundary` | 周末+连续假期使到期日从 12 日翻转到 14 日，越过例外 `[12,14)` 闭开边界 |
| `R_revocation_archive` | 撤销同日截断、归档后撤销不影响快照、归档时单签不免、归档阻断新告知 |
| `C_cross_allocation` | 两条告知交叉分配才能双按时；朴素按告知号顺序分配次优 |
| `P_severity_priority` | 严重等级高的义务优先取得按时告知 |
| `Q_min_overdue` | 按时数持平时最小化总逾期天数（1 天 vs 2 天） |
| `T_lex_tiebreak` | 前两级持平时按义务号排列告知号的字典序兜底 |
| `L_layered_holidays` | 全局假期层与受理地假期层叠加计工作日 |

`ExhaustiveCrossCheckTests` 用独立编写的第二份穷举实现（不调用
`adjudicate` 的分配代码），对每个不超过 4 对义务/告知的场景重新求解，
校对优化目标与例外结论完全一致。
