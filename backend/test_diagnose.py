"""多轮诊断端到端测试：新对话 → 收到追问 → 自动回答 → 直到 done。

用 Python 标准库请求，UTF-8 正确解码，避开 PowerShell 的 GBK 乱码问题。
用法（backend 目录、已激活 venv、uvicorn 已在跑）：
    python test_diagnose.py
"""
import json
import sys
import urllib.request

sys.stdout.reconfigure(encoding="utf-8")  # 保证中文正常打印

BASE = "http://127.0.0.1:8000"
_AUTH_TOKEN: str | None = None


def ensure_auth() -> str:
    """领取游客 JWT（/api/diagnose 需要 Authorization: Bearer）。"""
    global _AUTH_TOKEN
    if _AUTH_TOKEN:
        return _AUTH_TOKEN
    req = urllib.request.Request(
        BASE + "/api/auth/guest",
        data=b"{}",
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    _AUTH_TOKEN = data["access_token"]
    return _AUTH_TOKEN


def post(path: str, payload: dict) -> dict:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        BASE + path,
        data=data,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {ensure_auth()}",
        },
    )
    with urllib.request.urlopen(req, timeout=120) as resp:
        return json.loads(resp.read().decode("utf-8"))


def main() -> None:
    # 1. 模糊提问，触发多轮反问
    r = post(
        "/api/diagnose",
        {"brand": "海尔", "category": "refrigerator", "symptom": "冰箱冷藏室不制冷"},
    )
    print("第1轮:")
    print(json.dumps(r, ensure_ascii=False, indent=2))

    thread_id = r.get("thread_id")
    answers = ["屏幕显示 E1", "门封看起来正常", "已经断电重启过了"]

    # 2. 自动回答追问，直到 status=done（最多 3 轮）
    for i in range(3):
        if r.get("status") != "need_info":
            break
        ans = answers[i] if i < len(answers) else "没有"
        r = post("/api/diagnose", {"thread_id": thread_id, "answer": ans})
        print(f"\n第{i + 2}轮（回答：{ans}）:")
        print(json.dumps(r, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
