import pytest

from video_report_agent.report_eval.paired import calibration, check_probes, reconcile


def test_balance():
    assert calibration(
        [("A", "A", "B"), ("平", "平", "平"), ("弃", "弃", "弃"), ("B", "A", "A"), ("A", "B", "A")]
    ) == dict(total=5, consistent=4, exact=3, human_decisive=3, comparable=2, matched=1)
    with pytest.raises(ValueError):
        reconcile("A", "")


def test_grounding():
    html = "<p>约三毫米</p><script>九毫米</script>"
    facts = ["尺寸约三毫米"]
    assert check_probes(html, facts, '[["命中","约三毫米"],4]')["hits"] == 1
    for raw in ['[["命中","九毫米"],4]', '[["错误",""],3]', '[["遗漏",""],true]', "[4]"]:
        with pytest.raises(ValueError):
            check_probes(html, facts, raw)


def test_main_and_block_boundaries():
    from video_report_agent.report_eval.paired import plain

    doc = "<header>路线</header><main><p>甲</p><p>乙</p></main><footer>模型</footer>"
    assert plain(doc) == "甲\n乙"
    with pytest.raises(ValueError):
        check_probes(doc, ["合并"], '[["命中","甲乙"],5]')


def test_rhythm():
    from video_report_agent.report_eval.paired import rhythm

    result = rhythm("<p>我说。我想。我看。</p><p>解释原因。</p>")
    assert result["paragraphs"] == 2 and result["fragment_runs"] == 1
    assert result["repeated_first_person"] == 1


def test_rhythm_skips_footer():
    from video_report_agent.report_eval.paired import rhythm

    r = rhythm("<main><p>正文。</p></main><footer><p>我。我。我。</p></footer>")
    assert r["paragraphs"] == 1 and r["repeated_first_person"] == 0 and r["fragment_runs"] == 0


def test_omitted_fact_cannot_silently_discard_a_quote():
    with pytest.raises(ValueError, match="遗漏"):
        check_probes("<p>约三毫米</p>", ["尺寸约三毫米"], '[["遗漏","约三毫米"],4]')
