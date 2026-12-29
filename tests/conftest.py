import json

import pytest


@pytest.fixture(autouse=True)
def isolated_models(request, tmp_path_factory, monkeypatch):
    if not request.module.__name__.split(".")[-1].startswith(
        (
            "test_next",
            "test_runtime",
            "test_response_deadline",
            "test_client_video",
            "test_video_socket",
            "test_original",
            "test_codex_transport",
            "test_catalog",
            "test_task_container",
        )
    ):
        return
    from next_fixtures import KEYS, fixture_rows

    path = tmp_path_factory.mktemp("models") / "models.json"
    monkeypatch.setenv("VREPORT_MODELS_FILE", str(path))
    monkeypatch.setenv("VREPORT_CATALOG_PATH", str(path.with_name("catalog.gz")))
    monkeypatch.delenv("VREPORT_JOB_ROUTE", raising=False)
    monkeypatch.setenv("VREPORT_MODEL", "gpt-6.3-astra")
    for key in KEYS.values():
        monkeypatch.setenv(key, key + "-private")
    path.write_text(json.dumps(fixture_rows()))
