"""合成股票合并事件：碎股登记与现金替代程序。

两个可替换的程序入口：

* :func:`merger.entries.registrar_entry` —— 名册席输入（账户、出清批次、在途交割），
  产出带原始批次的整股/余份凭条与归属依据，支持上游更正与版本留痕。
* :func:`merger.entries.cabinet_entry` —— 券柜输入（余份凭条、代售授权、成交单、
  借入网格、现金额度），按「合份代售」或「券柜垫付」两条路径兑付，全程开具收据。

所有股数与金额一律使用 :class:`fractions.Fraction` 有理数，不做浮点截断。
"""

from merger.registrar import (
    Registry,
    compute_registry,
    correct_registry,
    lineage,
    precombination_holdings,
)
from merger.cabinet import Cabinet, build_cabinet
from merger.entries import cabinet_entry, registrar_entry

__all__ = [
    "Registry",
    "compute_registry",
    "correct_registry",
    "lineage",
    "precombination_holdings",
    "Cabinet",
    "build_cabinet",
    "registrar_entry",
    "cabinet_entry",
]
