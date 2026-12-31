import json
from types import SimpleNamespace

import httpx
import pytest

from video_report_agent.failures import asr_failure
from video_report_agent.ingest import UrlIngestError, download_bilibili_video, validate_bilibili_url
from video_report_agent.paraformer import CloudAsrError, ParaformerBackend


def test_silent_duration_filter_exit(tmp_path, monkeypatch):
    monkeypatch.setattr("video_report_agent.ingest.shutil.which", lambda _: "/bin/yt-dlp")
    with pytest.raises(UrlIngestError) as error:
        download_bilibili_video(
            validate_bilibili_url("BV1aTtb6uE7d"),
            tmp_path,
            runner=lambda *a, **kw: SimpleNamespace(returncode=101, stdout="", stderr=""),
        )
    assert error.value.category == "VIDEO_DURATION_INVALID"
    assert "5 小时" in str(error.value)


@pytest.mark.parametrize(
    "http,code,expected",
    [
        (400, "Arrearage", "ASR_BILLING_UNAVAILABLE"),
        (429, "Throttling", "ASR_RATE_LIMITED"),
        (403, "AccessDenied", "ASR_ACCESS_DENIED"),
        (400, "InvalidParameter", "ASR_SERVICE_ERROR"),
    ],
)
def test_asr_http_diagnostics_are_safe(tmp_path, monkeypatch, http, code, expected):
    monkeypatch.setenv("DASHSCOPE_API_KEY", "sk-secret")
    audio = tmp_path / "audio.wav"
    audio.write_bytes(b"audio")

    def handle(request):
        return httpx.Response(
            http, json={"code": code, "message": "sk-secret https://signed.test/?secret=value"}
        )

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(CloudAsrError) as error:
            ParaformerBackend(client=client)._run(client, audio, "zh")
    assert error.value.http_status == http
    assert error.value.provider_code == code
    assert asr_failure(error.value)[0] == expected
    assert "secret" not in json.dumps(error.value.to_dict())



@pytest.mark.parametrize("stage", ["reuse_download", "transcribe_audio"])
def test_pipeline_persists_public_asr_error(tmp_path, monkeypatch, stage):
    from video_report_agent import pipeline

    monkeypatch.setenv("DASHSCOPE_API_KEY", "fixture-only")
    run = pipeline.create_run(tmp_path, "BV1aTtb6uE7d", asr_backend="paraformer",
                              asr_model="paraformer-v2")
    monkeypatch.setenv("ASR_BACKEND", "mlx")
    calls = []

    def download(source, workspace, **kwargs):
        path = workspace / "download/source.wav"
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(b"fixture")
        return SimpleNamespace(media_path=path, title="示例", uploader="甲", attribution="来源")

    def extract(source, output):
        output.write_bytes(b"fixture")
        return SimpleNamespace(path=output, probe=SimpleNamespace(duration_ms=1000))

    def fail(*args, **kwargs):
        calls.append(kwargs)
        raise CloudAsrError("submit", "HTTP request rejected", http_status=400,
                            provider_code="Arrearage")

    monkeypatch.setattr(pipeline, "download_bilibili_video", download)
    monkeypatch.setattr(pipeline, "extract_audio", extract)
    monkeypatch.setattr(pipeline, stage, fail)
    status = pipeline.generate(run)
    assert len(calls) == 1
    if stage == "transcribe_audio":
        assert calls[0]["backend"] == "paraformer"
        assert calls[0]["model"] == "paraformer-v2"
    assert status['error_code'] == 'ASR_BILLING_UNAVAILABLE'
    assert status['http_status'] == 400
    assert status['provider_code'] == 'Arrearage'
    assert '欠费' in status['error']
    assert json.loads((run / 'asr-error.json').read_text())['provider_code'] == 'Arrearage'


def test_no_valid_speech_has_actionable_message():
    error = CloudAsrError("result", "no fragment", provider_code="SUCCESS_WITH_NO_VALID_FRAGMENT")
    code, message = asr_failure(error)
    assert code == "ASR_NO_VALID_SPEECH"
    assert "未检测到有效人声" in message
    assert "重试" not in message


def test_missing_audio_is_reported_as_input_failure(tmp_path, monkeypatch):
    from video_report_agent import pipeline

    monkeypatch.setenv("DASHSCOPE_API_KEY", "fixture-only")
    run = pipeline.create_run(tmp_path, "BV1aTtb6uE7d", asr_backend="paraformer",
                              asr_model="paraformer-v2")

    def missing(*args, **kwargs):
        raise UrlIngestError("NO_AUDIO_TRACK", "未获取到音轨")

    monkeypatch.setattr(pipeline, "download_bilibili_video", missing)
    status = pipeline.generate(run)
    assert status["error_code"] == "NO_AUDIO_TRACK"
    assert status["error_category"] == "INPUT_REJECTED"
