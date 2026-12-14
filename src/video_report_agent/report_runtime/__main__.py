"""Explicit, paid experiment entry point. Default product CLI is unchanged."""

import argparse
import os
from pathlib import Path

from ..report_eval.costs import RATES
from . import ASTRA, Session, shared_material
from .api import responses
from .media import direct_video
from .plugins import select, verify


def main():
    p = argparse.ArgumentParser(description=__doc__)
    src = p.add_mutually_exclusive_group(required=True)
    src.add_argument("--transcript", type=Path)
    src.add_argument(
        "--native", type=Path, help="Astra raw audio plus sampled frames, no transcript"
    )
    p.add_argument("--video", type=Path)
    p.add_argument("--output", required=True, type=Path)
    p.add_argument("--model", choices=tuple(RATES), required=True)
    p.add_argument("--effort", choices=["low", "medium", "high"], default="low")
    p.add_argument("--seconds-per-frame", type=int, default=40)
    p.add_argument("--sample-seconds", type=int)
    p.add_argument("--max-calls", type=int, default=3)
    p.add_argument("--terms", action="store_true")
    p.add_argument("--verify", action="store_true")
    p.add_argument("--repair", action="store_true")
    a = p.parse_args()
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
        responses(os.getenv("OPENAI_API_KEY"), shared=shared),
        a.model,
        a.effort,
        max_calls=a.max_calls,
        shared=shared,
        native=bool(a.native),
    )
    engine.run(
        text,
        video=a.video or a.native,
        plugins=stages,
        repair=a.repair,
    )


if __name__ == "__main__":
    main()
