"""F08 隔离进程测试用工作函数（顶层可导入，供 spawn 子进程加载）。"""

from __future__ import annotations

import os
import random
import time
from typing import Any


def pid_worker(payload: dict[str, Any]) -> dict[str, Any]:
    del payload
    return {"pid": os.getpid()}


def slow_worker(payload: dict[str, Any]) -> dict[str, Any]:
    time.sleep(float(payload.get("seconds", 5)))
    return {"done": True}


def fail_worker(payload: dict[str, Any]) -> dict[str, Any]:
    raise ValueError(str(payload.get("message", "boom")))


def seeded_random_worker(payload: dict[str, Any]) -> dict[str, Any]:
    count = int(payload.get("n", 3))
    values = [round(random.random(), 8) for _ in range(count)]
    try:
        import numpy as np

        values.append(round(float(np.random.rand()), 8))
    except ImportError:
        pass
    return {"values": values, "pid": os.getpid()}
