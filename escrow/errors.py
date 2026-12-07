"""领域错误：所有业务规则违例都以显式异常抛出，不静默吞掉。"""


class EscrowDomainError(Exception):
    """所有监管领域错误的基类。"""


class TransactionNotFoundError(EscrowDomainError):
    def __init__(self, tx_id: str):
        super().__init__(f"交易单不存在: {tx_id}")
        self.tx_id = tx_id


class HandoverBeforeTransferError(EscrowDomainError):
    """物业交割确认早于（或同时于）过户登记，按规则不算数。"""


class ConditionAlreadyConfirmedError(EscrowDomainError):
    def __init__(self, condition: str, epoch: int):
        super().__init__(f"条件 {condition} 在第 {epoch} 代链中已确认，请勿重复确认")
        self.condition = condition
        self.epoch = epoch


class ConditionNotConfirmedError(EscrowDomainError):
    def __init__(self, condition: str):
        super().__init__(f"条件 {condition} 当前未确认，无法撤销")
        self.condition = condition


class ConditionLockedByReleaseError(EscrowDomainError):
    """依赖该条件的款项已经放出，撤销会破坏已成交事实，只能走争议/追偿流程。"""

    def __init__(self, condition: str, released_channels: list[str]):
        super().__init__(
            f"条件 {condition} 已被已释放款项 {released_channels} 锁定，"
            "不能撤销；如确有争议请走司法/追偿程序"
        )
        self.condition = condition
        self.released_channels = released_channels


class AccountFrozenError(EscrowDomainError):
    """卖方账户处于法院冻结状态：放款被拦截，撤销也暂不受理。"""

    def __init__(self, tx_id: str, reason: str, action: str = "放款"):
        super().__init__(
            f"交易 {tx_id} 的卖方账户因 {reason} 被冻结，{action}被拦截，"
            "需等待解冻并按监管员策略处理"
        )
        self.tx_id = tx_id
        self.reason = reason
        self.action = action


class NotFrozenError(EscrowDomainError):
    def __init__(self, tx_id: str):
        super().__init__(f"交易 {tx_id} 当前没有冻结记录，不能解冻")
        self.tx_id = tx_id


class ReleaseConditionsNotMetError(EscrowDomainError):
    def __init__(self, channel: str, missing: list[str], detail: str | None = None):
        msg = f"款项 {channel} 释放条件不满足，缺失/无效条件: {missing}"
        if detail:
            msg = f"{msg}（{detail}）"
        super().__init__(msg)
        self.channel = channel
        self.missing = missing


class ChannelAlreadyReleasedError(EscrowDomainError):
    def __init__(self, channel: str, released_at: str):
        super().__init__(f"款项 {channel} 已于 {released_at} 释放，不能重复放款")
        self.channel = channel
        self.released_at = released_at
