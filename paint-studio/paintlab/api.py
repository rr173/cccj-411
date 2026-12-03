"""标准库实现的 HTTP JSON 后端（无第三方依赖）。

启动：

    python -m paintlab serve --state-dir runtime/backend --station-dir runtime/station \\
        --host 127.0.0.1 --port 8000

路由一览：

* ``GET  /api/health``
* ``GET  /api/canvas``                 画布 + 笔迹 z 序 + 烧录摘要 + 块状态
* ``PUT  /api/canvas``                 初始化 / 重置画布 ``{width,height,block_size}``
* ``POST /api/strokes``                提交笔迹 ``{id?,rects,color,opacity,visible?,supplier?}``
* ``POST /api/strokes/<id>/move``       重排 ``{index}`` 或 ``{after_id}``（全局移动，按规则传播到各块）
* ``POST /api/strokes/<id>/visibility`` 隐藏/显示 ``{visible}``（全局，对仍可编辑的各块生效）
* ``POST /api/strokes/<id>/opacity``   全局修改不透明度 ``{opacity:0-255}``（传播到仍可编辑的各块）
* ``POST /api/proofs``                   创建区域校样 ``{blocks:[[bx,by],...]}``（快照各块底图+可编辑笔迹）
* ``GET  /api/proofs`` / ``GET /api/proofs/<pid>[?preview=1]``  校样列表 / 详情
* ``GET  /api/proofs/<pid>/blocks/<bx>/<by>.png?matte=...``     校样块预览（校样状态叠创建时底图）
* ``POST /api/proofs/<pid>/blocks/<bx>/<by>/strokes/<sid>/visibility``  按块调整可见性
* ``POST /api/proofs/<pid>/blocks/<bx>/<by>/strokes/<sid>/opacity``      按块调整不透明度 0–255
* ``POST /api/proofs/<pid>/blocks/<bx>/<by>/order``          按块整体设置底→顶顺序 ``{order:[ids]}``
* ``POST /api/proofs/<pid>/blocks/<bx>/<by>/strokes/<sid>/move``  按块移动 ``{index}`` 或 ``{after_id}``
* ``POST /api/proofs/<pid>/merge``       三方合并；任一选中块冲突 → 409 ``{conflicts:[{block_key,reasons}]}`` 且整份不写入
* ``POST /api/proofs/<pid>/discard``     丢弃校样
* ``GET  /api/blocks/<bx>/<by>``       块查询视图（``?rational=1`` 带有理载荷）
* ``GET  /api/blocks``                  全部块视图
* ``POST /api/blocks/<bx>/<by>/burn``  发起烧录（可选 ``fault`` 注入丢包/设备故障）
* ``POST /api/recover``                 对所有待定烧录与烧录台对账
* ``GET  /api/burns`` / ``GET /api/burns/<id>``
* ``GET  /api/export/blocks/<bx>/<by>.png?which=live|confirmed|pending&matte=white|none``
* ``GET  /api/export/canvas.png``
* ``POST /api/prints``                 凭已确认烧录回执登记印样 ``{burn_id}`` → 固定编号
* ``POST /api/prints/composite``       创建拼版印样 ``{width,height,items:[{print,dx,dy}]}``
* ``GET  /api/prints`` / ``GET /api/prints/<id>``
* ``GET  /api/exhibitions``            全部展览及其获准供稿名单
* ``GET/PUT/POST /api/exhibitions/<ex>/suppliers``  查询 / 设定某展览名单 ``{suppliers:[...]}``
* ``GET  /api/exhibitions/<ex>/prints/<id>.png``    按该展览当前名单过滤出图（透明 PNG）
* ``GET  /api/exhibitions/<ex>/prints/<id>``        同上，JSON rgba8 预览
* ``POST /api/exhibitions/<ex>/sales``               登记销售 ``{operation_id,print_id,quantity,unit_price_cents}``
* ``GET  /api/exhibitions/<ex>/sales``               全部销售（含已结账期的原始分账）
* ``GET  /api/exhibitions/<ex>/sales/<sale_id>``     按编号核对单份分账与剩余可退份数
* ``GET  /api/exhibitions/<ex>/returns``             退印列表（含原销售编号与冲销分账）
* ``POST /api/exhibitions/<ex>/returns``             退印 ``{operation_id,sale_id,quantity}``
* ``POST /api/exhibitions/<ex>/settle``              结账封存本期 ``{operation_id}`` → 不可变账单
* ``GET  /api/exhibitions/<ex>/account``             本期 + 全部已封存账单（交易与各方金额）
* ``GET  /api/exhibitions/<ex>/period``              仅本期（交易与各方净额）
* ``GET  /api/exhibitions/<ex>/bills`` / ``.../bills/<bill_id>``   已封存账单列表 / 单张
* ``GET  /api/exhibitions/<ex>/operations/<op_id>``  按操作号取当时结果
* ``GET  /`` 与 ``/app.js``、``/styles.css`` 提供内置极简查看器（``web/``）。
"""

from __future__ import annotations

import json
import mimetypes
import uuid
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from .backend import (
    BurnInProgressError,
    PaintBackend,
    PaintBackendError,
)
from .accounts import (
    AccountingError,
    BillNotFoundError as AccountBillNotFoundError,
    OperationConflictError,
    OverReturnError,
    ReturnNotFoundError as AccountReturnNotFoundError,
    SaleNotFoundError as AccountSaleNotFoundError,
)
from .proofs import (
    ProofConflictError,
    ProofNotFoundError,
    ProofStateError,
)
from .prints import BurnNotConfirmedError, PrintLibraryError, PrintNotFoundError
from .station import BurnStation, LossyStationLink, SimulatedBurnDevice

PROJECT_ROOT = Path(__file__).resolve().parents[1]
WEB_DIR = PROJECT_ROOT / "web"


def build_server(
    backend: PaintBackend,
    host: str = "127.0.0.1",
    port: int = 8000,
    *,
    web_dir: str | Path | None = None,
) -> ThreadingHTTPServer:
    """构造绑定好路由的 :class:`ThreadingHTTPServer`（不自动 serve）。"""
    web_root = Path(web_dir) if web_dir is not None else WEB_DIR

    class PaintHandler(BaseHTTPRequestHandler):
        server_version = "PaintLab/1.0"
        protocol_version = "HTTP/1.1"

        # -- 安静一点的访问日志 ------------------------------------------------
        def log_message(self, fmt: str, *args) -> None:  # noqa: A003
            print(f"[api] {self.address_string()} {fmt % args}", flush=True)

        # -- 基础响应工具 ------------------------------------------------------
        def _send_json(self, obj, status: int = HTTPStatus.OK) -> None:
            body = json.dumps(obj, ensure_ascii=False, default=str).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _send_bytes(self, body: bytes, content_type: str, status: int = HTTPStatus.OK, cache: bool = False) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            if not cache:
                self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _send_error_json(self, status: int, message: str) -> None:
            self._send_json({"error": message, "status": status}, status=status)

        def _read_json(self) -> dict:
            length = int(self.headers.get("Content-Length", 0) or 0)
            if length <= 0:
                return {}
            raw = self.rfile.read(length)
            try:
                data = json.loads(raw.decode("utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                raise ValueError(f"请求体不是合法 JSON: {exc}")
            if not isinstance(data, dict):
                raise ValueError("请求体必须是 JSON 对象")
            return data

        def _query(self) -> dict[str, str]:
            qs = parse_qs(urlparse(self.path).query)
            return {k: v[0] for k, v in qs.items()}

        # -- 路由分发 ----------------------------------------------------------
        def do_GET(self) -> None:  # noqa: N802
            try:
                parsed = urlparse(self.path)
                path = parsed.path
                if path == "/api/health":
                    return self._send_json({"ok": True, "service": "paintlab", "version": "1.0.0"})
                if path == "/api/canvas":
                    return self._send_json(backend.canvas_view())
                if path == "/api/blocks":
                    return self._send_json({"blocks": [backend.block_view(bx, by) for bx, by in self._all_block_coords()]})
                if path.startswith("/api/blocks/") and path.endswith("/") is False and ".png" not in path:
                    return self._handle_block_get(path)
                if path.startswith("/api/export/blocks/") and path.endswith(".png"):
                    return self._handle_block_png(path)
                if path == "/api/export/canvas.png":
                    return self._handle_canvas_png()
                if path == "/api/burns":
                    return self._send_json({"burns": [b.to_dict() for b in backend.list_burns()]})
                if path.startswith("/api/burns/"):
                    bid = path.rsplit("/", 1)[-1]
                    burn = backend.burns.get(bid)
                    if burn is None:
                        return self._send_error_json(404, f"未知 burn: {bid}")
                    return self._send_json(burn.to_dict())
                if path == "/api/proofs":
                    return self._send_json(backend.proof_list_view())
                if path.startswith("/api/proofs/"):
                    return self._handle_proof_get(path)
                if path == "/api/prints":
                    return self._send_json({"prints": [backend.print_view(p.print_id) for p in backend.list_prints()]})
                if path.startswith("/api/prints/"):
                    pid = unquote(path.split("/", 3)[3])
                    return self._send_json(backend.print_view(pid))
                if path == "/api/exhibitions":
                    return self._send_json({"exhibitions": backend.list_exhibitions()})
                if path == "/api/sales":
                    ex = self._query().get("exhibition")
                    if not ex:
                        raise ValueError("缺少 exhibition 查询参数")
                    return self._send_json({"exhibition": ex, "sales": backend.sales_view(ex)})
                if path == "/api/account":
                    ex = self._query().get("exhibition")
                    if not ex:
                        raise ValueError("缺少 exhibition 查询参数")
                    return self._send_json(backend.account_view(ex))
                if path.startswith("/api/exhibitions/"):
                    return self._handle_exhibition_get(path)
                return self._serve_static(path)
            except _HttpError as exc:
                return self._send_error_json(ex.status, str(exc))
            except OperationConflictError as exc:
                return self._send_error_json(409, str(exc))
            except OverReturnError as exc:
                return self._send_error_json(409, str(exc))
            except (AccountSaleNotFoundError, AccountReturnNotFoundError,
                    AccountBillNotFoundError) as exc:
                return self._send_error_json(404, str(exc))
            except AccountingError as exc:
                return self._send_error_json(404, str(exc))
            except PrintNotFoundError as exc:
                return self._send_error_json(404, str(exc))
            except ProofNotFoundError as exc:
                return self._send_error_json(404, str(exc))
            except ProofConflictError as exc:
                return self._send_proof_conflict(exc)
            except ProofStateError as exc:
                return self._send_error_json(409, str(exc))
            except (KeyError, IndexError) as exc:
                return self._send_error_json(404, f"资源不存在: {exc}")
            except ValueError as exc:
                return self._send_error_json(400, str(exc))
            except BurnInProgressError as exc:
                return self._send_error_json(409, str(exc))
            except PaintBackendError as exc:
                return self._send_error_json(409, str(exc))
            except Exception as exc:  # noqa: BLE001
                return self._send_error_json(500, f"内部错误: {type(exc).__name__}: {exc}")

        def do_POST(self) -> None:  # noqa: N802
            try:
                path = urlparse(self.path).path
                body = self._read_json()
                if path == "/api/canvas":
                    width = int(body.get("width", 32))
                    height = int(body.get("height", 16))
                    block_size = int(body.get("block_size", 8))
                    doc = backend.init_canvas(width, height, block_size)
                    return self._send_json({"ok": True, "canvas": doc.grid.to_json()}, status=HTTPStatus.CREATED)
                if path == "/api/strokes":
                    stroke = backend.add_stroke(
                        rects=body["rects"],
                        color=body["color"],
                        opacity=int(body.get("opacity", 255)),
                        stroke_id=body.get("id"),
                        visible=bool(body.get("visible", True)),
                        supplier=body.get("supplier"),
                    )
                    return self._send_json(stroke.to_dict(), status=HTTPStatus.CREATED)
                if path.startswith("/api/strokes/") and path.endswith("/move"):
                    sid = path.split("/")[3]
                    if "index" in body:
                        stroke = backend.move_stroke(sid, int(body["index"]))
                    else:
                        stroke = backend.move_stroke_after(sid, body.get("after_id"))
                    return self._send_json(stroke.to_dict())
                if path.startswith("/api/strokes/") and path.endswith("/visibility"):
                    sid = path.split("/")[3]
                    stroke = backend.set_visible(sid, bool(body.get("visible", True)))
                    return self._send_json(stroke.to_dict())
                if path.startswith("/api/strokes/") and path.endswith("/opacity"):
                    sid = path.split("/")[3]
                    stroke = backend.set_stroke_opacity(sid, int(body["opacity"]))
                    return self._send_json(stroke.to_dict())
                if path == "/api/proofs":
                    blocks = body.get("blocks", body.get("block_keys"))
                    proof = backend.create_proof(blocks)
                    return self._send_json(
                        backend.proof_view(proof.proof_id), status=HTTPStatus.CREATED
                    )
                if path.startswith("/api/proofs/"):
                    return self._handle_proof_post(path, body)
                if path.startswith("/api/blocks/") and "/burn" in path:
                    return self._handle_burn_post(path, body)
                if path == "/api/recover":
                    items = backend.recover_pending()
                    return self._send_json({"items": [i.to_dict() for i in items]})
                if path == "/api/prints":
                    burn_id = body.get("burn_id")
                    if not burn_id:
                        raise ValueError("缺少 burn_id（要登记的已确认烧录回执）")
                    if str(burn_id) not in backend.burns:
                        return self._send_error_json(404, f"未知 burn: {burn_id}")
                    p = backend.register_print_from_burn(str(burn_id))
                    return self._send_json(backend.print_view(p.print_id), status=HTTPStatus.CREATED)
                if path == "/api/prints/composite":
                    p = backend.create_composite_print(
                        width=body.get("width"),
                        height=body.get("height"),
                        items=body.get("items", []),
                    )
                    return self._send_json(backend.print_view(p.print_id), status=HTTPStatus.CREATED)
                if path.startswith("/api/exhibitions/") and path.endswith("/suppliers"):
                    ex = unquote(path.split("/")[3])
                    allowed = backend.set_exhibition_suppliers(ex, body.get("suppliers", []))
                    return self._send_json({"exhibition": ex, "suppliers": allowed})
                if path in ("/api/sales", "/api/returns", "/api/settle"):
                    ex = _first(body, "exhibition", "exhibition_id", "ex")
                    if ex is None:
                        raise ValueError("缺少 exhibition（展览编号）")
                    ex = str(ex)
                    if path == "/api/sales":
                        result = backend.record_sale(
                            ex,
                            _first(body, "operation_id", "op_id", "operation"),
                            print_id=_first(body, "print_id", "print"),
                            quantity=_first(body, "quantity", "copies"),
                            unit_price_cents=_first(
                                body, "unit_price_cents", "unit_price", "price_cents"
                            ),
                        )
                    elif path == "/api/returns":
                        result = backend.record_return(
                            ex,
                            _first(body, "operation_id", "op_id", "operation"),
                            sale_id=_first(body, "sale_id", "sale", "original_sale_id"),
                            quantity=_first(body, "quantity", "copies"),
                        )
                    else:
                        result = backend.settle_exhibition(
                            ex, _first(body, "operation_id", "op_id", "operation")
                        )
                    return self._send_json(result, status=HTTPStatus.CREATED)
                if path.startswith("/api/exhibitions/") and path.endswith("/sales"):
                    ex = unquote(path.split("/")[3])
                    result = backend.record_sale(
                        ex,
                        _first(body, "operation_id", "op_id", "operation"),
                        print_id=_first(body, "print_id", "print"),
                        quantity=_first(body, "quantity", "copies"),
                        unit_price_cents=_first(
                            body, "unit_price_cents", "unit_price", "price_cents"
                        ),
                    )
                    return self._send_json(result, status=HTTPStatus.CREATED)
                if path.startswith("/api/exhibitions/") and path.endswith("/returns"):
                    ex = unquote(path.split("/")[3])
                    result = backend.record_return(
                        ex,
                        _first(body, "operation_id", "op_id", "operation"),
                        sale_id=_first(body, "sale_id", "sale", "original_sale_id"),
                        quantity=_first(body, "quantity", "copies"),
                    )
                    return self._send_json(result, status=HTTPStatus.CREATED)
                if path.startswith("/api/exhibitions/") and path.endswith("/settle"):
                    ex = unquote(path.split("/")[3])
                    result = backend.settle_exhibition(
                        ex, _first(body, "operation_id", "op_id", "operation")
                    )
                    return self._send_json(result, status=HTTPStatus.CREATED)
                return self._send_error_json(404, f"未知路由: POST {path}")
            except _HttpError as exc:
                return self._send_error_json(ex.status, str(exc))
            except OperationConflictError as exc:
                return self._send_error_json(409, str(exc))
            except OverReturnError as exc:
                return self._send_error_json(409, str(exc))
            except (AccountSaleNotFoundError, AccountReturnNotFoundError,
                    AccountBillNotFoundError) as exc:
                return self._send_error_json(404, str(exc))
            except AccountingError as exc:
                return self._send_error_json(404, str(exc))
            except PrintNotFoundError as exc:
                return self._send_error_json(404, str(exc))
            except ProofNotFoundError as exc:
                return self._send_error_json(404, str(exc))
            except ProofConflictError as exc:
                return self._send_proof_conflict(exc)
            except ProofStateError as exc:
                return self._send_error_json(409, str(exc))
            except BurnNotConfirmedError as exc:
                return self._send_error_json(409, str(exc))
            except PrintLibraryError as exc:
                return self._send_error_json(400, str(exc))
            except KeyError as exc:
                return self._send_error_json(400, f"缺少字段: {exc}")
            except (KeyError, IndexError) as exc:
                return self._send_error_json(404, f"资源不存在: {exc}")
            except ValueError as exc:
                return self._send_error_json(400, str(exc))
            except BurnInProgressError as exc:
                return self._send_error_json(409, str(exc))
            except PaintBackendError as exc:
                return self._send_error_json(409, str(exc))
            except Exception as exc:  # noqa: BLE001
                return self._send_error_json(500, f"内部错误: {type(exc).__name__}: {exc}")

        # 画布初始化同时接受 PUT（REST 语义），处理逻辑与 POST /api/canvas 相同。
        do_PUT = do_POST

        # -- 具体处理器 --------------------------------------------------------
        def _all_block_coords(self):
            grid = backend.doc.grid
            return [(bx, by) for by in range(grid.rows) for bx in range(grid.cols)]

        def _parse_block_path(self, path: str, *, png: bool = False):
            # /api/blocks/<bx>/<by>  或  /api/export/blocks/<bx>/<by>.png
            parts = [p for p in path.split("/") if p]
            if png:
                # ['api','export','blocks',bx,'<by>.png']
                bx = int(parts[3])
                by = int(parts[4].removesuffix(".png"))
            else:
                # ['api','blocks',bx,by]
                bx = int(parts[2])
                by = int(parts[3])
            return bx, by

        def _handle_block_get(self, path: str) -> None:
            bx, by = self._parse_block_path(path)
            rational = self._query().get("rational") in ("1", "true", "yes")
            self._send_json(backend.block_view(bx, by, rational=rational))

        def _matte_from_query(self) -> tuple[int, int, int] | None:
            matte = self._query().get("matte", "white")
            if matte in ("none", "transparent", "null"):
                return None
            if matte == "white":
                return (255, 255, 255)
            if matte == "black":
                return (0, 0, 0)
            raise ValueError(f"不支持的 matte: {matte}（white|black|none）")

        def _handle_block_png(self, path: str) -> None:
            bx, by = self._parse_block_path(path, png=True)
            which = self._query().get("which", "live")
            if which not in ("live", "confirmed", "pending_candidate"):
                raise ValueError("which 必须是 live|confirmed|pending_candidate")
            png = backend.block_png_bytes(bx, by, which=which, matte=self._matte_from_query())
            self._send_bytes(png, "image/png")

        def _handle_canvas_png(self) -> None:
            png = backend.canvas_png_bytes(matte=self._matte_from_query())
            self._send_bytes(png, "image/png")

        def _handle_exhibition_get(self, path: str) -> None:
            # /api/exhibitions/<ex>/suppliers
            # /api/exhibitions/<ex>/prints/<pid>[.png]
            parts = [p for p in path.split("/") if p]
            if len(parts) < 4:
                return self._send_error_json(404, f"未知路由: GET {path}")
            ex = unquote(parts[2])
            if len(parts) == 4 and parts[3] == "suppliers":
                return self._send_json(
                    {"exhibition": ex, "suppliers": backend.exhibition_suppliers(ex)}
                )
            if len(parts) == 5 and parts[3] == "prints":
                pid_part = unquote(parts[4])
                if pid_part.endswith(".png"):
                    pid = pid_part[: -len(".png")]
                    png = backend.print_png_bytes(ex, pid)
                    return self._send_bytes(png, "image/png")
                image = backend.print_image_for_exhibition(ex, pid_part)
                return self._send_json(
                    {
                        "print_id": pid_part,
                        "exhibition": ex,
                        "width": image.width,
                        "height": image.height,
                        "suppliers": backend.exhibition_suppliers(ex),
                        "rgba8": image.export_rgba8(matte=None),
                    }
                )
            if len(parts) >= 4 and parts[3] == "sales":
                if len(parts) == 4:
                    return self._send_json({"exhibition": ex, "sales": backend.sales_view(ex)})
                return self._send_json(backend.sale_view(ex, unquote(parts[4])))
            if len(parts) == 4 and parts[3] == "returns":
                return self._send_json({"exhibition": ex, "returns": backend.returns_view(ex)})
            if len(parts) == 4 and parts[3] == "period":
                return self._send_json(backend.current_period_view(ex))
            if len(parts) == 4 and parts[3] == "account":
                return self._send_json(backend.account_view(ex))
            if len(parts) == 4 and parts[3] == "bills":
                return self._send_json({"exhibition": ex, "bills": backend.bills_view(ex)})
            if len(parts) == 5 and parts[3] == "bills":
                return self._send_json(backend.bill_view(ex, unquote(parts[4])))
            if len(parts) == 5 and parts[3] == "operations":
                return self._send_json(backend.operation_view(ex, unquote(parts[4])))
            return self._send_error_json(404, f"未知路由: GET {path}")

        def _send_proof_conflict(self, exc: ProofConflictError) -> None:
            self._send_json(
                {"error": str(exc), "status": 409, "conflicts": exc.conflicts},
                status=HTTPStatus.CONFLICT,
            )

        def _handle_proof_get(self, path: str) -> None:
            # /api/proofs/<pid>                校样详情（?preview=1 附预览 rgba8）
            # /api/proofs/<pid>/blocks/<bx>/<by>.png  校样块预览 PNG
            parts = [p for p in path.split("/") if p]
            if len(parts) == 3:
                pid = unquote(parts[2])
                with_preview = self._query().get("preview") in ("1", "true", "yes")
                self._send_json(backend.proof_view(pid, with_preview=with_preview))
                return
            if len(parts) == 6 and parts[3] == "blocks" and parts[5].endswith(".png"):
                pid = unquote(parts[2])
                bx = int(parts[4])
                by = int(parts[5][: -len(".png")])
                png = backend.proof_preview_png_bytes(
                    pid, bx, by, matte=self._matte_from_query()
                )
                self._send_bytes(png, "image/png")
                return
            return self._send_error_json(404, f"未知校样路由: GET {path}")

        def _handle_proof_post(self, path: str, body: dict) -> None:
            # /api/proofs/<pid>/merge
            # /api/proofs/<pid>/discard
            # /api/proofs/<pid>/blocks/<bx>/<by>/order
            # /api/proofs/<pid>/blocks/<bx>/<by>/strokes/<sid>/visibility|opacity|move
            parts = [p for p in path.split("/") if p]
            pid = unquote(parts[2])
            if len(parts) == 4 and parts[3] == "merge":
                proof, applied = backend.merge_proof(pid)
                self._send_json(
                    {
                        "ok": True,
                        "proof": backend.proof_view(proof.proof_id),
                        "applied": applied,
                    }
                )
                return
            if len(parts) == 4 and parts[3] == "discard":
                proof = backend.discard_proof(pid)
                self._send_json(backend.proof_view(proof.proof_id))
                return
            if len(parts) >= 6 and parts[3] == "blocks":
                bx, by = int(parts[4]), int(parts[5])
                rest = parts[6:]
                if rest == ["order"]:
                    backend.set_proof_order(pid, bx, by, body.get("order"))
                    self._send_json(backend.proof_view(pid))
                    return
                if len(rest) == 3 and rest[0] == "strokes":
                    sid = unquote(rest[1])
                    action = rest[2]
                    if action == "visibility":
                        backend.update_proof_visibility(
                            pid, bx, by, sid, bool(body.get("visible", True))
                        )
                    elif action == "opacity":
                        backend.update_proof_opacity(
                            pid, bx, by, sid, int(body["opacity"])
                        )
                    elif action == "move":
                        if "index" in body:
                            backend.move_proof_layer(pid, bx, by, sid, index=int(body["index"]))
                        elif "after_id" in body:
                            backend.move_proof_layer(
                                pid, bx, by, sid, after_id=body["after_id"]
                            )
                        else:
                            backend.move_proof_layer(pid, bx, by, sid)
                    else:
                        raise ValueError(f"未知校样笔迹动作: {action}")
                    self._send_json(backend.proof_view(pid))
                    return
            return self._send_error_json(404, f"未知校样路由: POST {path}")

        def _handle_burn_post(self, path: str, body: dict) -> None:
            # /api/blocks/<bx>/<by>/burn
            parts = [p for p in path.split("/") if p]
            bx, by = int(parts[2]), int(parts[3])
            bid = body.get("burn_id") or f"burn-api-{uuid.uuid4().hex[:10]}"
            fault = body.get("fault", "none")
            if fault not in ("none", "drop_success", "drop_failure", "device_fail"):
                raise ValueError("fault 必须是 none|drop_success|drop_failure|device_fail")

            link = None
            station = backend.station
            if station is None:
                raise PaintBackendError("后端未配置烧录台")
            if fault in ("drop_success", "drop_failure"):
                if fault == "drop_failure":
                    device = getattr(station, "device", None)
                    if hasattr(device, "fail_burns"):
                        device.fail_burns.add(bid)
                link = LossyStationLink(station, drop_first_submit={bid})
            elif fault == "device_fail":
                device = getattr(station, "device", None)
                if hasattr(device, "fail_burns"):
                    device.fail_burns.add(bid)
                else:
                    raise PaintBackendError("当前烧录台设备不支持故障注入")

            attempt = backend.request_burn(bx, by, burn_id=bid, link=link)
            self._send_json(
                {
                    "attempt": attempt.to_dict(),
                    "block_view": backend.block_view(bx, by),
                },
                status=HTTPStatus.ACCEPTED if attempt.status == "pending" else HTTPStatus.OK,
            )

        # -- 静态查看器 --------------------------------------------------------
        def _serve_static(self, path: str) -> None:
            if path in ("/", "/index.html"):
                rel = "index.html"
            else:
                rel = path.lstrip("/")
            target = (web_root / rel).resolve()
            try:
                target.relative_to(web_root.resolve())
            except ValueError:
                return self._send_error_json(403, "禁止访问 web 目录之外的文件")
            if not target.is_file():
                return self._send_json(
                    {
                        "service": "paintlab",
                        "hint": "API 在线；未找到内置查看器静态文件。试试 /api/health",
                        "web_dir": str(web_root),
                    },
                    status=HTTPStatus.NOT_FOUND,
                )
            ctype = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
            self._send_bytes(target.read_bytes(), ctype, cache=True)

    server = ThreadingHTTPServer((host, port), PaintHandler)
    return server


def _first(payload: dict, *names: str) -> Any:
    """取第一个存在的请求字段（支持常见别名）；校验仍由后端统一做。"""
    for name in names:
        if name in payload and payload[name] is not None:
            return payload[name]
    return None


class _HttpError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def serve(
    state_dir: str | Path,
    station_dir: str | Path,
    *,
    host: str = "127.0.0.1",
    port: int = 8000,
    width: int = 32,
    height: int = 16,
    block_size: int = 8,
    auto_recover: bool = True,
) -> ThreadingHTTPServer:
    """装配后端 + 烧录台（各自磁盘），启动时对账待定烧录，然后返回 server。"""
    state_path = Path(state_dir) / "state.json"
    if state_path.exists():
        backend = PaintBackend.load(state_dir)
        print(f"[serve] 已加载后端状态: {state_dir}（笔迹 {len(backend.doc.strokes)} 条，"
              f"烧录 {len(backend.burns)} 次）", flush=True)
    else:
        backend = PaintBackend.create(state_dir, width, height, block_size)
        print(f"[serve] 新建画布 {width}x{height} block={block_size}，状态目录 {state_dir}", flush=True)

    station = BurnStation(station_dir, device=SimulatedBurnDevice())
    backend.attach_station(station)
    print(f"[serve] 烧录台磁盘: {station_dir}（已有真实记录 {len(station.list_records())} 条）", flush=True)

    if auto_recover:
        items = backend.recover_pending()
        for item in items:
            print(f"[serve] 启动对账 {item.burn_id} @ {item.key}: {item.outcome}"
                  + (f" / {item.error}" if item.error else ""), flush=True)

    server = build_server(backend, host=host, port=port)
    print(f"[serve] PaintLab API 监听 http://{host}:{server.server_address[1]}", flush=True)
    return server
