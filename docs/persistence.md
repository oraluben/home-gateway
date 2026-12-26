# 持久化、备份与首次装机恢复

## 私有配置与权限分离

部署配置默认保存在当前维护用户的 `pass`（`~/.password-store`）中：

- `home-gateway/deployment`：目标网络、VPN profile 名称、凭据引用与 `runtime` 参数（见 [examples/deployment.json](../examples/deployment.json)；向后兼容忽略旧条目中的 `connection`/`host` 字段）。
- `vpn/profiles`：共享 VPN 服务端地址、用户名及密码/TOTP 条目名（见 [examples/vpn-profiles.example.json](../examples/vpn-profiles.example.json)）。
- `policy_dir`：指向 `yadm` 为网关选出的策略目录（如 `~/.config/net-policy/gateway`）。

**权限边界**：`./gatewayctl prepare`、`./gatewayctl deploy`、`./gatewayctl backup` **必须以普通用户运行**（直接加 `sudo` 会被拒绝，防止误读 `/root/.password-store`）。用户态解密凭据并打包策略目录后，仅通过进程内存管道交给 `sudo /usr/bin/python3` 写入 `/opt/home-gateway/config/`（目录 `0700`，文件 `0600`）。部署完成后，网关系统服务开机自启完全独立于用户家目录、`yadm` 与 GPG 解锁状态。

## 离线组件与全新设备 Day-0 引导

`gateway/policy.yaml` 通常包含 `GEOSITE,cn` 与 `GEOIP,CN`。为防止全新机器首次执行 `mihomo -t` 时在无代理 `root` 环境下直连 GitHub 超时失败，`tools/fetch-artifacts.py` 会一并预下载并校验：

- `artifacts/mihomo`（固定版本与 SHA256）
- `artifacts/dashboard.tgz`（MetaCubeXD 固定版本与 SHA256）
- `artifacts/geosite.dat` 与 `artifacts/Country.mmdb`（校验上游 SHA256）

在全新设备上首次部署时支持两条路径：

1. **有加密备份（推荐，零外网依赖）**：
   ```sh
   ./gatewayctl deploy --restore /path/to/gateway-backup.tar.gz.gpg --validate-only
   ./gatewayctl deploy --restore /path/to/gateway-backup.tar.gz.gpg
   ```
   离线恢复订阅缓存 `current.yaml`、Geo 库及面板节点选择，同时以当前 `pass` 配置和 `policy_dir` 为准。
2. **全新起步无备份**：
   ```sh
   python3 tools/fetch-artifacts.py --proxy http://<临时代理>
   ./gatewayctl deploy --bootstrap-proxy http://<临时代理>
   ```
   首次借用临时代理拉取第一份订阅，网关启动后每日定时刷新自动复用本机 `127.0.0.1:7897`。

## 状态备份

在普通用户下执行：

```sh
./gatewayctl backup
./gatewayctl backup --verify ~/.local/state/home-gateway/backups/gateway-YYYYMMDD-HHMMSS.tar.gz.gpg
```

快照默认按 `~/.password-store/.gpg-id` 的全部收件人 GPG 加密，明文仅经内存流转不落盘，包含渲染后的配置、策略快照、订阅缓存、Geo 数据库与当前 Mihomo 分组节点选择（不含日志、瞬态 `/run/home-gateway` 文件及正在写入的 `usage.sqlite3`）。
