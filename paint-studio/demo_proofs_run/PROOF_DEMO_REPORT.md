# 区域校样（Regional Proof）HTTP 操作示例报告

- 服务：真实子进程 `python -m paintlab serve`（场景一含 phase1/phase2 两个进程，验证重启持久）
- 驱动方式：全程 HTTP（JSON API + PNG 端点）；像素期望由本脚本用 `paintlab.rational.PremulColor` 独立计算，与下载 PNG 逐像素比对
- 运行：`./run_proof_demo.sh` 或 `python3 -m paintlab.proof_demo run --root demo_proofs_run`

## 要核对的两件事

1. **一笔在两个块上的效果可以分开调整**：跨块红笔 `red` 在左块被改成 α=64 且移到蓝笔之上，在右块被隐藏；校样预览与合入后导出逐像素验证，合入后同一笔在两块的状态确实不同；重启后未合入校样可继续合入。
2. **有冲突时整份校样都没有写入**：左块同时出现不透明度双边不同值冲突与顺序循环，`POST /api/proofs/<id>/merge` 返回 409 并逐块给出原因；失败前后画布 JSON 与块 PNG 字节一致，校样保持 open；改齐后才可合入。

## HTTP 操作时间线

| 场景 | 操作 | 结果 |
| --- | --- | --- |
| separate | 启动 paintlab serve 子进程 | HTTP 健康检查通过 |
| separate | 录入 red（跨两块,α128）/ blue（左,α160）/ green（右,α200） | 全局 z 序 red<blue<green |
| separate | POST /api/proofs blocks=[[0,0],[1,0]] → PR-0001 | 快照两块确认底图（空）与各自可编辑笔迹 |
| separate | 左块：red opacity=64 且 order=[blue,red]；右块：red visible=false | 同一 red 在两块的校样状态不同 |
| separate | 核对合入前 GET /api/blocks 与导出 | 原画两块均保持原状态 |
| separate | POST /api/proofs/PR-0001/merge | 200 成功，两块块级状态写入原画 |
| separate | GET /api/export/canvas.png 逐像素核对 | 整画按各块实际状态合成 |
| separate | 创建只选左块的 PR-0002 并隐藏 blue（不合入），随后杀掉服务 | 验证重启后继续处理未合入校样 |
| separate | 全新子进程 python -m paintlab serve（同一 state/station 目录） | 启动自动对账；校样与块状态从 state.json 重建 |
| separate | 重启后 POST /api/proofs/PR-0002/merge | 成功；未选择的右块不变 |
| conflict | 启动第二个真实服务场景（独立状态目录） | HTTP 健康检查通过 |
| conflict | 录入 r(跨两块) / b,y(左) / g(右)；左序 [r,b,y]，右序 [r,g] | 为顺序循环冲突准备三笔左块 |
| conflict | 校样：左 order=[b,r,y]、r op=90；原画：r op=200、b 移到 y 后 | 两边对 r 不透明度改成不同值，且顺序关系合成成环 |
| conflict | POST /api/proofs/PR-0001/merge | 409：块 0,0 报告不透明度冲突 + 顺序循环（合并后的顺序关系无法同时成立（约束图存在循环）：r → y → b；请调整校样顺序或原画顺序后再合入…） |
| conflict | 校样顺序改 [r,y,b]、r op=200 后重新 merge | 200 成功 |

## 关键 curl 示例（可直接复制到运行中的服务）

```bash
# 1) 建画布与一笔横跨两块的红笔 + 左蓝 / 右绿
curl -s -X PUT localhost:8000/api/canvas -H 'Content-Type: application/json' \
  -d '{"width":16,"height":8,"block_size":8}'
curl -s -X POST localhost:8000/api/strokes -H 'Content-Type: application/json' \
  -d '{"id":"red","rects":[[2,2,14,6]],"color":[214,39,40],"opacity":128}'
curl -s -X POST localhost:8000/api/strokes -H 'Content-Type: application/json' \
  -d '{"id":"blue","rects":[[1,3,7,5]],"color":[37,99,235],"opacity":160}'
curl -s -X POST localhost:8000/api/strokes -H 'Content-Type: application/json' \
  -d '{"id":"green","rects":[[9,2,15,6]],"color":[40,160,60],"opacity":200}'

# 2) 创建同时选中两块的校样
PID=$(curl -s -X POST localhost:8000/api/proofs -H 'Content-Type: application/json' \
  -d '{"blocks":[[0,0],[1,0]]}' | python3 -c 'import sys,json;print(json.load(sys.stdin)["proof_id"])')
echo $PID

# 3) 只调左块：红半透明降到 64，并把红移到蓝之上
curl -s -X POST localhost:8000/api/proofs/$PID/blocks/0/0/strokes/red/opacity \
  -H 'Content-Type: application/json' -d '{"opacity":64}'
curl -s -X POST localhost:8000/api/proofs/$PID/blocks/0/0/order \
  -H 'Content-Type: application/json' -d '{"order":["blue","red"]}'
# 4) 只调右块：隐藏同一笔红
curl -s -X POST localhost:8000/api/proofs/$PID/blocks/1/0/strokes/red/visibility \
  -H 'Content-Type: application/json' -d '{"visible":false}'

# 5) 校样预览（叠在创建时底图上，与原画编辑无关）
curl -o left-proof.png  'localhost:8000/api/proofs/$PID/blocks/0/0.png?matte=none'
curl -o right-proof.png 'localhost:8000/api/proofs/$PID/blocks/1/0.png?matte=none'
curl -s localhost:8000/api/blocks/0/0 | python3 -m json.tool   # 合入前原画不变

# 6) 一次合入整份校样（冲突时 409 + conflicts，整份不写入）
curl -s -X POST localhost:8000/api/proofs/$PID/merge | python3 -m json.tool
curl -o left-live.png  'localhost:8000/api/export/blocks/0/0.png?matte=none'
curl -o right-live.png 'localhost:8000/api/export/blocks/1/0.png?matte=none'
```

## 断言结果

| 断言 | 结果 | 说明 |
| --- | --- | --- |
| `sep_proof_id` | ✅ | PR-0001 |
| `sep_proof_blocks` | ✅ | ['0,0', '1,0'] |
| `sep_left_preview_red_only_op64` | ✅ | 左块 (2,2) 只有 red(α64) |
| `sep_left_preview_swapped_order` | ✅ | 左块 (3,3) = red(α64) over blue(α160)（顺序已交换） |
| `sep_left_preview_blue_untouched` | ✅ | 左块 (1,3) 仅 blue，α160 不变 |
| `sep_right_preview_red_hidden_transparent` | ✅ | 右块局部 (0,3) 的 red 在校样中隐藏 → 透明 |
| `sep_right_preview_green_only` | ✅ | 右块 (2,3) 只剩 green(α200) |
| `sep_original_left_unchanged` | ✅ | 左块原状态 order=['red', 'blue'] red op=128 vis=True |
| `sep_original_right_unchanged` | ✅ | 右块原状态 order=['red', 'green'] red vis=True |
| `sep_proof_preview_differs_from_live` | ✅ | 校样预览与原画导出字节不同（提交前不影响原画） |
| `sep_merge_ok` | ✅ | applied blocks=['0,0', '1,0'] |
| `sep_merged_left_state` | ✅ | 左块 order=['blue', 'red'] red op=64 |
| `sep_merged_right_state` | ✅ | 右块 red visible=False |
| `sep_same_stroke_two_blocks_differ` | ✅ | 左 red(order=1,op=64,vis=True) vs 右 red(order=0,op=128,vis=False) |
| `sep_merged_left_export_matches_preview` | ✅ | 合入后左块导出与校样预览字节一致 |
| `sep_merged_right_export_matches_preview` | ✅ | 合入后右块导出与校样预览字节一致 |
| `sep_canvas_left_pixel` | ✅ | 整画导出全局 (3,3) = 合并后左块叠色 |
| `sep_canvas_right_pixel` | ✅ | 整画导出全局 (10,3) = 右块绿（红已按校样隐藏） |
| `sep_pr2_hides_blue_preview` | ✅ | PR-0002 左块预览中仅蓝覆盖的 (1,3) 变透明 |
| `sep_restart_proof_statuses` | ✅ | {'PR-0001': 'merged', 'PR-0002': 'open'} |
| `sep_restart_open_proof_edits_kept` | ✅ | PR-0002 的 blue 隐藏调整随持久化保留 |
| `sep_restart_merged_state_kept` | ✅ | 左块 order=['blue', 'red'] |
| `sep_restart_pr1_pixels_kept` | ✅ | 重启后左块像素与合入时一致 |
| `sep_restart_merge_pr2_ok` | ✅ | 重启后未合入校样可继续合入 |
| `sep_pr2_merged_blue_hidden_left_only` | ✅ | 左块 blue 已隐藏 |
| `sep_pr2_did_not_touch_unselected_right` | ✅ | PR-0002 只选左块：右块查询视图与合入前完全一致 |
| `conflict_http_409` | ✅ | 实际状态码 409 |
| `conflict_one_block_reported` | ✅ | [{"block_key": "0,0", "bx": 0, "by": 0, "reasons": ["笔迹 r 的不透明度冲突：创建校样时为 128；校样改成 90，原画改成 200，两边改成不同值", "合并后的顺序关系无法同时成立（约束图存在循环）：r → y → b；请调整校样顺序或原画顺序后再合入"]}] |
| `conflict_opacity_reason` | ✅ | 笔迹 r 的不透明度冲突：创建校样时为 128；校样改成 90，原画改成 200，两边改成不同值、合并后的顺序关系无法同时成立（约束图存在循环）：r → y → b；请调整校样顺序或原画顺序后再合入 |
| `conflict_cycle_reason` | ✅ | 合并后的顺序关系无法同时成立（约束图存在循环）：r → y → b；请调整校样顺序或原画顺序后再合入 |
| `conflict_canvas_json_unchanged` | ✅ | 失败合入前后 GET /api/canvas 完全一致 |
| `conflict_block_png_unchanged` | ✅ | 两块导出字节在失败合入前后一致 |
| `conflict_proof_still_open` | ✅ | open |
| `conflict_proof_edits_retained` | ✅ | order=['b', 'r', 'y'] r.op=90 |
| `conflict_clean_other_block_not_written` | ✅ | 右块顺序仍为 ['r', 'g']（整份拒绝，无部分写入） |
| `conflict_original_edits_preserved` | ✅ | 原画左块 order=['r', 'y', 'b'] r.op=200 |
| `conflict_resolved_merge_ok` | ✅ | 改齐后合入成功 |
| `conflict_resolved_block_state` | ✅ | order=['r', 'y', 'b'] |

## 图像产物（`separate/artifacts/` 与 `conflict/artifacts/`）

- `separate/artifacts/01_pr1_left_preview.png`
- `separate/artifacts/02_pr1_right_preview.png`
- `separate/artifacts/03_merged_left_live.png`
- `separate/artifacts/04_merged_right_live.png`
- `separate/artifacts/05_merged_canvas.png`
- `separate/artifacts/06_pr2_left_preview_hide_blue.png`
- `separate/artifacts/07_separate_final_left_white.png`
- `conflict/artifacts/10_conflict_left_before_merge.png`
- `conflict/artifacts/11_conflict_right_before_merge.png`
- `conflict/artifacts/12_conflict_resolved_left_white.png`
