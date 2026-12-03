"""区域校样端到端 HTTP 演示（可复跑，真实服务子进程 + 逐像素断言）。

让公共画室的校对员通过纯 HTTP 核对题目要求的两件事：

1. **一笔在两个块上的效果可以分开调整**：16×8 画布、块边长 8；红笔
   ``red`` 横跨左 ``(0,0)`` / 右 ``(1,0)`` 两块，另有只在左块的蓝笔
   ``blue``、只在右块的绿笔 ``green``。创建一份同时选中两块的校样
   ``PR-0001`` 后：
   - 左块把红不透明度 128 → 64，并把红从蓝之下移到蓝之上；
   - 右块把红隐藏。
   校样预览 PNG 用独立有理数计算逐像素比对；合入前原画导出不变；
   合入后左 / 右块导出分别等于各自校样预览（同一笔在两块状态不同）；
   再创建只选左块的 ``PR-0002``（隐藏蓝），杀掉服务换全新子进程重启，
   未合入校样的调整仍在、已合入状态保留，重启后合入 ``PR-0002`` 成功。
2. **有冲突时整份校样都没有写入**：另起一个干净场景（同为 16×8、两块；
   左块 r/b/y 三笔、右块 r/g）。校样制造顺序环（左序 ``[b,r,y]``）
   与红不透明度双边冲突（校样 90 vs 原画全局 200），同时原画全局移动
   ``b`` 到 ``y`` 之后。合入返回 409，``conflicts`` 逐块给出块键与原因
   （不透明度冲突 + 顺序循环 ``r → y → b``）；失败前后 ``GET /api/canvas``
   与块 PNG 字节完全一致，校样仍为 open；把校样改成与原画一致后合入成功。

用法：

    python -m paintlab.proof_demo run --root demo_proofs_run
    ./run_proof_demo.sh [root]
"""

from __future__ import annotations

import argparse
import json
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable

from .image import decode_png
from .rational import PremulColor

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_ROOT = PROJECT_ROOT / "demo_proofs_run"

CANVAS = {"width": 16, "height": 8, "block_size": 8}

RED = (214, 39, 40)
BLUE = (37, 99, 235)
GREEN = (40, 160, 60)
YELLOW = (245, 180, 20)

RED_RECT = [[2, 2, 14, 6]]
BLUE_RECT = [[1, 3, 7, 5]]
GREEN_RECT = [[9, 2, 15, 6]]
YELLOW_RECT = [[1, 1, 7, 7]]


def c(color: tuple[int, int, int], opacity: int) -> PremulColor:
    return PremulColor.from_integer_rgba(*color, opacity)


def straight(color: PremulColor) -> tuple[int, int, int, int]:
    return color.to_straight_rgba8()


# --------------------------------------------------------------------------- #
# HTTP / 进程工具（与 print_demo 同款）
# --------------------------------------------------------------------------- #


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class HttpClient:
    def __init__(self, base: str):
        self.base = base

    def call(self, method: str, path: str, body: Any = None) -> tuple[int, str, bytes]:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Content-Type": "application/json"} if data is not None else {}
        req = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return resp.status, resp.headers.get("Content-Type") or "", resp.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.headers.get("Content-Type") or "", exc.read()

    def json(self, method: str, path: str, body: Any = None, expect: int = 200) -> Any:
        status, _, raw = self.call(method, path, body)
        if status != expect:
            raise AssertionError(f"{method} {path} → {status}（期望 {expect}）: {raw[:500]!r}")
        return json.loads(raw)

    def png(self, path: str) -> bytes:
        status, ctype, raw = self.call("GET", path)
        if status != 200 or not raw.startswith(b"\x89PNG"):
            raise AssertionError(f"GET {path} → {status} {ctype}，不是 PNG: {raw[:200]!r}")
        return raw

    def png_pixel(self, path: str, x: int, y: int) -> tuple[int, int, int, int]:
        w, h, raw = decode_png(self.png(path))
        i = (y * w + x) * 4
        return tuple(raw[i : i + 4])  # type: ignore[return-value]


class Server:
    """真实的服务子进程（可杀掉重启，验证持久化）。"""

    def __init__(self, root: Path, name: str):
        self.root = root
        self.name = name
        self.port = _free_port()
        self.base = f"http://127.0.0.1:{self.port}"
        self.proc: subprocess.Popen | None = None
        self.log_path = root / f"{name}.log"

    def start(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        log = open(self.log_path, "ab")
        self.proc = subprocess.Popen(
            [
                sys.executable, "-m", "paintlab", "serve",
                "--state-dir", str(self.root / "backend"),
                "--station-dir", str(self.root / "station"),
                "--host", "127.0.0.1",
                "--port", str(self.port),
            ],
            cwd=str(PROJECT_ROOT),
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        deadline = time.time() + 20
        while time.time() < deadline:
            if self.proc.poll() is not None:
                tail = self.log_path.read_text(encoding="utf-8", errors="replace")[-2000:]
                raise SystemExit(f"服务子进程 {self.name} 启动失败（rc={self.proc.returncode}）:\n{tail}")
            try:
                with urllib.request.urlopen(self.base + "/api/health", timeout=2) as resp:
                    if resp.status == 200:
                        return
            except OSError:
                time.sleep(0.1)
        raise SystemExit(f"服务子进程 {self.name} 健康检查超时")

    def stop(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)


# --------------------------------------------------------------------------- #
# 演示主体
# --------------------------------------------------------------------------- #


def run(root: str | Path = DEFAULT_ROOT, *, keep: bool = False) -> dict[str, Any]:
    root = Path(root)
    if root.exists() and not keep:
        shutil.rmtree(root)
    root.mkdir(parents=True, exist_ok=True)

    checks: dict[str, bool] = {}
    details: dict[str, str] = {}
    log_lines: list[str] = []
    artifacts: list[str] = []
    timeline: list[tuple[str, str, str]] = []  # 场景 / 操作 / 结果

    def say(msg: str) -> None:
        print(msg, flush=True)
        log_lines.append(msg)

    def check(name: str, ok: bool, detail: str = "") -> None:
        checks[name] = bool(ok)
        details[name] = detail
        say(f"  断言 {name}: {'PASS' if ok else 'FAIL'}" + (f" — {detail}" if detail else ""))
        if not ok:
            raise AssertionError(f"{name}: {detail}")

    def save_png(art_dir: Path, name: str, data: bytes) -> None:
        art_dir.mkdir(parents=True, exist_ok=True)
        (art_dir / name).write_bytes(data)
        artifacts.append(str((art_dir / name).relative_to(root)))

    # ================================================================== #
    # 场景一：一笔跨两块，效果分开调整 → 合入 → 重启 → 继续合入
    # ================================================================== #
    sep_root = root / "separate"
    sep_art = sep_root / "artifacts"
    server = Server(sep_root, "server-phase1")
    server.start()
    api = HttpClient(server.base)
    say(f"[separate] 服务子进程已启动: {server.base}（{sep_root}）")
    timeline.append(("separate", "启动 paintlab serve 子进程", "HTTP 健康检查通过"))

    try:
        api.json("PUT", "/api/canvas", CANVAS, expect=201)
        api.json("POST", "/api/strokes",
                 {"id": "red", "rects": RED_RECT, "color": RED, "opacity": 128}, expect=201)
        api.json("POST", "/api/strokes",
                 {"id": "blue", "rects": BLUE_RECT, "color": BLUE, "opacity": 160}, expect=201)
        api.json("POST", "/api/strokes",
                 {"id": "green", "rects": GREEN_RECT, "color": GREEN, "opacity": 200}, expect=201)
        timeline.append(("separate", "录入 red（跨两块,α128）/ blue（左,α160）/ green（右,α200）",
                          "全局 z 序 red<blue<green"))

        proof = api.json("POST", "/api/proofs", {"blocks": [[0, 0], [1, 0]]}, expect=201)
        pid1 = proof["proof_id"]
        check("sep_proof_id", pid1 == "PR-0001", pid1)
        check("sep_proof_blocks", [b["key"] for b in proof["blocks"]] == ["0,0", "1,0"],
              str([b["key"] for b in proof["blocks"]]))
        timeline.append(("separate", f"POST /api/proofs blocks=[[0,0],[1,0]] → {pid1}",
                          "快照两块确认底图（空）与各自可编辑笔迹"))

        # 左块分开调：红 α128→64；顺序 [red,blue] → [blue,red]
        api.json("POST", f"/api/proofs/{pid1}/blocks/0/0/strokes/red/opacity", {"opacity": 64})
        api.json("POST", f"/api/proofs/{pid1}/blocks/0/0/order", {"order": ["blue", "red"]})
        # 右块分开调：隐藏红
        api.json("POST", f"/api/proofs/{pid1}/blocks/1/0/strokes/red/visibility", {"visible": False})
        timeline.append(("separate", "左块：red opacity=64 且 order=[blue,red]；右块：red visible=false",
                          "同一 red 在两块的校样状态不同"))

        # ---- 校样预览逐像素（独立有理数期望） ----
        left_preview = api.png(f"/api/proofs/{pid1}/blocks/0/0.png?matte=none")
        right_preview = api.png(f"/api/proofs/{pid1}/blocks/1/0.png?matte=none")
        save_png(sep_art, "01_pr1_left_preview.png", left_preview)
        save_png(sep_art, "02_pr1_right_preview.png", right_preview)

        check("sep_left_preview_red_only_op64",
              api.png_pixel(f"/api/proofs/{pid1}/blocks/0/0.png?matte=none", 2, 2)
              == straight(c(RED, 64)),
              "左块 (2,2) 只有 red(α64)")
        want_left_overlap = c(RED, 64).over(c(BLUE, 160))  # 校样顺序 blue 底、red 顶
        check("sep_left_preview_swapped_order",
              api.png_pixel(f"/api/proofs/{pid1}/blocks/0/0.png?matte=none", 3, 3)
              == straight(want_left_overlap),
              "左块 (3,3) = red(α64) over blue(α160)（顺序已交换）")
        check("sep_left_preview_blue_untouched",
              api.png_pixel(f"/api/proofs/{pid1}/blocks/0/0.png?matte=none", 1, 3)
              == straight(c(BLUE, 160)),
              "左块 (1,3) 仅 blue，α160 不变")
        check("sep_right_preview_red_hidden_transparent",
              api.png_pixel(f"/api/proofs/{pid1}/blocks/1/0.png?matte=none", 0, 3)
              == (0, 0, 0, 0),
              "右块局部 (0,3) 的 red 在校样中隐藏 → 透明")
        check("sep_right_preview_green_only",
              api.png_pixel(f"/api/proofs/{pid1}/blocks/1/0.png?matte=none", 2, 3)
              == straight(c(GREEN, 200)),
              "右块 (2,3) 只剩 green(α200)")

        # ---- 合入前原画不变 ----
        lv = api.json("GET", "/api/blocks/0/0")
        rv = api.json("GET", "/api/blocks/1/0")
        lr = next(l for l in lv["layers"] if l.get("stroke_id") == "red")
        rr = next(l for l in rv["layers"] if l.get("stroke_id") == "red")
        check("sep_original_left_unchanged",
              lv["block_order"] == ["red", "blue"] and lr["opacity"] == 128 and lr["visible"] is True,
              f"左块原状态 order={lv['block_order']} red op={lr['opacity']} vis={lr['visible']}")
        check("sep_original_right_unchanged",
              rv["block_order"] == ["red", "green"] and rr["opacity"] == 128 and rr["visible"] is True,
              f"右块原状态 order={rv['block_order']} red vis={rr['visible']}")
        live_left_before = api.png("/api/export/blocks/0/0.png?matte=none")
        check("sep_proof_preview_differs_from_live", left_preview != live_left_before,
              "校样预览与原画导出字节不同（提交前不影响原画）")
        timeline.append(("separate", "核对合入前 GET /api/blocks 与导出", "原画两块均保持原状态"))

        # ---- 合入 PR-0001 ----
        merged = api.json("POST", f"/api/proofs/{pid1}/merge", {})
        check("sep_merge_ok", merged["ok"] and merged["proof"]["status"] == "merged",
              f"applied blocks={list(merged['applied'])}")
        timeline.append(("separate", f"POST /api/proofs/{pid1}/merge", "200 成功，两块块级状态写入原画"))

        lv2 = api.json("GET", "/api/blocks/0/0")
        rv2 = api.json("GET", "/api/blocks/1/0")
        lr2 = next(l for l in lv2["layers"] if l.get("stroke_id") == "red")
        rr2 = next(l for l in rv2["layers"] if l.get("stroke_id") == "red")
        check("sep_merged_left_state",
              lv2["block_order"] == ["blue", "red"] and lr2["opacity"] == 64 and lr2["visible"] is True,
              f"左块 order={lv2['block_order']} red op={lr2['opacity']}")
        check("sep_merged_right_state",
              rv2["block_order"] == ["red", "green"] and rr2["visible"] is False,
              f"右块 red visible={rr2['visible']}")
        # 同一 red 在两块的实际状态不同 —— 题目第一件事的直接证据
        check("sep_same_stroke_two_blocks_differ",
              lr2["opacity"] == 64 and rr2["visible"] is False and lr2["order"] != rr2["order"],
              f"左 red(order={lr2['order']},op=64,vis=True) vs 右 red(order={rr2['order']},op=128,vis=False)")

        live_left_after = api.png("/api/export/blocks/0/0.png?matte=none")
        live_right_after = api.png("/api/export/blocks/1/0.png?matte=none")
        save_png(sep_art, "03_merged_left_live.png", live_left_after)
        save_png(sep_art, "04_merged_right_live.png", live_right_after)
        check("sep_merged_left_export_matches_preview", live_left_after == left_preview,
              "合入后左块导出与校样预览字节一致")
        check("sep_merged_right_export_matches_preview", live_right_after == right_preview,
              "合入后右块导出与校样预览字节一致")

        canvas_png = api.png("/api/export/canvas.png?matte=none")
        save_png(sep_art, "05_merged_canvas.png", canvas_png)
        w, h, raw = decode_png(canvas_png)
        def canvas_px(x: int, y: int) -> tuple[int, int, int, int]:
            i = (y * w + x) * 4
            return tuple(raw[i : i + 4])  # type: ignore[return-value]
        check("sep_canvas_left_pixel", canvas_px(3, 3) == straight(want_left_overlap),
              "整画导出全局 (3,3) = 合并后左块叠色")
        check("sep_canvas_right_pixel", canvas_px(10, 3) == straight(c(GREEN, 200)),
              "整画导出全局 (10,3) = 右块绿（红已按校样隐藏）")
        timeline.append(("separate", "GET /api/export/canvas.png 逐像素核对", "整画按各块实际状态合成"))

        # ---- 第二份校样（只选左块），留未合入调整，然后重启 ----
        pid2 = api.json("POST", "/api/proofs", {"blocks": [[0, 0]]}, expect=201)["proof_id"]
        api.json("POST", f"/api/proofs/{pid2}/blocks/0/0/strokes/blue/visibility", {"visible": False})
        pr2_preview = api.png(f"/api/proofs/{pid2}/blocks/0/0.png?matte=none")
        save_png(sep_art, "06_pr2_left_preview_hide_blue.png", pr2_preview)
        check("sep_pr2_hides_blue_preview",
              api.png_pixel(f"/api/proofs/{pid2}/blocks/0/0.png?matte=none", 1, 3) == (0, 0, 0, 0),
              "PR-0002 左块预览中仅蓝覆盖的 (1,3) 变透明")
        right_before_restart = api.json("GET", "/api/blocks/1/0")
        timeline.append(("separate", f"创建只选左块的 {pid2} 并隐藏 blue（不合入），随后杀掉服务",
                          "验证重启后继续处理未合入校样"))
    finally:
        server.stop()

    # ---- 全新服务子进程重启（同一状态 / 烧录台磁盘） ----
    server2 = Server(sep_root, "server-phase2")
    server2.start()
    api = HttpClient(server2.base)
    say(f"[separate] 重启服务子进程已启动: {server2.base}")
    timeline.append(("separate", "全新子进程 python -m paintlab serve（同一 state/station 目录）",
                      "启动自动对账；校样与块状态从 state.json 重建"))
    try:
        proofs = api.json("GET", "/api/proofs")["proofs"]
        statuses = {p["proof_id"]: p["status"] for p in proofs}
        check("sep_restart_proof_statuses",
              statuses.get(pid1) == "merged" and statuses.get(pid2) == "open",
              str(statuses))
        p2_detail = api.json("GET", f"/api/proofs/{pid2}")
        p2_blue = next(l for b in p2_detail["blocks"] for l in b["layers"] if l["stroke_id"] == "blue")
        check("sep_restart_open_proof_edits_kept", p2_blue["visible"] is False,
              "PR-0002 的 blue 隐藏调整随持久化保留")
        # PR-0001 合入结果仍在
        lv_after = api.json("GET", "/api/blocks/0/0")
        check("sep_restart_merged_state_kept",
              lv_after["block_order"] == ["blue", "red"]
              and next(l for l in lv_after["layers"] if l.get("stroke_id") == "red")["opacity"] == 64,
              f"左块 order={lv_after['block_order']}")
        check("sep_restart_pr1_pixels_kept",
              api.png_pixel("/api/export/blocks/0/0.png?matte=none", 3, 3)
              == straight(want_left_overlap),
              "重启后左块像素与合入时一致")
        # 重启后合入 PR-0002
        merged2 = api.json("POST", f"/api/proofs/{pid2}/merge", {})
        check("sep_restart_merge_pr2_ok", merged2["ok"], "重启后未合入校样可继续合入")
        lv_final = api.json("GET", "/api/blocks/0/0")
        blue_layer = next(l for l in lv_final["layers"] if l.get("stroke_id") == "blue")
        check("sep_pr2_merged_blue_hidden_left_only", blue_layer["visible"] is False,
              "左块 blue 已隐藏")
        rv_after = api.json("GET", "/api/blocks/1/0")
        check("sep_pr2_did_not_touch_unselected_right",
              rv_after == right_before_restart,
              "PR-0002 只选左块：右块查询视图与合入前完全一致")
        final_left_png = api.png("/api/export/blocks/0/0.png?matte=white")
        save_png(sep_art, "07_separate_final_left_white.png", final_left_png)
        timeline.append(("separate", f"重启后 POST /api/proofs/{pid2}/merge", "成功；未选择的右块不变"))
    finally:
        server2.stop()

    # ================================================================== #
    # 场景二：冲突 → 409 逐块原因 + 整份不写入 → 改齐后合入成功
    # ================================================================== #
    conf_root = root / "conflict"
    conf_art = conf_root / "artifacts"
    server = Server(conf_root, "server-phase1")
    server.start()
    api = HttpClient(server.base)
    say(f"[conflict] 服务子进程已启动: {server.base}（{conf_root}）")
    timeline.append(("conflict", "启动第二个真实服务场景（独立状态目录）", "HTTP 健康检查通过"))
    try:
        api.json("PUT", "/api/canvas", CANVAS, expect=201)
        api.json("POST", "/api/strokes", {"id": "r", "rects": RED_RECT, "color": RED, "opacity": 128}, expect=201)
        api.json("POST", "/api/strokes", {"id": "b", "rects": BLUE_RECT, "color": BLUE, "opacity": 160}, expect=201)
        api.json("POST", "/api/strokes", {"id": "g", "rects": GREEN_RECT, "color": GREEN, "opacity": 200}, expect=201)
        api.json("POST", "/api/strokes", {"id": "y", "rects": YELLOW_RECT, "color": YELLOW, "opacity": 255}, expect=201)
        timeline.append(("conflict", "录入 r(跨两块) / b,y(左) / g(右)；左序 [r,b,y]，右序 [r,g]",
                          "为顺序循环冲突准备三笔左块"))

        pid = api.json("POST", "/api/proofs", {"blocks": [[0, 0], [1, 0]]}, expect=201)["proof_id"]
        # 校样分支：左序 [b,r,y]（翻转 r/b 关系）；r 不透明度 90
        api.json("POST", f"/api/proofs/{pid}/blocks/0/0/order", {"order": ["b", "r", "y"]})
        api.json("POST", f"/api/proofs/{pid}/blocks/0/0/strokes/r/opacity", {"opacity": 90})
        # 原画分支（校样创建之后）：全局 r 不透明度 → 200；全局把 b 移到 y 之后
        api.json("POST", "/api/strokes/r/opacity", {"opacity": 200})
        api.json("POST", "/api/strokes/b/move", {"after_id": "y"})
        timeline.append(("conflict", "校样：左 order=[b,r,y]、r op=90；原画：r op=200、b 移到 y 后",
                          "两边对 r 不透明度改成不同值，且顺序关系合成成环"))

        canvas_before = api.json("GET", "/api/canvas")
        left_png_before = api.png("/api/export/blocks/0/0.png?matte=none")
        right_png_before = api.png("/api/export/blocks/1/0.png?matte=none")
        save_png(conf_art, "10_conflict_left_before_merge.png", left_png_before)
        save_png(conf_art, "11_conflict_right_before_merge.png", right_png_before)

        status, _, raw = api.call("POST", f"/api/proofs/{pid}/merge", {})
        check("conflict_http_409", status == 409, f"实际状态码 {status}")
        body = json.loads(raw)
        conflicts = body.get("conflicts", [])
        check("conflict_one_block_reported", len(conflicts) == 1 and conflicts[0]["block_key"] == "0,0",
              json.dumps(conflicts, ensure_ascii=False)[:300])
        reasons = conflicts[0]["reasons"] if conflicts else []
        check("conflict_opacity_reason",
              any("不透明度冲突" in r and "90" in r and "200" in r for r in reasons),
              "、".join(reasons))
        cycle_reason = next((r for r in reasons if "循环" in r), "")
        check("conflict_cycle_reason",
              bool(cycle_reason) and all(sid in cycle_reason for sid in ("r", "y", "b")),
              cycle_reason)
        timeline.append(("conflict", f"POST /api/proofs/{pid}/merge",
                          f"409：块 0,0 报告不透明度冲突 + 顺序循环（{cycle_reason[:60]}…）"))

        # ---- 整份校样都没有写入 ----
        canvas_after = api.json("GET", "/api/canvas")
        check("conflict_canvas_json_unchanged", canvas_after == canvas_before,
              "失败合入前后 GET /api/canvas 完全一致")
        left_png_after = api.png("/api/export/blocks/0/0.png?matte=none")
        right_png_after = api.png("/api/export/blocks/1/0.png?matte=none")
        check("conflict_block_png_unchanged",
              left_png_after == left_png_before and right_png_after == right_png_before,
              "两块导出字节在失败合入前后一致")
        p_view = api.json("GET", f"/api/proofs/{pid}")
        check("conflict_proof_still_open", p_view["status"] == "open", p_view["status"])
        p_left = next(b for b in p_view["blocks"] if b["key"] == "0,0")
        p_r = next(l for l in p_left["layers"] if l["stroke_id"] == "r")
        check("conflict_proof_edits_retained",
              p_left["order"] == ["b", "r", "y"] and p_r["opacity"] == 90,
              f"order={p_left['order']} r.op={p_r['opacity']}")
        rv = api.json("GET", "/api/blocks/1/0")
        check("conflict_clean_other_block_not_written", rv["block_order"] == ["r", "g"],
              f"右块顺序仍为 {rv['block_order']}（整份拒绝，无部分写入）")
        # 原画自己的改动仍在（r=200、左块派生顺序 [r,y,b]）
        cs = canvas_after["block_states"]["0,0"]
        check("conflict_original_edits_preserved",
              cs["opacity"]["r"] == 200 and cs["order"] == ["r", "y", "b"],
              f"原画左块 order={cs['order']} r.op={cs['opacity']['r']}")

        # ---- 校对员改齐校样（采纳原画的顺序与不透明度）后合入成功 ----
        api.json("POST", f"/api/proofs/{pid}/blocks/0/0/order", {"order": ["r", "y", "b"]})
        api.json("POST", f"/api/proofs/{pid}/blocks/0/0/strokes/r/opacity", {"opacity": 200})
        resolved = api.json("POST", f"/api/proofs/{pid}/merge", {})
        check("conflict_resolved_merge_ok",
              resolved["ok"] and resolved["proof"]["status"] == "merged", "改齐后合入成功")
        final_lv = api.json("GET", "/api/blocks/0/0")
        check("conflict_resolved_block_state",
              final_lv["block_order"] == ["r", "y", "b"]
              and next(l for l in final_lv["layers"] if l.get("stroke_id") == "r")["opacity"] == 200,
              f"order={final_lv['block_order']}")
        final_png = api.png("/api/export/blocks/0/0.png?matte=white")
        save_png(conf_art, "12_conflict_resolved_left_white.png", final_png)
        timeline.append(("conflict", "校样顺序改 [r,y,b]、r op=200 后重新 merge", "200 成功"))
    finally:
        server.stop()

    result = {
        "root": str(root),
        "checks": checks,
        "details": details,
        "artifacts": artifacts,
        "timeline": timeline,
        "console": log_lines,
    }
    (root / "proof_demo_result.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8"
    )
    report = write_report(root, result)
    say(f"[proof-demo] 全部 {len(checks)} 项断言通过；报告: {report}")
    result["report_path"] = str(report)
    return result


# --------------------------------------------------------------------------- #
# Markdown 报告
# --------------------------------------------------------------------------- #


def write_report(root: Path, result: dict[str, Any]) -> Path:
    lines: list[str] = []
    lines.append("# 区域校样（Regional Proof）HTTP 操作示例报告\n")
    lines.append("- 服务：真实子进程 `python -m paintlab serve`（场景一含 phase1/phase2 两个进程，验证重启持久）")
    lines.append("- 驱动方式：全程 HTTP（JSON API + PNG 端点）；像素期望由本脚本用 "
                 "`paintlab.rational.PremulColor` 独立计算，与下载 PNG 逐像素比对")
    lines.append("- 运行：`./run_proof_demo.sh` 或 `python3 -m paintlab.proof_demo run --root demo_proofs_run`\n")

    lines.append("## 要核对的两件事\n")
    lines.append("1. **一笔在两个块上的效果可以分开调整**：跨块红笔 `red` 在左块被改成 "
                 "α=64 且移到蓝笔之上，在右块被隐藏；校样预览与合入后导出逐像素验证，"
                 "合入后同一笔在两块的状态确实不同；重启后未合入校样可继续合入。")
    lines.append("2. **有冲突时整份校样都没有写入**：左块同时出现不透明度双边不同值冲突与"
                 "顺序循环，`POST /api/proofs/<id>/merge` 返回 409 并逐块给出原因；"
                 "失败前后画布 JSON 与块 PNG 字节一致，校样保持 open；改齐后才可合入。\n")

    lines.append("## HTTP 操作时间线\n")
    lines.append("| 场景 | 操作 | 结果 |")
    lines.append("| --- | --- | --- |")
    for scene, op, res in result["timeline"]:
        lines.append(f"| {scene} | {op} | {res} |")
    lines.append("")

    lines.append("## 关键 curl 示例（可直接复制到运行中的服务）\n")
    lines.append("```bash")
    lines.append("# 1) 建画布与一笔横跨两块的红笔 + 左蓝 / 右绿")
    lines.append("curl -s -X PUT localhost:8000/api/canvas -H 'Content-Type: application/json' \\")
    lines.append("  -d '{\"width\":16,\"height\":8,\"block_size\":8}'")
    lines.append("curl -s -X POST localhost:8000/api/strokes -H 'Content-Type: application/json' \\")
    lines.append("  -d '{\"id\":\"red\",\"rects\":[[2,2,14,6]],\"color\":[214,39,40],\"opacity\":128}'")
    lines.append("curl -s -X POST localhost:8000/api/strokes -H 'Content-Type: application/json' \\")
    lines.append("  -d '{\"id\":\"blue\",\"rects\":[[1,3,7,5]],\"color\":[37,99,235],\"opacity\":160}'")
    lines.append("curl -s -X POST localhost:8000/api/strokes -H 'Content-Type: application/json' \\")
    lines.append("  -d '{\"id\":\"green\",\"rects\":[[9,2,15,6]],\"color\":[40,160,60],\"opacity\":200}'")
    lines.append("")
    lines.append("# 2) 创建同时选中两块的校样")
    lines.append("PID=$(curl -s -X POST localhost:8000/api/proofs -H 'Content-Type: application/json' \\")
    lines.append("  -d '{\"blocks\":[[0,0],[1,0]]}' | python3 -c 'import sys,json;print(json.load(sys.stdin)[\"proof_id\"])')")
    lines.append("echo $PID")
    lines.append("")
    lines.append("# 3) 只调左块：红半透明降到 64，并把红移到蓝之上")
    lines.append("curl -s -X POST localhost:8000/api/proofs/$PID/blocks/0/0/strokes/red/opacity \\")
    lines.append("  -H 'Content-Type: application/json' -d '{\"opacity\":64}'")
    lines.append("curl -s -X POST localhost:8000/api/proofs/$PID/blocks/0/0/order \\")
    lines.append("  -H 'Content-Type: application/json' -d '{\"order\":[\"blue\",\"red\"]}'")
    lines.append("# 4) 只调右块：隐藏同一笔红")
    lines.append("curl -s -X POST localhost:8000/api/proofs/$PID/blocks/1/0/strokes/red/visibility \\")
    lines.append("  -H 'Content-Type: application/json' -d '{\"visible\":false}'")
    lines.append("")
    lines.append("# 5) 校样预览（叠在创建时底图上，与原画编辑无关）")
    lines.append("curl -o left-proof.png  'localhost:8000/api/proofs/$PID/blocks/0/0.png?matte=none'")
    lines.append("curl -o right-proof.png 'localhost:8000/api/proofs/$PID/blocks/1/0.png?matte=none'")
    lines.append("curl -s localhost:8000/api/blocks/0/0 | python3 -m json.tool   # 合入前原画不变")
    lines.append("")
    lines.append("# 6) 一次合入整份校样（冲突时 409 + conflicts，整份不写入）")
    lines.append("curl -s -X POST localhost:8000/api/proofs/$PID/merge | python3 -m json.tool")
    lines.append("curl -o left-live.png  'localhost:8000/api/export/blocks/0/0.png?matte=none'")
    lines.append("curl -o right-live.png 'localhost:8000/api/export/blocks/1/0.png?matte=none'")
    lines.append("```\n")

    lines.append("## 断言结果\n")
    lines.append("| 断言 | 结果 | 说明 |")
    lines.append("| --- | --- | --- |")
    for name, ok in result["checks"].items():
        lines.append(f"| `{name}` | {'✅' if ok else '❌'} | {result['details'].get(name, '')} |")
    lines.append("\n## 图像产物（`separate/artifacts/` 与 `conflict/artifacts/`）\n")
    for name in result["artifacts"]:
        lines.append(f"- `{name}`")
    lines.append("")
    path = root / "PROOF_DEMO_REPORT.md"
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m paintlab.proof_demo",
                                     description="区域校样 HTTP 演示")
    sub = parser.add_subparsers(dest="command", required=True)
    p_run = sub.add_parser("run", help="跑完整演示（真实服务子进程 + 重启 + 逐像素断言）")
    p_run.add_argument("--root", default=str(DEFAULT_ROOT), help="演示输出根目录")
    p_run.add_argument("--keep", action="store_true", help="不清理已有目录（默认先删除再跑）")
    args = parser.parse_args(argv)
    if args.command == "run":
        run(args.root, keep=args.keep)
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
