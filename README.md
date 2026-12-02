# 合成股票合并：碎股登记与现金替代程序

三旧股合成一新股场景下的两个可替换程序入口，全部股数/金额以
`fractions.Fraction` 有理数封存，无浮点截断。

## 运行

```bash
python3 -m merger                      # 跑完题面 S1–S4 全部叙事场景
python3 -m unittest discover -s tests  # 26 个单元测试
```

JSON 输入（见 `examples/`）可直接经 `merger.entries.load_payload` 载入。

## 两个可替换入口（merger/entries.py）

| 入口 | 输入 | 输出 |
| --- | --- | --- |
| `registrar_entry(payload)` | 批次、账户、实际整股持仓、在途交割、合并比例、`action=compute/correct` | 版本化名册、整股/余份凭条、归属依据、组合前原份额查询 |
| `cabinet_entry(payload)` | 名册席余份凭条、代售/垫付委托、真实成交单、现金额度、借入网格、`mode=consignment/advance` | 真实收据链、实际兑付 vs 留待、可办能力预览、隔离账户 |

## 题面规则到实现的对应

### 名册席（merger/registrar.py）

- **生效瞬间按实际整股与在途交割分别计算**：`compute_registry` 先建账户×批次
  持仓底座，再逐笔处理交割，逐 cell 算等值新股与取整。
- **交割未确认归原持有人**：`confirmed=False` 不转移份额，只在原持有人名下
  登记 `in_transit_unconfirmed`，并开 `DeliveryResolution` 留痕。
- **改正须留新归属依据**：`correct_registry` 重算新版本，旧凭条置
  `SUPERSEDED` 并与新凭条双向挂 `supersedes/corrected_by`；零量交割
  （有效交割量改为 0）同样保留一条「份额全部留归原持有人」的依据。
  沿革用 `Registry.lineage(voucher_id)` 遍历。
- **同客户多账户余份可合并、同名不同客户不可互领**：按 `customer_id`
  分组（跨 `merge_group` 直接报错）；整股在**客户级**取整，余份凭条
  `source_accounts` 记录合并前账户，`origins` 逐原始出清批次封住旧股数
  与等值新股。同名不同客户产生两张独立凭条（有专门测试）。
- **查回组合前原份额**：`precombination_holdings(registry, customer_id)`
  按账户/批次列示旧股、等值新股、未确认在途。

### 券柜（merger/cabinet.py）

- **先收余份凭条，再按已完成代售与独立同意入账**：券柜只收 `ACTIVE`
  余份凭条；委托客户没有在册凭条直接拒绝；未委托客户不进本班客户账。
- **合份代售（`clear_consignment`）**：先收齐双方委托，按真实成交单的
  实成交价格、依可查看的同班受理先后（`accepted_seq`）分配；成交款先进
  券柜账再付出（现金守恒），不足一整股的份额开 `PENDING` 留待，券柜不
  垫自有现金。授权未收齐时历史成交单开 `BLOCKED` 冻结，任何客户都不得
  据此入账。
- **券柜垫付（`advance_buyout`）**：按客户同意的承诺价直接买入余份，
  买入份额进自营隔离账户（`SegregatedLot` 记成本价）；只能在现金额度内
  执行，不足部分开 `SHORTFALL` 并保留留待份额。隔离份额日后处置
  （`dispose_segregated`）的盈亏差额留在隔离账户。
- **借入网格**：`borrow/repay` 受网格上限约束并开 `BORROW/REPAY` 收据，
  网格不会被程序自动动用。
- **真实收据**：所有动作只追加 `Receipt`（受理、兑付、留待、冻结、
  短缺、撤回、隔离买卖、借入偿还）。撤回（`withdraw_mandate`）与资金
  未兑现都有独立收据；`redemption_view()` 只按 `SETTLED` 收据统计实兑。

## 题面场景的实测数字（python -m merger）

| 场景 | 代售结果 | 垫付结果（承诺价 12） |
| --- | --- | --- |
| S1 首发：甲 1/3、乙 2/3 | 甲 4 元、乙 8 元，全清 | 甲 4 元、乙 8 元，隔离账户持 1 股 |
| S2 更正后：甲 2/3、乙 2/3，池 4/3 | 甲 8 元、乙 4 元，乙留待 1/3 | 甲 8 元、乙 4 元，`SHORTFALL` 1/3（差 4 元） |
| S3 恢复原名册并撤乙授权 | 12 元成交单 `BLOCKED`，乙 0 元，甲留待 | — |
| S4 新班只有甲、4 元、无成交 | 甲 1/3 全部 `PENDING` | 甲兑 4 元 / 1/3 份，现金归零 |

## 目录

```
merger/
  _rational.py    有理数封装、Money、JSON 序列化
  registrar.py    名册席：归属计算、凭条、版本化更正、沿革查询
  cabinet.py      券柜：代售/垫付两路径、隔离账户、借入网格、收据链
  entries.py      两个可替换入口（dict/JSON 适配）
  stories.py      题面标准剧本数据
  __main__.py     叙事演示
tests/            unittest 套件（26 例）
examples/         两个入口的 JSON 样例
```
