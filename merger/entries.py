"""两个可替换输入的程序入口。

* :func:`registrar_entry` —— 名册席入口：吃名册输入（首发或上游更正），
  返回版本化名册结果，可查回组合前原份额与凭条沿革。
* :func:`cabinet_entry` —— 券柜入口：吃名册席产出的余份凭条与券柜素材，
  按 payload 选定 ``consignment``（合份代售）或 ``advance``（券柜垫付），
  返回实际兑付、留待与全部真实收据。

两者都接受普通字典（可由 JSON 载入），有理数以 ``"p/q"`` 字符串传入。
"""

from __future__ import annotations

import json
from pathlib import Path

from merger._rational import Q, to_jsonable
from merger.registrar import (
    Account,
    Batch,
    Delivery,
    Position,
    Registry,
    Voucher,
    VoucherOrigin,
    compute_registry,
    correct_registry,
    precombination_holdings,
)
from merger.cabinet import (
    Cabinet,
    Mandate,
    TradeTicket,
    build_cabinet,
)


# ---------------------------------------------------------------------------
# 名册席入口
# ---------------------------------------------------------------------------
def _parse_registrar_payload(payload: dict):
    def _as(cls, item):
        return item if isinstance(item, cls) else cls(**item)

    batches = [_as(Batch, b) for b in payload.get("batches", [])]
    accounts = [_as(Account, a) for a in payload.get("accounts", [])]
    positions = [
        p if isinstance(p, Position)
        else Position(p["account_id"], p["batch_id"], Q(p["old_shares"]))
        for p in payload.get("positions", [])
    ]
    deliveries = [
        d if isinstance(d, Delivery)
        else Delivery(
            d["delivery_id"], d["batch_id"], d["from_account"], d["to_account"],
            Q(d["shares"]), bool(d["confirmed"]),
        )
        for d in payload.get("deliveries", [])
    ]
    return batches, accounts, positions, deliveries


def registrar_entry(payload: dict) -> dict:
    """名册席程序入口。

    payload 字段：
      action: "compute"（首发）或 "correct"（上游更正）
      registry: 可选，复用已有 Registry 对象；缺省新建
      old_per_new / effective_time / note
      batches / accounts / positions / deliveries
      query_customer: 可选，附带回该客户组合前原份额
    """
    registry: Registry = payload.get("registry") or Registry()
    batches, accounts, positions, deliveries = _parse_registrar_payload(payload)
    common = dict(
        batches=batches, accounts=accounts, positions=positions,
        deliveries=deliveries, old_per_new=payload["old_per_new"],
        effective_time=payload["effective_time"],
        note=payload.get("note", ""),
    )
    action = payload.get("action", "compute")
    if action == "compute":
        snapshot = compute_registry(registry, **common)
    elif action == "correct":
        snapshot = correct_registry(registry, **common)
    else:
        raise ValueError(f"未知名册动作: {action}")

    result = {
        "registry": registry,
        "version": snapshot["version"],
        "basis_id": snapshot["basis"].basis_id,
        "vouchers": [to_jsonable(v) for v in snapshot["vouchers"]],
        "attribution_basis": to_jsonable(snapshot["basis"]),
        "supersedes": list(snapshot["supersedes"]),
    }
    if payload.get("query_customer"):
        result["precombination"] = to_jsonable(
            precombination_holdings(registry, payload["query_customer"])
        )
    return result


# ---------------------------------------------------------------------------
# 券柜入口
# ---------------------------------------------------------------------------
def _parse_voucher(data: dict) -> Voucher:
    return Voucher(
        voucher_id=data["voucher_id"],
        kind=data["kind"],
        customer_id=data["customer_id"],
        customer_name=data["customer_name"],
        account_id=data.get("account_id"),
        quantity=Q(data["quantity"]),
        origins=tuple(
            VoucherOrigin(o["batch_id"], Q(o["old_shares"]), Q(o["new_equivalent"]))
            for o in data["origins"]
        ),
        source_accounts=tuple(data["source_accounts"]),
        basis_id=data["basis_id"],
        version=data["version"],
        status=data.get("status", "ACTIVE"),
        supersedes=tuple(data.get("supersedes", ())),
        corrected_by=data.get("corrected_by"),
    )


def cabinet_entry(payload: dict) -> dict:
    """券柜程序入口。

    payload 字段：
      vouchers: 名册席当前 ACTIVE 余份凭条（dict 或 Voucher）
      mandates: [{mandate_id, customer_id, kind(SELL/ADVANCE), session, accepted_seq}]
      tickets:  [{ticket_id, session, quantity, price, seq}]
      cash_available / borrow_grid_limit / segregated_cash
      mode: "consignment" 或 "advance"
      session: 受理班次
      commitment_price: 垫付模式必填，代售模式可缺省
      withdrawals: 可选 [{customer_id, kind, session, reason}]，先于兑付执行
      dispose: 可选 [{session, price, shares}]，兑付后处置隔离份额
      borrow / repay: 可选 [{session, amount}]
    """
    raw_vouchers = payload["vouchers"]
    vouchers = [
        v if isinstance(v, Voucher) else _parse_voucher(v) for v in raw_vouchers
    ]
    mandates = [
        Mandate(
            m["mandate_id"], m["customer_id"], m["kind"], m["session"],
            int(m["accepted_seq"]), m.get("status", "ACTIVE"),
            m.get("withdrawal_receipt"),
        )
        for m in payload.get("mandates", [])
    ]
    tickets = [
        TradeTicket(
            t["ticket_id"], t["session"], Q(t["quantity"]), Q(t["price"]),
            int(t["seq"]), t.get("status", "COMPLETED"),
        )
        for t in payload.get("tickets", [])
    ]
    cabinet: Cabinet = build_cabinet(
        vouchers=vouchers,
        mandates=mandates,
        tickets=tickets,
        cash_available=Q(payload.get("cash_available", 0)),
        borrow_grid_limit=Q(payload.get("borrow_grid_limit", 0)),
        segregated_cash=Q(payload.get("segregated_cash", 0)),
    )

    session = payload["session"]
    emitted: list = []
    # 撤回先执行：被撤委托不参与本班任何兑付
    for w in payload.get("withdrawals", []):
        emitted.append(cabinet.withdraw_mandate(
            w["customer_id"], w["kind"], w.get("session", session),
            w.get("reason", "客户撤回"),
        ))
    for b in payload.get("borrow", []):
        emitted.append(cabinet.borrow(b.get("session", session), b["amount"]))

    mode = payload["mode"]
    if mode == "consignment":
        emitted.extend(cabinet.clear_consignment(session))
    elif mode == "advance":
        if "commitment_price" not in payload:
            raise ValueError("垫付模式必须提供 commitment_price")
        emitted.extend(cabinet.advance_buyout(session, payload["commitment_price"]))
    else:
        raise ValueError(f"未知券柜模式: {mode}（仅 consignment / advance）")

    for d in payload.get("dispose", []):
        emitted.append(cabinet.dispose_segregated(
            d.get("session", session), d["price"], d.get("shares"),
        ))
    for r in payload.get("repay", []):
        emitted.append(cabinet.repay(r.get("session", session), r["amount"]))

    return {
        "cabinet": cabinet,
        "mode": mode,
        "session": session,
        "receipts": [to_jsonable(r) for r in cabinet.receipts],
        "redemption": to_jsonable(cabinet.redemption_view()),
        "clearable": to_jsonable(
            cabinet.clearable_view(
                session, payload.get("commitment_price")
            )
        ),
        "cash_remaining": cabinet.cash_available,
        "segregated": to_jsonable({
            "holdings": cabinet.seg_holdings(),
            "cash": cabinet.seg_cash,
            "lots": cabinet.seg_lots,
        }),
    }


def load_payload(path: str | Path) -> dict:
    """从 JSON 文件载入入口 payload。"""
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)
