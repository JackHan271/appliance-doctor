from app.bm25 import BM25, rrf, rrf_weighted, tokenize


def test_tokenize_keeps_english_tokens_and_chinese_bigrams():
    tokens = tokenize("海尔 E1 传感器")
    assert "e1" in tokens
    assert "传感器" not in tokens
    assert "传感" in tokens
    assert "感器" in tokens


def test_bm25_ranks_matching_document_first():
    corpus = [
        "冷藏室传感器故障，显示 E1",
        "冰箱门封条老化会导致漏风",
        "排水孔堵塞会引起积水",
    ]
    bm = BM25(corpus)
    hits = bm.search("E1 传感器故障")
    assert hits
    assert hits[0][0] == 0
    assert hits[0][1] > 0


def test_bm25_empty_query_and_corpus():
    assert BM25([]).search("E1") == []
    assert BM25(["海尔冰箱"]).search("   ") == []


def test_rrf_prefers_consistent_top_rank():
    fused = rrf([[0, 1, 2], [1, 0, 3]])
    assert fused[0] == 0
    assert set(fused) == {0, 1, 2, 3}


def test_rrf_weighted_respects_weights():
    fused = rrf_weighted([([1, 2], 1.0), ([2, 3], 5.0)])
    assert fused == [2, 3, 1]
