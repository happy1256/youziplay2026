"""旧入口的兼容转发：界面已经统一到 app/main.py。

保留这个文件是为了让老的桌面快捷方式 / 脚本（python -m opi_host.main）不至于直接报错，
它不会再显示旧界面。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.main import main  # noqa: E402

if __name__ == "__main__":
    print("[提示] opi_host/main.py 已弃用，统一使用 app/main.py", file=sys.stderr)
    raise SystemExit(main())
