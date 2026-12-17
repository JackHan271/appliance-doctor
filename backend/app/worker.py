# -*- coding: utf-8 -*-
"""独立异步诊断 Worker 入口（P1-B02）。

运行（backend 目录或容器内）：
    python -m app.worker                 # 常驻消费 Redis Streams 队列
    python -m app.worker --once          # 执行一轮消费后退出（集成测试/运维排查）
    python -m app.worker --concurrency 2 # 多消费线程（同一消费组不同 consumer name）

Redis 未配置或连接失败时直接报错退出（Worker 必须使用持久化队列；本地无 Redis
演示由 API 进程内的内存降级线程负责，不走本 CLI）。
"""
from __future__ import annotations

import argparse
import signal
import sys
import threading
from typing import Sequence

from .config import settings
from .runtime.jobs import create_redis_job_store
from .runtime.worker import JobWorker


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.worker",
        description="家电医生持久化诊断 Worker（Redis Streams 消费组）",
    )
    parser.add_argument("--queue", default=None, help=f"队列名（默认 {settings.job_queue_name}）")
    parser.add_argument("--group", default=None, help=f"消费组名（默认 {settings.job_consumer_group}）")
    parser.add_argument("--consumer-name", default=None, help="消费名（默认 JOB_CONSUMER_NAME 或 hostname-pid）")
    parser.add_argument("--concurrency", type=int, default=None, help="消费线程数（默认 JOB_WORKER_CONCURRENCY）")
    parser.add_argument("--once", action="store_true", help="只执行一轮 run_once 后退出")
    parser.add_argument("--max-jobs", type=int, default=0, help="处理 N 个任务后退出（0=不限）")
    return parser


def _install_signal_handlers(stop_event: threading.Event) -> None:
    def _handle(_signum: int, _frame: object) -> None:
        stop_event.set()

    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is None:
            continue
        try:
            signal.signal(sig, _handle)
        except (ValueError, OSError):  # 非主线程/Windows 受限场景忽略
            pass


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        store = create_redis_job_store(queue_name=args.queue, group_name=args.group)
    except Exception as exc:  # noqa: BLE001 - CLI 顶层统一输出可读错误
        print(f"[worker] 启动失败：无法连接 Redis 或未配置 REDIS_URL：{exc}", file=sys.stderr)
        return 2

    concurrency = args.concurrency if args.concurrency is not None else settings.job_worker_concurrency
    concurrency = max(1, int(concurrency))
    base_name = args.consumer_name or settings.job_consumer_name or None

    def make_worker(index: int) -> JobWorker:
        name = base_name or f"worker-{index + 1}"
        if concurrency > 1 and base_name:
            name = f"{base_name}-{index + 1}"
        return JobWorker(store, consumer_name=name, queue_name=args.queue)

    if args.once:
        worker = make_worker(0)
        handled = worker.run_once()
        print(f"[worker] once handled={bool(handled)} backend={store.backend} queue={worker.queue_name}")
        return 0

    stop_event = threading.Event()
    _install_signal_handlers(stop_event)
    workers = [make_worker(i) for i in range(concurrency)]

    def run_worker(worker: JobWorker) -> None:
        while not stop_event.is_set():
            if args.max_jobs and worker.processed_count >= args.max_jobs:
                stop_event.set()
                return
            try:
                handled = worker.run_once()
            except Exception:  # noqa: BLE001 - 常驻循环不退出
                handled = False
            if args.max_jobs and worker.processed_count >= args.max_jobs:
                stop_event.set()
                return
            if not handled:
                stop_event.wait(min(0.5, max(0.05, worker.poll_block_ms / 2000.0)))

    threads = [
        threading.Thread(target=run_worker, args=(worker,), name=f"job-worker-{i + 1}", daemon=False)
        for i, worker in enumerate(workers)
    ]
    for thread in threads:
        thread.start()
    try:
        for thread in threads:
            while thread.is_alive():
                thread.join(timeout=0.5)
    except KeyboardInterrupt:
        stop_event.set()
        for thread in threads:
            thread.join(timeout=5.0)
    return 0


if __name__ == "__main__":  # pragma: no cover - CLI 入口
    raise SystemExit(main())
