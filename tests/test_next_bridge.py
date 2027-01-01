import pytest
from next_fixtures import change

from video_report_agent import pipeline, usage
from video_report_agent.report_runtime import config, models, providers, scope
from video_report_agent.storage import Store

URL = "BV1qxn16yEvP"


def source():
    video = "bilibili-" + URL + "-p1"
    return dict(
        version=1,
        video_id=video,
        snapshot=dict(
            video_id=video,
            bvid=URL,
            cid=1,
            title="合成标题",
            description="<测试简介>",
            uploader="示例",
            attribution="Bilibili",
            duration_ms=3000,
            sources={
                "subtitle_track": dict(
                    status="READY",
                    count=1,
                    body=[{"from": 0, "to": 2, "content": "只在转写里出现的文字"}],
                )
            },
        ),
    )


def fake(model, effort, prompt, media, limit):
    assert model == "gpt-6.2-sol" and effort == "high"
    assert "只在转写里出现的文字" in prompt
    return dict(
        model=model,
        status="completed",
        text='<h1>合成标题</h1><p data-source-units="unit-000001">正文</p>',
        subscription=True,
        usage=dict(
            input_tokens=100,
            output_tokens=8,
            total_tokens=108,
            cached_input_tokens=50,
        ),
    )


@pytest.mark.parametrize("hosted", [True, False])
def test_report_and_statistics(tmp_path, monkeypatch, hosted):
    monkeypatch.setenv("VREPORT_OPENAI_API_KEY", "canary-not-persisted")
    monkeypatch.setenv("VREPORT_MODEL", "codex-gpt-6.2-sol")
    monkeypatch.setattr(config, "login", lambda: "test")
    monkeypatch.setattr(providers, "codex", fake)
    monkeypatch.setattr(pipeline, "PiRunner", lambda **kwargs: pytest.fail("Pi invoked"))
    run = pipeline.create_run(
        tmp_path,
        URL,
        runtime_name="next",
        hosted=hosted,
        transcript_mode="auto",
        prepared_source=source(),
    )
    monkeypatch.setenv("VREPORT_MODEL", "gpt-6-luna")
    result = pipeline.generate(run, render_image=False)
    assert result["state"] == "RENDERED", result
    store = Store(tmp_path / "state.sqlite3", initialize=False)
    page = store.html(run.name)
    assert "只在转写里出现的文字" not in page and "对照原文" not in page
    assert "正文" in page and "&lt;测试简介&gt;" in page
    assert "&lt;测试简介&gt;" in (run / "next/report.html").read_text()
    assert page.count("视频简介（展开）") == 1
    assert not (run / "pi.events.jsonl").exists()
    assert "next/receipt.json" in store.documents(run.name)
    stats = usage.execution_statistics(run, result)
    assert stats["models"] == ["gpt-6.2-sol"]
    assert stats["tokens"] == 108 and stats["llm_calls"] == 1
    assert stats["llm_usd_estimate"] is None
    assert stats["model_calls"][0]["message"]["provider"] == "openai-codex"
    assert usage.cached_call_costs(run, result, None)["tokens"] == 108
    assert all(b"canary-not-persisted" not in f.read_bytes() for f in run.rglob("*") if f.is_file())


def test_no_credential_fallback(monkeypatch):
    monkeypatch.setenv("VREPORT_MODEL", "codex-gpt-6.2-sol")
    monkeypatch.setenv("PI_API_KEY", "not-openai")
    monkeypatch.setenv("OPENAI_API_KEY", "do-not-use")
    monkeypatch.setenv("PATH", "")
    with pytest.raises(ValueError):
        config.credential()
    monkeypatch.setenv("PI_PROVIDER", "deepseek")
    monkeypatch.setenv("PI_MODEL", "deepseek-flash")
    monkeypatch.delenv("VREPORT_MODEL", raising=False)
    with pytest.raises(ValueError, match="别名"):
        config.selection()
    with pytest.raises(ValueError):
        config.selection(provider="custom")
    with pytest.raises(ValueError):
        config.settings(public=True, verify=True)


def test_request_error(tmp_path, monkeypatch):
    monkeypatch.setenv("VREPORT_MODEL", "codex-gpt-6.2-sol")
    monkeypatch.setattr(config, "login", lambda: "test")

    def raise_error(*args, **kwargs):
        raise ValueError("invalid response")

    monkeypatch.setattr(providers, "codex", raise_error)
    run = pipeline.create_run(
        tmp_path, URL, runtime_name="next", transcript_mode="auto", prepared_source=source()
    )
    result = pipeline.generate(run, render_image=False)
    assert result["state"] == "FAILED"
    assert result["error_category"] == "EXTERNAL_MODEL_FAILURE"
    assert usage.call_costs(run, result, None)["llm_unpriced_calls"] == 1
    assert not (run / "report.html").exists()


def test_url_copy_edit_persists_both_versions(tmp_path, monkeypatch):
    import json

    monkeypatch.setenv("VREPORT_MODEL", "codex-gpt-6.2-sol")
    monkeypatch.setattr(config, "login", lambda: "test")

    def respond(model, effort, prompt, media, limit):
        if "你是独立中文校订" not in prompt:
            return fake(model, effort, prompt, media, limit)
        assert "只在转写里出现的文字" not in prompt
        key = next(iter(json.loads(prompt.splitlines()[-1])))
        return dict(
            model=model,
            text=json.dumps([[key, "正文", "修订稿"]]),
            status="completed",
            subscription=True,
            usage=dict(input_tokens=50, output_tokens=12),
        )

    monkeypatch.setattr(providers, "codex", respond)
    run = pipeline.create_run(
        tmp_path,
        URL,
        runtime_name="next",
        transcript_mode="auto",
        next_style_edit=True,
        prepared_source=source(),
    )
    status = pipeline.generate(run, render_image=False)
    assert status["state"] == "RENDERED", status
    assert status["style_edit"]["status"] == "applied"
    store = Store(tmp_path / "state.sqlite3", initialize=False)
    docs = store.documents(run.name)
    assert "正文" in docs["next/draft.txt"]
    assert "修订稿" in docs["next/final.txt"] and "修订稿" in store.html(run.name)
    assert usage.execution_statistics(run, status)["llm_calls"] == 2


@pytest.mark.parametrize("status,switch", [(503, True), (429, True), (401, False), (400, False)])
def test_hosted_backup_and_compact_trace(tmp_path, monkeypatch, status, switch):
    import json

    import httpx

    seen = []

    def transport(secret, url, **kw):
        assert secret == "MOCK_CHAT_KEY-private"

        def request(model, effort, prompt, media, limit):
            seen.append(model)
            assert limit == {"primary":37001, "backup":3002}[model]
            if model == "primary":
                raise httpx.HTTPStatusError(
                    "private fixture",
                    request=httpx.Request("POST", url),
                    response=httpx.Response(status),
                )
            return dict(
                text='<h1>合成标题</h1><p data-source-units="unit-000001">正文</p>',
                model=model,
                status="completed",
                usage=dict(input_tokens=100, output_tokens=8, cached_input_tokens=20),
            )

        return request

    monkeypatch.setattr(providers.chat, "chat", transport)
    change(config.CHAT, "primary", max_output_tokens=37001)
    change(config.CHAT, "backup", max_output_tokens=3002)
    spec = config.selection("primary", "default", provider=config.CHAT)
    route = models.Route(
        primary=config.profile(config.CHAT, "primary"),
        fallback=config.profile(config.CHAT, "backup"),
        standby=None,
    )
    with scope.bind(route):
        run = pipeline.create_run(
            tmp_path,
            URL,
            runtime_name="next",
            hosted=True,
            transcript_mode="auto",
            prepared_source=source(),
            model_selection=spec,
            next_fallback=dict(spec, model="backup"),
        )
        result = pipeline.generate(run, render_image=False)
    assert seen == (["primary", "backup"] if switch else ["primary"])
    assert result["state"] == ("RENDERED" if switch else "FAILED")
    assert not list((run / "next").glob("request-*.txt")) and not list(
        (run / "next").glob("answer-*.txt")
    )
    log = (run / "model-attempts.jsonl").read_text()
    assert "private fixture" not in log and "合成标题" not in log
    assert "MOCK_CHAT_KEY-private" not in log
    events = [json.loads(x) for x in log.splitlines()]
    assert events[1]["http_status"] == status and events[-1]["kind"] == "task_result"
    if switch:
        assert (
            events[2]["recovery_action"] == "switch_model" and events[-1]["final_model"] == "backup"
        )
        assert usage.execution_statistics(run, result)["llm_calls"] == 2
        receipt = json.loads((run / "next/receipt.json").read_text())
        assert receipt["stages"][0]["turn"] == 2


def test_nonzero_codex_and_stream_failure(monkeypatch):
    import subprocess
    from types import SimpleNamespace

    import httpx

    from video_report_agent.report_runtime import api, attempts, codex

    monkeypatch.setattr(codex, "login", lambda: "fake")

    def failed(*args, **kwargs):
        return SimpleNamespace(
            returncode=1, stdout='{"type":"turn.failed","error":{"message":"quota"}}'
        )

    monkeypatch.setattr(codex.subprocess, "run", failed)
    result = codex.codex("test", "low", "fixture", [], 200)
    assert result["failure"] == "auth" and result["status"] == "failed"

    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired("fake", 1)

    monkeypatch.setattr(codex.subprocess, "run", timeout)
    with pytest.raises(attempts.InterruptedCall) as error:
        codex.codex("test", "low", "fixture", [], 200)
    assert attempts.failure(error.value, None)["failure_reason"] == "timeout"

    async def empty(client, request, **kw):
        return httpx.Response(200, request=request, content=b"")

    monkeypatch.setattr(httpx.AsyncClient, "send", empty)
    with pytest.raises(attempts.InterruptedCall) as error:
        api.responses("fixture")("test", "default", "fixture", [], 200)
    assert attempts.failure(error.value, None)["failure_reason"] == "interrupted_stream"


def test_streaming_quota_is_not_a_transient_error(monkeypatch):
    import httpx

    from video_report_agent.report_runtime import api, attempts

    response = httpx.Response(
        429,
        request=httpx.Request("POST", "https://example.invalid"),
        stream=httpx.ByteStream(b'{"error":{"code":"insufficient_quota"}}'),
    )

    async def quota(client, request, **kw):
        return response

    monkeypatch.setattr(httpx.AsyncClient, "send", quota)
    with pytest.raises(httpx.HTTPStatusError) as exc:
        api.responses("fixture")("test", "default", "fixture", [], 200)
    assert attempts.failure(exc.value, None)["failure_category"] == "auth_or_quota_failure"


@pytest.mark.parametrize("preview", [False, True])
def test_hosted_screen_text_only(tmp_path, monkeypatch, preview):
    from video_report_agent.report_runtime import media

    monkeypatch.setenv("VREPORT_MODEL", "codex-gpt-6.2-sol")
    monkeypatch.setattr(config, "login", lambda: "test")
    monkeypatch.setattr(media, "ocr_available", lambda: True)
    monkeypatch.setattr(media, "duration", lambda _: 3)
    monkeypatch.setattr(media, "screen_text", lambda _, w: [(w[0]["id"], 1, "读数 38")])

    def movie(source, run):
        path = run / "download/source.mp4"
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(b"fixture")
        return path

    material = source()
    if preview:
        from types import SimpleNamespace

        def preview_video(source, run, metadata, prepared, *, original):
            assert original and metadata["preview"]["duration_ms"] == 3000
            return SimpleNamespace(media_path=movie(source, run))

        material["snapshot"]["preview"] = dict(duration_ms=3000, full_duration_ms=30000)
        monkeypatch.setattr(pipeline, "download_preview", preview_video)
        monkeypatch.setattr(pipeline, "reuse_download", lambda *a, **k: pytest.fail("full cache"))
        monkeypatch.setattr(pipeline, "fetch_video", lambda *a: pytest.fail("full video"))
    else:
        monkeypatch.setattr(pipeline, "fetch_video", movie)
    seen = []

    def writer(model, effort, prompt, parts, limit):
        assert not parts
        seen.append(prompt)
        result = fake(model, effort, prompt, parts, limit)
        if len(seen) == 1:
            result["text"] = '{"action":"ocr","units":["1"]}'
        return result

    monkeypatch.setattr(providers, "codex", writer)
    run = pipeline.create_run(
        tmp_path,
        URL,
        runtime_name="next",
        hosted=True,
        screen_ocr=True,
        transcript_mode="auto",
        prepared_source=material,
    )
    result = pipeline.generate(run, render_image=False)
    assert result["state"] == "RENDERED", result
    assert len(seen) == 2 and "读数 38" in seen[1]
    assert not list((run / "next").glob("request-*"))


def run_with_fallback(tmp_path, material, standby=None):
    spec = config.selection("gpt-6.2-sol", "high", provider=config.RESPONSES)
    route = models.Route(
        primary=config.profile(config.RESPONSES, "gpt-6.2-sol"),
        fallback=config.profile(config.RESPONSES, "gpt-6.1-terra"),
        standby=standby,
    )
    with scope.bind(route):
        run = pipeline.create_run(
            tmp_path,
            URL,
            runtime_name="next",
            hosted=True,
            transcript_mode="auto",
            prepared_source=material,
            model_selection=spec,
            next_fallback=dict(spec, model="gpt-6.1-terra", thinking="medium"),
            next_standby=config.standby_route() if standby else None,
        )
        result = pipeline.generate(run, render_image=False)
    return run, result, route


@pytest.mark.parametrize("budget,fail", [(4, 503), (3, 503), (2, 503), (4, 401)])
def test_explicit_external_text_route(tmp_path, monkeypatch, budget, fail):
    import json

    import httpx

    from video_report_agent.report_runtime import bridge

    monkeypatch.setenv("OPENAI_API_KEY", "fixture-primary")
    standby = models.Profile(
        provider=config.CHAT,
        model="dev/fixture",
        base_url="https://standby.invalid/v1",
        api_key="fixture-special",
        rates=[0, 0, 0, 0],
    )
    monkeypatch.setenv("VREPORT_MAX_CALLS", str(budget))
    sent = []

    def first(secret, **kwargs):
        assert secret == "fixture-primary"

        def response(model, *args):
            sent.append(model)
            raise httpx.HTTPStatusError(
                "offline",
                request=httpx.Request("POST", "https://example.invalid"),
                response=httpx.Response(fail),
            )

        return response

    def post(url, *, json, headers, **kwargs):
        assert url == "https://standby.invalid/v1/chat/completions"
        assert (
            headers.get("Authorization", headers.get("authorization")) == "Bearer fixture-special"
        )
        sent.append(json["model"])
        text = json["messages"][0]["content"]
        assert f"含本轮还可回答 {budget - 2} 次。" in text
        assert ("最后一轮，请直接" in text) == (budget == 3)
        return httpx.Response(
            200,
            request=httpx.Request("POST", url),
            json={
                "model": json["model"],
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": '<h1>示例</h1><p data-source-units="1">事实。</p>'},
                    }
                ],
                "usage": {"prompt_tokens": 30, "completion_tokens": 10, "total_tokens": 40},
            },
        )

    monkeypatch.setattr(providers.api, "responses", first)

    def send(client, request, **kwargs):
        return post(str(request.url), json=json.loads(request.content), headers=request.headers)

    monkeypatch.setattr(httpx.Client, "send", send)
    run, result, route = run_with_fallback(tmp_path, source(), standby)
    expected = ["gpt-6.2-sol", "gpt-6.1-terra", "dev/fixture"]
    assert sent == expected[: 1 if fail == 401 else budget]
    assert (result["state"] == "RENDERED") == (len(sent) == 3)
    if len(sent) == 3:
        assert bridge.calls(run)[-1]["message"]["usage"]["cost"]["total"] == 0
        assert [c["message"]["provider"] for c in bridge.calls(run)] == [
            config.RESPONSES,
            config.RESPONSES,
            config.CHAT,
        ]
    for path in (run / "input.json", run / "next/receipt.json", run / "model-attempts.jsonl"):
        text = path.read_text()
        assert "fixture-special" not in text and "standby.invalid" not in text
    standby.base_url = "https://changed.invalid/v1"
    with scope.bind(route), pytest.raises(bridge.NativeFailure):
        bridge.validate_route(
            Store(tmp_path / "state.sqlite3", initialize=False).run(run.name)["input"]
        )


@pytest.mark.parametrize("name", ["select", "verify", "check", "diagram", "style"])
def test_auxiliary_failure_never_spends_the_writing_reserve(tmp_path, name):
    import httpx

    from video_report_agent.report_runtime import Session

    def unavailable(*args):
        raise httpx.ConnectError("offline")

    s = Session(
        tmp_path, unavailable, "gpt-6-luna", "high", provider=config.RESPONSES,
        hosted=True, trace_root=tmp_path, fallback={"model": "unused"},
        standby={"model": "unused-external"},
    )
    with pytest.raises(httpx.ConnectError):
        s.ask(name, "synthetic")
    assert len(s.calls) == 1 and s.fallback and s.standby


@pytest.mark.parametrize("mode", ["standard", "brief"])
def test_authenticated_captions_keep_prepared_description(tmp_path, monkeypatch, mode):
    monkeypatch.setenv("BILIBILI_SESSDATA", "fixture")
    monkeypatch.setenv("VREPORT_MODEL", "codex-gpt-6.2-sol")
    monkeypatch.setattr(config, "login", lambda: "test")
    monkeypatch.setattr(providers, "codex", fake)
    prepared = source()
    prepared["snapshot"]["sources"] = {"subtitle_track": {"status": "ABSENT", "count": 0}}
    monkeypatch.setattr(pipeline, "fetch_subtitles",
                        lambda *a, **kw: dict(source()["snapshot"], description=""))
    run = pipeline.create_run(tmp_path, URL, runtime_name="next", report_mode=mode,
                              hosted=True, transcript_mode="auto", prepared_source=prepared)
    assert pipeline.generate(run, render_image=False)["state"] == "RENDERED"
    store = Store(tmp_path / "state.sqlite3", initialize=False)
    assert store.run(run.name)["input"]["description"] == "<测试简介>"
    assert "&lt;测试简介&gt;" in store.html(run.name)


def test_isolated_container_preserves_video_protocol_error(tmp_path, monkeypatch):
    import json

    from video_report_agent.report_runtime import container, models, scope

    route = models.Route(primary=config.profile(config.RESPONSES, "gpt-6.3-astra"))
    with scope.bind(route):
        metadata = dict(
            model_selection=dict(provider=config.RESPONSES, model="gpt-6.3-astra", thinking="low"),
            next_runtime=dict(
                strategy="agent",
                original=True,
                public=True,
                original_consent="playback",
                video_execution="client",
                video_transport="websocket",
                terms=False,
                verify=False,
                max_calls=6,
                route_ref=route.reference(),
            ),
            report_mode="standard",
            title="Synthetic",
        )
        run = tmp_path / "run"
        run.mkdir()
        (run / "input.json").write_text(json.dumps(metadata))
        video = run / "source.mp4"
        video.write_bytes(b"fixture")
        monkeypatch.setenv("OPENAI_API_KEY", "test-only")
        monkeypatch.setattr(
            container,
            "launch_command",
            lambda *a, **kw: ["docker", "run", "--name", "video-report-task-" + "0" * 32],
        )
        monkeypatch.setattr(container, "wait_for_cleanup", lambda *a, **kw: None)

        class FakeProc:
            pid = 12345
            returncode = 1

            def communicate(self, data):
                stage = run / ".next-job"
                (stage / "next").mkdir(exist_ok=True)
                (stage / "next/receipt.json").write_text(
                    json.dumps(
                        dict(
                            status="failed",
                            calls=[dict(name="turn-1", failure_category="video_protocol_error")],
                        )
                    )
                )
                (stage / "model-attempts.jsonl").write_text(
                    json.dumps(
                        dict(
                            kind="task_result",
                            success=False,
                            failure_category="video_protocol_error",
                        )
                    )
                    + "\n"
                )
                return b"", b""

        monkeypatch.setattr(container.subprocess, "Popen", lambda *a, **kw: FakeProc())
        monkeypatch.setattr(container, "recover_stage", lambda *a, **kw: None)
        with pytest.raises(container.NativeFailure) as exc:
            container.run_isolated(run, metadata, video)
        assert exc.value.failure_category == "video_protocol_error"
        assert "video_protocol_error" in str(exc.value)
        import shutil

        shutil.rmtree(run / ".next-job")
        (run / "task-supervisor.pid").unlink(missing_ok=True)

        run2 = tmp_path / "run2"
        run2.mkdir()
        (run2 / "input.json").write_text(json.dumps(metadata))
        video2 = run2 / "source.mp4"
        video2.write_bytes(b"fixture")

        class BadMarkerProc:
            pid = 12346
            returncode = 1

            def communicate(self, data):
                (run2 / ".next-job" / "failure-category").write_text("arbitrary secret string")
                return b"", b""

        monkeypatch.setattr(container.subprocess, "Popen", lambda *a, **kw: BadMarkerProc())
        with pytest.raises(container.NativeFailure) as exc2:
            container.run_isolated(run2, metadata, video2)
        assert exc2.value.failure_category is None
        assert "arbitrary" not in str(exc2.value)
        shutil.rmtree(run2 / ".next-job")
        (run2 / "task-supervisor.pid").unlink(missing_ok=True)

        run3 = tmp_path / "run3"
        run3.mkdir()
        (run3 / "input.json").write_text(json.dumps(metadata))
        video3 = run3 / "source.mp4"
        video3.write_bytes(b"fixture")

        class ValidMarkerProc:
            pid = 12347
            returncode = 1

            def communicate(self, data):
                (run3 / ".next-job" / "failure-category").write_text("video_protocol_error")
                return b"", b""

        monkeypatch.setattr(container.subprocess, "Popen", lambda *a, **kw: ValidMarkerProc())
        with pytest.raises(container.NativeFailure) as exc3:
            container.run_isolated(run3, metadata, video3)
        assert exc3.value.failure_category == "video_protocol_error"
        shutil.rmtree(run3 / ".next-job")
        (run3 / "task-supervisor.pid").unlink(missing_ok=True)


def test_recorded_failure_category_guards_recovered_and_symlink(tmp_path):
    import json

    from video_report_agent.report_runtime.attempts import recorded_failure_category

    # Recovered transient error followed by a successful task_result must not be misattributed.
    recovered = tmp_path / "recovered"
    recovered.mkdir()
    (recovered / "model-attempts.jsonl").write_text(
        "\n".join(
            json.dumps(row)
            for row in [
                {"kind": "request_started", "attempt": 1, "agent_role": "main"},
                {
                    "kind": "request_finished",
                    "attempt": 1,
                    "stop_reason": "error",
                    "failure_category": "transient_provider_failure",
                },
                {"kind": "request_started", "attempt": 2, "agent_role": "main"},
                {"kind": "request_finished", "attempt": 2, "stop_reason": "stop"},
                {"kind": "task_result", "success": True, "failure_category": None},
            ]
        )
        + "\n"
    )
    assert recorded_failure_category(recovered) is None

    # A symlinked next/ directory must never be followed.
    target = tmp_path / "outside"
    target.mkdir()
    (target / "receipt.json").write_text(
        json.dumps(
            {
                "status": "failed",
                "calls": [{"name": "turn-1", "failure_category": "video_protocol_error"}],
            }
        )
    )
    linked = tmp_path / "linked"
    linked.mkdir()
    (linked / "next").symlink_to(target)
    assert recorded_failure_category(linked) is None

    # Receipt with earlier failure then auxiliary failure must not blame earlier call.
    last_main_ok = tmp_path / "last_main_ok"
    (last_main_ok / "next").mkdir(parents=True)
    (last_main_ok / "next/receipt.json").write_text(
        json.dumps(
            {
                "status": "failed",
                "calls": [
                    {"name": "turn-1", "failure_category": "transient_provider_failure"},
                    {"name": "turn-2", "status": "ok"},
                    {"name": "style", "failure_category": "output_token_limit"},
                ],
            }
        )
    )
    assert recorded_failure_category(last_main_ok) is None


def test_container_main_writes_allowlisted_failure_marker(tmp_path, monkeypatch):
    import io
    import json

    from video_report_agent.report_runtime import container

    monkeypatch.chdir(tmp_path)
    (tmp_path / "input.json").write_text(json.dumps({}))
    monkeypatch.setattr(container.sys, "stdin", io.StringIO(json.dumps([{}, 9999999999])))

    def fail(root, meta, video):
        (root / "next").mkdir()
        (root / "next/receipt.json").write_text(
            json.dumps(
                dict(
                    status="failed",
                    calls=[dict(name="turn-8-read-3", failure_category="video_protocol_error")],
                )
            )
        )
        raise container.NativeFailure("Next 生成失败（ValueError）")

    monkeypatch.setattr(container, "generate_report", fail)
    assert container.main() == 1
    assert (tmp_path / "failure-category").read_text() == "video_protocol_error"


def test_pipeline_status_preserves_video_protocol_error(tmp_path, monkeypatch):
    from video_report_agent.report_runtime import bridge

    run = pipeline.create_run(
        tmp_path, URL, runtime_name="next", transcript_mode="auto", prepared_source=source()
    )
    monkeypatch.setattr(
        bridge,
        "generate_report",
        lambda *a, **kw: (_ for _ in ()).throw(
            bridge.NativeFailure(
                "Next 隔离任务未正常交付（video_protocol_error）",
                failure_category="video_protocol_error",
            )
        ),
    )
    status = pipeline.generate(run, render_image=False)
    assert status["state"] == "FAILED"
    assert status["error_code"] == "VIDEO_PROTOCOL_ERROR"
    assert status["failure_category"] == "video_protocol_error"
    assert status["error_category"] == "EXTERNAL_MODEL_FAILURE"


def test_pipeline_status_syncs_input_rejected_code(tmp_path, monkeypatch):
    from video_report_agent.report_runtime import bridge

    run = pipeline.create_run(
        tmp_path, URL, runtime_name="next", transcript_mode="auto", prepared_source=source()
    )
    monkeypatch.setattr(
        bridge,
        "generate_report",
        lambda *a, **kw: (_ for _ in ()).throw(
            bridge.NativeFailure(
                "Next 隔离任务未正常交付（input_rejected）",
                failure_category="input_rejected",
            )
        ),
    )
    status = pipeline.generate(run, render_image=False)
    assert status["error_category"] == "INPUT_REJECTED"
    assert status["error_code"] == "INPUT_REJECTED"
    assert status["failure_category"] == "input_rejected"


def test_client_video_protocol_error_flows_end_to_end_to_status(tmp_path, monkeypatch):
    import json

    import httpx

    from video_report_agent.report_runtime import models, playback, scope

    monkeypatch.setenv("OPENAI_API_KEY", "test-only")
    route = models.Route(primary=config.profile(config.RESPONSES, "gpt-6.3-astra"))
    with scope.bind(route):
        run = pipeline.create_run(
            tmp_path,
            URL,
            runtime_name="next",
            hosted=True,
            transcript_mode="auto",
            prepared_source=source(),
        )
        meta = json.loads((run / "input.json").read_text())
        meta["model_selection"] = dict(
            provider=config.RESPONSES, model="gpt-6.3-astra", thinking="low"
        )
        meta["next_runtime"] = dict(
            strategy="agent",
            original=True,
            public=True,
            original_consent="playback",
            video_execution="client",
            video_transport="http",
            terms=False,
            verify=False,
            max_calls=6,
            route_ref=route.reference(),
        )
        (run / "input.json").write_text(json.dumps(meta))
        Store(tmp_path / "state.sqlite3", initialize=False).metadata(run.name, meta)
        video = run / "download/source.mp4"
        video.parent.mkdir(exist_ok=True)
        video.write_bytes(b"fixture")
        from types import SimpleNamespace

        monkeypatch.setattr(
            pipeline,
            "download_original_video",
            lambda *a, **kw: SimpleNamespace(
                media_path=video, title="Synthetic", uploader="Tester", attribution="Bilibili"
            ),
        )
        monkeypatch.setattr(
            playback.Movie, "open", lambda _: playback.Movie(video, 100, 640, 360, 25)
        )

        async def bad_send(client, request, **kw):
            data = dict(
                model="gpt-6.3-astra",
                usage=dict(input_tokens=10, output_tokens=5),
                status="completed",
                output=[
                    dict(
                        type="video_read_call",
                        status="completed",
                        execution="client",
                        call_id="bad",
                        video_id="../../foreign",
                        start_seconds=0,
                        end_seconds=1,
                        modalities=["frames"],
                        frames=dict(fps=1),
                    )
                ],
            )
            return httpx.Response(
                200,
                request=request,
                text="data: " + json.dumps(dict(type="response.completed", response=data)) + "\n\n",
            )

        monkeypatch.setattr(httpx.AsyncClient, "send", bad_send)
        status = pipeline.generate(run, render_image=False)
    assert status["state"] == "FAILED"
    assert status["error_code"] == "VIDEO_PROTOCOL_ERROR"
    assert status["failure_category"] == "video_protocol_error"
    assert status["error_category"] == "EXTERNAL_MODEL_FAILURE"


@pytest.mark.parametrize("clear", [False, True])
def test_foreign_material_or_unintelligible(tmp_path, monkeypatch, clear):
    monkeypatch.setenv("OPENAI_API_KEY", "fixture-primary")
    monkeypatch.setenv("VREPORT_NEXT_STRATEGY", "agent")
    material = source()
    line = "기차는 오전 열 시에 출발합니다." if clear else "哦的啊哦哦的啊嗯啊"
    material["snapshot"]["sources"]["subtitle_track"]["body"][0]["content"] = line
    calls = []

    def respond(model, effort, prompt, media, limit):
        calls.append(prompt)
        assert line in prompt and "TRANSCRIPT_UNINTELLIGIBLE" in prompt
        return dict(
            model=model, status="completed",
            text=('<h1>列车时刻</h1><p data-source-units="unit-000001">列车上午十点出发。</p>'
                  if clear else '{"action":"abort","reason":"TRANSCRIPT_UNINTELLIGIBLE"}'),
            usage=dict(input_tokens=100, output_tokens=8, total_tokens=108),
        )

    monkeypatch.setattr(providers.api, "responses", lambda *args, **kwargs: respond)
    run, result, _ = run_with_fallback(tmp_path, material)
    assert len(calls) == 1, result
    if clear:
        assert result["state"] == "RENDERED", result
        assert "列车上午十点出发" in (run / "report.html").read_text()
    else:
        assert result["state"] == "FAILED", result
        assert result["error_code"] == "TRANSCRIPT_UNINTELLIGIBLE", result
        assert result["error_category"] == "INPUT_REJECTED"
        assert not (run / "report.html").exists()


@pytest.mark.parametrize("missing", [False, True, "deadline", "upload", "responses"])
def test_abort_crosses_isolation_boundary(tmp_path, monkeypatch, missing):
    import io
    import sys

    from video_report_agent.failures import (
        MissingOriginalEvidence,
        RequestDeadline,
        UnintelligibleContent,
    )
    from video_report_agent.report_runtime import container

    (tmp_path / "transcript.md").write_text("合成材料")
    monkeypatch.setattr(container, "validate_route", lambda _: None)
    monkeypatch.setattr(container, "task_settings", lambda _: {})
    monkeypatch.setattr(container, "launch_command", lambda *a, **kw: ["--name", "test"])
    monkeypatch.setattr(
        container, "wait_for_cleanup", lambda run: (run / "task-supervisor.pid").unlink()
    )

    def abort(run, *args):
        if missing in RequestDeadline.phases:
            raise RequestDeadline(missing)
        if missing == "deadline":
            raise RequestDeadline()
        if missing:
            (run / "next").mkdir()
            (run / "next/evidence-draft.txt").write_text("合成草稿")
            (run / "next/answer-1.txt").write_text("不应保留")
            raise MissingOriginalEvidence("画面")
        raise UnintelligibleContent()

    class Process:
        pid = 123

        def communicate(self, data):
            with monkeypatch.context() as child:
                child.chdir(tmp_path / ".next-job")
                child.setattr(sys, "stdin", io.BytesIO(data))
                child.setenv("HOME", str(tmp_path))
                self.returncode = container.main()

    monkeypatch.setattr(container, "generate_report", abort)
    monkeypatch.setattr(container.subprocess, "Popen", lambda *a, **kw: Process())
    error = {
        True: MissingOriginalEvidence,
        False: UnintelligibleContent,
        "deadline": RequestDeadline,
        **dict.fromkeys(RequestDeadline.phases, RequestDeadline),
    }
    with pytest.raises(error[missing]) as exc:
        container.run_isolated(
            tmp_path, {"next_runtime": {}, "model_selection": models.named().selection()}, None
        )
    if missing in RequestDeadline.phases:
        assert exc.value.phase == missing
    assert not (tmp_path / ".next-job").exists()
    if missing is True:
        assert (tmp_path / "next/evidence-draft.txt").read_text() == "合成草稿"
        assert not (tmp_path / "next/answer-1.txt").exists()


@pytest.mark.parametrize("event,category", [
    ([{"type": "error", "code": "server_error"},
      {"type": "response.incomplete", "response": {
          "model": "gpt-6.2-sol", "status": "incomplete",
          "incomplete_details": {"reason": "content_filter"}}}], "output_content_rejected"),
    ([{"type": "response.refusal.done"},
      {"type": "response.failed", "response": {
          "model": "gpt-6.2-sol", "status": "failed", "error": {"code": "server_error"}}}],
     "output_content_rejected"),
    ([{"type": "error", "code": "server_error"},
      {"type": "response.incomplete", "response": {
          "status": "incomplete", "incomplete_details": {"reason": "content_filter"}}}],
     "output_content_rejected"),
    ([{"type": "error", "code": "server_error"},
      {"type": "response.failed", "response": {
          "status": "failed", "error": {"code": "invalid_api_key"}}}],
     "auth_or_quota_failure"),
    ({"type": "response.refusal.done"}, "output_content_rejected"),
    ({"type": "response.content_part.added", "part": {"type": "refusal"}},
     "output_content_rejected"),
    ({"type": "error", "code": "invalid_api_key"}, "auth_or_quota_failure"),
    ({"type": "error", "error": {"code": "content_filter"}}, "input_content_rejected"),
    ({"type": "error", "code": "opaque-private"}, "unknown_provider_failure"),
    ({"type": "response.completed", "response": {
        "status": "completed", "model": "gpt-6.2-sol", "output": [
            {"type": "message", "content": [{"type": "refusal"}]},
            {"type": "message", "content": [{"type": "output_text", "text": "draft"}]},
        ]}}, "output_content_rejected"),
])
def test_refusal_cannot_become_a_draft_or_retry(tmp_path, monkeypatch, event, category):
    import json

    import httpx

    from video_report_agent.report_runtime import Session

    sent = []

    async def send(self, request, **kwargs):
        sent.append(json.loads(request.content)["model"])
        events = event if isinstance(event, list) else [event]
        stream = httpx.ByteStream("".join(f"data: {json.dumps(e)}\n\n" for e in events).encode())
        return httpx.Response(200, request=request, stream=stream)

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    session = Session(
        tmp_path, providers.api.responses("fixture"), "gpt-6.2-sol", "high",
        provider=config.RESPONSES, hosted=True, trace_root=tmp_path,
        fallback=config.selection("gpt-6.1-terra", "low", provider=config.RESPONSES),
    )
    with pytest.raises(ValueError):
        session.ask("write", "synthetic")
    assert sent == ["gpt-6.2-sol"]
    assert session.calls[0]["failure_category"] == category
    assert session.fallback is not None
    assert "opaque-private" not in (tmp_path / "model-attempts.jsonl").read_text()
