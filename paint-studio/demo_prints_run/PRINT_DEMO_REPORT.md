# 印样库 HTTP 演示报告

- 服务：真实子进程 `python -m paintlab serve`（phase1 与 phase2 两个进程，验证重启持久）
- 合成：预乘有理数 source-over 精确计算，导出 PNG 时才四舍五入到 RGBA8
- 期望像素：由本报告脚本用 `paintlab.rational.PremulColor` 独立计算，与 HTTP 下载的 PNG 逐像素全图比对

## 场景设定

- 画布 16×8、块 8；左块三条笔迹（从下到上）：
  1. `base` 画室自有（未注明供稿编号）灰 `(200,200,200)` 不透明，铺满块；
  2. `alice` 供稿 alice，绿 `(40,160,60)` 半透明 α=128，覆盖 [1,7)²；
  3. `bob` 供稿 bob，洋红 `(220,40,160)` 不透明，覆盖 [2,6)²（完全遮住中心）。
- 烧录左块 `burn-1` 并确认 → 凭回执登记印样 `P-0001`（含完整图层栈：画室底 + alice + bob）。
- 拼版 `P-0002`：12×12，`P-0001`@(0,0) + `P-0001`@(6,6)（重复引用、右下裁剪）。
- 嵌套拼版 `P-0003`：16×16，`P-0002`@(2,2) + `P-0001`@(10,10)（拼版再作素材）。
- 拼版 `P-0004`：8×16，在 **bob 被撤回期间**创建，两次引用 `P-0001`。

## 时间线

| 步骤 | 操作 | 结果 |
| --- | --- | --- |
| 4 | hall-a 准 `[alice]`、hall-b 准 `[alice,bob]`、hall-c 不设置 | 同一编号 `P-0001` 三个展览三份不同的图（`01_p0001_hall-*.png`） |
| 5 | hall-b 撤回 bob | `P-0001`/`P-0003` 中心由洋红变为 alice 叠画室底 （`03_*_bob_revoked.png`），被遮颜料重新显露 |
| 5b | 撤回期间新建 `P-0004` | 按当时名单无 bob（`04_*.png`） |
| 6 | hall-b 恢复 bob | `P-0003`/`P-0004` 重新显色，与撤回前字节一致（`05_*.png`） |
| 7 | 登记/名单/下载等印样操作 | 画布、烧录状态、烧录台 ledger 字节不变 |
| 8 | 加笔 carol、隐藏 alice、重排 bob、再次烧录 burn-2 | 已登记印样下载字节不变 |
| 9 | 重置画布 | 印样照常下载、内容不变（`07_*.png`） |
| 10 | 杀掉服务进程换新进程 | 原编号按当前名单出图（`08_*.png`）；名单仍可更新（`09_*.png`） |

## 断言

| 断言 | 结果 | 说明 |
| --- | --- | --- |
| `stroke_base_studio_owned` | ✅ | 未注明供稿编号 → 画室自有 |
| `stroke_alice_supplier` | ✅ |  |
| `stroke_bob_supplier` | ✅ |  |
| `burn1_confirmed` | ✅ | 回执 record=REC-000001-c3b9b95b |
| `print_id_fixed` | ✅ | P-0001 |
| `print_layers_full_stack` | ✅ | 印样包含完整图层栈（画室底 + alice + bob） |
| `print_receipt_recorded` | ✅ |  |
| `composite_ids` | ✅ | P-0002,P-0003 |
| `composite_suppliers_involved` | ✅ | 嵌套拼版汇总涉及供稿者 |
| `default_list_empty` | ✅ | 未设置的展览名单为空 |
| `same_id_differs_between_halls` | ✅ | hall-a / hall-b / hall-c 三份 PNG 互不相同 |
| `hall_a_image_exact` | ✅ | 8x8 全图比对，不符像素 0 个 |
| `hall_b_image_exact` | ✅ | 8x8 全图比对，不符像素 0 个 |
| `hall_c_image_exact` | ✅ | 8x8 全图比对，不符像素 0 个 |
| `nested_composite_exact` | ✅ | 16x16 全图比对，不符像素 0 个 |
| `revoked_reveals_lower_paint_p1` | ✅ | 8x8 全图比对，不符像素 0 个 |
| `revoked_reveals_lower_paint_p3` | ✅ | 16x16 全图比对，不符像素 0 个 |
| `revoked_center_shows_alice_over_base` | ✅ | P-0003 (5,5) = (120, 180, 130, 255)（alice 叠画室底） |
| `composite_created_during_revocation` | ✅ | 8x16 全图比对，不符像素 0 个 |
| `restored_p3_exact` | ✅ | 16x16 全图比对，不符像素 0 个 |
| `restored_p4_exact` | ✅ | 8x16 全图比对，不符像素 0 个 |
| `restored_p3_bytes_equal_original` | ✅ | 恢复后与撤回前字节一致 |
| `canvas_untouched_by_print_ops` | ✅ |  |
| `burns_untouched_by_print_ops` | ✅ |  |
| `station_ledger_untouched` | ✅ | ledger.jsonl 4504 字节未变 |
| `burn2_confirmed` | ✅ |  |
| `print_immutable_after_canvas_edits` | ✅ | P-0001 / P-0003 下载字节与变更前完全一致 |
| `canvas_actually_reset` | ✅ |  |
| `print_survives_canvas_reset` | ✅ |  |
| `exhibitions_persisted` | ✅ | 展览名单随 prints.json 持久化 |
| `print_downloadable_after_restart` | ✅ | 重启后 P-0001 按 hall-b 当前名单出图，字节一致 |
| `p4_after_restart_shows_bob` | ✅ | 8x16 全图比对，不符像素 0 个 |
| `hall_a_after_restart` | ✅ | 16x16 全图比对，不符像素 0 个 |
| `bob_only_exact` | ✅ | 8x8 全图比对，不符像素 0 个 |

## 图像产物

- `artifacts/01_p0001_hall-a.png`
- `artifacts/01_p0001_hall-b.png`
- `artifacts/01_p0001_hall-c.png`
- `artifacts/02_p0003_hall-b_full.png`
- `artifacts/03_p0001_hall-b_bob_revoked.png`
- `artifacts/03_p0003_hall-b_bob_revoked.png`
- `artifacts/04_p0004_created_during_revocation_hall-b.png`
- `artifacts/05_p0003_hall-b_restored.png`
- `artifacts/05_p0004_hall-b_restored.png`
- `artifacts/06_p0001_hall-b_after_canvas_edits.png`
- `artifacts/07_p0001_hall-b_after_canvas_reset.png`
- `artifacts/08_p0001_hall-b_after_restart.png`
- `artifacts/09_p0001_hall-b_bob_only.png`
