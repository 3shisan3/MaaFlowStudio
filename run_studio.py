#!/usr/bin/env python3
"""MaaFlowStudio 启动入口（双击 start.bat 或 python run_studio.py 运行）。"""

from __future__ import annotations

import argparse
import sys
import threading
import time
import webbrowser
from pathlib import Path

from studio.config import load_config
from studio.doctor import run_doctor
from studio.maa_bridge import MaaRuntime
from studio.server import StudioApp, create_server


def main() -> int:
    parser = argparse.ArgumentParser(description="MaaFlowStudio — 通用游戏示教录制与 MaaFramework 流程生成工作台")
    parser.add_argument("--host", default="", help="监听地址（默认 127.0.0.1）")
    parser.add_argument("--port", type=int, default=0, help="监听端口（默认 18765）")
    parser.add_argument("--maafw", default="", help="手动指定 MaaFramework DLL 目录")
    parser.add_argument("--ocr", default="", help="手动指定 PaddleOCR 模型目录")
    parser.add_argument("--no-browser", action="store_true", help="启动后不自动打开浏览器")
    parser.add_argument("--doctor", action="store_true", help="一键执行环境健康体检并退出")
    args = parser.parse_args()

    cfg = load_config()
    if args.host:
        cfg.host = args.host
    if args.port:
        cfg.port = args.port
    if args.maafw:
        cfg.maafw_dir = str(Path(args.maafw).resolve())
    if args.ocr:
        cfg.ocr_model_dir = str(Path(args.ocr).resolve())

    if args.doctor:
        rt = MaaRuntime(cfg.maafw_dir, cfg.ocr_model_dir)
        report = run_doctor(cfg, rt)
        rt.close()
        print(f"=== MaaFlowStudio 环境体检 ({report['passed']}/{report['total']}) ===")
        for c in report["checks"]:
            mark = "OK  " if c["ok"] else "FAIL"
            print(f"  [{mark}] {c['name']}: {c['detail']}")
            if c.get("fix"):
                print(f"         建议: {c['fix']}")
        return 0 if report["healthy"] else 1

    app = StudioApp(cfg)
    server = create_server(app, cfg.host, cfg.port)
    url = f"http://{cfg.host}:{cfg.port}"

    print("=" * 64)
    print(f"  MaaFlowStudio 已启动: {url}")
    print(f"  MaaFramework 内核  : {app.runtime.version} ({'就绪' if app.runtime.available else '未找到DLL'})")
    print(f"  原生 PaddleOCR     : {'已就绪' if app.runtime.ocr_available else '未找到OCR模型'}")
    print("  按 Ctrl+C 退出工作台")
    print("=" * 64, flush=True)

    if not args.no_browser:
        def _open():
            time.sleep(0.5)
            webbrowser.open(url)
        threading.Thread(target=_open, daemon=True).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n正在安全关闭 MaaFlowStudio...")
    finally:
        app.disconnect_device()
        app.runtime.close()
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
