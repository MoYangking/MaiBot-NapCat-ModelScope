# MaiBot + NapCat 单空间部署

在 ModelScope 国际站的一个 Docker 空间里运行 [MaiBot](https://github.com/Mai-with-u/MaiBot) 和 NapCat QQ。两个进程分别受监控，通过本机 OneBot WebSocket 通信。Nginx 按域名分发两个管理页面。

**适用于已有实例的迁移和恢复。** 构建需要自备 NapCat 镜像，启动需要已有数据或可恢复的快照。空盘加空仓库无法完成首次初始化。本仓库只提供部署代码，不包含 QQ 客户端、登录状态、聊天记录或模型密钥。

## 构建

1. 准备包含 `/opt/napcat` 和 `/opt/napcat-defaults` 的镜像。原部署使用解包后的 NapCat AppImage v4.18.42，保留 AppRun。构建环境必须能拉取该镜像。
2. 将 [nginx.conf](deploy/nginx.conf) 中的 `napcat.example.com` 改为自己的 NapCat 域名。其他 Host 默认进入 MaiBot。
3. 在构建环境中设置 `NAPCAT_IMAGE` 为镜像引用，建议固定到 SHA-256 摘要。平台无法传入构建参数时，在 Dockerfile 中为同名 ARG 指定默认镜像。

```sh
docker build --build-arg NAPCAT_IMAGE="$NAPCAT_IMAGE" -t maibot-napcat .
```

[Dockerfile](Dockerfile) 固定 MaiBot 1.4.8 和 [SnowLuma 适配器](https://github.com/Mai-with-u/MaiBot-SnowLuma-Adapter) 1.3.1 的源码提交，使用随附的 uv 锁文件，并应用持久化图片路径与 GIF 兼容补丁。升级时需同步核对补丁、锁文件和适配器版本。

## 运行配置

挂载持久化目录 `/mnt/workspace`，平台端口设为 `7860`。将两个 Cloudflare Tunnel 的管理域名都指向 `http://127.0.0.1:7860`，保留请求的 Host 和 WebSocket 升级头。

| 环境变量 | 用途 |
| --- | --- |
| `MAIBOT_WEBUI_TOKEN`、`NAPCAT_WEBUI_TOKEN` | 两个管理页面各自的登录口令 |
| `ONEBOT_ACCESS_TOKEN` | 本机适配器和 NapCat 共享的独立令牌 |
| `TUNNEL_TOKEN`、`NAPCAT_TUNNEL_TOKEN` | 两个隧道的连接令牌 |
| `BACKUP_OWNER` | 拥有两个私有数据仓库的 GitHub 用户或组织 |
| `R2SYNC_GITHUB_PAT` | 仅授予两个数据仓库的内容读写权限 |
| `MAIBOT_AGREEMENTS_ACCEPTED` | 阅读并接受对应版本协议后设为 `1` |
| `ACCOUNT` | 可选，指定快速登录的 QQ 账号 |
| `BACKUP_INTERVAL_SECONDS` | 可选，默认每个服务 1800 秒，错峰备份 |

所有口令和令牌通过平台 Secrets 注入。备份包含登录凭据和聊天数据，请将 `maibot-data` 和 `napcat-data` 建为独立私有仓库。

## 恢复与检查

- [启动脚本](deploy/merged_launch.py) 优先使用 `/mnt/workspace/maibot/live` 和 `/mnt/workspace/napcat/live`。两者都要有原始 `.initialized` 标记，NapCat 还需要根目录的 `migration-import.json` 或 live 下的 `.migration-import.json`。
- 缺少 live 目录时，从对应数据仓库的 `snapshots-v2/` 恢复并校验。已有目录缺少标记时会停止启动，请检查挂载和原始快照，勿手工伪造标记。
- 访问管理域名的 `/__combined/status` 检查服务状态。MaiBot 监听本机 7861，NapCat 监听 6099。打开 NapCat 域名的 `/webui/` 完成 QQ 登录，再确认适配器已连接 `ws://127.0.0.1:3001`。
- 查看 `backup-status.json` 确认远端提交和快照哈希。快照按 16 MiB 分块，默认上限 4 GiB。Git 历史会持续增长，需单独关注仓库容量。

## 测试

使用 Python 3.13 执行 `python -m unittest discover -s tests -v`。完整测试需要将 `MAIBOT_SOURCE` 指向已应用补丁的源码，`ADAPTER_SOURCE` 指向适配器源码，设置 `MAIBOT_EXPECTED_VERSION=1.4.8` 并使用锁定依赖环境。镜像构建还会执行 `nginx -t`。
