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
