# alist-sync 使用说明

alist-sync 按计划在 AList 或 OpenList 的存储目录之间复制文件，也可以在上传核实后清理源文件。

## 用 Docker 启动

下载本仓库的 Compose 文件。首次启动时，下面的命令会提示你设置 Web 管理员密码。

```bash
mkdir -p alist-sync && cd alist-sync
curl -fsSLo compose.yaml https://raw.githubusercontent.com/olperson/alist-sync/main/docker-compose.yml
read -rsp '设置管理员密码：' ALIST_SYNC_ADMIN_PASSWORD
echo
export ALIST_SYNC_ADMIN_PASSWORD
docker compose pull
docker compose up -d
unset ALIST_SYNC_ADMIN_PASSWORD
```

打开 `http://127.0.0.1:52441`，用 `admin` 和刚设置的密码登录。Compose 默认只监听本机；远程使用时，通过你的 HTTPS 反向代理或 SSH 转发访问。首次启动后，账号、任务和复制记录保存在 `./data`。要使用已有目录，可在同目录的 `.env` 中设置 `ALIST_SYNC_DATA_DIR=/你的数据目录`。

**已有安装升级**时，在原来的 Compose 中把同步服务的 `image` 改成 `clearlove13z/alist-sync:1.2.0`，保留原服务名以及挂载到 `/app/data` 的目录。备份该目录后，执行 `docker compose pull 服务名` 和 `docker compose up -d --no-deps 服务名`。已有管理员账号和任务继续使用，初始密码只在新建账号库时需要。

## 配置连接和任务

1. 在「基础配置」填写容器能访问的 AList/OpenList 地址。填入有权访问源目录、目标目录和复制队列的管理员令牌，或使用管理员用户名和密码。测试连接后保存。
2. 添加任务，选择下表中的模式。路径从 AList/OpenList 的挂载名开始，例如源目录 `/本地/待传`、目标目录 `/网盘/归档`。
3. 填写五段 Cron 表达式并保存。例如 `30 2,7 * * *` 表示每天 02:30 和 07:30 执行。Compose 默认使用 `Asia/Shanghai` 时区。需要立即检查时，在任务页面手动运行一次。

| 模式 | 适用场景 |
| --- | --- |
| 数据同步 | 选一个源存储、一个或多个目标存储和要复制的子目录。目标中多出的项目可选择保留、移到回收站或删除。首次使用可先选保留。 |
| 文件同步 | 按指定的源、目标目录对复制，源文件保留。 |
| 文件移动 | 上传已关闭、之后不再改写的文件。先提交复制，后续运行确认任务成功、目标大小相同、源文件未变，才清理源文件。空的源目录保留。 |

正则表达式用于筛选文件名，例如 `.*\.flv$` 只处理 FLV。源和目标应使用互不包含的目录。录播姬可先用[本地归档工具](tools/recording_archive/README.md)把已结束的录播移入待传目录。

## 查看进度与处理冲突

- 在 Web 日志或 `docker compose logs -f alist-sync-web` 查看每轮结果。显示「已提交」或「等待」时，可在 AList/OpenList 后台的复制队列查看实际传输进度。
- 首页显示当前程序版本和 Docker Hub 已发布的最新稳定版本。
- 查询失败、同名文件大小不同，或没有可核实的成功复制记录时，移动任务会保留源文件。在日志中找到对应路径，核对源文件和目标文件后再处理。
- 如果提交复制时连接中断，先核对远端文件、进行中任务和已完成任务。确认没有可接续的任务、目标文件也不存在后，才释放这一条本地记录，让下一轮重新提交。将下面的地址、源文件和目标目录替换为任务的实际值。

```bash
docker compose exec -e BASE_URL=https://alist.example.com alist-sync-web \
  python alist_sync.py --forget-copy '/本地/待传/示例.flv' '/网盘/归档'
```

## 使用青龙或命令行

在青龙中下载本仓库的 `alist-sync-ql.py`，添加 Python 定时任务。直接运行脚本时也使用相同的环境变量。

```bash
export BASE_URL='https://alist.example.com'
read -rsp '输入 AList/OpenList 令牌：' TOKEN
echo
export TOKEN
export DIR_PAIRS='/源存储/待传:/目标存储/归档'
export MOVE_FILE=false
python3 alist-sync-ql.py
```

多个目录对用分号隔开。`MOVE_FILE=true` 启用核实后删源，`REGEX_PATTERNS` 可限制文件名，`EXCLUDE_DIRS` 接受逗号分隔的源目录路径。将脚本旁的 `data` 目录持久化；需要单独保存复制状态时，通过 `SYNC_STATE_DB` 指定可写的 SQLite 文件。
