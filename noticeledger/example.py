"""可直接运行的同步示例：python -m noticeledger.example。

只在前台进程内遍历内存夹具并打印裁定与 verify 结果，
无网络、无子进程、无临时文件、无后台任务。
"""

from __future__ import annotations

from .fixtures import build_all_scenarios
from .ledger import LedgerContext, LedgerPlan, adjudicate, verify


def _format_plan(ctx: LedgerContext, plan: LedgerPlan) -> str:
    lines: list[str] = []
    for e in plan.entries:
        applied = e.applied_exception_id or e.applied_notice_id or "-"
        lines.append(
            f"  {e.obligation_id} 分支={e.branch} 事项={e.matter} "
            f"类别={e.category} 严重度={e.severity} "
            f"创建={e.created:%Y-%m-%d} 到期={e.due:%Y-%m-%d} "
            f"状态={e.status} 适用={applied} 原因={e.reason_code}"
        )
    lines.append("  verify: " + ("通过" if verify(ctx, plan).ok else "未通过"))
    return "\n".join(lines)


def main() -> None:
    for name, ctx in build_all_scenarios().items():
        print(f"== 场景 {name} ==")
        print(_format_plan(ctx, adjudicate(ctx)))
        print()


if __name__ == "__main__":
    main()
