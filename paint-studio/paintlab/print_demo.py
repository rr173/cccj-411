"""印样库端到端 HTTP 演示（可复跑）。

用一个**真实的服务子进程**（``python -m paintlab serve``）演示印样库语义，
全程只通过 HTTP 驱动，并用 :func:`paintlab.image.decode_png` 解码下载到的
PNG 逐像素断言（期望值由预乘有理数 source-over 独立计算）：

1. 画布 16×8、块 8：画室自有灰底 ``base``、供稿 ``alice`` 的半透明绿、
   供稿 ``bob`` 的不透明洋红（完全遮住中心）；烧录左块并确认；
2. 凭回执登记印样 ``P-0001``（含三层：画室 + alice + bob），再登记
   拼版 ``P-0002``（重复引用 + 偏移裁剪）、嵌套拼版 ``P-0003``；
3. **同一编号在两个展览得到不同的图**：hall-a 只准 alice、hall-b 准
   alice+bob、hall-c 未设置（空名单）；
4. **撤回遮盖供稿**：hall-b 撤掉 bob → 多层拼版重新露出下方 alice/画室
   颜料；撤回期间新建拼版 ``P-0004``；
5. **恢复许可**：hall-b 恢复 bob → ``P-0003`` / ``P-0004`` 重新显色；
6. **隔离性**：印样登记 / 名单 / 下载不改动画布、烧录状态与烧录台磁盘；
7. **印样不可变**：加笔、隐藏、重排、再次烧录、重置画布都不改变已登记印样；
8. **重启持久**：杀掉服务子进程换全新进程，原编号仍按当前名单出图。

用法：

    python -m paintlab.print_demo run --root demo_prints_run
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
DEFAULT_ROOT = PROJECT_ROOT / "demo_prints_run"

CANVAS = {"width": 16, "height": 8, "block_size": 8}

# 三条笔迹：画室自有底 + 两位供稿者（bob 不透明，完全遮住中心）
BASE_RECT, BASE_COLOR, BASE_OP = [[0, 0, 8, 8]], [200, 200, 200], 255
ALICE_RECT, ALICE_COLOR, ALICE_OP = [[1, 1, 7, 7]], [40, 160, 60], 128
BOB_RECT, BOB_COLOR, BOB_OP = [[2, 2, 6, 6]], [220, 40, 160], 255

BASE_C = PremulColor.from_integer_rgba(*BASE_COLOR, BASE_OP)
ALICE_C = PremulColor.from_integer_rgba(*ALICE_COLOR, ALICE_OP)
BOB_C = PremulColor.from_integer_rgba(*BOB_COLOR, BOB_OP)
TRANSPARENT = PremulColor.transparent()

HALL_A, HALL_B, HALL_C = "hall-a", "hall-b", "hall-c"


# --------------------------------------------------------------------------- #
# 期望像素：与 HTTP 服务无关的独立有理数计算
# --------------------------------------------------------------------------- #

def expect_p0001(x: int, y: int, allowed: frozenset[str]) -> PremulColor:
    c = BASE_C  # 画室自有，任何名单都保留
    if "alice" in allowed and 1 <= x < 7 and 1 <= y < 7:
        c = ALICE_C.over(c)
    if "bob" in allowed and 2 <= x < 6 and 2 <= y < 6:
        c = BOB_C.over(c)
    return c


def expect_p0002(x: int, y: int, allowed: frozenset[str]) -> PremulColor:
    # 12x12：P-0001@(0,0) 然后 P-0001@(6,6)（右下越界裁剪）
    c = TRANSPARENT
    if 0 <= x < 8 and 0 <= y < 8:
        c = expect_p0001(x, y, allowed).over(c)
    if 6 <= x < 12 and 6 <= y < 12:
        c = expect_p0001(x - 6, y - 6, allowed).over(c)
    return c


def expect_p0003(x: int, y: int, allowed: frozenset[str]) -> PremulColor:
    # 16x16：P-0002@(2,2) 然后 P-0001@(10,10)（右下越界裁剪）
    c = TRANSPARENT
    if 2 <= x < 14 and 2 <= y < 14:
        c = expect_p0002(x - 2, y - 2, allowed).over(c)
    if 10 <= x < 16 and 10 <= y < 16:
        c = expect_p0001(x - 10, y - 10, allowed).over(c)
    return c


def expect_p0004(x: int, y: int, allowed: frozenset[str]) -> PremulColor:
    # 8x16：P-0001@(0,0) 然后 P-0001@(0,8)（撤回期间创建）
    c = TRANSPARENT
    if 0 <= y < 8:
        c = expect_p0001(x, y, allowed).over(c)
    if 8 <= y < 16:
        c = expect_p0001(x, y - 8, allowed).over(c)
    return c


# --------------------------------------------------------------------------- #
# HTTP / 进程工具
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
            raise AssertionError(f"{method} {path} → {status}（期望 {expect}）: {raw[:400]!r}")
        return json.loads(raw)

    def png(self, path: str) -> bytes:
        status, ctype, raw = self.call("GET", path)
        if status != 200 or not raw.startswith(b"\x89PNG"):
            raise AssertionError(f"GET {path} → {status} {ctype}，不是 PNG")
        return raw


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
    (root / "artifacts").mkdir(parents=True, exist_ok=True)
    artifacts = root / "artifacts"

    checks: dict[str, bool] = {}
    details: dict[str, str] = {}
    log_lines: list[str] = []

    def say(msg: str) -> None:
        print(msg, flush=True)
        log_lines.append(msg)

    def check(name: str, ok: bool, detail: str = "") -> None:
        checks[name] = bool(ok)
        details[name] = detail
        say(f"  断言 {name}: {'PASS' if ok else 'FAIL'}" + (f" — {detail}" if detail else ""))
        if not ok:
            raise AssertionError(f"{name}: {detail}")

    def save_png(name: str, data: bytes) -> None:
        (artifacts / name).write_bytes(data)

    def check_image(name: str, png: bytes, expect_fn: Callable[[int, int, frozenset], PremulColor],
                    allowed: frozenset[str]) -> None:
        """整图逐像素比对：HTTP 下载的 PNG vs 独立有理数期望。"""
        w, h, raw = decode_png(png)
        bad = []
        for y in range(h):
            for x in range(w):
                i = (y * w + x) * 4
                got = tuple(raw[i : i + 4])
                want = expect_fn(x, y, allowed).to_straight_rgba8()
                if got != want:
                    bad.append(((x, y), got, want))
        check(name, not bad, f"{w}x{h} 全图比对，不符像素 {len(bad)} 个" + (f"，首例 {bad[0]}" if bad else ""))

    server = Server(root, "server-phase1")
    server.start()
    api = HttpClient(server.base)
    say(f"[demo] 服务子进程 1 已启动: {server.base}（state={root}/backend, station={root}/station）")

    # ------------------------------------------------------------------ #
    # 1. 建画布、三条笔迹（base 画室自有 / alice / bob）、烧录左块
    # ------------------------------------------------------------------ #
    say("[1] 初始化画布 16x8/block=8，录入三条笔迹（base 画室自有、alice、bob），烧录左块")
    api.json("PUT", "/api/canvas", CANVAS, expect=201)
    s = api.json("POST", "/api/strokes",
                 {"id": "base", "rects": BASE_RECT, "color": BASE_COLOR, "opacity": BASE_OP}, expect=201)
    check("stroke_base_studio_owned", s["supplier"] is None, "未注明供稿编号 → 画室自有")
    s = api.json("POST", "/api/strokes",
                 {"id": "alice", "rects": ALICE_RECT, "color": ALICE_COLOR, "opacity": ALICE_OP,
                  "supplier": "alice"}, expect=201)
    check("stroke_alice_supplier", s["supplier"] == "alice")
    s = api.json("POST", "/api/strokes",
                 {"id": "bob", "rects": BOB_RECT, "color": BOB_COLOR, "opacity": BOB_OP,
                  "supplier": "bob"}, expect=201)
    check("stroke_bob_supplier", s["supplier"] == "bob")

    burn = api.json("POST", "/api/blocks/0/0/burn", {"burn_id": "burn-1", "fault": "none"})
    check("burn1_confirmed", burn["attempt"]["status"] == "confirmed",
          f"回执 record={burn['attempt']['receipt']['record_id']}")

    # ------------------------------------------------------------------ #
    # 2. 登记印样 + 拼版
    # ------------------------------------------------------------------ #
    say("[2] 凭 burn-1 回执登记印样 P-0001，再登记拼版 P-0002 / 嵌套拼版 P-0003")
    p1 = api.json("POST", "/api/prints", {"burn_id": "burn-1"}, expect=201)
    P1 = p1["print_id"]
    check("print_id_fixed", P1 == "P-0001", P1)
    check("print_layers_full_stack",
          [l["supplier"] for l in p1["layers"]] == [None, "alice", "bob"],
          "印样包含完整图层栈（画室底 + alice + bob）")
    check("print_receipt_recorded", p1["receipt"]["burn_id"] == "burn-1")

    p2 = api.json("POST", "/api/prints/composite",
                  {"width": 12, "height": 12,
                   "items": [{"print": P1, "dx": 0, "dy": 0}, {"print": P1, "dx": 6, "dy": 6}]}, expect=201)
    P2 = p2["print_id"]
    p3 = api.json("POST", "/api/prints/composite",
                  {"width": 16, "height": 16,
                   "items": [{"print": P2, "dx": 2, "dy": 2}, {"print": P1, "dx": 10, "dy": 10}]}, expect=201)
    P3 = p3["print_id"]
    check("composite_ids", (P2, P3) == ("P-0002", "P-0003"), f"{P2},{P3}")
    check("composite_suppliers_involved", p3["suppliers_involved"] == ["alice", "bob"],
          "嵌套拼版汇总涉及供稿者")

    # ------------------------------------------------------------------ #
    # 3. 展览名单：hall-a=[alice]，hall-b=[alice,bob]，hall-c 不设置（空）
    # ------------------------------------------------------------------ #
    say("[3] 设定展览名单：hall-a 准 alice；hall-b 准 alice+bob；hall-c 不设置")
    api.json("PUT", f"/api/exhibitions/{HALL_A}/suppliers", {"suppliers": ["alice"]})
    api.json("PUT", f"/api/exhibitions/{HALL_B}/suppliers", {"suppliers": ["alice", "bob"]})
    view = api.json("GET", f"/api/exhibitions/{HALL_C}/suppliers")
    check("default_list_empty", view["suppliers"] == [], "未设置的展览名单为空")

    # ------------------------------------------------------------------ #
    # 4. 同一编号在两个展览得到不同的图
    # ------------------------------------------------------------------ #
    say("[4] 同一印样编号 P-0001 在三个展览分别下载（透明 PNG）")
    img_a = api.png(f"/api/exhibitions/{HALL_A}/prints/{P1}.png")
    img_b = api.png(f"/api/exhibitions/{HALL_B}/prints/{P1}.png")
    img_c = api.png(f"/api/exhibitions/{HALL_C}/prints/{P1}.png")
    save_png("01_p0001_hall-a.png", img_a)
    save_png("01_p0001_hall-b.png", img_b)
    save_png("01_p0001_hall-c.png", img_c)
    check("same_id_differs_between_halls", img_a != img_b and img_a != img_c,
          "hall-a / hall-b / hall-c 三份 PNG 互不相同")
    check_image("hall_a_image_exact", img_a, expect_p0001, frozenset({"alice"}))
    check_image("hall_b_image_exact", img_b, expect_p0001, frozenset({"alice", "bob"}))
    check_image("hall_c_image_exact", img_c, expect_p0001, frozenset())

    p3_b_full = api.png(f"/api/exhibitions/{HALL_B}/prints/{P3}.png")
    save_png("02_p0003_hall-b_full.png", p3_b_full)
    check_image("nested_composite_exact", p3_b_full, expect_p0003, frozenset({"alice", "bob"}))

    # ------------------------------------------------------------------ #
    # 5. 撤回 bob：多层拼版重新露出下方颜料
    # ------------------------------------------------------------------ #
    say("[5] hall-b 撤回 bob（名单改为 [alice]），遮盖层被抽掉，下方颜料显露")
    api.json("PUT", f"/api/exhibitions/{HALL_B}/suppliers", {"suppliers": ["alice"]})
    p1_b_revoked = api.png(f"/api/exhibitions/{HALL_B}/prints/{P1}.png")
    p3_b_revoked = api.png(f"/api/exhibitions/{HALL_B}/prints/{P3}.png")
    save_png("03_p0001_hall-b_bob_revoked.png", p1_b_revoked)
    save_png("03_p0003_hall-b_bob_revoked.png", p3_b_revoked)
    check_image("revoked_reveals_lower_paint_p1", p1_b_revoked, expect_p0001, frozenset({"alice"}))
    check_image("revoked_reveals_lower_paint_p3", p3_b_revoked, expect_p0003, frozenset({"alice"}))
    # 中心 (3,3)：bob 不透明曾完全遮住 alice；撤回后 alice-over-base 显出来
    w, h, raw = decode_png(p3_b_revoked)
    px55 = tuple(raw[(5 * w + 5) * 4:(5 * w + 5) * 4 + 4])
    check("revoked_center_shows_alice_over_base",
          px55 == ALICE_C.over(BASE_C).to_straight_rgba8(),
          f"P-0003 (5,5) = {px55}（alice 叠画室底）")

    # 撤回期间新建拼版 P-0004
    say("[5b] 撤回期间创建拼版 P-0004（8x16，两次引用 P-0001）")
    p4 = api.json("POST", "/api/prints/composite",
                  {"width": 8, "height": 16,
                   "items": [{"print": P1, "dx": 0, "dy": 0}, {"print": P1, "dx": 0, "dy": 8}]}, expect=201)
    P4 = p4["print_id"]
    p4_revoked = api.png(f"/api/exhibitions/{HALL_B}/prints/{P4}.png")
    save_png("04_p0004_created_during_revocation_hall-b.png", p4_revoked)
    check_image("composite_created_during_revocation", p4_revoked, expect_p0004, frozenset({"alice"}))

    # ------------------------------------------------------------------ #
    # 6. 恢复 bob：全部重新显色（含撤回期间新建的 P-0004）
    # ------------------------------------------------------------------ #
    say("[6] hall-b 恢复 bob（名单改回 [alice,bob]），P-0003 / P-0004 重新显色")
    api.json("PUT", f"/api/exhibitions/{HALL_B}/suppliers", {"suppliers": ["alice", "bob"]})
    p3_b_restored = api.png(f"/api/exhibitions/{HALL_B}/prints/{P3}.png")
    p4_b_restored = api.png(f"/api/exhibitions/{HALL_B}/prints/{P4}.png")
    save_png("05_p0003_hall-b_restored.png", p3_b_restored)
    save_png("05_p0004_hall-b_restored.png", p4_b_restored)
    check_image("restored_p3_exact", p3_b_restored, expect_p0003, frozenset({"alice", "bob"}))
    check_image("restored_p4_exact", p4_b_restored, expect_p0004, frozenset({"alice", "bob"}))
    check("restored_p3_bytes_equal_original", p3_b_restored == p3_b_full,
          "恢复后与撤回前字节一致")

    # ------------------------------------------------------------------ #
    # 7. 隔离性：印样操作不碰画布 / 烧录状态 / 烧录台磁盘
    # ------------------------------------------------------------------ #
    say("[7] 隔离性：印样登记 / 名单变更 / 下载前后，画布与烧录台磁盘不变")
    canvas_before = api.json("GET", "/api/canvas")
    burns_before = api.json("GET", "/api/burns")
    ledger_path = root / "station" / "ledger.jsonl"
    ledger_before = ledger_path.read_bytes() if ledger_path.exists() else b""
    p5 = api.json("POST", "/api/prints", {"burn_id": "burn-1"}, expect=201)
    P5 = p5["print_id"]
    api.json("PUT", f"/api/exhibitions/{HALL_C}/suppliers", {"suppliers": ["bob"]})
    api.png(f"/api/exhibitions/{HALL_C}/prints/{P3}.png")
    api.json("GET", f"/api/exhibitions/{HALL_A}/prints/{P1}")
    ledger_after = ledger_path.read_bytes() if ledger_path.exists() else b""
    check("canvas_untouched_by_print_ops", api.json("GET", "/api/canvas") == canvas_before)
    check("burns_untouched_by_print_ops", api.json("GET", "/api/burns") == burns_before)
    check("station_ledger_untouched", ledger_after == ledger_before,
          f"ledger.jsonl {len(ledger_before)} 字节未变")

    # ------------------------------------------------------------------ #
    # 8. 印样不可变：加笔 / 隐藏 / 重排 / 再次烧录都不影响已登记印样
    # ------------------------------------------------------------------ #
    say("[8] 画布变更（加笔 carol、隐藏 alice、重排 bob、再次烧录 burn-2）后印样不变")
    p1_before = api.png(f"/api/exhibitions/{HALL_B}/prints/{P1}.png")
    p3_before = api.png(f"/api/exhibitions/{HALL_B}/prints/{P3}.png")
    api.json("POST", "/api/strokes",
             {"id": "late", "rects": [[0, 0, 4, 4]], "color": [30, 30, 120], "opacity": 200,
              "supplier": "carol"}, expect=201)
    api.json("POST", "/api/strokes/alice/visibility", {"visible": False})
    api.json("POST", "/api/strokes/bob/move", {"index": 0})
    burn2 = api.json("POST", "/api/blocks/0/0/burn", {"burn_id": "burn-2", "fault": "none"})
    check("burn2_confirmed", burn2["attempt"]["status"] == "confirmed")
    check("print_immutable_after_canvas_edits",
          api.png(f"/api/exhibitions/{HALL_B}/prints/{P1}.png") == p1_before
          and api.png(f"/api/exhibitions/{HALL_B}/prints/{P3}.png") == p3_before,
          "P-0001 / P-0003 下载字节与变更前完全一致")
    save_png("06_p0001_hall-b_after_canvas_edits.png", p1_before)

    # ------------------------------------------------------------------ #
    # 9. 重置画布：印样仍然不变
    # ------------------------------------------------------------------ #
    say("[9] 重置画布（PUT /api/canvas）后，已登记印样照常下载且内容不变")
    api.json("PUT", "/api/canvas", CANVAS, expect=201)
    check("canvas_actually_reset", api.json("GET", "/api/canvas")["strokes"] == [])
    p1_after_reset = api.png(f"/api/exhibitions/{HALL_B}/prints/{P1}.png")
    save_png("07_p0001_hall-b_after_canvas_reset.png", p1_after_reset)
    check("print_survives_canvas_reset", p1_after_reset == p1_before)

    # ------------------------------------------------------------------ #
    # 10. 重启：全新服务子进程，原编号仍按当前名单出图
    # ------------------------------------------------------------------ #
    say("[10] 杀掉服务子进程，换全新进程（同一状态目录）重启")
    server.stop()
    server2 = Server(root, "server-phase2")
    server2.start()
    api = HttpClient(server2.base)
    say(f"[demo] 服务子进程 2 已启动: {server2.base}")

    lists = api.json("GET", "/api/exhibitions")["exhibitions"]
    check("exhibitions_persisted",
          {e["exhibition"]: e["suppliers"] for e in lists}.get(HALL_B) == ["alice", "bob"],
          "展览名单随 prints.json 持久化")
    p1_restarted = api.png(f"/api/exhibitions/{HALL_B}/prints/{P1}.png")
    save_png("08_p0001_hall-b_after_restart.png", p1_restarted)
    check("print_downloadable_after_restart", p1_restarted == p1_before,
          "重启后 P-0001 按 hall-b 当前名单出图，字节一致")
    p4_restarted = api.png(f"/api/exhibitions/{HALL_B}/prints/{P4}.png")
    check_image("p4_after_restart_shows_bob", p4_restarted, expect_p0004, frozenset({"alice", "bob"}))
    check_image("hall_a_after_restart", api.png(f"/api/exhibitions/{HALL_A}/prints/{P3}.png"),
                expect_p0003, frozenset({"alice"}))

    # 重启后名单仍可更新：只准 bob 时，alice 的区域露出画室底
    say("[10b] 重启后更新 hall-b 名单为 [bob]：alice 区域露出画室底，bob 中心不变")
    api.json("PUT", f"/api/exhibitions/{HALL_B}/suppliers", {"suppliers": ["bob"]})
    img_bob_only = api.png(f"/api/exhibitions/{HALL_B}/prints/{P1}.png")
    save_png("09_p0001_hall-b_bob_only.png", img_bob_only)
    check_image("bob_only_exact", img_bob_only, expect_p0001, frozenset({"bob"}))

    server2.stop()

    result = {
        "root": str(root),
        "prints": [P1, P2, P3, P4, P5],
        "exhibitions": {HALL_A: ["alice"], HALL_B: ["bob"], HALL_C: ["bob"]},
        "checks": checks,
        "details": details,
        "artifacts": sorted(p.name for p in artifacts.glob("*.png")),
        "console": log_lines,
    }
    (root / "print_demo_result.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8"
    )
    report_path = write_report(root, result)
    say(f"[demo] 全部 {len(checks)} 项断言通过；报告: {report_path}")
    result["report_path"] = str(report_path)
    return result


# --------------------------------------------------------------------------- #
# Markdown 报告
# --------------------------------------------------------------------------- #

def write_report(root: Path, result: dict[str, Any]) -> Path:
    P1, P2, P3, P4, _ = result["prints"]
    lines: list[str] = []
    lines.append("# 印样库 HTTP 演示报告\n")
    lines.append("- 服务：真实子进程 `python -m paintlab serve`（phase1 与 phase2 两个进程，验证重启持久）")
    lines.append("- 合成：预乘有理数 source-over 精确计算，导出 PNG 时才四舍五入到 RGBA8")
    lines.append("- 期望像素：由本报告脚本用 `paintlab.rational.PremulColor` 独立计算，"
                 "与 HTTP 下载的 PNG 逐像素全图比对\n")
    lines.append("## 场景设定\n")
    lines.append("- 画布 16×8、块 8；左块三条笔迹（从下到上）：")
    lines.append("  1. `base` 画室自有（未注明供稿编号）灰 `(200,200,200)` 不透明，铺满块；")
    lines.append("  2. `alice` 供稿 alice，绿 `(40,160,60)` 半透明 α=128，覆盖 [1,7)²；")
    lines.append("  3. `bob` 供稿 bob，洋红 `(220,40,160)` 不透明，覆盖 [2,6)²（完全遮住中心）。")
    lines.append("- 烧录左块 `burn-1` 并确认 → 凭回执登记印样 "
                 f"`{P1}`（含完整图层栈：画室底 + alice + bob）。")
    lines.append(f"- 拼版 `{P2}`：12×12，`{P1}`@(0,0) + `{P1}`@(6,6)（重复引用、右下裁剪）。")
    lines.append(f"- 嵌套拼版 `{P3}`：16×16，`{P2}`@(2,2) + `{P1}`@(10,10)（拼版再作素材）。")
    lines.append(f"- 拼版 `{P4}`：8×16，在 **bob 被撤回期间**创建，两次引用 `{P1}`。\n")
    lines.append("## 时间线\n")
    lines.append("| 步骤 | 操作 | 结果 |")
    lines.append("| --- | --- | --- |")
    lines.append(f"| 4 | hall-a 准 `[alice]`、hall-b 准 `[alice,bob]`、hall-c 不设置 | "
                 f"同一编号 `{P1}` 三个展览三份不同的图（`01_p0001_hall-*.png`） |")
    lines.append(f"| 5 | hall-b 撤回 bob | `{P1}`/`{P3}` 中心由洋红变为 alice 叠画室底 "
                 "（`03_*_bob_revoked.png`），被遮颜料重新显露 |")
    lines.append(f"| 5b | 撤回期间新建 `{P4}` | 按当时名单无 bob（`04_*.png`） |")
    lines.append(f"| 6 | hall-b 恢复 bob | `{P3}`/`{P4}` 重新显色，与撤回前字节一致（`05_*.png`） |")
    lines.append("| 7 | 登记/名单/下载等印样操作 | 画布、烧录状态、烧录台 ledger 字节不变 |")
    lines.append("| 8 | 加笔 carol、隐藏 alice、重排 bob、再次烧录 burn-2 | 已登记印样下载字节不变 |")
    lines.append("| 9 | 重置画布 | 印样照常下载、内容不变（`07_*.png`） |")
    lines.append("| 10 | 杀掉服务进程换新进程 | 原编号按当前名单出图（`08_*.png`）；名单仍可更新（`09_*.png`） |\n")
    lines.append("## 断言\n")
    lines.append("| 断言 | 结果 | 说明 |")
    lines.append("| --- | --- | --- |")
    for name, ok in result["checks"].items():
        detail = result["details"].get(name, "")
        lines.append(f"| `{name}` | {'✅' if ok else '❌'} | {detail} |")
    lines.append("\n## 图像产物\n")
    for name in result["artifacts"]:
        lines.append(f"- `artifacts/{name}`")
    lines.append("")
    path = root / "PRINT_DEMO_REPORT.md"
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m paintlab.print_demo", description="印样库 HTTP 演示")
    sub = parser.add_subparsers(dest="command", required=True)
    p_run = sub.add_parser("run", help="跑完整演示（真实服务子进程 + 重启）")
    p_run.add_argument("--root", default=str(DEFAULT_ROOT), help="演示输出根目录")
    p_run.add_argument("--keep", action="store_true", help="不清理已有目录（默认先删除再跑）")
    args = parser.parse_args(argv)
    if args.command == "run":
        run(args.root, keep=args.keep)
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
