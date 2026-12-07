"""端到端演示：覆盖正常解封、贷款另路放款、撤销重走、冻结三种分情况处置。

运行：python3 examples/demo.py
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from decimal import Decimal

from escrow import (
    CallablePolicy,
    ConditionType,
    ControlledClock,
    EscrowService,
    FreezeAction,
    FreezeContext,
    FreezeDecision,
    FreezeReason,
    FundChannel,
    InMemoryRepository,
    ResetAllPolicy,
    RetainAllPolicy,
    RetainPartialPolicy,
)

T = ConditionType
F = FundChannel


def banner(title: str) -> None:
    print("\n" + "=" * 72)
    print(f"  {title}")
    print("=" * 72)


def show(svc: EscrowService, tx_id: str) -> None:
    v = svc.get_view(tx_id)
    print(f"  链代次 epoch={v.epoch} | 冻结={v.frozen} | 已放款项={list(v.released) or '无'}")
    for key, info in v.conditions.items():
        mark = "✓" if info["confirmed"] else "·"
        at = info["confirmed_at"] or ""
        print(f"    [{mark}] {key:<24} {at}")


def main() -> None:
    clock = ControlledClock()
    svc = EscrowService(InMemoryRepository(), clock=clock)

    # 监管员配置冻结边界：司法冻结重走，行政协冻全保留，保全默认部分保留
    svc.register_freeze_policy(FreezeReason.JUDICIAL, ResetAllPolicy())
    svc.register_freeze_policy(FreezeReason.ADMINISTRATIVE, RetainAllPolicy())
    svc.set_default_freeze_policy(
        RetainPartialPolicy(retained=(T.TRANSFER, T.TAX))
    )

    # ---------------------------------------------------------------- #
    banner("场景一：正常流程 —— 三条件齐备后监管首付解封")
    tx1 = svc.open_transaction("6222-8899", Decimal("1200000"), Decimal("2800000"))
    print(f"  开单 {tx1}：首付 120 万进监管账户，贷款 280 万走另路")
    svc.confirm_condition(tx1, T.TRANSFER, "不动产登记中心")
    clock.advance(days=1)
    svc.confirm_condition(tx1, T.TAX, "税务局")
    clock.advance(days=1)
    svc.confirm_condition(tx1, T.HANDOVER, "物业公司")
    svc.release_funds(tx1, F.ESCROW)
    show(svc, tx1)
    print("  => 监管首付已解封划付卖方")

    # ---------------------------------------------------------------- #
    banner("场景二：买方贷款只需前两项，且先于首付释放")
    tx2 = svc.open_transaction("6222-7766", Decimal("800000"), Decimal("3200000"))
    svc.confirm_condition(tx2, T.TRANSFER, "不动产登记中心")
    clock.advance(days=1)
    svc.confirm_condition(tx2, T.TAX, "税务局")
    svc.release_funds(tx2, F.LOAN)
    print("  贷款放款校验：", svc.can_release(tx2, F.LOAN)[0])
    print("  首付放款校验（缺交割）：", svc.can_release(tx2, F.ESCROW))
    clock.advance(days=1)
    svc.confirm_condition(tx2, T.HANDOVER, "物业公司")
    svc.release_funds(tx2, F.ESCROW)
    show(svc, tx2)

    # ---------------------------------------------------------------- #
    banner("场景三：解封前完税条件被撤销 —— 整条链重新走")
    tx3 = svc.open_transaction("6222-5544", Decimal("1000000"), Decimal("2000000"))
    svc.confirm_condition(tx3, T.TRANSFER)
    clock.advance(days=1)
    svc.confirm_condition(tx3, T.TAX)
    clock.advance(days=1)
    svc.confirm_condition(tx3, T.HANDOVER)
    print("  撤销前：")
    show(svc, tx3)
    svc.revoke_condition(tx3, T.TAX, "税务复核发现税单瑕疵，撤销完税确认")
    print("  撤销后：")
    show(svc, tx3)
    print("  => epoch 已推进，旧代次确认全部失效，三项必须重新办理")

    # ---------------------------------------------------------------- #
    banner("场景四：法院冻结（司法原因）—— 监管员边界：整条链重走")
    tx4 = svc.open_transaction("6222-3322", Decimal("1500000"), Decimal("3000000"))
    svc.confirm_condition(tx4, T.TRANSFER)
    clock.advance(days=1)
    svc.confirm_condition(tx4, T.TAX)
    clock.advance(days=1)
    svc.confirm_condition(tx4, T.HANDOVER)
    info = svc.freeze_account(
        tx4, FreezeReason.JUDICIAL, case_no="(2026)沪01执123号",
        detail="卖方作为另案被执行人",
    )
    print(f"  策略裁定：{info['policy_action']} —— {info['policy_note']}")
    print("  冻结期间尝试放款会被拦截（AccountFrozenError）")
    svc.unfreeze_account(tx4, "法院解封裁定送达")
    show(svc, tx4)

    # ---------------------------------------------------------------- #
    banner("场景五：行政协助冻结 —— 监管员边界：条件全保留")
    tx5 = svc.open_transaction("6222-1100", Decimal("900000"), None)
    svc.confirm_condition(tx5, T.TRANSFER)
    clock.advance(days=1)
    svc.confirm_condition(tx5, T.TAX)
    clock.advance(days=1)
    svc.confirm_condition(tx5, T.HANDOVER)
    svc.freeze_account(tx5, FreezeReason.ADMINISTRATIVE, detail="市监局协冻")
    svc.unfreeze_account(tx5, "协冻期满解除")
    show(svc, tx5)
    svc.release_funds(tx5, F.ESCROW)
    print("  => 条件全部保留，解冻后直接解封，无需重走")

    # ---------------------------------------------------------------- #
    banner("场景六：监管员临时自定义边界（CallablePolicy）")
    tx6 = svc.open_transaction("6222-9988", Decimal("600000"), Decimal("1400000"))
    svc.confirm_condition(tx6, T.TRANSFER)
    clock.advance(days=1)
    svc.confirm_condition(tx6, T.TAX)

    def only_keep_transfer(ctx: FreezeContext) -> FreezeDecision:
        return FreezeDecision(
            FreezeAction.RETAIN_PARTIAL,
            retained=(T.TRANSFER,),
            note="本案监管员意见：仅过户登记可采信，完税与交割重办",
        )

    svc.freeze_account(
        tx6, FreezeReason.OTHER, detail="监管员发起的风险核查",
        policy=CallablePolicy(only_keep_transfer),
    )
    svc.unfreeze_account(tx6)
    show(svc, tx6)

    # ---------------------------------------------------------------- #
    banner("审计事件链（以场景四为例）")
    for e in svc.get_event_log(tx4):
        print(f"  {e['occurred_at']}  {e['event_id']}  {e['event_type']}  {e['payload']}")


if __name__ == "__main__":
    main()
