"""Ascend CANN environment bootstrap for NPU (.om) inference.

The ais_bench runtime dlopens libascendcl.so, which is only found when the
CANN environment is present. A process that was started from a plain shell does
not have it, so we merge the required variables here and inject them into the
worker environment before it is spawned/re-exec'd.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Dict, Optional

TOOLKIT_CANDIDATES = (
    "/usr/local/Ascend/ascend-toolkit/latest",
    os.path.expanduser("~/Ascend/ascend-toolkit/latest"),
)

_DRIVER_LIB_DIRS = (
    "/lib64",
    "/var/davinci/driver/lib64",
    "/var/davinci/driver/lib64/common",
    "/var/davinci/driver/lib64/driver",
)


def toolkit_home() -> Optional[str]:
    for candidate in TOOLKIT_CANDIDATES:
        if Path(candidate).is_dir():
            return candidate
    return None


def has_cann() -> bool:
    return toolkit_home() is not None


def _merge_path(value: str, parts) -> str:
    ordered = []
    for part in list(parts) + [p for p in (value or "").split(":") if p]:
        if part and part not in ordered:
            ordered.append(part)
    return ":".join(ordered)


def cann_env(base: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """Return *base* (default: current env) with CANN/NPU variables merged in."""
    env = dict(os.environ if base is None else base)
    home = toolkit_home()
    if not home:
        return env
    lib_dirs = list(_DRIVER_LIB_DIRS) + [
        home + "/lib64",
        home + "/lib64/plugin/opskernel",
        home + "/lib64/plugin/nnengine",
        home + "/lib64/plugin/nnengine/ge_config",
        home + "/tools/aml/lib64",
        home + "/tools/aml/lib64/plugin",
    ]
    env["LD_LIBRARY_PATH"] = _merge_path(env.get("LD_LIBRARY_PATH", ""), lib_dirs)
    site = home + "/python/site-packages"
    env["PYTHONPATH"] = site + (":" + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    env.setdefault("ASCEND_TOOLKIT_HOME", home)
    env.setdefault("ASCEND_HOME_PATH", home)
    env.setdefault("ASCEND_OPP_PATH", home + "/opp")
    env.setdefault("ASCEND_AICPU_PATH", home)
    env.setdefault("TOOLCHAIN_HOME", home + "/toolkit")
    return env
