# 展览销售 / 退印 / 结账 HTTP 演示报告

- 服务：真实子进程 `python -m paintlab serve`（phase1 / phase2 两个进程，验证重启持久）
- 分账：按成品上各方颜料的**精确不透明度贡献**比例分每份实收；整数分先取整，剩余分按小数余量从大到小逐方补一分（同余量按供稿编号字典序，画室殿后）
- 贡献：每次落墨 `a × 上方保留颜料的透过率之积`，按像素求和；未获许可 / 被裁掉 / 被完全遮住为 0；画室自有颜料是单独一方

## 场景设定

- 左块 `P-0001`（8×8，从下到上）：画室灰底 255、alice 半透明绿 α=128、bob 不透明洋红（完全遮住中心）、carol 半透明蓝 α=64（只在上半块）
- 右块 `P-0002`：画室灰底 + alice 半透明绿 + bob 不透明洋红（整段盖满 alice）
- 拼版 `P-0003` 16×8：`P-0001` 两次**不重叠**摆放（分别参与，贡献相加）
- 拼版 `P-0004` 8×8：`P-0001`@(0,0) + `P-0001`@(2,2)（**重叠**，下方贡献被上方遮住）
- 拼版 `P-0005` 4×4：`P-0001`@(0,0)（**画幅裁切**，只计画幅内像素）
- 拼版 `P-0006` 4×4 空画幅：**全透明**，实收全部归画室
- 许可：hall-a=[alice,bob]、hall-b=[alice]、hall-c=[alice,bob,carol]、hall-d 未设置

## `S1`（hall-a / `P-0001` / 3 份 / 每份 100 分）的单份分账

| 参与方 | 贡献（精确分数） | 单份分账（分） |
| --- | --- | --- |
| alice | `512/51` | 16 |
| bob | `16/1` | 25 |
| 画室 | `1936/51` | 59 |

## HTTP 操作时间线

| 步骤 | 操作 | 结果 |
| --- | --- | --- |
| 1 | 建画布 / 两块笔迹 / 两次烧录 / 登记印样与拼版 | 6 个印样编号 |
| 3 | 不同展览许可下登记销售 | 贡献逐方与独立实现一致；全透明 → 画室 |
| 4 | 改许可后再登记 / 重送原操作号 | 旧销售原样；新销售用新许可 |
| 5 | 退印 1 / 2 份、超退 | 冲销 = -(单份)；累计 > 售出 → 409 |
| 6 | 结账 C1 | 封存 `B-0001`，开启第 2 期；已结账销售的退印计入第 2 期（可为负） |
| 6b | 结账 C2 | 封存 `B-0002`；`B-0001` 金额不变 |
| 7 | hall-e 并发销售 / 许可更新 / 结账 / 同号重送 | 每笔交易只归一期；全交易金额对齐 |
| 8 | 杀掉进程换新进程 | 分账 / 账单 / 剩余可退份数照常可查并继续记账 |
| 9 | 重置画布 | `sales.json` 字节不变；印样 PNG 下载不变 |

## 关键 curl 示例（可直接复制到运行中的服务）

```bash
# 1) 建画布、提交带供稿编号的笔迹、烧录并登记印样（P-0001）
curl -s -X PUT localhost:8000/api/canvas -H 'Content-Type: application/json' \
  -d '{"width":16,"height":8,"block_size":8}'
curl -s -X POST localhost:8000/api/strokes -H 'Content-Type: application/json' \
  -d '{"id":"base","rects":[[0,0,8,8]],"color":[200,200,200],"opacity":255}'
curl -s -X POST localhost:8000/api/strokes -H 'Content-Type: application/json' \
  -d '{"id":"alice","rects":[[1,1,7,7]],"color":[40,160,60],"opacity":128,"supplier":"alice"}'
curl -s -X POST localhost:8000/api/strokes -H 'Content-Type: application/json' \
  -d '{"id":"bob","rects":[[2,2,6,6]],"color":[220,40,160],"opacity":255,"supplier":"bob"}'
curl -s -X POST localhost:8000/api/blocks/0/0/burn -H 'Content-Type: application/json' -d '{"burn_id":"b1"}'
curl -s -X POST localhost:8000/api/prints -H 'Content-Type: application/json' -d '{"burn_id":"b1"}'

# 2) 设定展览许可（未设置为空名单；画室自有颜料始终参与）
curl -s -X PUT localhost:8000/api/exhibitions/hall-a/suppliers -H 'Content-Type: application/json' \
  -d '{"suppliers":["alice","bob"]}'

# 3) 登记销售：展览编号 + 印样编号 + 份数 + 每份实收（分）+ 操作号
curl -s -X POST localhost:8000/api/exhibitions/hall-a/sales -H 'Content-Type: application/json' \
  -d '{"operation_id":"S1","print_id":"P-0001","quantity":3,"unit_price_cents":100}'

# 4) 按编号核对单份分账与剩余可退份数
curl -s localhost:8000/api/exhibitions/hall-a/sales/S1 | python3 -m json.tool

# 5) 退印（同一展览内原销售编号 + 退回份数；累计不可超卖）
curl -s -X POST localhost:8000/api/exhibitions/hall-a/returns -H 'Content-Type: application/json' \
  -d '{"operation_id":"R1","sale_id":"S1","quantity":1}'

# 6) 结账封存本期并开启下一期；再查本期与全部已封存账单
curl -s -X POST localhost:8000/api/exhibitions/hall-a/settle -H 'Content-Type: application/json' -d '{"operation_id":"C1"}'
curl -s localhost:8000/api/exhibitions/hall-a/account | python3 -m json.tool
curl -s localhost:8000/api/exhibitions/hall-a/bills/B-0001 | python3 -m json.tool
curl -s localhost:8000/api/exhibitions/hall-a/period | python3 -m json.tool
```

## 断言结果

| 断言 | 结果 | 说明 |
| --- | --- | --- |
| `burn_left_confirmed` | ✅ |  |
| `burn_right_confirmed` | ✅ |  |
| `print_ids` | ✅ | P-0001,P-0002 |
| `composite_ids` | ✅ |  |
| `license_unset_empty` | ✅ |  |
| `hall_a_p1_contributions_exact` | ✅ | 贡献 {'alice': '512/51', 'bob': '16', None: '1936/51'} vs 独立计算 {None: '1936/51', 'alice': '512/51', 'bob': '16'} |
| `hall_a_p1_per_copy_split_exact` | ✅ | 单份 {'alice': 16, 'bob': 25, None: 59} vs 独立计算 {'alice': 16, 'bob': 25, None: 59} |
| `hall_a_p1_total_is_per_copy_times_qty` | ✅ | 总 {'alice': 48, 'bob': 75, None: 177} = 单份 × 3 |
| `hall_a_p1_total_amount` | ✅ | 300 = 3×100 |
| `hall_a_p1_studio_last` | ✅ | 参与方顺序：供稿编号字典序，画室殿后 |
| `hall_b_p1_contributions_exact` | ✅ | 贡献 {'alice': '1536/85', None: '3904/85'} vs 独立计算 {None: '3904/85', 'alice': '1536/85'} |
| `hall_b_p1_per_copy_split_exact` | ✅ | 单份 {'alice': 10, None: 27} vs 独立计算 {'alice': 10, None: 27} |
| `hall_b_p1_total_is_per_copy_times_qty` | ✅ | 总 {'alice': 10, None: 27} = 单份 × 1 |
| `hall_b_p1_total_amount` | ✅ | 37 = 1×37 |
| `hall_b_p1_studio_last` | ✅ | 参与方顺序：供稿编号字典序，画室殿后 |
| `hall_c_p1_carol_allowed_contributions_exact` | ✅ | 贡献 {'alice': '114176/13005', 'bob': '3568/255', 'carol': '2048/255', None: '431728/13005'} vs 独立计算 {None: '431728/13005', 'carol': '2048/255', 'alice': '114176/13005', 'bob': '3568/255'} |
| `hall_c_p1_carol_allowed_per_copy_split_exact` | ✅ | 单份 {'alice': 14, 'bob': 22, 'carol': 12, None: 51} vs 独立计算 {'alice': 14, 'bob': 22, 'carol': 12, None: 51} |
| `hall_c_p1_carol_allowed_total_is_per_copy_times_qty` | ✅ | 总 {'alice': 28, 'bob': 44, 'carol': 24, None: 102} = 单份 × 2 |
| `hall_c_p1_carol_allowed_total_amount` | ✅ | 198 = 2×99 |
| `hall_c_p1_carol_allowed_studio_last` | ✅ | 参与方顺序：供稿编号字典序，画室殿后 |
| `bob_masked_fully_in_hall_b` | ✅ | 未获许可的 bob / carol 没有贡献 |
| `carol_has_contribution_in_hall_c` | ✅ | 获准的 carol 蓝在上半块有贡献 |
| `composite_two_placements_contributions_exact` | ✅ | 贡献 {'alice': '1024/51', 'bob': '32', None: '3872/51'} vs 独立计算 {None: '3872/51', 'alice': '1024/51', 'bob': '32'} |
| `composite_two_placements_per_copy_split_exact` | ✅ | 单份 {'alice': 39, 'bob': 63, None: 148} vs 独立计算 {'alice': 39, 'bob': 63, None: 148} |
| `composite_two_placements_total_is_per_copy_times_qty` | ✅ | 总 {'alice': 78, 'bob': 126, None: 296} = 单份 × 2 |
| `composite_two_placements_total_amount` | ✅ | 500 = 2×250 |
| `composite_two_placements_studio_last` | ✅ | 参与方顺序：供稿编号字典序，画室殿后 |
| `two_placements_sum` | ✅ | 同一印样两次摆放分别参与（不重叠摆放时恰为两倍） |
| `composite_overlap_contributions_exact` | ✅ | 贡献 {'alice': '512/51', 'bob': '16', None: '1936/51'} vs 独立计算 {None: '1936/51', 'alice': '512/51', 'bob': '16'} |
| `composite_overlap_per_copy_split_exact` | ✅ | 单份 {'alice': 16, 'bob': 25, None: 60} vs 独立计算 {'alice': 16, 'bob': 25, None: 60} |
| `composite_overlap_total_is_per_copy_times_qty` | ✅ | 总 {'alice': 16, 'bob': 25, None: 60} = 单份 × 1 |
| `composite_overlap_total_amount` | ✅ | 101 = 1×101 |
| `composite_overlap_studio_last` | ✅ | 参与方顺序：供稿编号字典序，画室殿后 |
| `composite_clipped_contributions_exact` | ✅ | 贡献 {'alice': '128/51', 'bob': '4', None: '484/51'} vs 独立计算 {None: '484/51', 'alice': '128/51', 'bob': '4'} |
| `composite_clipped_per_copy_split_exact` | ✅ | 单份 {'alice': 2, 'bob': 3, None: 8} vs 独立计算 {'alice': 2, 'bob': 3, None: 8} |
| `composite_clipped_total_is_per_copy_times_qty` | ✅ | 总 {'alice': 2, 'bob': 3, None: 8} = 单份 × 1 |
| `composite_clipped_total_amount` | ✅ | 13 = 1×13 |
| `composite_clipped_studio_last` | ✅ | 参与方顺序：供稿编号字典序，画室殿后 |
| `fully_covered_alice_zero_contributions_exact` | ✅ | 贡献 {'bob': '48', None: '16'} vs 独立计算 {'bob': '48', None: '16'} |
| `fully_covered_alice_zero_per_copy_split_exact` | ✅ | 单份 {'bob': 58, None: 19} vs 独立计算 {'bob': 58, None: 19} |
| `fully_covered_alice_zero_total_is_per_copy_times_qty` | ✅ | 总 {'bob': 58, None: 19} = 单份 × 1 |
| `fully_covered_alice_zero_total_amount` | ✅ | 77 = 1×77 |
| `fully_covered_alice_zero_studio_last` | ✅ | 参与方顺序：供稿编号字典序，画室殿后 |
| `right_block_alice_fully_covered` | ✅ | 右块 alice 被不透明 bob 完全遮住 → 无贡献 |
| `right_block_studio_still_gets_edge` | ✅ | 右块右侧露出画室底，画室仍有贡献 |
| `transparent_print_all_to_studio` | ✅ | 全透明印样：实收全部归画室，贡献记为 0 |
| `license_change_does_not_touch_old_sale` | ✅ | S1 的许可快照与单份分账不变 |
| `after_license_change_only_bob_contributions_exact` | ✅ | 贡献 {'bob': '16', None: '48'} vs 独立计算 {None: '48', 'bob': '16'} |
| `after_license_change_only_bob_per_copy_split_exact` | ✅ | 单份 {'bob': 25, None: 75} vs 独立计算 {'bob': 25, None: 75} |
| `after_license_change_only_bob_total_is_per_copy_times_qty` | ✅ | 总 {'bob': 25, None: 75} = 单份 × 1 |
| `after_license_change_only_bob_total_amount` | ✅ | 100 = 1×100 |
| `after_license_change_only_bob_studio_last` | ✅ | 参与方顺序：供稿编号字典序，画室殿后 |
| `new_sale_uses_new_license` | ✅ | 新销售只含 bob 的贡献（alice → 0） |
| `same_op_same_body_replays_original` | ✅ | 同号同请求返回原操作结果（原许可快照、原分账） |
| `same_op_different_body_rejected` | ✅ | 同号不同请求 → 409: b'{"error": "\xe5\xb1\x95\xe8\xa7\x88 hall-a \xe5\x86\x85\xe6\x93\x8d\xe4\xbd\x9c\xe5\x8f\xb7 S1 \xe5\xb7\xb2\xe7\x94\xa8\xe4\xba\x8e\xe5\x8f\xa6\xe4\xb8\x80\xe4\xb8\xaa\xe8\xaf\xb7\xe6\xb1\x82\xef\xbc\x88kind=sale\xef\xbc\x89", "status": 409}' |
| `same_op_across_kinds_rejected` | ✅ | 同号用于退印（kind 不同）→ 409 |
| `return_reverses_per_copy_split` | ✅ | 冲销 {'alice': -16, 'bob': -25, None: -59} = -(单份 {'alice': 16, 'bob': 25, None: 59}) |
| `return_remaining` | ✅ |  |
| `sale_view_remaining_after_return` | ✅ | 按编号可核对单份分账与剩余可退份数 |
| `return_idempotent` | ✅ | 退印重送返回原结果，不重复冲销 |
| `return_remaining_zero` | ✅ |  |
| `over_return_rejected` | ✅ | 超退 → 409: b'{"error": "\xe9\x80\x80\xe5\x8d\xb0\xe4\xbb\xbd\xe6\x95\xb0 1 \xe8\xb6\x85\xe8\xbf\x87\xe5\x8f\xaf\xe9\x80\x80\xe4\xbb\xbd\xe6\x95\xb0 0\xef\xbc\x88\xe9\x94\x80\xe5\x94\xae S1 \xe5\x85\xb1 3 \xe4\xbb\xbd\xef\xbc\x8c\xe5\xb7\xb2\xe9\x80\x80 3\xef\xbc\x89", "status": 409}' |
| `bill_sealed` | ✅ |  |
| `bill_contains_period_transactions` | ✅ | 账单交易: ['S1', 'S4', 'S5', 'S6', 'S7', 'S8', 'S9', 'R1', 'R2'] |
| `bill_parties_net_sum` | ✅ | 各方净额合计 841 = 销售 1141 + 退印 -300 |
| `account_current_period_empty` | ✅ | 结账后开启下一期，本期无交易 |
| `account_lists_sealed_bill` | ✅ |  |
| `return_of_settled_sale_ok` | ✅ | 已结账销售仍可按剩余份数退印 |
| `return_into_current_period_after_bill_sealed` | ✅ | S1 已全退（3/3）→ 409（累计不可超卖） |
| `return_goes_to_current_period` | ✅ | 本期交易: ['R4'] |
| `current_period_can_go_negative` | ✅ | 仅退印的一期出现负净额: [{'supplier': 'bob', 'studio': False, 'cents': -25}, {'supplier': None, 'studio': True, 'cents': -75}] |
| `sealed_bill_unchanged` | ✅ | 后续退印/结账不改变原账单金额与交易 |
| `settle_idempotent` | ✅ | 同号重送结账返回原账单（不会重复封存） |
| `settle_replay_does_not_open_extra_period` | ✅ | 仍为第 2 期 |
| `settle_same_op_as_sale_rejected` | ✅ | 用已登记销售的操作号结账 → 409（同号不同操作类型） |
| `second_bill` | ✅ | 第二张账单封存第 2 期 |
| `bills_list_order` | ✅ |  |
| `operation_lookup_after_settle` | ✅ | 按操作号可取当时结果（已结账、许可已变之后仍原样） |
| `concurrent_no_errors` | ✅ | 错误: [] |
| `concurrent_all_sales_recorded` | ✅ | 成功销售 ['CS0', 'CS1', 'CS10', 'CS11', 'CS2', 'CS3', 'CS4', 'CS5', 'CS6', 'CS7', 'CS8', 'CS9'] |
| `concurrent_each_transaction_in_exactly_one_period` | ✅ | 交易数 12，唯一操作号 12 |
| `concurrent_sale_amounts` | ✅ | 全部交易金额 = 全部销售总额 |
| `concurrent_bill_B-0001_net_matches` | ✅ | B-0001 各方合计 = 净额 |
| `concurrent_bill_B-0002_net_matches` | ✅ | B-0002 各方合计 = 净额 |
| `concurrent_periods_contiguous` | ✅ | 账单期号连续且本期顺延 |
| `concurrent_same_op_same_result` | ✅ | 同号并发重送返回同一份原结果 |
| `concurrent_same_op_single_transaction` | ✅ | CDUP 只出现一次（当前期交易 ['CS10', 'CDUP']） |
| `restart_sale_query` | ✅ | 重启后按编号核对原销售（含已退份数） |
| `restart_bill_query` | ✅ | 重启后账单金额与内容不变 |
| `restart_operation_replay` | ✅ | 重启后同号同请求仍返回原操作结果 |
| `restart_ledger_file_persisted` | ✅ | 账本文件跨进程原样保留（销售查询不写盘） |
| `after_restart_sale_contributions_exact` | ✅ | 贡献 {'bob': '48', None: '16'} vs 独立计算 {'bob': '48', None: '16'} |
| `after_restart_sale_per_copy_split_exact` | ✅ | 单份 {'bob': 15, None: 5} vs 独立计算 {'bob': 15, None: 5} |
| `after_restart_sale_total_is_per_copy_times_qty` | ✅ | 总 {'bob': 15, None: 5} = 单份 × 1 |
| `after_restart_sale_total_amount` | ✅ | 20 = 1×20 |
| `after_restart_sale_studio_last` | ✅ | 参与方顺序：供稿编号字典序，画室殿后 |
| `after_restart_period` | ✅ | 重启后继续记入第 3 期 |
| `canvas_reset_does_not_touch_ledger` | ✅ | sales.json 字节不变 |
| `canvas_reset_keeps_sales_query` | ✅ | 画布重置后原销售查询不变 |
| `print_download_unchanged` | ✅ | 原有印样下载（按展览许可过滤）行为不变 |
