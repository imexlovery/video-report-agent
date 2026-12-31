# Video Report CLI

[Next](report-runtime.md) reads private profiles from `config/next/models.json`. Select an alias with `--runtime next --model writer` for URLs or `video-report-next --model writer` for local material. An optional `--provider` checks the selected protocol. Inspect budgets with `uv run video-report-next --model writer --describe`. See the [example](report-runtime.md#按模型配置参数).

For URL generation, `--report-inspection` checks the delivered Next page in a browser. Standard supports `--style-edit`. Explicitly enabling `VREPORT_TERM_SEARCH=1` alongside `--term-correction` allows the Responses author to request one cited name lookup within the call budget. Without an explicit runtime the existing URL command still uses Pi.

<a id="next-player"></a>

For local files, `video-report-next` runs independently of Pi. Choose `--transcript` for a Core transcript, `--native` for the windowed reader or `--mp4` for autonomous playback. The first command lets Astra request sound and frames from a local video. The second reads a Core transcript. Both use the Codex subscription. Only supply media you may share with the selected model. Use a new output directory. Open `report.html` to read the result and `receipt.json` to inspect usage and playback. For Standard MP4 reports, add `--stills` only if you may retain selected frames in the report.

```sh
uv run video-report-next --provider openai-codex --model gpt-6.3-astra --thinking low --mp4 source.mp4 --output runs/original
uv run video-report-next --provider openai-codex --model writer --thinking medium --transcript transcript.md --output runs/reading
```

For a text-only overview, use `--brief` without stills or a review player. With either provider, Standard MP4 reports follow the order of the video. Astra can still skip ahead and revisit passages. Using `--mp4` with `--provider openai-responses` incurs API charges and uploads the video by default. Add `--video-execution client` to keep the original local and let FFmpeg deliver only audio and frames requested by Astra. Client reads allow up to 18 additional billable exchanges including retries with the default six turns. Client reads default to WebSocket. Set `VREPORT_VIDEO_TRANSPORT=http` for networks that require HTTP. HTTP sends the current turn’s history with each request.

For Standard MP4 reports, add `--review-player` to write a separate `review.html` with a local video player. Select the same MP4 in your browser, then click a passage to check the associated timestamps. The page checks size and duration to catch obvious mismatches. It does not upload the selected file or store its path. If you enabled `--stills`, both copies retain the selected images.

With server-side Responses reads, videos longer than 12 minutes are split by duration when at least two calls are available. The CLI reports `upload_cleanup` as `unconfirmed` if cleanup is uncertain for any part. See `playback.upload.parts` in `receipt.json` for individual results.


[简体中文](cli.md) | English · [Project README](../README.en.md)

Use a single-video URL or share text containing one link from Bilibili, YouTube, Douyin or Xiaohongshu. Export a transcript or continue to a Standard or Brief report:

```text
Video URL or share text
  → detect the platform and fetch usable subtitles, or extract and transcribe audio
  → canonical transcript (text, source IDs, times)
  → Next author and renderer or Pi RPC + video-report Skill → HTML
  → Chromium PNG export
```

Python handles deterministic processing and task supervision. Pi supplies model calls, file/shell tools, sessions and the Agent loop. The Skill defines content and visual presentation.

## Install

Use Python 3.12, uv, and `ffmpeg` / `ffprobe` on PATH. Pi also needs Node.js 22.19.0 or later and npm. For Next alone, skip the two Pi commands below. For `openai-codex`, install the Codex CLI and sign in with ChatGPT.

```sh
git clone https://github.com/imexlovery/video-report-agent.git
cd video-report-agent
npm install -g @earendil-works/pi-coding-agent@0.85.0
pi --version
uv sync
uv run playwright install chromium
test -f .env || cp .env.example .env
```

These instructions use Pi 0.85.0, the project's adapter baseline. `uv sync` does not install Pi. For local MLX Whisper on Apple Silicon, replace `uv sync` with `uv sync --extra mlx`.

## Configure the model and ASR

Edit `.env` in the directory where you run the CLI and supply the report-model credentials. Pi defaults to DeepSeek V4.1 Flash. To switch, set both `PI_PROVIDER` and `PI_MODEL`. Exported shell variables take precedence.

When subtitles are unavailable, automatic selection uses `--asr-model`, then `ASR_MODEL`, then Paraformer V2 (zh, en, ja, yue, ko, de, fr, ru). Cloud transcription requires `DASHSCOPE_API_KEY` at that point. On both Bilibili and YouTube, pass `--asr-model qwen-audio-3.1-asr-flash-filetrans` to use Qwen for one run. Manual source selection uses the `ASR_BACKEND` and `ASR_MODEL` settings below. Passing only `--asr-backend` also reads `ASR_MODEL`. Make sure it matches the backend or pass a matching `--asr-model` as well.

```dotenv
PI_PROVIDER=deepseek
PI_MODEL=deepseek-flash
PI_API_KEY=your-report-model-key
PI_TASK_ISOLATION=local

ASR_BACKEND=paraformer
ASR_MODEL=paraformer-v2
DASHSCOPE_API_KEY=your-dashscope-api-key
```

For manual MLX transcription on Apple Silicon, replace the backend and model with:

```dotenv
ASR_BACKEND=mlx
ASR_MODEL=mlx-community/whisper-large-v3-turbo
```

The pipeline includes `mlx` and DashScope's `paraformer` backend. The DashScope backend supports Qwen Audio 3.1 Filetrans, Paraformer-v2, and the Fun-ASR file models listed in the code. Other ASR tools work with the standalone Skill. Cloud ASR uploads audio, and the report model receives the transcript content needed for generation.

## Generate and read

```sh
# Standard reading
uv run video-report generate 'https://www.bilibili.com/video/BV...'

# Concise overview
uv run video-report generate 'https://www.youtube.com/watch?v=VIDEO_ID' --report-mode brief

# Transcript only, without calling the report model
uv run video-report transcribe 'https://www.youtube.com/watch?v=VIDEO_ID'
```

Outputs live in `runs/<run-id>/`. `transcribe` writes `transcript.md`; `generate` continues to `report.html` and `report.png`. If image export fails, the HTML remains available and `status.json` records `image_error`.

## Next with an existing Core transcript

The experimental `video-report next transcript.md --output runs/new` command requires a fresh directory and one explicit action. Use `--prepare` to export the writing input offline, `--import-html article.html` to reflow a semantic fragment or a text-based Standard report offline, or `--generate` to call the configured runtime (Local Pi by default). Generation can incur charges and requires the complete input to fit in context. The original `generate` command is unchanged.

Offline operations and Pi accept [optional timestamped observations](cli.md#next). With `VREPORT_RUNTIME=next`, `--generate` uses the independent agent and rejects imported observations. For local files, `video-report-next` and `python -m video_report_agent.report_runtime` share an entry point. Use `--strategy workflow` with a transcript or windowed input to compare against the earlier fixed pipeline. The full transcript and supplied observations stay in the working directory. Source IDs in the report identify evidence. They cannot establish whether a claim is accurate.

## Choose subtitle and transcript sources

The CLI defaults to `auto`. Bilibili tries creator subtitles, then Bilibili AI subtitles (`ai-zh`). YouTube tries original-language creator subtitles, then original-language automatic captions. Douyin and Xiaohongshu prefer usable original-language platform subtitles. When no usable subtitles are available, the CLI extracts audio and defaults to Paraformer V2. Manual selection with `--sources` is available for Bilibili:

| Source | CLI arguments | Behavior |
|---|---|---|
| Creator subtitles | `--sources subtitle_track` | Use a non-AI subtitle track returned by Bilibili |
| Bilibili AI subtitles | `--sources bilibili_ai` | Fetch the platform's existing Chinese `ai-zh` subtitles |
| ASR | `--sources asr` | Download media and transcribe with the configured `mlx` or `paraformer` backend |
| Local subtitle file | `--sources subtitle_track --subtitle-file captions.srt` | Import SRT, VTT or ASS subtitles |
| Multiple sources | `--sources bilibili_ai asr` | Collect every selected source; the first usable source in argument order is primary, with the others used for local corrections |

```sh
# Use only Bilibili AI subtitles
uv run video-report generate 'https://www.bilibili.com/video/BV...' --sources bilibili_ai

# Export only the transcript for your own AI agent
uv run video-report transcribe 'https://www.bilibili.com/video/BV...' --sources bilibili_ai
```

Manual selection collects only the selected sources; the AI-only example fails if its subtitles are unavailable. Selecting both AI subtitles and ASR collects both. Subtitle-only runs require no media download or ASR credentials unless visual enhancement is enabled.

If manual Bilibili subtitle extraction requires authentication, set `BILIBILI_SUBTITLE_BROWSER=chrome` (or another browser supported by yt-dlp) in `.env` to use its existing Bilibili login, or supply `BILIBILI_SESSDATA` through the process environment. Browsers are not read by default. Keep credentials out of Git. See the [source selection guide](subtitle-sources.md).

The Protobuf field parsing for Bilibili's newer AI subtitle endpoint references [ccBilly-aipm/bilibili-ai-subtitle](https://github.com/ccBilly-aipm/bilibili-ai-subtitle) (MIT). Thank you to its author for publishing the extraction workflow and protocol implementation that informed this support.

## Unified source access

```sh
uv run video-report preflight 'VIDEO_URL_OR_SHARE_TEXT'
uv run video-report fetch-source 'VIDEO_URL_OR_SHARE_TEXT' --output .local/materials
```

When audio extraction fails, `fetch-source`, `fetch-douyin` and `fetch-xiaohongshu` print JSON with `error` set to `AUDIO_EXTRACTION_ERROR` and a `message`, then exit with code 1.

Bilibili short links on `b23.tv` and `bili2233.cn` are supported. `preflight` anonymously checks subtitle text or reads a small media range and returns `READY`, `LOGIN_REQUIRED` or `UNAVAILABLE`. `fetch-source` saves `source-material.json` in a per-video directory and extracts audio if no subtitles are available. It stops before ASR or report generation.

`transcribe` and `generate` use the same acquisition path in automatic mode. If the platform explicitly requires login, run `fetch-source`, `transcribe` or `generate` on your computer with `--browser edge` or `--cookies LOCAL_FILE`. Manual source selection and visual enhancement are available only for Bilibili. Embedded callers enable `source_access=True`; login additionally requires `source_login=True` and execution-only `VIDEO_SOURCE_BROWSER` / `VIDEO_SOURCE_COOKIE_FILE` settings. Credentials are not persisted in run metadata.

Local acquisition requires Core and FFmpeg. The acquired files stay on your computer. For a playable Bilibili supporter preview, preflight returns READY with preview metadata and sets duration to the available segment. Automatic selection transcribes that segment and labels the report with both durations. An unverifiable preview cannot proceed. An explicitly selected browser or cookie file can retry with account entitlements. Full paid access remains unverified.

## Douyin and Xiaohongshu acquisition

```sh
uv run video-report fetch-douyin 'https://www.douyin.com/video/VIDEO_ID' --output .local/media
uv run video-report fetch-xiaohongshu 'FULL_SHARE_URL' --output .local/media
```

Both commands try anonymous access first. Multiple subtitle languages without a known original language fall back to audio; translated Chinese is not preferred by default. Available native subtitles are saved to timestamped `subtitles.json` without downloading media. Otherwise, audio is downloaded (or muxed media when no audio-only format exists) and converted to mono 16 kHz WAV. `media.json` records platform, author, source, and authentication mode. ASR, report generation, and web integration are not invoked.

For transcription, Core tries Douyin’s download stream first and falls back to another format if needed. It checks audio tracks after download and before cache reuse. If no audio track is available, it returns `NO_AUDIO_TRACK`.

Douyin initializes a visitor session and signs its detail request, following the [upstream fix discussion](https://github.com/yt-dlp/yt-dlp/pull/17826); no F2 dependency is needed. Xiaohongshu preserves share access parameters and reads subtitles from `mediaV2`. Expired links, signature failures, and absent subtitles do not trigger account login.

Only an explicit login-required response enables `--browser edge`, `--cookies LOCAL_FILE`, or the platform-specific `DOUYIN_COOKIE` / `XIAOHONGSHU_COOKIE` environment fallback. Run authenticated acquisition on the user's own computer and transfer only subtitle/audio artifacts. No service-side credential upload or account pool is provided.

When login is required, `uv run python scripts/export_platform_cookies.py xiaohongshu --browser edge` exports only that platform's cookies to `.local/platform-cookies/xiaohongshu.cookies.txt`. The script also supports `douyin`. Files use mode 0600, existing files are not overwritten, and cookie values are never printed. Keep these files local and delete them after use.

## Optional tools and capabilities

These settings describe Pi. Next agent Standard reports have separate style editing off by default. Use `--style-edit` to enable it. The standalone Skill ZIP uses your own Agent's tools and configuration.

| Tool / capability | Default | Enable or disable |
|---|---|---|
| Term correction | Off | Add `--term-correction` to enable; omit to disable. Python: `create_run(..., term_correction=True/False)` |
| Visual enhancement | Off | Add `--visual-enhancement` to enable; omit to disable. Python: `visual_enhancement=True/False` |
| Report inspection (`report_inspection`) | Off | Add `--report-inspection` to enable. Python: `create_run(..., report_inspection=True/False)` |
| Pi style editing (`style_edit`) | On | Use `--no-style-edit` to disable, `--style-edit` to enable. Python: `create_run(..., style_edit=True/False)` |
| Independent diagrams (`generate_diagram`) | Available on demand for Standard. Disabled for Brief | Use `--no-diagrams` or `create_run(..., diagrams=False)` to disable them for Standard. |
| OCR (legacy fusion workflow) | Off | Use `--transcript-mode fused --ocr-mode auto` to enable, `--ocr-mode off` to disable. Requires the `enhancement` extra |

Visual enhancement obtains a video track, samples nine frames and uses the task's selected report model to describe them. It shares the report model's provider, model, thinking level and Pi authentication (API Key or OAuth), then passes the descriptions to the report Agent. No separate vision model or key is needed. The model must support images and declare `"input": ["text", "image"]` in its `config/pi/models.json` entry; missing image input produces an explicit error. Enabling this adds one multimodal request's latency and usage.

Standard allows at most one independent drawing tool call. The Agent requests a diagram when needed and can keep writing while it renders in the background. The drawing model can be configured separately as described below. Transient request failures receive at most one retry within the 180-second limit. If the diagram still cannot be embedded, its placeholder is removed and the otherwise complete report is delivered.

Report inspection gives the same Agent programmatic findings and available screenshots, allowing at most two inspections and one consolidated revision. When task inspection is disabled, the Agent finishes after the complete draft without running checks through Bash. Independent style editing runs before rendering and adds model usage; it does not invoke the inspector afterward. `REPORT_REVIEW` only supplies the default for a standalone `PiRunner`; complete tasks use their task parameters. Basic file/shell tools, HTML delivery checks and final PNG export are part of the regular workflow, with no corresponding CLI disable switches. Run `uv run video-report generate --help` for all options.

## Configure search for term correction

Term correction checks important names as questions arise during reading or writing and preserves the original transcript. `--term-correction` enables `record_term_review`, `lookup_term` and `fetch_term_source`. Search and page fetch share a limit of three requests per task and may incur charges. Choose one search provider in `.env`, independently of the report model:

```dotenv
# Option 1: DeepSeek Search/Fetch (default provider)
TERM_SEARCH_PROVIDER=deepseek
DEEPSEEK_SEARCH_API_KEY=your-official-deepseek-key
```

```dotenv
# Option 2: OpenAI Responses Web Search
TERM_SEARCH_PROVIDER=openai
OPENAI_SEARCH_API_KEY=your-openai-api-key
OPENAI_SEARCH_MODEL=gpt-6-luna
```

DeepSeek reads `DEEPSEEK_SEARCH_API_KEY`, falling back to `DEEPSEEK_API_KEY`. OpenAI reads `OPENAI_SEARCH_API_KEY`, falling back to `OPENAI_API_KEY`. Neither uses `PI_API_KEY` or `DASHSCOPE_API_KEY`; provide credentials for the corresponding official service. OpenAI's search model is independently configurable: the example explicitly selects `gpt-6-luna`; the code defaults to `gpt-6.1-sol` when `OPENAI_SEARCH_MODEL` is absent. Model tokens and search are billed separately.

After saving the configuration, add `--term-correction` to the generation command. Search configuration alone does not enable correction. Provider settings are saved on new tasks; restart a running service after changing `.env`. See [term correction](term-correction.md) for evidence rules and Docker configuration.

## Runtime and data

- **Storage:** standalone CLI uses `runs/state.sqlite3` by default for tasks, transcripts, report HTML and caches. Task-directory JSON, transcripts and HTML are execution exports; media, PNG, Pi sessions and diagnostic logs remain files. See [SQLite storage](sqlite-storage.md).
- **Configuration:** `.env` is read from the working directory; process environment variables take precedence. Pi configuration lives in `config/pi/` there. Missing model defaults are initialized; existing configuration is preserved. Set `PI_CODING_AGENT_DIR` before startup to choose another directory. Do not commit credentials.
- **Independent drawing model:** set both `DIAGRAM_PROVIDER` and `DIAGRAM_MODEL`, with optional `DIAGRAM_THINKING`, and configure that provider's API Key or OAuth in Pi. Leave them blank to inherit the report model and authentication. Changes apply to new tasks. OAuth requires Local execution; Docker drawing uses API Keys. See [Core architecture](ARCHITECTURE.md).
- **Isolation:** the example uses `PI_TASK_ISOLATION=local`; Pi tools have your local user permissions. Docker mode requires an application image, Docker daemon and healthy task cleaner with the same scope. It does not fall back to local execution on failure. See [Core architecture](ARCHITECTURE.md).
- **Traces:** `run.trace.jsonl` records pipeline stages; `pi.events.jsonl` records model and tool events. Completion requires `agent_settled`, final assistant `stopReason == "stop"`, and HTML delivery checks.
- **Limits:** built-in ingestion accepts single videos from the four supported platforms and tries anonymous access first. Availability depends on the platform, link and account permissions. Videos are limited to five hours, execution to 20 minutes. Submitted cloud ASR may continue charging after a local stop. Default understanding comes from the transcript, so visual-only information may be missing. Native Windows execution of the full pipeline is not presented as verified here.

## Development and integration

```sh
uv run --extra enhancement pytest -q
uv run ruff check src tests
uv lock --check
```

Callers use the packaged Skill by default. Experiments can select a complete directory through `PiRunner(skill_dir=...)` or the Worker environment variable `VIDEO_REPORT_SKILL_DIR`. Accounts, credits, queues and website deployment belong to the separate Web Service; public Core maintains generation capabilities.

For custom evaluations, use `uv run python -m video_report_agent.report_eval.scratch -- python path/to/script.py` and write disposable media to `VREPORT_EVAL_TMP`. The directory is removed on exit. Keep frozen inputs and evidence outside it. See [evaluation storage](report-evaluation.md#评测下载与留存).
