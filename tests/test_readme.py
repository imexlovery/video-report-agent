"""Check both quick starts offline. Never execute commands copied out of Markdown."""

import argparse
import re
import shlex
from pathlib import Path
from unittest.mock import patch

import pytest

from video_report_agent import cli, pi
from video_report_agent.report_runtime import __main__ as next_cli
from video_report_agent.report_runtime import config

ROOT = Path(__file__).resolve().parents[1]
PAGES = [(ROOT / name).read_text(encoding="utf-8") for name in ("README.md", "README.en.md")]


def test_quick_start_commands(tmp_path, monkeypatch):
    # Capture the real parsers before either CLI loads credentials or starts a run.
    monkeypatch.chdir(tmp_path)
    parsers = {}
    for name, entry in (("video-report", cli.main), ("video-report-next", next_cli.main)):
        with (
            patch.object(
                argparse.ArgumentParser, "parse_args", autospec=True, side_effect=SystemExit
            ) as parse,
            pytest.raises(SystemExit),
        ):
            entry()
        parsers[name] = parse.call_args.args[0]

    zh, en = [re.findall(r"^uv run (video-report\S* .+)$", page, re.M) for page in PAGES]
    assert zh == en
    routes = set()
    for example in zh:
        command, *args = shlex.split(example)
        parsed = parsers[command].parse_args(args)
        if getattr(parsed, "command", None) == "generate":
            routes.add(parsed.runtime or "pi")
            if parsed.runtime == "next":
                assert parsed.provider in config.PROVIDERS
        if getattr(parsed, "mp4", None):
            routes.add("mp4")
            assert parsed.model == config.ASTRA
            assert parsed.provider in (config.CODEX, config.RESPONSES)
            assert parsed.output
    assert {"pi", "next", "mp4"} <= routes


def test_documented_defaults(monkeypatch):
    monkeypatch.delenv("VREPORT_RUNTIME", raising=False)
    monkeypatch.delenv("VREPORT_MAX_CALLS", raising=False)
    sample = (ROOT / ".env.example").read_text(encoding="utf-8").splitlines()
    assert f"VREPORT_RUNTIME={config.runtime()}" in sample
    assert f"# VREPORT_MAX_CALLS={config.max_calls()}" in sample
    for key, value in (("PI_PROVIDER", pi.DEFAULT_PROVIDER), ("PI_MODEL", pi.DEFAULT_MODEL)):
        assert f"# {key}={value}" in sample
        for page in PAGES:
            assert f"`{value}`" in page


def test_skill_download():
    guide = (ROOT / "docs/skill-bundle/README.md").read_text(encoding="utf-8")
    version = re.search(r"^## (v[\d.]+) ", guide, re.M).group(1)
    for page in PAGES:
        assert f"Skill ZIP {version}]" in page
        assert f"/skill-zip-{version}/video-report-skill-{version}.zip)" in page


@pytest.mark.parametrize("page", PAGES, ids=["zh", "en"])
def test_local_references(page):
    for link in re.findall(r'(?:\]\(|href="|src=")([^)"\s]+)', page):
        path = link.split("#")[0]
        if path and "://" not in path:
            assert (ROOT / path).exists(), link
