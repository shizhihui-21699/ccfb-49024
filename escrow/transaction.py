"""交易聚合根：监管解封的全部业务规则都收敛在这一个类里。

关键机制——链代次 epoch：
  每一次"整条链重新走"（条件撤销、或冻结策略决定重走）都会让 epoch +1，
  条件确认记录上带着确认时的 epoch；只有当前代次的确认才算数。
  这样旧代次的材料天然失效，不需要物理删除历史（审计链完整保留）。
"""

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any

from .enums import ConditionType, FreezeReason, FundChannel
from .errors import (
    AccountFrozenError,
    ChannelAlreadyReleasedError,
    ConditionAlreadyConfirmedError,
    ConditionLockedByReleaseError,
    ConditionNotConfirmedError,
    HandoverBeforeTransferError,
    NotFrozenError,
    ReleaseConditionsNotMetError,
)
from .events import DomainEvent
from .freeze_policy import FreezeAction, FreezeContext, FreezeDecision

# 两路款项各自要求的条件：
# 监管首付 = 三项全齐；买方贷款 = 只要前两项（贷款走另一条放款路）。
CHANNEL_REQUIREMENTS: dict[FundChannel, tuple[ConditionType, ...]] = {
    FundChannel.ESCROW: (
        ConditionType.TRANSFER,
        ConditionType.TAX,
        ConditionType.HANDOVER,
    ),
    FundChannel.LOAN: (
        ConditionType.TRANSFER,
        ConditionType.TAX,
    ),
}


@dataclass
class ConditionState:
    condition: ConditionType
    confirmed: bool = False
    epoch: int | None = None
    confirmed_at: datetime | None = None
    authority: str | None = None  # 出具确认的机构/经办人


@dataclass
class FreezeState:
    reason: FreezeReason
    case_no: str | None
    detail: str
    frozen_at: datetime
    decision: FreezeDecision | None = None  # 冻结当时监管员策略给出的处置


class Transaction:
    def __init__(
        self,
        tx_id: str,
        seller_account: str,
        escrow_amount: Decimal,
        loan_amount: Decimal | None,
        created_at: datetime,
    ):
        self.tx_id = tx_id
        self.seller_account = seller_account
        self.escrow_amount = Decimal(escrow_amount)
        self.loan_amount = Decimal(loan_amount) if loan_amount is not None else None
        self.epoch = 1
        self.conditions: dict[ConditionType, ConditionState] = {
            c: ConditionState(condition=c) for c in ConditionType
        }
        self.released: dict[FundChannel, datetime] = {}
        self.freeze: FreezeState | None = None
        self.events: list[DomainEvent] = []
        self.created_at = created_at
        self._last_seq = 0

    # ------------------------------------------------------------------ #
    # 事件与内部工具
    # ------------------------------------------------------------------ #
    def _record(self, event_type: str, payload: dict[str, Any], at: datetime) -> DomainEvent:
        self._last_seq += 1
        event = DomainEvent(
            event_id=f"{self.tx_id}-E{self._last_seq:04d}",
            tx_id=self.tx_id,
            event_type=event_type,
            occurred_at=at,
            payload=payload,
        )
        self.events.append(event)
        return event

    def _confirmed_in_epoch(self, c: ConditionType) -> bool:
        st = self.conditions[c]
        return st.confirmed and st.epoch == self.epoch

    def confirmed_now(self) -> tuple[ConditionType, ...]:
        return tuple(c for c in ConditionType if self._confirmed_in_epoch(c))

    def released_channels(self) -> tuple[str, ...]:
        return tuple(ch.value for ch in self.released)

    # ------------------------------------------------------------------ #
    # 条件确认
    # ------------------------------------------------------------------ #
    def confirm_condition(
        self,
        condition: ConditionType,
        at: datetime,
        authority: str | None = None,
    ) -> DomainEvent:
        # 时序硬规则：物业交割确认必须在过户登记之后，先于过户的交割一律不认。
        if condition is ConditionType.HANDOVER:
            transfer = self.conditions[ConditionType.TRANSFER]
            if not (transfer.confirmed and transfer.epoch == self.epoch):
                raise HandoverBeforeTransferError(
                    "物业交割确认时过户登记尚未在当前链代次完成；"
                    "交割必须在过户之后办理，本次确认不算数"
                )

        st = self.conditions[condition]
        if st.confirmed and st.epoch == self.epoch:
            raise ConditionAlreadyConfirmedError(condition.value, self.epoch)

        st.confirmed = True
        st.epoch = self.epoch
        st.confirmed_at = at
        st.authority = authority
        return self._record(
            "condition_confirmed",
            {
                "condition": condition.value,
                "epoch": self.epoch,
                "authority": authority,
            },
            at,
        )

    # ------------------------------------------------------------------ #
    # 条件撤销：解封前任何一项被撤销 => 整条链重新走
    # ------------------------------------------------------------------ #
    def revoke_condition(self, condition: ConditionType, at: datetime, reason: str) -> DomainEvent:
        if self.freeze is not None:
            # 冻结期间司法处置优先，链的变动暂停，解冻后再受理，避免状态竞争。
            raise AccountFrozenError(
                self.tx_id, self.freeze.reason.label, action="条件撤销"
            )

        st = self.conditions[condition]
        if not (st.confirmed and st.epoch == self.epoch):
            raise ConditionNotConfirmedError(condition.value)

        # 已释放款项依赖的条件不能撤销——钱已经出去了，撤销不能回溯事实。
        locked_by = [
            ch.label
            for ch in self.released
            if condition in CHANNEL_REQUIREMENTS[ch]
        ]
        if locked_by:
            raise ConditionLockedByReleaseError(condition.value, locked_by)

        self._hard_reset()
        return self._record(
            "condition_revoked",
            {
                "condition": condition.value,
                "reason": reason,
                "new_epoch": self.epoch,
            },
            at,
        )

    def _hard_reset(self, retain: tuple[ConditionType, ...] = ()) -> None:
        """链代次 +1，未列入保留白名单的条件全部打回未确认。"""
        self.epoch += 1
        for c, st in self.conditions.items():
            if c in retain and st.confirmed and st.epoch == self.epoch - 1:
                st.epoch = self.epoch  # 保留：把确认迁移到新代次
            else:
                st.confirmed = False
                st.epoch = None
                st.confirmed_at = None
                st.authority = None

    # ------------------------------------------------------------------ #
    # 法院冻结 / 解冻
    # ------------------------------------------------------------------ #
    def freeze_account(
        self,
        reason: FreezeReason,
        at: datetime,
        case_no: str | None = None,
        detail: str = "",
        decision: FreezeDecision | None = None,
    ) -> DomainEvent:
        if self.freeze is not None:
            # 重复冻结按幂等处理，返回一条记录事件但不改变状态。
            return self._record(
                "freeze_repeated_ignored",
                {"reason": reason.value, "case_no": case_no, "detail": detail},
                at,
            )

        self.freeze = FreezeState(
            reason=reason, case_no=case_no, detail=detail, frozen_at=at, decision=decision
        )
        payload: dict[str, Any] = {
            "reason": reason.value,
            "case_no": case_no,
            "detail": detail,
        }
        if decision is not None:
            payload["policy_action"] = decision.action.value
            payload["policy_retained"] = [c.value for c in decision.retained]
            payload["policy_note"] = decision.note
        return self._record("account_frozen", payload, at)

    def unfreeze_account(self, at: datetime, note: str = "") -> DomainEvent:
        if self.freeze is None:
            raise NotFrozenError(self.tx_id)

        decision = self.freeze.decision
        frozen_snapshot = self.freeze
        self.freeze = None

        payload: dict[str, Any] = {
            "note": note,
            "frozen_reason": frozen_snapshot.reason.value,
            "frozen_at": frozen_snapshot.frozen_at.isoformat(),
        }

        # 监管员在冻结时定的边界在解冻这一刻落地：
        if decision is not None and decision.action is FreezeAction.RESET_ALL:
            self._hard_reset()
            payload["applied"] = "reset_all"
            payload["new_epoch"] = self.epoch
        elif decision is not None and decision.action is FreezeAction.RETAIN_PARTIAL:
            self._hard_reset(retain=decision.retained)
            payload["applied"] = "retain_partial"
            payload["retained"] = [c.value for c in decision.retained]
            payload["new_epoch"] = self.epoch
        else:
            payload["applied"] = "retain_all"

        return self._record("account_unfrozen", payload, at)

    def build_freeze_context(self, reason: FreezeReason, at: datetime,
                             case_no: str | None, detail: str) -> FreezeContext:
        return FreezeContext(
            tx_id=self.tx_id,
            reason=reason,
            case_no=case_no,
            detail=detail,
            epoch=self.epoch,
            confirmed_conditions=self.confirmed_now(),
            released_channels=self.released_channels(),
            frozen_at=at,
        )

    # ------------------------------------------------------------------ #
    # 放款
    # ------------------------------------------------------------------ #
    def can_release(self, channel: FundChannel) -> tuple[bool, list[ConditionType], str | None]:
        missing = [
            c for c in CHANNEL_REQUIREMENTS[channel] if not self._confirmed_in_epoch(c)
        ]
        if missing:
            return False, missing, None

        # 防御性时序校验：即便交割确认当时过户已完成，再核对一次时间先后，
        # 防止历史数据/手工补录出现倒挂。
        if channel is FundChannel.ESCROW:
            transfer_at = self.conditions[ConditionType.TRANSFER].confirmed_at
            handover_at = self.conditions[ConditionType.HANDOVER].confirmed_at
            if transfer_at is not None and handover_at is not None and handover_at <= transfer_at:
                return (
                    False,
                    [ConditionType.HANDOVER],
                    "物业交割时间不晚于过户登记时间，交割不满足'在过户之后'的要求",
                )
        return True, [], None

    def release(self, channel: FundChannel, at: datetime) -> DomainEvent:
        if channel in self.released:
            raise ChannelAlreadyReleasedError(channel.label, self.released[channel].isoformat())
        if self.freeze is not None:
            raise AccountFrozenError(self.tx_id, self.freeze.reason.label)

        ok, missing, detail = self.can_release(channel)
        if not ok:
            raise ReleaseConditionsNotMetError(
                channel.label, [c.value for c in missing], detail
            )

        self.released[channel] = at
        return self._record(
            "funds_released",
            {"channel": channel.value, "released_at": at.isoformat(), "epoch": self.epoch},
            at,
        )

    # ------------------------------------------------------------------ #
    # 只读视图
    # ------------------------------------------------------------------ #
    def view(self) -> "TransactionView":
        return TransactionView(
            tx_id=self.tx_id,
            seller_account=self.seller_account,
            escrow_amount=self.escrow_amount,
            loan_amount=self.loan_amount,
            epoch=self.epoch,
            frozen=self.freeze is not None,
            freeze_reason=self.freeze.reason.label if self.freeze else None,
            conditions={
                c.value: {
                    "confirmed": self._confirmed_in_epoch(c),
                    "confirmed_at": (
                        st.confirmed_at.isoformat()
                        if st.confirmed and st.epoch == self.epoch and st.confirmed_at
                        else None
                    ),
                    "authority": st.authority if st.epoch == self.epoch else None,
                }
                for c, st in self.conditions.items()
            },
            released={ch.value: ts.isoformat() for ch, ts in self.released.items()},
            event_count=len(self.events),
        )

    # ------------------------------------------------------------------ #
    # 持久化快照
    # ------------------------------------------------------------------ #
    def to_dict(self) -> dict[str, Any]:
        return {
            "tx_id": self.tx_id,
            "seller_account": self.seller_account,
            "escrow_amount": str(self.escrow_amount),
            "loan_amount": str(self.loan_amount) if self.loan_amount is not None else None,
            "epoch": self.epoch,
            "created_at": self.created_at.isoformat(),
            "conditions": {
                c.value: {
                    "confirmed": st.confirmed,
                    "epoch": st.epoch,
                    "confirmed_at": st.confirmed_at.isoformat() if st.confirmed_at else None,
                    "authority": st.authority,
                }
                for c, st in self.conditions.items()
            },
            "released": {ch.value: ts.isoformat() for ch, ts in self.released.items()},
            "freeze": (
                {
                    "reason": self.freeze.reason.value,
                    "case_no": self.freeze.case_no,
                    "detail": self.freeze.detail,
                    "frozen_at": self.freeze.frozen_at.isoformat(),
                    "decision": _decision_to_dict(self.freeze.decision),
                }
                if self.freeze
                else None
            ),
            "events": [e.to_dict() for e in self.events],
            "event_seq": self._last_seq,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Transaction":
        tx = cls(
            tx_id=data["tx_id"],
            seller_account=data["seller_account"],
            escrow_amount=Decimal(data["escrow_amount"]),
            loan_amount=Decimal(data["loan_amount"]) if data.get("loan_amount") else None,
            created_at=datetime.fromisoformat(data["created_at"]),
        )
        tx.epoch = data["epoch"]
        for key, raw in data["conditions"].items():
            c = ConditionType(key)
            st = tx.conditions[c]
            st.confirmed = raw["confirmed"]
            st.epoch = raw["epoch"]
            st.confirmed_at = (
                datetime.fromisoformat(raw["confirmed_at"]) if raw["confirmed_at"] else None
            )
            st.authority = raw["authority"]
        for key, ts in data.get("released", {}).items():
            tx.released[FundChannel(key)] = datetime.fromisoformat(ts)
        if data.get("freeze"):
            f = data["freeze"]
            tx.freeze = FreezeState(
                reason=FreezeReason(f["reason"]),
                case_no=f["case_no"],
                detail=f["detail"],
                frozen_at=datetime.fromisoformat(f["frozen_at"]),
                decision=_decision_from_dict(f["decision"]),
            )
        tx.events = [DomainEvent.from_dict(e) for e in data.get("events", [])]
        tx._last_seq = data.get("event_seq", len(tx.events))
        return tx


def _decision_to_dict(d: FreezeDecision | None) -> dict[str, Any] | None:
    if d is None:
        return None
    return {
        "action": d.action.value,
        "retained": [c.value for c in d.retained],
        "note": d.note,
    }


def _decision_from_dict(data: dict[str, Any] | None) -> FreezeDecision | None:
    if data is None:
        return None
    return FreezeDecision(
        action=FreezeAction(data["action"]),
        retained=tuple(ConditionType(v) for v in data.get("retained", [])),
        note=data.get("note", ""),
    )


@dataclass(frozen=True)
class TransactionView:
    tx_id: str
    seller_account: str
    escrow_amount: Decimal
    loan_amount: Decimal | None
    epoch: int
    frozen: bool
    freeze_reason: str | None
    conditions: dict[str, dict[str, Any]]
    released: dict[str, str]
    event_count: int

    def missing_for(self, channel: FundChannel) -> list[str]:
        required = CHANNEL_REQUIREMENTS[channel]
        return [
            c.value for c in required if not self.conditions[c.value]["confirmed"]
        ]

    def is_released(self, channel: FundChannel) -> bool:
        return channel.value in self.released
