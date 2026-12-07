"""监管解封服务的规则测试。

运行：python -m unittest discover -s tests -v
"""

import tempfile
import unittest
from datetime import datetime
from decimal import Decimal

from escrow import (
    AccountFrozenError,
    CallablePolicy,
    ChannelAlreadyReleasedError,
    ConditionAlreadyConfirmedError,
    ConditionLockedByReleaseError,
    ConditionNotConfirmedError,
    ConditionType,
    ControlledClock,
    EscrowService,
    FreezeAction,
    FreezeContext,
    FreezeDecision,
    FreezeReason,
    FundChannel,
    HandoverBeforeTransferError,
    InMemoryRepository,
    JsonFileRepository,
    NotFrozenError,
    ReleaseConditionsNotMetError,
    ResetAllPolicy,
    RetainAllPolicy,
    RetainPartialPolicy,
    Transaction,
)

TRANSFER, TAX, HANDOVER = ConditionType.TRANSFER, ConditionType.TAX, ConditionType.HANDOVER
ESCROW, LOAN = FundChannel.ESCROW, FundChannel.LOAN


class EscrowTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = ControlledClock()
        self.svc = EscrowService(
            repository=InMemoryRepository(),
            clock=self.clock,
        )
        self.tx = self.svc.open_transaction(
            seller_account="6222-0001",
            escrow_amount=Decimal("1200000"),
            loan_amount=Decimal("2800000"),
            tx_id="TX-0001",
        )

    def confirm_all_three(self) -> None:
        self.svc.confirm_condition(self.tx, TRANSFER, "不动产登记中心")
        self.clock.advance(days=1)
        self.svc.confirm_condition(self.tx, TAX, "税务局")
        self.clock.advance(days=1)
        self.svc.confirm_condition(self.tx, HANDOVER, "物业管家")

    # ---------------------------------------------------------------- #
    # 1.  happy path：三条件齐备，监管首付放行
    # ---------------------------------------------------------------- #
    def test_happy_path_escrow_release(self) -> None:
        self.confirm_all_three()
        ok, missing, _ = self.svc.can_release(self.tx, ESCROW)
        self.assertTrue(ok)
        self.assertEqual(missing, [])

        self.svc.release_funds(self.tx, ESCROW)
        view = self.svc.get_view(self.tx)
        self.assertTrue(view.is_released(ESCROW))
        self.assertFalse(view.is_released(LOAN))

    # ---------------------------------------------------------------- #
    # 2.  交割必须在过户之后：先交割直接拒绝
    # ---------------------------------------------------------------- #
    def test_handover_before_transfer_rejected(self) -> None:
        with self.assertRaises(HandoverBeforeTransferError):
            self.svc.confirm_condition(self.tx, HANDOVER, "物业管家")

        # 过户完成后，交割才被受理
        self.svc.confirm_condition(self.tx, TRANSFER)
        self.clock.advance(days=2)
        self.svc.confirm_condition(self.tx, HANDOVER)
        self.assertTrue(
            self.svc.get_view(self.tx).conditions[HANDOVER.value]["confirmed"]
        )

    # ---------------------------------------------------------------- #
    # 3.  贷款是另一路款项：只要过户+完税即可放，不需要交割
    # ---------------------------------------------------------------- #
    def test_loan_releases_with_two_conditions(self) -> None:
        self.svc.confirm_condition(self.tx, TRANSFER)
        self.clock.advance(days=1)
        self.svc.confirm_condition(self.tx, TAX)

        # 此时监管首付还不能放（缺交割）
        ok, missing, _ = self.svc.can_release(self.tx, ESCROW)
        self.assertFalse(ok)
        self.assertEqual(missing, [HANDOVER.value])

        # 贷款可以放
        self.svc.release_funds(self.tx, LOAN)
        self.assertTrue(self.svc.get_view(self.tx).is_released(LOAN))

    def test_loan_blocked_when_transfer_missing(self) -> None:
        self.svc.confirm_condition(self.tx, TAX)
        with self.assertRaises(ReleaseConditionsNotMetError):
            self.svc.release_funds(self.tx, LOAN)

    # ---------------------------------------------------------------- #
    # 4.  撤销 => 整条链重新走（epoch +1，所有条件打回）
    # ---------------------------------------------------------------- #
    def test_revoke_resets_whole_chain(self) -> None:
        self.confirm_all_three()
        self.assertEqual(self.svc.get_view(self.tx).epoch, 1)

        result = self.svc.revoke_condition(self.tx, TAX, "完税凭证被税务复核撤销")
        self.assertEqual(result["new_epoch"], 2)

        view = self.svc.get_view(self.tx)
        self.assertEqual(view.epoch, 2)
        for c in ConditionType:
            self.assertFalse(view.conditions[c.value]["confirmed"])

        # 新代次里任何款项都放不出来，必须整条链重走
        ok, missing, _ = self.svc.can_release(self.tx, ESCROW)
        self.assertFalse(ok)
        self.assertEqual(set(missing), {c.value for c in ConditionType})

        # 重走一遍后才能放款
        self.confirm_all_three()
        self.svc.release_funds(self.tx, ESCROW)
        self.assertTrue(self.svc.get_view(self.tx).is_released(ESCROW))

    def test_revoke_unconfirmed_raises(self) -> None:
        with self.assertRaises(ConditionNotConfirmedError):
            self.svc.revoke_condition(self.tx, TRANSFER, "误操作")

    # ---------------------------------------------------------------- #
    # 5.  已放出款项依赖的条件不能撤销（钱出去了，只能走争议/追偿）
    # ---------------------------------------------------------------- #
    def test_revoke_locked_after_loan_release(self) -> None:
        self.svc.confirm_condition(self.tx, TRANSFER)
        self.clock.advance(days=1)
        self.svc.confirm_condition(self.tx, TAX)
        self.svc.release_funds(self.tx, LOAN)

        with self.assertRaises(ConditionLockedByReleaseError) as ctx:
            self.svc.revoke_condition(self.tx, TRANSFER, "过户被异议登记")
        self.assertIn("买方贷款", ctx.exception.released_channels)

    def test_revoke_locked_after_escrow_release(self) -> None:
        self.confirm_all_three()
        self.svc.release_funds(self.tx, ESCROW)
        with self.assertRaises(ConditionLockedByReleaseError):
            self.svc.revoke_condition(self.tx, HANDOVER, "交割有纠纷")

    # ---------------------------------------------------------------- #
    # 6.  冻结拦截放款；解冻后按策略处置
    # ---------------------------------------------------------------- #
    def test_freeze_blocks_release_and_retain_all(self) -> None:
        self.confirm_all_three()
        self.svc.freeze_account(
            self.tx, FreezeReason.JUDICIAL, case_no="(2026)沪01执123号",
            detail="卖方涉诉", policy=RetainAllPolicy(),
        )

        view = self.svc.get_view(self.tx)
        self.assertTrue(view.frozen)
        with self.assertRaises(AccountFrozenError):
            self.svc.release_funds(self.tx, ESCROW)

        # 解冻：全保留策略 => 代次不变、条件都在，立即可以放款
        self.svc.unfreeze_account(self.tx, "法院解封裁定送达")
        view = self.svc.get_view(self.tx)
        self.assertFalse(view.frozen)
        self.assertEqual(view.epoch, 1)
        for c in ConditionType:
            self.assertTrue(view.conditions[c.value]["confirmed"])
        self.svc.release_funds(self.tx, ESCROW)
        self.assertTrue(self.svc.get_view(self.tx).is_released(ESCROW))

    def test_freeze_reset_all_policy(self) -> None:
        self.confirm_all_three()
        self.svc.freeze_account(
            self.tx, FreezeReason.PRESERVATION, detail="债权人申请保全",
            policy=ResetAllPolicy(),
        )
        result = self.svc.unfreeze_account(self.tx)
        self.assertEqual(result["epoch"], 2)

        view = self.svc.get_view(self.tx)
        self.assertEqual(view.epoch, 2)
        for c in ConditionType:
            self.assertFalse(view.conditions[c.value]["confirmed"])

    def test_freeze_retain_partial_policy(self) -> None:
        self.confirm_all_three()
        policy = RetainPartialPolicy(
            retained=(TRANSFER, TAX),
            note="官方机构出具的过户/完税结果保留，交割需重新办理",
        )
        self.svc.freeze_account(
            self.tx, FreezeReason.JUDICIAL, detail="卖方另案被执行", policy=policy
        )
        self.svc.unfreeze_account(self.tx)

        view = self.svc.get_view(self.tx)
        self.assertEqual(view.epoch, 2)
        self.assertTrue(view.conditions[TRANSFER.value]["confirmed"])
        self.assertTrue(view.conditions[TAX.value]["confirmed"])
        self.assertFalse(view.conditions[HANDOVER.value]["confirmed"])

        # 过户在当前代次仍确认 => 重新交割可以直接办，办完即可放首付
        self.clock.advance(days=1)
        self.svc.confirm_condition(self.tx, HANDOVER)
        self.svc.release_funds(self.tx, ESCROW)
        self.assertTrue(self.svc.get_view(self.tx).is_released(ESCROW))

    def test_revoke_during_freeze_is_blocked(self) -> None:
        self.confirm_all_three()
        self.svc.freeze_account(self.tx, FreezeReason.JUDICIAL, policy=RetainAllPolicy())
        with self.assertRaises(AccountFrozenError):
            self.svc.revoke_condition(self.tx, TAX, "冻结期间想撤销")

    def test_unfreeze_without_freeze_raises(self) -> None:
        with self.assertRaises(NotFrozenError):
            self.svc.unfreeze_account(self.tx)

    def test_repeated_freeze_is_idempotent(self) -> None:
        self.svc.freeze_account(self.tx, FreezeReason.JUDICIAL, policy=RetainAllPolicy())
        # 同一账户又收到一份协助冻结通知：不覆盖原处置决定
        self.svc.freeze_account(self.tx, FreezeReason.JUDICIAL, policy=ResetAllPolicy())
        self.svc.unfreeze_account(self.tx)
        # 第一次的 retain_all 生效，代次不变
        self.assertEqual(self.svc.get_view(self.tx).epoch, 1)

    # ---------------------------------------------------------------- #
    # 7.  策略注册表：监管员按冻结原因配置边界
    # ---------------------------------------------------------------- #
    def test_policy_registry_by_reason(self) -> None:
        self.svc.register_freeze_policy(FreezeReason.JUDICIAL, ResetAllPolicy())
        self.svc.register_freeze_policy(FreezeReason.ADMINISTRATIVE, RetainAllPolicy())

        self.confirm_all_three()
        info = self.svc.freeze_account(self.tx, FreezeReason.JUDICIAL)
        self.assertEqual(info["policy_action"], FreezeAction.RESET_ALL.value)
        self.svc.unfreeze_account(self.tx)
        self.assertEqual(self.svc.get_view(self.tx).epoch, 2)

    def test_callable_policy_custom_boundary(self) -> None:
        # 监管员自定义：有案号的司法冻结重走，无案号的协冻全保留
        def my_rule(ctx: FreezeContext) -> FreezeDecision:
            if ctx.reason is FreezeReason.JUDICIAL and ctx.case_no:
                return FreezeDecision(
                    FreezeAction.RESET_ALL, note="有案号司法冻结，重新核验全链"
                )
            return FreezeDecision(FreezeAction.RETAIN_ALL, note="无案号协冻，条件保留")

        self.svc.set_default_freeze_policy(CallablePolicy(my_rule))
        self.confirm_all_three()

        self.svc.freeze_account(self.tx, FreezeReason.JUDICIAL)  # 无案号
        self.svc.unfreeze_account(self.tx)
        self.assertEqual(self.svc.get_view(self.tx).epoch, 1)

        self.svc.freeze_account(self.tx, FreezeReason.JUDICIAL, case_no="(2026)执99号")
        self.svc.unfreeze_account(self.tx)
        self.assertEqual(self.svc.get_view(self.tx).epoch, 2)

    # ---------------------------------------------------------------- #
    # 8.  放款层防御：被篡改/历史倒挂的数据（交割早于过户）放款时再拦一次
    # ---------------------------------------------------------------- #
    def test_release_level_handover_timing_guard(self) -> None:
        tx = Transaction(
            tx_id="TX-RAW",
            seller_account="acct",
            escrow_amount=Decimal("100"),
            loan_amount=None,
            created_at=self.clock.now(),
        )
        tx.confirm_condition(TRANSFER, datetime(2026, 3, 2, 10, 0))
        tx.confirm_condition(TAX, datetime(2026, 3, 2, 11, 0))
        # 绕过正常入口构造一条倒挂的交割确认（模拟历史迁移/手工补录脏数据）
        handover = tx.conditions[HANDOVER]
        handover.confirmed = True
        handover.epoch = tx.epoch
        handover.confirmed_at = datetime(2026, 3, 1, 10, 0)

        ok, missing, detail = tx.can_release(ESCROW)
        self.assertFalse(ok)
        self.assertEqual(missing, [HANDOVER])
        self.assertIn("过户", detail)
        with self.assertRaises(ReleaseConditionsNotMetError):
            tx.release(ESCROW, self.clock.now())

    # ---------------------------------------------------------------- #
    # 9.  重复确认 / 重复放款
    # ---------------------------------------------------------------- #
    def test_duplicate_confirm_and_release_rejected(self) -> None:
        self.svc.confirm_condition(self.tx, TRANSFER)
        with self.assertRaises(ConditionAlreadyConfirmedError):
            self.svc.confirm_condition(self.tx, TRANSFER)

        self.clock.advance(days=1)
        self.svc.confirm_condition(self.tx, TAX)
        self.clock.advance(days=1)
        self.svc.confirm_condition(self.tx, HANDOVER)
        self.svc.release_funds(self.tx, ESCROW)
        with self.assertRaises(ChannelAlreadyReleasedError):
            self.svc.release_funds(self.tx, ESCROW)

    # ---------------------------------------------------------------- #
    # 10. 集成场景：贷款先放 → 冻结重走 → 已放贷款不受影响，首付重走后再放
    # ---------------------------------------------------------------- #
    def test_integration_loan_then_freeze_reset_then_escrow(self) -> None:
        self.svc.confirm_condition(self.tx, TRANSFER)
        self.clock.advance(days=1)
        self.svc.confirm_condition(self.tx, TAX)
        self.svc.release_funds(self.tx, LOAN)  # 贷款先到位

        self.clock.advance(days=1)
        self.svc.confirm_condition(self.tx, HANDOVER)

        # 卖方账户被冻结，监管员决定整条链重走
        self.svc.freeze_account(
            self.tx, FreezeReason.JUDICIAL, case_no="(2026)执55号",
            policy=ResetAllPolicy(),
        )
        with self.assertRaises(AccountFrozenError):
            self.svc.release_funds(self.tx, ESCROW)
        self.svc.unfreeze_account(self.tx)

        view = self.svc.get_view(self.tx)
        self.assertEqual(view.epoch, 2)
        # 已放出的贷款不受链重置影响
        self.assertTrue(view.is_released(LOAN))
        for c in ConditionType:
            self.assertFalse(view.conditions[c.value]["confirmed"])

        # 整条链重走（贷款已放，过户/完税的撤销会被锁，所以这里是重新确认而非撤销）
        self.confirm_all_three()
        self.svc.release_funds(self.tx, ESCROW)
        view = self.svc.get_view(self.tx)
        self.assertTrue(view.is_released(ESCROW))
        self.assertTrue(view.is_released(LOAN))

        # 审计事件链完整，关键事件都在
        types = [e["event_type"] for e in self.svc.get_event_log(self.tx)]
        for expected in (
            "transaction_opened", "condition_confirmed", "funds_released",
            "account_frozen", "account_unfrozen",
        ):
            self.assertIn(expected, types)

    # ---------------------------------------------------------------- #
    # 11. JSON 文件仓储持久化与恢复
    # ---------------------------------------------------------------- #
    def test_json_repository_roundtrip(self) -> None:
        self.confirm_all_three()
        self.svc.release_funds(self.tx, LOAN)

        with tempfile.TemporaryDirectory() as tmp:
            repo = JsonFileRepository(tmp)
            tx = self.svc.repo.get(self.tx)
            repo.save(tx)

            restored = repo.get(self.tx)
            self.assertEqual(restored.epoch, tx.epoch)
            self.assertEqual(restored.released, tx.released)
            self.assertEqual(
                restored.conditions[TRANSFER].confirmed_at,
                tx.conditions[TRANSFER].confirmed_at,
            )
            self.assertEqual(len(restored.events), len(tx.events))

            # 恢复后的聚合仍可继续业务：放首付
            svc2 = EscrowService(repository=repo, clock=self.clock)
            svc2.release_funds(self.tx, ESCROW)
            self.assertTrue(svc2.get_view(self.tx).is_released(ESCROW))

            self.assertEqual(repo.list_ids(), [self.tx])

    # ---------------------------------------------------------------- #
    # 12. 回归：持久化快照不能推进事件序号（曾出现 save 一次跳一个 ID）
    # ---------------------------------------------------------------- #
    def test_save_does_not_advance_event_sequence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = JsonFileRepository(tmp)
            svc = EscrowService(repository=repo, clock=self.clock)
            tx_id = svc.open_transaction("acct-x", Decimal("100"), tx_id="TX-SEQ")
            svc.confirm_condition(tx_id, TRANSFER)  # E0002
            svc.confirm_condition(tx_id, TAX)       # E0003
            # 多次保存
            for _ in range(3):
                repo.save(repo.get(tx_id))
            svc.confirm_condition(tx_id, HANDOVER)  # 必须是 E0004，不能跳号
            last_event = svc.get_event_log(tx_id)[-1]
            self.assertEqual(last_event["event_id"], "TX-SEQ-E0004")

    # ---------------------------------------------------------------- #
    # 13. 回归：部分保留策略遇到"没有任何已确认条件"时退化为全重走，不崩
    # ---------------------------------------------------------------- #
    def test_partial_policy_with_no_confirmed_conditions(self) -> None:
        # 开单后立刻被冻结，一个条件都还没确认
        self.svc.freeze_account(
            self.tx, FreezeReason.PRESERVATION,
            policy=RetainPartialPolicy(retained=(TRANSFER, TAX)),
        )
        info = self.svc.unfreeze_account(self.tx)
        self.assertEqual(info["epoch"], 2)  # 退化生效：代次推进，全链重走
        view = self.svc.get_view(self.tx)
        for c in ConditionType:
            self.assertFalse(view.conditions[c.value]["confirmed"])


if __name__ == "__main__":
    unittest.main()
