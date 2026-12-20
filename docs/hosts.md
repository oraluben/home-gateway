# 平台部署与职责

网关统一运行环境为 Ubuntu 24.04 或 26.04 amd64。`host.backend` 选择 `hyperv` 或 `linux`，共享部署通过 SSH 访问该 Ubuntu 目标，与操作机的系统分开。网关由目标上的 systemd 直接运行，不依赖 Docker；Docker 可以作为主机上的独立工作负载使用。

| 层 | 目录 / 入口 | 职责 |
|---|---|---|
| 网关核心 | `image/`、顶层 Python/Shell 脚本 | 宿主机监督、透明代理、VPN、DNS、订阅和状态 |
| 共享维护 | `tools/` | 凭据提取、部署事务、日志与组件重试、加密备份、恢复、通用 cloud-init seed |
| Hyper-V 适配 | `hosts/hyperv/` | VHDX、Windows 外部交换机、VM、启动设置、创建失败后的网络恢复 |
| Linux 主准备 | `hosts/linux/prepare.py`、`hosts/linux/tailscale.py` | Ubuntu 条件检查、系统依赖、指定网卡的转发设置、可选 Tailscale |
| Windows 便捷入口 | 顶层 PowerShell | WSL 路径转换、原命令兼容、面板剪贴板与浏览器 |

两种部署使用同一份 `config/gateway.yaml`、`data/` 和加密备份格式。Hyper-V 参数与操作机的 yadm/pass 不进入网关运行配置。Linux 操作机也能通过 SSH 维护 Hyper-V 中的网关；Windows 操作机同样能维护原生 Linux 网关。

## Hyper-V

pass 部署条目使用 `host: {"backend": "hyperv", "hyperv": {...}}`，描述的是目标 VM。Windows 便捷入口默认使用系统默认 WSL；可用环境变量 `HOME_GATEWAY_WSL_DISTRIBUTION` 临时选择其他发行版，无需给管理端设置 yadm class。Linux SSH 使用本机 `~/.ssh/home-gateway_ed25519` 与 `~/.ssh/home-gateway_known_hosts`；WSL 缺少自身密钥时自动复用 Windows 的对应文件。特殊环境可显式设置 `connection.SshExecutable/KeyPath/KnownHostsPath`；旧的 `operator.WslDistribution` 与顶层 `hyperv` 继续兼容。

新建的顺序：准备固定版本的 cloud image 与 seed，创建 VM，核验 SSH 主机密钥，准备 Ubuntu 目标，预检并部署。顶层 `Prepare-VM.ps1`、`Initialize-VM.ps1`、`Get-VMStatus.ps1`、`Restore-HostNetwork.ps1` 继续可用。磁盘转换和 ISO 创建留在 Hyper-V 适配中，cloud-init 内容由共享工具生成。虚拟机内同样安装宿主机原生网关，不再需要 Docker。

### Windows 有线网络排查

`./Host-Network.ps1` 导出本机地址、DHCP 租约、路由、网卡计数、远程桌面状态以及最近两天的网络/启动日志。按接口 GUID 和当前接口索引记录，不依赖重启后可能变化的索引。管理员运行时还会记录 Hyper-V 启动设置、交换机和 VLAN；普通权限无法读取的项目在报告中注明。

建议在管理员 PowerShell 中预先运行 `./Host-Network.ps1 -EnableLogging`：开启 Windows 自带的 DHCP Operational 日志，使用 4 MiB 循环存储，下次开机或网络中断时自动记录，无需用户登录或额外的常驻程序。它不修改 IP、网关、DNS、交换机或电源设置，也不重连网络。原日志设置保存在本地，可用 `-RestoreLogging` 恢复。

报告默认保存到 `~/.local/state/home-gateway/network/`。故障后即使只能把主机拿回来，再运行一次导出即可。报告含本机 IP、MAC、设备名称和网络事件，应留在本地，分享前检查内容；工具不读取 pass、VPN 密码或订阅配置。若 DHCP 失败，报告能确认失败时间和客户端状态，但定位墙口、光猫端口或链路上的丢包仍需要现场对照或抓包。Windows 显示 `169.254.*` 表示 IPv4 自动配置回退；VM 的固定地址和链路 Up 状态不能证明上游可达。

## Linux 主机

使用 `examples/deployment.linux.example.json`。它不需要 Hyper-V、WSL、虚拟机参数或 SSH 公钥注入字段。操作机的 SSH 私钥与 known_hosts 支持 `~`；`runtime.network.interface` 填实际的网卡名，例如 `enp1s0`。不要把配置中的示例接口照搬到目标。分流规则由 `runtime.policy.roles` 映射，并通过操作机上的单文件 `policy_file` 提供；见 [策略文件](policy.md)。

部署前在目标完成：

1. Ubuntu 24.04 或 26.04 amd64，systemd 与 systemd-resolved 正常运行。
2. LAN 接口具有持久静态 IPv4，地址在上级 DHCP 池外；默认路由与公共 DNS 指向预期上游。持久网络配置通过 Ubuntu 的 Netplan 等原生管理方式完成，项目不接管它。
3. SSH 可用，部署用户具备无需交互的 sudo 权限。通过可信渠道确认 SSH 主机密钥。
4. 没有 UFW、firewalld、nftables.service 或无关的 nftables 表。主机可以有 Docker 工作负载；Docker 常见的 `ip/ip6 filter/nat` 表会被保留。DNS 和代理端口不能被其他进程占用。
5. 主机时间同步正常，因为 VPN TOTP 依赖准确时间。

网关需要独占自己的 nftables 表、策略路由、VPN 路由、DNS 设置和转发 sysctl。其他防火墙管理器、本机 VPN 或自定义网络规则可能改变这些状态；需要时先移出或使用独立网关设备。

从操作机运行：

```sh
python3 tools/prepare-host.py
python3 tools/prepare-host.py --apply
python3 tools/deploy.py --validate-only
python3 tools/deploy.py
python3 tools/gateway.py status
```

检查阶段读取部署参数并上传短暂的检查脚本，不修改系统配置，也不提取 VPN 密码或订阅 URL。它检查系统、架构、网卡/IP/默认路由、DNS/代理端口、防火墙、Docker 旧式表、系统依赖和 TUN。输出 `blockers` 与拟执行的 `changes`。

显式 `--apply` 安装缺少的依赖（OpenConnect、vpnc-scripts、nftables、iproute2、curl、CA 证书、PyYAML、kmod），写并应用本项目的 sysctl 文件，按需安装 Tailscale 的 IPv6 RA drop-in。它不安装或修改 Docker，不重启运行中的网关服务。原配置保存在目标 `/var/lib/home-gateway/host-before/`，供人工恢复参考；这是主机初始化材料，不属于可跨平台恢复的网关状态备份。首次初始化不是整个系统的原子事务；中途失败先检查原因再显式重试，不自动循环。

主机已准备好后，重复执行为空操作，不访问软件源。部署和 `--validate-only` 都先检查主机条件，不隐式执行初始化。

## 后续平台

Ubuntu 26.04 与 24.04 使用同一套系统依赖和 native 服务。KVM 自动创建、ARM 和其他发行版暂未实现。现有测试覆盖配置兼容、策略组合、主机冲突拒绝、初始化重复执行与配置保留；宿主机原生模式尚未在独立物理 Linux 主机上完成安装验证。
