#!/usr/bin/env python3
"""浏览器界面独立启动器（不需要 X）：python3 scripts/webui.py --port 8000"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.services.camera import CameraService  # noqa: E402
from app.services.control import ControlService  # noqa: E402
from app.services.web import start_web_server  # noqa: E402
from core import log as applog  # noqa: E402
from core.config import Config  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="上位机浏览器界面（无 X 依赖）")
    parser.add_argument("--config", type=Path, default=None)
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()

    config_path = args.config or (Path(__file__).resolve().parent.parent / "core" / "config.json")
    config = Config.load(config_path, base_dir=Path(__file__).resolve().parent.parent)
    logger = applog.setup(config.log_dir())
    applog.install_excepthook(logger)

    camera = CameraService(config.camera, on_state=lambda s: logger.info("摄像头 %s", s), on_error=logger.warning)
    control = ControlService(config, on_log=logger.info)
    camera.start()
    control.start()
    server = start_web_server(config, camera, control, args.port)
    logger.info("浏览器界面：http://0.0.0.0:%d/", args.port)
    try:
        while True:
            time.sleep(0.5)
    except KeyboardInterrupt:
        pass
    finally:
        control.stop()
        camera.stop()
        server.stopping.set()
        server.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
