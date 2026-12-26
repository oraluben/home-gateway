# Home Gateway

在 Ubuntu 24.04 / 26.04 `amd64` 宿主机上由 `systemd` 原生运行单一 Mihomo 与 OpenConnect 实例，让全屋局域网设备、可选 Tailscale 远端客户端以及网关宿主机自身的用户态应用共用同一套分流代理、公司 VPN 和 `systemd-resolved` 分流 DNS。

```mermaid
flowchart LR
  WiFi["手机 / Wi-Fi 设备"] --> Router["Wi-Fi 路由器 (WAN 网关/DNS -> 网关 IP)"]
  Router --> GW["Ubuntu 宿主机网关 (lan0)"]
  Local["网关本机终端 / 本地服务"] -->|"127.0.0.1:7897 / vpn0"| GW
  GW --> Modem["光猫 / 上级网关"]
  GW --> VPN["OpenConnect 公司网段 (vpn0)"]
  GW --> Proxy["Mihomo 代理节点"]
```

此项目面向单有线主口（`lan0`）的无人值守家庭网关，仅处理 IPv4 分流；下游路由器应关闭 IPv6，网关上联口亦默认禁用 IPv6 RA/DHCPv6 防止宿主机流量绕行。

## 核心特性

- **单实例全复用**：单一 Mihomo 同时提供局域网 `:7893` TPROXY 透明代理与本机 `127.0.0.1:7897` 混合代理；移除全局 `interface-name` 硬绑定，本机访问内网域名自动经内核路由进入 `vpn0`。
- **公司 VPN 安全与掉电自愈**：OpenConnect 自动采纳下发的 IPv4 split-tunnel 网段与 DNS（拒绝意外全隧道）；发起认证前先做服务端 `:443` TCP 探活——光猫掉电重启或宽带中断期间不空耗 4 次密码/TOTP 认证预算，宽带恢复后自动重连。
- **全向防泄漏与入站防护**：`nftables` 同时挂载 `input_guard`（拒绝来自 `vpn0` 公司网的主动入站探测，保护 `:9090` 面板与声明的 `lan_service_ports`）、`forward_guard`（含 `vpn0` 双向 TCP MSS 钳制防大包卡死）与 `output_guard`（防宿主机自身断 VPN 时向光猫泄漏私网流量）。
- **配置同源与离线自治**：用户态 `yadm`/`pass` 作为规则集与加密凭据源，部署时单向暂存并经 `mihomo -t` 离线校验后原子切换至 `/opt/home-gateway`（失败自动回滚）；断电重启无需人工登录或解锁 GPG 即可 100% 自启动。
- **闪存友好与流量记账**：每秒心跳与控制触发文件置于内存 `/run/home-gateway`（`tmpfs`），SQLite 流量账本采用 WAL `synchronous=NORMAL` 低磨损刷盘。详见 [流量统计](docs/usage.md)。
- **无版本锁死的 Tailscale 兼容**：支持系统 `apt` 正常升级 Tailscale，`prepare` 幂等维护 `nftables` 模式与 `src_valid_mark=0` 只读挂载隔离，主守护进程后台线程自动跟随 `tailscale set --advertise-exit-node=true|false` 同步公司网段。详见 [Tailscale 说明](docs/tailscale.md)。

## 目录与配置边界

| 内容 | 位置 | 说明 |
|---|---|---|
| 网关核心包、薄 CLI `gatewayctl`、示例 | 本仓库 | 公开源码 |
| 部署参数、VPN 服务端/账号与凭据引用 | `pass` 的 `home-gateway/deployment`、`vpn/profiles` | 加密保存在私有 `password-store` |
| 订阅 URL、面板密钥、VPN 密码与 TOTP 种子 | `pass` 独立加密条目 | 仅在 `./gatewayctl deploy` 用户态读取 |
| 分流策略源（`policy.yaml` + `rules/*.list`） | 操作用户 `~/.config/net-policy/gateway` | 部署时打包为 `/opt/home-gateway/config/policy/` |
| 持久运行态（配置、订阅缓存、Geo 库、SQLite） | `/opt/home-gateway/{config,data}`（`0700 root:root`） | 开机离线自启，支持 GPG 加密快照备份与恢复 |
| 瞬态心跳与组件控制文件 | `/run/home-gateway`（内存 `tmpfs`） | 零闪存元数据磨损 |

## 快速部署

宿主机需运行 Ubuntu 24.04 或 26.04 `amd64`（详见 [宿主机准备与网络配置](docs/hosts.md)）：

1. 参考 [examples/deployment.json](examples/deployment.json) 与 [examples/vpn-profiles.example.json](examples/vpn-profiles.example.json) 在 `pass` 中保存部署配置与凭据，并准备好 `policy_dir`（详见 [分流策略](docs/policy.md)）。
2. 参考 `examples/` 固化有线网卡 `lan0` 静态 IPv4（开启 `ignore-carrier: true` 并关闭上联 IPv6 RA），确保系统仅 `lan0` 持有默认路由。
3. 预拉取并校验 Mihomo、MetaCubeXD 与离线 GeoIP/GeoSite 库：

   ```sh
   python3 tools/fetch-artifacts.py
   # 裸机首次引导可传 --proxy http://<临时代理>
   ```

4. 以普通用户在仓库目录检查并初始化宿主机环境：

   ```sh
   ./gatewayctl prepare          # 只读检查系统依赖、防火墙、休眠屏蔽与环路风险
   ./gatewayctl prepare --apply  # 显式安装依赖、写入 sysctl/drop-in 并屏蔽系统休眠
   ```

5. 预检并原子部署（有旧机备份时推荐用 `--restore` 全离线一步到位）：

   ```sh
   ./gatewayctl deploy --validate-only
   ./gatewayctl deploy
   # 或从加密快照恢复订阅缓存、Geo 库与节点选择：
   ./gatewayctl deploy --restore /path/to/gateway-backup.tar.gz.gpg
   ```

## 日常使用（极薄 CLI，不重复包装系统命令）

部署后 `/usr/local/bin/gatewayctl` 软链指向 `/opt/home-gateway/gatewayctl`：

```sh
gatewayctl status                        # 组件状态、TPROXY 路由、分流 DNS 与采集健康度
gatewayctl check                         # 直连、:7897 代理与公司内网站点真实连通性探测
gatewayctl ctl logs vpn --lines 100      # 查看子进程日志（vpn / clash / usage）
gatewayctl ctl retry vpn                 # 手动重置重试预算并重连
gatewayctl ctl stop vpn                  # 停止组件并暂停自动重试
gatewayctl update-subscription           # 立即刷新订阅并热重载 Mihomo
gatewayctl usage --since 1h --proxy-only # 查询 SQLite 流量统计报表
./gatewayctl backup                      # 导出 GPG 加密状态备份（在普通用户下执行）
```

系统服务启停、系统级日志与 Tailscale 直接使用 Linux 原生命令：

```sh
sudo systemctl restart home-gateway
sudo journalctl -u home-gateway -n 100 --no-pager
tailscale status
sudo tailscale set --advertise-exit-node=true   # 开启退出节点（主守护进程自动跟随发布 VPN 网段）
```

网页面板默认通过 `http://<网关-IP>:9090/ui/`（或 `<Tailscale-IP>:9090/ui/`）访问并验证密钥。

更多文档：[组件与故障边界](docs/architecture.md) · [宿主机与网络设置](docs/hosts.md) · [分流策略](docs/policy.md) · [持久化与备份恢复](docs/persistence.md) · [流量统计](docs/usage.md) · [Tailscale 说明](docs/tailscale.md)。

## 单测验证

```sh
/usr/bin/python3 -m unittest discover -s tests -v
```
