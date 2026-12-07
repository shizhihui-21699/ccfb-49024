"""应用服务：对外门面，串起仓储、时钟、冻结策略与聚合规则。

线程安全：服务层用一把可重入锁串行化同一进程内的所有写操作；
跨进程部署时应换成数据库行锁/乐观锁（聚合已带 event_seq，可直接做乐观并发）。
"""

import threading
from decimal import Decimal
from typing import Any

from .clock import Clock, SystemClock
from .enums import ConditionType, FreezeReason, FundChannel
from .errors import TransactionNotFoundError
from .freeze_policy import (
    FreezePolicy,
    FreezePolicyRegistry,
    RetainAllPolicy,
)
from .repository import InMemoryRepository, TransactionRepository
from .transaction import Transaction, TransactionView


class EscrowService:
    def __init__(
        self,
        repository: TransactionRepository | None = None,
        clock: Clock | None = None,
        policy_registry: FreezePolicyRegistry | None = None,
    ):
        self.repo = repository or InMemoryRepository()
        self.clock = clock or SystemClock()
        self.policies = policy_registry or FreezePolicyRegistry(default=RetainAllPolicy())
        self._lock = threading.RLock()
        self._id_counter = 0

    # ------------------------------------------------------------------ #
    # 监管员配置冻结策略（"边界由监管员自己定"的入口）
    # ------------------------------------------------------------------ #
    def register_freeze_policy(self, reason: FreezeReason, policy: FreezePolicy) -> None:
        with self._lock:
            self.policies.register(reason, policy)

    def set_default_freeze_policy(self, policy: FreezePolicy) -> None:
        with self._lock:
            self.policies.set_default(policy)

    # ------------------------------------------------------------------ #
    # 开户
    # ------------------------------------------------------------------ #
    def open_transaction(
        self,
        seller_account: str,
        escrow_amount: Decimal | str | int,
        loan_amount: Decimal | str | int | None = None,
        tx_id: str | None = None,
    ) -> str:
        with self._lock:
            if tx_id is None:
                self._id_counter += 1
                tx_id = f"TX{self.clock.now().strftime('%Y%m%d')}-{self._id_counter:04d}"
            tx = Transaction(
                tx_id=tx_id,
                seller_account=seller_account,
                escrow_amount=Decimal(str(escrow_amount)),
                loan_amount=Decimal(str(loan_amount)) if loan_amount is not None else None,
                created_at=self.clock.now(),
            )
            tx._record(
                "transaction_opened",
                {
                    "seller_account": seller_account,
                    "escrow_amount": str(tx.escrow_amount),
                    "loan_amount": str(tx.loan_amount) if tx.loan_amount is not None else None,
                },
                self.clock.now(),
            )
            self.repo.save(tx)
            return tx_id

    # ------------------------------------------------------------------ #
    # 条件确认 / 撤销
    # ------------------------------------------------------------------ #
    def confirm_condition(
        self,
        tx_id: str,
        condition: ConditionType,
        authority: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            tx = self._load(tx_id)
            event = tx.confirm_condition(condition, self.clock.now(), authority)
            self.repo.save(tx)
            return {"event_id": event.event_id, "epoch": tx.epoch}

    def revoke_condition(
        self, tx_id: str, condition: ConditionType, reason: str
    ) -> dict[str, Any]:
        with self._lock:
            tx = self._load(tx_id)
            event = tx.revoke_condition(condition, self.clock.now(), reason)
            self.repo.save(tx)
            return {"event_id": event.event_id, "new_epoch": tx.epoch}

    # ------------------------------------------------------------------ #
    # 冻结 / 解冻
    # ------------------------------------------------------------------ #
    def freeze_account(
        self,
        tx_id: str,
        reason: FreezeReason,
        case_no: str | None = None,
        detail: str = "",
        policy: FreezePolicy | None = None,
    ) -> dict[str, Any]:
        """冻结卖方账户。

        policy 可针对本次冻结单独指定（监管员临机裁量）；
        不传则按冻结原因从策略注册表取，注册表也没有则走兜底策略。
        """
        with self._lock:
            tx = self._load(tx_id)
            chosen = policy or self.policies.policy_for(reason)
            ctx = tx.build_freeze_context(reason, self.clock.now(), case_no, detail)
            decision = chosen.decide(ctx)
            event = tx.freeze_account(
                reason, self.clock.now(), case_no, detail, decision
            )
            self.repo.save(tx)
            return {
                "event_id": event.event_id,
                "policy_action": decision.action.value,
                "policy_note": decision.note,
                "retained": [c.value for c in decision.retained],
            }

    def unfreeze_account(self, tx_id: str, note: str = "") -> dict[str, Any]:
        with self._lock:
            tx = self._load(tx_id)
            event = tx.unfreeze_account(self.clock.now(), note)
            self.repo.save(tx)
            return {"event_id": event.event_id, "epoch": tx.epoch}

    # ------------------------------------------------------------------ #
    # 放款
    # ------------------------------------------------------------------ #
    def release_funds(self, tx_id: str, channel: FundChannel) -> dict[str, Any]:
        with self._lock:
            tx = self._load(tx_id)
            event = tx.release(channel, self.clock.now())
            self.repo.save(tx)
            return {"event_id": event.event_id, "channel": channel.value}

    # ------------------------------------------------------------------ #
    # 查询
    # ------------------------------------------------------------------ #
    def get_view(self, tx_id: str) -> TransactionView:
        with self._lock:
            return self._load(tx_id).view()

    def can_release(self, tx_id: str, channel: FundChannel) -> tuple[bool, list[str], str | None]:
        with self._lock:
            tx = self._load(tx_id)
            ok, missing, detail = tx.can_release(channel)
            return ok, [c.value for c in missing], detail

    def get_event_log(self, tx_id: str) -> list[dict[str, Any]]:
        with self._lock:
            return [e.to_dict() for e in self._load(tx_id).events]

    def _load(self, tx_id: str) -> Transaction:
        try:
            return self.repo.get(tx_id)
        except KeyError:
            raise TransactionNotFoundError(tx_id) from None
