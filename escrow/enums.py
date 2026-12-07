"""领域枚举：条件类型、款项通道、冻结原因。"""

from enum import Enum


class ConditionType(str, Enum):
    TRANSFER = "transfer_registration"  # 过户登记完成
    TAX = "tax_cleared"                 # 税费缴清
    HANDOVER = "property_handover"      # 物业交割确认

    @property
    def label(self) -> str:
        return _CONDITION_LABELS[self]


class FundChannel(str, Enum):
    ESCROW = "escrow_down_payment"  # 监管账户里的首付款
    LOAN = "buyer_loan"             # 买方贷款放款（另一路款项）

    @property
    def label(self) -> str:
        return _CHANNEL_LABELS[self]


class FreezeReason(str, Enum):
    JUDICIAL = "judicial_freeze"          # 法院司法冻结
    PRESERVATION = "debt_preservation"    # 财产保全
    ADMINISTRATIVE = "administrative"     # 行政协助冻结
    OTHER = "other"

    @property
    def label(self) -> str:
        return _FREEZE_LABELS[self]


_CONDITION_LABELS = {
    ConditionType.TRANSFER: "过户登记完成",
    ConditionType.TAX: "税费缴清",
    ConditionType.HANDOVER: "物业交割确认",
}
_CHANNEL_LABELS = {
    FundChannel.ESCROW: "监管首付款",
    FundChannel.LOAN: "买方贷款",
}
_FREEZE_LABELS = {
    FreezeReason.JUDICIAL: "法院司法冻结",
    FreezeReason.PRESERVATION: "财产保全冻结",
    FreezeReason.ADMINISTRATIVE: "行政协助冻结",
    FreezeReason.OTHER: "其他原因冻结",
}
