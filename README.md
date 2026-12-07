# 二手房交易监管款解封服务

监管账户首付款的解封状态机。纯 Python 标准库实现，无第三方依赖。

## 业务规则与落地方式

| 业务要求 | 实现机制 |
|---|---|
| 首付解封须同时满足：过户登记、税费缴清、物业交割 | `CHANNEL_REQUIREMENTS[ESCROW]` 三条件，全部在当前链代次确认才可放 |
| 交割确认必须在过户之后才算数 | 确认时硬拦截（`HandoverBeforeTransferError`）；放款时再做时间先后防御校验 |
| 买方贷款是另一路款项，只需前两项即可释放 | 独立通道 `FundChannel.LOAN`，与首付互不阻塞、各自只能放一次 |
| 解封前任一条件被撤销，整条链重新走 | **链代次 epoch**：撤销即 epoch+1，旧代次确认全部失效，历史保留在事件链中 |
| 卖方账户被法院冻结，已满足条件是否保留"分情况" | `FreezePolicy` 策略接口，边界由资金监管员注册/临场指定，引擎不替监管员裁量 |
| 冻结期间不能放款 | 冻结标记拦截所有 `release`（`AccountFrozenError`），解冻时按策略落地 |
| 已放出的钱不能靠撤销回溯 | 已释放款项依赖的条件被撤销时抛 `ConditionLockedByReleaseError`，引导走争议/追偿 |

### 链代次（epoch）机制

每次"整条链重新走"都会让 `epoch` 加一。条件确认记录带有确认时的代次，
只有当前代次的确认有效。这样作废不需要删除历史数据——完整审计链天然保留，
任何一笔放款都能回溯到它依据的是哪一代条件、哪些事件。

触发代次推进的情形：
1. 解封前撤销任一未被放款锁定的条件（必然 +1，全部打回）；
2. 冻结策略裁定 `RESET_ALL`，解冻时 +1，全部打回；
3. 冻结策略裁定 `RETAIN_PARTIAL`，解冻时 +1，白名单条件迁移到新代次，其余打回；
4. 冻结策略裁定 `RETAIN_ALL`，代次不变。

### 冻结策略（监管员自定边界的入口）

预置三种实现，均在 `escrow/freeze_policy.py`：

- `RetainAllPolicy`：已满足条件全部保留，解冻后接着走；
- `ResetAllPolicy`：整条链作废，重新办理；
- `RetainPartialPolicy(retained=(...))`：只保留白名单（默认保留过户、完税这两个
  官方机构出具的结果，物业交割重新办）；
- `CallablePolicy(fn)`：监管员直接给一个函数，按案号/原因等自由裁量。

配置方式：按冻结原因注册（`register_freeze_policy`），或在单次冻结时临场传 `policy`。

## 目录结构

```
escrow/
  enums.py           条件、款项通道、冻结原因枚举
  errors.py          领域错误（规则违例全部显式抛异常）
  clock.py           时钟抽象（测试可注入假时钟）
  events.py          领域事件（审计链）
  freeze_policy.py   冻结策略接口 + 三个预置实现 + 注册表
  transaction.py     交易聚合根：全部业务规则与状态机
  repository.py      内存仓储 / JSON 文件仓储（原子写）
  service.py         对外门面 EscrowService（带进程内线程锁）
tests/               20 个 unittest 用例
examples/demo.py     六个端到端场景演示
```

## 快速上手

```python
from decimal import Decimal
from escrow import (
    EscrowService, ConditionType as T, FundChannel as F,
    FreezeReason, ResetAllPolicy, RetainPartialPolicy,
)

svc = EscrowService()
# 监管员定冻结边界：司法冻结整条链重走，其余默认只保留过户+完税
svc.register_freeze_policy(FreezeReason.JUDICIAL, ResetAllPolicy())
svc.set_default_freeze_policy(RetainPartialPolicy())

tx_id = svc.open_transaction("卖方账号6222-0001",
                             Decimal("1200000"), Decimal("2800000"))

svc.confirm_condition(tx_id, T.TRANSFER)    # 过户登记
svc.confirm_condition(tx_id, T.TAX)         # 税费缴清
svc.release_funds(tx_id, F.LOAN)            # 贷款：前两项即可放
svc.confirm_condition(tx_id, T.HANDOVER)    # 交割（过户之后才受理）
svc.release_funds(tx_id, F.ESCROW)          # 首付：三项齐放
```

## 运行测试与演示

```bash
python3 -m unittest discover -s tests -v
python3 examples/demo.py
```

## 并发与持久化说明

- 进程内：`EscrowService` 用可重入锁串行化所有写操作；
- 跨进程/多实例部署：换成数据库实现 `TransactionRepository`，
  聚合快照里已带 `event_seq`，可直接做乐观锁（CAS 版本号）；
- `JsonFileRepository` 采用临时文件 + `os.replace` 原子写，适合演示与低并发场景；
- 所有状态变更都追加一条 `DomainEvent`，事件只增不改，满足监管审计要求。
