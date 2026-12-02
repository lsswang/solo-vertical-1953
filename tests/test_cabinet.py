"""券柜测试：两条兑付路径、撤回冻结、额度短缺、隔离账户、借入网格。"""

from __future__ import annotations

import unittest
from fractions import Fraction as F

from merger._rational import to_jsonable
from merger.cabinet import (
    ADVANCE,
    BLOCKED,
    BORROW,
    PENDING,
    SEG_BUY,
    SEG_DISPOSAL,
    SETTLED,
    SHORTFALL,
    WITHDRAWAL,
    Cabinet,
    Mandate,
    TradeTicket,
)
from merger.cabinet import IllegalStateException
from merger.registrar import Voucher, VoucherOrigin
from merger.entries import cabinet_entry


def _fraction_voucher(vid, customer, name, qty):
    return Voucher(
        vid, "FRACTION", customer, name, None, qty,
        (VoucherOrigin("B1", qty * 3, qty),), ("acct",), "BASIS-X", 0,
    )


def _mandate(mid, customer, kind, session, seq, status="ACTIVE"):
    return Mandate(mid, customer, kind, session, seq, status)


def _ticket(tid, session, qty, price, seq=1):
    return TradeTicket(tid, session, qty, price, seq)


def _cabinet(vouchers, mandates, tickets=None, cash=F(0), grid=F(100)):
    return Cabinet(
        vouchers=vouchers, mandates=mandates, tickets=tickets or [],
        cash_available=cash, borrow_grid_limit=grid,
    )


class ConsignmentTest(unittest.TestCase):
    def setUp(self):
        self.v_jia = _fraction_voucher("VF-J", "JIA", "甲", F(1, 3))
        self.v_yi = _fraction_voucher("VF-Y", "YI", "乙", F(2, 3))
        self.mandates = [
            _mandate("m1", "JIA", "SELL", "s1", 1),
            _mandate("m2", "YI", "SELL", "s1", 2),
        ]

    def test_normal_consignment_distributes_by_acceptance_order(self):
        cab = _cabinet(
            [self.v_jia, self.v_yi], self.mandates,
            [_ticket("tk1", "s1", F(1), F(12))],
        )
        cab.clear_consignment("s1")
        view = cab.redemption_view()
        self.assertEqual(view["JIA"]["cash_received"], F(4))
        self.assertEqual(view["YI"]["cash_received"], F(8))
        self.assertEqual(view["JIA"]["redeemed_shares"], F(1, 3))
        self.assertEqual(view["YI"]["redeemed_shares"], F(2, 3))
        # 成交款过柜即付清，券柜不占自有现金
        self.assertEqual(cab.cash_available, F(0))
        self.assertTrue(any(r.type == SETTLED and r.ticket_id == "tk1" for r in cab.receipts))

    def test_corrected_pool_leaves_at_least_one_third_unsold(self):
        # 甲 2/3 + 乙 2/3 = 4/3，仅一张一整股成交单
        v_jia = _fraction_voucher("VF-J2", "JIA", "甲", F(2, 3))
        v_yi = _fraction_voucher("VF-Y2", "YI", "乙", F(2, 3))
        cab = _cabinet(
            [v_jia, v_yi], self.mandates, [_ticket("tk1", "s1", F(1), F(12))],
        )
        cab.clear_consignment("s1")
        view = cab.redemption_view()
        # 受理先后：甲先兑满 2/3（8 元），乙只兑 1/3（4 元），余 1/3 留待
        self.assertEqual(view["JIA"]["cash_received"], F(8))
        self.assertEqual(view["YI"]["cash_received"], F(4))
        self.assertEqual(view["YI"]["pending_shares"], F(1, 3))
        self.assertTrue(any(r.type == PENDING for r in cab.receipts))
        self.assertEqual(
            sum((a.pending_shares for a in cab.accounts.values()), F(0)), F(1, 3))

    def test_withdrawn_mandate_blocks_historical_ticket(self):
        cab = _cabinet(
            [self.v_jia, self.v_yi], self.mandates,
            [_ticket("tk1", "s1", F(1), F(12))],
        )
        cab.withdraw_mandate("YI", "SELL", "s1", reason="乙撤回")
        cab.clear_consignment("s1")
        self.assertEqual(cab.redemption_view()["YI"]["cash_received"], F(0))
        self.assertEqual(cab.redemption_view()["JIA"]["cash_received"], F(0))
        blocked = [r for r in cab.receipts if r.type == BLOCKED]
        self.assertEqual(len(blocked), 1)
        self.assertEqual(blocked[0].cash_amount, F(12))  # 历史 12 元成交单冻结
        self.assertTrue(any(r.type == WITHDRAWAL for r in cab.receipts))

    def test_no_ticket_means_pending_and_no_self_funded_cash(self):
        cab = _cabinet([self.v_jia], [self.mandates[0]], [], cash=F(0))
        cab.clear_consignment("s1")
        self.assertEqual(cab.redemption_view()["JIA"]["cash_received"], F(0))
        self.assertEqual(cab.redemption_view()["JIA"]["pending_shares"], F(1, 3))
        self.assertTrue(any(r.type == PENDING for r in cab.receipts))

    def test_ticket_too_large_is_frozen_whole(self):
        # 池内仅 1/3，凑不出一整股，整张成交单冻结
        cab = _cabinet(
            [self.v_jia], [self.mandates[0]], [_ticket("tk1", "s1", F(1), F(12))],
        )
        cab.clear_consignment("s1")
        self.assertTrue(any(r.type == BLOCKED for r in cab.receipts))
        self.assertEqual(cab.redemption_view()["JIA"]["cash_received"], F(0))


class AdvanceTest(unittest.TestCase):
    def test_advance_normal_buys_all_into_segregated_account(self):
        vouchers = [
            _fraction_voucher("VF-J", "JIA", "甲", F(1, 3)),
            _fraction_voucher("VF-Y", "YI", "乙", F(2, 3)),
        ]
        mandates = [
            _mandate("m1", "JIA", ADVANCE, "s1", 1),
            _mandate("m2", "YI", ADVANCE, "s1", 2),
        ]
        cab = _cabinet(vouchers, mandates, cash=F(12))
        cab.advance_buyout("s1", F(12))
        view = cab.redemption_view()
        self.assertEqual(view["JIA"]["cash_received"], F(4))
        self.assertEqual(view["YI"]["cash_received"], F(8))
        self.assertEqual(cab.cash_available, F(0))
        self.assertEqual(cab.seg_holdings(), F(1))
        self.assertTrue(any(r.type == SEG_BUY for r in cab.receipts))

    def test_advance_shortfall_emits_receipt_and_keeps_pending(self):
        vouchers = [
            _fraction_voucher("VF-J", "JIA", "甲", F(2, 3)),
            _fraction_voucher("VF-Y", "YI", "乙", F(2, 3)),
        ]
        mandates = [
            _mandate("m1", "JIA", ADVANCE, "s1", 1),
            _mandate("m2", "YI", ADVANCE, "s1", 2),
        ]
        cab = _cabinet(vouchers, mandates, cash=F(12))
        cab.advance_buyout("s1", F(12))
        view = cab.redemption_view()
        # 甲先兑 2/3=8 元；剩 4 元只兑乙 1/3，乙余 1/3 留 SHORTFALL
        self.assertEqual(view["JIA"]["cash_received"], F(8))
        self.assertEqual(view["YI"]["cash_received"], F(4))
        self.assertEqual(view["YI"]["pending_shares"], F(1, 3))
        shortfall = [r for r in cab.receipts if r.type == SHORTFALL]
        self.assertEqual(len(shortfall), 1)
        self.assertEqual(shortfall[0].shares, F(1, 3))
        self.assertEqual(cab.seg_holdings(), F(1))

    def test_advance_zero_cash_all_shortfall(self):
        v = _fraction_voucher("VF-J", "JIA", "甲", F(1, 3))
        cab = _cabinet([v], [_mandate("m1", "JIA", ADVANCE, "s1", 1)], cash=F(0))
        cab.advance_buyout("s1", F(12))
        self.assertEqual(cab.redemption_view()["JIA"]["cash_received"], F(0))
        self.assertTrue(any(r.type == SHORTFALL for r in cab.receipts))

    def test_second_session_only_jia_four_yuan(self):
        v = _fraction_voucher("VF-J", "JIA", "甲", F(1, 3))
        cab = _cabinet([v], [_mandate("m1", "JIA", ADVANCE, "s2", 1)], cash=F(4))
        cab.advance_buyout("s2", F(12))
        view = cab.redemption_view()
        self.assertEqual(view["JIA"]["cash_received"], F(4))
        self.assertEqual(view["JIA"]["redeemed_shares"], F(1, 3))
        self.assertEqual(view["JIA"]["pending_shares"], F(0))
        self.assertEqual(cab.cash_available, F(0))

    def test_segregated_disposal_records_difference_in_isolation(self):
        v = _fraction_voucher("VF-J", "JIA", "甲", F(1))
        cab = _cabinet([v], [_mandate("m1", "JIA", ADVANCE, "s1", 1)], cash=F(12))
        cab.advance_buyout("s1", F(12))
        # 日后以 15 元整股处置：成本 12，差额 3 留隔离账户
        receipt = cab.dispose_segregated("s3", F(15), F(1))
        self.assertEqual(receipt.type, SEG_DISPOSAL)
        self.assertEqual(cab.seg_holdings(), F(0))
        self.assertEqual(cab.seg_cash, F(15))
        self.assertIn("差额 3", receipt.detail)

    def test_borrow_grid_enforces_limit_and_receipts(self):
        v = _fraction_voucher("VF-J", "JIA", "甲", F(1, 3))
        cab = _cabinet(
            [v], [_mandate("m1", "JIA", ADVANCE, "s1", 1)],
            cash=F(0), grid=F(10),
        )
        cab.borrow("s1", F(4))
        self.assertEqual(cab.cash_available, F(4))
        self.assertTrue(any(r.type == BORROW for r in cab.receipts))
        with self.assertRaises(IllegalStateException):
            cab.borrow("s1", F(7))  # 超网格
        cab.advance_buyout("s1", F(12))
        self.assertEqual(cab.redemption_view()["JIA"]["cash_received"], F(4))
        # 已无现金可还
        with self.assertRaises(IllegalStateException):
            cab.repay("s1", F(4))


class CabinetGuardsTest(unittest.TestCase):
    def test_mandate_without_voucher_rejected(self):
        v = _fraction_voucher("VF-J", "JIA", "甲", F(1, 3))
        with self.assertRaises(ValueError):
            _cabinet([v], [_mandate("m1", "GHOST", "GHOST", "SELL", "s1", 1)])

    def test_double_withdraw_rejected(self):
        v = _fraction_voucher("VF-J", "JIA", "甲", F(1, 3))
        cab = _cabinet([v], [_mandate("m1", "JIA", "SELL", "s1", 1)])
        cab.withdraw_mandate("JIA", "SELL", "s1")
        with self.assertRaises(IllegalStateException):
            cab.withdraw_mandate("JIA", "SELL", "s1")

    def test_same_name_customers_kept_apart_at_cabinet(self):
        v1 = _fraction_voucher("VF-1", "K1", "同名", F(2, 3))
        v2 = _fraction_voucher("VF-2", "K2", "同名", F(2, 3))
        cab = _cabinet(
            [v1, v2],
            [_mandate("m1", "K1", "SELL", "s1", 1),
             _mandate("m2", "K2", "SELL", "s1", 2)],
            [_ticket("tk1", "s1", F(1), F(12))],
        )
        cab.clear_consignment("s1")
        # 两份 2/3 合 4/3，按各自客户独立入账，互不领取
        self.assertEqual(cab.redemption_view()["K1"]["cash_received"], F(8))
        self.assertEqual(cab.redemption_view()["K2"]["cash_received"], F(4))
        self.assertEqual(cab.redemption_view()["K2"]["pending_shares"], F(1, 3))

    def test_entry_mode_validation(self):
        payload = {
            "vouchers": [to_jsonable(_fraction_voucher("VF-J", "JIA", "甲", F(1, 3)))],
            "mandates": [{"mandate_id": "m1", "customer_id": "JIA",
                          "kind": "SELL", "session": "s1", "accepted_seq": 1}],
            "tickets": [], "cash_available": "0", "borrow_grid_limit": "0",
            "mode": "bogus", "session": "s1",
        }
        with self.assertRaises(ValueError):
            cabinet_entry(payload)

    def test_advance_requires_commitment_price(self):
        payload = {
            "vouchers": [to_jsonable(_fraction_voucher("VF-J", "JIA", "甲", F(1, 3)))],
            "mandates": [{"mandate_id": "m1", "customer_id": "JIA",
                          "kind": ADVANCE, "session": "s1", "accepted_seq": 1}],
            "tickets": [], "cash_available": "4", "borrow_grid_limit": "0",
            "mode": "advance", "session": "s1",
        }
        with self.assertRaises(ValueError):
            cabinet_entry(payload)


if __name__ == "__main__":
    unittest.main()
