"""让 tests/ 在 pc_tool 根目录之外运行时也能 import core/links。"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
