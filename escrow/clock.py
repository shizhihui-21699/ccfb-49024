"""时钟抽象：业务时间一律从这里取，测试可注入可控时钟。"""

from datetime import datetime, timezone
from typing import Protocol


class Clock(Protocol):
    def now(self) -> datetime: ...


class SystemClock:
    """生产用 UTC 时钟（naive UTC，避免各环境时区配置差异）。"""

    def now(self) -> datetime:
        return datetime.now(timezone.utc).replace(tzinfo=None)


class ControlledClock:
    """测试用：手动推进的假时钟。"""

    def __init__(self, start: datetime | None = None):
        self._now = start or datetime(2026, 1, 1, 9, 0, 0)

    def now(self) -> datetime:
        return self._now

    def advance(self, **delta) -> datetime:
        from datetime import timedelta

        self._now = self._now + timedelta(**delta)
        return self._now

    def set(self, value: datetime) -> None:
        self._now = value
