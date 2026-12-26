# 组件与故障边界

Ubuntu 宿主机上的基础防火墙、网关主守护进程与每日订阅刷新收敛为 **3 个 `systemd` 系统单元**：

| 单元 / 入口 | 职责 | 状态位置 |
|---|---|---|
| `home-gateway-base.service` | 开机 `oneshot` 建立 NAT、`input`/`forward`/`output` 防火墙、`vpn0` MSS 钳制与 `systemd-resolved` 监听 | 规则开机重建 |
| `home-gateway.service` | 运行 `gateway.daemon`：监督 Mihomo、OpenConnect、Usage 子进程，执行 5s 策略路由自愈、15s `systemd-resolved` 分流 DNS 自愈及后台 Tailscale 出口网段同步 | 持久数据在 `/opt/home-gateway/data`，每秒心跳与控制触发在内存 `/run/home-gateway` |
| `home-gateway-subscription.timer` | 每日刷新完整订阅、离线 `mihomo -t` 校验并热重载 Mihomo | `/opt/home-gateway/data/subscription/` |
| `gatewayctl` | 8 个薄子命令：用户态 `prepare`/`deploy`/`backup` + 运行态 `status`/`check`/`ctl`/`update-subscription`/`usage` | 用户态通过内存管道向 `sudo` 单向投递，root 不直读用户家目录 |

## 路由与防泄漏边界

- **单实例复用**：Mihomo 关闭自身 TUN 与 DNS，不硬绑定全局 `interface-name`。局域网及可选 Tailscale Exit 流量经 `nftables prerouting` TPROXY（`:7893`，标记 `0x7001`，策略路由表 `17001`）进入 Mihomo；本机终端及用户态服务通过 `127.0.0.1:7897` 复用同一实例，命中 `DIRECT` 的内网域名按内核路由表自动进入 `vpn0`。
- **三向防火墙守护（`home_gateway_base`）**：
  - `input_guard`：对 `vpn0` 仅放行 `established,related` 回包与必要 ICMP 差错报文，拒绝一切来自公司 VPN 侧的主动新建入站连接；对受管端口（`:9090` 及配置的 `network.lan_service_ports`）仅放行 `lo`、非 `vpn0` 的 `@clients` 与 `tailscale0`。
  - `forward_guard`：对进出 `vpn0` 的 SYN 报文双向执行 `rt mtu` TCP MSS 钳制消除 PMTU 大包黑洞；在 VPN 断开时拒绝 `@clients`（及可选 Tailscale Exit 客户端）发往已缓存 `@corporate` 网段的流量。
  - `output_guard`：在 VPN 断开时拒绝网关宿主机自身发往 `@corporate` 且出口非 `vpn0`/`lo` 的流量，防止本机请求泄漏至上游光猫。
- **路由与 DNS 自愈**：安装时写入 `ManageForeignRoutingPolicyRules=no` 防止 `systemd-networkd` 清空外部策略路由，同时 `daemon` 每 5 秒核验并补回表 `17001` 规则；每 15 秒检查 `systemd-resolved` `MainPID`，若系统更新重启了 `systemd-resolved` 导致 `vpn0` 动态分流 DNS 丢失，自动重刷恢复。

## 掉电与断网自愈

- **光猫掉载不掉 IP**：配合 Netplan `ignore-carrier: true`，光猫或交换机断电重启期间 `lan0` 始终保留静态 IPv4 与默认路由，避免 `systemd-resolved` 和 Mihomo 监听失败崩溃。
- **OpenConnect 认证预算保护**：默认最多尝试 4 次（间隔 15/30/60 秒，连续稳定 600 秒恢复预算）。每次拉起 `openconnect` 前先对 VPN 服务端 `:443` 做一次 3 秒 TCP 握手探活——光猫冷启动或宽带断网期间不启动进程、不扣减 4 次预算；仅当网络已通而认证失败时才消耗预算并停机防锁号。
- **故障边界**：`home-gateway.service` 停止时 `ExecStopPost` 自动摘除 `home_gateway_proxy` TPROXY 表并清理 `vpn0` DNS 缓存，普通局域网直连仍可工作且 `@corporate` 防泄漏继续生效；整台宿主机关机时无外部设备自动接管，需启动宿主机或将下游路由器 WAN 临时指回上级光猫。
