# Tailscale 远程管理与退出节点

Tailscale 作为宿主机上的标准 `apt` 包（`tailscaled.service`）独立运行，不再锁死固定版本号或阻止系统 `apt upgrade`。`./gatewayctl prepare --apply` 会幂等维护透明代理共存所需的两项兼容配置。

## 安装与兼容机制

1. 按官方签名 APT 源安装 `tailscale` 后，运行 `./gatewayctl prepare --apply`：
   - 写入 `/etc/sysctl.d/91-home-gateway-tailscale.conf`（`net.ipv4.conf.all.src_valid_mark=0`）；
   - 写入 `/etc/systemd/system/tailscaled.service.d/home-gateway.conf`：启用 `TS_DEBUG_FIREWALL_MODE=nftables`，并通过 `BindReadOnlyPaths=/proc/sys/net/ipv4/conf/all/src_valid_mark` 在 `tailscaled` 挂载命名空间内将该文件绑定为只读，阻止 Tailscale 1.98+ 改写 `src_valid_mark=1` 破坏局域网 TPROXY 反向源校验。
   - `prepare.py` 对 Tailscale 的 `nftables` 表采用**结构化安全校验**（核验 `nftables` 模式、标准 hook 优先级、`ts-*` 链前缀与 `0xff0000` 标记掩码不与网关 `0x7001` 冲突），允许系统日常 `apt upgrade tailscale`。
2. 首次登录直接使用原生 CLI（关闭接受路由与 DNS，避免污染网关自身选路与分流 DNS）：
   ```sh
   sudo tailscale up --accept-dns=false --accept-routes=false --ssh=false \
     --advertise-exit-node=false --advertise-routes= --exit-node= --hostname=home-gateway
   ```

## 远程管理与面板访问

- SSH 直接连接网关的 Tailscale IP：`ssh <user>@<网关-Tailscale-IP>`。
- `home_gateway_base` 的 `input_guard` 已对 `tailscale0`（`100.64.0.0/10`）放行 `:9090`（Mihomo 面板，当 `external-controller` 配置为 `0.0.0.0:9090` 时）以及 `network.lan_service_ports` 中声明的本地服务端口，外网接入 Tailnet 后可直接通过 `<网关-Tailscale-IP>:9090/ui/` 访问（仍要求面板密钥）；也可继续使用 `tailscale serve` 或 SSH 端口转发。

## 可选 IPv4 退出节点（Exit Node）

1. 在 `pass` 部署配置的 `runtime.network` 中设 `"tailscale_exit": true`，执行 `./gatewayctl prepare --apply && ./gatewayctl deploy`。
2. 使用原生命令开启或关闭出口发布：
   ```sh
   sudo tailscale set --advertise-exit-node=true
   # 紧急关闭出口（保留远程 SSH 管理）：
   sudo tailscale set --advertise-exit-node=false --advertise-routes=
   ```
3. `home-gateway.service` 内的独立后台线程 `TailscaleFollower` 会自动检测 `AdvertiseRoutes` 中是否含 `0.0.0.0/0`，自动将 OpenConnect 下发的公司网段与公司 DNS `/32` 同步发布到 Tailscale（以便远端客户端选定 Exit Node 后可同时访问公司 `10.x` 内网与 Mihomo 分流策略），并在关闭 Exit Node 时自动清空子网声明；任何 CLI 超时绝不阻塞主线程的 1 秒 TPROXY 监护循环。
