"""二手房交易资金监管解封服务。

公共出口只暴露稳定 API，内部模块可自由重构。
"""

from .clock import Clock, ControlledClock, SystemClock
from .enums import ConditionType, FreezeReason, FundChannel
from .errors import (
    AccountFrozenError,
    ChannelAlreadyReleasedError,
    ConditionAlreadyConfirmedError,
    ConditionLockedByReleaseError,
    ConditionNotConfirmedError,
    EscrowDomainError,
    HandoverBeforeTransferError,
    NotFrozenError,
    ReleaseConditionsNotMetError,
    TransactionNotFoundError,
)
from .freeze_policy import (
    CallablePolicy,
    FreezeAction,
    FreezeContext,
    FreezeDecision,
    FreezePolicy,
    FreezePolicyRegistry,
    ResetAllPolicy,
    RetainAllPolicy,
    RetainPartialPolicy,
)
from .repository import InMemoryRepository, JsonFileRepository, TransactionRepository
from .service import EscrowService
from .transaction import CHANNEL_REQUIREMENTS, Transaction, TransactionView

__all__ = [
    # 服务与仓储
    "EscrowService",
    "TransactionRepository",
    "InMemoryRepository",
    "JsonFileRepository",
    "Transaction",
    "TransactionView",
    "CHANNEL_REQUIREMENTS",
    # 枚举
    "ConditionType",
    "FundChannel",
    "FreezeReason",
    # 时钟
    "Clock",
    "SystemClock",
    "ControlledClock",
    # 冻结策略
    "FreezePolicy",
    "FreezePolicyRegistry",
    "FreezeContext",
    "FreezeDecision",
    "FreezeAction",
    "RetainAllPolicy",
    "ResetAllPolicy",
    "RetainPartialPolicy",
    "CallablePolicy",
    # 错误
    "EscrowDomainError",
    "TransactionNotFoundError",
    "HandoverBeforeTransferError",
    "ConditionAlreadyConfirmedError",
    "ConditionNotConfirmedError",
    "ConditionLockedByReleaseError",
    "AccountFrozenError",
    "NotFrozenError",
    "ReleaseConditionsNotMetError",
    "ChannelAlreadyReleasedError",
]
