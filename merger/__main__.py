"""命令行演示：python -m merger

按题面顺序跑完 S1–S4 并打印名册版本、兑付现金、留待份额与真实收据。
"""

from __future__ import annotations

from fractions import Fraction

from merger.registrar import lineage, precombination_holdings
from merger.stories import (
    PRICE,
    advance_payload,
    build_corrected_registry,
    build_initial_registry,
    build_restored_registry,
    consignment_payload,
)
from merger.entries import cabinet_entry
from merger._rational import q_str


def _line(title: str) -> None:
    print("\n" + "=" * 78)
    print(title)
    print("=" * 78)


def _show_vouchers(registry, version=None) -> None:
    for v in registry.active_vouchers(version):
        origins = ", ".join(
            f"{o.batch_id}:旧{o.old_shares}→等值{o.new_equivalent}" for o in v.origins
        )
        owner = v.account_id or f"合并账户{v.source_accounts}"
        print(f"  [{v.status:<9}] {v.voucher_id} {v.kind:<8} {v.customer_name}({v.customer_id}) "
              f"{owner} 数量={q_str(v.quantity)} 依据={v.basis_id} | {origins}")


def _show_receipts(result) -> None:
    for r in result["receipts"]:
        bits = [r["type"], r["session"]]
        if r["customer_id"]:
            bits.append(r["customer_id"])
        if r["shares"]:
            bits.append(f"份={r['shares']}")
        if r["cash_amount"]:
            bits.append(f"现金={r['cash_amount']}")
        if r["ticket_id"]:
            bits.append(r["ticket_id"])
        print("  - " + " | ".join(bits) + f"  {r['detail']}")


def _show_redemption(result) -> None:
    for cid, row in result["redemption"].items():
        print(f"  {row['customer_name']}({cid}): 实收现金={q_str(row['cash_received'])} "
              f"实兑份={q_str(row['redeemed_shares'])} 留待份={q_str(row['pending_shares'])}")


def main() -> None:
    # ---- S1 首发名册 -------------------------------------------------------
    _line("S1 首发登记：3 旧股合 1 新股；甲两互通账户各 2、乙 2")
    registry, first = build_initial_registry()
    _show_vouchers(registry)
    pre = precombination_holdings(registry, "JIA")
    print("  甲组合前原份额（按账户/批次可查回）:")
    for row in pre["rows"]:
        print(f"    {row['account_id']} {row['batch_id']} 旧股={q_str(row['old_shares'])} "
              f"等值新股={q_str(row['new_equivalent'])} 在途未确认={q_str(row['in_transit_unconfirmed'])}")
    assert registry.customer_whole("JIA") == Fraction(1)
    assert registry.customer_fraction("JIA") == Fraction(1, 3)
    assert registry.customer_fraction("YI") == Fraction(2, 3)

    # ---- S1a 正常例·代售 ---------------------------------------------------
    _line("S1a 合份代售：共同成交单 1 新股 @12，按受理先后（甲→乙）分配")
    r_sell = cabinet_entry(consignment_payload(registry, "session-1"))
    _show_receipts(r_sell)
    _show_redemption(r_sell)
    assert r_sell["redemption"]["JIA"]["cash_received"] == "4"
    assert r_sell["redemption"]["YI"]["cash_received"] == "8"

    # ---- S1b 正常例·垫付 ---------------------------------------------------
    _line("S1b 券柜垫付：承诺价每股 12，额度 12，余份入自营隔离账户")
    r_adv = cabinet_entry(advance_payload(registry, "session-1", cash=Fraction(12)))
    _show_receipts(r_adv)
    _show_redemption(r_adv)
    assert r_adv["redemption"]["JIA"]["cash_received"] == "4"
    assert r_adv["redemption"]["YI"]["cash_received"] == "8"
    assert r_adv["segregated"]["holdings"] == "1"  # 1/3 + 2/3

    # ---- S2 上游更正 -------------------------------------------------------
    _line("S2 上游改正：甲二账户有效交割量 2→0，旧凭条作废、新依据留痕")
    corrected = build_corrected_registry(registry)
    _show_vouchers(registry)
    assert registry.customer_fraction("JIA") == Fraction(2, 3)
    assert registry.customer_fraction("YI") == Fraction(2, 3)
    chain = lineage(registry, first["vouchers"][0]["voucher_id"])
    print("  凭条沿革: " + " → ".join(
        f"{v.voucher_id}({v.status},{q_str(v.quantity)})" for v in chain))

    _line("S2a 更正后代售：池内 4/3 仅合成 1 整股，至少 1/3 未售留待")
    r2_sell = cabinet_entry(consignment_payload(registry, "session-1"))
    _show_receipts(r2_sell)
    _show_redemption(r2_sell)
    pending_total = sum(
        (Fraction(row["pending_shares"]) for row in r2_sell["redemption"].values()), Fraction(0))
    assert pending_total == Fraction(1, 3)

    _line("S2b 更正后垫付：12 元额度只能兑 1 整股，SHORTFALL 收据留未兑份")
    r2_adv = cabinet_entry(advance_payload(registry, "session-1", cash=Fraction(12)))
    _show_receipts(r2_adv)
    _show_redemption(r2_adv)
    assert any(rc["type"] == "SHORTFALL" for rc in r2_adv["receipts"])

    # ---- S3 恢复原名册 + 撤乙代售 ------------------------------------------
    _line("S3 恢复原名册，仅撤乙的代售授权：历史 12 元成交单不得给乙入账")
    build_restored_registry(registry)
    _show_vouchers(registry)
    r3 = cabinet_entry(consignment_payload(
        registry, "session-1",
        withdrawals=[{"customer_id": "YI", "kind": "SELL", "reason": "乙撤回代售授权"}],
    ))
    _show_receipts(r3)
    _show_redemption(r3)
    assert r3["redemption"]["YI"]["cash_received"] == "0"
    assert any(rc["type"] == "BLOCKED" for rc in r3["receipts"])

    # ---- S4 再做一班：只有甲、4 元、无成交 ---------------------------------
    _line("S4 session-2：只有甲同意，券柜仅 4 元，市场窗口无整股成交")
    jia_only_sell = [m for m in consignment_payload(registry, "session-2")["mandates"]
                     if m["customer_id"] == "JIA"]
    r4_sell = cabinet_entry(consignment_payload(
        registry, "session-2", tickets=[], mandates=jia_only_sell))
    print("  [代售路径]")
    _show_receipts(r4_sell)
    assert r4_sell["redemption"]["JIA"]["cash_received"] == "0"
    assert r4_sell["redemption"]["JIA"]["pending_shares"] == "1/3"

    jia_only_adv = [m for m in advance_payload(registry, "session-2", cash=Fraction(4))["mandates"]
                    if m["customer_id"] == "JIA"]
    r4_adv = cabinet_entry(advance_payload(
        registry, "session-2", cash=Fraction(4), mandates=jia_only_adv))
    print("  [垫付路径]")
    _show_receipts(r4_adv)
    _show_redemption(r4_adv)
    assert r4_adv["redemption"]["JIA"]["cash_received"] == "4"
    assert r4_adv["redemption"]["JIA"]["redeemed_shares"] == "1/3"
    assert r4_adv["cash_remaining"] == Fraction(0)

    print("\n全部场景断言通过。")


if __name__ == "__main__":
    main()
