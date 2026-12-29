import json

import httpx
import pytest

from video_report_agent.report_eval.direct import run


@pytest.mark.parametrize("reason", ["stop", "length"])
def test_once(tmp_path, reason):
    src = tmp_path / "transcript.md"
    src.write_text("[unit-000001 | 0.000–1.000s] 下雨了。")
    dest = tmp_path / "run"
    grid = tmp_path / "grid.jpg"
    grid.write_bytes(b"\xff\xd8\xff")

    calls = []

    def respond(request):
        calls.append(request.method)
        payload = json.loads(request.content)
        assert len(payload["messages"][0]["content"]) == 2
        return httpx.Response(
            200,
            json=dict(
                id="abc",
                model="deepseek-flash",
                usage=dict(prompt_tokens=30, prompt_cache_hit_tokens=10, completion_tokens=15),
                choices=[
                    dict(
                        finish_reason=reason,
                        message=dict(
                            content='<h1>天气</h1><p data-source-units="unit-000001">下雨了。</p>'
                        ),
                    )
                ],
            ),
        )

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        if reason == "stop":
            run(src, dest, grid, client)
        else:
            with pytest.raises(ValueError, match="未正常结束"):
                run(src, dest, grid, client)
        assert calls == ["POST"]
        assert (dest / "report.html").exists() == (reason == "stop")
        assert json.loads((dest / "receipt.json").read_text())["usage"]["cached_input_tokens"] == 10
        with pytest.raises(FileExistsError):
            run(src, dest, None, client)
        assert calls == ["POST"]


@pytest.mark.parametrize("key", [None, "", "dummy\n", "dummy ", "密"])
def test_invalid_header(key):
    from video_report_agent.report_eval.direct import auth_headers

    with pytest.raises(ValueError, match="^请检查 API 密钥格式$"):
        auth_headers(key)
