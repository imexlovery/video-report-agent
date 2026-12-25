# Video Report Agent · Public Core

[简体中文](README.md) | English

Turn a video or transcript into a self-contained HTML report. Choose **Standard** for a detailed explanation or **Brief** for the conclusions, evidence, and caveats.

- **Video links** Core accepts single videos from Bilibili, YouTube, Douyin, and Xiaohongshu. It looks for subtitles first. If none are usable, it transcribes the audio with Paraformer V2 by default. You can [switch to Qwen or use local MLX Whisper](docs/cli.en.md#configure-the-model-and-asr). For supporter-only Bilibili videos with a verified preview, automatic selection can produce a report labeled with the preview range.
- **Local MP4 files** [Astra](#astra-mp4) can listen to the original audio and inspect frames without a transcript. For a chart or a live demo, you can keep selected frames alongside the explanation and revisit the relevant passages in a local player.
- **Existing text** Give the [`video-report` Skill](src/video_report_agent/skills/video-report/SKILL.md) and your transcript, subtitles, or long-form text to your own AI agent. The Skill includes editing guidance, source checks, and templates for both modes.

## See the result

GPT-6.2 Sol generated this Standard report about Walter Pitts and the early history of neural networks. It explains AND, OR, and inhibition through a bubble tea example, then uses a generated diagram to show how signals feed back through a neural loop.

<a href="docs/examples/report.png"><img src="docs/images/report-preview.png" width="460" alt="Light report preview beginning with the title and introduction. Click for the full image."></a>

[Full HTML report (Chinese)](docs/examples/report.html) · [Light PNG](docs/examples/report.png) · [Dark PNG](docs/examples/report-dark.png)

Download the HTML from GitHub and open it in a browser. The report follows your system theme by default. Use the button in the upper-right corner to switch themes.

## Choose how to use it

| What you want to do | Start here |
|---|---|
| Generate a report online | [Open VReport](https://vreport.tri4t.xyz) |
| Turn an existing transcript, subtitles, or long text into a report | [Download Skill ZIP v0.7.0](https://github.com/imexlovery/video-report-agent/releases/download/skill-zip-v0.7.0/video-report-skill-v0.7.0.zip) for your own AI agent |
| Transcribe or generate a report locally from a video link | [Use the full CLI](#option-2-run-the-complete-cli-pipeline) |
| Read a local MP4 without transcribing it first | [Run Astra with Next](#astra-mp4) |
| Write a new report from a Core `transcript.md` | [Run Next with `--transcript`](docs/cli.en.md#next-player) |

<a name="option-1-use-your-own-coding-agent"></a>

## Option 1: use your own AI agent

You’ll need an AI agent with a configured model and access to read and write local files.

1. <a name="2-get-the-complete-skill-directory"></a>Download and unzip the Skill ZIP above. Keep the entire `video-report/` directory together.
2. <a name="1-prepare-a-complete-transcript"></a><a name="3-ask-the-agent-to-generate"></a>Open your AI agent in the extracted directory and try the bundled transcript with this prompt:

   ```text
   Read video-report/SKILL.md and use standard mode.
   Read all of examples/transcript.md and treat it as read-only input.
   Preserve important conditions, numbers, and attributions.
   Write a self-contained HTML report to output/report.html.
   ```

3. Open `output/report.html` in your browser.

The ZIP contains the templates from the tagged release. For the latest edits, copy the [entire Skill directory](src/video_report_agent/skills/video-report/) from this checkout.

<a name="how-the-template-skill-works"></a>The [report Skill](src/video_report_agent/skills/video-report/SKILL.md) provides separate reading rules and templates for Standard and Brief. Replace the example path with your own transcript to run it on new material. Use `brief` in place of `standard` for a shorter read focused on the main findings and evidence. See the [Skill ZIP guide (Chinese)](docs/skill-bundle/README.md).

## Option 2: run the complete CLI pipeline

<a name="install"></a>Start with Python 3.12, uv, FFmpeg and FFprobe. Follow the [installation guide](docs/cli.en.md#install) and <a name="configure-the-model-and-asr"></a>[configure your model and transcription](docs/cli.en.md#configure-the-model-and-asr). The default Pi workflow also needs Node.js 22.19.0 or later and Pi.

<a name="generate-and-read"></a>**From a video link** Replace the example URL and run one of these commands from the repository root.

Before using Next, create a private [config/next/models.json](docs/report-runtime.md#按模型配置参数). The command below uses the alias `writer`.

```sh
# Pi
uv run video-report generate 'https://www.bilibili.com/video/BV...' --runtime pi

# Next
uv run video-report generate 'https://www.bilibili.com/video/BV...' --runtime next --provider openai-codex --model writer
```

Both commands use the transcript. Open `runs/<run-id>/report.html` when the run finishes. Core also tries to export a full-length PNG. Add `--report-mode brief` for a shorter report, or use [`transcribe`](docs/cli.en.md#generate-and-read) for text alone.

- **Pi** is the default when `VREPORT_RUNTIME` is unset. It runs the Skill with DeepSeek V4.1 Flash (`deepseek` / `deepseek-flash`) by default. To switch models, set `PI_PROVIDER` and `PI_MODEL` in `.env` and configure credentials for that provider.
- **Next** lets one agent check sources and revise the draft. Core renders the page. Choose a provider explicitly. The examples use the Codex CLI signed in with ChatGPT. [Other providers](docs/cli.en.md) use their own API keys. Cloud transcription is billed separately.
  Set input capabilities, reasoning levels and output budgets per model in [Next configuration](docs/report-runtime.md#按模型配置参数). Inspect the resolved settings offline with `video-report-next --describe`.

<a id="astra-mp4"></a>

### Read a local MP4 with Astra

[Install](docs/cli.en.md#install) Python 3.12, uv, FFmpeg and FFprobe. Run `uv sync` in the repository root and sign in to the Codex CLI with ChatGPT. This command runs without Pi or ASR. Use a new output directory and an MP4 up to 100 minutes long. The audio and video tracks must start and end together.

```sh
uv run video-report-next --provider openai-codex --model gpt-6.3-astra --thinking low --mp4 source.mp4 --output runs/original
```

Open `runs/original/report.html`. For Standard, add `--stills` to let Astra include selected frames or `--review-player` to save a separate `review.html`. Open it and select the same MP4 to check a passage against the video. For a text-only overview, use `--brief` without either option.

Only use media you may share with the model. Standard reports on both Astra playback routes follow the order of the video and retain its groups and individual entries. Codex sends requested audio and frames from a local player. The [Responses API option](docs/cli.en.md#next-player) incurs API charges and uploads video by default. Add `--video-execution client` to keep the file local and send only frames and audio selected by Astra.

<a name="optional-tools-and-capabilities"></a>

<a name="report-generation-tools"></a>

### Pi report generation tools

| Tool and flag | What it does |
|---|---|
| **Diagram generation** | In Standard, the AI agent can request an SVG to explain a mechanism, sequence, or relationship. Core embeds it in the report. |
| **Term verification** `--term-correction` | Checks names and technical terms against video metadata first, then looks up web sources when needed. The original transcript is preserved. |
| **Visual context** `--visual-enhancement` | Samples nine frames from a Bilibili video and uses an image-capable model to describe details beyond the transcript. |
| **Report inspection** `--report-inspection` | Returns structural checks, source references, and available screenshots from the draft to the same AI agent for revision. |
| **Style editing** | Runs a separate prose edit for smoother sentences and transitions. On by default. Use `--no-style-edit` to skip it. |

[Next](docs/cli.en.md) uses different tools and defaults. For example, separate style editing is off by default for Standard transcript reports. Enable it with `--style-edit`.

To prepare source material, use `preflight` to check a link or `fetch-source` to collect subtitles when available or extract audio. See the [CLI guide](docs/cli.en.md#optional-tools-and-capabilities) for defaults, limits, and Python options.

## Development and further reading

For development, [enable Git hooks and reproduce CI checks](docs/ci.md) (Chinese). Commits check staged files. Pushes check the outgoing revisions.

- [CLI guide](docs/cli.en.md) · <a name="choose-subtitle-and-transcript-sources"></a>[Subtitle and transcript sources](docs/cli.en.md#choose-subtitle-and-transcript-sources) · <a name="unified-source-access"></a>[Link checks and local acquisition](docs/cli.en.md#unified-source-access) · <a name="douyin-and-xiaohongshu-acquisition"></a>[Douyin and Xiaohongshu acquisition](docs/cli.en.md#douyin-and-xiaohongshu-acquisition)
- <a name="configure-search-for-term-correction"></a>[Search for term correction](docs/cli.en.md#configure-search-for-term-correction) · <a name="runtime-and-data"></a>[Runtime and data](docs/cli.en.md#runtime-and-data)
- [Core documentation (Chinese)](docs/README.md) · [Report evaluation](evals/report-review/README.md) · [Temporary evaluation files](docs/report-evaluation.md#评测下载与留存)

Public Core maintains the generation pipeline and report Skill. A separate web service runs the website and manages accounts and credits.
