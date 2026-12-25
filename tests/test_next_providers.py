"""No network: block all httpx sends and only answer in-memory requests."""

import json
import os

import httpx
import pytest
from test_next_bridge import URL, source
from test_runtime import D, T

from video_report_agent import pipeline, usage
from video_report_agent.report_runtime import build_session, config, providers
from video_report_agent.report_runtime.__main__ import main
from video_report_agent.report_runtime.codex import environment


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    for name in list(os.environ):
        if name.startswith(("VREPORT_", "PI_")):
            monkeypatch.delenv(name)
    for env in ("OPENAI_API_KEY", "VREPORT_CHAT_API_KEY", "DEEPSEEK_API_KEY"):
        monkeypatch.setenv(env, env + "-private")
    monkeypatch.setenv("VREPORT_CHAT_BASE_URL", "https://mock.invalid/gateway/v1")

    def denied(*args, **kwargs):
        pytest.fail("unexpected transport")

    monkeypatch.setattr(httpx.Client, "send", denied)
    monkeypatch.setattr(httpx.AsyncClient, "send", denied)
    monkeypatch.setattr(providers, "codex", denied)
    monkeypatch.setattr(config, "login", denied)


def install(monkeypatch, texts, *, status=200, finish="stop", model=None):
    seq = iter(texts)
    requests = []

    def send(client, request, **kwargs):
        req = request
        requests.append(req)
        assert kwargs.get("follow_redirects") is not True
        if status != 200:
            return httpx.Response(status, request=req, json={"error": "redacted"})
        payload = json.loads(req.content)
        actual = model or payload["model"]
        text = next(seq)
        if req.url.path.endswith("responses"):
            data = dict(
                model=actual,
                status="completed" if finish == "stop" else "incomplete",
                output=[dict(type="message", content=[dict(type="output_text", text=text)])],
                usage=dict(
                    input_tokens=100,
                    input_tokens_details=dict(
                        cached_tokens=50,
                        cache_write_tokens=40,
                        cache_write_tokens_details=dict(ttl_30m_tokens=40),
                    ),
                    output_tokens=8,
                    total_tokens=108,
                ),
            )
            event = dict(type="response." + data["status"], response=data)
            return httpx.Response(200, request=req, text="data: " + json.dumps(event) + "\n\n")
        u = dict(
            prompt_tokens=100,
            completion_tokens=8,
            completion_tokens_details=dict(reasoning_tokens=3),
        )
        if req.url.host == "api.deepseek.com":
            u.update(prompt_cache_hit_tokens=50, prompt_cache_miss_tokens=50)
        else:
            u.update(prompt_tokens_details=dict(cached_tokens=50))
        if payload.get("stream"):
            events = [
                dict(model=actual, choices=[dict(delta=dict(reasoning_content="hidden"))]),
                dict(choices=[dict(delta=dict(content=text), finish_reason=finish)]),
                dict(choices=[], usage=u),
            ]
            body = "".join("data: " + json.dumps(row) + "\n\n" for row in events)
            return httpx.Response(
                200,
                request=req,
                text=body + "data: [DONE]\n\n",
                headers={"Content-Type": "text/event-stream"},
            )
        return httpx.Response(
            200,
            request=req,
            json=dict(
                model=actual,
                usage=u,
                choices=[
                    dict(
                        finish_reason=finish, message=dict(content=text, reasoning_content="hidden")
                    )
                ],
            ),
        )

    async def async_send(*args, **kwargs):
        return send(*args, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "send", async_send)
    monkeypatch.setattr(httpx.Client, "send", send)
    return requests


@pytest.mark.parametrize(
    "provider,model,host,key",
    [
        ("openai-responses", "gpt-6.2-sol", "api.openai.com", "OPENAI_API_KEY"),
        ("openai-chat", "org/long-chat", "mock.invalid", "VREPORT_CHAT_API_KEY"),
        ("deepseek", "deepseek-flash", "api.deepseek.com", "DEEPSEEK_API_KEY"),
    ],
)
def test_full_pipeline(tmp_path, monkeypatch, provider, model, host, key):
    monkeypatch.setenv("VREPORT_NEXT_STRATEGY", "workflow")
    requests = install(monkeypatch, ['["unit-000001"]', "bad", D])
    spec = config.selection(provider=provider, model=model)
    run = pipeline.create_run(
        tmp_path,
        URL,
        runtime_name="next",
        hosted=True,
        term_correction=True,
        model_selection=spec,
        transcript_mode="auto",
        prepared_source=source(),
    )
    monkeypatch.setenv("VREPORT_PROVIDER", "openai-codex")
    result = pipeline.generate(run, render_image=False)
    assert result["state"] == "RENDERED", result
    assert len(requests) == 3
    for req in requests:
        assert req.url.host == host and req.headers["authorization"] == "Bearer " + key + "-private"
    bodies = [json.loads(r.content) for r in requests]
    if provider == config.RESPONSES:
        assert bodies[0]["input"][0]["content"][0] == bodies[-1]["input"][0]["content"][0]
        assert bodies[0]["prompt_cache_options"]["mode"] == "explicit"
        assert bodies[0]["reasoning"] == {"effort": "high"}
    else:
        assert requests[0].url.path.endswith("/chat/completions")
        expected = {"model", "messages", "max_tokens"}
        if provider == config.CHAT:
            expected.update(("stream", "stream_options"))
        assert set(bodies[0]) == expected
        assert bodies[0]["max_tokens"] == 900
    receipt = json.loads((run / "next/receipt.json").read_text())
    assert [c["name"] for c in receipt["calls"]] == ["select", "write", "repair"]
    assert receipt["provider"] == provider and receipt["billing"] == "api"
    if provider == config.CHAT:
        assert all(c["response_stream"]["phase"] == "done" for c in receipt["calls"])
    stats = usage.execution_statistics(run, result)
    assert stats["llm_calls"] == 3 and stats["tokens"] == 324
    assert all(
        c["message"]["provider"] == provider and c["message"]["usage"]["cacheRead"] == 50
        for c in stats["model_calls"]
    )
    if provider == config.DEEPSEEK:
        assert round(stats["llm_usd_estimate"], 9) in (0.00003735, 0.0000747)
    else:
        assert stats["llm_usd_estimate"] == (
            pytest.approx(0.000615) if provider == config.RESPONSES else None
        )
    for path in run.rglob("*"):
        if path.is_file():
            assert (key + "-private").encode() not in path.read_bytes()
    assert "hidden" not in (run / "next/draft.txt").read_text()


@pytest.mark.parametrize("provider", [config.CHAT, config.DEEPSEEK, config.RESPONSES, config.CODEX])
def test_one_writer(tmp_path, monkeypatch, provider):
    requests = install(monkeypatch, [D])

    def fake(*args):
        return dict(
            status="completed",
            model="gpt-6.2-sol",
            text=D,
            subscription=True,
            usage=dict(input_tokens=100, cached_input_tokens=50, output_tokens=8),
        )

    monkeypatch.setattr(providers, "codex", fake)
    session = build_session(
        tmp_path / "out", config.selection(provider=provider, model="gpt-6.2-sol")
    )
    article = session.run(T)
    assert article.bindings == 1 and (session.output / "draft.txt").read_text() == D
    assert len(requests) == int(provider != config.CODEX)
    call = session.calls[0]
    assert ("api_equivalent" in call) == (provider == config.CODEX)
    assert ("cost" in call) == (provider == config.RESPONSES)


@pytest.mark.parametrize(
    "provider,level,expected",
    [
        ("deepseek", "none", {"thinking": {"type": "disabled"}}),
        ("deepseek", "high", {"thinking": {"type": "enabled"}, "reasoning_effort": "high"}),
        ("openai-chat", "low", {"reasoning_effort": "low"}),
    ],
)
def test_thinking(monkeypatch, tmp_path, provider, level, expected):
    requests = install(monkeypatch, [D])
    monkeypatch.setenv("VREPORT_CHAT_TOKEN_FIELD", "max_completion_tokens")
    spec = config.selection(model="custom", provider=provider, thinking=level)
    build_session(tmp_path / "out", spec).run(T)
    sent = json.loads(requests[0].content)
    assert {k: sent[k] for k in ("thinking", "reasoning_effort") if k in sent} == expected
    assert sent["max_tokens" if provider == "deepseek" else "max_completion_tokens"] == 6000


@pytest.mark.parametrize(
    "model,field,brief,cap,limit",
    [
        ("gpt-6.2-sol", "max_completion_tokens", False, None, 64000),
        ("gpt-6.2-sol", "max_completion_tokens", True, None, 6000),
        ("gpt-6.2-sol", "max_tokens", False, None, 64000),
        ("gateway/gpt-6.2-sol", "max_completion_tokens", False, 32000, 32000),
        ("gpt-6.1-terra", "max_tokens", False, None, 16000),
        ("gpt-6.2-sol", "max_tokens", False, 8192, 8192),
        ("deepseek-v4.1-flash-1214", "max_tokens", False, None, 64000),
        ("deepseek-v4.1-flash", "max_completion_tokens", False, None, 64000),
        ("deepseek-v4.1-flash-1214", "max_tokens", True, None, 6000),
        ("deepseek-v4.1-flash", "max_tokens", False, 32000, 32000),
    ],
)
def test_chat_writer_budget(monkeypatch, tmp_path, model, field, brief, cap, limit):
    requests = install(monkeypatch, [D])
    monkeypatch.setenv("VREPORT_CHAT_TOKEN_FIELD", field)
    if cap:
        metadata = {model: {"max_output": cap}}
        monkeypatch.setenv("VREPORT_CHAT_METADATA", json.dumps(metadata))
    spec = config.selection(model, "high", provider=config.CHAT)
    session = build_session(tmp_path / "out", spec, brief=brief, strategy="agent")
    session.run(T)
    sent = json.loads(requests[0].content)
    assert sent[field] == limit
    assert sent["reasoning_effort"] == "high"


@pytest.mark.parametrize("key", ["fixture-key", "gateway-token", "placeholder"])
def test_http_chat_uses_configured_key_at_explicit_endpoint(monkeypatch, tmp_path, key):
    from video_report_agent.report_runtime.container import task_settings

    base = "http://gateway.invalid:8053/v1"
    monkeypatch.setenv("VREPORT_CHAT_BASE_URL", base)
    monkeypatch.setenv("VREPORT_CHAT_API_KEY", key)
    with pytest.raises(ValueError):
        config.credential(config.CHAT)
    monkeypatch.setenv("VREPORT_CHAT_HTTP_BASE_URL", base)
    assert config.chat_url() == base + "/chat/completions"
    settings = task_settings(dict(model_selection={"provider": config.CHAT}, next_runtime={}))
    assert settings["VREPORT_CHAT_HTTP_BASE_URL"] == base
    requests = install(monkeypatch, [D])
    spec = config.selection("custom", provider=config.CHAT)
    build_session(tmp_path / "out", spec).run(T)
    assert str(requests[0].url) == base + "/chat/completions"
    assert requests[0].headers["Authorization"] == "Bearer " + key
    monkeypatch.setenv("VREPORT_CHAT_BASE_URL", base + "/other")
    with pytest.raises(ValueError):
        config.credential(config.CHAT)


@pytest.mark.parametrize(
    "provider,variable",
    [
        ("deepseek", "DEEPSEEK_API_KEY"),
        ("openai-responses", "OPENAI_API_KEY"),
        ("openai-chat", "VREPORT_CHAT_API_KEY"),
    ],
)
def test_no_credential_fallback(monkeypatch, tmp_path, provider, variable):
    monkeypatch.delenv(variable)
    with pytest.raises(ValueError, match=variable):
        build_session(tmp_path / "out", config.selection("any", provider=provider))


@pytest.mark.parametrize("status", [401, 429, 500, 307])
def test_one_attempt_only(tmp_path, monkeypatch, status):
    req = install(monkeypatch, [], status=status)
    session = build_session(tmp_path / "out", config.selection("other", provider=config.CHAT))
    with pytest.raises(httpx.HTTPError):
        session.run(T, repair=True)
    assert len(req) == 1 and not (session.output / "report.html").exists()
    assert session.calls[0]["status"] == "failed"


def test_reject_partial_and_record_cost(monkeypatch, tmp_path):
    req = install(monkeypatch, [D], finish="length")
    session = build_session(tmp_path / "out", config.selection(provider=config.RESPONSES))
    with pytest.raises(ValueError):
        session.run(T, repair=True)
    assert session.calls[0]["cost"] and len(req) == 1


def test_reject_route_drift(tmp_path, monkeypatch):
    run = pipeline.create_run(
        tmp_path,
        URL,
        runtime_name="next",
        transcript_mode="auto",
        model_selection=config.selection("x", provider=config.CHAT),
        prepared_source=source(),
    )
    monkeypatch.setenv("VREPORT_CHAT_BASE_URL", "https://another.invalid")
    assert pipeline.generate(run, render_image=False)["state"] == "FAILED"


@pytest.mark.parametrize(
    "base",
    [
        "",
        "https://user:pass@example.org",
        "http://example.org",
        "https://example.com/v1?key=abc",
        "https://example.com/#x",
    ],
)
def test_reject_bad_endpoints(monkeypatch, base):
    monkeypatch.setenv("VREPORT_CHAT_BASE_URL", base)
    with pytest.raises(ValueError):
        config.credential(config.CHAT)


def test_validation_and_doctor(tmp_path, capsys):
    assert not {"OPENAI_API_KEY", "DEEPSEEK_API_KEY", "VREPORT_CHAT_API_KEY"} & environment().keys()
    main(["--doctor", "--provider", "openai-chat", "--model", "custom"])
    output = json.loads(capsys.readouterr().out)
    assert output["credential_source"] == "VREPORT_CHAT_API_KEY"
    assert not output["network_checked"] and output["billing"] == "api"
    with pytest.raises(ValueError):
        build_session(tmp_path, config.selection(config.ASTRA, provider=config.CHAT), native=True)
    with pytest.raises(ValueError):
        config.selection(provider="unconfigured")


def test_no_implicit_provider(tmp_path, monkeypatch):
    with pytest.raises(ValueError, match="VREPORT_PROVIDER"):
        config.selection()
    monkeypatch.setenv("VREPORT_PROVIDER", "deepseek")
    monkeypatch.setenv("VREPORT_MODEL", "deepseek-flash")
    assert config.selection()["provider"] == "deepseek"
    assert config.selection("gpt-6.2-sol", "low", provider=config.CODEX)["provider"] == config.CODEX


def test_chat_counters_ignore_missing_cache():
    from video_report_agent.report_runtime.accounting import counts
    from video_report_agent.report_runtime.chat import usage

    u = usage(
        dict(
            prompt_tokens=21,
            completion_tokens=7,
            completion_tokens_details=dict(reasoning_tokens=3),
        )
    )
    assert u["reasoning_output_tokens"] == 3
    assert counts(u) == dict(inputTotal=21, output=7, totalTokens=28)
    assert not counts(None)
    assert "cached_input_tokens" not in usage(
        dict(
            prompt_tokens=11,
            completion_tokens=2,
            prompt_cache_hit_tokens=10,
            prompt_cache_miss_tokens=3,
        )
    )


def test_chat_truncation_no_rewrite(monkeypatch, tmp_path):
    requests = install(monkeypatch, [D], finish="length")
    s = build_session(tmp_path / "chat", config.selection("custom", provider=config.CHAT))
    with pytest.raises(ValueError):
        s.run(T, repair=True)
    assert len(requests) == 1 and not (s.output / "report.html").exists()
    assert s.calls[0]["usage"]["output_tokens"] == 8
    assert s.calls[0]["failure_reason"] == "length"
    assert s.calls[0]["failure_category"] == "output_token_limit"


def test_gemini_truncation(monkeypatch, tmp_path):
    monkeypatch.setenv("GEMINI_API_KEY", "fixture")

    def send(client, request, **kwargs):
        return httpx.Response(
            200,
            request=request,
            json={
                "candidates": [{"finishReason": "MAX_TOKENS"}],
            },
        )

    monkeypatch.setattr(httpx.Client, "send", send)
    s = build_session(tmp_path / "gemini", config.selection(provider=config.GEMINI))
    with pytest.raises(ValueError):
        s.run(T)
    assert s.calls[0]["failure_reason"] == "MAX_TOKENS"
    assert s.calls[0]["failure_category"] == "output_token_limit"


def test_mock_native_responses(tmp_path, monkeypatch):
    from video_report_agent.report_runtime import media

    requests = install(monkeypatch, [D])
    monkeypatch.setattr(media, "duration", lambda _: 5)
    monkeypatch.setattr(
        media, "clips", lambda *args: [dict(type="input_audio", audio_url="fixture")]
    )
    s = build_session(
        tmp_path / "raw",
        config.selection(config.ASTRA, "low", provider=config.RESPONSES),
        native=True,
    )
    s.run(None, video=tmp_path / "input", plugins=[media.direct_video()])
    content = json.loads(requests[0].content)["input"][0]["content"]
    assert content[-1] == dict(type="input_audio", audio_url="fixture")
    assert T not in content[0]["text"]


def test_cli_and_explicit_provider_override(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("VREPORT_PROVIDER", config.CODEX)
    req = install(monkeypatch, [D])
    src = tmp_path / "source.md"
    src.write_text(T)
    main(
        [
            "--provider",
            config.CHAT,
            "--model",
            "other",
            "--thinking",
            "default",
            "--transcript",
            str(src),
            "--output",
            str(tmp_path / "out"),
        ]
    )
    result = json.loads(capsys.readouterr().out)
    assert result["billing"] == "api" and result["estimated_usd"] is None
    assert len(req) == 1 and req[0].url.host == "mock.invalid"


def test_malformed_model_does_not_break_recovery(monkeypatch, tmp_path):
    install(monkeypatch, [D], model={"bad": "value"})
    run = pipeline.create_run(
        tmp_path,
        URL,
        runtime_name="next",
        transcript_mode="auto",
        model_selection=config.selection("custom", provider=config.CHAT),
        prepared_source=source(),
    )
    result = pipeline.generate(run, render_image=False)
    assert result["state"] == "FAILED"
    path = run / "next/receipt.json"
    data = json.loads(path.read_text())
    data["calls"][0]["model"] = {"bad": "value"}
    path.write_text(json.dumps(data))
    assert usage.execution_statistics(run, result)["models"] == ["custom"]


def test_reject_mislabelled_receipt(tmp_path, monkeypatch):
    monkeypatch.setattr(
        providers,
        "codex",
        lambda *a: dict(model="gpt-6.2-sol", text=D, usage=None, status="completed"),
    )
    session = build_session(tmp_path / "out", config.selection(provider=config.CODEX))
    with pytest.raises(ValueError, match="计费渠道"):
        session.run(T)


@pytest.mark.parametrize(
    "provider,model",
    [
        ("openai-responses", config.ASTRA),
        ("openai-chat", "org/test"),
        ("deepseek", "deepseek-flash"),
    ],
)
def test_queued_agent_controls_turns_and_billing(tmp_path, monkeypatch, provider, model):
    requests = install(monkeypatch, ['{"action":"review"}\n' + D, '{"action":"submit"}'])
    run = pipeline.create_run(
        tmp_path,
        URL,
        runtime_name="next",
        hosted=True,
        model_selection=config.selection(provider=provider, model=model),
        transcript_mode="auto",
        prepared_source=source(),
    )
    monkeypatch.setenv("VREPORT_NEXT_STRATEGY", "workflow")
    result = pipeline.generate(run, render_image=False)
    assert result["state"] == "RENDERED"
    receipt = json.loads((run / "next/receipt.json").read_text())
    assert receipt["strategy"] == "agent"
    assert receipt["indexed"] is True
    assert [r["name"] for r in receipt["stages"]] == ["review", "submit"]
    assert len(requests) == usage.execution_statistics(run, result)["llm_calls"] == 2
    assert "只在转写里出现的文字" not in (run / "report.html").read_text()
    if provider == config.RESPONSES:
        inputs = [json.loads(req.content)["input"][0]["content"] for req in requests]
        assert inputs[0][0] == inputs[1][0]
        assert "[1] 只在转写里出现的文字" in inputs[0][0]["text"]
        assert "prompt_cache_breakpoint" in inputs[0][0]
        assert "当前草稿" not in inputs[1][0]["text"]
        assert "当前草稿" in inputs[1][1]["text"]


def test_old_queue_keeps_workflow(tmp_path, monkeypatch):
    from video_report_agent.report_runtime.bridge import generate_report

    requests = install(monkeypatch, ["[]", D])
    monkeypatch.setenv("VREPORT_NEXT_STRATEGY", "agent")
    (tmp_path / "transcript.md").write_text(T)
    metadata = dict(
        model_selection=config.selection(provider=config.DEEPSEEK),
        next_runtime=dict(terms=True, verify=False, max_calls=3, public=False),
        report_mode="standard",
    )
    session = generate_report(tmp_path, metadata)
    assert len(requests) == 2 and session.strategy == "workflow"
    assert not session.indexed
    assert [r["name"] for r in session.calls] == ["select", "write"]


def test_native_cli_has_no_asr_or_transcript(tmp_path, monkeypatch, capsys):
    from video_report_agent.report_runtime import media

    requests = install(monkeypatch, ['{"action":"clip","units":["unit-000001"]}', D])
    monkeypatch.setattr(media, "duration", lambda _: 12)
    monkeypatch.setattr(media, "clips", lambda *a: [dict(type="input_audio", audio_url="demo")])
    main(
        [
            "--native",
            str(tmp_path / "movie"),
            "--provider",
            config.RESPONSES,
            "--model",
            config.ASTRA,
            "--output",
            str(tmp_path / "report"),
        ]
    )
    result = json.loads(capsys.readouterr().out)
    assert result["strategy"] == "agent"
    blocks = [json.loads(req.content)["input"][0]["content"] for req in requests]
    assert len(blocks[0]) == 1 and "无文字转写" in blocks[0][0]["text"]
    assert blocks[1][-1]["type"] == "input_audio"


@pytest.mark.parametrize(
    "case,reason",
    [
        ("ok", None),
        ("eof", "interrupted_stream"),
        ("bad", "malformed_event"),
        ("disconnect", "remote_protocol_error"),
        ("timeout", "read_timeout"),
        ("filter", "output_content_rejected"),
        ("error", "server_error"),
        ("tool", "malformed_event"),
        ("missing_stop", "interrupted_stream"),
        ("error_event", "server_error"),
        ("auth_event", "invalid_api_key"),
        ("choice_error", "server_error"),
        ("refusal", "output_content_rejected"),
        ("text", None),
    ],
)
def test_chat_stream_trace(monkeypatch, tmp_path, case, reason):
    sent = []

    def send(client, request, **kwargs):
        sent.append(json.loads(request.content))
        if case == "disconnect":
            raise httpx.RemoteProtocolError("private")
        if case == "timeout":
            raise httpx.ReadTimeout("private")
        events = [
            {"choices": [{"delta": {"role": "assistant"}}]},
            {"choices": [{"delta": {"reasoning_content": "private"}}]},
            {"choices": [{"delta": {"content": "正"}}]},
            {"choices": [{"delta": {"content": "文"}}]},
        ]
        if case == "choice_error":
            events[-1]["choices"][0]["error"] = {"code": "server_error"}
        if case == "refusal":
            events[-1]["choices"][0]["delta"]["refusal"] = "private"
        if case == "text":
            events[1]["choices"][0]["delta"]["reasoning_content"] = {}
        if case == "tool":
            events.append({"choices": [{"delta": {"tool_calls": [{}]}}]})
        if case != "missing_stop":
            finish = "content_filter" if case == "filter" else "stop"
            events.append({"choices": [{"delta": {}, "finish_reason": finish}]})
        events.append({"choices": [], "usage": {"prompt_tokens": 10, "completion_tokens": 2}})
        if case == "error":
            events.append({"error": {"code": "server_error", "message": "private"}})
        data = ": ping\n\n" + "".join("data: " + json.dumps(e) + "\n\n" for e in events)
        if case == "error_event":
            data += 'event: error\ndata: {"choices":[]}\n\n'
        if case == "auth_event":
            data += 'event: error\ndata: {"error":{"code":"invalid_api_key"}}\n\n'
        if case == "bad":
            data += "data: private\n\n"
        if case != "eof":
            data += "data: [DONE]\n\n"
        return httpx.Response(
            200, request=request, text=data, headers={"Content-Type": "text/event-stream"}
        )

    monkeypatch.setattr(httpx.Client, "send", send)
    (tmp_path / "out").mkdir()
    session = build_session(
        tmp_path / "out", config.selection("custom", provider=config.CHAT), trace_root=tmp_path
    )
    if reason:
        with pytest.raises((ValueError, httpx.TransportError)):
            session._attempt("turn-1", "prompt", [], 100)
    else:
        assert session._attempt("turn-1", "prompt", [], 100) == "正文"
    assert len(sent) == 1
    trace = (tmp_path / "model-attempts.jsonl").read_text()
    assert "private" not in trace
    end = json.loads(trace.splitlines()[-1])
    assert end.get("failure_reason") == reason
    assert end["response_stream"]["headers_received"] == (case not in ("disconnect", "timeout"))
    if not reason:
        assert end["response_stream"]["latency_ms"] >= 0
        expected = "text" if case == "text" else "reasoning"
        assert end["response_stream"]["response_kind"] == expected
    if case in ("error", "bad", "error_event", "filter", "ok"):
        assert session.calls[0]["usage"]["output_tokens"] == 2
    assert sent[0]["stream"] and sent[0]["stream_options"]["include_usage"]


@pytest.mark.parametrize("strategy", ["agent", "workflow"])
def test_operator_output_is_writer_budget(monkeypatch, tmp_path, strategy):
    requests = install(monkeypatch, [D])
    monkeypatch.setenv("VREPORT_CHAT_METADATA", '{"unlisted":{"max_output":48765}}')
    spec = config.selection("unlisted", provider=config.CHAT)
    session = build_session(tmp_path / "out", spec, strategy=strategy)
    session.run(T)
    assert json.loads(requests[0].content)["max_tokens"] == 48765
    assert session.calls[0]["requested_output_limit"] == 48765


@pytest.mark.parametrize(
    "provider,field",
    [
        (config.CHAT, "max_tokens"),
        (config.DEEPSEEK, "max_tokens"),
        (config.RESPONSES, "max_output_tokens"),
    ],
)
def test_model_config_on_wire(monkeypatch, tmp_path, provider, field):
    requests = install(monkeypatch, [D, D])
    policy = dict(
        max_output=49500,
        budgets={"brief": 7654, "check": 3000},
        stage_efforts={"check": "high"},
        inputs=["text", "image"],
    )
    monkeypatch.setenv("VREPORT_MODEL_CONFIG", json.dumps({provider: {"custom": policy}}))
    session = build_session(
        tmp_path / "out",
        config.selection("custom", "high", provider=provider),
        brief=True,
        strategy="agent",
    )
    session.output.mkdir()
    session.ask("turn-1", "draft")
    session.ask("check", "check")
    first, second = [json.loads(req.content) for req in requests]
    assert (first[field], second[field]) == (7654, 3000)
    assert (second.get("reasoning_effort") or second["reasoning"]["effort"]) == "high"
    assert session.supports_images


def test_new_video_model_and_overrides_are_protocol_scoped(monkeypatch):
    video = dict(inputs=["text", "audio", "video"], explicit_cache=True, thinking="medium")
    opt = {
        config.RESPONSES: {
            "custom": video,
            config.ASTRA: dict(inputs=["text"], explicit_cache=False),
        }
    }
    monkeypatch.setenv("VREPORT_MODEL_CONFIG", json.dumps(opt))
    assert config.original_capable(config.RESPONSES, "custom")
    assert config.explicit_cache(config.RESPONSES, "custom")
    assert config.selection("custom", provider=config.RESPONSES)["thinking"] == "medium"
    assert not config.media_capable(config.RESPONSES, config.ASTRA)
    assert not config.explicit_cache(config.RESPONSES, config.ASTRA)
    assert not config.original_capable(config.CHAT, "custom")
    assert config.original_capable(config.CODEX, config.ASTRA)


@pytest.mark.parametrize(
    "options",
    [
        {"budgets": {"typo": 500}},
        {"budgets": {"check": 0}},
        {"inputs": ["image"]},
        {"max_output": True},
        {"reasoning": False, "efforts": ["high"]},
        {"inputs": ["text", "audio"]},
        {"stage_efforts": {"diagram": "unsupported"}},
        {"api_key": "untrusted"},
    ],
)
def test_reject_invalid_model_options(monkeypatch, options):
    monkeypatch.setenv("VREPORT_MODEL_CONFIG", json.dumps({config.CHAT: {"custom": options}}))
    with pytest.raises(ValueError):
        config.selection("custom", provider=config.CHAT)


def test_chat_thinking_stream_and_context(monkeypatch, tmp_path):
    requests = install(monkeypatch, [D])
    options = dict(
        stream=False,
        thinking_format="thinking",
        efforts=["none", "strong"],
        context=11000,
        max_output=57000,
    )
    monkeypatch.setenv("VREPORT_MODEL_CONFIG", json.dumps({config.CHAT: {"custom": options}}))
    s = build_session(tmp_path / "out", config.selection("custom", "none", provider=config.CHAT))
    s.run(T)
    body = json.loads(requests[0].content)
    assert body["thinking"] == {"type": "disabled"}
    assert "stream" not in body and "reasoning_effort" not in body
    assert body["max_tokens"] == s.calls[0]["requested_output_limit"] == 11000


def test_gemini_custom_settings(monkeypatch, tmp_path):
    monkeypatch.setenv("GEMINI_API_KEY", "fixture")
    monkeypatch.setenv("VREPORT_GEMINI_BASE_URL", "https://gemini.invalid/v1")
    monkeypatch.setenv(
        "VREPORT_MODEL_CONFIG",
        '{"gemini":{"custom":{"max_output":44000,"efforts":["strong"],"thinking":"strong"}}}',
    )

    def send(client, request, **kwargs):
        assert str(request.url) == "https://gemini.invalid/v1/models/custom:generateContent"
        assert json.loads(request.content)["generationConfig"] == dict(
            maxOutputTokens=44000, thinkingConfig={"thinkingLevel": "STRONG"}
        )
        return httpx.Response(
            200,
            request=request,
            json={"candidates": [{"content": {"parts": [{"text": D}]}, "finishReason": "STOP"}]},
        )

    monkeypatch.setattr(httpx.Client, "send", send)
    build_session(tmp_path / "out", config.selection("custom", provider=config.GEMINI)).run(T)


def test_worker_settings_and_resume_guard(monkeypatch):
    from video_report_agent.report_runtime import bridge, container

    monkeypatch.setenv("VREPORT_RESPONSES_BASE_URL", "https://proxy.invalid/v1")
    monkeypatch.setenv(
        "VREPORT_MODEL_CONFIG", '{"openai-responses":{"custom":{"max_output":30000}}}'
    )
    spec = config.selection("custom", provider=config.RESPONSES)
    meta = dict(
        model_selection=spec,
        next_runtime=config.settings(provider=config.RESPONSES, model="custom"),
    )
    env = container.task_settings(meta)
    assert env["VREPORT_RESPONSES_BASE_URL"] == "https://proxy.invalid/v1"
    assert "VREPORT_MODEL_CONFIG" in env and "DEEPSEEK_API_KEY" not in env
    assert "proxy.invalid" not in json.dumps(meta)
    bridge.validate_route(meta)
    for key in ["VREPORT_MODEL_CONFIG", "VREPORT_RESPONSES_BASE_URL"]:
        with monkeypatch.context() as patch:
            patch.delenv(key)
            with pytest.raises(bridge.NativeFailure):
                bridge.validate_route(meta)


@pytest.mark.parametrize(
    "policy,expected",
    [
        ({"thinking": "high"}, "high"),
        ({"reasoning": False}, "default"),
        ({"efforts": ["only"]}, "default"),
        ({}, "low"),
    ],
)
def test_standby_resolves_its_own_thinking(monkeypatch, policy, expected):
    monkeypatch.setenv("VREPORT_STANDBY_ENABLED", "1")
    monkeypatch.setenv("VREPORT_STANDBY_MODEL", "other")
    monkeypatch.setenv("VREPORT_STANDBY_BASE_URL", "https://standby.invalid/v1")
    monkeypatch.setenv("VREPORT_STANDBY_API_KEY", "fixture")
    monkeypatch.setenv("VREPORT_STANDBY_MODEL_CONFIG", json.dumps({config.CHAT: {"other": policy}}))
    assert config.standby_route()["thinking"] == expected


def test_omit_records_actual_wire_and_keeps_budget(monkeypatch, tmp_path):
    requests = install(monkeypatch, [D])
    monkeypatch.setenv(
        "VREPORT_MODEL_CONFIG",
        '{"openai-chat":{"custom":{"token_field":"omit","max_output":44000}}}',
    )
    s = build_session(
        tmp_path / "out", config.selection("custom", provider=config.CHAT), strategy="agent"
    )
    s.run(T)
    assert not {"max_tokens", "max_completion_tokens"} & json.loads(requests[0].content).keys()
    assert s.calls[0]["requested_output_limit"] is None
    assert s.calls[0]["output_budget"] == 44000
