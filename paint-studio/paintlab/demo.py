"""无真实设备烧录台的端到端演示。

演示严格对应题目中的例子与两个分支：

* 画布 16×8、块大小 8 → 左右两个块；
* 一笔半透明红 ``red``（矩形 x=2..14, y=2..6，alpha=128）横跨左右两块；
* 只烧左侧块，burn_id 分别为 ``burn-success`` / ``burn-failure``；
* 烧录等待期间追加半透明蓝 ``blue``（左块内，alpha=160）；
* 链路对每个烧录的**第一次回包丢包**（两种情形经过同样的丢包）：

  - ``success``：烧录台已提交并把真实记录写进自己的磁盘，成功回执被丢；
    phase1 进程退出；``recover`` 是**全新进程**，从后端状态目录与烧录台
    磁盘重启对账 → 查到记录 → 补回执 → 左块冻结红、叠蓝；右块红仍可隐藏。
  - ``failure``：模拟设备在写记录之前故障，失败回包同样被丢；phase1 退出；
    新进程对账时台里无记录，用同一 burn_id 幂等重试，设备仍故障 → 终态失败；
    红/蓝原顺序保留，红仍可隐藏 / 重排。

用法：

    python -m paintlab.demo                 # 跑完整双场景（含真实子进程重启）
    python -m paintlab.demo run --root DIR
    python -m paintlab.demo phase   --root DIR/scenario-success --scenario success
    python -m paintlab.demo recover --root DIR/scenario-success --scenario success
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from .backend import PaintBackend
from .station import BurnStation, LossyStationLink, SimulatedBurnDevice

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_ROOT = PROJECT_ROOT / "demo_run"

CANVAS_W, CANVAS_H, BLOCK = 16, 8, 8
RED_ID, BLUE_ID = "red", "blue"
RED_RECT = [[2, 2, 14, 6]]
BLUE_RECT = [[1, 3, 7, 5]]
RED_COLOR, RED_OPACITY = [214, 39, 40], 128
BLUE_COLOR, BLUE_OPACITY = [37, 99, 235], 160

SCENARIOS = ("success", "failure")


def burn_id_for(scenario: str) -> str:
    return f"burn-{scenario}"


def scenario_dir(root: Path, scenario: str) -> Path:
    return Path(root) / f"scenario-{scenario}"


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")


def _read_json(path: Path) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _matte_pixel(view_or_image_row, x: int, y: int):
    return view_or_image_row[y][x]


# --------------------------------------------------------------------------- #
# Phase 1：建画布、跨块红、发起烧录（丢包）、待定期间追加蓝，然后进程结束
# --------------------------------------------------------------------------- #

def phase_scenario(root: str | Path, scenario: str) -> dict[str, Any]:
    root = Path(root)
    if root.exists() and any(root.iterdir()):
        raise SystemExit(f"phase 目录非空，拒绝覆盖: {root}（请使用新的 --root）")
    artifacts = root / "artifacts"
    artifacts.mkdir(parents=True, exist_ok=True)
    bid = burn_id_for(scenario)
    device_fails = scenario == "failure"

    faults = {
        "scenario": scenario,
        "burn_id": bid,
        "packet_loss": "drop_first_response",
        "station_device": "fail_before_record" if device_fails else "commit_record",
        "note": "两种情形使用同一条丢包脚本：第一次烧录回包一律丢弃",
    }
    _write_json(root / "faults.json", faults)

    backend = PaintBackend.create(root / "backend", CANVAS_W, CANVAS_H, BLOCK)
    station = BurnStation(
        root / "station",
        device=SimulatedBurnDevice(fail_burns={bid} if device_fails else set()),
    )
    backend.attach_station(station)
    link = LossyStationLink(station, drop_first_submit={bid})

    log: list[str] = []

    def say(msg: str) -> None:
        print(msg, flush=True)
        log.append(msg)

    say(f"[phase1:{scenario}] 工作目录 {root}")
    say(f"[phase1:{scenario}] 画布 {CANVAS_W}x{CANVAS_H}，块大小 {BLOCK} → 2 个块：(0,0) 左 / (1,0) 右")

    red = backend.add_stroke(RED_RECT, RED_COLOR, RED_OPACITY, stroke_id=RED_ID)
    say(f"[phase1:{scenario}] 录入半透明红笔迹 {red.id}：矩形 {RED_RECT[0]}，rgba=({RED_COLOR[0]},"
        f"{RED_COLOR[1]},{RED_COLOR[2]},{RED_OPACITY})，横跨左块 x<8 与右块 x>=8")

    backend.write_block_png(artifacts / "01_red_left.png", 0, 0)
    backend.write_block_png(artifacts / "01_red_right.png", 1, 0)
    left_before = backend.block_view(0, 0)
    right_before = backend.block_view(1, 0)
    say(f"[phase1:{scenario}] 烧录前左块活层顺序: "
        f"{[l['stroke_id'] for l in left_before['layers'] if l['kind'] == 'stroke']}；"
        f"右块同样有红: {any(l.get('stroke_id') == RED_ID for l in right_before['layers'])}")

    say(f"[phase1:{scenario}] 发起左块烧录 {bid}（烧录台磁盘: {root / 'station'}）")
    attempt = backend.request_burn(0, 0, burn_id=bid, link=link)
    say(f"[phase1:{scenario}] 后端收到的调用结果: outcome={attempt.outcome} status={attempt.status}")
    say(f"[phase1:{scenario}]   传输说明: {attempt.note}")

    record_after_loss = station.read_record(bid)
    if scenario == "success":
        assert attempt.outcome == "response_lost", attempt
        assert record_after_loss is not None, "成功场景：烧录台应已落盘真实记录"
        say(f"[phase1:{scenario}] 烧录台磁盘上已存在真实记录 {record_after_loss.record_id} "
            f"(seq={record_after_loss.station_seq}, digest={record_after_loss.image_digest[:16]}…)")
        say(f"[phase1:{scenario}] → 典型‘已烧完却丢回包’：后端只看到丢包，烧录保持 pending")
    else:
        assert attempt.outcome == "response_lost", attempt
        assert record_after_loss is None, "失败场景：设备在写记录前故障，台里不应有记录"
        fails = [a for a in station.attempts_tail() if a.get("event") == "device_failed"]
        say(f"[phase1:{scenario}] 烧录台无 {bid} 真实记录；attempts.log 诊断: "
            f"{fails[-1].get('error') if fails else '（无）'}")
        say(f"[phase1:{scenario}] → 设备未执行且失败回包也丢失：后端同样保持 pending")

    blue = backend.add_stroke(BLUE_RECT, BLUE_COLOR, BLUE_OPACITY, stroke_id=BLUE_ID)
    say(f"[phase1:{scenario}] 待定期间追加半透明蓝笔迹 {blue.id}：矩形 {BLUE_RECT[0]}，"
        f"rgba=({BLUE_COLOR[0]},{BLUE_COLOR[1]},{BLUE_COLOR[2]},{BLUE_OPACITY})，仅在左块")

    left_pending = backend.block_view(0, 0)
    tags = {l["stroke_id"]: l["pending_relation"] for l in left_pending["layers"] if l["kind"] == "stroke"}
    say(f"[phase1:{scenario}] 左块查询（待定中）: burn_pending={left_pending['burn_pending']}，"
        f"笔迹顺序标记={tags}")
    assert left_pending["burn_pending"] is True
    assert tags[RED_ID] == "captured_in_pending"
    assert tags[BLUE_ID] == "appended_after_pending", tags
    assert left_pending["confirmed_base"]["burn_id"] is None, "回执前上次已确认图像仍为空底"

    backend.write_block_png(artifacts / "02_pending_left_live.png", 0, 0, which="live")
    backend.write_block_png(artifacts / "02_pending_left_confirmed_base.png", 0, 0, which="confirmed")
    backend.write_block_png(artifacts / "02_pending_candidate_red.png", 0, 0, which="pending_candidate")
    right_pending = backend.block_view(1, 0)
    backend.write_block_png(artifacts / "02_right_unaffected_red.png", 1, 0)
    say(f"[phase1:{scenario}] 右块查询: burn_pending={right_pending['burn_pending']}（其余块照常），"
        f"红仍在: {any(l.get('stroke_id') == RED_ID and l['visible'] for l in right_pending['layers'])}")

    result = {
        "scenario": scenario,
        "burn_id": bid,
        "phase": "phase1",
        "attempt_outcome": attempt.outcome,
        "backend_status_after_phase1": backend.burns[bid].status,
        "station_record_present_after_loss": record_after_loss is not None,
        "station_record": record_after_loss.to_dict() if record_after_loss else None,
        "station_attempts_tail": station.attempts_tail(),
        "left_tags": tags,
        "left_pending_view": {
            "burn_pending": left_pending["burn_pending"],
            "confirmed_burn_id": left_pending["confirmed_base"]["burn_id"],
            "pending_burn_id": left_pending["pending"]["burn_id"] if left_pending["pending"] else None,
            "included": left_pending["pending"]["included_stroke_ids"] if left_pending["pending"] else [],
        },
        "right_burn_pending": right_pending["burn_pending"],
        "z_order": backend.doc.z_order_ids(),
        "artifacts": sorted(p.name for p in artifacts.glob("*.png")),
        "console": log,
    }
    _write_json(root / "phase1_result.json", result)
    say(f"[phase1:{scenario}] 状态已落盘 {root / 'backend' / 'state.json'}；进程退出（模拟重启前停机）")
    return result


# --------------------------------------------------------------------------- #
# Recover：全新进程加载两份磁盘，对账并演示最终语义
# --------------------------------------------------------------------------- #

def recover_scenario(root: str | Path, scenario: str) -> dict[str, Any]:
    root = Path(root)
    faults = _read_json(root / "faults.json")
    bid = faults["burn_id"]
    device_fails = faults["station_device"] == "fail_before_record"
    artifacts = root / "artifacts"
    artifacts.mkdir(parents=True, exist_ok=True)

    # —— 全新进程视角：后端状态从自己的目录加载 ——
    backend = PaintBackend.load(root / "backend")
    # —— 烧录台从自己的独立磁盘重建台账，设备脚本与 phase1 相同 ——
    station = BurnStation.load(
        root / "station",
        device=SimulatedBurnDevice(fail_burns={bid} if device_fails else set()),
    )
    backend.attach_station(station)

    log: list[str] = []

    def say(msg: str) -> None:
        print(msg, flush=True)
        log.append(msg)

    say(f"[recover:{scenario}] 新进程启动：加载后端状态与烧录台独立磁盘")
    pending_loaded = [b.burn_id for b in backend.list_burns() if b.status == "pending"]
    say(f"[recover:{scenario}] 磁盘上恢复出的待定烧录: {pending_loaded}；"
        f"烧录台记录数={len(station.list_records())}")

    before = backend.block_view(0, 0)
    say(f"[recover:{scenario}] 重启后、对账前查询左块：burn_pending={before['burn_pending']}，"
        f"显示上次已确认图像的底烧录={before['confirmed_base']['burn_id']}（待定标记仍在）")
    backend.write_block_png(artifacts / "03_restart_query_confirmed_base.png", 0, 0, which="confirmed")

    items = backend.recover_pending(link=station)
    item = next(i for i in items if i.burn_id == bid)
    say(f"[recover:{scenario}] 对账结果: outcome={item.outcome}")
    if item.receipt:
        say(f"[recover:{scenario}] 补出不可撤销回执: record_id={item.receipt['record_id']} "
            f"receipt={item.receipt['burn_id']} digest={item.receipt['image_digest'][:16]}…")
    if item.error:
        say(f"[recover:{scenario}] 终态错误: {item.error}")

    checks: dict[str, bool] = {}

    if scenario == "success":
        assert item.outcome == "confirmed_from_station", item
        view = backend.block_view(0, 0)
        checks["left_not_pending"] = view["burn_pending"] is False
        checks["left_base_is_burn"] = view["confirmed_base"]["burn_id"] == bid
        frozen = {f["stroke_id"]: f["burn_id"] for f in view["frozen_strokes"]}
        checks["red_frozen_only_on_left"] = frozen.get(RED_ID) == bid
        live_ids = [l["stroke_id"] for l in view["layers"] if l["kind"] == "stroke"]
        checks["left_live_only_blue"] = live_ids == [BLUE_ID], live_ids
        say(f"[recover:success] 左块：红已随烧录冻结进底图（frozen={frozen}），活层只剩蓝 {live_ids}")

        backend.write_block_png(artifacts / "04_success_left_base_red.png", 0, 0, which="confirmed")
        backend.write_block_png(artifacts / "04_success_left_live_redbase_blue.png", 0, 0, which="live")

        right = backend.block_view(1, 0)
        right_ids = [l["stroke_id"] for l in right["layers"] if l["kind"] == "stroke"]
        checks["right_still_has_red_live"] = RED_ID in right_ids and right["confirmed_base"]["burn_id"] is None
        backend.write_block_png(artifacts / "05_success_right_red.png", 1, 0)
        say(f"[recover:success] 右块（未烧）活层={right_ids}，红不受左块烧录影响")

        # 右块隐藏红：跨块笔迹在未烧块上仍可隐藏。
        backend.hide_stroke(RED_ID)
        right_hidden = backend.block_view(1, 0)
        red_layer = next(l for l in right_hidden["layers"] if l["kind"] == "stroke" and l["stroke_id"] == RED_ID)
        checks["right_red_hide_works"] = red_layer["visible"] is False
        backend.write_block_png(artifacts / "06_success_right_red_hidden.png", 1, 0)
        hidden_px = backend.block_image(1, 0).export_rgba8(matte=(255, 255, 255))[3][2]
        checks["right_hidden_pixel_is_white_matte"] = hidden_px == (255, 255, 255, 255), hidden_px
        say(f"[recover:success] 在右块隐藏红后，右块原红像素 (10,3) 导出为白底色 {hidden_px}")

        # 左块蓝仍在（红已在底图，隐藏全局红不影响左块显示）。
        left_after_hide = backend.block_view(0, 0)
        blue_layer = next(l for l in left_after_hide["layers"] if l["kind"] == "stroke" and l["stroke_id"] == BLUE_ID)
        checks["left_blue_still_live_after_hiding_red"] = blue_layer["visible"] is True
        blue_px = backend.block_image(0, 0).export_rgba8(matte=(255, 255, 255))[4][1]
        checks["left_blue_pixel_blueish"] = blue_px[2] > blue_px[0] + 30, blue_px
        say(f"[recover:success] 左块蓝像素 (1,4) 白哑光导出 {blue_px}（蓝仍叠在烧录红底之上）")

        backend.write_canvas_png(artifacts / "07_success_canvas_final.png")
        final_status = "confirmed"
    else:
        assert item.outcome == "failed_terminal", item
        burn = backend.burns[bid]
        checks["burn_marked_failed"] = burn.status == "failed" and bool(burn.error)
        view = backend.block_view(0, 0)
        checks["left_not_pending"] = view["burn_pending"] is False
        checks["left_no_base_installed"] = view["confirmed_base"]["burn_id"] is None
        checks["no_stroke_frozen"] = view["frozen_strokes"] == []
        order = backend.doc.z_order_ids()
        checks["order_red_then_blue_preserved"] = order == [RED_ID, BLUE_ID], order
        live_ids = [l["stroke_id"] for l in view["layers"] if l["kind"] == "stroke"]
        checks["left_live_red_and_blue"] = live_ids == [RED_ID, BLUE_ID], live_ids
        say(f"[recover:failure] 烧录终态失败：未安装底图、未冻结任何笔迹；文档顺序仍为 {order}"
            "（红为原笔迹，蓝按后来顺序接上）")

        backend.write_block_png(artifacts / "04_failure_left_red_blue.png", 0, 0, which="live")

        # 失败后原笔迹仍可隐藏：隐藏红，左块只剩蓝。
        backend.hide_stroke(RED_ID)
        hidden_view = backend.block_view(0, 0)
        red_layer = next(l for l in hidden_view["layers"] if l["kind"] == "stroke" and l["stroke_id"] == RED_ID)
        checks["failure_left_hide_red_works"] = red_layer["visible"] is False
        blue_only_px = backend.block_image(0, 0).export_rgba8(matte=(255, 255, 255))[3][3]
        checks["failure_hide_red_leaves_blue"] = blue_only_px[2] > blue_only_px[0] + 40, blue_only_px
        backend.write_block_png(artifacts / "05_failure_left_hide_red_only_blue.png", 0, 0)
        say(f"[recover:failure] 左块隐藏红后，原红蓝重叠像素 (3,3) 变为蓝调 {blue_only_px}")
        backend.show_stroke(RED_ID)

        # 仍可重排：把红移到最顶，验证 z 序编辑在失败后完全可用。
        backend.move_stroke(RED_ID, len(backend.doc.strokes) - 1)
        order2 = backend.doc.z_order_ids()
        checks["failure_reorder_red_on_top"] = order2 == [BLUE_ID, RED_ID], order2
        backend.write_block_png(artifacts / "06_failure_left_reordered_red_top.png", 0, 0)
        say(f"[recover:failure] 重排后 z 序 {order2}（红移到蓝之上），导出图已更新")

        right = backend.block_view(1, 0)
        checks["failure_right_red_unaffected"] = any(
            l.get("stroke_id") == RED_ID and l["visible"] for l in right["layers"]
        )
        backend.write_block_png(artifacts / "07_failure_right_red.png", 1, 0)
        backend.write_canvas_png(artifacts / "08_failure_canvas_final.png")
        final_status = "failed"

    for name, ok in checks.items():
        say(f"[recover:{scenario}] 断言 {name}: {'PASS' if ok else 'FAIL'}")
    if not all(checks.values()):
        raise AssertionError(f"场景 {scenario} 存在失败断言: {[k for k,v in checks.items() if not v]}")

    result = {
        "scenario": scenario,
        "burn_id": bid,
        "phase": "recover",
        "recovery_outcome": item.outcome,
        "receipt": item.receipt,
        "error": item.error,
        "checks": checks,
        "final_burn_status": final_status,
        "z_order": backend.doc.z_order_ids(),
        "artifacts": sorted(p.name for p in artifacts.glob("*.png")),
        "console": log,
    }
    _write_json(root / "recover_result.json", result)
    return result


# --------------------------------------------------------------------------- #
# 编排：两个场景各自跑“phase 子进程 + recover 子进程”，形成真实重启
# --------------------------------------------------------------------------- #

def _run_subprocess(args: list[str], log_path: Path) -> tuple[int, str]:
    proc = subprocess.run(
        [sys.executable, "-m", "paintlab.demo", *args],
        cwd=str(PROJECT_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    log_path.write_text(proc.stdout + ("\n[stderr]\n" + proc.stderr if proc.stderr else ""), encoding="utf-8")
    if proc.stdout:
        print(proc.stdout, end="")
    if proc.returncode != 0:
        print(proc.stderr, file=sys.stderr, end="")
    return proc.returncode, proc.stdout + proc.stderr


def run_all(root: str | Path = DEFAULT_ROOT, *, keep: bool = False) -> dict[str, Any]:
    root = Path(root)
    if root.exists() and not keep:
        shutil.rmtree(root)
    root.mkdir(parents=True, exist_ok=True)
    report: dict[str, Any] = {"root": str(root), "scenarios": {}}

    for scenario in SCENARIOS:
        sd = scenario_dir(root, scenario)
        sd.mkdir(parents=True, exist_ok=True)
        print(f"\n{'='*72}\n=== 场景 {scenario}：phase1（丢包后进程退出） ===\n{'='*72}", flush=True)
        rc1, _ = _run_subprocess(["phase", "--root", str(sd), "--scenario", scenario], root / f"{scenario}_phase1.log")
        if rc1 != 0:
            raise SystemExit(f"phase1 子进程失败 ({scenario})，见 {root}/{scenario}_phase1.log")

        print(f"\n{'='*72}\n=== 场景 {scenario}：recover（全新进程重启对账） ===\n{'='*72}", flush=True)
        rc2, _ = _run_subprocess(["recover", "--root", str(sd), "--scenario", scenario], root / f"{scenario}_recover.log")
        if rc2 != 0:
            raise SystemExit(f"recover 子进程失败 ({scenario})，见 {root}/{scenario}_recover.log")

        phase1 = _read_json(sd / "phase1_result.json")
        recover = _read_json(sd / "recover_result.json")
        report["scenarios"][scenario] = {"phase1": phase1, "recover": recover}

    report_path = write_markdown_report(root, report)
    report["report_path"] = str(report_path)
    print(f"\n演示报告已写入: {report_path}")
    return report


def write_markdown_report(root: Path, report: dict[str, Any]) -> Path:
    lines: list[str] = []
    lines.append("# 数字画室后端 · 烧录台丢包与重启恢复演示报告\n")
    lines.append(f"- 运行根目录：`{root}`")
    lines.append("- 合成：预乘有理数 source-over（`fractions.Fraction` 精确计算），导出 PNG 时四舍五入到 RGBA8")
    lines.append("- 烧录台磁盘：每个场景独立 `station/`（`ledger.jsonl` + `records/<burn_id>.json` + `attempts.log`）")
    lines.append("- 后端状态：每个场景独立 `backend/state.json`，每次变更原子落盘")
    lines.append("- 重启方式：phase1 与 recover 分别由**全新 Python 子进程**执行，仅共享两块磁盘\n")

    titles = {
        "success": "情形一：烧录成功但回执回包丢失（已烧完）",
        "failure": "情形二：烧录未执行且失败回包丢失（设备故障）",
    }
    narrative = {
        "success": (
            "红笔横跨左右两块；仅烧左块。烧录台先把候选图像与真实记录写入自己的磁盘，"
            "成功回执被链路丢弃，后端保持 `pending`。待定期间蓝笔录入并被标记为 "
            "`appended_after_pending`。重启后对账读到台里记录 → 补出不可撤销回执："
            "左块红被冻结进物理底图，蓝叠在其上；红在右块仍是活笔迹，可继续隐藏。"
        ),
        "failure": (
            "同样的红跨块、只烧左、中途加蓝、同样丢第一次回包；但模拟设备在写记录前故障，"
            "台里没有该 burn 的真实记录。重启对账用同一 burn_id 幂等重试，设备仍故障 → "
            "烧录终态失败：不装底图、不冻结笔迹，红/蓝按原顺序（红先蓝后）保留，"
            "红仍可隐藏，也仍可重排。"
        ),
    }

    for scenario in SCENARIOS:
        data = report["scenarios"][scenario]
        p1, rc = data["phase1"], data["recover"]
        sd = scenario_dir(root, scenario)
        lines.append(f"\n## {titles[scenario]}\n")
        lines.append(narrative[scenario] + "\n")
        lines.append("### 时间线\n")
        for msg in p1["console"]:
            lines.append(f"> {msg}")
        for msg in rc["console"]:
            lines.append(f"> {msg}")
        lines.append("\n### 关键事实\n")
        lines.append(f"- burn_id：`{p1['burn_id']}`")
        lines.append(f"- phase1 调用结果：`{p1['attempt_outcome']}`；后端状态：`{p1['backend_status_after_phase1']}`")
        lines.append(f"- 丢包后烧录台是否已有真实记录：**{p1['station_record_present_after_loss']}**")
        if p1.get("station_record"):
            rec = p1["station_record"]
            lines.append(f"  - 记录号 `{rec['record_id']}`，台账序号 {rec['station_seq']}，摘要 `{rec['image_digest'][:24]}…`")
        lines.append(f"- 待定中左块笔迹标记：`{p1['left_tags']}`")
        lines.append(f"- 重启对账结果：**`{rc['recovery_outcome']}`**；最终烧录状态：`{rc['final_burn_status']}`")
        if rc.get("receipt"):
            lines.append(f"- 回执：`{rc['receipt']['record_id']}` / digest `{rc['receipt']['image_digest'][:24]}…`")
        if rc.get("error"):
            lines.append(f"- 失败原因：{rc['error']}")
        lines.append(f"- 最终 z 序：`{rc['z_order']}`")
        lines.append("\n### 断言\n")
        for name, ok in rc["checks"].items():
            lines.append(f"- [{'x' if ok else ' '}] `{name}`")
        lines.append("\n### 产物图像（白哑光导出，整数四舍五入）\n")
        for png in rc["artifacts"]:
            if png.endswith(".png"):
                lines.append(f"![{png}]({sd.name}/artifacts/{png})")
        lines.append("")

    report_path = root / "DEMO_REPORT.md"
    report_path.write_text("\n".join(lines), encoding="utf-8")
    return report_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m paintlab.demo", description="烧录台丢包/重启双情形演示")
    sub = parser.add_subparsers(dest="command")

    p_run = sub.add_parser("run", help="编排完整双场景（子进程重启）")
    p_run.add_argument("--root", default=str(DEFAULT_ROOT))
    p_run.add_argument("--keep", action="store_true", help="不清理已有 root")

    p_phase = sub.add_parser("phase", help="执行某场景的 phase1")
    p_phase.add_argument("--root", required=True)
    p_phase.add_argument("--scenario", choices=SCENARIOS, required=True)

    p_rec = sub.add_parser("recover", help="全新进程执行重启对账")
    p_rec.add_argument("--root", required=True)
    p_rec.add_argument("--scenario", choices=SCENARIOS, required=True)

    args = parser.parse_args(argv)
    if args.command == "phase":
        phase_scenario(args.root, args.scenario)
        return 0
    if args.command == "recover":
        recover_scenario(args.root, args.scenario)
        return 0
    # 默认：run
    root = args.root if args.command == "run" else str(DEFAULT_ROOT)
    keep = getattr(args, "keep", False)
    run_all(root, keep=keep)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
