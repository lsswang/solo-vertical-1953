"""题面标准剧本的数据与演示。

以三旧股合成一新股（old_per_new=3）为例，覆盖：

* S1 正常例：甲（两个互通账户各 2 旧股）、乙（2 旧股），代售 / 垫付两法
  均向甲兑 4 元、乙兑 8 元；
* S2 上游更正：甲一账户生效前有效交割量 2→0，甲余份 2/3，与乙共 4/3，
  代售仅成交一整股时至少留 1/3 未售；垫付在 12 元额度内同样不能全兑；
* S3 恢复原名册、仅撤乙的代售授权：历史 12 元成交单不得给乙入账；
* S4 再做一班（session-2）：只有甲及时同意、券柜仅 4 元、无整股成交，
  代售待办，垫付只兑得甲的 1/3；撤回与未兑现均有真实收据。

另在测试中覆盖：未确认交割归原持有人、同名不同客户不得互领、
隔离份额日后处置差额、借入网格。
"""

from __future__ import annotations

from fractions import Fraction

from merger.registrar import Account, Batch, Delivery, Position, Registry
from merger.entries import cabinet_entry, registrar_entry

F = Fraction
BATCH_ALPHA = "BATCH-ALPHA"
BATCH_BING = "BATCH-BING"
PRICE = 12

# 受理先后固定：甲先、乙后（券柜可查看的同班受理序号）
ACCEPT_ORDER = {"JIA": 1, "YI": 2}


# ---------------------------------------------------------------------------
# 名册输入（首发 / 更正 / 恢复）
# ---------------------------------------------------------------------------
def batches():
    return [Batch(BATCH_ALPHA, "首发出清批次"), Batch(BATCH_BING, "在途交割出清批次")]


def accounts():
    return [
        Account("acct-jia-1", "JIA", "甲", merge_group="M1"),
        Account("acct-jia-2", "JIA", "甲", merge_group="M1"),
        Account("acct-yi-1", "YI", "乙", merge_group="M1"),
        Account("acct-bing-1", "BING", "丙", merge_group="M1"),
    ]


def positions_initial():
    """生效瞬间实际整股：甲两账户各 2、乙 2、丙 2。"""
    return [
        Position("acct-jia-1", BATCH_ALPHA, F(2)),
        Position("acct-jia-2", BATCH_ALPHA, F(0)),  # 旧股由 BING 批次交割而来
        Position("acct-yi-1", BATCH_ALPHA, F(2)),
        Position("acct-bing-1", BATCH_BING, F(2)),
    ]


def deliveries_initial():
    """丙 → 甲二账户的 2 旧股，生效前已确认。"""
    return [
        Delivery("dlv-1", BATCH_BING, "acct-bing-1", "acct-jia-2", F(2), confirmed=True),
    ]


def deliveries_corrected():
    """上游改正：该笔有效交割量从 2 改成 0（丙的 2 旧股留归原持有人）。"""
    return [
        Delivery("dlv-1", BATCH_BING, "acct-bing-1", "acct-jia-2", F(0), confirmed=True),
    ]


def registrar_payload(deliveries, *, action="compute", note, effective_time, registry=None):
    return {
        "action": action,
        "registry": registry,
        "old_per_new": 3,
        "effective_time": effective_time,
        "note": note,
        "batches": batches(),
        "accounts": accounts(),
        "positions": positions_initial(),
        "deliveries": deliveries,
        "query_customer": "JIA",
    }


def build_initial_registry() -> tuple[Registry, dict]:
    """S1/S3/S4 使用的首发名册。"""
    result = registrar_entry(registrar_payload(
        deliveries_initial(), action="compute",
        effective_time="2026-12-02T09:00:00", note="首发登记",
    ))
    return result["registry"], result


def build_corrected_registry(registry: Registry) -> dict:
    """S2：仅改上游，重算并留新归属依据。"""
    return registrar_entry(registrar_payload(
        deliveries_corrected(), action="correct", registry=registry,
        effective_time="2026-12-02T09:30:00", note="上游改正：dlv-1 有效交割量 2→0",
    ))


def build_restored_registry(registry: Registry) -> dict:
    """S3：恢复原名册（再次以首发输入更正回去）。"""
    return registrar_entry(registrar_payload(
        deliveries_initial(), action="correct", registry=registry,
        effective_time="2026-12-02T10:00:00", note="恢复原名册输入",
    ))


# ---------------------------------------------------------------------------
# 券柜输入
# ---------------------------------------------------------------------------
def mandates_both(kind: str, session: str):
    return [
        {"mandate_id": f"m-{kind.lower()}-jia", "customer_id": "JIA",
         "kind": kind, "session": session, "accepted_seq": ACCEPT_ORDER["JIA"]},
        {"mandate_id": f"m-{kind.lower()}-yi", "customer_id": "YI",
         "kind": kind, "session": session, "accepted_seq": ACCEPT_ORDER["YI"]},
    ]


def ticket_one_new_share(session: str, seq: int = 1):
    return [{"ticket_id": f"tk-{session}-1", "session": session,
             "quantity": F(1), "price": F(PRICE), "seq": seq}]


def fraction_vouchers(registry: Registry):
    """把名册席当前 ACTIVE 余份凭条转成券柜入口所需 dict。"""
    from merger._rational import to_jsonable
    return [to_jsonable(v) for v in registry.fraction_vouchers()]


def consignment_payload(registry: Registry, session: str, *, tickets=None,
                        cash=F(0), withdrawals=None, mandates=None):
    return {
        "vouchers": fraction_vouchers(registry),
        "mandates": mandates if mandates is not None else mandates_both("SELL", session),
        "tickets": tickets if tickets is not None else ticket_one_new_share(session),
        "cash_available": cash,
        "borrow_grid_limit": F(100),
        "mode": "consignment",
        "session": session,
        "withdrawals": withdrawals or [],
    }


def advance_payload(registry: Registry, session: str, *, cash,
                    mandates=None, withdrawals=None):
    return {
        "vouchers": fraction_vouchers(registry),
        "mandates": mandates if mandates is not None else mandates_both("ADVANCE", session),
        "tickets": [],
        "cash_available": cash,
        "borrow_grid_limit": F(100),
        "mode": "advance",
        "session": session,
        "commitment_price": F(PRICE),
        "withdrawals": withdrawals or [],
    }
