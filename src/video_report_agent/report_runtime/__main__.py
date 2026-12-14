"""Run Next with one selected provider."""

import argparse
import json
from pathlib import Path

from dotenv import load_dotenv

from . import build_session
from .config import CODEX, PROVIDERS, credential, media_capable, selection, settings
from .media import direct_video
from .plugins import select, verify


def main(argv=None):
    load_dotenv(Path.cwd() / ".env")
    p = argparse.ArgumentParser(description=__doc__)
    src = p.add_mutually_exclusive_group(required=True)
    src.add_argument("--doctor", action="store_true")
    src.add_argument("--transcript", type=Path)
    src.add_argument(
        "--native", type=Path, help="Astra raw audio plus sampled frames, no transcript"
    )
    p.add_argument("--video", type=Path)
    p.add_argument("--output", type=Path)
    p.add_argument("--brief", action="store_true")
    p.add_argument("--provider", choices=PROVIDERS)
    p.add_argument("--model")
    p.add_argument("--thinking", "--effort", dest="effort")
    p.add_argument("--seconds-per-frame", type=int, default=40)
    p.add_argument("--sample-seconds", type=int)
    p.add_argument("--max-calls", type=int)
    p.add_argument("--terms", action="store_true")
    p.add_argument("--verify", action="store_true")
    p.add_argument("--repair", action="store_true")
    a = p.parse_args(argv)
    try:
        config = selection(a.model, a.effort, provider=a.provider)
        name = credential(config["provider"])
        if a.max_calls is None:
            a.max_calls = settings(provider=config["provider"])["max_calls"]
    except ValueError as exc:
        p.error(str(exc))
    capable = media_capable(config["provider"], config["model"])
    billing = "subscription" if config["provider"] == CODEX else "api"
    if not 1 <= a.max_calls <= 6:
        p.error("请求上限须为 1 到 6")
    if a.doctor:
        import shutil

        print(
            json.dumps(
                dict(
                    **config,
                    credential_source=name,
                    max_calls=a.max_calls,
                    media_capable=capable,
                    billing=billing,
                    ffmpeg=bool(shutil.which("ffmpeg")),
                    ffprobe=bool(shutil.which("ffprobe")),
                    network_checked=False,
                )
            )
        )
        return
    if not a.output:
        p.error("需要 --output")
    if a.native and (not capable or a.video or a.terms or a.verify):
        p.error("直读仅限 Astra，不能同时使用转写插件")
    if a.verify and (not a.video or not a.terms or not capable):
        p.error("局部核查需指定 Astra、--terms 和 --video")
    if not a.native and (a.sample_seconds or a.seconds_per_frame != 40):
        p.error("采样参数仅供直读使用")
    stages = []
    if a.native:
        stages.append(direct_video(a.seconds_per_frame, a.sample_seconds))
    if a.terms:
        stages.append(select)
    if a.verify:
        stages.append(verify)
    text = a.transcript.read_text() if a.transcript else None
    engine = build_session(
        a.output,
        config,
        transcript=text,
        terms=a.terms,
        verify=a.verify,
        native=bool(a.native),
        max_calls=a.max_calls,
        brief=a.brief,
    )
    engine.run(
        text,
        video=a.video or a.native,
        plugins=stages,
        repair=a.repair,
    )
    print(
        json.dumps(
            dict(
                report=str(a.output.resolve() / "report.html"),
                calls=len(engine.calls),
                **config,
                billing=billing,
                estimated_usd=sum(float(c["cost"]["total_usd"]) for c in engine.calls)
                if all("cost" in c for c in engine.calls)
                else None,
                api_equivalent_usd=sum(
                    float(c["api_equivalent"]["total_usd"]) for c in engine.calls
                )
                if all("api_equivalent" in c for c in engine.calls)
                else None,
            )
        )
    )


if __name__ == "__main__":
    main()
