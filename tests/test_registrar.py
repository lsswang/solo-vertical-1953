"""名册席测试：在途归属、批次留痕、客户级取整、同客户合并、更正沿革。"""

from __future__ import annotations

import unittest
from fractions import Fraction as F

from merger.registrar import (
    Account,
    Batch,
    Delivery,
    Position,
    Registry,
    compute_registry,
    correct_registry,
    lineage,
    precombination_holdings,
)
from merger.registrar import IllegalStateException
from merger.entries import registrar_entry

B1, B2 = "B1", "B2"


def _batches():
    return [Batch(B1, "批次一"), Batch(B2, "批次二")]


def _accounts():
    return [
        Account("a1", "C1", "张三", merge_group="M"),
        Account("a2", "C1", "张三", merge_group="M"),
        Account("a3", "C2", "李四", merge_group="M"),
    ]


class RegistrarBasicsTest(unittest.TestCase):
    def test_three_old_to_one_new_customer_level_rounding(self):
        # 同客户两个账户各 2 旧股：客户级 4/3 → 1 整股 + 1/3 余份
        reg = Registry()
        compute_registry(
            reg, batches=_batches(), accounts=_accounts(),
            positions=[Position("a1", B1, F(2)), Position("a2", B1, F(2))],
            deliveries=[], old_per_new=3, effective_time="t1",
        )
        self.assertEqual(reg.customer_whole("C1"), F(1))
        self.assertEqual(reg.customer_fraction("C1"), F(1, 3))
        whole = reg.whole_vouchers()[0]
        self.assertIsNone(whole.account_id)  # 跨账户合并，不挂单一账户
        self.assertEqual(whole.source_accounts, ("a1", "a2"))

    def test_unconfirmed_delivery_remains_with_original_holder(self):
        reg = Registry()
        compute_registry(
            reg, batches=_batches(), accounts=_accounts(),
            positions=[Position("a1", B1, F(3)), Position("a3", B1, F(0))],
            deliveries=[Delivery("d1", B1, "a1", "a3", F(2), confirmed=False)],
            old_per_new=3, effective_time="t1",
        )
        basis = reg.basis()
        res = basis.deliveries[0]
        self.assertFalse(res.confirmed)
        self.assertEqual(res.attributed_to, "a1")  # 未确认归原持有人
        # a1 仍持 3 旧股 → 1 整股，a3 无份额；在途 2 股标注在 a1 名下
        self.assertEqual(reg.customer_whole("C1"), F(1))
        self.assertEqual(reg.customer_whole("C2"), F(0))
        cell_a1 = next(c for c in basis.cells if c.account_id == "a1")
        self.assertEqual(cell_a1.in_transit_unconfirmed, F(2))

    def test_confirmed_delivery_transfers_then_correction_leaves_new_basis(self):
        reg = Registry()
        payload_common = dict(
            batches=_batches(), accounts=_accounts(),
            # a1 自留 2（B1），另有 2（B2）交割给同客户的 a2
            positions=[
                Position("a1", B1, F(2)),
                Position("a1", B2, F(2)),
                Position("a2", B1, F(0)),
            ],
            old_per_new=3, effective_time="t1",
        )
        compute_registry(
            reg, **payload_common,
            deliveries=[Delivery("d1", B2, "a1", "a2", F(2), confirmed=True)],
            note="首发",
        )
        # 客户 C1 合计 4 旧股：等值 4/3 → 整 1、余 1/3
        self.assertEqual(reg.customer_whole("C1"), F(1))
        self.assertEqual(reg.customer_fraction("C1"), F(1, 3))

        # 改正：有效交割量 2→0，B2 的 2 股回原持有人 a1（仍属同客户 C1）
        correct_registry(
            reg, **{**payload_common, "effective_time": "t2", "note": "交割改正"},
            deliveries=[Delivery("d1", B2, "a1", "a2", F(0), confirmed=True)],
        )
        self.assertEqual(reg.current_version, 1)
        # 总量未变（股仍在 C1 内），但批次归属改变：a2 不再持 B2
        self.assertEqual(reg.customer_whole("C1"), F(1))
        self.assertEqual(reg.customer_fraction("C1"), F(1, 3))
        basis = reg.basis()
        self.assertIn("改正后有效交割量为 0", basis.deliveries[0].note)
        a2_cells = [c for c in basis.cells if c.account_id == "a2"]
        self.assertTrue(all(c.old_shares == 0 for c in a2_cells))
        a1_b2 = next(c for c in basis.cells if c.account_id == "a1" and c.batch_id == B2)
        self.assertEqual(a1_b2.old_shares, F(2))  # 回归原持有人
        # 旧凭条全部作废，新凭条带新依据
        self.assertTrue(all(v.status == "SUPERSEDED" for v in reg.versions[0]["vouchers"]))
        self.assertTrue(all(v.status == "ACTIVE" for v in reg.active_vouchers()))
        self.assertEqual({v.basis_id for v in reg.active_vouchers()}, {basis.basis_id})

    def test_lineage_chain_walks_supersession_including_cross_kind(self):
        reg = Registry()
        compute_registry(
            reg, batches=_batches(), accounts=_accounts(),
            positions=[Position("a1", B1, F(4))], deliveries=[],
            old_per_new=3, effective_time="t1",
        )
        first_whole = reg.whole_vouchers()[0].voucher_id
        # 改成 2 旧股：整股消失，仅余 2/3
        correct_registry(
            reg, batches=_batches(), accounts=_accounts(),
            positions=[Position("a1", B1, F(2))], deliveries=[],
            old_per_new=3, effective_time="t2", note="缩量",
        )
        chain = lineage(reg, first_whole)
        self.assertEqual(len(chain), 2)
        self.assertEqual(chain[0].kind, "WHOLE")
        self.assertEqual(chain[1].kind, "FRACTION")
        self.assertEqual(chain[1].quantity, F(2, 3))
        self.assertIn(first_whole, chain[1].supersedes)

    def test_same_named_different_customers_never_merge(self):
        accounts = [
            Account("x1", "K1", "同名", merge_group="M"),
            Account("x2", "K2", "同名", merge_group="M"),
        ]
        reg = Registry()
        compute_registry(
            reg, batches=_batches(), accounts=accounts,
            positions=[Position("x1", B1, F(2)), Position("x2", B1, F(2))],
            deliveries=[], old_per_new=3, effective_time="t1",
        )
        fracs = reg.fraction_vouchers()
        self.assertEqual(len(fracs), 2)  # 两张独立 2/3，不得合成 4/3
        owners = {v.customer_id for v in fracs}
        self.assertEqual(owners, {"K1", "K2"})
        self.assertTrue(all(v.quantity == F(2, 3) for v in fracs))

    def test_cross_merge_group_rejected(self):
        accounts = [
            Account("g1", "C9", "王五", merge_group="M1"),
            Account("g2", "C9", "王五", merge_group="M2"),
        ]
        reg = Registry()
        with self.assertRaises(ValueError):
            compute_registry(
                reg, batches=_batches(), accounts=accounts,
                positions=[Position("g1", B1, F(1)), Position("g2", B1, F(1))],
                deliveries=[], old_per_new=3, effective_time="t1",
            )

    def test_over_delivery_rejected(self):
        reg = Registry()
        with self.assertRaises(ValueError):
            compute_registry(
                reg, batches=_batches(), accounts=_accounts(),
                positions=[Position("a1", B1, F(1))],
                deliveries=[Delivery("d1", B1, "a1", "a3", F(2), confirmed=True)],
                old_per_new=3, effective_time="t1",
            )

    def test_precombination_query_and_rational_sealing(self):
        reg = Registry()
        compute_registry(
            reg, batches=_batches(), accounts=_accounts(),
            positions=[Position("a1", B1, F(2)), Position("a2", B2, F(2))],
            deliveries=[], old_per_new=3, effective_time="t1",
        )
        view = precombination_holdings(reg, "C1")
        self.assertEqual(view["old_shares_total"], F(4))
        self.assertEqual(view["new_equivalent_total"], F(4, 3))
        self.assertEqual(len(view["rows"]), 2)  # 两批次来源可逐笔查回
        # 凭条 origins 封住原始出清批次
        frac = reg.fraction_vouchers()[0]
        self.assertEqual({o.batch_id for o in frac.origins}, {B1, B2})

    def test_correct_without_initial_version_raises(self):
        with self.assertRaises(IllegalStateException):
            correct_registry(
                Registry(), batches=_batches(), accounts=_accounts(),
                positions=[], deliveries=[], old_per_new=3,
                effective_time="t", note="x",
            )

    def test_dict_entry_accepts_rational_strings(self):
        payload = {
            "action": "compute",
            "old_per_new": "3",
            "effective_time": "t1",
            "batches": [{"batch_id": B1}],
            "accounts": [
                {"account_id": "a1", "customer_id": "C1", "customer_name": "甲"},
            ],
            "positions": [{"account_id": "a1", "batch_id": B1, "old_shares": "2"}],
            "deliveries": [],
            "query_customer": "C1",
        }
        out = registrar_entry(payload)
        self.assertEqual(out["vouchers"][0]["quantity"], "2/3")
        self.assertEqual(out["precombination"]["old_shares_total"], "2")


if __name__ == "__main__":
    unittest.main()
