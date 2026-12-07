"""交易仓储：内存实现 + JSON 文件实现（演示/轻量持久化）。"""

import json
import os
from pathlib import Path
from typing import Protocol

from .transaction import Transaction


class TransactionRepository(Protocol):
    def save(self, tx: Transaction) -> None: ...

    def get(self, tx_id: str) -> Transaction: ...

    def list_ids(self) -> list[str]: ...


class InMemoryRepository:
    def __init__(self) -> None:
        self._store: dict[str, Transaction] = {}

    def save(self, tx: Transaction) -> None:
        self._store[tx.tx_id] = tx

    def get(self, tx_id: str) -> Transaction:
        return self._store[tx_id]

    def list_ids(self) -> list[str]:
        return sorted(self._store.keys())


class JsonFileRepository:
    """每笔交易一个 JSON 文件，原子写入（先写临时文件再 rename）。"""

    def __init__(self, directory: str | os.PathLike[str]):
        self.dir = Path(directory)
        self.dir.mkdir(parents=True, exist_ok=True)

    def _path(self, tx_id: str) -> Path:
        # 防止 tx_id 穿越目录
        safe = Path(tx_id).name
        return self.dir / f"{safe}.json"

    def save(self, tx: Transaction) -> None:
        target = self._path(tx.tx_id)
        tmp = target.with_suffix(".json.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(tx.to_dict(), f, ensure_ascii=False, indent=2)
        os.replace(tmp, target)

    def get(self, tx_id: str) -> Transaction:
        path = self._path(tx_id)
        if not path.exists():
            raise KeyError(tx_id)
        with open(path, "r", encoding="utf-8") as f:
            return Transaction.from_dict(json.load(f))

    def list_ids(self) -> list[str]:
        return sorted(p.stem for p in self.dir.glob("*.json"))
