"""合成内存夹具。

所有场景均为 2026 年 1 月内的自建数据，单场景跨度不超过 40 天、
义务不超过 8 项、告知不超过 8 条，不做放大压测。

场景一览：
  H  连续假期导致到期日越过例外闭开边界（边界翻转）
  R  撤销同日截断 + 归档签字快照 + 归档阻断新告知
  C  两条告知交叉分配（朴素按号分配次优）
  P  严重等级优先：先保高严重等级按时
  Q  按时数持平下最小化总逾期天数
  T  全部持平下按义务号排列告知号的字典序兜底
  L  分层假期（全局层叠加受理地层）与周末
"""

from __future__ import annotations

from datetime import date

from .ledger import (
    AuditException,
    LedgerContext,
    Notice,
    Obligation,
    Signature,
    WorkOrder,
)


def d(day: int) -> date:
    """2026 年 1 月的简写构造器。"""
    return date(2026, 1, day)


def _sig(role: str, day: int) -> Signature:
    return Signature(role=role, signed_on=d(day))


# ---------------------------------------------------------------------------
# 场景 H：连续假期导致例外边界翻转
# ---------------------------------------------------------------------------
def build_holiday_boundary() -> LedgerContext:
    wo = WorkOrder(id="H-WO", loc="HB", created=d(5))  # 2026-01-05 周一
    obs = (
        # 偏移 5 个工作日：6,7,8,9 之后遇周末(10,11)与连续假期(12,13)，
        # 第 5 个工作日落到 14 日 —— 到期日从 12 日翻转到 14 日。
        Obligation("H-01", "H-WO", "B1", "M1", "SAFE", 1, d(5), 5),
        Obligation("H-02", "H-WO", "B1", "M2", "DOC", 2, d(5), 5),
    )
    exceptions = (
        # 闭开 [12, 14) 只含 12、13 两日：翻转后的到期日 14 日不在其中
        AuditException(
            "EX-H1", "SAFE", d(12), d(14),
            (_sig("R1", 5), _sig("R2", 5)),
        ),
        # [14, 16) 覆盖 14 日到期的 SAFE 义务
        AuditException(
            "EX-H2", "SAFE", d(14), d(16),
            (_sig("R1", 5), _sig("R2", 5)),
        ),
    )
    return LedgerContext(
        work_orders=(wo,),
        obligations=obs,
        notices=(),
        exceptions=exceptions,
        holidays={None: frozenset(), "HB": frozenset({d(12), d(13)})},
    )


# ---------------------------------------------------------------------------
# 场景 R：撤销同日、归档快照、归档阻断新告知
# ---------------------------------------------------------------------------
def build_revocation_archive() -> LedgerContext:
    wo = WorkOrder(id="R-WO", loc="RB", created=d(5))
    obs = (
        Obligation("R-01", "R-WO", "B1", "M1", "FIRE", 1, d(5), 5),  #  due 12
        Obligation("R-02", "R-WO", "B1", "M1", "FIRE_A", 1, d(5), 6,
                   archived_on=d(13)),                                 #  due 13
        Obligation("R-03", "R-WO", "B1", "M1", "AIR", 2, d(5), 7,
                   archived_on=d(14)),                                 #  due 14
        Obligation("R-04", "R-WO", "B1", "M1", "AIR", 2, d(5), 8),    #  due 15
        Obligation("R-05", "R-WO", "B1", "M2", "MATCH", 2, d(5), 9),  #  due 16
    )
    notices = (
        # R-03 已归档 -> 阻断；R-01 与 R-04 争用本告知，两者均无法按时，
        # 字典序下 R-01 取得，逾期 4 天履约
        Notice("N-R1", "B1", "M1", d(16)),
    )
    exceptions = (
        # 撤销生效日 = 区间起点：同日截断后区间为空，R-01 不得免除
        AuditException(
            "EX-R1", "FIRE", d(12), d(20),
            (_sig("R1", 6), _sig("R2", 6)), revoke_on=d(12),
        ),
        # 撤销日 15 晚于 R-02 归档日 13：归档快照不受之后撤销影响
        AuditException(
            "EX-R2", "FIRE_A", d(12), d(20),
            (_sig("R1", 6), _sig("R2", 6)), revoke_on=d(15),
        ),
        # R-03 归档(14)时只有 R1 签字，R2 在 15 日才签 —— 归档结果不免除
        AuditException(
            "EX-R3", "AIR", d(12), d(20),
            (_sig("R1", 10), _sig("R2", 15)),
        ),
        # R-05 未归档，到当前时点双签齐备，16 日到期可免除
        AuditException(
            "EX-R4", "MATCH", d(12), d(20),
            (_sig("R1", 10), _sig("R2", 15)),
        ),
    )
    return LedgerContext(
        work_orders=(wo,),
        obligations=obs,
        notices=notices,
        exceptions=exceptions,
        holidays={None: frozenset()},
    )


# ---------------------------------------------------------------------------
# 场景 C：两条告知交叉分配
# ---------------------------------------------------------------------------
def build_cross_allocation() -> LedgerContext:
    wo1 = WorkOrder("C-WO1", "CB", d(5))
    wo2 = WorkOrder("C-WO2", "CB", d(5))
    obs = (
        Obligation("C-01", "C-WO1", "B1", "M1", "FIRE", 1, d(5), 5),  # due 12
        Obligation("C-02", "C-WO1", "B1", "M1", "FIRE", 2, d(5), 7),  # due 14
        Obligation("C-03", "C-WO2", "B2", "M2", "DOC", 1, d(5), 5),   # due 12
        # 事项 M3：不属于 M1 争用组，没有任何合格告知
        Obligation("C-04", "C-WO2", "B1", "M3", "DOC", 2, d(5), 8),   # due 15
    )
    notices = (
        Notice("N-C1", "B1", "M1", d(13)),
        Notice("N-C2", "B1", "M1", d(11)),
        Notice("N-C3", "B2", "M2", d(13)),
    )
    return LedgerContext(
        work_orders=(wo1, wo2),
        obligations=obs,
        notices=notices,
        exceptions=(),
        holidays={None: frozenset()},
    )


# ---------------------------------------------------------------------------
# 场景 P：严重等级优先级
# ---------------------------------------------------------------------------
def build_severity_priority() -> LedgerContext:
    wo = WorkOrder("P-WO", "PB", d(5))
    obs = (
        Obligation("P-01", "P-WO", "B1", "M1", "FIRE", 1, d(5), 5),  # due 12
        Obligation("P-02", "P-WO", "B1", "M1", "FIRE", 2, d(5), 5),  # due 12
    )
    notices = (
        Notice("N-P1", "B1", "M1", d(12)),  # 按时
        Notice("N-P2", "B1", "M1", d(13)),  # 逾期 1 天
    )
    return LedgerContext(
        work_orders=(wo,),
        obligations=obs,
        notices=notices,
        exceptions=(),
        holidays={None: frozenset()},
    )


# ---------------------------------------------------------------------------
# 场景 Q：按时数持平时最小化总逾期天数
# ---------------------------------------------------------------------------
def build_min_overdue() -> LedgerContext:
    wo = WorkOrder("Q-WO", "QB", d(5))
    obs = (
        Obligation("Q-01", "Q-WO", "B1", "M1", "FIRE", 1, d(5), 5),  # due 12
        Obligation("Q-02", "Q-WO", "B1", "M1", "FIRE", 1, d(5), 6),  # due 13
    )
    notices = (
        Notice("N-Q1", "B1", "M1", d(10)),  # 对两项均按时
        Notice("N-Q2", "B1", "M1", d(14)),  # 对两项均逾期
    )
    # 两种配对都只有 1 项按时：
    #   Q-01<-N-Q1, Q-02<-N-Q2 逾期合计 1
    #   Q-01<-N-Q2, Q-02<-N-Q1 逾期合计 2
    return LedgerContext(
        work_orders=(wo,),
        obligations=obs,
        notices=notices,
        exceptions=(),
        holidays={None: frozenset()},
    )


# ---------------------------------------------------------------------------
# 场景 T：字典序兜底（按义务号排列所用告知号）
# ---------------------------------------------------------------------------
def build_lex_tiebreak() -> LedgerContext:
    wo = WorkOrder("T-WO", "TB", d(5))
    obs = (
        Obligation("T-01", "T-WO", "B1", "M1", "FIRE", 1, d(5), 5),  # due 12
        Obligation("T-02", "T-WO", "B1", "M1", "FIRE", 1, d(5), 6),  # due 13
    )
    notices = (
        Notice("N-T1", "B1", "M1", d(15)),
        Notice("N-T2", "B1", "M1", d(16)),
    )
    # 两种配对都是 0 按时、逾期合计 6 天；字典序取
    # (T-01->N-T1, T-02->N-T2)。
    return LedgerContext(
        work_orders=(wo,),
        obligations=obs,
        notices=notices,
        exceptions=(),
        holidays={None: frozenset()},
    )


# ---------------------------------------------------------------------------
# 场景 L：分层假期（全局层 + 受理地层）
# ---------------------------------------------------------------------------
def build_layered_holidays() -> LedgerContext:
    wo = WorkOrder("L-WO", "LC", d(5))
    obs = (
        # 偏移 2：6 日全局假期、7 日受理地假期，工作日为 8、9 日 -> due 9
        Obligation("L-01", "L-WO", "B1", "M1", "DOC", 1, d(5), 2),
    )
    return LedgerContext(
        work_orders=(wo,),
        obligations=obs,
        notices=(),
        exceptions=(),
        holidays={None: frozenset({d(6)}), "LC": frozenset({d(7)})},
    )


def build_all_scenarios() -> dict[str, LedgerContext]:
    """返回全部命名场景（测试与示例共用）。"""
    return {
        "H_holiday_boundary": build_holiday_boundary(),
        "R_revocation_archive": build_revocation_archive(),
        "C_cross_allocation": build_cross_allocation(),
        "P_severity_priority": build_severity_priority(),
        "Q_min_overdue": build_min_overdue(),
        "T_lex_tiebreak": build_lex_tiebreak(),
        "L_layered_holidays": build_layered_holidays(),
    }
