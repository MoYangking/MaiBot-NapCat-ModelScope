# MaiBot + NapCat 单空间部署

在一个 ModelScope Docker 空间里运行 [MaiBot](https://github.com/Mai-with-u/MaiBot) 和 NapCat QQ。两个进程通过本机 WebSocket 交换消息。Nginx 负责管理页面分流，两个独立的 Cloudflare Tunnel 提供外部访问。聊天消息无需绕行管理域名。

**适用范围**　这套脚本用于迁移和恢复已有实例。仓库只包含部署脚本、补丁、依赖锁和测试。构建需要可拉取的 NapCat 镜像，启动需要匹配的实例数据。仅克隆仓库无法从零创建机器人。

[准备数据](#1-准备数据) · [构建镜像](#2-构建镜像) · [设置变量](#3-设置变量) · [启动验收](#4-启动验收) · [备份恢复](#5-备份恢复) · [故障排查](#6-故障排查) · [升级测试](#7-升级测试)

## 1. 准备数据

先确认手头有哪些数据，再决定如何挂载 `/mnt/workspace`。启动器分别检查 maibot 和 napcat，允许一个从本地启动、另一个从远端恢复。

| 现有条件 | 启动器的行为 | 部署前要做的事 |
| --- | --- | --- |
| 已有合并版的完整持久化盘 | 优先使用两个 live 目录 | 停止原实例写入，复制完整目录，保留隐藏文件 |
| 已有合并版私有备份 | 对缺失的 live 目录自动下载并校验 | 确认两份远端清单和分块齐全，目标盘不要预建空 live 目录 |
| live 存在但缺少 .initialized | 停止启动，以免覆盖现有数据 | 核对挂载层级，找回原目录或在另一块空盘恢复 |
| 只有原版 MaiBot、独立 QQ 或空目录 | 缺少合并版所需的配置或迁移回执 | 先完成数据迁移。当前入口不会自动导入独立实例或生成账号配置 |

### 持久化盘示例

下面列出关键路径。不要照着目录树手工创建空文件。复制时用包含隐藏文件的方式，例如复制整个目录而非只匹配 `*`。

```text
/mnt/workspace/
├── maibot/
│   └── live/
│       ├── .initialized
│       ├── host/                # 工作区配置与 WebUI 登录信息
│       ├── config/              # 机器人和模型配置
│       ├── data/                # 数据库、记忆、图片及插件数据
│       ├── plugins/             # 已安装的插件和适配器
│       ├── prompts/
│       ├── depends-data/
│       └── logs/
└── napcat/
    ├── migration-import.json    # 迁移回执
    └── live/
        ├── .initialized
        ├── .migration-import.json
        ├── config/
        │   ├── webui.json
        │   └── onebot11_<QQ号>.json
        ├── qq/                  # QQ 登录和设备数据
        └── plugins/
```

当外层回执缺失时，启动器会从 `napcat/live/.migration-import.json` 补回。远端快照以 live 为范围，迁移后应确认内层回执也存在。单独的 [NapCat 检查点导入工具](deploy/migration_import.py) 依赖匹配的检查点服务，合并启动器不会主动调用它。

### 准备两个私有数据仓库

在同一个 GitHub 账号或组织下分别创建 **私有** 的 `maibot-data` 和 `napcat-data`。备份包含模型密钥、登录信息和聊天内容，请与公开代码仓库分开存放。

- 已有本地数据、首次备份时，创建仓库时勾选添加 README，确保 `main` 已有初始提交。上传器会先读取现有分支。
- 从远端恢复时，检查两个仓库的 `main` 分支上都有 `snapshots/manifest.json` 和对应分块。清单中的 `format` 应为数字 1，`kind` 分别为 `maibot`、`napcat`。
- 为这两个仓库创建仅限指定仓库的访问令牌，授予 Contents 读写权限。上传器需要读取对象、写入提交并快进更新 main。

## 2. 构建镜像

[Dockerfile](Dockerfile) 使用 Python 3.13 与 Debian Bookworm。当前固定 MaiBot 1.4.8 和 [SnowLuma 适配器](https://github.com/Mai-with-u/MaiBot-SnowLuma-Adapter) 1.3.1。构建时从上游获取源码，应用 [图片与 GIF 兼容补丁](deploy/maibot-image-compat.patch)，再按 [uv 锁文件](deploy/maibot.uv.lock) 安装依赖。

### 检查 NapCat 来源镜像

`NAPCAT_IMAGE` 是 Docker 构建参数。构建器只从这个镜像复制两个目录。原部署使用解包后的 AppImage v4.18.42，当前 Dockerfile 不会自动获取最新版。

| 镜像内路径 | 要求 |
| --- | --- |
| `/opt/napcat/AppRun` | 可执行，运行架构与目标容器一致 |
| `/opt/napcat/qq`、`/opt/napcat/napcat/napcat.mjs` | 解包后的 QQ 与 NapCat 程序 |
| `/opt/napcat/release.json` | 包含版本字段 `tag` |
| `/opt/napcat-defaults/` | 默认配置文件，启动时只补齐缺失项 |

`/opt/napcat/napcat/config` 和 `plugins` 会链接到持久化盘。来源镜像中这两个位置不能是普通目录。建议固定镜像摘要，仓库凭据交给构建器管理。

### 配置路由并构建

1. 克隆本仓库，将 [nginx.conf](deploy/nginx.conf) 的 `napcat.example.com` 替换为自己的 NapCat 域名，只填主机名。
2. 将两个隧道分别绑定到 MaiBot 和 NapCat 域名，源服务都填 `http://127.0.0.1:7860`。保留原始 Host 和 WebSocket 升级头。未匹配 NapCat 域名的请求会进入 MaiBot。
3. 在 ModelScope Docker 空间中使用仓库根目录作为构建上下文，设置构建参数 `NAPCAT_IMAGE`。若构建环境不能传参，在自己的副本里把首个 ARG 改成 `ARG NAPCAT_IMAGE=实际镜像引用`。
4. 将服务端口设为 `7860`，持久化盘挂载到 `/mnt/workspace`。按下一节设置运行变量，再启动空间。

本地构建示例使用 Bash。先把示例镜像名换成自己的引用。

```bash
git clone https://github.com/MoYangking/MaiBot-NapCat-ModelScope.git
cd MaiBot-NapCat-ModelScope
export NAPCAT_IMAGE=registry.example.com/team/napcat:4.18.42
docker build --build-arg NAPCAT_IMAGE="$NAPCAT_IMAGE" -t maibot-napcat .
```

## 3. 设置变量

所有口令和令牌均在运行时通过平台 Secrets 或本地环境文件注入。不要将实际值写进 Dockerfile、公开仓库或构建日志。

| 变量 | 必填 | 用法 |
| --- | --- | --- |
| `MAIBOT_WEBUI_TOKEN` | 是 | MaiBot 管理口令，每次启动写入 host/webui.json |
| `WEBUI_TOKEN` | 是 | 兼容初始化步骤仍会读取，填与 MAIBOT_WEBUI_TOKEN 相同的值 |
| `NAPCAT_WEBUI_TOKEN` | 是 | NapCat 管理口令，每次启动写入 config/webui.json |
| `ONEBOT_ACCESS_TOKEN` | 是 | 独立随机令牌，由两端共享，无需手动重复配置 |
| `TUNNEL_TOKEN` | 是 | MaiBot 管理域名的 Tunnel 运行令牌 |
| `NAPCAT_TUNNEL_TOKEN` | 是 | NapCat 管理域名的 Tunnel 运行令牌 |
| `BACKUP_OWNER` | 是 | 两个私有数据仓库的共同所有者，只填账号或组织名 |
| `R2SYNC_GITHUB_PAT` | 是 | 两个私有数据仓库的 GitHub 令牌 |
| `MAIBOT_AGREEMENTS_ACCEPTED` | 是 | 阅读并接受对应版本的 EULA 和隐私条款后填 1 |
| `ACCOUNT` | 否 | 要快速登录的 QQ 号，仍可能需要扫码或设备验证 |
| `BACKUP_INTERVAL_SECONDS` | 否 | 默认 1800 秒，两边首次成功后按一半间隔交替执行 |

本地 Docker 可在仓库外保存 `runtime.env`，每行写一个 `变量名=值`。以下命令会实际连接隧道并启动自动备份。演练时应使用独立的隧道和备份目标，避免两个实例同时操作同一份数据。

```bash
docker run -d --name maibot-napcat \
  --env-file "$HOME/runtime.env" \
  --mount type=bind,src=/srv/maibot-workspace,dst=/mnt/workspace \
  -p 127.0.0.1:7860:7860 maibot-napcat
docker logs --tail 100 -f maibot-napcat
```

将 `/srv/maibot-workspace` 换成包含 maibot 和 napcat 两个子目录的父目录。远端恢复时挂载已存在的空父目录即可。

## 4. 启动验收

[进程管理器](deploy/merged_launch.py) 先恢复数据、打开 MaiBot 工作区，再按 [配置脚本](deploy/merged_config.py) 更新连接，最后启动 Nginx、NapCat、MaiBot 和两个隧道。对管理口令和端口的临时修改可能在重启时被覆盖。

| 服务 | 容器内地址 | 如何确认 |
| --- | --- | --- |
| Nginx | `0.0.0.0:7860` | 唯一平台入口，按 Host 分流 |
| MaiBot | `127.0.0.1:7861` | MaiBot 域名的 `/` 可打开，原机器人、模型和插件可见 |
| NapCat | `127.0.0.1:6099` | NapCat 域名的 `/webui/` 可打开，QQ 显示在线 |
| OneBot | `ws://127.0.0.1:3001` | 适配器日志显示 WebSocket 已连接 |
| 状态服务 | `127.0.0.1:7999` | 由 Nginx 转发到 `/__combined/status` |

用实际管理域名替换下面的示例。第二条命令用于本机 Docker，跳过隧道直接验证域名分流。

```bash
curl -i https://maibot.example.com/__combined/status
curl -i -H 'Host: napcat.example.com' http://127.0.0.1:7860/webui/
```

1. **检查管理页。** 状态约每 10 秒刷新一次。只有 `maibot_ready` 和 `napcat_ready` 同时为真时，`ready` 才为真并返回 HTTP 200，否则返回 503。两个域名访问状态接口会得到相同内容。
2. **检查 QQ。** 登录 NapCat 管理页，完成扫码或设备验证。快速登录账号优先级依次为 ACCOUNT、autoLoginAccount、上次记住的账号、唯一启用相关 OneBot 服务的账号。
3. **检查消息连接。** `onebot_listening=true` 只说明 3001 端口可连接。还要查看 MaiBot 适配器日志，并在测试会话发送一条能触发机器人的消息，确认收到事件和回复。
4. **检查数据。** 对照迁移前的机器人、历史消息和插件。如果已有实例突然要求首次设置，先检查挂载、工作区和登录配置，再决定是否初始化。

## 5. 备份恢复

### 备份如何运行

两个管理页就绪且启动计时满 180 秒后，先备份 NapCat，再备份 MaiBot。两者各成功一次前，任务结束后等待 60 秒再轮换。之后默认每次任务结束等待 900 秒再切换应用。实际间隔还包含复制、压缩和上传耗时。

[快照脚本](deploy/snapshot_store.py) 先在线复制静态文件，短暂停住对应进程树，补拷数据库和变动文件，恢复运行后再压缩。MaiBot 包含 config、data、plugins、prompts、depends-data、logs 和 host。NapCat 遍历 live。软链接、Singleton 文件和 Python 缓存会跳过。

| 位置 | 保存内容 |
| --- | --- |
| 本地 `/mnt/workspace/<应用>/snapshots-v2/` | 本次生成或下载的清单和 16 MiB 分块 |
| 私有仓库 `main` 分支的 `snapshots/` | 远端清单及分块。与本地目录名不同 |
| 本地 `/mnt/workspace/<应用>/backup-status.json` | 上一次经远端确认的提交、哈希和时间 |

[上传器](deploy/github_store.py) 复用已有分块，快进更新 main，再读回清单。状态接口的 `backups.maibot` 和 `backups.napcat` 应分别有 `remote_verified=true`。还应对照 `created_at` 和 `commit` 判断备份是否新鲜。上传失败时仍可能看到上一次的成功记录。

默认单份压缩快照上限为 4 GiB。超限会保留上一份远端备份。旧分块仍可能留在 Git 历史中，单次快照大小无法反映仓库的累计占用。

### 换盘或回滚

1. 停止原实例写入，保留原盘和当前镜像引用。记录两个私有仓库中确认可用的提交号及清单 SHA-256。
2. 准备独立的目标盘。若要恢复历史版本，在独立私有仓库的 main 分支准备目标提交对应的完整快照，包含清单和所有分块。启动器默认读取 main。
3. 重新核对 BACKUP_OWNER 和令牌权限。挂载目标盘，确保要恢复的应用没有 live 目录。仅移走数据库文件不会触发远端恢复。
4. 启动并观察 `[restore]` 日志。脚本校验应用类型、分块和完整归档，拒绝不安全的归档路径。失败时先保留现场，检查清单与分块是否来自同一版本。
5. 按上一节验收。确认业务数据和新备份都正确后再切换流量。若要回退，停止新实例，重新挂载保留的原盘并使用与之匹配的镜像。

## 6. 故障排查

| 现象或日志 | 优先检查 |
| --- | --- |
| 构建在首个 FROM 失败 | 检查 NAPCAT_IMAGE 是否作为构建参数传入、镜像是否能拉取、架构是否匹配 |
| COPY 找不到 /opt/napcat-defaults | 核对来源镜像目录结构，确认默认配置已单独导出 |
| Required combined secret missing 或缺少平台 Secret | 按日志中的变量名补齐运行时配置。尤其检查 WEBUI_TOKEN 和 MAIBOT_WEBUI_TOKEN 是否都已设置 |
| migration data is missing | 检查是否多挂了一层目录、是否漏复制隐藏文件，切勿用空标记绕过检查 |
| Existing NapCat adapter configuration not found | 检查 MaiBot 的 config、plugins、data 内是否有原适配器的 TOML 或 JSON。脚本识别 napcat_server 或支持的 client.client_type |
| NapCat account configuration is missing | 确认 napcat/live/config 下有实际账号的 onebot11_<QQ号>.json 文件 |
| NapCat 域名打开 MaiBot | 对照 Nginx 的 server_name 与隧道转发的 Host，修改 nginx.conf 后重建 |
| 管理页正常但收不到消息 | 检查 QQ 在线状态、3001 监听、适配器是否启用及其连接日志，核对目标会话的白名单 |
| 备份报 404 或 403 | 核对仓库所有者、仓库名、main 初始提交、令牌权限和仓库容量。恢复时再核对 snapshots/manifest.json |
| 更新后旧页面或登录口令失效 | 确认实际运行的镜像版本，检查平台 Secrets，重启后重新登录 |

## 7. 升级测试

先保存可恢复的快照。升级 MaiBot 时一起核对 Dockerfile 中的 MAIBOT_VERSION、MAIBOT_REF、ADAPTER_REF、依赖锁和图片补丁。升级 NapCat 时单独替换 NAPCAT_IMAGE，确认 AppRun 和 release.json 仍符合预期。

基础测试在仓库根目录执行。未提供上游源码时，依赖上游环境的用例会跳过。

```bash
python -m unittest discover -s tests -v
```

完整测试使用 Python 3.13、已应用本仓库补丁的 MaiBot 源码及对应锁定依赖。将以下路径替换为本地检出目录。

```bash
export MAIBOT_SOURCE=/path/to/MaiBot
export ADAPTER_SOURCE=/path/to/MaiBot-SnowLuma-Adapter
export MAIBOT_EXPECTED_VERSION=1.4.8
"$MAIBOT_SOURCE/.venv/bin/python" -m unittest discover -s tests -v
```

构建阶段还会执行补丁匹配检查、Python 编译和 `nginx -t`。要确认真实的 QQ 登录、消息收发、隧道和远端备份，仍需在部署后完成启动验收。
