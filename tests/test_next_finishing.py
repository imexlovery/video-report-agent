import json
from decimal import Decimal

import httpx
import pytest
from test_next_agent import DRAFT, TEXT, act, session

from video_report_agent.report_runtime.inspection import inspect


@pytest.mark.parametrize("outcome", ["success", "failure", "uncited"])
def test_single_cited_lookup_is_bounded_and_never_replaces_source(tmp_path, monkeypatch, outcome):
    monkeypatch.setenv("OPENAI_API_KEY", "fixture")
    called = []

    def answer(request, *a, **kw):
        payload = json.loads(request.read())
        assert request.url.host == "api.openai.com" and payload["input"] == "天青色"
        assert payload["max_tool_calls"] == 1 and payload["store"] is False
        called.append(1)
        if outcome == "failure":
            return httpx.Response(503, request=request)
        item = dict(type="url_citation", title="颜色词典", url="https://example.invalid/")
        part = dict(
            type="output_text",
            text="不得视作原文",
            annotations=[item] if outcome == "success" else [],
        )
        return httpx.Response(
            200,
            request=request,
            json=dict(
                status="completed",
                model=payload["model"],
                output=[
                    dict(type="web_search_call", status="completed"),
                    dict(type="message", content=[part]),
                ],
                usage=dict(
                    input_tokens=20, output_tokens=10, input_tokens_details={"cached_tokens": 0}
                ),
            ),
        )

    monkeypatch.setattr(httpx.Client, "send", lambda self, request, **kw: answer(request))
    s, calls = session(
        tmp_path,
        [act("lookup", unit="1", term="天青色"), DRAFT],
        terms=True,
        term_search=True,
        budget=3,
    )
    s.run(TEXT)
    assert called == [1] and s.source.transcript == TEXT
    assert "不得视作原文" not in calls[1][0]
    assert ("颜色词典" in calls[1][0]) == (outcome == "success")
    assert len(s.calls) == 3 and s.calls[1]["name"] == "term-search"
    if outcome != "failure":
        assert s.calls[1]["cost"]["web_search_usd"] == Decimal("0.01")
    assert '"action":"lookup"' not in calls[-1][0]


@pytest.mark.parametrize("term,budget", [("天青色", 2), ("凭空构造", 3), ("123456", 4)])
def test_reject_unbound_or_unbudgeted_lookup(tmp_path, monkeypatch, term, budget):
    monkeypatch.setattr(httpx.Client, "send", lambda *a, **kw: pytest.fail("unexpected request"))
    s, calls = session(
        tmp_path,
        [act("lookup", unit="1", term=term), DRAFT],
        terms=True,
        term_search=True,
        budget=budget,
    )
    s.run(TEXT)
    assert len(s.calls) == 2


def test_brief_budget_can_be_repaired(tmp_path):
    long = DRAFT.replace("天青色", "字" * 2401)
    s, calls = session(tmp_path, [long, DRAFT], brief=True)
    s.run(TEXT)
    assert "超过 2400 字" in calls[1][0]


def test_inspect_delivery_with_broken_and_working_layout(tmp_path):
    (tmp_path / "next").mkdir()
    page = tmp_path / "report.html"
    page.write_text("<h1>正常正文</h1>")
    inspect(tmp_path)
    result = json.loads((tmp_path / "next/inspection.json").read_text())
    assert [i["width"] for i in result] == [920, 390]
    page.write_text('<img src="assets/absent.jpg">')
    with pytest.raises(ValueError, match="加载失败"):
        inspect(tmp_path)


@pytest.mark.parametrize("split", [False, True])
def test_upload_checkpoint_before_response_and_scoped_recovery(tmp_path, monkeypatch, split):
    from video_report_agent.report_eval.direct import auth_headers
    from video_report_agent.report_runtime import api, config
    from video_report_agent.report_runtime.original import Original
    from video_report_agent.report_runtime.playback import Movie

    headers = auth_headers("fixture-only")
    movie = tmp_path / "source.mp4"
    movie.write_bytes(b"test")
    part = Original(Movie(movie, 3, 640, 360), True)
    root = tmp_path / "next"
    root.mkdir()
    path = root / "receipt.json"

    def checkpoint():
        body = {"parts": [{"upload": part.upload}]} if split else part.upload
        path.write_text(json.dumps({"playback": {"upload": body}}))

    part.checkpoint = checkpoint
    seen = []

    async def send(client, request, **kw):
        seen.append(request.method)
        return httpx.Response(
            200, request=request, json={"id": "file-test", "bytes": 4, "deleted": True}
        )

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    api._reference(part, headers)
    # Simulate termination before the first response and before any ExitStack callback.
    assert "file-test" in path.read_text() and "fixture-only" not in path.read_text()
    metadata = dict(
        next_runtime=dict(original=True), model_selection=dict(provider=config.RESPONSES)
    )
    monkeypatch.setenv("OPENAI_API_KEY", "other-route")
    api.finish_uploads(tmp_path, metadata)
    assert seen == ["POST"]
    monkeypatch.setenv("OPENAI_API_KEY", "fixture-only")
    api.finish_uploads(tmp_path, metadata)
    api.finish_uploads(tmp_path, metadata)
    assert seen == ["POST", "DELETE"]
    assert "deleted" in path.read_text() and "file-test" not in path.read_text()


def test_cancellation_stops_the_next_request_before_dispatch(tmp_path):
    s, calls = session(tmp_path, [DRAFT], trace_root=tmp_path)
    (tmp_path / "cancel.requested").touch()
    with pytest.raises(ValueError, match="已取消"):
        s.run(TEXT)
    assert not calls


def test_ambiguous_lookup_never_searches_first_matching_unit(tmp_path, monkeypatch):
    from video_report_agent.report_runtime import terms

    monkeypatch.setattr(terms, "search", lambda *a: pytest.fail("ambiguous citation"))
    s, _ = session(tmp_path, [act("lookup", unit="1", term="天青色"), DRAFT],
                   terms=True, term_search=True)
    s.run(TEXT + "\n[unit-1 | 16.000–18.000s] 天青色")
    assert s.stages[0]["status"] == "rejected"
