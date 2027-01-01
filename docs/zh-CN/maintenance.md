# 维护与运维

[English](../en/maintenance.md) · [Русский](../ru/maintenance.md) · [简体中文](../zh-CN/maintenance.md) · [目录](README.md)

日常检查、备份与恢复、加密、升级与回滚、受控重启、诊断以及可选的 BBR 下载源。安装和运行模式见 [deployment.md](deployment.md)，测试和发布见 [development.md](development.md)。以下命令都不会自动执行。

## 日常检查

```bash
systemctl status grid-web-chat
journalctl -u grid-web-chat -n 200 --no-pager
curl -fsS http://127.0.0.1:8000/ -o /dev/null -w '%{http_code}\n'
# 容器部署：
docker ps --filter name=grid-agent
docker info --format '{{.CgroupDriver}}'
# 安装 slice 后：
systemctl status grid-server.slice grid-users.slice
```

- 服务器启动后才会在 `/` 响应；镜像的 healthcheck 每 30 秒执行同样检查。
- `grid-web-chat accounts list` 列出用户和未使用的邀请；管理员可在 Accounts 面板查看用量和限额。
- 磁盘：数据和工作目录会随聊天、上传、checkpoint、`trash/`、`reviews/`、`shares/` 和 SQLite 数据库增长，请在磁盘写满前关注剩余空间。
- 启动失败原因见 `journalctl`：缺少 Docker 后端（fail closed）、缺少或错误的存储密钥（`KeyMissing`）、端口占用、错误的 Host/Origin。

## 数据与备份

### 数据位置

- `--data-dir`（多用户服务器，默认 `~/.grid/web`；Docker 中为 `/data`；systemd 中为 `/var/lib/grid-web`）：`accounts.db`（SQLite WAL）、`users/<id>/`（空间：聊天、项目、上传、日志、记忆）、`reviews/`、`shares/`、`systems/activity.json` 和 `systems/submissions/`、`devices/`、`lazy.db`、`telegram.db`、`usage.db`、`perf_history.sqlite`、`server_restart.json`。
- `deploy/grid-web-chat.service` 中运维配置单独存放：`GRID_CONFIG_DIR=/var/lib/grid-web/config`；`.env` 位于 `/var/lib/grid-web/.env`。`/opt/grid` 中的代码不保存状态。
- 单用户服务器：聊天位于 `logs/context.json` 旁边的目录（或 `logs/` 中），`secrets.key`（0600）位于该处或日志目录，记忆位于工作目录的 `.grid/memory.sqlite`，timeline 位于 `GRID_TIMELINE_DB`（默认 `.grid/timeline.db`）。
- 受保护（GRC2）存储：`keys.sqlite`（默认在会话目录旁，或由 `GRID_ENCRYPTION_KEYRING` 指定）及存储文件。

### 快照

1. 先优雅地停止写入（为获得一致副本应停止服务；服务器运行时 SQLite 请使用 `.backup`，不要直接复制 WAL 文件）：

```bash
sudo systemctl stop grid-web-chat
# 单用户/手动进程：优雅停止该进程
```

2. 复制数据与配置并保留权限：

```bash
sudo tar -C /var/lib/grid-web -czf /backup/grid-web-$(date +%F-%H%M).tar.gz accounts.db users reviews shares systems devices config .env
# 仅备份服务器数据示例
sudo tar -C /var/lib/grid-web -czf /backup/grid-data-$(date +%F-%H%M).tar.gz accounts.db users reviews shares systems devices
```

在 systemd 布局中 `/var/lib/grid-web` 本身就是服务器数据目录，因此归档直接列出其中的条目（没有 `data` 子目录）；可选存储 `lazy.db`、`telegram.db`、`usage.db` 和 `perf_history.sqlite` 存在时一并加入。

对运行中的 SQLite 可使用 `sqlite3 accounts.db ".backup '/backup/accounts.db'"`；`users/` 和 `shares/` 仍需一致地快照。

3. **密钥与数据副本分开保存。** 将 `.env` 中的 `GRID_SECRETS_KEY`、单用户 `secrets.key` 以及受保护模式的 `keys.sqlite` 放入独立的受保护存储。没有密钥，加密会话、用户密钥和受保护存储都无法读取；把 `GRID_SECRETS_KEY` 与 `accounts.db` 放在同一归档中会使加密失去意义。

4. 重新启动服务并验证登录。

### 恢复

```bash
sudo systemctl stop grid-web-chat
sudo tar -C /var/lib/grid-web -xzf /backup/grid-web-YYYY-MM-DD-HHMM.tar.gz
sudo chown -R grid:grid /var/lib/grid-web
# 将 GRID_SECRETS_KEY / secrets.key / keys.sqlite 放回原处并保持 0600
sudo systemctl start grid-web-chat
```

检查：服务器启动、旧会话可打开、加密会话可解密、新回合正常。如果存储文件由未知密钥加密，空间会以 `KeyMissing` 启动失败——请恢复正确密钥，不要改动文件。损坏的会话会被移到 `<id>.grc.unreadable`，损坏的 `projects.json` 会被移到 `projects.json.unreadable-<日期>`，可从备份修复。

## 加密与密钥

- **会话存储**：每个聊天一个文件 `<data>/conversations/<id>.grc`（gzip）；设置 `GRID_SECRETS_KEY` 后还使用 AES-GCM 加密（密钥通过 HKDF 派生）。目录只有包含 `manifest.json` 才算完整。丢失密钥即丢失加密聊天。
- **用户密钥**：提供商密钥用 Fernet 和 `GRID_SECRETS_KEY` 加密后存于 `accounts.db`，从不返回界面。`python -m web_chat.vault new-key` 输出新密钥。轮换：新密钥在前，旧密钥逗号分隔在后；所有密钥都可读取，第一个用于加密。
- **受保护 GRC2 模式**（`apps/web_chat/encryption.py`）：`GRID_ENCRYPTION_MODE=protected` 启用 GRC2；`GRID_ENCRYPTION_REQUIRED=1` 强制要求（无 ROOT 或处于 legacy 时 fail closed）；`GRID_ENCRYPTION_LEGACY_READ=1` 在迁移期间显式开放 legacy 读取；`GRID_ENCRYPTION_KEYRING` 指定 `keys.sqlite` 路径。根密钥：多用户为 `GRID_SECRETS_KEY`，单用户为 `secrets.key`（0600）。
- **迁移/状态**（环境中需有 ROOT 或 `secrets.key`；否则退出码 3）：

```bash
python -m core.crypto.cli status  --root <space_root> --user <user_id>
python -m core.crypto.cli migrate --root <space_root> --user <user_id>          # dry-run
python -m core.crypto.cli migrate --root <space_root> --user <user_id> --apply
```

- **迁移空间**到另一路径/服务器：使用 `core.crypto.cli` 的 `preflight`、`transfer`、`verify`；ROOT 不包含在数据归档中。部分产物按设计保持明文（timeline、checkpoints、trash、exports、uploads、智能体/系统配置、日志、legacy 行、迁移期间的 shares/search）——不会把它们宣称为受保护；清单见 `apps/web_chat/encryption.py` 的 `PLAINTEXT_BY_DESIGN`。在 protected+required 模式下，未设置 `GRID_ENCRYPTION_ALLOW_PLAINTEXT_TIMELINE=1` 时不会连接 timeline。
- **PQ 备份**（`python -m core.crypto.backup_cli`，CMS AuthEnvelopedData + ML-KEM-768）：需要支持 ML-KEM-768 的 OpenSSL >= 3.6.5；不具备能力时拒绝操作（fail closed，无回退）。恢复私钥（`--key`）必须离线保存，权限 0600/0400，且不在 data-dir 或备份中：

```bash
python -m core.crypto.backup_cli capability
python -m core.crypto.backup_cli seal --in archive.tar --out backup.cms --recipient recovery.crt --openssl-bin /path/to/openssl
python -m core.crypto.backup_cli open --in backup.cms --out archive.tar --key /offline/recovery.key --openssl-bin /path/to/openssl
```

- **回滚到没有会话目录存储的版本**：停止服务器，运行 `python -m core.conversation.conversation_store export <data>/conversations <data>/conversations.json`（使用相同的 `GRID_SECRETS_KEY`；不会覆盖已存在文件），把 `<data>/conversations` 移到旁边，再启动旧版本。

## 升级与回滚

版本 0.2.0 已准备（`releases/manifest.json`：`current=0.2.0`，`status=prepared`），但尚未激活。manifest 是实现行为的机器可读记录；激活是运维人员的受控操作。

安全升级顺序：

1. 按上文**备份**，密钥单独保存。
2. **审阅变更**：`CHANGELOG.md`、`releases/manifest.json`、配置差异；评估哪些会话将无法继续。
3. **检查发布**（细节见 [development.md](development.md)）：

```bash
python scripts/release_check.py --json
python -m pytest -q tests/test_revision_compatibility.py tests/test_context_migration.py
```

4. **优雅停止写入**并更新代码/镜像。systemd：替换 `/opt/grid`，更新 `.venv`（`python -m pip install -e .`），`sudo systemctl restart grid-web-chat`。Docker：构建新镜像或使用已发布 tag，用相同的 `/data` 卷和 `.env` 重建容器。代码更新后需重装环境（例如 PDF/Word 导出需要 `reportlab` 和 `python-docx`）。
5. **启动后验证**：服务器已启动、旧会话可只读打开、新会话会被固定并可继续、没有未预期的拒绝 `code`、日志中无密钥。

修订行为：从 0.2.0 起，新会话在首个回合固定到不可变的修订 manifest（Grid 精确版本、history/checkpoint/runtime/tools 合约 digest、Python minor 系列、配置 digest）。修改配置/提示/skill/本地工具包会拒绝执行，而不是静默切换到另一环境。0.2.0 之前的会话为 legacy：可读、不可继续、无迁移。Reference-only bootstrap 会创建新的空固定会话并链接到旧会话（GET dry-run，POST 需 `plan_token` 和 `confirm: true`）；旧会话不会被改写。不声称 replay 或 exactly-once；权限仍由 action policy 决定。

**回滚**：

- 代码回到上一版本并使用数据副本；0.2.0 不会改写旧会话；
- 外部动作（push、部署、发送消息）不会盲目回滚——请单独处理；
- 不要为了“匹配”版本而删除或改写会话目录/manifest；先复制并在副本上测试；
- 回滚窗口结束后应停用旧构建；不同合约的长期共存不受支持。

## 服务器重启

以 `grid-web-chat` 或 `python -m web_chat` 运行时，管理员可在 **Accounts → Server → Restart server** 使用重启按钮。内嵌 ASGI 应用没有重启处理器时按钮显示为不可用。API 会检查角色和 Origin，不接受客户端提供的命令或服务名。

流程：服务器停止接受新工作和数据修改；当前请求**在步骤完成后**停止（模型回答和调用的工具结束，结果保存到 SDK 会话；没有强制超时）；在 `<data-dir>/server_restart.json`（无账户模式在日志目录）原子写入用户、聊天、`run_id` 和续行方式；写入失败会取消关闭；进程使用同一 Python、以 `-m web_chat` 和原参数重新加载；启动后已保存请求由同一智能体和会话继续，即使浏览器已关闭。继续已接受的请求不会再次消耗每日限额；后续消息队列照常运行。

限制：此机制只覆盖按钮，不覆盖 `kill -9`、断电、系统重启或直接 `systemctl restart`。外部动作与结果保存之间中断会留下未知结果——这类工具调用不会自动重试。恢复错误显示在服务器面板和日志中；失败的记录会保留到下次启动。

## 诊断

| 症状 | 查看位置 / 检查项 |
|---|---|
| 服务器无法启动 | `journalctl -u grid-web-chat -n 200 --no-pager`；日志会指出原因：无 Docker 后端、`KeyMissing`、端口占用、错误的 `GRID_SECRETS_KEY` |
| 登录前返回 400 | Host 未列出：更改域名需同时更新 `deploy/Caddyfile` 和 `--allowed-origin`（及/或 `--trusted-host`） |
| API 401/403 | Origin 不在 `--allowed-origin`；会话已撤销/过期；另一台机器上的代理未加入 `--forwarded-allow-ips` |
| TLS/代理错误 | `nginx -t`/`caddy validate --config ...`、代理日志；大文件必须关闭压缩 |
| 用户容器无法启动 | `docker ps -a`、`docker logs`、`docker info`；检查 cgroup 驱动、`isolation.*` 限制、沙箱镜像可用性 |
| 负载下聊天变慢 | `systemctl status grid-server.slice grid-users.slice`；检查 `grid-users.slice` 的 `CPUQuota`/`MemoryHigh`、`GRID_TOOL_THREADS`、`GRID_TOOL_SLOTS_PER_USER` |
| 停止后请求“卡住” | 服务器面板/日志；`server_restart.json`；不要重试结果未知的未完成工具调用 |
| 策略阻止动作 | 日志目录中的 `action_policy.log`；策略的 audit/block 模式 |
| 追踪与回合 | `grid-timeline`（数据库 `GRID_TIMELINE_DB`）、Usage 面板、空间日志 |

排障前可查看 `grid-web-chat --help`、`grid-web-chat accounts --help`。不要在未备份的情况下对生产数据运行诊断命令。

## 可选的 BBR 下载源

这是**默认关闭的 staging 可选项**：普通下载仍是默认方式，并且字节级不变。BBR 只作用于独立网络命名空间内面向客户端的 socket；全局 sysctl、:80/:443 上的线上 nginx、Grid 及其路由都不变。该源只通过 TLS（验证证书）代理到线上 nginx，只提供 `GET`/`HEAD /api/workspace/files/<path>`；授权、cookie、`Range`/`If-Range`/`ETag`/`Content-Range` 和错误仍由线上 nginx 与 Grid 处理。细节和测量结果见 `deploy/bbr-ingress/README.md` 与 `deploy/bbr-ingress/PILOT.md`。

### 必填参数（无内置默认值）

`setup.sh` 要求具体安装的非空 `SERVER_NAME`、`CORS_ORIGINS`、`TLS_CERT`、`TLS_KEY`。`CORS_ORIGINS` 是精确的 `scheme://host[:port]` 列表（不可为 `*`），通常是发起下载的页面 origin。这些值由外部提供——命令环境、部署密钥或 systemd drop-in（`Environment=`/`EnvironmentFile=`），不要修改线上 nginx/Grid 配置。缺少任何一项时，`setup.sh` 会在任何特权操作**之前**退出且不创建任何东西；`live-auth.sh` 同样提前检查这些参数（外加 `ORIGIN`）；`verify.sh` 不需要域名。

### 启用（手动，仅 staging）

```bash
cd deploy/bbr-ingress
sudo SERVER_NAME=grid.test \
  CORS_ORIGINS="https://grid.test https://grid.test:19443" \
  TLS_CERT=/etc/ssl/grid.test/fullchain.pem \
  TLS_KEY=/etc/ssl/grid.test/privkey.pem \
  IFACE=ens3 ./setup.sh
sudo ./start.sh
sudo ./verify.sh        # 全部 PASS，线上 nginx 未被改动
```

`setup.sh` 检查：内核支持 BBR、`ip_forward=1`（脚本不会开启它）、宿主机 CC 为 `cubic`、网卡存在、namespace/nft/端口空闲、证书覆盖 `SERVER_NAME`、线上 nginx 监听 :443；并在 `/run/bbr-ingress` 记录线上配置和 nginx master 启动时间的基线。

匿名检查通道：未登录请求文件必须返回线上应用的 401，其他路径返回 404。客户端部分只在 staging 启用：为 staged 实例设置 `GRID_DOWNLOAD_ORIGIN=https://grid.test:18443`，或在测试页面导入 `deploy/bbr-ingress/client/bbr-download.js` 的 `enable({origin})`。客户端只接受同主机（不同端口）的 `https` origin；网络错误或 `421/502/503/504` 时重试原始 URL，`401/403/404` 原样返回。`stop.sh` 停止源但保留 namespace/DNAT，用于验证回退。

无需线上安装的测试：

```bash
deploy/bbr-ingress/tests/early-refusal.sh     # 缺少参数时安全早退
deploy/bbr-ingress/tests/download-origin.sh   # 封闭 namespace + stub authorizer
node --experimental-default-type=module --test tests/bbr_download_client.test.mjs
# live-auth.sh 仅在提供线上安装参数时运行，且只做匿名只读请求
```

### 回滚

```bash
cd deploy/bbr-ingress
sudo ./stop.sh
sudo ./teardown.sh          # namespace、veth、nft 表、FORWARD 规则、state
sudo ./verify-off.sh        # 全部 PASS：端口关闭、宿主机 CC 为 cubic、线上 nginx 未动
```

回滚只涉及 `/run/bbr-ingress` 对象和 `bbr-ingress` nft 表；线上 nginx、Grid 和宿主机 sysctl 从未改动。`TCP_CONGESTION` 由监听 socket 继承，因此更改 CC 后必须完整重启 nginx 重新创建监听器，而不是 reload。不要为这个通道全局开启 BBR——没有必要。
