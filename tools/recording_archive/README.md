# 录播姬本地归档

`local_move.py` 在 Linux 宿主机上将已结束房间的 FLV 移入上传目录，沿用同一文件系统内的原子移动、同名保留和单实例锁。它只需要 Python 3 和支持 `renameat2` 的文件系统。同步服务可以继续按原来的时间扫描上传目录。

## 已有归档任务升级

1. 用本目录的 `local_move.py` 替换定时任务原有脚本，保留原来的非 root 归档账号、定时时间和 `config.json`。原配置仍使用 `source`、`destination`、`state_dir`、`pattern`。房间目录以房间号开头，例如 `123-示例主播`。根目录下没有房间信息的文件会保留供复核。
2. 在运行配置旁创建私有的 `recorder-api.json`，填入从宿主机访问录播姬的地址。若录播姬启用了 Basic 认证，再填入已有的用户名和密码。将此文件交给定时任务使用的归档账号，只给该账号读取权限（例如 `0400`）。轮换录播姬密码时同步更新此文件。需要单独存放时，可用 `--recorder-config` 指定路径。
3. 用与定时任务相同的身份运行 `python3 local_move.py --config config.json --dry-run`。在状态目录检查 `last-preview.json` 和 `archive.log`，确认房间接口可访问。预览只写运行报告；定时任务的下一次正式运行会移动符合条件的文件。

录播姬 API 配置示例使用本地开发地址和虚构凭据。

```json
{
  "url": "http://127.0.0.1:2356",
  "username": "example-user",
  "password": "example-password"
}
```

## 归档结果

每轮先固定候选文件，再请求一次录播姬的 `GET /api/room`。列清单后新建或发生变化的文件、仍在录制的房间均留待后续运行。接口返回错误时整批保留。文件名按原配置匹配，也支持录播姬在同名冲突时自动生成的 `录制-房间号-日期-时间-毫秒-标题.flv`。

已结束房间的零字节 FLV 计入 `empty`，来源房间无法确认的文件计入 `unknown`，目标同名计入 `conflicts`。程序保留这些文件，并在 `archive.log` 列出相对路径。任一项非零或发生错误时退出码为 1。`last-run.json` 记录最近一次正式运行的数量和字节数。

在项目根目录运行 `python3 -m unittest discover -s tests -p test_recording_archive.py` 可执行归档测试。
