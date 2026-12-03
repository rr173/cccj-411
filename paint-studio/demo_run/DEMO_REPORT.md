# 数字画室后端 · 烧录台丢包与重启恢复演示报告

- 运行根目录：`demo_run`
- 合成：预乘有理数 source-over（`fractions.Fraction` 精确计算），导出 PNG 时四舍五入到 RGBA8
- 烧录台磁盘：每个场景独立 `station/`（`ledger.jsonl` + `records/<burn_id>.json` + `attempts.log`）
- 后端状态：每个场景独立 `backend/state.json`，每次变更原子落盘
- 重启方式：phase1 与 recover 分别由**全新 Python 子进程**执行，仅共享两块磁盘


## 情形一：烧录成功但回执回包丢失（已烧完）

红笔横跨左右两块；仅烧左块。烧录台先把候选图像与真实记录写入自己的磁盘，成功回执被链路丢弃，后端保持 `pending`。待定期间蓝笔录入并被标记为 `appended_after_pending`。重启后对账读到台里记录 → 补出不可撤销回执：左块红被冻结进物理底图，蓝叠在其上；红在右块仍是活笔迹，可继续隐藏。

### 时间线

> [phase1:success] 工作目录 demo_run/scenario-success
> [phase1:success] 画布 16x8，块大小 8 → 2 个块：(0,0) 左 / (1,0) 右
> [phase1:success] 录入半透明红笔迹 red：矩形 [2, 2, 14, 6]，rgba=(214,39,40,128)，横跨左块 x<8 与右块 x>=8
> [phase1:success] 烧录前左块活层顺序: ['red']；右块同样有红: True
> [phase1:success] 发起左块烧录 burn-success（烧录台磁盘: demo_run/scenario-success/station）
> [phase1:success] 后端收到的调用结果: outcome=response_lost status=pending
> [phase1:success]   传输说明: 烧录台已完成 burn-success 并写入真实记录，但回执回包丢失
> [phase1:success] 烧录台磁盘上已存在真实记录 REC-000001-cb52efca (seq=1, digest=12307cc2bece786d…)
> [phase1:success] → 典型‘已烧完却丢回包’：后端只看到丢包，烧录保持 pending
> [phase1:success] 待定期间追加半透明蓝笔迹 blue：矩形 [1, 3, 7, 5]，rgba=(37,99,235,160)，仅在左块
> [phase1:success] 左块查询（待定中）: burn_pending=True，笔迹顺序标记={'red': 'captured_in_pending', 'blue': 'appended_after_pending'}
> [phase1:success] 右块查询: burn_pending=False（其余块照常），红仍在: True
> [recover:success] 新进程启动：加载后端状态与烧录台独立磁盘
> [recover:success] 磁盘上恢复出的待定烧录: ['burn-success']；烧录台记录数=1
> [recover:success] 重启后、对账前查询左块：burn_pending=True，显示上次已确认图像的底烧录=None（待定标记仍在）
> [recover:success] 对账结果: outcome=confirmed_from_station
> [recover:success] 补出不可撤销回执: record_id=REC-000001-cb52efca receipt=burn-success digest=12307cc2bece786d…
> [recover:success] 左块：红已随烧录冻结进底图（frozen={'red': 'burn-success'}），活层只剩蓝 ['blue']
> [recover:success] 右块（未烧）活层=['red']，红不受左块烧录影响
> [recover:success] 在右块隐藏红后，右块原红像素 (10,3) 导出为白底色 (255, 255, 255, 255)
> [recover:success] 左块蓝像素 (1,4) 白哑光导出 (118, 157, 242, 255)（蓝仍叠在烧录红底之上）
> [recover:success] 断言 left_not_pending: PASS
> [recover:success] 断言 left_base_is_burn: PASS
> [recover:success] 断言 red_frozen_only_on_left: PASS
> [recover:success] 断言 left_live_only_blue: PASS
> [recover:success] 断言 right_still_has_red_live: PASS
> [recover:success] 断言 right_red_hide_works: PASS
> [recover:success] 断言 right_hidden_pixel_is_white_matte: PASS
> [recover:success] 断言 left_blue_still_live_after_hiding_red: PASS
> [recover:success] 断言 left_blue_pixel_blueish: PASS

### 关键事实

- burn_id：`burn-success`
- phase1 调用结果：`response_lost`；后端状态：`pending`
- 丢包后烧录台是否已有真实记录：**True**
  - 记录号 `REC-000001-cb52efca`，台账序号 1，摘要 `12307cc2bece786d0a1e9622…`
- 待定中左块笔迹标记：`{'blue': 'appended_after_pending', 'red': 'captured_in_pending'}`
- 重启对账结果：**`confirmed_from_station`**；最终烧录状态：`confirmed`
- 回执：`REC-000001-cb52efca` / digest `12307cc2bece786d0a1e9622…`
- 最终 z 序：`['red', 'blue']`

### 断言

- [x] `left_base_is_burn`
- [x] `left_blue_pixel_blueish`
- [x] `left_blue_still_live_after_hiding_red`
- [x] `left_live_only_blue`
- [x] `left_not_pending`
- [x] `red_frozen_only_on_left`
- [x] `right_hidden_pixel_is_white_matte`
- [x] `right_red_hide_works`
- [x] `right_still_has_red_live`

### 产物图像（白哑光导出，整数四舍五入）

![01_red_left.png](scenario-success/artifacts/01_red_left.png)
![01_red_right.png](scenario-success/artifacts/01_red_right.png)
![02_pending_candidate_red.png](scenario-success/artifacts/02_pending_candidate_red.png)
![02_pending_left_confirmed_base.png](scenario-success/artifacts/02_pending_left_confirmed_base.png)
![02_pending_left_live.png](scenario-success/artifacts/02_pending_left_live.png)
![02_right_unaffected_red.png](scenario-success/artifacts/02_right_unaffected_red.png)
![03_restart_query_confirmed_base.png](scenario-success/artifacts/03_restart_query_confirmed_base.png)
![04_success_left_base_red.png](scenario-success/artifacts/04_success_left_base_red.png)
![04_success_left_live_redbase_blue.png](scenario-success/artifacts/04_success_left_live_redbase_blue.png)
![05_success_right_red.png](scenario-success/artifacts/05_success_right_red.png)
![06_success_right_red_hidden.png](scenario-success/artifacts/06_success_right_red_hidden.png)
![07_success_canvas_final.png](scenario-success/artifacts/07_success_canvas_final.png)


## 情形二：烧录未执行且失败回包丢失（设备故障）

同样的红跨块、只烧左、中途加蓝、同样丢第一次回包；但模拟设备在写记录前故障，台里没有该 burn 的真实记录。重启对账用同一 burn_id 幂等重试，设备仍故障 → 烧录终态失败：不装底图、不冻结笔迹，红/蓝按原顺序（红先蓝后）保留，红仍可隐藏，也仍可重排。

### 时间线

> [phase1:failure] 工作目录 demo_run/scenario-failure
> [phase1:failure] 画布 16x8，块大小 8 → 2 个块：(0,0) 左 / (1,0) 右
> [phase1:failure] 录入半透明红笔迹 red：矩形 [2, 2, 14, 6]，rgba=(214,39,40,128)，横跨左块 x<8 与右块 x>=8
> [phase1:failure] 烧录前左块活层顺序: ['red']；右块同样有红: True
> [phase1:failure] 发起左块烧录 burn-failure（烧录台磁盘: demo_run/scenario-failure/station）
> [phase1:failure] 后端收到的调用结果: outcome=response_lost status=pending
> [phase1:failure]   传输说明: 设备失败回包在传输中丢失（burn-failure）: 模拟烧录设备故障：burn_id=burn-failure 未执行物理烧录，烧录台未写任何真实记录
> [phase1:failure] 烧录台无 burn-failure 真实记录；attempts.log 诊断: 模拟烧录设备故障：burn_id=burn-failure 未执行物理烧录，烧录台未写任何真实记录
> [phase1:failure] → 设备未执行且失败回包也丢失：后端同样保持 pending
> [phase1:failure] 待定期间追加半透明蓝笔迹 blue：矩形 [1, 3, 7, 5]，rgba=(37,99,235,160)，仅在左块
> [phase1:failure] 左块查询（待定中）: burn_pending=True，笔迹顺序标记={'red': 'captured_in_pending', 'blue': 'appended_after_pending'}
> [phase1:failure] 右块查询: burn_pending=False（其余块照常），红仍在: True
> [recover:failure] 新进程启动：加载后端状态与烧录台独立磁盘
> [recover:failure] 磁盘上恢复出的待定烧录: ['burn-failure']；烧录台记录数=0
> [recover:failure] 重启后、对账前查询左块：burn_pending=True，显示上次已确认图像的底烧录=None（待定标记仍在）
> [recover:failure] 对账结果: outcome=failed_terminal
> [recover:failure] 终态错误: 模拟烧录设备故障：burn_id=burn-failure 未执行物理烧录，烧录台未写任何真实记录
> [recover:failure] 烧录终态失败：未安装底图、未冻结任何笔迹；文档顺序仍为 ['red', 'blue']（红为原笔迹，蓝按后来顺序接上）
> [recover:failure] 左块隐藏红后，原红蓝重叠像素 (3,3) 变为蓝调 (118, 157, 242, 255)
> [recover:failure] 重排后 z 序 ['blue', 'red']（红移到蓝之上），导出图已更新
> [recover:failure] 断言 burn_marked_failed: PASS
> [recover:failure] 断言 left_not_pending: PASS
> [recover:failure] 断言 left_no_base_installed: PASS
> [recover:failure] 断言 no_stroke_frozen: PASS
> [recover:failure] 断言 order_red_then_blue_preserved: PASS
> [recover:failure] 断言 left_live_red_and_blue: PASS
> [recover:failure] 断言 failure_left_hide_red_works: PASS
> [recover:failure] 断言 failure_hide_red_leaves_blue: PASS
> [recover:failure] 断言 failure_reorder_red_on_top: PASS
> [recover:failure] 断言 failure_right_red_unaffected: PASS

### 关键事实

- burn_id：`burn-failure`
- phase1 调用结果：`response_lost`；后端状态：`pending`
- 丢包后烧录台是否已有真实记录：**False**
- 待定中左块笔迹标记：`{'blue': 'appended_after_pending', 'red': 'captured_in_pending'}`
- 重启对账结果：**`failed_terminal`**；最终烧录状态：`failed`
- 失败原因：模拟烧录设备故障：burn_id=burn-failure 未执行物理烧录，烧录台未写任何真实记录
- 最终 z 序：`['blue', 'red']`

### 断言

- [x] `burn_marked_failed`
- [x] `failure_hide_red_leaves_blue`
- [x] `failure_left_hide_red_works`
- [x] `failure_reorder_red_on_top`
- [x] `failure_right_red_unaffected`
- [x] `left_live_red_and_blue`
- [x] `left_no_base_installed`
- [x] `left_not_pending`
- [x] `no_stroke_frozen`
- [x] `order_red_then_blue_preserved`

### 产物图像（白哑光导出，整数四舍五入）

![01_red_left.png](scenario-failure/artifacts/01_red_left.png)
![01_red_right.png](scenario-failure/artifacts/01_red_right.png)
![02_pending_candidate_red.png](scenario-failure/artifacts/02_pending_candidate_red.png)
![02_pending_left_confirmed_base.png](scenario-failure/artifacts/02_pending_left_confirmed_base.png)
![02_pending_left_live.png](scenario-failure/artifacts/02_pending_left_live.png)
![02_right_unaffected_red.png](scenario-failure/artifacts/02_right_unaffected_red.png)
![03_restart_query_confirmed_base.png](scenario-failure/artifacts/03_restart_query_confirmed_base.png)
![04_failure_left_red_blue.png](scenario-failure/artifacts/04_failure_left_red_blue.png)
![05_failure_left_hide_red_only_blue.png](scenario-failure/artifacts/05_failure_left_hide_red_only_blue.png)
![06_failure_left_reordered_red_top.png](scenario-failure/artifacts/06_failure_left_reordered_red_top.png)
![07_failure_right_red.png](scenario-failure/artifacts/07_failure_right_red.png)
![08_failure_canvas_final.png](scenario-failure/artifacts/08_failure_canvas_final.png)
