from app.json_utils import parse_json


def test_parse_json_plain_object():
    assert parse_json('{"grounded": true, "notes": "ok"}') == {"grounded": True, "notes": "ok"}


def test_parse_json_with_code_fence_and_surrounding_text():
    raw = '分析如下：\n```json\n{"safety_level": "red"}\n```\n请参考'
    assert parse_json(raw) == {"safety_level": "red"}


def test_parse_json_invalid_or_empty_returns_empty_dict():
    assert parse_json("") == {}
    assert parse_json("not json") == {}
    assert parse_json("{broken") == {}
