# 本地 Git 钩子与持续集成

在 Core 仓库根目录执行。先按 [README](../README.md) 准备开发环境。Git 钩子使用 Bash、tar 和 uv。

```sh
uv sync --locked
git config --show-origin --get core.hooksPath
```

最后一条无输出表示使用 Git 默认目录。已有自定义钩子时先合并检查入口，避免覆盖。新克隆需要启用一次，同一仓库的 worktree 共享本地配置，从各自检出的 `.githooks/` 加载脚本。

```sh
git config --local core.hooksPath .githooks
git hook run pre-commit
```

## 检查时机

- **提交**　检查暂存差异的空白问题，在暂存区快照上验证锁文件、全仓 Ruff、中英文 README 的命令和默认值，以及根目录和 docs 下 Markdown 的本地文件与章节链接。源码、脚本、工作流、钩子、依赖或环境示例有变动但未更新说明时提示复核。提示不强制修改文档，测试失败会阻止提交。
- **推送**　按 Git 传入的每个不同目标提交检查，跳过删除。重复锁文件、Ruff 和 README 检查，构建 wheel，运行阅读模式、Next 接入和盲评事实核验测试。
- **GitHub Actions**　[CI 工作流](../.github/workflows/ci.yml)响应分支推送、拉取请求和手动运行。Linux 使用 Python 3.12、Node.js 22、Pi、FFmpeg、中文字体和 Playwright Chromium。安装 enhancement 依赖，构建 wheel 并运行全量 pytest。GitHub 上只允许因未指定镜像而跳过真实 Docker 隔离用例。Pi 扩展从已安装的 Pi 解析依赖，缺少加载器不会静默跳过。

Core 在独立仓库内完成检查。使用本地模拟服务和合成输入，无需模型或平台凭据。

[检查脚本](../scripts/check.sh) 在临时快照中创建独立环境，退出时清理，不修改原工作区或暂存区。钩子使用 uv 离线缓存。依赖变化或缓存缺失时先运行 `uv sync --locked`。若锁文件确实需要更新，核对依赖后运行 `uv lock` 并提交锁文件。Git 客户端也需能找到开发工具。

推送钩子会以当前用户权限执行目标版本的脚本和测试。只对可信版本运行，临时目录不限制脚本的文件或网络权限。早于引入 `scripts/check.sh` 的旧版本无法通过这项检查。

## 怎样判断检查有没有用

| 要验证的结果 | 入口与反例 |
|---|---|
| 四平台取材保留来源 | [自动选源](../tests/test_auto_transcript.py)验证匿名预检有简介、登录补查为空时仍保留前者。平台响应使用固定输入 |
| 画面和图注一致 | [原片测试](../tests/test_next_original.py)从合成服务端回执到 HTML，覆盖只有裁剪、同秒不同帧、同帧完整画面。另有独立的客户端解码测试 |
| 报告版面 | [模板测试](../tests/test_report_template.py)实际打开含多行简介的 HTML，检查手机与桌面的题头间距、折叠展开、页脚对齐、目录断点和打印隐藏。只覆盖合成样例 |
| 任务隔离 | 有可信的兼容镜像和本机 Docker 时运行 `PI_TASK_TEST_IMAGE=镜像名 uv run pytest -q -rs tests/test_task_container.py`。测试会使用 Docker 套接字、临时卷、受限容器、合成账号及本地模型替身。核对没有跳过项 |
| 评测结果可信度 | [校准](../tests/test_report_eval.py)检查重复样本、证据错误、空评审和错报漏报。[盲评](../tests/test_paired.py)检查换序和引文。真实报告另按[评测指南](report-evaluation.md#校准与人工验收)验收 |

改测试时先确认原版通过，再在临时副本中引入一个具体错误，确认用例因预期的断言失败。收集失败、依赖缺失和超时不能当成成功捕获错误。修复缺陷可以直接用旧实现作为反例。

`ci` 生成 `.local/ci-tests.xml`。pytest 通过说明已执行的程序检查满足断言。示例测试不会执行 Markdown 中的命令，链接检查不访问外站，提示词检查只约束发送的指令。它们都不能证明模型理解、线上可用性或内容保真度。

## 本地复验

已有提交可直接把当前 HEAD 交给推送钩子测试，不连接远端。

```sh
printf 'refs/heads/main %s refs/heads/main %s\n' "$(git rev-parse HEAD)" "$(git rev-parse HEAD)" | .githooks/pre-push
```

在干净检出中安装浏览器后可运行 `bash scripts/check.sh ci` 复验 Python 检查。脚本会同步该目录的虚拟环境，构建产物留在 `.local/ci-dist/`。工作流只读仓库，不发布包、推送镜像或部署。分支保护和必需检查由仓库设置单独管理。
