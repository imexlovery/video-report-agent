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

- **提交**　检查暂存差异的空白问题，在暂存区快照上验证锁文件、全仓 Ruff 和中英文 README 示例。代码或配置变动未涉及文档会提示复核。提示不强制修改文档，测试失败会阻止提交。
- **推送**　按 Git 传入的每个不同目标提交检查，跳过删除。重复锁文件、Ruff 和 README 检查，构建 wheel，运行阅读模式和 Next 接入测试。
- **GitHub Actions**　[CI 工作流](../.github/workflows/ci.yml)响应分支推送、拉取请求和手动运行。Linux 使用 Python 3.12、Node.js 22、Pi、FFmpeg、中文字体和 Playwright Chromium。安装 enhancement 依赖，构建 wheel 并运行全量 pytest。没有指定测试镜像时跳过真实 Docker 隔离用例。

Core 在独立仓库内完成检查。使用本地模拟服务和合成输入，无需模型或平台凭据。

[检查脚本](../scripts/check.sh) 在临时快照中创建独立环境，退出时清理，不修改原工作区或暂存区。钩子使用 uv 离线缓存。依赖变化或缓存缺失时先运行 `uv sync --locked`。若锁文件确实需要更新，核对依赖后运行 `uv lock` 并提交锁文件。Git 客户端也需能找到开发工具。

推送钩子会以当前用户权限执行目标版本的脚本和测试。只对可信版本运行，临时目录不限制脚本的文件或网络权限。早于引入 `scripts/check.sh` 的旧版本无法通过这项检查。

## 本地复验

已有提交可直接把当前 HEAD 交给推送钩子测试，不连接远端。

```sh
printf 'refs/heads/main %s refs/heads/main %s\n' "$(git rev-parse HEAD)" "$(git rev-parse HEAD)" | .githooks/pre-push
```

在干净检出中安装浏览器后可运行 `bash scripts/check.sh ci` 复验 Python 检查。脚本会同步该目录的虚拟环境，构建产物留在 `.local/ci-dist/`。工作流只读仓库，不发布包、推送镜像或部署。分支保护和必需检查由仓库设置单独管理。
