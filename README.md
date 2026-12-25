# Video Report Agent · 公开核心

简体中文 | [English](README.en.md)

把视频或文字稿整理成一份可以离线阅读的 HTML 报告。想看完整论证和操作步骤，选 **Standard 精读**。想先了解结论、依据和限制，选 **Brief 速览**。

- **视频链接**　支持 B 站、YouTube、抖音和小红书的单视频。Core 优先取字幕，缺少可用字幕时默认用百炼 Paraformer V2 转写音频。也可以[切换到 Qwen 或在本机使用 MLX Whisper](docs/cli.md#配置模型与转写)。B 站充电专属视频有可核实的试看段时，自动选源可生成标注范围的试看报告。
- **本地 MP4**　[Astra](#astra-mp4) 可以直接听原声、看画面。遇到图表或操作演示，精读报告可以把关键画面放在讲解旁边，还能另存核对页，逐段回看原片。
- **已有文字稿**　把转写、字幕或长篇文本连同 [`video-report` Skill](src/video_report_agent/skills/video-report/SKILL.md) 交给自己的 AI Agent。Skill 提供内容取舍、来源核对规则和两套阅读模板。

## 先看成品

《沃尔特·皮茨：用逻辑解释大脑，怎样启发了计算机》是一份由 GPT-6.2 Sol 生成的 Standard 报告。它用点奶茶解释「与」「或」和「抑制」，再用独立图示说明神经元闭环中的信号回传。

<a href="docs/examples/report.png"><img src="docs/images/report-preview.png" width="460" alt="浅色报告预览，从标题和导语开始，点击查看完整长图"></a>

[完整 HTML 报告](docs/examples/report.html) · [浅色长图](docs/examples/report.png) · [深色长图](docs/examples/report-dark.png)

从 GitHub 下载 HTML，用浏览器打开。报告默认跟随系统配色，也可以用右上角按钮切换。

## 选择使用方式

| 你想怎么用 | 从这里开始 |
|---|---|
| 想在线生成报告 | [打开 VReport](https://vreport.tri4t.xyz) |
| 已有转写、字幕或长篇文本 | [下载 Skill ZIP v0.7.0](https://github.com/imexlovery/video-report-agent/releases/download/skill-zip-v0.7.0/video-report-skill-v0.7.0.zip)，交给自己的 AI Agent |
| 有视频链接，想在本地运行 | [使用完整 CLI](#方式二运行完整-cli-流水线)，生成转写或报告 |
| 已有本地 MP4，想跳过转写 | [用 Next 让 Astra 自主读片](#astra-mp4) |
| 已有 Core 生成的 `transcript.md`，想重新写一份报告 | [用 Next 直接读取转写](docs/cli.md#next-player) |

<a name="方式一交给自己的-coding-agent"></a>

## 方式一：交给自己的 AI Agent

用一个已配置模型、能读写本地文件的 AI Agent 即可试用。

1. <a name="2-获取完整-skill-目录"></a>下载并解压上面的 Skill ZIP，保留完整的 `video-report/` 目录。
2. <a name="1-准备完整转写"></a><a name="3-发送生成指令"></a>在解压目录打开 AI Agent，用包里的示例转写试跑。发送下面这段指令：

   ```text
   读取 video-report/SKILL.md，使用 standard 模式。
   完整阅读 examples/transcript.md，将示例转写作为只读输入。
   保留重要条件、数字和归属，生成自包含 HTML，写入 output/report.html。
   ```

3. 用浏览器打开 `output/report.html`。

下载包里的模板随版本固定。想用仓库里的最新改动，可以直接复制[整个 Skill 目录](src/video_report_agent/skills/video-report/)。

<a name="模板-skill-如何工作"></a>[报告 Skill](src/video_report_agent/skills/video-report/SKILL.md) 为 Standard 和 Brief 提供各自的阅读规则与模板。换成自己的转写时，替换输入路径即可。想先看主要结论和依据，可把 `standard` 改成 `brief`。详见 [Skill ZIP 使用说明](docs/skill-bundle/README.md)。

## 方式二：运行完整 CLI 流水线

<a name="安装"></a>准备 Python 3.12、uv、FFmpeg 和 FFprobe，按指南[安装 CLI 和运行依赖](docs/cli.md#安装)，再<a name="配置模型与转写"></a>[配置报告模型和转写](docs/cli.md#配置模型与转写)。使用默认流程还要安装 Pi 和 Node.js 22.19.0 或更新版本。

<a name="生成与查看"></a>**从视频链接生成**　在仓库目录任选一条命令，把示例地址换成你的视频链接。

Next 需要先创建私有的 [config/next/models.json](docs/report-runtime.md#按模型配置参数)。下方命令使用其中的 `writer` 别名。

```sh
# Pi
uv run video-report generate 'https://www.bilibili.com/video/BV...' --runtime pi

# Next
uv run video-report generate 'https://www.bilibili.com/video/BV...' --runtime next --provider openai-codex --model writer
```

两条命令都从文字稿生成报告。完成后打开 `runs/<run-id>/report.html`，Core 还会尝试导出 PNG 长图。想看速览，加 `--report-mode brief`。只需要文字稿，用 [`transcribe`](docs/cli.md#生成与查看)。

- **Pi**　未设置 `VREPORT_RUNTIME` 时默认使用 Pi，由它运行报告 Skill。默认模型是 DeepSeek V4.1 Flash（`deepseek` / `deepseek-flash`）。换模型时，在 `.env` 中修改 `PI_PROVIDER` 和 `PI_MODEL`，并配置对应凭证。
- **Next**　由同一个 AI Agent 核对材料、写作和修订，Core 负责排版。需要明确选择渠道。这里的示例用已通过 ChatGPT 登录的 Codex CLI，也可配置[其他模型接口](docs/report-runtime.md#配置和计费边界)。云端语音转写另行计费。
  用 [Next 模型配置](docs/report-runtime.md#按模型配置参数)设置输入能力、思考档位和各阶段输出预算。用 `video-report-next --describe` 离线核对实际设置。

<a id="astra-mp4"></a>

### 用 Astra 直接读本地 MP4

[安装](docs/cli.md#安装) Python 3.12、uv、FFmpeg 和 FFprobe。在仓库目录执行 `uv sync`，用 ChatGPT 账号登录 Codex CLI。准备一段不超过 100 分钟、原声与画面起止对齐的 MP4，指定一个尚不存在的输出目录。这个入口无需 Pi 或预先转写。

```sh
uv run video-report-next --provider openai-codex --model gpt-6.3-astra --thinking low --mp4 source.mp4 --output runs/original
```

打开 `runs/original/report.html` 阅读。精读时加 `--stills`，允许 Astra 选取看过的画面插入正文。加 `--review-player` 会另存 `review.html`，在浏览器里选回同一份 MP4，点击段落即可回看对应片段。想要无图速览，单独加 `--brief`。

只处理允许交给模型的素材。Astra 原片精读按视频讲述顺序组织，保留分组和各项定位。Codex 通过本地播放器按需发送音频和画面。改用 [Responses API](docs/report-runtime.md#让-astra-自主读一个-mp4) 会产生 API 费用，默认上传视频，选择 `--video-execution client` 时由 FFmpeg 按 Astra 的请求提供指定音画，原片留在本地。

<a name="报告流程中可选的工具与能力"></a>

<a name="报告生成工具"></a>

### Pi 报告生成工具

| 工具与开关 | 能做什么 |
|---|---|
| **独立绘图** | Standard 中由 AI Agent 按需发起，把机制、步骤或关系画成 SVG 并嵌入正文。 |
| **术语求证** `--term-correction` | 先用视频信息核对人名、产品名和专业术语，证据不足时查找网页来源，保留原始转写。 |
| **画面辅助** `--visual-enhancement` | 从 B 站视频抽取 9 帧，用支持图片输入的模型生成画面描述，补充字幕里的演示信息。 |
| **报告检查** `--report-inspection` | 把初稿的结构检查、来源定位和可用截图反馈给同一个 AI Agent，供它集中修订。 |
| **文风校订** | 单独整理句子和段落衔接，减少生硬转述。默认开启，可用 `--no-style-edit` 关闭。 |

Next 的[工具和检查方式](docs/report-runtime.md#任务权限与交付检查)有所不同。例如，转写精读默认关闭独立文风校订，可用 `--style-edit` 开启。

只想准备素材时，可以用 `preflight` 检查链接，或用 `fetch-source` 获取可用字幕，缺少字幕时提取音频。各工具的默认值、限制和 Python 参数见 [CLI 使用指南](docs/cli.md#报告流程中可选的工具与能力)。

## 开发与进一步阅读

开发时可[启用 Git 钩子并复验 CI](docs/ci.md)，提交前检查暂存内容，推送前检查待推送版本。

- [CLI 使用指南](docs/cli.md) · <a name="选择字幕与转写来源"></a>[字幕与转写来源](docs/cli.md#选择字幕与转写来源) · <a name="统一链接检查与用户电脑取材"></a>[链接检查和本机取材](docs/cli.md#统一链接检查与用户电脑取材) · <a name="抖音与小红书取材"></a>[抖音与小红书取材](docs/cli.md#抖音与小红书取材)
- <a name="术语纠错的搜索服务配置"></a>[术语搜索配置](docs/cli.md#术语纠错的搜索服务配置) · <a name="运行与数据约定"></a>[运行与数据](docs/cli.md#运行与数据约定)
- [Core 项目文档](docs/README.md) · [报告评测](evals/report-review/README.md) · [评测临时文件](docs/report-evaluation.md#评测下载与留存)

公开 Core 维护生成流水线和报告 Skill，网站、账户与额度由独立的 Web Service 维护。
