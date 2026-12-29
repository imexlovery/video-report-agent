"""Render the actual report. Neither load remote resources nor write in the run."""

import re
from pathlib import Path
from urllib.parse import unquote, urlsplit

from playwright.sync_api import sync_playwright

from ..inspect_report import PAGE_CHECK
from ..report_image import REPORT_CSP

MEASURE = r"""blocks => {
  const rect = el => el.getBoundingClientRect();
  const visible = el => rect(el).width && rect(el).height &&
    !el.closest('nav,footer,details:not([open]),[hidden]') &&
    getComputedStyle(el).visibility === 'visible';
  const figures = [...document.querySelectorAll(
    'figure, svg, img, canvas, [data-report-diagram], .bars, .paired-bars, .cycle'
  )].filter(el => visible(el) && !el.closest('button,[aria-hidden="true"]') &&
    !el.parentElement.closest('figure, svg, [data-report-diagram], .bars, .paired-bars, .cycle'));
  const issues = [];
  const add = (el,kind,text) => issues.push({kind,text,y:Math.round(rect(el).top)});
  for (const svg of document.querySelectorAll('svg')) {
    if (!visible(svg)) continue;
    const frame = rect(svg);
    for (const el of svg.querySelectorAll('text')) {
      if (!visible(el)) continue;
      const box = rect(el);
      const outside = Math.max(frame.left-box.left,box.right-frame.right,
                               frame.top-box.top,box.bottom-frame.bottom);
      if (outside>1) add(el,'edge',el.textContent.trim()+' · 超出 SVG '+outside.toFixed(1)+'px');
    }
  }
  const text = el => el.innerText || el.textContent;
  const normalize = t => t.replace(/\s/g,'');
  for(const el of figures) {
    const cap = el.querySelector('figcaption');
    if(cap && visible(cap) && normalize(text(cap)).length>=4 &&
       [...el.querySelectorAll('svg text')].some(t => visible(t) &&
       normalize(text(t))===normalize(text(cap)))) add(cap,'caption',text(cap));
  }
  for(const el of document.images) {
    if(el.getClientRects().length && !el.closest("details:not([open])") &&
        (!el.complete || !el.naturalWidth)) add(el,'broken',el.alt || 'img');
  }
  for(const block of blocks) {
    const el=document.querySelector(block.selector);
    block.y=Math.round(rect(el).top);
    block.frames=el.closest('[data-source-frames]')?.getAttribute('data-source-frames')||'';
    block.source_evidence=el.closest('[data-source-evidence]')?.dataset.sourceEvidence||'';
  }
  const evidence_refs = [...document.querySelectorAll('[data-source-evidence]')].map(el=>({
    ids:el.dataset.sourceEvidence, text:el.textContent.trim().slice(0,160)
  }));
  return {blocks, issues, evidence_refs, width:document.documentElement.clientWidth,
    scroll:document.documentElement.scrollWidth, height:document.documentElement.scrollHeight,
    scale:visualViewport.scale,client:document.documentElement.clientHeight,
    brief:[...document.querySelectorAll('.brief-section')].map(
      el=>normalize(el.innerText)).join('').length,
    notes:[...document.querySelectorAll('details')].map(el=>el.textContent.trim()),
    figures:figures.map(el=>({tag:'figure', y:Math.round(rect(el).top),
      height:Math.round(rect(el).height),section:el.closest('section')?.querySelector('h2')?.innerText||'',
      text:[el.getAttribute('aria-label'),el.getAttribute('alt'),
        el.querySelector('svg')?.getAttribute('aria-label'),
        ...[...el.querySelectorAll('text,figcaption')].map(t=>t.textContent.trim())]
        .filter(Boolean).join(' ｜ ') || el.innerText || '[图]',
      source_units:el.closest('[data-source-units]')?.getAttribute('data-source-units')||''}))};
}"""


def route_report(route, report):
    url = urlsplit(route.request.url)
    path = unquote(url.path).lstrip("/")
    target = (report.parent / path).resolve()
    if url.netloc == "report.local" and url.scheme == "https":
        if path == "report.html":
            return route.fulfill(
                path=report,
                content_type="text/html; charset=utf-8",
                headers={"Content-Security-Policy": REPORT_CSP},
            )
        if target.is_relative_to(report.parent / "assets") and target.is_file():
            return route.fulfill(path=target)
    route.abort()


def render(report: Path, folder: Path):
    views, blocks, shots = {}, {}, []
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        try:
            for label, width in (("desktop", 920), ("mobile", 390)):
                page = browser.new_page(
                    viewport={"width": width, "height": 900},
                    is_mobile=label == "mobile",
                    device_scale_factor=1,
                    color_scheme="light",
                )
                errors = []
                page.on("pageerror", lambda _: errors.append("脚本错误"))
                page.on("requestfailed", lambda _: errors.append("资源被阻止或加载失败"))
                page.route("**/*", lambda route: route_report(route, report))
                page.goto("https://report.local/report.html")
                page.evaluate("""async()=>{await document.fonts.ready;
                  await Promise.all([...document.images].map(i=>{
                   i.loading='eager';return i.decode().catch(()=>{})}));}""")
                state = page.evaluate(PAGE_CHECK)
                view = page.evaluate(MEASURE, state["textBlocks"])
                view.update(errors=errors, device=width)
                view["clipping"] = [
                    f["text"]
                    for f in state["findings"]
                    if f["kind"] == "possible_vertical_clipping"
                ]
                texts, figs = view.pop("blocks"), view.pop("figures")
                if label == "desktop":
                    for prefix, items in (("b", texts), ("g", figs)):
                        blocks.update({f"{prefix}{i}": v for i, v in enumerate(items, 1)})
                    view.update(refs=state["refs"], frame_refs=state["frameRefs"])
                else:
                    view.pop("notes")
                views[label] = view
                # CDP captureBeyondViewport may relayout a width=900 mobile document.
                # Scroll the real visual viewport instead, retaining the actual scale.
                previous = -1
                y = 0
                while True:
                    top, height = page.evaluate(
                        """async y => {
                        window.scrollTo({top:y,behavior:"instant"});
                        await new Promise(resolve=>requestAnimationFrame(resolve));
                        const v=visualViewport; return [Math.round(v.pageTop),Math.floor(v.height)];
                    }""",
                        y,
                    )
                    if top <= previous:
                        if previous + max(height, view["client"]) + 2 < view["height"]:
                            errors.append("页面无法继续滚动，请核对截图是否覆盖全文")
                        break
                    name = f"{label}-{top:05}.png"
                    page.screenshot(path=folder / name, animations="disabled")
                    shots.append({"file": name, "view": label, "y": top, "height": height})
                    if top + height + 2 >= view["height"]:
                        break
                    previous = top
                    y = top + max(1, int(height * 0.90))
                page.close()
        finally:
            browser.close()
    if not blocks:
        raise ValueError("正文为空，不能评审")
    return {"views": views, "blocks": blocks, "shots": shots, "browser": browser.version}


def figure_shots(data, block):
    """Prefer a complete image. Include all intersecting slices for tall figures."""
    top = block["y"]
    bottom = top + block["height"]
    visible = [
        s
        for s in data["shots"]
        if s["view"] == "desktop" and s["y"] < bottom and s["y"] + s["height"] > top
    ]
    whole = [s for s in visible if s["y"] <= top and s["y"] + s["height"] >= bottom]
    return [s["file"] for s in whole[:1] or visible]


def shot_at(rendered, y, label="desktop"):
    return next(
        (
            s["file"]
            for s in rendered["shots"]
            if s["view"] == label and s["y"] <= y < s["y"] + s["height"]
        ),
        "",
    )


def references(raw):
    for ref in re.split(r"[\s,，]+", raw.strip()):
        if not ref:
            continue
        m = re.fullmatch(r"(unit-|frame-)(\d+)[–~至-](?:\1)?(\d+)", ref)
        if m and 0 <= int(m[3]) - int(m[2]) <= 10000:
            for i in range(int(m[2]), int(m[3]) + 1):
                yield f"{m[1]}{i:0{len(m[2])}}"
        else:
            yield ref


def inspect(data, units, mode):
    rows = []

    def add(check, status, reason, shot="", quote="", severity="major"):
        rows.append(
            dict(
                check=check,
                status=status,
                reason=reason,
                shot=shot,
                quote=quote,
                block="",
                source=[],
                severity=severity if status == "fail" else "none",
                origin="browser",
            )
        )

    desktop = data["views"]["desktop"]
    for label, v in data["views"].items():
        first = shot_at(data, 0, label)
        add(
            "visual." + label,
            "fail" if v["scroll"] > v["width"] + 2 else "pass",
            f"设备 {v['device']}px，布局 {v['width']}px，内容 {v['scroll']}px",
            first,
        )
        if v["errors"]:
            add("visual.load", "review", "、".join(set(v["errors"])), first)
        for text in set(v["clipping"]):
            add("visual.clip", "review", "限高容器可能截断文字，请查看实际画面", first, text)
        for issue in v["issues"]:
            kind = issue["kind"]
            if label == "mobile" and kind == "caption":
                continue
            verdict, reason = {
                "broken": ("fail", "图片解码失败"),
                "edge": ("review", "标签边界越界，请核对实际裁切"),
                "caption": ("review", "图内文字与图注相同，核对是否重复"),
            }[kind]
            add(
                ("relation." if kind == "caption" else "visual.") + kind,
                verdict,
                reason,
                shot_at(data, issue["y"], label),
                issue["text"],
            )
    if mode == "brief" and desktop["brief"]:
        add(
            "readability.budget",
            "fail" if desktop["brief"] > 2400 else "pass",
            f"速览正文 {desktop['brief']} 字，上限 2400",
        )
    for attr, prefix in (("refs", "unit-"), ("frame_refs", "frame-"), ("evidence_refs", "av-")):
        refs = desktop.get(attr)
        if not refs:
            continue
        if not any(u.startswith(prefix) for u in units):
            add("binding." + attr, "review", "缺少对应的输入单元，无法核实引用")
            continue
        invalid = [
            (r, i)
            for r in refs
            for i in (list(references(r["ids"])) or ["空 ID"])
            if i not in units or not i.startswith(prefix)
        ]
        if invalid:
            examples = ", ".join(i for _, i in invalid[:5])
            pos = next(
                (
                    b["y"]
                    for b in data["blocks"].values()
                    if invalid[0][0]["text"][:60] in b["text"]
                ),
                0,
            )
            add(
                "binding." + attr,
                "fail",
                f"{len(invalid)} 个绑定无法直接定位，如 {examples}",
                shot=shot_at(data, pos),
                quote=invalid[0][0]["text"],
            )
        if not invalid:
            add("binding." + attr, "pass", f"{len(refs)} 处绑定可定位，仅核验 ID")
    return rows
