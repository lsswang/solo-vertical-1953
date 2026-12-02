"""名册席：合成合并事件的碎股登记与上游更正。

规则要点：

1. 生效瞬间按「实际整股 + 在途交割」分别计算；交割记录未确认时，
   标的份额仍归原持有人（仅登记为在途，不转移）。
2. 每一份整股凭条/余份凭条都用有理数封成，并保留原始出清批次来源。
3. 同一客户（以 customer_id 为准）在多个已登记、可合并账户上的余份
   可以合并；两个客户即便同名也不得互相领取。
4. 上游更正会让旧凭条作废（SUPERSEDED），新凭条携带新的归属依据，
   并与旧凭条保持 lineage 链；历史版本全部保留可查。
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from fractions import Fraction
from typing import Optional

from merger._rational import Q


# ---------------------------------------------------------------------------
# 输入模型
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Batch:
    """一个原始出清批次。"""

    batch_id: str
    description: str = ""


@dataclass(frozen=True)
class Account:
    """已登记账户；merge_group 相同且同客户的账户才可合并余份。"""

    account_id: str
    customer_id: str
    customer_name: str
    merge_group: str = "DEFAULT"


@dataclass(frozen=True)
class Position:
    """某账户在某出清批次上的实际整股（旧股）持仓。"""

    account_id: str
    batch_id: str
    old_shares: Fraction


@dataclass(frozen=True)
class Delivery:
    """在途交割记录。

    confirmed=False 时标的份额不转移，仍归 from_account（原持有人）；
    后续若更正为确认，归属变更必须生成新的归属依据。
    """

    delivery_id: str
    batch_id: str
    from_account: str
    to_account: str
    shares: Fraction
    confirmed: bool


# ---------------------------------------------------------------------------
# 输出模型
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class VoucherOrigin:
    """凭条上一条原始批次来源（含该批次贡献的旧股与等值新股）。"""

    batch_id: str
    old_shares: Fraction
    new_equivalent: Fraction


@dataclass(frozen=True)
class Voucher:
    """整股凭条（kind='WHOLE'）或余份凭条（kind='FRACTION'）。

    余份凭条可由同一客户多个账户合并而来，origins 逐批留痕；
    source_accounts 记录合并前的账户，保证可查回组合前原份额。
    """

    voucher_id: str
    kind: str  # WHOLE / FRACTION
    customer_id: str
    customer_name: str
    account_id: Optional[str]  # 合并余份为 None
    quantity: Fraction
    origins: tuple[VoucherOrigin, ...]
    source_accounts: tuple[str, ...]
    basis_id: str
    version: int
    status: str = "ACTIVE"  # ACTIVE / SUPERSEDED
    supersedes: tuple[str, ...] = ()
    corrected_by: Optional[str] = None


@dataclass(frozen=True)
class DeliveryResolution:
    """一笔交割在生效瞬间的归属处理结果。"""

    delivery_id: str
    batch_id: str
    shares: Fraction
    confirmed: bool
    attributed_to: str  # 实际归属账户
    original_holder: str
    note: str


@dataclass(frozen=True)
class AttributionBasis:
    """一次登记/更正所依据的完整归属快照。"""

    basis_id: str
    version: int
    effective_time: str
    old_per_new: Fraction
    cells: tuple  # tuple[CellHolding, ...]
    deliveries: tuple[DeliveryResolution, ...]
    note: str = ""


@dataclass(frozen=True)
class CellHolding:
    """生效瞬间某账户在某批次上的归属旧股及等值新股。"""

    account_id: str
    customer_id: str
    customer_name: str
    batch_id: str
    old_shares: Fraction
    new_equivalent: Fraction
    in_transit_unconfirmed: Fraction = Fraction(0)


# ---------------------------------------------------------------------------
# 名册（版本化、只追加）
# ---------------------------------------------------------------------------
class Registry:
    """持有全部历史版本的股东名册。"""

    def __init__(self) -> None:
        self.versions: list[dict] = []
        self._voucher_seq = 0
        self._basis_seq = 0

    # -- 标识 ---------------------------------------------------------------
    def _next_voucher_id(self, kind: str) -> str:
        self._voucher_seq += 1
        return f"V-{kind[0]}-{self._voucher_seq:04d}"

    def _next_basis_id(self) -> str:
        self._basis_seq += 1
        return f"BASIS-{self._basis_seq:04d}"

    # -- 查询 ---------------------------------------------------------------
    @property
    def current_version(self) -> int:
        return len(self.versions) - 1

    def active_vouchers(self, version: Optional[int] = None) -> list[Voucher]:
        snap = self.versions[version if version is not None else self.current_version]
        return [v for v in snap["vouchers"] if v.status == "ACTIVE"]

    def fraction_vouchers(self, version: Optional[int] = None) -> list[Voucher]:
        return [v for v in self.active_vouchers(version) if v.kind == "FRACTION"]

    def whole_vouchers(self, version: Optional[int] = None) -> list[Voucher]:
        return [v for v in self.active_vouchers(version) if v.kind == "WHOLE"]

    def basis(self, version: Optional[int] = None) -> AttributionBasis:
        snap = self.versions[version if version is not None else self.current_version]
        return snap["basis"]

    def customer_fraction(self, customer_id: str, version: Optional[int] = None) -> Fraction:
        total = Fraction(0)
        for v in self.fraction_vouchers(version):
            if v.customer_id == customer_id:
                total += v.quantity
        return total

    def customer_whole(self, customer_id: str, version: Optional[int] = None) -> Fraction:
        total = Fraction(0)
        for v in self.whole_vouchers(version):
            if v.customer_id == customer_id:
                total += v.quantity
        return total

    def all_vouchers(self) -> list[Voucher]:
        """跨版本的全部凭条（含已作废），供审计与 lineage 遍历。"""
        out: list[Voucher] = []
        for snap in self.versions:
            out.extend(snap["vouchers"])
        return out

    def lineage(self, voucher_id: str) -> list[Voucher]:
        """沿 supersedes / corrected_by 串起一张凭条的完整沿革。"""
        index = {v.voucher_id: v for v in self.all_vouchers()}
        if voucher_id not in index:
            raise KeyError(f"凭条不存在: {voucher_id}")
        # 先回到链条最左端
        cur = index[voucher_id]
        while cur.supersedes:
            cur = index[cur.supersedes[0]]
        chain = [cur]
        while cur.corrected_by:
            cur = index[cur.corrected_by]
            chain.append(cur)
        return chain


# ---------------------------------------------------------------------------
# 核心计算
# ---------------------------------------------------------------------------
def _norm_inputs(batches, accounts, positions, deliveries, old_per_new):
    batch_ids = {b.batch_id for b in batches}
    acct = {a.account_id: a for a in accounts}
    if len(acct) != len(accounts):
        raise ValueError("账户 account_id 重复")

    norm_positions: list[Position] = []
    for p in positions:
        if p.account_id not in acct:
            raise ValueError(f"持仓引用未知账户: {p.account_id}")
        if p.batch_id not in batch_ids:
            raise ValueError(f"持仓引用未知批次: {p.batch_id}")
        if p.old_shares < 0:
            raise ValueError("持仓不能为负")
        norm_positions.append(replace(p, old_shares=Q(p.old_shares)))

    norm_deliveries: list[Delivery] = []
    for d in deliveries:
        if d.batch_id not in batch_ids:
            raise ValueError(f"交割引用未知批次: {d.batch_id}")
        if d.from_account not in acct or d.to_account not in acct:
            raise ValueError(f"交割 {d.delivery_id} 引用未知账户")
        if d.from_account == d.to_account:
            raise ValueError(f"交割 {d.delivery_id} 收付方相同")
        if d.shares < 0:
            raise ValueError(f"交割 {d.delivery_id} 数量不能为负（0 表示改正后无有效交割量）")
        norm_deliveries.append(replace(d, shares=Q(d.shares)))

    ratio = Q(old_per_new)
    if ratio <= 0:
        raise ValueError("合并比例 old_per_new 必须为正有理数")
    return batch_ids, acct, norm_positions, norm_deliveries, ratio


def compute_registry(
    registry: Registry,
    *,
    batches: list[Batch],
    accounts: list[Account],
    positions: list[Position],
    deliveries: list[Delivery],
    old_per_new,
    effective_time: str,
    note: str = "",
) -> dict:
    """以一组完整名册输入计算一个新版本（首次登记或更正后的再计算）。

    返回新版本快照字典，并写入 registry 的版本链。
    """
    batch_ids, acct, positions, deliveries, ratio = _norm_inputs(
        batches, accounts, positions, deliveries, old_per_new
    )
    version = registry.current_version + 1 if registry.versions else 0

    # 1) 账户 × 批次 的实际整股底座 ------------------------------------------------
    # cells[(account, batch)] = [settled 旧股, 未确认在途（留原持有人）]
    cells: dict[tuple[str, str], list[Fraction]] = {}
    for p in positions:
        slot = cells.setdefault((p.account_id, p.batch_id), [Fraction(0), Fraction(0)])
        slot[0] += p.old_shares

    # 2) 在途交割：确认则转移，未确认归原持有人；零量为改正后的留痕 --------------
    resolutions: list[DeliveryResolution] = []
    for d in deliveries:
        slot = cells.setdefault((d.from_account, d.batch_id), [Fraction(0), Fraction(0)])
        if d.shares == 0:
            resolutions.append(
                DeliveryResolution(
                    d.delivery_id, d.batch_id, d.shares, d.confirmed,
                    d.from_account, d.from_account,
                    "改正后有效交割量为 0，份额全部留归原持有人（新归属依据）",
                )
            )
            continue
        if d.confirmed:
            slot[0] -= d.shares  # 原持有人扣出
            recv = cells.setdefault((d.to_account, d.batch_id), [Fraction(0), Fraction(0)])
            recv[0] += d.shares
            resolutions.append(
                DeliveryResolution(
                    d.delivery_id, d.batch_id, d.shares, True,
                    d.to_account, d.from_account, "已确认交割，份额转入受让账户",
                )
            )
        else:
            # 未确认：仍挂原持有人，只标注在途
            slot[1] += d.shares
            resolutions.append(
                DeliveryResolution(
                    d.delivery_id, d.batch_id, d.shares, False,
                    d.from_account, d.from_account,
                    "交割未确认，份额仍归原持有人，仅登记在途",
                )
            )

    # 3) 逐 cell 计算等值新股 ------------------------------------------------------
    cell_holdings: list[CellHolding] = []
    # account_equiv[account] = {batch: (new_equivalent, old_shares, in_transit)}
    account_equiv: dict[str, dict[str, tuple[Fraction, Fraction, Fraction]]] = {}
    for (account_id, batch_id), (settled, in_transit) in sorted(cells.items()):
        if settled < 0:
            raise ValueError(
                f"账户 {account_id} 批次 {batch_id} 扣减后持仓为负（{settled}），交割超出持仓"
            )
        a = acct[account_id]
        new_equiv = settled / ratio
        cell_holdings.append(
            CellHolding(
                account_id, a.customer_id, a.customer_name, batch_id,
                settled, new_equiv, in_transit,
            )
        )
        account_equiv.setdefault(account_id, {})[batch_id] = (new_equiv, settled, in_transit)

    # 4) 客户级汇总：同客户账户先合，再取整出整股，余为余份 ------------------------
    new_vouchers: list[Voucher] = []
    basis_id = registry._next_basis_id()
    # customer -> {account -> [(batch, new_equiv, old_shares, in_transit)]}
    customer_accounts: dict[str, dict[str, list[tuple]]] = {}
    for account_id in sorted(account_equiv):
        a = acct[account_id]
        per_batch = [
            (batch_id,) + account_equiv[account_id][batch_id]
            for batch_id in sorted(account_equiv[account_id])
        ]
        customer_accounts.setdefault(a.customer_id, {})[account_id] = per_batch

    # 5) 整股凭条与合并余份（同名不同 customer_id 绝不合并） ------------------------
    for customer_id in sorted(customer_accounts):
        member_accounts = sorted(customer_accounts[customer_id])
        names = {acct[x].customer_name for x in member_accounts}
        customer_name = names.pop()
        groups_seen = {acct[x].merge_group for x in member_accounts}
        if len(groups_seen) > 1:
            raise ValueError(
                f"客户 {customer_id} 的账户跨合并组 {groups_seen}，不允许合并余份"
            )
        # 逐批次汇总来源（跨账户）
        origin_map: dict[str, list[Fraction]] = {}
        for account_id in member_accounts:
            for batch_id, new_equiv, old_shares, _in_transit in customer_accounts[customer_id][account_id]:
                slot = origin_map.setdefault(batch_id, [Fraction(0), Fraction(0)])
                slot[0] += old_shares
                slot[1] += new_equiv
        origins = tuple(
            VoucherOrigin(batch_id, vals[0], vals[1])
            for batch_id, vals in sorted(origin_map.items())
        )
        total_equiv = sum((o.new_equivalent for o in origins), Fraction(0))
        whole = total_equiv.numerator // total_equiv.denominator
        fraction = total_equiv - whole

        if whole > 0:
            new_vouchers.append(
                Voucher(
                    registry._next_voucher_id("W"), "WHOLE",
                    customer_id, customer_name, None,
                    Q(whole), origins, tuple(member_accounts),
                    basis_id, version,
                )
            )
        if fraction > 0:
            new_vouchers.append(
                Voucher(
                    registry._next_voucher_id("F"), "FRACTION",
                    customer_id, customer_name, None,
                    fraction, origins, tuple(member_accounts),
                    basis_id, version,
                )
            )

    basis = AttributionBasis(
        basis_id, version, effective_time, ratio,
        tuple(cell_holdings), tuple(resolutions), note,
    )

    # 6) 旧版本 ACTIVE 凭条标记作废，并与新凭条建立双向 lineage 链 ------------------
    superseded_ids: list[str] = []
    if registry.versions:
        old_snapshot = registry.versions[-1]
        old_active = [v for v in old_snapshot["vouchers"] if v.status == "ACTIVE"]
        superseded_ids = [v.voucher_id for v in old_active]
        # 新凭条回填 supersedes（同客户同种类优先，找不到再跨种类）
        backref: dict[str, list[str]] = {}
        for old in old_active:
            successor_id = _match_successor(old, new_vouchers)
            if successor_id:
                backref.setdefault(successor_id, []).append(old.voucher_id)
        enriched: list[Voucher] = []
        for v in new_vouchers:
            refs = tuple(sorted(backref.get(v.voucher_id, ())))
            enriched.append(replace(v, supersedes=refs) if refs else v)
        new_vouchers = enriched
        dead = [
            replace(v, status="SUPERSEDED", corrected_by=_match_successor(v, new_vouchers))
            for v in old_snapshot["vouchers"]
        ]
        old_snapshot["vouchers"] = dead

    snapshot = {
        "version": version,
        "basis": basis,
        "vouchers": new_vouchers,
        "supersedes": tuple(superseded_ids),
    }
    registry.versions.append(snapshot)
    return snapshot


def _match_successor(old: Voucher, new_vouchers: list[Voucher]) -> Optional[str]:
    """旧凭条更正后对应的新凭条：同客户同种类优先；该客户已无同种类时跨种类承接。"""
    same_kind = [
        v for v in new_vouchers
        if v.customer_id == old.customer_id and v.kind == old.kind
    ]
    pool = same_kind or [v for v in new_vouchers if v.customer_id == old.customer_id]
    if not pool:
        return None
    return min(pool, key=lambda v: abs(v.quantity - old.quantity)).voucher_id


def correct_registry(
    registry: Registry,
    *,
    batches: list[Batch],
    accounts: list[Account],
    positions: list[Position],
    deliveries: list[Delivery],
    old_per_new,
    effective_time: str,
    note: str,
) -> dict:
    """上游更正：以改正后的完整输入重算，旧凭条作废并留下新归属依据。"""
    if not registry.versions:
        raise IllegalStateException("名册尚无首发版本，无从更正；请先 compute_registry")
    return compute_registry(
        registry,
        batches=batches, accounts=accounts, positions=positions,
        deliveries=deliveries, old_per_new=old_per_new,
        effective_time=effective_time, note=note,
    )


class IllegalStateException(RuntimeError):
    pass


# ---------------------------------------------------------------------------
# 可查回：组合前原份额 / 沿革
# ---------------------------------------------------------------------------
def precombination_holdings(
    registry: Registry, customer_id: str, version: Optional[int] = None
) -> dict:
    """查回某客户在组合（生效）前、按账户与原始批次列示的原份额。"""
    basis = registry.basis(version)
    rows = [
        {
            "account_id": c.account_id,
            "batch_id": c.batch_id,
            "old_shares": c.old_shares,
            "new_equivalent": c.new_equivalent,
            "in_transit_unconfirmed": c.in_transit_unconfirmed,
        }
        for c in basis.cells
        if c.customer_id == customer_id
    ]
    old_total = sum((r["old_shares"] for r in rows), Fraction(0))
    in_transit_total = sum((r["in_transit_unconfirmed"] for r in rows), Fraction(0))
    return {
        "customer_id": customer_id,
        "version": basis.version,
        "basis_id": basis.basis_id,
        "old_per_new": basis.old_per_new,
        "rows": rows,
        "old_shares_total": old_total,
        "in_transit_unconfirmed_total": in_transit_total,
        "new_equivalent_total": old_total / basis.old_per_new,
    }


def lineage(registry: Registry, voucher_id: str) -> list[Voucher]:
    return registry.lineage(voucher_id)
