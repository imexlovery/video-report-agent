import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from video_report_agent.report_runtime import bridge, config, models, scope


def test_isolated_credentials_and_recovery(monkeypatch):
    monkeypatch.setenv("VREPORT_CHAT_API_KEY", "outside")
    barrier = Barrier(2)

    def probe(name):
        row = models.Profile(
            provider=config.CHAT,
            model="example",
            base_url=f"https://{name}.invalid/v1",
            api_key=name,
        )
        with scope.bind(row):
            barrier.wait(timeout=5)
            metadata = dict(model_selection=row.selection(), next_runtime=config.settings())
            bridge.validate_route(metadata)
            assert config.credential(config.CHAT) == name
            assert json.loads(scope.worker_env()[scope.JOB])["primary"]["api_key"] == name
            assert name + ".invalid" in config.endpoint(config.CHAT)
        assert scope.worker_env() == {}
        with (
            scope.bind(row.model_copy(update={"api_key": "wrong"})),
            pytest.raises(bridge.NativeFailure),
        ):
            bridge.validate_route(metadata)

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(probe, ["first", "second"]))


@pytest.mark.parametrize(
    "override",
    [dict(base_url="https://alternate.invalid"), dict(api_key="other"), dict(model="primary")],
)
def test_fallback_requires_same_transport_and_different_model(override):
    primary = models.Profile(
        provider=config.CHAT, model="primary", base_url="https://host.invalid", api_key="fixture"
    )
    backup = primary.model_copy(update={"model": "backup", **override})
    with pytest.raises(ValueError, match="同渠道备用"):
        models.Route(primary=primary, fallback=backup)
    valid = primary.model_copy(update={"model": "backup"})
    with scope.bind(models.Route(primary=primary, fallback=valid)):
        settings = config.settings(
            provider=config.CHAT, model="primary", fallback=valid.selection()
        )
        assert settings["profile_refs"]["fallback"] == valid.reference()
