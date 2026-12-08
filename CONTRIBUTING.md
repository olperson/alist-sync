# alist-sync 开发规范

本仓库由 olperson 维护。初始源码取自 [xjxjin/alist-sync 的 3ff42a3](https://github.com/xjxjin/alist-sync/tree/3ff42a37745f735a6769666de4cc34f1e4228d16)，程序版本为 1.1.5。保留上游的作者信息和[木兰宽松许可证，第 2 版](LICENSE)。

## 开发与验证

- 容器使用 Python 3.10，依赖版本见 `requirements.txt`。`alist-sync-web.py` 负责 Web 界面和定时任务，`alist_sync.py` 负责同步。青龙入口 `alist-sync-ql.py` 是核心脚本的独立副本，改同步逻辑时一并更新。
- 在短期分支上开发。一次提交解决一个问题，提交说明写清改动目的。行为变更在 PR 里说明触发条件、验证方法及对已有配置的影响。
- 保持现有任务配置可读。配置字段、同步规则或公开接口有变化时，同步更新 README 中的示例。

在仓库根目录检查三个入口的语法，并核对青龙副本。

```sh
python3 -m py_compile alist_sync.py alist-sync-ql.py alist-sync-web.py
cmp alist_sync.py alist-sync-ql.py
python3 -m unittest discover -s tests -v
```

改动 Web 或容器入口时，从当前源码构建临时容器检查登录页。测试使用容器自己的空数据目录，仅向本机开放 52442 端口，退出后自动清理。首次启动前在当前终端设置测试用的 ALIST_SYNC_ADMIN_PASSWORD。

```sh
docker build -t alist-sync:dev .
docker run --rm -e ALIST_SYNC_ADMIN_PASSWORD -p 127.0.0.1:52442:52441 alist-sync:dev
```

## 同步行为

- 修改复制、移动、重试或删源逻辑时，用临时目录或模拟的 OpenList 响应覆盖成功和失败路径。重点验证请求超时、复制已入队但未完成、同名文件大小冲突，以及同一任务重复执行。
- OpenList 的 HTTP 状态和响应体里的业务状态都要检查。日志应区分已提交、已完成和失败，并把失败传回任务入口。
- 涉及删源的改动必须验证失败后原文件仍可恢复。文件清单读取失败、目标大小不符或上传状态未知时，应保留文件并报告原因。

## 排敏与提交

- 示例使用虚构的数据和 `example.com` 域名。真实令牌、Cookie、密码、私钥、带签名的下载链接，以及录播、日志和运行配置都留在仓库外。截图也要检查地址栏、令牌栏和个人目录。
- 提交前用 `git status --short` 和 `git diff --cached` 检查实际暂存内容。发现凭据进入提交历史时，先更换凭据，再处理受影响的历史。
- `origin` 指向本维护仓库，`upstream` 用于跟进原项目。上游旧截图含敏感信息，移植修改时核对差异，避免合并旧历史或恢复已移除的文件。
- 发布时更新 `VERSION`、Compose 中的镜像标签和使用说明，运行测试后再推对应的 `vX.Y.Z` 标签。GitHub Actions 使用仓库 Secret `DOCKERHUB_TOKEN` 发布到 `clearlove13z/alist-sync`，同时更新版本标签和 `latest`。
