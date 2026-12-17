from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from video_report_agent.report_runtime import bridge, config, scope


def test_isolated_credentials_and_recovery(monkeypatch):
    monkeypatch.setenv("VREPORT_CHAT_API_KEY", "outside")
    barrier = Barrier(2)

    def probe(name):
        values = dict(VREPORT_CHAT_BASE_URL=f"https://{name}.invalid/v1", VREPORT_CHAT_API_KEY=name)
        with scope.bind(values, name):
            barrier.wait(timeout=5)
            chosen = config.selection("example", "default", provider=config.CHAT, defaults=False)
            metadata = dict(
                model_selection=chosen, next_runtime=config.settings(provider=config.CHAT)
            )
            bridge.validate_route(metadata)
            assert scope.get(config.credential(config.CHAT)) == name
            assert scope.worker_env()["VREPORT_CHAT_API_KEY"] == name
            assert name + ".invalid" in config.chat_url()
        assert scope.get("VREPORT_CHAT_API_KEY") == "outside"
        assert scope.worker_env() == {}
        with scope.bind(values, "wrong"), pytest.raises(bridge.NativeFailure):
            bridge.validate_route(metadata)

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(probe, ["first", "second"]))
