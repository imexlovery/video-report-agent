"""Inspect the final reading copy using the same offline browser as PNG export."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory

from ..inspect_report import PAGE_CHECK
from ..report_image import render_report_image


def inspect(run):
    results = []

    def check(page, errors):
        for width in (920, 390):
            page.set_viewport_size(dict(width=width, height=900))
            page.evaluate("document.fonts.ready")
            metrics = page.evaluate(PAGE_CHECK)
            results.append(
                dict(
                    width=width,
                    height=metrics["height"],
                    findings=metrics["findings"],
                    load_errors=len(errors),
                    images=page.locator("img").count(),
                    overflow=page.evaluate("document.documentElement.scrollWidth > innerWidth + 2"),
                )
            )
        page.set_viewport_size(dict(width=920, height=900))

    with TemporaryDirectory(dir=run / "next") as scratch:
        render_report_image(
            run,
            output_name=str(Path(scratch).resolve() / "proof.png"),
            refresh=True,
            on_page=check,
            allow_broken_images=True,
        )
    (run / "next/inspection.json").write_text(json.dumps(results, ensure_ascii=False))
    if any(
        r["load_errors"] or r["overflow"] or any(f["kind"] == "broken_image" for f in r["findings"])
        for r in results
    ):
        raise ValueError("报告存在资源加载失败或页面溢出")
