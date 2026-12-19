"""隔离的求解/预测计算进程。

每次计算在独立 spawn 子进程中执行：
- 父进程不向子进程传递数据库连接、请求会话或可写业务对象，载荷只接受规范纯数据；
- 子进程独立内存空间，可设置内存与墙钟超时，超时/取消会终止并回收进程；
- 固定随机种子，同时设置 PYTHONHASHSEED，保证相同输入与种子可复现；
- 结果必须以规范纯数据返回，错误以结构化异常回传，不影响主进程。
"""

from __future__ import annotations

import contextlib
import multiprocessing
import os
import random
import threading
import time
from collections.abc import Callable
from multiprocessing.connection import Connection
from typing import Any

from app.core.calc_errors import (
    CalcInputError,
    IsolatedWorkerError,
    IsolationCancelled,
    IsolationError,
    IsolationTimeout,
)
from app.core.canonical import canonical_json

_ENV_LOCK = threading.Lock()


def _apply_memory_limit(memory_limit_mb: int | None) -> None:
    if memory_limit_mb is None:
        return
    if memory_limit_mb <= 0:
        raise ValueError("memory_limit_mb 必须大于 0")
    try:
        import resource
    except ImportError:
        return
    limit_bytes = memory_limit_mb * 1024 * 1024
    try:
        soft, hard = resource.getrlimit(resource.RLIMIT_AS)
        if hard != resource.RLIM_INFINITY:
            limit_bytes = min(limit_bytes, hard)
        resource.setrlimit(resource.RLIMIT_AS, (limit_bytes, hard))
    except (ValueError, OSError):
        # 某些平台（如部分 macOS 配置）不强制 RLIMIT_AS，保留超时与进程隔离兜底。
        return


def _seed_worker(seed: int) -> None:
    random.seed(seed)
    try:
        import numpy as np

        np.random.seed(seed % (2**32))
    except ImportError:
        pass


def _worker_entry(
    send_conn: Connection,
    fn: Callable[[Any], Any],
    payload: Any,
    seed: int,
    memory_limit_mb: int | None,
) -> None:
    try:
        _apply_memory_limit(memory_limit_mb)
        _seed_worker(seed)
        result = fn(payload)
        # 结果同样必须是规范纯数据，避免把连接、句柄等对象带出隔离边界。
        canonical_json(result)
        message: dict[str, Any] = {"ok": True, "result": result}
    except BaseException as exc:  # noqa: BLE001 - 子进程必须把异常结构化回传
        message = {
            "ok": False,
            "error_type": type(exc).__name__,
            "message": str(exc),
        }
    try:
        send_conn.send(message)
    except Exception as exc:  # noqa: BLE001
        with contextlib.suppress(Exception):
            send_conn.send(
                {
                    "ok": False,
                    "error_type": type(exc).__name__,
                    "message": f"隔离结果无法回传：{exc}",
                }
            )
    finally:
        send_conn.close()


def _terminate(process: multiprocessing.Process) -> None:
    if process.is_alive():
        process.terminate()
        process.join(timeout=1.0)
    if process.is_alive():
        process.kill()
        process.join(timeout=1.0)


def run_isolated(
    fn: Callable[[Any], Any],
    payload: Any,
    *,
    timeout_seconds: float = 30.0,
    memory_limit_mb: int | None = None,
    seed: int = 0,
    cancel_event: threading.Event | None = None,
) -> Any:
    """在独立子进程中执行纯函数计算并返回结果。"""
    if timeout_seconds <= 0:
        raise CalcInputError("超时时间必须大于 0", field="timeout_seconds")
    if isinstance(seed, bool) or not isinstance(seed, int) or not (0 <= seed < 2**63):
        raise CalcInputError("seed 必须是 0 到 2^63-1 的整数", field="seed")
    if memory_limit_mb is not None and (
        isinstance(memory_limit_mb, bool) or not isinstance(memory_limit_mb, int) or memory_limit_mb <= 0
    ):
        raise CalcInputError("memory_limit_mb 必须为正整数", field="memory_limit_mb")
    try:
        canonical_json(payload)
    except (TypeError, ValueError) as exc:
        raise CalcInputError(f"隔离计算载荷必须是规范纯数据：{exc}", field="payload") from exc
    try:
        canonical_json(seed)
    except ValueError as exc:
        raise CalcInputError("随机种子无效", field="seed") from exc

    context = multiprocessing.get_context("spawn")
    recv_conn, send_conn = context.Pipe(duplex=False)
    process = context.Process(
        target=_worker_entry,
        args=(send_conn, fn, payload, seed, memory_limit_mb),
        daemon=True,
    )
    try:
        with _ENV_LOCK:
            previous = os.environ.get("PYTHONHASHSEED")
            os.environ["PYTHONHASHSEED"] = str(seed)
            try:
                process.start()
            finally:
                if previous is None:
                    os.environ.pop("PYTHONHASHSEED", None)
                else:
                    os.environ["PYTHONHASHSEED"] = previous
    except Exception as exc:  # noqa: BLE001 - 序列化/启动失败统一为隔离错误
        send_conn.close()
        recv_conn.close()
        raise IsolationError(f"隔离计算进程启动失败：{exc}") from exc
    send_conn.close()

    message: dict[str, Any] | None = None
    deadline = time.monotonic() + timeout_seconds
    try:
        while True:
            if cancel_event is not None and cancel_event.is_set():
                _terminate(process)
                raise IsolationCancelled("计算任务已取消")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                _terminate(process)
                raise IsolationTimeout(f"隔离计算超过 {timeout_seconds} 秒未完成")
            if recv_conn.poll(min(remaining, 0.05)):
                try:
                    message = recv_conn.recv()
                except EOFError:
                    message = None
                break
            if not process.is_alive():
                if recv_conn.poll(0):
                    try:
                        message = recv_conn.recv()
                    except EOFError:
                        message = None
                break
    finally:
        recv_conn.close()
        if process.is_alive():
            _terminate(process)
        else:
            process.join(timeout=1.0)

    if message is None:
        raise IsolationError(
            f"隔离计算进程异常退出（exitcode={process.exitcode}），未返回结果"
        )
    if not message.get("ok"):
        raise IsolatedWorkerError(
            str(message.get("error_type", "Error")),
            str(message.get("message", "")),
        )
    return message.get("result")
