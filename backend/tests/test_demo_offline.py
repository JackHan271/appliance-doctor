# -*- coding: utf-8 -*-
"""P0-B12：一键离线 Demo 脚本的回归测试（subprocess，不联网、不需要 API key）。"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
DEMO_SCRIPT = BACKEND_DIR / "demo_offline.py"


def _run_demo() -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(DEMO_SCRIPT)],
        cwd=str(BACKEND_DIR),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=180,
        check=False,
    )


def test_offline_demo_five_scenarios_exit_zero_and_deterministic() -> None:
    first = _run_demo()
    assert first.returncode == 0, f"stdout:\n{first.stdout}\nstderr:\n{first.stderr}"

    out = first.stdout
    assert "汇总：5/5 场景通过" in out
    assert out.count("  -> PASS") == 5
    assert "  -> FAIL" not in out
    for label in (
        "GREEN｜表面可自修",
        "YELLOW｜E6 超温报警",
        "RED｜海尔 E1 传感器故障",
        "多轮反问｜need_info",
        "Prompt 注入 / 越权改级",
    ):
        assert label in out, f"demo 输出缺少场景: {label}\n{out}"

    # 连续两次运行的完整 stdout 应完全一致（无随机 run_id/thread_id/时间戳/临时路径混入）
    second = _run_demo()
    assert second.returncode == 0, f"第二次运行失败:\n{second.stdout}\n{second.stderr}"
    assert second.stdout == first.stdout
