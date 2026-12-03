# 数字画室 · 桌面颜料模拟后端（PaintLab）

为“数字画室”桌面颜料模拟提供的后端：画笔事件以**有序整点像素矩形**提交，
携带整数颜色与不透明度；合成在**预乘有理数颜色**上按经典 source-over 精确进行，
只在导出时四舍五入到整数。作者可重排 / 隐藏未冻结笔迹；烧录台把指定块的当前
图像确认成不可撤销的物理颜料底，并生成烧录回执；烧录台有独立磁盘，支持
“已烧完但丢回包”后的重启对账。**印样库**把已烧录图块登记为可反复借用的
展览印样：凭已确认回执登记、取得固定编号，支持拼版与按展览的供稿许可过滤出图。
**展览销售账**在印样之上登记销售、退印并按展览分期结账：按成品上各方颜料的
精确不透明度贡献分每份实收，操作号幂等，账目随重启持久、与画布重置无关。

**零第三方依赖**，仅使用 Python 3.11 标准库。

---

## 1. 快速开始

```bash
cd /workspace/paint-studio

# 运行端到端演示：两个场景 × (phase1 子进程 + recover 全新子进程)，
# 产出 DEMO_REPORT.md、JSON 结果与逐状态 PNG
python3 -m paintlab.demo run --root demo_run

# 运行印样库 HTTP 演示：真实服务子进程 + 重启，逐像素断言，
# 产出 PRINT_DEMO_REPORT.md 与各展览出图 PNG
python3 -m paintlab.print_demo run --root demo_prints_run

# 运行区域校样 HTTP 演示：跨块分开调整逐像素断言 + 冲突整份不写入 + 重启续合，
# 产出 PROOF_DEMO_REPORT.md、proof_demo_result.json 与关键 PNG
python3 -m paintlab.proof_demo run --root demo_proofs_run   # 或 ./run_proof_demo.sh

# 运行展览销售 / 退印 / 结账 HTTP 演示：贡献与分账用独立算法逐方核对 + 并发 + 重启，
# 产出 SALES_DEMO_REPORT.md 与 sales_demo_result.json
python3 -m paintlab.sales_demo run --root demo_sales_run   # 或 ./run_sales_demo.sh

# 运行全部测试（110 个用例，含真实子进程演示与 HTTP 冒烟）
python3 -m unittest discover -s tests -p "test_*.py"

# 启动 HTTP API + 内置 Web 查看器
python3 -m paintlab serve --host 127.0.0.1 --port 8000
# 浏览器打开 http://127.0.0.1:8000/
```

也可以用 `./run_demo.sh`、`./run_print_demo.sh`、`./run_proof_demo.sh`、`./run_sales_demo.sh`、`./run_tests.sh`。

演示输出目录 `demo_run/`：

```
demo_run/
  DEMO_REPORT.md                     # 中文完整时间线 + 断言 + 图像链接
  scenario-success/
    faults.json                      # 丢包/设备脚本（重启后保持一致）
    backend/state.json               # 后端状态（文档 + 全部烧录状态，原子落盘）
    station/
      ledger.jsonl                   # 烧录台只追加台账（每条真实记录一行，fsync）
      records/burn-success.json      # 该 burn 的唯一真实记录（含有理数图像）
      attempts.log                   # 提交/重放/失败诊断（不是烧录记录）
    artifacts/*.png                  # 各关键状态的白哑光导出图
    phase1_result.json / recover_result.json
  scenario-failure/                  # 结构相同，station 下没有 burn-failure 记录
```

## 2. 题目语义如何落地

| 题目要求 | 实现位置与保证 |
| --- | --- |
| 有序整点像素矩形 + 整数色/不透明度 | `geometry.Rect`（半开整数区间，校验有序/整数）、`model.Stroke`（有序 `rects` + `r,g,b,opacity`） |
| 预乘有理数 source-over，导出才四舍五入 | `rational.PremulColor`（`Fraction`）、`image.RationalImage`；唯一舍入点 `PremulColor.to_straight_rgba8()` / `export_rgba8()`（四舍五入，精确处理 .5） |
| 作者可重排或隐藏某个未冻结笔迹 | `CanvasDocument.move_stroke/move_stroke_after/set_visible`；z 序是全局有序列表，重排立即持久化 |
| 烧录指定块当前图像为物理底，生成不可撤销回执 | `backend.PaintBackend.request_burn` 拍候选快照 → `station.BurnStation.submit` 写唯一记录 → `Receipt`；确认后候选图成为该块底图 |
| 回执前参与烧录的笔迹永不再作用于该块 | 确认时对每个 `included` 笔迹写 `Stroke.consumed[block_key]=burn_id`；块合成 `strokes_for_block` 默认排除该块已冻结笔迹 |
| 横跨未烧块仍可在别块修改 | 冻结是 **(笔迹, 块)** 粒度；红笔跨左右，只烧左块时右块红仍是活层，可隐藏/重排（演示断言 + PNG） |
| 烧录台只对一次烧录写真实记录、有自己的磁盘 | `station/` 独立目录；`records/<burn_id>.json` 用 `O_CREAT|O_EXCL` 独占创建 + `ledger.jsonl` 追加 fsync + 目录 fsync；同 `burn_id` 重放返回同一记录，台账不增行；不同图像同 id 报 `BurnIdConflict` |
| 可能已烧完却丢回包 | `station.LossyStationLink` 在站端处理**之后**丢第一次回包，抛 `PacketLost(committed=True)`；后端保持 `pending`，绝不猜测成败 |
| 等待回执时仍可查询（上次已确认图像 + 待定标记） | `GET /api/blocks/<bx>/<by>` 返回 `confirmed_base`（上次确认底图 RGBA）、`burn_pending`、`pending` 候选与每层关系标记；查询走本地状态，不依赖烧录台 |
| 其余块照常调笔和烧录 | 待定是**每块**状态；同块同时只允许一个待定烧录（`BurnInProgressError` → HTTP 409），不同块完全独立（测试 `test_other_blocks_continue_while_one_pending`） |
| 待定块新笔迹可录入，顺序上只可追加在待定烧录之后 | 烧录时记录屏障时钟 `requested_seq=doc.current_seq()`；之后新笔迹 `seq` 严格更大，查询标记 `appended_after_pending`；它们不在烧录候选 `included` 中，确认后必然位于新底图之上 |
| 不能被误认为已烧进去 | 查询 DTO 区分 `confirmed_base` / `pending.candidate` / `live_rgba8`；待定笔迹标记 `captured_in_pending`；导出图分 `which=confirmed|pending_candidate|live` |
| 最终失败时原笔迹可编辑，后来笔迹按原顺序接上 | 对账无记录且同 id 幂等重试仍设备故障 → `BurnState.status=failed`，不装底图、不写 consumed；z 序原样（红→蓝），隐藏/重排立即可用 |
| 无真实设备烧录台 + 重启后两种同样丢包情形的演示 | `paintlab/demo.py`：`success`（提交落盘后丢成功回执）与 `failure`（写记录前设备故障且丢失败回包）；phase1/recover 是**独立子进程**，recover 从两份磁盘重建并对账 |

## 3. 演示的两个情形（与题目例子一致）

画布 16×8、块边长 8 → 左块 `(0,0)`（x∈[0,8)）、右块 `(1,0)`（x∈[8,16)）。

- 红笔 `red`：`Rect(2,2,14,6)`，`rgb(214,39,40)`，opacity `128`（≈50%），横跨两块；
- 只对左块发起烧录；等待期间追加蓝笔 `blue`：`Rect(1,3,7,5)`，`rgb(37,99,235)`，opacity `160`，只在左块。

**情形一 `scenario-success`（烧录成功、丢回执）**

1. phase1 子进程：烧录台提交并写 `REC-000001-…` 真实记录，链路丢弃成功回执；后端停在 `pending`；蓝笔已录入并标记 `appended_after_pending`；进程退出。
2. recover 全新子进程：加载 `backend/state.json` 与 `station/` 磁盘 → `read_record("burn-success")` 命中 → `confirmed_from_station`，补回执、冻结左块红。
3. 结果断言：左块活层只剩蓝（红在底图里，红底+蓝叠色）；右块红仍在；在右块隐藏红后原像素导出为纯白；左块蓝不受全局隐藏红影响。

**情形二 `scenario-failure`（未执行、丢失败回包）**

1. 同样的丢包脚本，但模拟设备对 `burn-failure` 在写记录前故障；失败回包被丢，台里无记录（仅 `attempts.log` 诊断）；后端停在 `pending`，蓝笔照常录入。
2. recover 新进程：查询无记录 → 用同一 `burn_id` 幂等重试 → 相同设备脚本仍故障 → `failed_terminal`。
3. 结果断言：无底图、无冻结；z 序仍是 `[red, blue]`；隐藏红后左块只剩蓝；可把红重排到蓝之上并看到叠色顺序变化。

报告见 `demo_run/DEMO_REPORT.md`，每张断言都在 `recover_result.json` 的 `checks` 中。

## 3.1 印样库（Print Library）

画室可以把已烧录的图块登记为**展览印样**反复借用。语义与实现对应：

| 要求 | 实现位置与保证 |
| --- | --- |
| 凭当前画布上的**已确认**烧录回执登记印样，取得固定编号 | `POST /api/prints {burn_id}` → `PaintBackend.register_print_from_burn`；编号 `P-0001…` 由印样库统一分配；待定 / 失败回执拒绝登记（HTTP 409） |
| 印样 = 该回执的完整画面，含之前已烧在底下的颜料 | 登记时把该烧录的**底图链**逐层展开成图层快照（`PaintBackend._layers_for_burn`）：底图烧录的图层 + 本次 `included` 笔迹，全部按烧录时刻 z 序 |
| 加笔 / 移动 / 隐藏 / 再次烧录 / 重置画布都不改变已登记印样 | 图层快照（全局坐标矩形 + 整数色/不透明度 + 供稿编号）在登记时拷贝进 `prints.json`，与画布脱钩；`init_canvas` 不触碰印样库（测试 + 演示第 8/9 步断言字节不变） |
| 提交笔迹可注明供稿编号；未注明视为画室自有，各展览可用（含旧存档） | `Stroke.supplier`（`POST /api/strokes` 的 `supplier` 字段）；缺省 / 旧存档反序列化均为 `None` = 画室自有，过滤时永远保留 |
| 管理员为每个展览设定当前获准供稿名单，未设置为空 | `PUT /api/exhibitions/<ex>/suppliers {suppliers:[...]}`；`PrintLibrary.suppliers_for` 对未设置展览返回空集 |
| 拼版印样：画幅尺寸 + 从下到上的摆放，每项引用已登记印样 + 整点偏移，可重复引用；画幅外裁掉、空白透明；拼版可作素材；内容固定 | `POST /api/prints/composite`；`CompositeItem(print, dx, dy)`；引用只能指向已登记编号（天然无环）；渲染按偏移逐像素 source-over 并裁剪到画幅 |
| 按展览当前名单去掉未获准供稿笔迹，其余按原次序合成；只去掉未获准者的部分；被遮住的获准颜料要显出来 | 过滤发生在**渲染时刻**（`PrintLibrary.render`）：从图层栈中抽掉未获准图层后，用精确 source-over 重新合成剩余图层——遮盖层消失，下方颜料自然显露 |
| 规则适用于任意层引用；撤回期间新建的拼版在恢复后重新显色 | 拼版只存引用，渲染时递归展开并按同一份名单过滤；`P-0004`（演示第 5b/6 步）在撤回期间创建、恢复后正常显示 bob |
| 拼版内部精确 source-over，导出 PNG 才整数舍入 | 渲染全程 `Fraction`；唯一舍入点是 `export_rgba8` / PNG 导出 |
| 印样库不影响原画、已确认回执和烧录台记录 | 印样库存储独立（`<state_dir>/prints.json`，原子落盘）；印样操作不改写 `state.json` 与烧录台磁盘（测试 `test_print_ops_do_not_touch_canvas_or_station` 字节级断言） |
| 并发下载与名单更新时，一张图使用同一份名单 | 渲染全程持后端锁，进入渲染前取一次 `suppliers_for` 快照（测试 `test_render_uses_single_exhibition_list_snapshot`） |
| 重启后用原编号仍可按现有名单下载 | `prints.json` 持久化印样与展览名单；`PaintBackend.load` 自动挂载（演示第 10 步用全新服务子进程验证） |

印样库 HTTP 演示（可复跑，真实服务子进程 + 重启）：

```bash
python3 -m paintlab.print_demo run --root demo_prints_run   # 或 ./run_print_demo.sh
```

演示脚本 `paintlab/print_demo.py` 全程只走 HTTP，并用独立的有理数计算对下载
PNG 做**逐像素全图比对**，覆盖：同一编号 `P-0001` 在 hall-a / hall-b / hall-c
（空名单）得到三份不同的图；hall-b 撤回 bob 后多层嵌套拼版 `P-0003` 中心重新
露出 alice 叠画室底；撤回期间新建 `P-0004`；恢复 bob 后全部重新显色且与撤回前
字节一致；印样操作对画布 / 烧录台零影响；画布变更与重置后印样不变；重启后
原编号按当前名单出图。报告见 `demo_prints_run/PRINT_DEMO_REPORT.md`。

## 3.2 区域校样（Regional Proofs）

公共画室的校对员可以先在几块区域试调颜料，再把整份校样**一次**合入正在编辑的
原画。校样是“按块快照 + 按块试调 + 三方合并”的子系统，实现在
`paintlab/proofs.py`（模型与合并引擎）与 `backend.py` 的校样编排中，
持久化在 `state.json` 的 `proofs` 段（与文档 / 烧录状态同一原子快照）。

| 题目要求 | 实现位置与保证 |
| --- | --- |
| 创建校样指定一个或多个图块，记录当时各块**已确认底图**与**可编辑笔迹** | `POST /api/proofs {blocks:[[bx,by],...]}` → `PaintBackend.create_proof`；每块保存 `ProofBlock.base_image`（最近已确认烧录候选图的块内有理快照，无则透明）与 `base_order` / 每笔 `base_visible` / `base_opacity`；可编辑集合 = 与块相交且未在该块 consumed 的笔迹，**全局隐藏的笔迹也收录**（`doc.resolved_layers` 取块实际状态） |
| 按块调整可见性 / 不透明度（0–255 整数）/ 底→顶顺序 | `/api/proofs/<pid>/blocks/<bx>/<by>/strokes/<sid>/visibility|opacity`、`.../order {order:[ids]}`（必须是创建时集合的精确排列）、`.../strokes/<sid>/move`；所有调整只改校样对象，不碰文档 |
| 预览叠在**当时的底图**上；隐藏笔迹也能参与校对 | `GET /api/proofs/<pid>/blocks/<bx>/<by>.png` 与 `?preview=1` 的 `preview_rgba8`；`render_resolved_block(grid,...,pb.preview_layers(doc),base=pb.base_image)`——底图是创建时快照，几何 / 颜色取笔迹不可变字段，故与后来原画编辑完全脱钩 |
| 提交前不影响原画；同一笔跨块，校一块只改该块 | 校样状态按 `block_key` 隔离；合入前 `/api/blocks`、导出、烧录候选一律读 `CanvasDocument` 块状态，校样不在其中；合入也只写选中块的 `BlockLayerState` |
| 合入以创建时为基准，保留原画与校样各自改动 | `proofs.plan_proof_merge` 纯计算三方计划，`PaintBackend.merge_proof` 持后端锁应用并一次 `save()`；冲突路径在任何写入前抛 `ProofConflictError` |
| 每块每笔的可见性 / 不透明度分别比较：单边采纳；两边同值采纳一次；两边异值冲突 | `_merge_scalar` 四态（proof / original / both_same / base）；冲突原因含块、笔迹、属性与三个值 |
| 创建时已有每对笔迹保留任一方改变的相对前后；都没改保持原关系 | 对 `base_order` 中每对求 base / proof `pb.order` / 原画当前块序三者的二元关系，按同样三方规则选合并方向，生成有向约束边 |
| 后来在原画新增的笔迹保持合入时原画的相对前后 | 约束图节点为合入时块内全部活笔迹（创建集合 C ∪ 新增 N）；涉及 N 的每一对（含 N 与旧笔）直接取原画当前块序关系 |
| 所有顺序关系要能同时成立，否则报告冲突；任一选中块冲突指出块和原因；整份不写入 | 约束图每对节点一条边，Kahn 拓扑 + DFS 找环，环时给出 `r → y → b` 式原因；多块原因汇总为 `conflicts:[{block_key,bx,by,reasons[]}]`，HTTP 409；后端不应用任何块、不 save，校样仍 `open` |
| 成功后保留各块合入的笔迹状态，仍可继续编辑 | 每块写入 `doc.block_states[key] = BlockLayerState(order=合并拓扑序, visible/opacity=合并值)`；之后现有加笔 / 隐藏 / 改不透明度 / 移动 / 烧录照常，且全部走块实际状态 |
| 新笔迹追加在它经过的各块上方 | `CanvasDocument.add_stroke` 同步把新 id append 到每个相交块的显式 `order`；无显式顺序的块派生自全局末尾，天然在顶 |
| 原画全局隐藏 / 显示一笔，对仍可编辑的各块生效 | `CanvasDocument.set_visible` 改全局 `Stroke.visible` 并把值写入每个未冻结相交块的 `BlockLayerState.visible`（冻结块已在底图，跳过）；HTTP `POST /api/strokes/<id>/visibility` |
| 全局移动一笔：每块内放到全局新序中离它最近且在该块仍可编辑的前一笔之后，无前笔则块最底；其他笔保持块内原序 | `CanvasDocument._propagate_global_move`：全局列表先移动，再按新全局序从近到远找 `anchor`，只在该块显式顺序中移除 / 插入被移动笔；无独立块序的块由全局过滤等价得到 |
| 块查询、画布导出、之后烧录按各块实际笔迹状态工作 | `block_view` / `canvas_view` / `block_image` / `canvas_image` / `request_burn` 全部改走 `doc.resolved_layers` + `render_resolved_block` / `capture_block_candidate`；层 DTO 的 `order` 是块内下标，另附 `global_order` 与 `block_state` |
| 所选块有待定烧录：不能创建 / 合入校样 | 创建时 `pending_burn_for(key)` 非空 → `BurnInProgressError`（409）；合入计划检查 `pending_keys` → 块冲突原因 |
| 创建后该块确认过新烧录，即使底图一样也不能合入 | 每块记录 `base_burn_id`；合入时与 `confirmed_base_for(key).burn_id` 比较，不等即冲突（比回执身份，不比较像素） |
| 烧录最终失败可继续合入；未选择块的待定 / 新确认烧录不阻塞 | 失败烧录不产生 confirmed 底图、`status=failed` 不在 pending 集合；守门只遍历校样选中的 `proof.blocks` 键 |
| 用随后取得的烧录回执登记印样时保留所烧块当时的叠放顺序、不透明度、供稿归属 | `BurnState.layer_snapshots` 在发起烧录时按块实际层栈保存 `[{stroke_id,opacity,supplier}]`（随 state.json 持久化，丢回执重启对账后仍在）；`_layers_for_burn` 用快照而非当前可变值重建印样图层；`burn.included` 即当时底→顶顺序 |
| 重启后可继续处理未合入校样，已合入内容保留 | `PaintBackend.load` 读 `proofs` 段与 `doc.block_states`；服务启动自动对账烧录后即可继续调整 / 合入；`tests/test_proofs.py` 含全新进程加载断言 |
| 合入与编辑 / 烧录 / 查询并发等价于某个完整顺序；整画导出读不到半合入状态 | 所有后端方法共用 `threading.RLock`；合入在一次锁内完成全部块写入并只做一次原子 `state.json` replace；所有导出 / 查询都在同一把锁内渲染 |
| 画布重置使旧校样失效 | `init_canvas` 重建文档 / 烧录并把所有 `open` 校样置 `invalidated(canvas_reset)`（记录保留可查，调整 / 合入返回 409）；印样库不受影响 |

可复跑的 HTTP 操作示例（真实服务子进程 + 38 项断言 + 逐像素比对 + 重启）：

```bash
./run_proof_demo.sh                 # 产出 demo_proofs_run/PROOF_DEMO_REPORT.md
python3 -m paintlab.proof_demo run --root /tmp/my-proof-demo
```

演示的两个核对场景与题目结尾要求一一对应：场景 `separate` 用跨两块的红笔验证
“一笔在两个块上的效果可以分开调整”（左 α64 + 换序、右隐藏，预览像素独立核算，
合入后导出与预览字节一致，重启后续合 `PR-0002`）；场景 `conflict` 用不透明度
双边异值 + 顺序环验证“有冲突时整份校样都没有写入”（409 逐块原因、画布 JSON
与 PNG 前后字节一致、校样仍 open、改齐后才成功）。

### 区域校样 HTTP 速览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/proofs` | 创建校样 `{blocks:[[bx,by],...]}`（也接受 `"bx,by"` 字符串 / `{bx,by}`）；选中块有待定烧录 → 409；返回 `PR-0001…` 详情（含每块底图摘要、`base_order`、`order` 与每层基准 / 工作值） |
| GET | `/api/proofs` | 校样摘要列表（状态 / 块 / 层数 / 顺序） |
| GET | `/api/proofs/<pid>` | 校样详情；`?preview=1` 时每块附 `preview_rgba8` |
| GET | `/api/proofs/<pid>/blocks/<bx>/<by>.png?matte=white\|black\|none` | 校样块预览 PNG（校样状态叠创建时底图） |
| POST | `/api/proofs/<pid>/blocks/<bx>/<by>/strokes/<sid>/visibility` | `{visible:bool}` 按块显隐 |
| POST | `/api/proofs/<pid>/blocks/<bx>/<by>/strokes/<sid>/opacity` | `{opacity:0..255}` 按块不透明度（整数） |
| POST | `/api/proofs/<pid>/blocks/<bx>/<by>/order` | `{order:[sid,…]}` 整体设置块内底→顶顺序（精确排列） |
| POST | `/api/proofs/<pid>/blocks/<bx>/<by>/strokes/<sid>/move` | `{index:n}` 或 `{after_id:sid\|null}` 块内移动 |
| POST | `/api/proofs/<pid>/merge` | 三方合入；成功 `{ok,proof,applied}`；冲突 **409** `{error,status:409,conflicts:[{block_key,bx,by,reasons:[…]}]}`，原画零写入 |
| POST | `/api/proofs/<pid>/discard` | 丢弃校样（置 `discarded`） |
| POST | `/api/strokes/<id>/opacity` | 原画侧全局改不透明度 `{opacity:0..255}`，传播到该笔仍可编辑的各块（三方合并需要原画侧的不透明度改动入口） |

冲突响应示例（`conflict` 场景真实输出）：

```json
{
  "status": 409,
  "conflicts": [
    {"block_key": "0,0", "bx": 0, "by": 0, "reasons": [
      "笔迹 r 的不透明度冲突：创建校样时为 128；校样改成 90，原画改成 200，两边改成不同值",
      "合并后的顺序关系无法同时成立（约束图存在循环）：r → y → b；请调整校样顺序或原画顺序后再合入"
    ]}
  ]
}
```

完整 curl 走查见 `demo_proofs_run/PROOF_DEMO_REPORT.md` 的 “关键 curl 示例”
一节（由演示脚本生成），也可直接运行上面的演示脚本观察全部请求与断言。

## 3.3 展览销售账（Exhibition Sales & Settlement）

画室在展览上出售印样时，要把每份实收按供稿者在成品上**实际留下的颜料**分账。
实现在 `paintlab/accounts.py`（分账规则 + 账本）与 `prints.py` 的贡献统计，
持久化在独立的 `<state_dir>/sales.json`（原子落盘，与 `state.json` / `prints.json` 分离）。

| 题目要求 | 实现位置与保证 |
| --- | --- |
| 登记提交展览编号、印样编号、售出份数（正整数）、每份实收（正整数分）；普通印样与多层拼版都可销售 | `POST /api/exhibitions/<ex>/sales`；`quantity` / `unit_price_cents` 用 `require_positive_int`（`bool` 也拒绝）；印样存在性检查（未知编号 404），拼版与烧录印样走同一路径 |
| 按**登记成功时**该展览的许可与**实际画面**分账；许可变化只影响之后的销售 | `PaintBackend.record_sale` 在**同一把后端锁内**取名单快照、算贡献、落账；销售的 `license_suppliers` 与贡献一起持久化，之后改名单只影响新销售 |
| 各供稿方按颜料在成品上实际留下的不透明度分成；画室自有颜料是单独一方 | `PrintLibrary.contributions` 返回 `{supplier_or_None: Fraction}`；`None` 即画室自有，独立参与分账 |
| 每个成品像素：贡献 = 该次落墨不透明度 × 上方保留颜料的透过率积；同一方全部像素相加 | `_flatten_stamps`：对每个成品像素维护落墨栈，从顶到底累计透过率并累加 `a × k`；结果全程 `Fraction` |
| 未获许可、被裁掉、完全遮住的颜料没有贡献 | 未许可图层在展开落墨时抽掉；超出印样画幅的落墨裁掉（拼版引用时再裁到上层画幅）；被上方不透明颜料盖住时透过率为 0 |
| 沿用裁切 / 偏移 / 重叠语义；同一印样多次摆放分别参与 | 拼版落墨 = 子印样落墨整体平移后接在自身落墨之后，再裁到本画幅；重复引用各次都展开平移；`test_sales.py` 与演示逐例核对 |
| 按精确贡献比例分每份实收：先取整分，剩余分按小数余量从大到小逐方补一分，同余量按供稿编号字典序、画室排在供稿方之后 | `accounts.split_cents`（`Fraction` 精确计算；`floors` 取整、按 `(-余量, 供稿方优先/画室殿后, 编号)` 排序补分；断言各分之和恰为实收） |
| 全透明印样的实收归画室 | 贡献全为 0 / 无参与方 → 单行 `{supplier: null, cents: 全部}` |
| 多份销售按单份分账乘以份数 | `scale_split(per_copy_split, quantity)`；`total_cents = quantity × unit_price_cents` |
| 退印提交同一展览内的原销售编号与退回份数（正整数），按原销售单份分账冲销，累计不得超过售出份数 | `POST /api/exhibitions/<ex>/returns`；`reversed_split = scale_split(per_copy, -quantity)`；`returned_quantity` 持久化，超退 409 |
| 每个展览独立结账，封存本期销售 / 退印与各方净额，并开启下一期 | `POST /api/exhibitions/<ex>/settle` → `B-0001…`：本期交易列表 + `parties` 净额（可为负）+ 销售/退印/净额合计；`period += 1` 且本期清空 |
| 即使原销售已结账，退印也计入登记退印时的本期；允许某方本期为负；原账单保持可查且金额不变 | 账单结账即深拷贝封存，之后不再引用；退印按当前 `state["period"]` 记入本期交易（演示 `R4` 退已结账的 `S9`，本期仅此一笔 → 负净额，`B-0001` 字节不变） |
| HTTP 查询可按编号核对单份分账与剩余可退份数，以及本期 / 已封存账单的交易与各方金额 | `GET .../sales/<sale_id>`（含 `remaining_returnable`）、`.../period`、`.../account`、`.../bills/<bill_id>`、`.../operations/<op_id>` |
| 每次销售、退印、结账由调用方给出展览内唯一操作号；同号同请求返回原操作结果（即使已结账或许可已变化）；同号不同请求拒绝 | 每个展览的 `operations[op]` 存 `{kind, fingerprint, result}`；`fingerprint` 是规范化请求 JSON（结账只含展览）。同号同请求直接返回**当时**结果；kind 或 payload 不同 → 409 |
| 并发销售、许可更新、退印、结账可按某个完整顺序解释，任何交易只归一期 | 销售 / 许可 / 退印 / 结账都持后端 `RLock`，结账在同一临界区内「封存并清空本期」，交易只会进入封存前或封存后的一期；演示 15 线程并发后校验每笔操作号恰好出现一次 |
| 重启后仍可继续处理与查询；画布重置不影响账目 | `sales.json` 由 `PaintBackend` 启动时加载；`init_canvas` 不触碰它（演示与测试做字节级断言） |
| 保留原有印样下载行为 | `render` 的输出路径未改（拼版仍按精确 source-over 与裁切）；演示核对重置画布前后 PNG 字节一致 |

交易归期示意（`period` 单调递增，只有结账能推进）：

```
期 1 ── 销售 S1 / S4 / … / 退印 R1 ── settle(C1) ──► 封存 B-0001（内容此后不可变）
                                                        │
期 2 ── 退印 R4（可退已结账的 S9）── settle(C2) ──► 封存 B-0002
                                                        │
期 3 ── 后续销售 / 退印 …
```

可复跑的 HTTP 示例（真实服务子进程 + 重启 + 独立算法逐方核对贡献与分账）：

```bash
./run_sales_demo.sh                 # 产出 demo_sales_run/SALES_DEMO_REPORT.md
python3 -m paintlab.sales_demo run --root /tmp/my-sales-demo
```

演示覆盖：不同许可下同一印样的分账差异、全透明 / 裁切 / 重叠 / 不重叠重复摆放、
许可快照与操作号幂等、超退拒绝、结账后跨期退印与原账单不变、并发与重启、
重置画布后账目与印样下载不变；贡献与单份分账均由演示脚本用独立实现
（逐像素逐落墨直接算 `a × 上方透过率积`，再独立取整补分）核对。



```
paintlab/
  rational.py    PremulColor(Fraction)：from_integer_rgba / over(source-over) / 导出四舍五入
  geometry.py    Rect（半开整点矩形）、BlockGrid（分块/跨块枚举/边缘残块）
  image.py       RationalImage（有理数像素缓冲、盖印、digest、JSON 载荷、PNG 编码/解码）
  model.py       Stroke（有序 rects + 整数色/不透明度 + seq + visible + consumed{block:burn} + supplier）
                 CanvasDocument（全局 z 序、增/移/隐藏/改不透明度、持久化 DTO）
                 BlockLayerState / ResolvedLayer（各块实际顺序与块级可见性/不透明度覆盖、
                 全局移动的“最近可编辑前一笔”块传播规则）
  composite.py   render_block / render_resolved_block / capture_burn_candidate /
                 capture_block_candidate（按块实际状态的烧录快照 + 图层时序快照）
  station.py     BurnStation（独立磁盘、唯一记录、幂等重放、重启加载、线程锁）
                 SimulatedBurnDevice（脚本化成功/故障）
                 LossyStationLink + PacketLost（丢包注入）
  backend.py     PaintBackend：原子 state.json（doc + burns + proofs）、request_burn、
                 _confirm、recover_pending、block_view/canvas_view、PNG 导出；
                 区域校样创建/调整/预览/合入编排（锁内原子三方合并）；
                 印样登记（底图链 + 烧录时刻图层快照）与按展览过滤出图
  proofs.py      Proof/ProofBlock/ProofLayer（校样快照与按块工作状态、序列化）、
                 plan_proof_merge（属性三方合并 + 成对顺序合并 + 环检测拓扑）、
                 ProofConflictError（逐块冲突原因）
  prints.py      PrintLibrary：印样/拼版登记、展览供稿名单、过滤渲染、prints.json 独立持久化
  accounts.py    展览销售账：贡献分账（split_cents 取整+余量补分）、销售/退印/分期结账、
                 操作号幂等（sales.json 独立持久化）
  api.py         stdlib ThreadingHTTPServer JSON API + 静态查看器（含 /api/proofs/* 路由）
  demo.py        双场景子进程重启演示与 Markdown 报告
  print_demo.py  印样库 HTTP 演示（真实服务子进程 + 重启 + 逐像素断言）
  proof_demo.py  区域校样 HTTP 演示（跨块分开调整 + 冲突整份不写入 + 重启续合 + 报告）
  sales_demo.py  展览销售/退印/结账 HTTP 演示（独立算法核对分账 + 并发 + 重启 + 报告）
  cli.py         `serve` / `demo` / `print-demo` / `proof-demo` / `sales-demo` / `selftest`
web/             单页查看器（index.html + app.js + styles.css）
tests/           110 个 unittest（含 test_proofs.py 35 例与三个子进程演示测试）
```

烧录状态机（后端 `BurnState.status`）：

```
                         request_burn(link)
  (不存在) ───────────────────────────────► pending
                                              │
            回执直达成功(无丢包链路) ──────────┼──► confirmed ──► 安装台记录图像为块底
                                              │                标记 included 笔迹 per-block consumed
            设备失败直达 ─────────────────────┼──► failed ──────► 不装底/不冻结，笔迹全保留可编辑
                                              │
            回包丢失(PacketLost) ─────────────┘ 保持 pending（已先落盘 state.json）
                                              │
                     重启后 recover_pending()：
              台里 read_record 命中 ───────────► confirmed_from_station（补回执+冻结）
              台里无记录 → 同 burn_id 重试：
                  成功 ───────────────────────► confirmed_after_retry
                  设备终态失败 ───────────────► failed_terminal
                  再次丢包 ───────────────────► still_pending（下次再对账）
```

并发与持久化：后端每步变更后把 `state.json` 写临时文件 + fsync + `os.replace`；烧录台记录文件独占创建、台账 append+fsync、目录 fsync；烧录台提交有线程锁，API 用 `ThreadingHTTPServer`。

## 5. HTTP API

所有请求/响应为 JSON；PNG 端点直接返回 `image/png`。错误体 `{"error": "...", "status": n}`。

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/health` | 健康检查 |
| GET | `/api/canvas` | 画布配置、`z_order`、笔迹（含 consumed）、烧录摘要、各块状态 |
| PUT/POST | `/api/canvas` | 初始化/重置 `{width,height,block_size}` |
| POST | `/api/strokes` | 提交笔迹 `{id?,rects:[[x0,y0,x1,y1],...],color:[r,g,b],opacity:0-255,visible?,supplier?}`（`supplier` 为供稿编号，缺省画室自有） |
| POST | `/api/strokes/<id>/move` | 重排 `{index}` 或 `{after_id}`（全局 z 序；并按“最近可编辑前一笔”规则传播到各块实际顺序） |
| POST | `/api/strokes/<id>/visibility` | `{visible:true/false}` 全局隐藏/显示，对仍可编辑的各块生效 |
| POST | `/api/strokes/<id>/opacity` | `{opacity:0-255}` 全局改不透明度，传播到该笔仍可编辑的各块（区域校样三方合并的原画侧入口） |
| POST | `/api/proofs` | 创建区域校样 `{blocks:[[bx,by],...]}` → `PR-0001…` 快照所选块底图与可编辑笔迹；所选块有待定烧录 → 409 |
| GET | `/api/proofs`、`/api/proofs/<pid>` | 校样摘要列表 / 详情（`?preview=1` 附各块 `preview_rgba8`） |
| GET | `/api/proofs/<pid>/blocks/<bx>/<by>.png?matte=white\|black\|none` | 校样块预览 PNG（校样状态叠创建时底图） |
| POST | `/api/proofs/<pid>/blocks/<bx>/<by>/strokes/<sid>/visibility` | 按块调整校样笔迹可见性 `{visible}`（只影响该块校样） |
| POST | `/api/proofs/<pid>/blocks/<bx>/<by>/strokes/<sid>/opacity` | 按块调整校样笔迹不透明度 `{opacity:0-255}` |
| POST | `/api/proofs/<pid>/blocks/<bx>/<by>/order` | 按块设置底→顶顺序 `{order:[sid,...]}`（创建集合的精确排列） |
| POST | `/api/proofs/<pid>/blocks/<bx>/<by>/strokes/<sid>/move` | 按块移动校样笔迹 `{index}` 或 `{after_id}` |
| POST | `/api/proofs/<pid>/merge` | 合入校样：成功返回 `{ok,proof,applied}`；任一选中块冲突 → 409 `{conflicts:[{block_key,bx,by,reasons}]}`，整份不写入 |
| POST | `/api/proofs/<pid>/discard` | 丢弃校样 |
| GET | `/api/blocks/<bx>/<by>?rational=1` | 块查询视图（含 confirmed_base / pending / layers 标记 / live 整数预览；`rational=1` 附有理数载荷） |
| GET | `/api/blocks` | 全部块视图 |
| POST | `/api/blocks/<bx>/<by>/burn` | 发起烧录，`{burn_id?, fault?}`；`fault` 可取 `none`（默认直达）、`drop_success`（提交后丢成功回执）、`drop_failure`（设备故障且丢失败回包）、`device_fail`（仅设备故障） |
| POST | `/api/recover` | 对所有 pending 与烧录台对账，返回 `items[]` |
| GET | `/api/burns`、`/api/burns/<id>` | 烧录状态 |
| GET | `/api/export/blocks/<bx>/<by>.png?which=live\|confirmed\|pending_candidate&matte=white\|black\|none` | 块 PNG（导出舍入） |
| GET | `/api/export/canvas.png?matte=white` | 整画布 PNG |
| POST | `/api/prints` | 凭已确认回执登记印样 `{burn_id}` → 固定编号 `P-0001…`（待定/失败回执 409，未知 burn 404） |
| POST | `/api/prints/composite` | 创建拼版印样 `{width,height,items:[{print,dx,dy},...]}`（从下到上；可重复引用、可引用拼版；偏移可为负） |
| GET | `/api/prints`、`/api/prints/<id>` | 印样列表 / 详情（图层与供稿编号、拼版定义、涉及供稿者汇总） |
| GET | `/api/exhibitions` | 全部展览及其当前获准供稿名单 |
| GET/PUT/POST | `/api/exhibitions/<ex>/suppliers` | 查询 / 设定某展览名单 `{suppliers:[...]}`；未设置为空名单 |
| GET | `/api/exhibitions/<ex>/prints/<id>.png` | 按该展览当前名单过滤出图（透明 PNG，导出时舍入） |
| GET | `/api/exhibitions/<ex>/prints/<id>` | 同上，JSON rgba8 预览 |
| GET | `/`、`/app.js`、`/styles.css` | 内置查看器 |

销售账路由（每个展览独立，操作号在展览内唯一；错误映射：未知销售/退印/账单 404，同号不同请求与超退 409，参数非法 400）：

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/exhibitions/<ex>/sales` | 登记销售 `{operation_id, print_id, quantity, unit_price_cents}`（后两者为正整数；`operation_id` 即本展览内的销售编号）→ 201 销售结果 |
| GET | `/api/exhibitions/<ex>/sales` | 展览内全部销售（含已结账期的原始分账与许可快照） |
| GET | `/api/exhibitions/<ex>/sales/<sale_id>` | 按编号核对：贡献、单份分账、总金额、许可快照、`returned_quantity`、`remaining_returnable` |
| POST | `/api/exhibitions/<ex>/returns` | 退印 `{operation_id, sale_id, quantity}`（同一展览内的原销售编号）→ 201 退印结果（`reversed_split` 为负数） |
| GET | `/api/exhibitions/<ex>/returns` | 全部退印（含原销售编号、份数、冲销分账） |
| POST | `/api/exhibitions/<ex>/settle` | 结账封存本期 `{operation_id}` → 201 不可变账单 `B-0001…`（交易 + 各方净额），随后开启下一期 |
| GET | `/api/exhibitions/<ex>/account` | 本期 + 全部已封存账单（交易明细与各方金额） |
| GET | `/api/exhibitions/<ex>/period` | 仅本期（交易、各方净额、销售/退印/净额合计） |
| GET | `/api/exhibitions/<ex>/bills`、`.../bills/<bill_id>` | 已封存账单列表 / 单张（内容封存后不再改变） |
| GET | `/api/exhibitions/<ex>/operations/<op_id>` | 按操作号取当时结果（即使已结账、许可已变化） |

curl 示例：

```bash
# 提交一笔跨块半透明红
curl -s -X POST localhost:8000/api/strokes -H 'Content-Type: application/json' -d \
  '{"id":"red","rects":[[2,2,14,6]],"color":[214,39,40],"opacity":128}'

# 对左块发起“丢回执”烧录，然后重启式对账
curl -s -X POST localhost:8000/api/blocks/0/0/burn -H 'Content-Type: application/json' \
  -d '{"burn_id":"b1","fault":"drop_success"}'
curl -s -X POST localhost:8000/api/recover

# 导出当前左块（白哑光）PNG
curl -o left.png 'localhost:8000/api/export/blocks/0/0.png?matte=white'
```

印样库 curl 示例：

```bash
# 提交带供稿编号的笔迹并烧录左块（直达确认）
curl -s -X POST localhost:8000/api/strokes -H 'Content-Type: application/json' -d \
  '{"id":"s1","rects":[[0,0,8,8]],"color":[40,160,60],"opacity":128,"supplier":"alice"}'
curl -s -X POST localhost:8000/api/blocks/0/0/burn -H 'Content-Type: application/json' -d '{"burn_id":"b2"}'

# 凭回执登记印样 → 固定编号；再拼一版 12x12（重复引用 + 偏移裁剪）
curl -s -X POST localhost:8000/api/prints -H 'Content-Type: application/json' -d '{"burn_id":"b2"}'
curl -s -X POST localhost:8000/api/prints/composite -H 'Content-Type: application/json' -d \
  '{"width":12,"height":12,"items":[{"print":"P-0001","dx":0,"dy":0},{"print":"P-0001","dx":6,"dy":6}]}'

# 管理员设定两个展览的获准供稿名单，观众按展览下载透明 PNG
curl -s -X PUT localhost:8000/api/exhibitions/hall-a/suppliers -H 'Content-Type: application/json' \
  -d '{"suppliers":["alice"]}'
curl -o p1-hall-a.png 'localhost:8000/api/exhibitions/hall-a/prints/P-0001.png'
curl -o p2-hall-b.png 'localhost:8000/api/exhibitions/hall-b/prints/P-0002.png'
```

区域校样 curl 示例（完整可运行版本由 `./run_proof_demo.sh` 驱动并逐像素断言）：

```bash
# 跨两块的红笔 + 左蓝 + 右绿（画布 16x8、block=8）
curl -s -X PUT localhost:8000/api/canvas -H 'Content-Type: application/json' \
  -d '{"width":16,"height":8,"block_size":8}'
curl -s -X POST localhost:8000/api/strokes -H 'Content-Type: application/json' \
  -d '{"id":"red","rects":[[2,2,14,6]],"color":[214,39,40],"opacity":128}'
curl -s -X POST localhost:8000/api/strokes -H 'Content-Type: application/json' \
  -d '{"id":"blue","rects":[[1,3,7,5]],"color":[37,99,235],"opacity":160}'
curl -s -X POST localhost:8000/api/strokes -H 'Content-Type: application/json' \
  -d '{"id":"green","rects":[[9,2,15,6]],"color":[40,160,60],"opacity":200}'

# 创建选两块的校样；左块把红降到 64 并换到蓝之上，右块隐藏红
PID=$(curl -s -X POST localhost:8000/api/proofs -H 'Content-Type: application/json' \
  -d '{"blocks":[[0,0],[1,0]]}' | python3 -c 'import sys,json;print(json.load(sys.stdin)["proof_id"])')
curl -s -X POST localhost:8000/api/proofs/$PID/blocks/0/0/strokes/red/opacity \
  -H 'Content-Type: application/json' -d '{"opacity":64}'
curl -s -X POST localhost:8000/api/proofs/$PID/blocks/0/0/order \
  -H 'Content-Type: application/json' -d '{"order":["blue","red"]}'
curl -s -X POST localhost:8000/api/proofs/$PID/blocks/1/0/strokes/red/visibility \
  -H 'Content-Type: application/json' -d '{"visible":false}'
curl -o left-proof.png  "localhost:8000/api/proofs/$PID/blocks/0/0.png?matte=none"
curl -o right-proof.png "localhost:8000/api/proofs/$PID/blocks/1/0.png?matte=none"

# 一次合入；冲突时 HTTP 409 且整份不写入（响应含 conflicts 块级原因）
curl -s -X POST localhost:8000/api/proofs/$PID/merge | python3 -m json.tool
```

销售账 curl 示例（完整可运行版本由 `./run_sales_demo.sh` 驱动，并用独立算法逐方核对贡献与分账）：

```bash
# 登记销售：展览编号 + 印样编号 + 售出份数 + 每份实收（整数分）+ 本展览内唯一操作号
curl -s -X POST localhost:8000/api/exhibitions/hall-a/sales -H 'Content-Type: application/json' \
  -d '{"operation_id":"S1","print_id":"P-0001","quantity":3,"unit_price_cents":100}'

# 按编号核对单份分账与剩余可退份数
curl -s localhost:8000/api/exhibitions/hall-a/sales/S1 | python3 -m json.tool

# 退印（累计不得超过售出份数）；已结账销售的退印计入登记退印时的本期
curl -s -X POST localhost:8000/api/exhibitions/hall-a/returns -H 'Content-Type: application/json' \
  -d '{"operation_id":"R1","sale_id":"S1","quantity":1}'

# 结账封存本期并开启下一期；再查本期 / 已封存账单 / 按操作号取原结果
curl -s -X POST localhost:8000/api/exhibitions/hall-a/settle -H 'Content-Type: application/json' \
  -d '{"operation_id":"C1"}'
curl -s localhost:8000/api/exhibitions/hall-a/account | python3 -m json.tool
curl -s localhost:8000/api/exhibitions/hall-a/bills/B-0001 | python3 -m json.tool
curl -s localhost:8000/api/exhibitions/hall-a/operations/S1 | python3 -m json.tool
```

> 真实部署时，`LossyStationLink` 只是故障注入；正常链路直连 `BurnStation`（可把它换成
> HTTP/gRPC 客户端，只要保留 `submit(BurnRequest)->StationRecord` 与
> `read_record(burn_id)->StationRecord|None` 两个语义和 `burn_id` 幂等约定）。

## 6. 测试覆盖

`tests/` 共 110 个用例：

- `test_rational.py`：预乘公式、.5 四舍五入、两次半透明叠色的精确分数、顺序敏感性；
- `test_geometry.py`：矩形校验/求交、分块跨切、边缘残块；
- `test_composite_model.py`：跨块栅格、z 序/重排、隐藏、按块冻结、笔内有序矩形重叠精确叠加、烧录候选参与集合；
- `test_station.py`：唯一记录/台账一行、幂等重放、id 冲突、故障无记录、磁盘重启重建、丢包链路（成功/失败/查询）；
- `test_backend_recovery.py`：两个丢包重启情形的完整断言、直达成功、块间并发与同块冲突、隐藏旧笔迹不被误捕获、状态二次重启持久化；
- `test_api.py`：HTTP 全链路（含 202 pending → recover → PNG → 静态页 → 错误映射）；
- `test_prints.py`：印样库——供稿编号字段与旧存档默认、底图链完整图层栈、未确认回执拒登记、
  画布变更/重置后印样不变、遮盖层抽掉后下方颜料精确显露、画室自有恒可用、拼版偏移/裁剪/
  重复引用/嵌套、渲染时刻过滤（撤回期间新建拼版恢复后显色）、一次出图一份名单快照、
  重启持久化、对画布与烧录台的字节级隔离、参数校验、PNG 编解码往返、HTTP 全链路；
- `test_demo_subprocess.py`：以子进程跑完整 `paintlab.demo run` 并校验报告、断言与磁盘记录；
- `test_proofs.py`（35 例）：区域校样——快照含隐藏笔与当时底图、按块可见性/不透明度/顺序
  调整与独立像素预览、合入前三方属性合并四态、成对顺序三方合并与循环冲突（含环原因）、
  新笔迹位置、全局显隐/改不透明度/全局移动的块传播最近锚点规则、烧录四门控
  （待定拒建/拒合、创建后新确认失效、失败可合、未选块不阻塞）、印样登记保留烧录时刻
  顺序/不透明度/供稿（含丢回执重启对账）、重启持久化未合校样与已合块状态、重置失效、
  六线程并发合入/编辑/导出无损坏、HTTP 全链路与 409 conflicts 结构；
- `test_proof_demo_subprocess.py`：以子进程跑完整 `paintlab.proof_demo run`，校验
  `PROOF_DEMO_REPORT.md`、38 项断言全过与关键 PNG / state.json 产物。
- `test_sales.py`（20 例）：展览销售账——分账舍入（取整 + 余量降序 + 同余量按供稿编号序、画室殿后、全透明归画室、贡献 0 不参与）、
  贡献公式（叠层精确分数、未许可/完全遮住/裁掉为 0、重复摆放分别参与、总贡献 = 像素不透明度之和）、
  销售/退印/结账/跨期退印与原账单不变、操作号幂等与冲突、账本持久化、HTTP 全链路与错误映射、重置画布不改账本；
- `test_sales_demo_subprocess.py`：以子进程跑完整 `paintlab.sales_demo run`，校验
  `SALES_DEMO_REPORT.md`、100 项断言全过与 sales.json / state.json / prints.json 产物。

## 7. 设计边界与说明

- **舍入时机**：内部全程 `Fraction`；整数化只发生在 PNG / `rgba8` 查询预览 / 导出 JSON。
  烧录台记录保存的是有理数图像载荷（不是舍入后的位图），因此烧录底与后续笔迹继续精确合成。
- **同块并发烧录**：同一时刻每个块最多一个 `pending` 烧录；不同块互不阻塞。需要连续多次烧同一块时，
  等前一次收敛（确认或失败）后再发起；确认后的新烧录会把最新整图（含上一层底）再次快照成新底。
- **笔迹不可删除、可隐藏/重排**：题目只要求重排与隐藏；模型保留全部笔迹与 seq 以支撑顺序不变量。
- **销售账的贡献是“解析式”而非逐像素图像差分**：贡献只取决于印样内容（图层 / 拼版 / 摆放）
  与许可快照，因此一次销售登记不重渲染 PNG，也不受之后画布、印样库新登记、许可变化影响；
  分账全程 `Fraction`，整数分只在 `split_cents` 的最后一步产生。
- **操作号即销售编号 / 退印编号**：同一个展览内销售、退印、结账共用一个操作号命名空间，
  因此同号跨类型也是冲突（409）；销售编号天然满足“同一展览内唯一”。
- **全局 z 序与块实际顺序并存**：`CanvasDocument.strokes` 的全局列表仍是全局移动 / 画布总览的
  唯一全局顺序，旧测试与直接使用模型的代码语义不变；`CanvasDocument.block_states[key]` 保存
  校样合入后该块独立的底→顶顺序与块级可见性 / 不透明度覆盖，缺省（`order` 为空）时块顺序
  派生自全局 z 序过滤。块查询、整画导出、烧录候选一律走 `resolved_layers()`，因此同一跨块笔
  迹在不同块可以有不同状态；全局显隐 / 改不透明度 / 移动按题目规则传播到每个仍可编辑的块。
- **校样合入是纯函数计划 + 单锁原子提交**：`plan_proof_merge` 不修改状态，冲突（属性异值、
  顺序环、烧录守门）一次性汇总到每个选中块；只有全部块可合并时才在 `PaintBackend.merge_proof`
  的同一把锁内写入所有块状态并落盘一次，失败路径零写入。校样记录本身保留为 `open/merged/
  invalidated/discarded` 四种状态与合入摘要，便于重启后继续处理与审计。
- **“重启”的演示粒度**：演示用独立 Python 子进程分别执行 phase 与 recover，后端状态与烧录台记录
  都是真实磁盘文件；HTTP 服务启动时也会自动调用一次 `recover_pending()`。
- 时间戳使用 UTC ISO-8601；记录号含单调序号与随机后缀，摘要为规范化有理数 JSON 的 SHA-256。
