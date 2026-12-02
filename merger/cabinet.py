"""券柜：余份凭条的现金替代办理（合份代售 / 券柜垫付）。

两条可替换路径：

* ``clear_consignment`` —— 经同意的整股合份代售：先收齐双方委托，
  按真实成交单的实成交价格分配现金，不足一整股的部分留待，券柜不垫钱。
* ``advance_buyout`` —— 券柜垫付碎股兑付：按客户同意的承诺价直接买入余份，
  买入的份额进自营隔离账户，日后处置盈亏记隔离账户；只能在现金额度内执行。

全部动作开具只追加收据（SETTLED / PENDING / BLOCKED / SHORTFALL /
WITHDRAWAL / SEG_* / BORROW / REPAY），撤回与未兑现也有真实收据。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from fractions import Fraction
from typing import Optional

from merger._rational import Q
from merger.registrar import Voucher, VoucherOrigin

# -- 收据类型 ----------------------------------------------------------------
SETTLED = "SETTLED"                    # 已实际兑付现金
PENDING = "PENDING"                    # 已委托但未成交/未兑付，份额留待
BLOCKED = "BLOCKED"                    # 成交单不能据此入账（授权不全等）
SHORTFALL = "SHORTFALL"                # 垫付额度不足，未能全兑
WITHDRAWAL = "WITHDRAWAL"              # 委托撤回
SEG_BUY = "SEG_BUY"                    # 垫付买入余份入自营隔离账户
SEG_DISPOSAL = "SEG_DISPOSAL"          # 隔离份额日后处置
BORROW = "BORROW"                      # 动用借入网格
REPAY = "REPAY"                        # 偿还借入
MANDATE_ACCEPTED = "MANDATE_ACCEPTED"  # 委托受理（固定同班先后）

SELL = "SELL"          # 合份代售授权
ADVANCE = "ADVANCE"    # 垫付兑付同意

ACTIVE = "ACTIVE"
WITHDRAWN = "WITHDRAWN"
COMPLETED = "COMPLETED"


# ---------------------------------------------------------------------------
# 输入 / 状态模型
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Mandate:
    mandate_id: str
    customer_id: str
    kind: str               # SELL / ADVANCE
    session: str
    accepted_seq: int       # 同班受理先后，券柜可查看
    status: str = ACTIVE
    withdrawal_receipt: Optional[str] = None


@dataclass(frozen=True)
class TradeTicket:
    """真实合成成交单（整股新股）。"""

    ticket_id: str
    session: str
    quantity: Fraction      # 整股数量
    price: Fraction         # 每新股实际成交价
    seq: int                # 成交单受理/结算先后
    status: str = COMPLETED


@dataclass(frozen=True)
class Receipt:
    """只追加的真实收据；现金与股数均为有理数。"""

    receipt_id: str
    type: str
    session: str
    customer_id: Optional[str]
    shares: Fraction = Fraction(0)
    unit_price: Fraction = Fraction(0)
    cash_amount: Fraction = Fraction(0)
    voucher_id: Optional[str] = None
    ticket_id: Optional[str] = None
    detail: str = ""
    linked_receipts: tuple[str, ...] = ()


@dataclass
class CabinetVoucher:
    """券柜持有的余份凭条及剩余未兑付份数。"""

    voucher_id: str
    customer_id: str
    customer_name: str
    original_quantity: Fraction
    remaining: Fraction
    origins: tuple[VoucherOrigin, ...]
    source_accounts: tuple[str, ...]
    basis_id: str


@dataclass
class CustomerAccount:
    customer_id: str
    customer_name: str
    cash: Fraction = Fraction(0)
    redeemed_shares: Fraction = Fraction(0)   # 已实际兑付的余份
    pending_shares: Fraction = Fraction(0)    # 留待份额
    receipts: list[str] = field(default_factory=list)


@dataclass
class SegregatedLot:
    """隔离账户中按承诺价买入的一份碎股。"""

    voucher_id: str
    customer_id: str
    shares: Fraction
    cost_price: Fraction
    buy_receipt: str


class Cabinet:
    """券柜办理状态：收据只追加，任何兑付都有真实凭据。"""

    def __init__(
        self,
        *,
        vouchers: list[Voucher],
        mandates: list[Mandate],
        tickets: list[TradeTicket],
        cash_available,
        borrow_grid_limit,
        segregated_cash=Fraction(0),
    ) -> None:
        self.vouchers: dict[str, CabinetVoucher] = {}
        for v in vouchers:
            if v.kind != "FRACTION":
                raise ValueError(f"券柜只收余份凭条: {v.voucher_id} ({v.kind})")
            if v.status != "ACTIVE":
                raise ValueError(f"凭条 {v.voucher_id} 状态 {v.status}，不可受理")
            self.vouchers[v.voucher_id] = CabinetVoucher(
                v.voucher_id, v.customer_id, v.customer_name,
                v.quantity, v.quantity, v.origins, v.source_accounts, v.basis_id,
            )

        self.mandates: dict[tuple[str, str, str], Mandate] = {}
        for m in mandates:
            if m.kind not in (SELL, ADVANCE):
                raise ValueError(f"未知委托类型: {m.kind}")
            key = (m.customer_id, m.kind, m.session)
            if key in self.mandates:
                raise ValueError(f"重复委托: {key}")
            self.mandates[key] = m

        self.tickets = list(tickets)
        for t in self.tickets:
            if t.quantity <= 0 or t.price <= 0:
                raise ValueError(f"成交单 {t.ticket_id} 数量与价格必须为正")
        self.cash_available = Q(cash_available)
        self.seg_cash = Q(segregated_cash)
        self.borrow_grid_limit = Q(borrow_grid_limit)
        self.borrow_drawn = Fraction(0)

        self.accounts: dict[str, CustomerAccount] = {}
        mandate_customers = {m.customer_id for m in mandates}
        unknown = mandate_customers - {cv.customer_id for cv in self.vouchers.values()}
        if unknown:
            raise ValueError(f"委托客户没有在册余份凭条: {sorted(unknown)}")
        for cv in self.vouchers.values():
            if cv.customer_id not in mandate_customers:
                continue  # 未委托客户不进本班客户账，其余份不由券柜办理
            self.accounts.setdefault(
                cv.customer_id, CustomerAccount(cv.customer_id, cv.customer_name)
            )
            self.accounts[cv.customer_id].pending_shares += cv.remaining

        self.receipts: list[Receipt] = []
        self._seq = 0
        self.seg_lots: list[SegregatedLot] = []

        # 受理委托即开收据，同班先后随之固定可查
        for m in sorted(mandates, key=lambda x: (x.session, x.accepted_seq)):
            self._emit(
                MANDATE_ACCEPTED, m.session, m.customer_id,
                detail=f"受理{ '代售' if m.kind == SELL else '垫付' }委托 "
                       f"{m.mandate_id}，受理序号 {m.accepted_seq}",
            )

    # ------------------------------------------------------------------ 基础
    def _next_id(self, prefix: str) -> str:
        self._seq += 1
        return f"{prefix}-{self._seq:04d}"

    def _emit(self, rtype: str, session: str, customer_id: Optional[str], **kw) -> Receipt:
        r = Receipt(
            receipt_id=self._next_id("R"), type=rtype, session=session,
            customer_id=customer_id, **kw,
        )
        self.receipts.append(r)
        if customer_id is not None and customer_id in self.accounts:
            self.accounts[customer_id].receipts.append(r.receipt_id)
        return r

    def _customer_remaining(self, customer_id: str) -> Fraction:
        return sum(
            (cv.remaining for cv in self.vouchers.values()
             if cv.customer_id == customer_id),
            Fraction(0),
        )

    def _drain_vouchers(self, customer_id: str, shares: Fraction) -> None:
        """从客户的余份凭条上按份扣减（保留逐张凭条痕迹）。"""
        left = shares
        for cv in self.vouchers.values():
            if cv.customer_id != customer_id or cv.remaining <= 0 or left <= 0:
                continue
            take = min(left, cv.remaining)
            cv.remaining -= take
            left -= take
        if left > 0:
            raise RuntimeError(f"客户 {customer_id} 余份不足以扣减 {shares}")

    def _active_mandates(self, session: str, kind: str) -> list[Mandate]:
        return sorted(
            (m for m in self.mandates.values()
             if m.session == session and m.kind == kind and m.status == ACTIVE),
            key=lambda m: m.accepted_seq,
        )

    # ---------------------------------------------------------- 路径一：代售
    def clear_consignment(self, session: str) -> list[Receipt]:
        """合份代售兑付。返回本次开具的全部收据。"""
        out: list[Receipt] = []
        mandates = self._active_mandates(session, SELL)
        customers = [m.customer_id for m in mandates]
        tickets = sorted(
            (t for t in self.tickets if t.session == session and t.status == COMPLETED),
            key=lambda t: t.seq,
        )

        # 受理委托覆盖到的剩余余份（同班池）
        remaining = {c: self._customer_remaining(c) for c in customers}
        tendered = sum(remaining.values(), Fraction(0))
        lots = tendered.numerator // tendered.denominator  # floor：不足一整股留待
        ticket_qty = sum((t.quantity for t in tickets), Fraction(0))
        executable = min(lots, ticket_qty)

        # 授权不全 / 合不成整股：成交单冻结，不得据此给任何客户入账
        if executable == 0:
            reason = self._block_reason(session, customers, tickets, tendered, lots)
            for t in tickets:
                out.append(self._emit(
                    BLOCKED, session, None, ticket_id=t.ticket_id,
                    shares=t.quantity, unit_price=t.price,
                    cash_amount=t.quantity * t.price, detail=reason,
                ))
            for c in customers:
                if remaining[c] > 0:
                    out.append(self._emit(
                        PENDING, session, c, shares=remaining[c],
                        detail="无可用整股成交，余份留待（券柜不垫付）",
                    ))
            return out

        # 逐张真实成交单结算，按同班受理先后分配实得现金
        for t in tickets:
            pool_shares = sum(remaining.values(), Fraction(0))
            if pool_shares <= 0:
                break
            whole_lots = pool_shares.numerator // pool_shares.denominator
            if t.quantity > whole_lots:
                # 剩余余份凑不齐这张单的整股，整张冻结，不做部分成交
                out.append(self._emit(
                    BLOCKED, session, None, ticket_id=t.ticket_id,
                    shares=t.quantity, unit_price=t.price,
                    cash_amount=t.quantity * t.price,
                    detail=f"在册余份仅能合成 {whole_lots} 整股，成交单 {t.quantity} 整股冻结",
                ))
                break
            # 成交单结算款先进券柜账，再向客户付出，保持现金守恒
            pot = t.quantity * t.price
            self.cash_available += pot
            for c in customers:
                if pot <= 0 or remaining[c] <= 0:
                    continue
                cash = min(remaining[c] * t.price, pot)
                shares_redeemed = cash / t.price
                remaining[c] -= shares_redeemed
                pot -= cash
                self._settle(c, shares_redeemed, cash, t.price, t.ticket_id, session, out)
            if pot != 0:
                raise RuntimeError("代售分配现金未清零，存在有理数错误")

        # 余下未售份额：留待收据（份额本就在留待账上，不重复累计）
        for c in customers:
            if remaining[c] > 0:
                out.append(self._emit(
                    PENDING, session, c, shares=remaining[c],
                    detail="合份代售余下未售份额，留待后续窗口",
                ))
        return out

    def _block_reason(self, session, customers, tickets, tendered, lots) -> str:
        if not tickets:
            return "本班无已完成成交单"
        all_fraction_holders = {
            cv.customer_id for cv in self.vouchers.values() if cv.remaining > 0
        }
        missing = sorted(all_fraction_holders - set(customers))
        if missing:
            return f"共同代售授权未收齐，缺少客户 {missing} 的有效委托，历史成交单不得入账"
        if lots < 1:
            return f"在册余份合计 {tendered} 不足合成一整股，成交单冻结"
        return "成交单不可执行"

    def _settle(self, customer, shares, cash, price, ticket_id, session, out) -> None:
        self._drain_vouchers(customer, shares)
        self.cash_available -= cash  # 成交款已先入柜，兑付时付出
        acct = self.accounts[customer]
        acct.cash += cash
        acct.redeemed_shares += shares
        acct.pending_shares = max(Fraction(0), acct.pending_shares - shares)
        out.append(self._emit(
            SETTLED, session, customer, shares=shares, unit_price=price,
            cash_amount=cash, ticket_id=ticket_id,
            detail=f"合份代售实成交单价 {price}，按受理先后分配",
        ))

    # ---------------------------------------------------------- 路径二：垫付
    def advance_buyout(self, session: str, commitment_price) -> list[Receipt]:
        """券柜按承诺价垫付买入余份；现金额度内执行，不足留 SHORTFALL 收据。"""
        price = Q(commitment_price)
        if price <= 0:
            raise ValueError("承诺价必须为正")
        out: list[Receipt] = []
        for m in self._active_mandates(session, ADVANCE):
            c = m.customer_id
            wanted = self._customer_remaining(c)
            if wanted <= 0:
                continue
            cost = wanted * price
            affordable = self.cash_available / price
            filled = min(wanted, affordable)
            if filled <= 0:
                out.append(self._emit(
                    SHORTFALL, session, c, shares=wanted, unit_price=price,
                    detail=f"可动用现金 {self.cash_available} 为零，垫付未兑现，份额留待",
                ))
                continue

            filled_cost = filled * price
            self.cash_available -= filled_cost
            self._drain_vouchers(c, filled)
            acct = self.accounts[c]
            acct.cash += filled_cost
            acct.redeemed_shares += filled
            acct.pending_shares = max(Fraction(0), acct.pending_shares - filled)

            buy = self._emit(
                SEG_BUY, session, c, shares=filled, unit_price=price,
                cash_amount=filled_cost,
                detail="券柜垫付买入余份，份额入自营隔离账户",
            )
            out.append(buy)
            self.seg_lots.append(
                SegregatedLot(self._first_voucher(c), c, filled, price, buy.receipt_id)
            )
            out.append(self._emit(
                SETTLED, session, c, shares=filled, unit_price=price,
                cash_amount=filled_cost, linked_receipts=(buy.receipt_id,),
                detail=f"按承诺价每股 {price} 垫付兑付",
            ))
            if filled < wanted:
                gap = wanted - filled
                out.append(self._emit(
                    SHORTFALL, session, c, shares=gap, unit_price=price,
                    detail=f"现金额度不足，尚余 {gap} 份未能兑付（对应 {gap * price} 元）",
                ))
        return out

    def _first_voucher(self, customer: str) -> str:
        for cv in self.vouchers.values():
            if cv.customer_id == customer:
                return cv.voucher_id
        raise KeyError(customer)

    # -------------------------------------------------------------- 委托撤回
    def withdraw_mandate(self, customer_id: str, kind: str, session: str,
                         reason: str = "客户撤回") -> Receipt:
        """撤回委托；已兑付部分不动，剩余份额解除委托并开收据。"""
        key = (customer_id, kind, session)
        m = self.mandates.get(key)
        if m is None:
            raise KeyError(f"委托不存在: {key}")
        if m.status == WITHDRAWN:
            raise IllegalStateException(f"委托 {m.mandate_id} 已撤回")
        remaining = self._customer_remaining(customer_id)
        r = self._emit(
            WITHDRAWAL, session, customer_id, shares=remaining,
            detail=f"{reason}；已兑付份额不变，剩余 {remaining} 份解除委托",
        )
        self.mandates[key] = Mandate(
            m.mandate_id, m.customer_id, m.kind, m.session,
            m.accepted_seq, WITHDRAWN, r.receipt_id,
        )
        return r

    # ------------------------------------------------------ 隔离份额日后处置
    def dispose_segregated(self, session: str, sale_price, shares=None) -> Receipt:
        """处置隔离账户中的碎股（日后整股出售），盈亏留隔离账户。"""
        price = Q(sale_price)
        want = Q(shares) if shares is not None else self.seg_holdings()
        if want <= 0 or want > self.seg_holdings():
            raise ValueError("隔离份额数量不足")
        cost = Fraction(0)
        left = want
        for lot in self.seg_lots:
            if left <= 0:
                break
            take = min(lot.shares, left)
            cost += take * lot.cost_price
            lot.shares -= take
            left -= take
        self.seg_lots = [lot for lot in self.seg_lots if lot.shares > 0]
        proceeds = want * price
        self.seg_cash += proceeds  # 处置差额（proceeds-cost）随余额留在隔离账户
        return self._emit(
            SEG_DISPOSAL, session, None, shares=want, unit_price=price,
            cash_amount=proceeds,
            detail=f"隔离份额处置收入 {proceeds}，成本 {cost}，差额 {proceeds - cost} 记自营隔离账户",
        )

    def seg_holdings(self) -> Fraction:
        return sum((lot.shares for lot in self.seg_lots), Fraction(0))

    # -------------------------------------------------------------- 借入网格
    def borrow(self, session: str, amount) -> Receipt:
        amount = Q(amount)
        if amount <= 0:
            raise ValueError("借入金额必须为正")
        if self.borrow_drawn + amount > self.borrow_grid_limit:
            raise IllegalStateException(
                f"借入网格额度不足：上限 {self.borrow_grid_limit}，已用 {self.borrow_drawn}"
            )
        self.borrow_drawn += amount
        self.cash_available += amount
        return self._emit(BORROW, session, None, cash_amount=amount,
                          detail=f"动用借入网格，网格已用 {self.borrow_drawn}/{self.borrow_grid_limit}")

    def repay(self, session: str, amount) -> Receipt:
        amount = Q(amount)
        if amount <= 0 or amount > self.cash_available or amount > self.borrow_drawn:
            raise IllegalStateException("偿还金额超过可动用现金或已借入额")
        self.borrow_drawn -= amount
        self.cash_available -= amount
        return self._emit(REPAY, session, None, cash_amount=amount, detail="偿还借入网格")

    # ------------------------------------------------------------------ 查询
    def redemption_view(self) -> dict:
        """实际兑付 vs 留待份额（只认真实结算收据）。"""
        view = {}
        for cid, acct in self.accounts.items():
            settled_cash = sum(
                (r.cash_amount for r in self.receipts
                 if r.customer_id == cid and r.type == SETTLED),
                Fraction(0),
            )
            settled_shares = sum(
                (r.shares for r in self.receipts
                 if r.customer_id == cid and r.type == SETTLED),
                Fraction(0),
            )
            view[cid] = {
                "customer_name": acct.customer_name,
                "cash_received": settled_cash,
                "redeemed_shares": settled_shares,
                "pending_shares": acct.pending_shares,
                "receipt_ids": tuple(acct.receipts),
            }
        return view

    def clearable_view(self, session: str, commitment_price=None) -> dict:
        """「今天能清哪一份」：两条路径的可办能力预览。

        commitment_price 给出垫付承诺价后，垫付部分给出精确资金估算。
        """
        sell_mandates = self._active_mandates(session, SELL)
        adv_mandates = self._active_mandates(session, ADVANCE)
        sell_customers = [m.customer_id for m in sell_mandates]
        tendered = sum((self._customer_remaining(c) for c in sell_customers), Fraction(0))
        lots = tendered.numerator // tendered.denominator
        tickets = [t for t in self.tickets if t.session == session and t.status == COMPLETED]
        ticket_qty = sum((t.quantity for t in tickets), Fraction(0))

        adv_customers = [m.customer_id for m in adv_mandates]
        if commitment_price is not None:
            price = Q(commitment_price)
            advance_need = sum(
                (self._customer_remaining(c) * price for c in adv_customers),
                Fraction(0),
            )
        else:
            advance_need = None
        return {
            "session": session,
            "consignment": {
                "acceptance_order": tuple(sell_customers),
                "tendered_fractions": tendered,
                "whole_lots": lots,
                "completed_tickets": tuple(t.ticket_id for t in tickets),
                "ticket_shares": ticket_qty,
                "executable_shares": min(lots, ticket_qty),
            },
            "advance": {
                "acceptance_order": tuple(adv_customers),
                "cash_available": self.cash_available,
                "estimated_cost": advance_need,
                "fully_coverable": (
                    advance_need is not None and advance_need <= self.cash_available
                ),
            },
            "borrow_grid": {
                "limit": self.borrow_grid_limit,
                "drawn": self.borrow_drawn,
                "available": self.borrow_grid_limit - self.borrow_drawn,
            },
            "segregated": {
                "holdings": self.seg_holdings(),
                "cash": self.seg_cash,
            },
        }


class IllegalStateException(RuntimeError):
    pass


def build_cabinet(
    *,
    vouchers: list[Voucher],
    mandates: list[Mandate],
    tickets: list[TradeTicket],
    cash_available,
    borrow_grid_limit,
    segregated_cash=Fraction(0),
) -> Cabinet:
    """工厂：从名册席余份凭条与券柜素材组装券柜。"""
    return Cabinet(
        vouchers=vouchers, mandates=mandates, tickets=tickets,
        cash_available=cash_available, borrow_grid_limit=borrow_grid_limit,
        segregated_cash=segregated_cash,
    )
