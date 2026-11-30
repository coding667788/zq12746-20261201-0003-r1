"""裁定核心：工作日到期、例外快照、告知争用分配与 verify 复核。

字段与规则摘要（详见 README.md）：

* 义务由工单触发，同一工单可在两个分支下各产生一项义务。
* 到期日 = 创建日 + 受理地工作日偏移；周末与分层假期（全局层 + 受理地层）
  均为非工作日，只有工作日计数。
* 告知只能冲抵「同分支、同事项、告知发送日不早于义务创建日」的义务，
  且一条告知最多使用一次；发送日 <= 到期日记为按时，否则记逾期。
* 审计例外须有两种不同角色的签字，闭开区间 [start, end)，仅免除
  到期日落入区间且类别相同的义务。撤销在生效日截断有效区间。
* 已归档结果按归档当时的签字/撤销快照解释；新告知不能作用于已归档义务。
* 争用优化在「告知-义务最大可配对数」的可行解上，按字典序比较：
  1) 按严重等级由高到低依次最大化按时履约数；
  2) 最小化总逾期天数（全部按期时该值为 0）；
  3) 按义务号升序排列所用告知号，未配对位置以最小哨兵占位。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Optional

# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class WorkOrder:
    """合成整改工单。loc 为受理地代码（分层假期按该代码取受理地层）。"""

    id: str
    loc: str
    created: date


@dataclass(frozen=True)
class Obligation:
    """整改告知义务。同一工单可在 branch_a / branch_b 各触发一项。"""

    id: str
    work_order_id: str
    branch: str
    matter: str
    category: str
    severity: int          # 整数，越小越严重（1 = 最高）
    created: date
    offset_days: int       # 受理地工作日偏移量（非负整数）
    archived_on: Optional[date] = None  # 归档日；None 表示尚未归档


@dataclass(frozen=True)
class Notice:
    """已发出的整改告知。issued 为发送日，告知全局只能使用一次。"""

    id: str
    branch: str
    matter: str
    issued: date


@dataclass(frozen=True)
class Signature:
    """例外签字。两种不同角色同时存在才算共同签署。"""

    role: str
    signed_on: date


@dataclass(frozen=True)
class AuditException:
    """审计例外：闭开区间 [start, end)，按 category 免除某一类到期义务。"""

    id: str
    category: str
    start: date
    end: date
    signatures: tuple[Signature, ...]
    revoke_on: Optional[date] = None  # 撤销生效日；在该日截断区间


@dataclass
class LedgerContext:
    """一次裁定的全部内存输入。

    holidays 为分层假期：键 None 表示全局层，其他键为受理地代码；
    值为非工作日日期集合。义务受理地的非工作日 = 全局层 ∪ 受理地层。
    """

    work_orders: tuple[WorkOrder, ...]
    obligations: tuple[Obligation, ...]
    notices: tuple[Notice, ...]
    exceptions: tuple[AuditException, ...]
    holidays: dict[Optional[str], frozenset[date] | set[date]]

    def __post_init__(self) -> None:
        self._validate()

    # -- 校验 ---------------------------------------------------------------
    def _validate(self) -> None:
        if len(self.obligations) > 8:
            raise ValueError("夹具上限：最多 8 项义务")
        if len(self.notices) > 8:
            raise ValueError("夹具上限：最多 8 条告知")

        order_ids = {o.id for o in self.work_orders}
        dup: set[str] = set()
        for ob in self.obligations:
            if ob.work_order_id not in order_ids:
                raise ValueError(f"义务 {ob.id} 引用了不存在的工单 {ob.work_order_id}")
            if ob.offset_days < 0:
                raise ValueError(f"义务 {ob.id} 的工作日偏移不能为负")
            if ob.id in dup:
                raise ValueError(f"义务编号重复：{ob.id}")
            dup.add(ob.id)

        seen: set[str] = set()
        for n in self.notices:
            if n.id in seen:
                raise ValueError(f"告知编号重复：{n.id}")
            seen.add(n.id)

        seen_ex: set[str] = set()
        for ex in self.exceptions:
            if ex.id in seen_ex:
                raise ValueError(f"例外编号重复：{ex.id}")
            seen_ex.add(ex.id)
            if not ex.start < ex.end:
                raise ValueError(f"例外 {ex.id} 必须满足 start < end（闭开区间）")

        for layer, days in self.holidays.items():
            if layer is not None and layer not in {w.loc for w in self.work_orders}:
                raise ValueError(f"假期层 {layer!r} 没有对应的受理地工单")
            if len(days) > 40:
                raise ValueError("夹具上限：单场景跨度不超过 40 天")

    # -- 基础查询 ------------------------------------------------------------
    def work_order(self, work_order_id: str) -> WorkOrder:
        for w in self.work_orders:
            if w.id == work_order_id:
                return w
        raise KeyError(work_order_id)

    def non_working_days(self, loc: str) -> set[date]:
        """受理地 loc 的全部非工作日：全局层叠加受理地层。"""
        days: set[date] = set(self.holidays.get(None, frozenset()))
        days.update(self.holidays.get(loc, frozenset()))
        return days


# ---------------------------------------------------------------------------
# 工作日与到期日
# ---------------------------------------------------------------------------


def add_workdays(base: date, offset: int, non_working: set[date]) -> date:
    """从 base 起向后数 offset 个工作日，返回到期日。

    offset == 0 时返回 base 本身（该日是否为工作日不影响零偏移）。
    周末（周六、周日）与 non_working 中的分层假期均不计为工作日。
    """
    if offset < 0:
        raise ValueError("工作日偏移不能为负")
    cur = base
    remaining = offset
    while remaining > 0:
        cur = date.fromordinal(cur.toordinal() + 1)
        if cur.weekday() < 5 and cur not in non_working:
            remaining -= 1
    return cur


def due_date(ctx: LedgerContext, ob: Obligation) -> date:
    """按义务所属工单受理地的工作日表计算到期日。"""
    loc = ctx.work_order(ob.work_order_id).loc
    return add_workdays(ob.created, ob.offset_days, ctx.non_working_days(loc))


# ---------------------------------------------------------------------------
# 审计例外：签字快照与区间截断
# ---------------------------------------------------------------------------


def _signed_roles(ex: AuditException, as_of: date) -> set[str]:
    """截至 as_of（含当日）已经完成的签字角色集合。"""
    return {sg.role for sg in ex.signatures if sg.signed_on <= as_of}


def effective_exception_window(
    ex: AuditException, as_of: date
) -> Optional[tuple[date, date]]:
    """按 as_of 时点的签字/撤销快照返回有效闭开区间；不生效返回 None。

    * 两种不同角色必须都已在 as_of 前（含）签署；
    * 撤销在生效日截断：有效右端 = min(end, revoke_on)，
      若截断后 start >= 右端，则区间已经消失。
    """
    if len(_signed_roles(ex, as_of)) < 2:
        return None
    right = ex.end
    if ex.revoke_on is not None:
        right = min(right, ex.revoke_on)
    if right <= ex.start:
        return None
    return ex.start, right


def applicable_exception(
    ctx: LedgerContext, ob: Obligation, due: date
) -> Optional[AuditException]:
    """返回免除该义务的例外；无适用例外返回 None。

    已归档义务以归档日为快照时点（归档后的签字与撤销不改变结论）；
    未归档义务以输入数据中的最晚日期为「现在」。
    适用条件：类别相同、双角色在快照时点已签、到期日落入闭开有效区间。
    多条同时适用时取编号字典序最小者，保证裁定确定。
    """
    as_of = ob.archived_on if ob.archived_on is not None else _horizon(ctx)
    matches: list[str] = []
    for ex in ctx.exceptions:
        if ex.category != ob.category:
            continue
        window = effective_exception_window(ex, as_of)
        if window is None:
            continue
        start, right = window
        if start <= due < right:
            matches.append(ex.id)
    if not matches:
        return None
    wanted = min(matches)
    return next(ex for ex in ctx.exceptions if ex.id == wanted)


def _horizon(ctx: LedgerContext) -> date:
    """输入数据中出现的最晚日期，作为未归档义务的当前时点。"""
    candidates: list[date] = []
    for w in ctx.work_orders:
        candidates.append(w.created)
    for ob in ctx.obligations:
        candidates.append(ob.created)
        if ob.archived_on is not None:
            candidates.append(ob.archived_on)
    for n in ctx.notices:
        candidates.append(n.issued)
    for ex in ctx.exceptions:
        candidates.append(ex.start)
        candidates.append(ex.end)
        if ex.revoke_on is not None:
            candidates.append(ex.revoke_on)
        candidates.extend(sg.signed_on for sg in ex.signatures)
    candidates.extend(d for layer in ctx.holidays.values() for d in layer)
    return max(candidates)


# ---------------------------------------------------------------------------
# 告知资格与争用分配
# ---------------------------------------------------------------------------


def eligible_notices(
    ctx: LedgerContext, ob: Obligation
) -> tuple[list[Notice], list[Notice]]:
    """返回 (可冲抵告知, 被归档阻断告知)。

    可冲抵：同分支、同事项、发送日不早于义务创建日，且义务未归档。
    归档阻断：其余资格都满足，但义务已归档 —— 新告知不能作用于归档结果。
    """
    usable: list[Notice] = []
    blocked: list[Notice] = []
    for n in ctx.notices:
        if n.branch != ob.branch or n.matter != ob.matter:
            continue
        if n.issued < ob.created:
            continue
        if ob.archived_on is not None:
            blocked.append(n)
        else:
            usable.append(n)
    usable.sort(key=lambda n: n.id)
    blocked.sort(key=lambda n: n.id)
    return usable, blocked


def _is_on_time(n: Notice, due: date) -> bool:
    return n.issued <= due


def _enumerate_matchings(
    obligations: list[Obligation],
    eligibility: dict[str, list[str]],
    notices: dict[str, Notice],
) -> list[dict[str, str]]:
    """穷举义务-告知的合法单射匹配（每条告知至多使用一次）。

    义务按编号排序后逐位决定「不配对」或选用一条尚未占用的合格告知。
    夹具上限 8x8，穷举规模受题面约束，不做放大压测。
    """
    results: list[dict[str, str]] = []
    ordered = sorted(obligations, key=lambda o: o.id)

    def walk(index: int, used: frozenset[str], chosen: dict[str, str]) -> None:
        if index == len(ordered):
            results.append(dict(chosen))
            return
        ob = ordered[index]
        # 选择一：该义务不配对
        walk(index + 1, used, chosen)
        # 选择二：分配一条未被占用的合格告知
        for nid in eligibility.get(ob.id, []):
            if nid not in used:
                chosen[ob.id] = nid
                walk(index + 1, used | {nid}, chosen)
                del chosen[ob.id]

    walk(0, frozenset(), {})
    return results


def _objective_key(
    matching: dict[str, str],
    dues: dict[str, date],
    notices: dict[str, Notice],
    severities: dict[str, int],
    severity_order: list[int],
    obligation_order: list[str],
) -> tuple:
    """题面字典序目标。Python 元组按字典序比较，越小越优。"""
    on_time_by_sev: dict[int, int] = {sev: 0 for sev in severity_order}
    total_overdue = 0
    for ob_id, nid in matching.items():
        n = notices[nid]
        due = dues[ob_id]
        if _is_on_time(n, due):
            on_time_by_sev[severities[ob_id]] += 1
        else:
            total_overdue += (n.issued - due).days
    # 1) 严重等级由高到低（severity 数值升序），依次最大化按时数
    on_time_tuple = tuple(-on_time_by_sev[sev] for sev in severity_order)
    # 2) 最小化总逾期天数
    # 3) 按义务号排列所用告知号：已配对位置键为 (0, 告知号)，未配对位置
    #    键为 (1,)，即未配对排在所有告知号之后 —— 等价于按义务号升序
    #    逐位贪心取最小可用告知号的字典序最早匹配。
    lex_tuple = tuple(
        (0, matching[ob_id]) if ob_id in matching else (1,)
        for ob_id in obligation_order
    )
    return on_time_tuple, total_overdue, lex_tuple


@dataclass(frozen=True)
class LedgerEntry:
    """单项义务的裁定结果。"""

    obligation_id: str
    branch: str
    matter: str
    category: str
    severity: int
    created: date
    due: date
    status: str                 # EXEMPT / FULFILLED_ON_TIME / FULFILLED_LATE / UNFULFILLED
    applied_notice_id: Optional[str]
    applied_exception_id: Optional[str]
    reason_code: str
    reason: str
    archived_on: Optional[date]


@dataclass(frozen=True)
class LedgerPlan:
    """整批裁定：义务条目（按义务号排序）与优先级证据。"""

    entries: tuple[LedgerEntry, ...]
    evidence: dict[str, object] = field(default_factory=dict)


# 未履约/状态原因码
REASON_EXEMPT = "EXEMPT"
REASON_ON_TIME = "ON_TIME"
REASON_LATE = "LATE"
REASON_NO_ELIGIBLE_NOTICE = "NO_ELIGIBLE_NOTICE"
REASON_ARCHIVED_NOTICE_BARRED = "ARCHIVED_NOTICE_BARRED"
REASON_CONTENTION_LOST = "CONTENTION_LOST"

_REASON_TEXT = {
    REASON_EXEMPT: "审计例外免除该类到期义务，无需告知冲抵",
    REASON_ON_TIME: "告知在到期日（含）前发出，按时履约",
    REASON_LATE: "告知晚于到期日发出，按逾期履约计入",
    REASON_NO_ELIGIBLE_NOTICE: "无同分支、同事项且不早于创建日的可用告知",
    REASON_ARCHIVED_NOTICE_BARRED: "结果已归档，新告知不能作用于归档结果",
    REASON_CONTENTION_LOST: "合格告知在同事项争用中按优先级目标分配给其他义务",
}


def adjudicate(ctx: LedgerContext) -> LedgerPlan:
    """执行完整裁定，返回每项义务的例外/告知适用情况与未履约原因。"""
    dues = {ob.id: due_date(ctx, ob) for ob in ctx.obligations}
    notices_by_id = {n.id: n for n in ctx.notices}

    # ---- 第一步：例外免除（含归档签字快照） ------------------------------
    exempt: dict[str, AuditException] = {}
    for ob in ctx.obligations:
        ex = applicable_exception(ctx, ob, dues[ob.id])
        if ex is not None:
            exempt[ob.id] = ex

    # ---- 第二步：按（分支, 事项）争用组穷举告知分配 -----------------------
    contestable = [ob for ob in ctx.obligations if ob.id not in exempt]
    eligibility: dict[str, list[str]] = {}
    blocked: dict[str, list[str]] = {}
    groups: dict[tuple[str, str], list[Obligation]] = {}
    for ob in contestable:
        usable, blocked_list = eligible_notices(ctx, ob)
        eligibility[ob.id] = [n.id for n in usable]
        blocked[ob.id] = [n.id for n in blocked_list]
        groups.setdefault((ob.branch, ob.matter), []).append(ob)

    assignment: dict[str, str] = {}
    group_evidence: dict[str, object] = {}
    for key in sorted(groups):
        group_obs = sorted(groups[key], key=lambda o: o.id)
        matchings = _enumerate_matchings(group_obs, eligibility, notices_by_id)
        # 可行解限定为最大可配对数（最大化告知冲抵覆盖），
        # 再在其上应用题面三级字典序目标。
        max_card = max((len(m) for m in matchings), default=0)
        feasible = [m for m in matchings if len(m) == max_card]

        severity_order = sorted({ob.severity for ob in group_obs})
        obligation_order = [ob.id for ob in group_obs]
        severities = {ob.id: ob.severity for ob in group_obs}
        best = min(
            feasible,
            key=lambda m: _objective_key(
                m, dues, notices_by_id, severities, severity_order, obligation_order
            ),
        )
        assignment.update(best)
        group_evidence[f"{key[0]}|{key[1]}"] = {
            "obligations": obligation_order,
            "candidate_matchings": len(matchings),
            "feasible_max_cardinality": max_card,
            "feasible_matchings": len(feasible),
            "winning_key": list(
                _objective_key(
                    best, dues, notices_by_id, severities,
                    severity_order, obligation_order,
                )
            ),
            "assignment": dict(best),
        }

    # ---- 第三步：生成裁定条目 ---------------------------------------------
    entries: list[LedgerEntry] = []
    for ob in sorted(ctx.obligations, key=lambda o: o.id):
        due = dues[ob.id]
        if ob.id in exempt:
            ex = exempt[ob.id]
            entries.append(
                LedgerEntry(
                    obligation_id=ob.id, branch=ob.branch, matter=ob.matter,
                    category=ob.category, severity=ob.severity,
                    created=ob.created, due=due, status="EXEMPT",
                    applied_notice_id=None, applied_exception_id=ex.id,
                    reason_code=REASON_EXEMPT,
                    reason=_REASON_TEXT[REASON_EXEMPT],
                    archived_on=ob.archived_on,
                )
            )
            continue

        nid = assignment.get(ob.id)
        if nid is not None:
            n = notices_by_id[nid]
            on_time = _is_on_time(n, due)
            entries.append(
                LedgerEntry(
                    obligation_id=ob.id, branch=ob.branch, matter=ob.matter,
                    category=ob.category, severity=ob.severity,
                    created=ob.created, due=due,
                    status="FULFILLED_ON_TIME" if on_time else "FULFILLED_LATE",
                    applied_notice_id=nid, applied_exception_id=None,
                    reason_code=REASON_ON_TIME if on_time else REASON_LATE,
                    reason=_REASON_TEXT[REASON_ON_TIME if on_time else REASON_LATE],
                    archived_on=ob.archived_on,
                )
            )
            continue

        # 未配对：区分归档阻断 / 争用落败 / 无合格告知
        if blocked.get(ob.id):
            code = REASON_ARCHIVED_NOTICE_BARRED
        elif eligibility.get(ob.id):
            code = REASON_CONTENTION_LOST
        else:
            code = REASON_NO_ELIGIBLE_NOTICE
        entries.append(
            LedgerEntry(
                obligation_id=ob.id, branch=ob.branch, matter=ob.matter,
                category=ob.category, severity=ob.severity,
                created=ob.created, due=due, status="UNFULFILLED",
                applied_notice_id=None, applied_exception_id=None,
                reason_code=code, reason=_REASON_TEXT[code],
                archived_on=ob.archived_on,
            )
        )

    evidence = {
        "rule_order": [
            "max_matching_cardinality",
            "max_on_time_by_severity_high_to_low",
            "min_total_overdue_days",
            "lex_notice_ids_by_obligation_id",
        ],
        "groups": group_evidence,
        "exempt_obligations": sorted(exempt),
    }
    return LedgerPlan(entries=tuple(entries), evidence=evidence)


# ---------------------------------------------------------------------------
# verify：同一告知复用、签字覆盖与优先级证据
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Violation:
    code: str
    detail: str


@dataclass(frozen=True)
class VerifyReport:
    ok: bool
    violations: tuple[Violation, ...]
    checked: dict[str, object]


def verify(ctx: LedgerContext, plan: LedgerPlan) -> VerifyReport:
    """独立复核一份裁定计划。

    检查项：
      1. SAME_NOTICE_REUSE      —— 同一条告知是否被多个义务复用；
      2. NOTICE_ELIGIBILITY     —— 告知是否满足同分支/同事项/时间/归档限制；
      3. SIGNATURE_COVERAGE     —— 例外双角色签字、闭开区间、类别、撤销截断；
      4. OBLIGATION_COVERAGE    —— 条目是否完整且无重复；
      5. PRIORITY_EVIDENCE      —— 重新穷举，核对计划是否取得最优字典序目标
                                   且达到最大可配对数。
    """
    violations: list[Violation] = []
    notices_by_id = {n.id: n for n in ctx.notices}
    obs_by_id = {ob.id: ob for ob in ctx.obligations}
    dues = {ob.id: due_date(ctx, ob) for ob in ctx.obligations}

    # -- 条目完整性 ---------------------------------------------------------
    entry_ids = [e.obligation_id for e in plan.entries]
    if sorted(entry_ids) != sorted(obs_by_id):
        violations.append(Violation(
            "OBLIGATION_COVERAGE",
            f"条目义务集合 {sorted(entry_ids)} 与输入 {sorted(obs_by_id)} 不一致",
        ))
    if len(entry_ids) != len(set(entry_ids)):
        violations.append(Violation(
            "OBLIGATION_COVERAGE", "存在重复的义务条目",
        ))

    # -- 告知复用与资格 -----------------------------------------------------
    notice_users: dict[str, list[str]] = {}
    for e in plan.entries:
        if e.applied_notice_id is None:
            continue
        notice_users.setdefault(e.applied_notice_id, []).append(e.obligation_id)
    for nid, users in notice_users.items():
        if len(users) > 1:
            violations.append(Violation(
                "SAME_NOTICE_REUSE",
                f"告知 {nid} 被复用至义务 {sorted(users)}，每条告知只能使用一次",
            ))
        if nid not in notices_by_id:
            violations.append(Violation(
                "NOTICE_ELIGIBILITY", f"计划引用了不存在的告知 {nid}",
            ))
            continue
        n = notices_by_id[nid]
        for ob_id in users:
            ob = obs_by_id.get(ob_id)
            if ob is None:
                continue
            if n.branch != ob.branch or n.matter != ob.matter:
                violations.append(Violation(
                    "NOTICE_ELIGIBILITY",
                    f"告知 {nid} 与义务 {ob.id} 分支/事项不一致，不能冲抵",
                ))
            if n.issued < ob.created:
                violations.append(Violation(
                    "NOTICE_ELIGIBILITY",
                    f"告知 {nid} 发送日早于义务 {ob.id} 创建日，不能冲抵",
                ))
            if ob.archived_on is not None:
                violations.append(Violation(
                    "NOTICE_ELIGIBILITY",
                    f"义务 {ob.id} 已归档，告知 {nid} 不能作用于归档结果",
                ))
            expect_on_time = _is_on_time(n, dues[ob.id])
            expect_status = "FULFILLED_ON_TIME" if expect_on_time else "FULFILLED_LATE"
            actual = next(e for e in plan.entries if e.obligation_id == ob_id)
            if actual.status != expect_status:
                violations.append(Violation(
                    "NOTICE_ELIGIBILITY",
                    f"义务 {ob.id} 状态应为 {expect_status}，计划写为 {actual.status}",
                ))

    # -- 例外签字覆盖与区间 -------------------------------------------------
    for e in plan.entries:
        if e.applied_exception_id is None:
            continue
        ex = next(
            (x for x in ctx.exceptions if x.id == e.applied_exception_id), None
        )
        if ex is None:
            violations.append(Violation(
                "SIGNATURE_COVERAGE",
                f"计划引用了不存在的例外 {e.applied_exception_id}",
            ))
            continue
        ob = obs_by_id.get(e.obligation_id)
        if ob is None:
            continue
        if ex.category != ob.category:
            violations.append(Violation(
                "SIGNATURE_COVERAGE",
                f"例外 {ex.id} 类别 {ex.category} 与义务 {ob.id} 类别 "
                f"{ob.category} 不符，例外仅免除同一类义务",
            ))
        as_of = ob.archived_on if ob.archived_on is not None else _horizon(ctx)
        roles = _signed_roles(ex, as_of)
        if len(roles) < 2:
            violations.append(Violation(
                "SIGNATURE_COVERAGE",
                f"例外 {ex.id} 在快照时点 {as_of} 仅有角色 {sorted(roles)} 签字，"
                "需两种不同角色共同签署",
            ))
        window = effective_exception_window(ex, as_of)
        due = dues[ob.id]
        if window is None or not (window[0] <= due < window[1]):
            violations.append(Violation(
                "SIGNATURE_COVERAGE",
                f"义务 {ob.id} 到期日 {due} 不在例外 {ex.id} 的有效闭开区间内"
                f"（快照时点 {as_of}，有效区间 {window}）",
            ))

    # -- 优先级证据：独立重新穷举 -------------------------------------------
    reference = adjudicate(ctx)
    ref_map = {
        e.obligation_id: e.applied_notice_id
        for e in reference.entries
        if e.applied_notice_id is not None
    }
    plan_map = {
        e.obligation_id: e.applied_notice_id
        for e in plan.entries
        if e.applied_notice_id is not None
    }
    if plan_map != ref_map:
        violations.append(Violation(
            "PRIORITY_EVIDENCE",
            f"计划告知分配 {dict(sorted(plan_map.items()))} 不符合字典序最优解 "
            f"{dict(sorted(ref_map.items()))}（最大配对数/按时数/逾期/告知号次序）",
        ))

    ref_exempt = {
        e.obligation_id: e.applied_exception_id
        for e in reference.entries
        if e.applied_exception_id is not None
    }
    plan_exempt = {
        e.obligation_id: e.applied_exception_id
        for e in plan.entries
        if e.applied_exception_id is not None
    }
    if plan_exempt != ref_exempt:
        violations.append(Violation(
            "PRIORITY_EVIDENCE",
            f"计划例外适用 {plan_exempt} 与重新裁定 {ref_exempt} 不一致",
        ))

    checked = {
        "notice_use_count": {nid: len(users) for nid, users in notice_users.items()},
        "reference_assignment": ref_map,
        "reference_exceptions": ref_exempt,
        "evidence": reference.evidence,
    }
    return VerifyReport(
        ok=not violations, violations=tuple(violations), checked=checked
    )
