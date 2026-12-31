# Core 当前架构

运行参数以调用方环境和任务保存的输入为准；本文描述当前实现，安装与配置入口见 [README](../README.md)。

## 模块与执行流程

`CLI / 调用方 → execution → 独立 Python Worker → pipeline → Pi RPC（默认）或 Next → HTML → Chromium PNG`

| 模块 | 当前职责 |
|---|---|
| [cli.py](../src/video_report_agent/cli.py)、[execution.py](../src/video_report_agent/execution.py) | CLI 参数、Worker 进程组、期限与取消监督 |
| [pipeline.py](../src/video_report_agent/pipeline.py) | 创建输入和状态，顺序组织下载、转写、生成、截图与错误落盘 |
| [ingest.py](../src/video_report_agent/ingest.py)、[audio.py](../src/video_report_agent/audio.py) | 来源验证、Bilibili 分 P 元数据预查询、视频或音轨下载、16 kHz 单声道音频、时长与静音检测 |
| [asr.py](../src/video_report_agent/asr.py)、[paraformer.py](../src/video_report_agent/paraformer.py) | 本地/云端 ASR、云任务轮询、两段结果与时间戳合并 |
| [transcript.py](../src/video_report_agent/transcript.py)、[transcript_foundation.py](../src/video_report_agent/transcript_foundation.py) | 来源事件、规范单元、可选字幕/OCR 融合 |
| [visual.py](../src/video_report_agent/visual.py) | 视觉专用视频轨、抽帧、带时间戳的画面描述及报告读取约定；实验脚本复用此模块 |
| [pi.py](../src/video_report_agent/pi.py)、[产品 Skill](../src/video_report_agent/skills/video-report/SKILL.md) | 选择模式资产、Pi RPC 和完成判断；Skill 规定内容与表达 |
| [report_diagram.ts](../src/video_report_agent/report_diagram.ts)、[diagram.py](../src/video_report_agent/diagram.py) | 主 Agent 按需委派独立绘图会话，程序将 SVG 嵌入指定位置 |
| [report_content.py](../src/video_report_agent/report_content.py)、[report_image.py](../src/video_report_agent/report_image.py) | 原始简介处理、HTML 后处理与长图导出 |
| [style_edit.py](../src/video_report_agent/style_edit.py)、[style_source.ts](../src/video_report_agent/style_source.ts) | 一次独立文风校订、按来源单元核对与安全合并 |
| [storage.py](../src/video_report_agent/storage.py) | SQLite 正文、执行身份、缓存认领与结构化事实；支持调用方活动事务 |
| [reuse.py](../src/video_report_agent/reuse.py)、[retention.py](../src/video_report_agent/retention.py) | 兼容输入复用与媒体清理 |
| [trace.py](../src/video_report_agent/trace.py)、[usage.py](../src/video_report_agent/usage.py) | 阶段事件、调用用量和费用估算缓存 |
| [inspect_report.py](../src/video_report_agent/inspect_report.py)、[evaluate_report.py](../src/video_report_agent/evaluate_report.py) | 程序检查与受控比较；不提供自动语义验收 |
| [report_eval](../src/video_report_agent/report_eval/) | 独立[报告评测](report-evaluation.md)，V2 按需生成对照、取证和评审，V3 只读汇总实验与历史校准，均不接入产品调用链 |

自动路由先确定可用来源，再按来源尝试完整转写复用；确需 ASR 时才检查媒体与 ASR 复用。随后构建完整转写供 Agent 阅读。单任务主链路顺序执行，长音频 ASR 的两段并发不改变单 Agent 架构。没有向量检索或多 Agent 调度。

下载由 `ingest.py` 监督 `download_worker.py` 中的 yt-dlp，通常最多两次尝试、合计 120 秒运行预算，随后做有限进程清理。每 30 秒检查进度：最近 10 秒无进展，或未到 90% 且 ETA 不在 30 秒以内时，首轮中断并重新解析，优先选择平台返回的不同备用 URL；无备用则使用新解析的主 URL。第二轮不再增加重试。抖音音频取材优先选择 download_addr，失败或缺音轨时在同一预算内切换至独立音频或其他混流。备用流也缺音轨或无法读取时，最多再尝试一次次优混流。转写所需媒体在下载后及历史缓存复用前用 ffprobe 检查音轨。保持断点续传和外层 Worker 进程组，关闭 yt-dlp 内部额外重试，网络等待上限 10 秒。`download.log` 持续保留进度与切换原因，不打印签名媒体 URL。120 秒是体验预算，不是所有视频都能在此范围内完成的保证。

## Next 离线重排与独立运行时

[模型记录](../src/video_report_agent/report_runtime/models.py)从 `config/next/models.json` 按别名加载。`scope.bind` 绑定本次授权的主备记录，队列元数据只保存版本引用。CLI、Web、Worker 和任务容器按同一套字段检查权限与预算。模型目录仅供主动查询，刷新不会改变已配置记录。

执行入口可用 `VREPORT_TASK_ISOLATION=docker` 单独隔离 Next 作者。与 Pi 复用任务监督器、独立网络、只读镜像和资源上限。只挂载本次临时目录，按受理时的授权通过标准输入传递凭据，原片在本次目录内硬链接。控制端退出后先确认挂载释放，再恢复回执并回收临时材料。作者只访问本次提供的工具。查词、浏览器检查与上传清理见[运行时说明](report-runtime.md#任务权限与交付检查)。


[`next_report`](../src/video_report_agent/next_report/) 是 [`video-report next`](cli.md#next) 的独立入口。直接读取 Core 的 `transcript.md`。可选音画记录按单元 ID、原文摘录和时间交集定位。原稿与观察保留各自的编号、状态和冲突指向。准备输入时只在对应原文之后插入一次局部记录。没有记录的转写整体原样使用。程序只校验定位关系，无法判定哪种说法正确。

`--generate` 在默认 Pi 配置下使用 [Next 写作要求](../src/video_report_agent/next_report/writing.txt)，通过 Local Pi RPC 一次提交完整输入，不提供文件或命令工具。与原入口共用进程管理、事件消费和完成判断。只取正常结束的最终助手文本。导入旧稿直接从正文处理开始，无 Pi 会话。程序按允许的语义标签重建正文、校验引用，把文字来源与音画来源分别写进 `data-source-units` 和 `data-source-evidence`，最后套用内置阅读器。转写与核查记录留在工作目录，未绑定的导入稿不补造出处。

显式选择 [Next 运行时](report-runtime.md) 时，URL 任务或本地转写、原生音画共用一个 [Writer](../src/video_report_agent/report_runtime/agent.py)。它按任务授权和模型能力开放工具，作者逐轮决定下一步。Session 固定 Provider 和预算，复用现有证据、结构校验和阅读器。精读时，作者接收精简组件说明并选择结构，[Standard 渲染器](../src/video_report_agent/next_report/standard.py)在本地复用同一份模板，组装主题、时间、目录和引用。旧的固定流程仍可显式选择。

独立 [`video-report-next --mp4`](cli.md#next-player) 入口把原片绑定到[播放器](../src/video_report_agent/report_runtime/playback.py)或托管视频工具。作者决定何时读哪里，[取材记录](../src/video_report_agent/report_runtime/original.py)按返回的通道与时间校验引用。URL 流程只在明确选择原片后启用[按体积选档](../src/video_report_agent/video_formats.py)。本地播放器按需读片，Responses 的[客户端读片](../src/video_report_agent/report_runtime/client_video.py)复用本地播放器，按模型请求解码，随下一次请求交回音画。服务端模式在上传前[按时长、调用预算和实际大小分段或转码](../src/video_report_agent/report_runtime/upload_media.py)，详见[原片说明](report-runtime.md#让-astra-自主读一个-mp4)。

原片模式默认开启连续长段提示。有效交稿存在明显堆叠、未主动审稿且还有余量时，原作者可选择保留或局部修改。程序按解析后的正文块保护未选内容。独立的 `--review-player` 选项只在渲染时增加一份 `review.html`。它读取浏览器内选择的本地文件，不在阅读稿中加入播放器，不触发模型回听。

直接处理本地转写的入口写入独立新目录，无共享缓存或数据库操作。输入须能放进所选模型的上下文。Next agent 精读可用同一渠道在余量内请求一幅局部图示，程序校验后嵌入。启用原文查词的简写编号转写精读可由作者选点[局部查证](report-runtime.md#按需查证与局改)，订阅渠道允许这一步与独立绘图同时进行。可选的独立[文风校订](report-runtime.md#独立文风校订)在图示之后使用同一渠道的新请求，不启动 Pi。普通 URL 入口沿用原有下载、转写及持久化。显式选择原片的本地任务单独下载音画文件，直接进入 Astra，跳过转写及相关缓存。原片精读的时序和分项要求由 Next 作者统一使用，取材协议由各渠道处理。续读或审稿可随动作[选读写作细则](report-runtime.md#让-astra-自主读一个-mp4)，由同一作者在余下轮次完成。

## 任务数据与接口

Standard 与 Brief 题头来源均按实际平台、作者、原视频完整标题和 URL 展示；共用 Skill 从来源元数据／链接确定平台，产品沿用 `input.json.attribution`，未知字段省略，不默认 Bilibili。此规则作用于后续生成，不重写已有报告。

视频简介由取材快照保存到任务元数据；报告填充与术语修正优先使用 `input.json` 的非空简介，缺失时回退到下载元数据。简介原文转义后放入默认收起的折叠区；无可用简介时省略。Docker 检查预览使用同一份简介。平台未返回简介时不编造。

统一平台入口为 `source_access.py`：`resolve_source` 解析链接／分享文本，`preflight_source` 始终匿名验证字幕正文或媒体地址的少量字节，`prepare_source` 在明确权限限制后按授权使用用户电脑上的登录态。CLI 自动模式设置 `source_access=True`；浏览器名／Cookie 文件路径只通过 Worker 环境传递，任务仅记录是否允许登录。网站以匿名检查结果判断视频能否提交。B 站通过稿件权限与播放格式识别充电试看。取各清晰度一致的分段总长或 DASH 时长，无法确认范围则不给出可用结果。公开字段 `preview` 含 `full_duration_ms` 和 `duration_ms`，顶层 `duration` 是可用秒数。下载地址刷新时重查范围，下载后用 FFprobe 核对时长，偏差超过 2 秒则停止。缓存按试看范围分开，HTML 和长图在标题前标注范围。账号实际付费权益由平台决定，完整付费访问尚未实测。YouTube 会员样本匿名检查的问题暂存于 [PLAN](PLAN.md)。

`prepare_source_result` 在同一次匿名检查中通过 `on_metadata` 提前返回视频信息，最终分别提供公开检查结果与服务端素材快照；`preflight_source` 只取公开部分。YouTube 单次解析同时提供元数据、字幕轨和媒体格式，字幕正文优先获取；无字幕时只读取少量媒体字节验证可访问性，不提前下载完整音视频。调用方可以把可信素材传给 `create_run(prepared_source=...)`，任务复用已取得的元数据与字幕正文。无字幕时，10 分钟内的媒体格式通过临时 `--load-info-json` 文件交给 yt-dlp，避免再次解析视频页；过期或下载失败时重新解析。格式快照过滤 Cookie／Authorization 等凭据，临时文件在下载结束时删除。

素材保存在 SQLite 的 `source-preparation.json` 文档中，不导出到报告或 Agent 工作目录；Worker 读取后移除数据库文档中的临时媒体地址，字幕正文仍可参与任务复用。取消确认不创建 Core 任务，预检查缓存生命周期由调用方管理。

抖音与小红书取材入口为 `fetch-douyin` / `fetch-xiaohongshu`。平台模块负责受限分享链接解析、匿名元数据与字幕发现；`platform_media.py` 保存规范字幕，缺少可用字幕时复用受监督 yt-dlp 下载和 FFmpeg 音频提取。抖音自动取得访客身份并补齐详情请求签名；小红书保留分享访问参数并解析 `mediaV2` 字幕。仅明确的登录要求触发用户本机浏览器或文件 Cookie 回退；链接无效、签名失败不触发登录。凭据按平台域筛选，不发送到媒体 CDN；下载临时文件在结束后删除。本机备用导出脚本仅保存 0600 文件，不上传凭据。输出按视频 ID 分隔，`media.json` 记录来源和 auth_mode；不创建流水线任务，不执行 ASR、Pi 或报告。

YouTube 单视频走自动选源路径，由 [youtube_subtitles.py](../src/video_report_agent/youtube_subtitles.py) 读取原语言作者字幕或原语言自动字幕，无可用字幕再下载音轨，默认使用 Paraformer V2（中文、英文语言提示）。复用规范转写、缓存和 `TRANSCRIPT_READY` 终态。见 [文字稿来源](subtitle-sources.md#youtube-单视频)。

默认 Web/CLI 的 Bilibili `auto` 依次尝试作者字幕轨、`ai-zh`、Paraformer V2。任一字幕正文可用即结束采集。视频通过取材检查但没有可用字幕时，生成阶段可用 Worker 配置的 `BILIBILI_SESSDATA` 或 `BILIBILI_SUBTITLE_BROWSER` 补查字幕；媒体下载沿用原有访问路径。Local 可主动使用自选来源。自选文字稿入口接收有序的 `transcript_sources`：ASR、非 AI 字幕轨、B站 `ai-zh`。第一路可用来源提供时间轴，其余已选来源参与局部校对；未选 ASR 时跳过媒体下载、音频提取与 ASR。字幕获取、来源状态、缓存及对照命令见 [可选文字稿来源](subtitle-sources.md)。`transcribe` 在 `TRANSCRIPT_READY` 结束，不解析独立绘图配置，也不启动后续 Agent/报告阶段；旧显式 ASR-only/fused 调用保持兼容。

`create_run` 登记数据库中的输入与初始状态，再导出任务材料；独立运行默认 `runs/state.sqlite3`，嵌入调用显式传 `database_path`。受监督 execution 原子认领 run，并把数据库路径与执行 ID 传给可信 Python Worker。调用方持有业务事务时，Core 方法使用同一个 `db`，不另开连接或提交；提交后才导出与派发。详见 [SQLite 存储](sqlite-storage.md)。

视频、任务、ASR/cloud task、来源事件、规范单元、转写正文、报告 HTML、缓存和结构化统计入库。`input.json`、`status.json`、转写和 HTML 是可重建执行导出；媒体、PNG、资源、Pi 会话/配置快照和原始诊断仍存文件。SQL 缓存区分下载、ASR 和完整转写，认领记录生产 run、执行 ID 与 deadline；READY 正文原子保存，活跃生产者不能被接管，退出后释放未完成占用，旧 ID 不得覆盖后续生产者。Astra 原生 URL 任务在成功、失败或取消后立即清理下载的音视频和残片，其他模式的媒体与中断下载残片沿用七天/数量策略。清理失败会记录日志，保留任务交付状态供后续清理重试。清理同步产物可用状态，保留 READY 转写和报告 HTML。

ASR 片段编号保留原始来源位置，过滤空白或无效片段后允许间断；复用检查要求编号严格递增，不要求从零连续编号。局部校对采用 `local-span-fusion.v2`。多个候选替换范围交叠或同一范围的替换内容不一致时，保留锚点原文并记录未决候选。相邻且不重叠的替换可独立采用。旧版完整转写缓存不再命中，原有 ASR 缓存仍可复用。发现 ASR 缓存内容损坏时，只作废读到的那条记录。重新认领成功后才能发起识别。生成、迁移和命中完整转写缓存时都按转写文件清单筛选，任务预检、云端任务 ID 和术语校订只留在原任务。

### 可选画面辅助理解

任务参数 `visual_enhancement` 默认 `false`，CLI 对应 `--visual-enhancement`。开启后，在完整转写准备好之后执行 `visual` 阶段，再进入原有 Pi 生成。命中转写缓存也会执行此阶段，原字幕与规范单元保持不变。

Next 本地转写开启局部带声核查时，先复用含声画的媒体。未命中且不属于试看时，单独下载同一分 P 的音画文件，保留 ASR 文件与元数据。发送前核对首条音轨与视频轨的起点，能读到分轨时长时还核对时长差。缺轨或明显错位时停止取证并报告错误。试看任务只取已确认范围内的媒体。静帧与本地 OCR 仍可使用无声视频。

Pi 优先使用已有的主视频媒体；需要另取视频轨时，以所选分 P 的 CID 从 Bilibili API 获取，保存为 `download/visual.mp4`，与 ASR 的 `download/source.*` 分开。当前按 9 个等分时间窗中心取解码帧，以实际 PTS 记录时间。一次图文请求读取各帧和附近 ±15 秒字幕，生成独立观察；使用本次主报告 `PiRunner` 已解析的 provider、model、思考档位与认证覆盖，由 `visual_request.mjs` 通过 Pi ModelRuntime 调用，复用项目模型配置、API Key／OAuth 与代理设置。模型须实际支持图片，配置 `input` 须包含 `image`，缺少时在发出请求前报错；不切换视觉供应商。

`visual/observations.jsonl` 与原转写平行保存，报告模型沿用调用方原选择，只读取描述文本；视觉来源用 `data-source-frames`，口述用 `data-source-units`。Docker 生成目录只接收描述文本和开关，不传帧图片，也不为视觉预处理额外传入凭据。视觉准备失败时任务失败，保留诊断，不自动重试或切换模型。

帧图片沿用资源产物保存，视觉专用视频沿用媒体清理；描述、清单、Pi 规范响应和用量保存为运行文档。`usage.py` 按实际 provider/model 将视觉请求与报告请求合并计数和估算费用，价格缺失时计入未定价调用；历史 DeepSeek 直接调用用量仍可读取。视觉子进程未启动时记 0 次，超时或缺少有效回执时次数未知，两者都不计入已确认调用。策略修改集中在 `visual.py`，独立实验入口仍保留在 `evals/sparse-visual/`。

规范单元具有 ID、时间范围与来源关系，`transcript.md` 为模型可读视图；报告的 `data-source-units` 用来定位来源，不能单凭绑定合法判断内容忠实。

`run.trace.jsonl` 记录下载、FFmpeg、ASR、转写、Agent、截图阶段；`pi.events.jsonl` 记录模型与工具事件。两层保留各自职责。

当调用方为单个任务提供 `model_recovery` 时，PiRunner 额外写入 `model-attempts.jsonl`：逐次追加模型请求的 provider/model、时间、结束原因、可用用量和供应商 request ID，不复制请求正文。新请求另保存发送 payload 的 `input_bytes`，结束时保存已接收文本、推理和工具参数的 `output_bytes`，供调用方独立粗估缺失用量的成本；这些字节数不是供应商 Token 用量，进程被终止而没有结束事件时输出大小仍未知。可恢复的请求错误会在同一个 Pi 进程和 session 中通过 `set_model` 与新 prompt 续跑；保留有效历史和已写文件，重新发起模型请求，不从失败输出的 token 位置接续；这条路径用任务级 Pi 配置关闭 Pi Agent / Provider 自动重试，不修改共享设置。没有 recovery policy 的 CLI/Local 调用保持原行为。

连接错误 `Connection error.` 属可恢复的瞬态故障。初始模型遇到慢速瞬态故障或 `AccessDenied.Unpurchased` 时直接切备用；备用模型首次发生瞬态故障（包括慢失败）或首次失败为输出检查拒绝时，可在该模型续试一次。所有续试共用调用方的恢复次数和剩余时间预算，切换后不返回初始模型；输入检查拒绝、未知错误等未覆盖路径不会因还有预算就自动重试。失败次数按模型累计，不因中间成功的工具调用轮次清零。

调用方可另提供 `model_recovery.final_fallback`。它不改变初始/备用顺序；在明确的输入拒绝、输出拒绝或瞬态错误下，原策略无可用动作或已用完为原两模型预留的恢复机会时，切到最终模型。初始模型遇到 `AccessDenied.Unpurchased` 时也遵循最终模型的预留预算。总预算最后一次恢复留给它（无显式次数配置时三模型默认 3、两模型默认 2）。最终模型可正常进行多轮工具调用，但再失败不重试、不回切；剩余总时间不足 120 秒时仍不会接管。其余认证/额度错误、非法请求和未知错误会结束任务。结构化 `content_filter` 归为输出检查拒绝，明确的供应商 `internal_error` 归为瞬态故障，单独 HTTP 426 不作此推断。`task_result.recovery_stop_reason` 区分策略、次数、剩余时间和最终模型失败；取消及外层异常仍看 `failure_category`。

Agent 日志默认保留每轮结束消息与 usage、工具参数/结果、生命周期和错误，丢弃流式碎片、重复结束快照与原始推理正文。`request_trace.ts` 使用 Pi 的 `before_provider_request` 与非空 `thinking_delta` / `text_delta` / `toolcall_delta` 记录请求起点、首个有效响应和单调时钟延迟；经 RPC notification 传回 Python，不记录请求凭证或完整 payload。该值包含客户端、网络与供应商等待，不代表供应商纯推理时间；未提供这些钩子的历史日志保持未知。

`PI_TRACE_FULL=1` 额外写入 `pi.raw.events.jsonl` 供诊断；终态任务的原始流在清理时按 `PI_TRACE_FULL_MAX_AGE_DAYS`（默认 7，0 禁用）过期。精简日志与历史 `pi.events.jsonl` 不自动删除，Pi 自身会话保留策略不变。

## 完成与检查

生成 Skill 以具体对象、动作和关系直接成文，单一作者归属由题头承接；个人经历、多人分歧和第三方引用保留必要主体。图内只表达关系与必要标签，外部图注仅用短图名，补充论证在正文展开；强调框讲完内容即止，必要归属可用短署名，条件与结论合写。材料处理、生成及检查记录留在工作目录，来源折叠区只保留作品信息和必要定位映射。

Pi 报告收尾由两个独立任务开关控制：`report_inspection` 默认关闭，开启后由主 Agent 调用 `inspect_report` 并按需集中修订；关闭时写完初稿直接结束，不通过 Bash 另行检查。`style_edit` 默认开启，在主报告结束后、PNG 渲染前执行一次独立 Pi 文风校订；关闭时记录 `skipped` 并直接交付。校订复用最终完成主报告的模型、思考档位与认证，以初稿已表达的事实与含义为准，只改正文措辞，不重新裁定事实或添加解释句、限定、免责声明；同一会话复核修改，按来源 ID 查询转写仅用于理解措辞，含义不确定时保留原句。程序合并保护章节、图示、链接、来源、样式及可明确识别的数字和公式；局部冲突恢复该段，结构无法安全合并或校订失败时交付原稿。校订后直接保存 HTML。独立调用默认继续渲染长图，网站通过 `render_image=False` 在 HTML 交付时跳过长图渲染。`style/before.html`、`style/candidate.html`、`style/delivered.html`、差异和结果随任务保存；模型用量并入任务统计。Local/Docker 使用同一任务参数，CLI 提供 `--report-inspection`、`--style-edit` / `--no-style-edit`。程序合并检查不判断语义或完整性。

主报告优先委派具体事件或例子中的一个局部关系；主体、连线或限定过多时缩小选题，少用需猜含义的符号，背景、来源说明和证据分级留正文。独立图示用少量主体、最少连线和短标签直接表达，配色自由简洁。主 Skill 的语言规则以具体文字写入 `diagram.md` 并实际加载；正文、委派参数和图示均保留原文条件、时态与判断强度，条件下的强结论不逐层改弱，原文的可能性不升级为确定；具体前提表达一次，不自行加推演、尚未证实等评价。沿用单个独立绘图会话，不新增角色。

Standard 的任务输入 `diagrams` 默认 `true`，`false` 时不提供绘图工具；Brief 暂时始终关闭独立图示，包括已排队且保存了旧开关的任务。没有前端选择控件。主 Agent 决定图示必要性、位置、解释目标、局部上下文与来源 ID，至多调用一次 `generate_diagram`。扩展从完整转写提取指定原文，启动全新 Pi RPC 进程／会话，只加载独立绘图指引，不继承主会话历史、不提供任何工具。未配置独立绘图模型时，子会话沿用调用时的模型和思考档位；配置后使用保存的绘图模型。明确的瞬态请求错误由工具在同一会话内最多重试一次，认证或额度错误不重试，Pi 和供应商层不额外重试；两次请求共用 180 秒截止。绘图在后台与主报告撰写并行，工具立即返回插入标记；检查预览与主会话结束时等待绘图完成，随后程序内联嵌入 SVG、图注及来源绑定。产物与会话保存在 `assets/diagram/`；绘图失败、SVG 无效或缺少有效插入位置时，移除图示占位符并交付正常完成的正文，不把完整绘图过程交还主 Agent。

独立绘图同时设置 `DIAGRAM_PROVIDER` 与 `DIAGRAM_MODEL`，可选 `DIAGRAM_THINKING`；思考强度省略时沿用主会话。新任务将其保存为 `diagram_model_selection`，后续环境修改不改变排队任务；历史任务缺字段时继续沿用主模型。程序调用可通过 `create_run(diagram_model_selection={...})` 指定，传空字典可显式沿用主模型。此配置不改变主报告或术语 Web Search 的模型路由。

子会话按绘图模型的 provider 解析各自的 Pi 认证：OAuth 从链接的 `auth.json` 读取，不转成 `--api-key`；非 OAuth 模型保留 API Key 传递，包括同 provider 下只在父进程生效的临时 Key。不同 provider 使用各自已配置的 Key，不复用主模型的临时 Key。任务输入只保存 provider、model、thinking，不保存凭据。Docker 快照额外包含选定绘图模型及其 API Key，OAuth 仍只支持无隔离 Local；术语 Web Search 的 provider、模型与凭据继续独立配置。

子会话的请求与完成用量通过 RPC notification 写入同一 `pi.events.jsonl`，标记 `_agent_role: diagram`，参与现有费用汇总；这些事件不参与主会话的完成或模型恢复判断。针对实测出现的主 Agent 回读，扩展拦截常规 Read/Bash 对图示材料和检查 HTML 的直接访问，检查器返回 `diagram_count` 与 PNG 供确认；该路径约束不等于文件系统沙箱。取消和执行时限仍由原 Worker／任务容器负责，工具的取消信号同时停止绘图进程。独立会话仅隔离上下文，其输出的语义和布局仍需核对。

Pi consumer 等待 `agent_settled`，并要求最终 assistant 的 `stopReason == "stop"`；`agent_end` 可能出现在重试或压缩之前。受控续跑只处理调用方明确配置且可识别的模型请求错误，沿用当前 Pi session 和任务工作区；交付前解析 HTML，核对 html 和 body 的开闭及正文文字。内置双模式模板还排除题头、导航、来源折叠区和页脚，并检查未替换的模板字段。简介占位或边界错误计为报告校验失败。静态校验不执行脚本，也不判断 CSS 可见性或内容质量。整个 Worker 仍受调用方传入的总 deadline 限制。截图失败记录 `image_error`，HTML 仍可进入 `RENDERED`。

任务参数 `report_inspection` 默认关闭，开启后向同一 Agent 提供检查工具；`REPORT_REVIEW` 仅影响未显式指定 review 的独立 PiRunner，不覆盖任务开关。检查工具检查来源 ID 与布局，并返回转述、元叙述、正文作者姓名和明显重复句段的候选位置（章节、DOM 路径、来源 ID、重复的前一位置）。内容检测只覆盖表层模式与至少 24 字的相同句段，跳过题头来源、导航、简介与来源说明；作者姓名按输入的 uploader 精确匹配，别称、同义重复及图文语义重复由当前 Agent 在原有集中修订中判断。必要归属可能命中，检查器不删词、不作语义通过判定；仍返回 `semantic_review: not_performed`、`visual_quality: not_scored`，不保证模型调用、修复或质量提升。

## Pi 任务容器

任务 `term_correction` 默认关闭，CLI 可用 `--term-correction` 开启。启用时在同一 Pi 阅读或写作遇到重要疑点后按需核对，不增加全文校订阶段。`record_term_review` 校验来源与原文位置，修正版保留单元 ID 和时间；元数据、修正记录和修正版进入 `run_documents`，不进入共享转写缓存。开启 correction 即提供取证工具，不再设置独立搜索许可；`TERM_SEARCH_PROVIDER` 在 DeepSeek 与 OpenAI 间二选一并保存到新任务。DeepSeek 使用直接 Search/Fetch API，OpenAI 使用独立 Responses Web Search 请求，模型摘要与原文证据分开；独立凭据和请求预算见[术语修正](term-correction.md)。

`PiRunner` 默认直接使用宿主机的 Pi；只有显式设置 `PI_TASK_ISOLATION=docker` 或 `isolation="docker"` 才为每个任务启动 Docker 容器。选择隔离模式后若启动失败，任务直接失败，不回退到宿主机。下载、ASR 和交付后的简介填充/PNG 仍在可信 Worker 中运行。

公开仓库的 `.env.example` 为本地 CLI 入门显式设置 `PI_TASK_ISOLATION=local`，复制后无需 Docker 或清理器；这与代码默认值一致，也不改变托管服务 Public 模式强制使用 Docker 的策略。公开 Core 不包含托管服务的 Dockerfile 或 Compose 部署配置。

每个任务仅挂载 `.generation/` 到 `/workspace`，材料为完整转写（含来源 ID）、来源/模式元数据、简介及选定 Skill/template。当前、备用、可选最终模型及独立绘图模型由可信侧使用已安装 Pi 的离线目录解析；API-key 配置快照单独只读挂载，并复制到容器 tmpfs 中供 Pi 使用。不提供共享认证目录、OAuth、其他任务或调用方环境；不支持隔离模式中的 OAuth 模型。只有报告、assets、sessions、inspection 及术语修正的三个文档回传原 run，回传拒绝符号链接及非普通文件。

容器复用调用方配置的 `PI_TASK_IMAGE`（默认 `video-report-agent:linux-amd64`），以控制端的非 root UID/GID 运行；只读根文件系统、无 capabilities、no-new-privileges、受限 tmpfs，默认 2 GiB 内存、2 CPU、256 PID。每个任务创建独立 bridge，无端口发布、host PID/IPC/network 或 Docker socket。任务 bridge 与服务及其他任务分离；这没有实现所有宿主机/局域网私网出站封锁。模型凭证可被任务 bash 读取，是当前保留风险。

`task_container.py` 的可信监督进程位于 Worker 进程组之外，Pi 完成、失败、超时、取消或 Worker 被 SIGKILL 后执行 Docker force-remove 并删除任务网络。execution 必须收到原子写入的清理完成记录后才清除取消产物；启动前先写 pending 标记，未发布 PID、清理失败或结果未知时保留现场。监督进程非零退出不回传不可信输出。Docker create 客户端超时不等于 daemon 请求取消，这种结果不标记清理成功。

独立 `task_cleaner.py` 只做定时扫描，不调度任务。它复用应用镜像，只有此可信清理器和调用方控制服务持有 Docker socket，Pi 完全不持有。容器与网络在创建时写入 `video-report.scope`、`video-report.task-id` 和绝对 `video-report.deadline`；Pi 无权修改这些 daemon 标签、清理器代码或配置。清理器按部署 scope 每 2 秒重新发现过期资源，先删容器再删网络，包括尚未启动的 Created 容器。因此控制服务整体被强杀或 create 超时后晚到创建仍有独立回收责任方。正常可用的 daemon 下以截止后 30 秒为验收宽限；Docker API 不可用时不可能即时物理删除，清理器恢复连接后从标签补扫。主服务启动任务前必须发现匹配 scope 的健康清理器，否则失败关闭。

清理器使用非 root、只读根文件系统、无网络、无任务/凭证卷、cap-drop/no-new-privileges、受限 tmpfs 及 CPU/内存/PID 限制。其 socket 仍是高权限控制接口，标签筛选是程序行为限制而非 daemon API 权限降级。此权限例外已单独批准。若清理器本身也被移除，必须先恢复它；不声称所有控制进程与 daemon 同时永久不可用时仍能删除资源。

Docker 调用方使用 `PI_TASK_RUNS_VOLUME` 和 `PI_TASK_RUNS_ROOT` 选择已有命名卷的当前任务子目录（需要支持 volume-subpath 的 Engine）；本机调用默认 bind 当前生成子目录。Pi RPC、同 session 有限续跑及完成契约保持原有逻辑。隔离 fixture 通过不证明真实供应商生成质量。

## 配置与费用

CLI 从当前运行目录加载 `.env`，进程环境优先；调用方可传模型选择，或通过 `PiRunner(skill_dir=...)` / `VIDEO_REPORT_SKILL_DIR` 指定完整 Skill。Pi 状态存于运行目录的 `config/pi/`（可由环境指定），初始化默认模型配置不覆盖已有设置。安装与依赖细节沿用 [README](../README.md)。

`usage.json` 缓存 LLM 聚合，按日志文件元信息及语义版本失效。ASR 后端、模型和用量有进程内有界缓存。按时长计费的模型使用当前传入费率。Qwen Audio 3.1 Filetrans 使用供应商返回的输入和输出 Token，按[百炼北京区目录价](https://help.aliyun.com/zh/model-studio/qwen-audio-3-1-asr-flash-filetrans)估算，输入 ¥0.8、输出 ¥2.7 / 百万 Token。仅返回时长或缺少任一计数时，费用保持未知。DeepSeek V4.1 Flash 的 QwenAI 北京价格估算按北京时间 08:00–22:00 忙时、其余时间闲时计算；当前规则依照供应商价目表，不加入日历假日判断。其他可用 Pi 美元估算单列；均为估算，不是实时查询或供应商账单。缺失价格保持未知。

`ingest.probe_bilibili_video(source)` 通过现有 yt-dlp 只查询指定分 P 的标题与时长，不下载媒体、不创建任务文件；拒绝未知、非正时长和超过 5 小时的视频。返回规范 URL、BVID、分 P、video_id、title、duration。查询失败抛出 `UrlIngestError`，整体查询上限 45 秒。

Standard 的布局选型由现有 Pi Agent 根据模式内关系—字段—误用—降级表完成，模板提供开放式定义、映射、步骤路线和分叉示例。整篇组件节奏与图文重复检查合并到原有集中检查。详见 [Standard 组件选型](standard-components.md)。
