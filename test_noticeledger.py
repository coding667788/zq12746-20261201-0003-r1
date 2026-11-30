"""noticeledger 的 unittest 测试。

直接运行：
    python -m unittest -v test_noticeledger

全部用例在单一前台进程内同步操作内存夹具；无网络、并行、子进程、
临时文件与权限变更。穷举校对仅用于不超过 4 对义务/告知的场景。
"""

from __future__ import annotations

import unittest
from dataclasses import replace
from datetime import date

from noticeledger import (
    AuditException,
    LedgerContext,
    LedgerPlan,
    Notice,
    Obligation,
    Signature,
    WorkOrder,
    add_workdays,
    adjudicate,
    applicable_exception,
    due_date,
    eligible_notices,
    verify,
)
from noticeledger.fixtures import build_all_scenarios, d
from noticeledger.ledger import _enumerate_matchings


# ---------------------------------------------------------------------------
# 独立穷举：不依赖 adjudicate 的分配逻辑，重新实现一遍用于交叉校对
# ---------------------------------------------------------------------------


def _brute_force(ctx: LedgerContext) -> tuple[dict[str, str], set[str]]:
    """返回 (最优义务->告知分配, 被例外免除的义务号集合)。"""
    dues = {ob.id: due_date(ctx, ob) for ob in ctx.obligations}
    exempt = {
        ob.id
        for ob in ctx.obligations
        if applicable_exception(ctx, ob, dues[ob.id]) is not None
    }
    contestable = [
        ob for ob in ctx.obligations
        if ob.id not in exempt and ob.archived_on is None
    ]
    notice_index = {n.id: n for n in ctx.notices}
    eligibility: dict[str, list[str]] = {}
    for ob in contestable:
        usable, blocked = eligible_notices(ctx, ob)
        assert not blocked  # 未归档义务不应出现归档阻断
        eligibility[ob.id] = [n.id for n in usable]

    matchings = _enumerate_matchings(contestable, eligibility, notice_index)
    max_card = max((len(m) for m in matchings), default=0)
    feasible = [m for m in matchings if len(m) == max_card]

    severity_order = sorted({ob.severity for ob in contestable})
    obligation_order = [ob.id for ob in sorted(contestable, key=lambda o: o.id)]
    severities = {ob.id: ob.severity for ob in contestable}

    def key(matching: dict[str, str]):
        on_time = {sev: 0 for sev in severity_order}
        overdue = 0
        for ob_id, nid in matching.items():
            n = notice_index[nid]
            if n.issued <= dues[ob_id]:
                on_time[severities[ob_id]] += 1
            else:
                overdue += (n.issued - dues[ob_id]).days
        return (
            tuple(-on_time[sev] for sev in severity_order),
            overdue,
            tuple((0, matching[ob_id]) if ob_id in matching else (1,)
                  for ob_id in obligation_order),
        )

    best = min(feasible, key=key, default={})
    return best, exempt


class WorkingDayTests(unittest.TestCase):
    def test_offset_zero_returns_base(self):
        self.assertEqual(add_workdays(d(5), 0, set()), d(5))
        # 零偏移时即使基准日是周末也直接返回
        self.assertEqual(add_workdays(d(10), 0, set()), d(10))  # 2026-01-10 周六

    def test_weekends_are_skipped(self):
        # 周一 1/5 起两个工作日 -> 1/7（周三）
        self.assertEqual(add_workdays(d(5), 2, set()), d(7))
        # 周五 1/9 起一个工作日 -> 1/12（跳过周六周日）
        self.assertEqual(add_workdays(d(9), 1, set()), d(12))

    def test_layered_holidays_global_plus_local(self):
        ctx = build_all_scenarios()["L_layered_holidays"]
        ob = ctx.obligations[0]
        # 6 日全局假期、7 日受理地假期：偏移 2 -> 9 日
        self.assertEqual(due_date(ctx, ob), d(9))

    def test_consecutive_holidays_push_due_across_exception_edge(self):
        """验收点：连续假期使到期日从 12 日翻转到 14 日。"""
        ctx = build_all_scenarios()["H_holiday_boundary"]
        h01, h02 = ctx.obligations
        self.assertEqual(due_date(ctx, h01), d(14))
        self.assertEqual(due_date(ctx, h02), d(14))


class ExceptionRuleTests(unittest.TestCase):
    def test_closed_open_interval_and_category_filter(self):
        ctx = build_all_scenarios()["H_holiday_boundary"]
        plan = adjudicate(ctx)
        by_id = {e.obligation_id: e for e in plan.entries}
        # 14 日到期：EX-H1 的 [12,14) 不含 14；EX-H2 的 [14,16) 覆盖
        self.assertEqual(by_id["H-01"].status, "EXEMPT")
        self.assertEqual(by_id["H-01"].applied_exception_id, "EX-H2")
        # 例外仅免除同一类别：DOC 义务不被 SAFE 例外免除
        self.assertEqual(by_id["H-02"].status, "UNFULFILLED")
        self.assertIsNone(by_id["H-02"].applied_exception_id)
        self.assertEqual(by_id["H-02"].reason_code, "NO_ELIGIBLE_NOTICE")

    def test_revocation_truncates_on_effective_day(self):
        ctx = build_all_scenarios()["R_revocation_archive"]
        plan = adjudicate(ctx)
        by_id = {e.obligation_id: e for e in plan.entries}
        # 撤销生效日=区间起点，同日截断后区间为空：无任何例外适用
        self.assertIsNone(applicable_exception(
            ctx, ctx.obligations[0], by_id["R-01"].due))
        # R-01 仅靠逾期告知履约，而不是靠例外免除
        self.assertIsNone(by_id["R-01"].applied_exception_id)
        self.assertEqual(by_id["R-01"].status, "FULFILLED_LATE")
        # 撤销日 15 晚于归档日 13：归档快照仍免除
        self.assertEqual(by_id["R-02"].status, "EXEMPT")
        self.assertEqual(by_id["R-02"].applied_exception_id, "EX-R2")

    def test_revoked_exception_alone_leaves_obligation_unfulfilled(self):
        """无告知时，同日撤销的例外不能产生免除。"""
        ctx = LedgerContext(
            work_orders=(WorkOrder("W", "LC", d(5)),),
            obligations=(Obligation("O1", "W", "B1", "M1", "FIRE", 1, d(5), 5),),
            notices=(),
            exceptions=(AuditException(
                "EX1", "FIRE", d(12), d(20),
                (Signature("R1", d(6)), Signature("R2", d(6))),
                revoke_on=d(12),
            ),),
            holidays={None: frozenset()},
        )
        plan = adjudicate(ctx)
        self.assertEqual(plan.entries[0].status, "UNFULFILLED")
        self.assertIsNone(plan.entries[0].applied_exception_id)

    def test_archive_signature_snapshot_and_late_signature(self):
        ctx = build_all_scenarios()["R_revocation_archive"]
        plan = adjudicate(ctx)
        by_id = {e.obligation_id: e for e in plan.entries}
        # 归档(14)时只有 R1 签字：不免除；同事项告知被归档阻断
        self.assertEqual(by_id["R-03"].status, "UNFULFILLED")
        self.assertEqual(by_id["R-03"].reason_code,
                         "ARCHIVED_NOTICE_BARRED")
        # 未归档义务到当前时点双签齐备，可免除
        self.assertEqual(by_id["R-05"].status, "EXEMPT")
        self.assertEqual(by_id["R-05"].applied_exception_id, "EX-R4")

    def test_notice_cannot_apply_to_archived_but_works_when_open(self):
        ctx = build_all_scenarios()["R_revocation_archive"]
        r03 = next(o for o in ctx.obligations if o.id == "R-03")  # 已归档
        r04 = next(o for o in ctx.obligations if o.id == "R-04")  # 未归档
        usable_r03, blocked_r03 = eligible_notices(ctx, r03)
        usable_r04, blocked_r04 = eligible_notices(ctx, r04)
        self.assertEqual(usable_r03, [])
        self.assertEqual([n.id for n in blocked_r03], ["N-R1"])
        self.assertEqual([n.id for n in usable_r04], ["N-R1"])
        self.assertEqual(blocked_r04, [])
        # R-01 取得唯一告知：两项都无法按时，按字典序 R-01 占用，逾期 4 天
        plan = adjudicate(ctx)
        by_id = {e.obligation_id: e for e in plan.entries}
        self.assertEqual(by_id["R-01"].status, "FULFILLED_LATE")
        self.assertEqual(by_id["R-01"].applied_notice_id, "N-R1")
        # R-04 虽争用落败，但属 AIR 类，到当前时点双签齐备，由 EX-R3 免除
        self.assertEqual(by_id["R-04"].status, "EXEMPT")
        self.assertEqual(by_id["R-04"].applied_exception_id, "EX-R3")

    def test_single_role_signature_is_not_enough(self):
        ctx = LedgerContext(
            work_orders=(WorkOrder("W", "LC", d(5)),),
            obligations=(Obligation("O1", "W", "B1", "M1", "X", 1, d(5), 3),),
            notices=(),
            exceptions=(AuditException(
                "EX1", "X", d(6), d(20), (Signature("R1", d(6)),),
            ),),
            holidays={None: frozenset()},
        )
        plan = adjudicate(ctx)
        self.assertEqual(plan.entries[0].status, "UNFULFILLED")
        self.assertIsNone(plan.entries[0].applied_exception_id)


class AllocationRuleTests(unittest.TestCase):
    def test_cross_allocation_beats_naive_notice_order(self):
        """验收点：两条告知交叉分配才能双按时。"""
        ctx = build_all_scenarios()["C_cross_allocation"]
        plan = adjudicate(ctx)
        by_id = {e.obligation_id: e for e in plan.entries}
        # C-01(due12) <- N-C2(11)、C-02(due14) <- N-C1(13)，两项均按时
        self.assertEqual(by_id["C-01"].applied_notice_id, "N-C2")
        self.assertEqual(by_id["C-01"].status, "FULFILLED_ON_TIME")
        self.assertEqual(by_id["C-02"].applied_notice_id, "N-C1")
        self.assertEqual(by_id["C-02"].status, "FULFILLED_ON_TIME")
        # C-03 是 B2/M2 组唯一义务，取得 N-C3，发送 13 日晚于到期 12 日
        self.assertEqual(by_id["C-03"].applied_notice_id, "N-C3")
        self.assertEqual(by_id["C-03"].status, "FULFILLED_LATE")
        # C-04 事项 M3，没有任何同事项告知
        self.assertEqual(by_id["C-04"].status, "UNFULFILLED")
        self.assertEqual(by_id["C-04"].reason_code, "NO_ELIGIBLE_NOTICE")

    def test_severity_priority_protects_high_severity(self):
        ctx = build_all_scenarios()["P_severity_priority"]
        plan = adjudicate(ctx)
        by_id = {e.obligation_id: e for e in plan.entries}
        # 严重度 1 的 P-01 取得按时告知 N-P1；P-02 逾期
        self.assertEqual(by_id["P-01"].applied_notice_id, "N-P1")
        self.assertEqual(by_id["P-01"].status, "FULFILLED_ON_TIME")
        self.assertEqual(by_id["P-02"].applied_notice_id, "N-P2")
        self.assertEqual(by_id["P-02"].status, "FULFILLED_LATE")

    def test_minimize_total_overdue_when_on_time_tied(self):
        ctx = build_all_scenarios()["Q_min_overdue"]
        plan = adjudicate(ctx)
        by_id = {e.obligation_id: e for e in plan.entries}
        # 两种配对都只有 1 项按时；取逾期合计 1 天的方案
        self.assertEqual(by_id["Q-01"].applied_notice_id, "N-Q1")
        self.assertEqual(by_id["Q-02"].applied_notice_id, "N-Q2")
        evidence = plan.evidence["groups"]["B1|M1"]
        self.assertEqual(evidence["feasible_max_cardinality"], 2)
        self.assertEqual(evidence["winning_key"][1], 1)

    def test_lex_tiebreak_by_obligation_order(self):
        ctx = build_all_scenarios()["T_lex_tiebreak"]
        plan = adjudicate(ctx)
        by_id = {e.obligation_id: e for e in plan.entries}
        self.assertEqual(by_id["T-01"].applied_notice_id, "N-T1")
        self.assertEqual(by_id["T-02"].applied_notice_id, "N-T2")
        for e in plan.entries:
            self.assertEqual(e.status, "FULFILLED_LATE")

    def test_branch_isolation_for_same_work_order(self):
        ctx = LedgerContext(
            work_orders=(WorkOrder("W", "LC", d(5)),),
            obligations=(
                Obligation("O1", "W", "B1", "M1", "X", 1, d(5), 2),
                Obligation("O2", "W", "B2", "M1", "X", 1, d(5), 2),
            ),
            notices=(Notice("N1", "B2", "M1", d(6)),),
            exceptions=(),
            holidays={None: frozenset()},
        )
        plan = adjudicate(ctx)
        by_id = {e.obligation_id: e for e in plan.entries}
        self.assertIsNone(by_id["O1"].applied_notice_id)       # 分支不符
        self.assertEqual(by_id["O2"].applied_notice_id, "N1")

    def test_notice_on_creation_day_is_eligible_and_on_time(self):
        ctx = LedgerContext(
            work_orders=(WorkOrder("W", "LC", d(5)),),
            obligations=(Obligation("O1", "W", "B1", "M1", "X", 1, d(5), 2),),
            notices=(Notice("N1", "B1", "M1", d(5)),),
            exceptions=(),
            holidays={None: frozenset()},
        )
        plan = adjudicate(ctx)
        self.assertEqual(plan.entries[0].applied_notice_id, "N1")
        self.assertEqual(plan.entries[0].status, "FULFILLED_ON_TIME")

    def test_contention_lost_is_reported_for_unpaired_eligible(self):
        """两项义务争一条告知：落败方有合格告知但未配对，标记争用落败。"""
        ctx = LedgerContext(
            work_orders=(WorkOrder("W", "LC", d(5)),),
            obligations=(
                Obligation("O1", "W", "B1", "M1", "X", 1, d(5), 4),
                Obligation("O2", "W", "B1", "M1", "X", 1, d(5), 5),
            ),
            notices=(Notice("N1", "B1", "M1", d(8)),),
            exceptions=(),
            holidays={None: frozenset()},
        )
        plan = adjudicate(ctx)
        by_id = {e.obligation_id: e for e in plan.entries}
        self.assertEqual(by_id["O1"].applied_notice_id, "N1")
        self.assertEqual(by_id["O2"].status, "UNFULFILLED")
        self.assertEqual(by_id["O2"].reason_code, "CONTENTION_LOST")
        # 最大配对数为 1 的证据
        self.assertEqual(
            plan.evidence["groups"]["B1|M1"]["feasible_max_cardinality"], 1)


class VerifyTests(unittest.TestCase):
    def test_verify_accepts_all_fixture_plans(self):
        for name, ctx in build_all_scenarios().items():
            with self.subTest(scenario=name):
                report = verify(ctx, adjudicate(ctx))
                self.assertTrue(report.ok, [v.detail for v in report.violations])

    def test_verify_detects_reused_notice(self):
        ctx = build_all_scenarios()["C_cross_allocation"]
        plan = adjudicate(ctx)
        entries = list(plan.entries)
        for i, e in enumerate(entries):
            if e.obligation_id == "C-04":
                entries[i] = replace(e, applied_notice_id="N-C1",
                                     status="FULFILLED_LATE")
        report = verify(ctx, LedgerPlan(tuple(entries), plan.evidence))
        self.assertFalse(report.ok)
        self.assertIn("SAME_NOTICE_REUSE",
                      [v.code for v in report.violations])

    def test_verify_detects_signature_gap_and_interval_miss(self):
        ctx = LedgerContext(
            work_orders=(WorkOrder("W", "LC", d(5)),),
            obligations=(Obligation("O1", "W", "B1", "M1", "X", 1, d(5), 3),),
            notices=(),
            exceptions=(AuditException(
                "EX1", "X", d(6), d(8), (Signature("R1", d(6)),),
            ),),
            holidays={None: frozenset()},
        )
        honest = adjudicate(ctx)
        self.assertEqual(honest.entries[0].status, "UNFULFILLED")
        # 伪造一条适用例外的条目
        fake = replace(honest.entries[0], status="EXEMPT",
                       applied_exception_id="EX1", reason_code="EXEMPT")
        report = verify(ctx, LedgerPlan((fake,), honest.evidence))
        codes = {v.code for v in report.violations}
        self.assertIn("SIGNATURE_COVERAGE", codes)

    def test_verify_detects_notice_on_archived(self):
        ctx = build_all_scenarios()["R_revocation_archive"]
        plan = adjudicate(ctx)
        entries = list(plan.entries)
        for i, e in enumerate(entries):
            if e.obligation_id == "R-03":
                # R-03 已归档：新告知不能作用于归档结果
                entries[i] = replace(e, applied_notice_id="N-R1",
                                     status="FULFILLED_LATE",
                                     reason_code="LATE")
        report = verify(ctx, LedgerPlan(tuple(entries), plan.evidence))
        self.assertFalse(report.ok)
        self.assertIn("NOTICE_ELIGIBILITY",
                      [v.code for v in report.violations])

    def test_verify_detects_priority_tampering(self):
        ctx = build_all_scenarios()["P_severity_priority"]
        plan = adjudicate(ctx)
        entries = []
        for e in plan.entries:
            if e.obligation_id == "P-01":
                entries.append(replace(
                    e, applied_notice_id="N-P2", status="FULFILLED_LATE",
                    reason_code="LATE"))
            elif e.obligation_id == "P-02":
                entries.append(replace(
                    e, applied_notice_id="N-P1", status="FULFILLED_ON_TIME",
                    reason_code="ON_TIME"))
            else:
                entries.append(e)
        report = verify(ctx, LedgerPlan(tuple(entries), plan.evidence))
        self.assertFalse(report.ok)
        self.assertIn("PRIORITY_EVIDENCE",
                      [v.code for v in report.violations])

    def test_verify_detects_missing_entry(self):
        ctx = build_all_scenarios()["P_severity_priority"]
        plan = adjudicate(ctx)
        short = LedgerPlan(plan.entries[:1], plan.evidence)
        report = verify(ctx, short)
        self.assertFalse(report.ok)
        self.assertIn("OBLIGATION_COVERAGE",
                      [v.code for v in report.violations])


class ExhaustiveCrossCheckTests(unittest.TestCase):
    """用至多 4 对的独立穷举校对每个场景的优化目标。"""

    def test_brute_force_matches_adjudicate(self):
        for name, ctx in build_all_scenarios().items():
            with self.subTest(scenario=name):
                # 题面约束：穷举算例不超过 4 对
                self.assertLessEqual(
                    sum(1 for ob in ctx.obligations
                        if applicable_exception(
                            ctx, ob, due_date(ctx, ob)) is None),
                    4,
                )
                self.assertLessEqual(len(ctx.notices), 4)
                best, exempt = _brute_force(ctx)
                plan = adjudicate(ctx)
                plan_map = {
                    e.obligation_id: e.applied_notice_id
                    for e in plan.entries
                    if e.applied_notice_id is not None
                }
                self.assertEqual(plan_map, best)
                self.assertEqual(
                    {e.obligation_id for e in plan.entries
                     if e.applied_exception_id is not None},
                    exempt,
                )

    def test_evidence_records_candidate_counts(self):
        ctx = build_all_scenarios()["C_cross_allocation"]
        plan = adjudicate(ctx)
        evidence = plan.evidence["groups"]["B1|M1"]
        # 2 义务 x 2 合格告知：1(空配) + 4(单配) + 2(双配) = 7 种匹配
        self.assertEqual(evidence["candidate_matchings"], 7)
        self.assertEqual(evidence["feasible_max_cardinality"], 2)
        self.assertEqual(evidence["feasible_matchings"], 2)


class FixtureCapTests(unittest.TestCase):
    def test_fixtures_respect_caps(self):
        for name, ctx in build_all_scenarios().items():
            with self.subTest(scenario=name):
                self.assertLessEqual(len(ctx.obligations), 8)
                self.assertLessEqual(len(ctx.notices), 8)
                all_days = [
                    *(w.created for w in ctx.work_orders),
                    *(ob.created for ob in ctx.obligations),
                    *(n.issued for n in ctx.notices),
                    *(x for layer in ctx.holidays.values() for x in layer),
                ]
                self.assertLessEqual((max(all_days) - min(all_days)).days, 40)

    def test_context_rejects_oversized_fixture(self):
        wo = WorkOrder("W", "LC", d(5))
        obs = tuple(
            Obligation(f"O{i}", "W", "B1", "M1", "X", 1, d(5), 1)
            for i in range(9)
        )
        with self.assertRaises(ValueError):
            LedgerContext(
                work_orders=(wo,), obligations=obs, notices=(),
                exceptions=(), holidays={None: frozenset()},
            )


if __name__ == "__main__":
    unittest.main(verbosity=2)
