"""命令行入口：``serve`` / ``demo`` / ``selftest``。"""

from __future__ import annotations

import argparse
import sys
import unittest
from pathlib import Path

from . import demo as demo_mod

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _cmd_serve(args: argparse.Namespace) -> int:
    from .api import serve

    server = serve(
        args.state_dir,
        args.station_dir,
        host=args.host,
        port=args.port,
        width=args.width,
        height=args.height,
        block_size=args.block_size,
        auto_recover=not args.no_recover,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[serve] 收到中断，关闭服务", flush=True)
    finally:
        server.server_close()
    return 0


def _cmd_demo(args: argparse.Namespace) -> int:
    return demo_mod.main(args.demo_args)


def _cmd_print_demo(args: argparse.Namespace) -> int:
    from . import print_demo

    return print_demo.main(args.demo_args)


def _cmd_proof_demo(args: argparse.Namespace) -> int:
    from . import proof_demo

    return proof_demo.main(args.demo_args)


def _cmd_sales_demo(args: argparse.Namespace) -> int:
    from . import sales_demo

    return sales_demo.main(args.demo_args)


def _cmd_selftest(_args: argparse.Namespace) -> int:
    loader = unittest.TestLoader()
    suite = loader.discover(str(PROJECT_ROOT / "tests"), pattern="test_*.py")
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    return 0 if result.wasSuccessful() else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m paintlab", description="数字画室颜料模拟后端")
    sub = parser.add_subparsers(dest="command", required=True)

    p_serve = sub.add_parser("serve", help="启动 HTTP JSON API 与内置查看器")
    p_serve.add_argument("--state-dir", default=str(PROJECT_ROOT / "runtime" / "backend"))
    p_serve.add_argument("--station-dir", default=str(PROJECT_ROOT / "runtime" / "station"))
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument("--port", type=int, default=8000)
    p_serve.add_argument("--width", type=int, default=32)
    p_serve.add_argument("--height", type=int, default=16)
    p_serve.add_argument("--block-size", type=int, default=8)
    p_serve.add_argument("--no-recover", action="store_true", help="启动时不自动对账待定烧录")
    p_serve.set_defaults(func=_cmd_serve)

    p_demo = sub.add_parser("demo", help="运行丢包+重启双情形演示（参数透传给 paintlab.demo）")
    p_demo.add_argument("demo_args", nargs=argparse.REMAINDER, help="例如 run --root demo_run")
    p_demo.set_defaults(func=_cmd_demo)

    p_print_demo = sub.add_parser("print-demo", help="运行印样库 HTTP 演示（参数透传给 paintlab.print_demo）")
    p_print_demo.add_argument("demo_args", nargs=argparse.REMAINDER, help="例如 run --root demo_prints_run")
    p_print_demo.set_defaults(func=_cmd_print_demo)

    p_proof_demo = sub.add_parser("proof-demo", help="运行区域校样 HTTP 演示（参数透传给 paintlab.proof_demo）")
    p_proof_demo.add_argument("demo_args", nargs=argparse.REMAINDER, help="例如 run --root demo_proofs_run")
    p_proof_demo.set_defaults(func=_cmd_proof_demo)

    p_sales_demo = sub.add_parser("sales-demo", help="运行展览销售/退印/结账 HTTP 演示（参数透传给 paintlab.sales_demo）")
    p_sales_demo.add_argument("demo_args", nargs=argparse.REMAINDER, help="例如 run --root demo_sales_run")
    p_sales_demo.set_defaults(func=_cmd_sales_demo)

    p_test = sub.add_parser("selftest", help="运行 tests/ 下的全部 unittest")
    p_test.set_defaults(func=_cmd_selftest)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
