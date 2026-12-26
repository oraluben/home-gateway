# Ubuntu 宿主机准备与网络配置

网关直接运行在 Ubuntu 24.04 或 26.04 `amd64` 物理机（如弱电箱常驻的 Surface Go 或迷你主机）上，使用本机 `gatewayctl` 完成检查、初始化与原子部署，不再依赖 Hyper-V 或跨机 SSH 投递脚本（旧版跨机方案已归档于标签 `archive/hyperv-v0.9`）。

## 物理与系统前置条件

1. **固件与供电保护**：
   - 若使用带电池设备（如 Surface Go），入弱电箱前在 UEFI 中开启 **50% 电池充电上限（Battery Limit）** 防高温鼓包；充电走独立电源口（如 Surface Connect 磁吸口），USB-C 口直插纯总线供电单口有线网卡，避免使用 PD 充电透传扩展坞（防市电闪断触发 PD 角色重置掉网卡）。
   - 迷你主机建议在 BIOS 开启 **来电自启（Restore on AC Power Loss）**。
2. **固化有线网卡 `lan0` 与静态 IPv4**：
   - 参考 [examples/10-usb-lan.link](../examples/10-usb-lan.link) 按 MAC 将有线网卡命名为 `lan0`，并配置 [examples/90-home-gateway-usb-nic.rules](../examples/90-home-gateway-usb-nic.rules) 禁用 USB 网卡自动省电挂起。
   - Ubuntu 桌面版（`graphical.target`）需写入 [examples/90-home-gateway-unmanaged.conf](../examples/90-home-gateway-unmanaged.conf) 让 `NetworkManager` 放手 `lan0`，再写入 [examples/60-home-gateway-lan0.yaml](../examples/60-home-gateway-lan0.yaml)（含 `ignore-carrier: true` 及禁用上联 IPv6 RA/DHCPv6），执行：
     ```sh
     sudo systemctl enable --now systemd-networkd
     sudo netplan apply
     ```
3. **可选受控 Wi-Fi 带外急救通道（`wlp1s0`）**：
   - 在“上游光猫 `.1.0/24` + 下游 Wi-Fi 路由器 WAN NAT `.2.0/24`”拓扑下，可保留内置 Wi-Fi 作为免开箱二层 SSH 急救腿，但**严禁携带默认路由或 DNS**：
     ```sh
     nmcli connection modify "<家庭SSID>" \
       ipv4.method manual ipv4.addresses 192.168.2.201/24 ipv4.gateway "" ipv4.dns "" \
       ipv4.never-default yes ipv4.ignore-auto-dns yes ipv6.method disabled connection.autoconnect yes
     ```
   - `./gatewayctl prepare` 会自动审计选路不变量：一旦发现除 `lan0` 外存在第二条默认路由、其他接口注册了 `systemd-resolved` DNS 或与 `lan0` 共享同一上游子网，将直接拦截报错。
4. **防火墙独占要求**：
   - 禁用 UFW、`firewalld` 与 `nftables.service`；主机上的 Docker 工作负载（`ip/ip6 filter/nat`）及启用 `nftables` 模式的 Tailscale 表会被自动识别放行。

## 检查与初始化（`prepare`）

在仓库目录以普通用户执行：

```sh
./gatewayctl prepare
./gatewayctl prepare --apply
```

- 不带 `--apply` 时为纯只读检查，输出 `blockers` 与待执行的 `changes`。
- `--apply` 幂等完成：
  1. 安装缺失系统包（`python3-yaml`、`nftables`、`openconnect`、`vpnc-scripts`、`curl`、`ca-certificates`、`kmod`）并加载 `tun` 模块；
  2. 写入转发与 `rp_filter=0` / `src_valid_mark=0` sysctl（`/etc/sysctl.d/90-home-gateway.conf`）；
  3. 全局屏蔽系统休眠目标（`systemctl mask sleep.target suspend.target hibernate.target hybrid-sleep.target`），彻底封死桌面版 GDM 未登录界面 20 分钟自动挂起；
  4. 写入 `/etc/apt/apt.conf.d/90-home-gateway-no-reboot` 禁止 `unattended-upgrades` 自动重启；
  5. 若已安装 `tailscale`，幂等写入 `TS_DEBUG_FIREWALL_MODE=nftables` 与 `src_valid_mark` 只读挂载隔离 drop-in；若启用 `tailscale_exit: true`，按需为上联口配置 `UseDNS=no` 的 IPv6 RA drop-in。
