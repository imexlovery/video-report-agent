"""Opt-in transcript-to-article path. Only explicit generation starts Pi."""

import asyncio
import json
from pathlib import Path

from ..trace import RunTrace
from .evidence import Evidence
from .render import Article, render


def run_next(
    transcript: Path, output: Path, *, evidence: Path | None = None,
    import_html: Path | None = None, generate: bool = False,
) -> dict:
    if import_html and generate:
        raise ValueError("导入与生成不能同时使用")
    output.mkdir(parents=True, exist_ok=False)
    trace = RunTrace(output)
    with trace.span("evidence") as detail:
        raw = transcript.read_bytes()
        observations = evidence.read_text() if evidence else "[]"
        source = Evidence(raw.decode("utf-8"), observations)
        (output / "transcript.md").write_bytes(raw)
        if evidence:
            (output / "observations.json").write_text(observations)
        detail.update(units=len(source.units), observations=len(source.observations))
    result = {"path": str(output.resolve()), "report_mode": "next", **detail}
    if import_html:
        with trace.span("import"):
            draft = import_html.read_text()
            result.update(mode="import", imported_from=import_html.name)
    else:
        prompt = source.prompt()
        (output / "prompt.txt").write_text(prompt)
        result.update(mode="generate" if generate else "prepare", prompt_chars=len(prompt))
        if generate:
            from ..pi import PiRunner

            runner = PiRunner()
            with trace.span("agent", backend=runner.provider, model=runner.model):
                draft = asyncio.run(runner.write_article(output, prompt))
    if generate or import_html:
        with trace.span("render") as detail:
            (output / "draft.txt").write_text(draft)
            article = Article(draft, source, imported=bool(import_html))
            html = render(article, origin="导入重排" if import_html else "转写成稿")
            (output / "report.html").write_text(html)
            detail.update(report="report.html", bindings=article.bindings,
                          chapters=len(article.titles) - 1, semantic_review="not_performed")
            result.update(detail)
    (output / "result.json").write_text(json.dumps(result, ensure_ascii=False, indent=2))
    return result
