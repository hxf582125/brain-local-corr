"""内部数据结构定义。

旧实现以 dict / tuple 在各层间流转，这里仅做类型标注与结果封装，
不引入 ORM 模型，避免与业务表耦合。
"""

from __future__ import annotations

from dataclasses import dataclass, asdict
from typing import Any, Tuple

# Reference: (alpha_dict, pnl_dict, prod_corr)
# alpha_dict 至少含 id / settings.region；pnl_dict 形如 {"records": [[date, value], ...]}。
Reference = Tuple[dict[str, Any], dict[str, Any], float]


@dataclass(frozen=True)
class CorrelationResult:
    pool: float | None
    self: float | None
    prod_lower_bound: float | None

    def to_dict(self) -> dict[str, float | None]:
        return asdict(self)
