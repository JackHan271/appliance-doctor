from app.context import (
    budget_report,
    compact,
    estimate_tokens,
    format_turns,
    needs_compaction,
    split_for_compaction,
)


def test_estimate_tokens_handles_empty_and_non_empty():
    assert estimate_tokens("") == 0
    assert estimate_tokens("冰箱不制冷") >= 5
    assert estimate_tokens("E1 sensor fault") > 0


def test_format_turns_and_split_for_compaction():
    history = [{"q": f"q{i}", "a": f"a{i}"} for i in range(5)]
    text = format_turns(history[:2])
    assert "问：q0" in text and "答：a0" in text
    old, recent = split_for_compaction(history)
    assert len(old) == 2
    assert len(recent) == 3


def test_needs_compaction_and_budget_report():
    assert needs_compaction([]) is False
    assert needs_compaction([{"q": "q", "a": "a"}] * 5) is True
    report = budget_report({"a": "冰箱", "b": "E1"})
    assert report["total"] > 0
    assert report["budget"] > 0


def test_compact_folds_old_turns_and_keeps_recent():
    history = [{"q": f"q{i}", "a": f"a{i}"} for i in range(5)]
    summary, recent = compact("旧摘要", history, lambda text: "新摘要")
    assert summary == "新摘要"
    assert recent == history[-3:]


def test_compact_keeps_original_history_when_summarize_fails():
    history = [{"q": f"q{i}", "a": f"a{i}"} for i in range(5)]

    def fail(_text: str) -> str:
        raise RuntimeError("llm unavailable")

    summary, recent = compact("旧摘要", history, fail)
    assert summary == "旧摘要"
    assert recent == history
