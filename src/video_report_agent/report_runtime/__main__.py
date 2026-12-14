"""Run Next using an existing Codex ChatGPT login."""

import argparse
import json
from pathlib import Path

from dotenv import load_dotenv

from . import ASTRA, Session, shared_material
from .codex import codex
from .config import MODELS, credential, selection, settings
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
    p.add_argument("--model", choices=MODELS)
    p.add_argument("--effort", choices=["low", "medium", "high"])
    p.add_argument("--seconds-per-frame", type=int, default=40)
    p.add_argument("--sample-seconds", type=int)
    p.add_argument("--max-calls", type=int)
    p.add_argument("--terms", action="store_true")
    p.add_argument("--verify", action="store_true")
    p.add_argument("--repair", action="store_true")
    a = p.parse_args(argv)
    try:
        config = selection(a.model, a.effort)
        name = credential()
        if a.max_calls is None:
            a.max_calls = settings()["max_calls"]
    except ValueError as exc:
        p.error(str(exc))
    a.model, a.effort = config["model"], config["thinking"]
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
                    media_capable=a.model == ASTRA,
                    ffmpeg=bool(shutil.which("ffmpeg")),
                    ffprobe=bool(shutil.which("ffprobe")),
                    network_checked=False,
                )
            )
        )
        return
    if not a.output:
        p.error("需要 --output")
    if a.native and (a.model != ASTRA or a.video or a.terms or a.verify):
        p.error("直读仅限 Astra，不能同时使用转写插件")
    if a.verify and (not a.video or not a.terms or a.model != ASTRA):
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
    shared = shared_material(text) if a.terms and a.max_calls > 1 else ""
    engine = Session(
        a.output,
        codex,
        a.model,
        a.effort,
        max_calls=a.max_calls,
        shared=shared,
        native=bool(a.native),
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
                billing="subscription",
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
