# 数字画室 · 桌面颜料模拟后端（PaintLab）

为“数字画室”桌面颜料模拟提供的后端：画笔事件以**有序整点像素矩形**提交，
携带整数颜色与不透明度；合成在**预乘有理数颜色**上按经典 source-over 精确进行，
只在导出时四舍五入到整数。作者可重排 / 隐藏未冻结笔迹；烧录台把指定块的当前
图像确认成不可撤销的物理颜料底，并生成烧录回执；烧录台有独立磁盘，支持
“已烧完但丢回包”后的重启对账。**印样库**把已烧录图块登记为可反复借用的
展览印样：凭已确认回执登记、取得固定编号，支持拼版与按展览的供稿许可过滤出图。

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

# 运行全部测试（52 个用例，含真实子进程演示与 HTTP 冒烟）
python3 -m unittest discover -s tests -p "test_*.py"

# 启动 HTTP API + 内置 Web 查看器
python3 -m paintlab serve --host 127.0.0.1 --port 8000
# 浏览器打开 http://127.0.0.1:8000/
```

也可以用 `./run_demo.sh`、`./run_print_demo.sh`、`./run_tests.sh`。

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

## 4. 架构与状态机

```
paintlab/
  rational.py    PremulColor(Fraction)：from_integer_rgba / over(source-over) / 导出四舍五入
  geometry.py    Rect（半开整点矩形）、BlockGrid（分块/跨块枚举/边缘残块）
  image.py       RationalImage（有理数像素缓冲、盖印、digest、JSON 载荷、PNG 编码/解码）
  model.py       Stroke（有序 rects + 整数色/不透明度 + seq + visible + consumed{block:burn} + supplier）
                 CanvasDocument（全局 z 序、增/移/隐藏、持久化 DTO）
  composite.py    render_block / capture_burn_candidate（烧录快照与参与集合）
  station.py     BurnStation（独立磁盘、唯一记录、幂等重放、重启加载、线程锁）
                 SimulatedBurnDevice（脚本化成功/故障）
                 LossyStationLink + PacketLost（丢包注入）
  backend.py     PaintBackend：原子 state.json、request_burn、_confirm、recover_pending、
                 block_view/canvas_view、PNG 导出；BurnState/Receipt/RecoveryItem；
                 印样登记（底图链展开）与按展览过滤出图的编排
  prints.py      PrintLibrary：印样/拼版登记、展览供稿名单、过滤渲染、prints.json 独立持久化
  api.py         stdlib ThreadingHTTPServer JSON API + 静态查看器
  demo.py        双场景子进程重启演示与 Markdown 报告
  print_demo.py  印样库 HTTP 演示（真实服务子进程 + 重启 + 逐像素断言）
  cli.py         `serve` / `demo` / `print-demo` / `selftest`
web/             单页查看器（index.html + app.js + styles.css）
tests/           52 个 unittest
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
| POST | `/api/strokes/<id>/move` | 重排 `{index}` 或 `{after_id}` |
| POST | `/api/strokes/<id>/visibility` | `{visible:true/false}` 隐藏/显示 |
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

> 真实部署时，`LossyStationLink` 只是故障注入；正常链路直连 `BurnStation`（可把它换成
> HTTP/gRPC 客户端，只要保留 `submit(BurnRequest)->StationRecord` 与
> `read_record(burn_id)->StationRecord|None` 两个语义和 `burn_id` 幂等约定）。

## 6. 测试覆盖

`tests/` 共 52 个用例：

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
- `test_demo_subprocess.py`：以子进程跑完整 `paintlab.demo run` 并校验报告、断言与磁盘记录。

## 7. 设计边界与说明

- **舍入时机**：内部全程 `Fraction`；整数化只发生在 PNG / `rgba8` 查询预览 / 导出 JSON。
  烧录台记录保存的是有理数图像载荷（不是舍入后的位图），因此烧录底与后续笔迹继续精确合成。
- **同块并发烧录**：同一时刻每个块最多一个 `pending` 烧录；不同块互不阻塞。需要连续多次烧同一块时，
  等前一次收敛（确认或失败）后再发起；确认后的新烧录会把最新整图（含上一层底）再次快照成新底。
- **笔迹不可删除、可隐藏/重排**：题目只要求重排与隐藏；模型保留全部笔迹与 seq 以支撑顺序不变量。
- **“重启”的演示粒度**：演示用独立 Python 子进程分别执行 phase 与 recover，后端状态与烧录台记录
  都是真实磁盘文件；HTTP 服务启动时也会自动调用一次 `recover_pending()`。
- 时间戳使用 UTC ISO-8601；记录号含单调序号与随机后缀，摘要为规范化有理数 JSON 的 SHA-256。
