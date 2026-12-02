"""有理数与序列化辅助。"""

from __future__ import annotations

from dataclasses import dataclass, fields, is_dataclass
from fractions import Fraction
from typing import Any


def Q(value: Any) -> Fraction:
    """把 int / str / Fraction 封成有理数（禁止 float 静默截断）。"""
    if isinstance(value, Fraction):
        return value
    if isinstance(value, bool):  # bool 是 int 子类，先排除
        raise TypeError("布尔值不是合法股数或金额")
    if isinstance(value, int):
        return Fraction(value)
    if isinstance(value, str):
        return Fraction(value)
    raise TypeError(f"无法以有理数封装 {value!r}（类型 {type(value).__name__}）")


def q_str(value: Fraction) -> str:
    """有理数的规范字符串，例如 Fraction(4, 3) -> '4/3'。"""
    return str(value)


def to_jsonable(obj: Any) -> Any:
    """递归转成可 JSON 化的纯数据；Fraction 保留为 'p/q' 字符串。"""
    if isinstance(obj, Fraction):
        return q_str(obj)
    if is_dataclass(obj):
        return {f.name: to_jsonable(getattr(obj, f.name)) for f in fields(obj)}
    if isinstance(obj, dict):
        return {str(k): to_jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [to_jsonable(v) for v in obj]
    return obj


def from_mapping(cls, data: dict):
    """按 dataclass 字段名从普通字典构造，未声明字段直接忽略。"""
    if not is_dataclass(cls):
        raise TypeError(f"{cls.__name__} 不是 dataclass")
    allowed = {f.name for f in fields(cls)}
    kwargs = {k: v for k, v in data.items() if k in allowed}
    return cls(**kwargs)


@dataclass(frozen=True)
class Money:
    """以分数表示的现金金额（单位：元），杜绝浮点。"""

    amount: Fraction

    @classmethod
    def of(cls, value: Any) -> "Money":
        return cls(Q(value))

    def __add__(self, other: "Money") -> "Money":
        return Money(self.amount + other.amount)

    def __sub__(self, other: "Money") -> "Money":
        return Money(self.amount - other.amount)

    def __le__(self, other: "Money") -> bool:
        return self.amount <= other.amount

    def __str__(self) -> str:
        return q_str(self.amount)
