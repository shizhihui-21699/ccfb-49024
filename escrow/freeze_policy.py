"""卖方账户被法院冻结后的条件保留策略。

业务规则只说"已满足的条件是否保留要分情况，边界由资金监管员自己定"，
所以引擎不内置任何一刀切判断，而是提供策略接口 + 三个预置实现，
监管员按冻结原因（或直接给自定义函数）注册自己的边界。
"""

from dataclasses import dataclass, field
from enum import Enum
from typing import Callable, Protocol, runtime_checkable

from .enums import ConditionType, FreezeReason


class FreezeAction(str, Enum):
    RETAIN_ALL = "retain_all"          # 已满足条件全部保留
    RESET_ALL = "reset_all"            # 整条链作废，重新走
    RETAIN_PARTIAL = "retain_partial"  # 仅保留白名单内条件


@dataclass(frozen=True)
class FreezeContext:
    """策略判断时能看到的全部事实（只读快照，策略不能反向改状态）。"""

    tx_id: str
    reason: FreezeReason
    case_no: str | None
    detail: str
    epoch: int
    confirmed_conditions: tuple[ConditionType, ...]
    released_channels: tuple[str, ...]
    frozen_at: object  # datetime


@dataclass(frozen=True)
class FreezeDecision:
    action: FreezeAction
    retained: tuple[ConditionType, ...] = field(default_factory=tuple)
    note: str = ""

    def __post_init__(self) -> None:
        if self.action is FreezeAction.RETAIN_PARTIAL and not self.retained:
            raise ValueError("RETAIN_PARTIAL 必须显式给出保留的条件白名单")
        if self.action is not FreezeAction.RETAIN_PARTIAL and self.retained:
            raise ValueError("只有 RETAIN_PARTIAL 才允许带 retained 白名单")


@runtime_checkable
class FreezePolicy(Protocol):
    def decide(self, ctx: FreezeContext) -> FreezeDecision: ...


class RetainAllPolicy:
    """情形一：冻结期间已满足条件全部保留，解冻后接着走。"""

    def decide(self, ctx: FreezeContext) -> FreezeDecision:
        return FreezeDecision(
            FreezeAction.RETAIN_ALL,
            note=f"{ctx.reason.label}：监管员认定既有材料有效，条件全部保留",
        )


class ResetAllPolicy:
    """情形二：冻结意味着交易基础存疑，整条链作废重走。"""

    def decide(self, ctx: FreezeContext) -> FreezeDecision:
        return FreezeDecision(
            FreezeAction.RESET_ALL,
            note=f"{ctx.reason.label}：监管员认定既有材料需重新核验，整条链重走",
        )


class RetainPartialPolicy:
    """情形三：只保留官方机构出具、不受卖方意愿影响的条件（默认前两项）。

    例如：过户登记和完税证明是登记中心/税务局的官方结果，卖方被冻结
    不影响其效力；而物业交割是买卖双方行为，监管员可以要求重新交割。
    白名单由监管员在构造时自行指定。
    """

    def __init__(
        self,
        retained: tuple[ConditionType, ...] = (
            ConditionType.TRANSFER,
            ConditionType.TAX,
        ),
        note: str = "",
    ):
        if not retained:
            raise ValueError("部分保留策略至少要保留一个条件，否则请用 ResetAllPolicy")
        self._retained = tuple(retained)
        self._note = note

    def decide(self, ctx: FreezeContext) -> FreezeDecision:
        kept = tuple(c for c in ctx.confirmed_conditions if c in self._retained)
        # 冻结发生在任何条件确认之前（或白名单条件一个都没满足）时，
        # "部分保留"实际退化为"全部重走"，不能返回空白名单把引擎打崩。
        if not kept:
            return FreezeDecision(
                FreezeAction.RESET_ALL,
                note=f"{ctx.reason.label}：白名单内无已满足条件，按整条链重走处理",
            )
        note = self._note or (
            f"{ctx.reason.label}：保留 {[c.label for c in kept]}，"
            "其余条件解冻后重新办理"
        )
        return FreezeDecision(FreezeAction.RETAIN_PARTIAL, retained=kept, note=note)


class CallablePolicy:
    """适配器：监管员直接传一个函数即可定义自己的边界，无需写类。

    函数签名: (FreezeContext) -> FreezeDecision
    """

    def __init__(self, fn: Callable[[FreezeContext], FreezeDecision], name: str = ""):
        self._fn = fn
        self.name = name or fn.__name__

    def decide(self, ctx: FreezeContext) -> FreezeDecision:
        return self._fn(ctx)


class FreezePolicyRegistry:
    """按冻结原因注册策略；没有注册的原因走兜底策略。"""

    def __init__(self, default: FreezePolicy | None = None):
        self._by_reason: dict[FreezeReason, FreezePolicy] = {}
        self._default: FreezePolicy = default or RetainAllPolicy()

    def register(self, reason: FreezeReason, policy: FreezePolicy) -> "FreezePolicyRegistry":
        self._by_reason[reason] = policy
        return self

    def policy_for(self, reason: FreezeReason) -> FreezePolicy:
        return self._by_reason.get(reason, self._default)

    def set_default(self, policy: FreezePolicy) -> "FreezePolicyRegistry":
        self._default = policy
        return self

    def registered_reasons(self) -> tuple[FreezeReason, ...]:
        return tuple(self._by_reason.keys())
