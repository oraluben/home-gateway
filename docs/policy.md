# 分流策略

网关的分流规则来自 `yadm` 管理的静态策略目录（如 `~/.config/net-policy/gateway`），网关自身负责节点订阅、出口角色绑定、TPROXY/NAT、防火墙、分流 DNS、OpenConnect 与运行时。网关运行时不读取 `yadm` 仓库或 `pass`。

## 策略目录契约

部署后固定安装在：

```text
/opt/home-gateway/config/policy/
  policy.yaml
  rules/*.list
```

`policy.yaml` 仅包含 `rule-providers` 与 `rules` 两个标准 Mihomo 字段：

- `rules` 必须以唯一一条 `MATCH,<target>` 结尾；
- `RULE-SET` 引用的名称必须在 `rule-providers` 中声明；
- `rule-providers` 仅支持 `file`（相对策略目录，解析后不得逃逸出该目录）或 `inline`；
- 规则目标只能是内置目标（`DIRECT`、`REJECT`、`REJECT-DROP`、`PASS`、`COMPATIBLE`）或 `runtime.policy.roles` 中声明的角色名；
- 不包含节点、端口、controller、TUN、DNS、IPv6 或 `interface-name`。

## 角色映射与本机复用注意事项

部署配置在 `runtime.policy.roles` 中把虚拟出口角色映射到订阅分组、内置目标，或直接按正则筛选订阅节点组成自动故障切换组（`fallback` / `url-test`）：

```json
"policy_dir": "~/.config/net-policy/gateway",
"runtime": {
  "policy": {
    "roles": {
      "internal-egress": "DIRECT",
      "ai-egress": {
        "type": "fallback",
        "filter": "(?i)AI|美国|\\bUS\\b",
        "prefer": "(?i)AI",
        "url": "https://www.gstatic.com/generate_204",
        "interval": 120,
        "timeout": 5000
      },
      "general-egress": "Main"
    }
  }
}
```

- 字符串目标会生成对应的 `select` 包装组；字典形式的 `fallback` / `url-test` 直接从订阅真实叶子节点（`proxies`）筛选，并支持用 `prefer` 正则将首选节点排在最前（首选节点恢复后自动切回，绝不回落到非目标地区的嵌套分组）。
- 当仅修改策略规则表（`policy_dir`）或 `policy.roles` / `mihomo` 分流参数而网关代码、VPN 与网络配置未变时，`./gatewayctl deploy` 会自动通过 Mihomo 控制接口执行零断连内存热重载（不重启 `openconnect` / `vpn0`）。
- `gateway.config.render_mihomo` **不硬绑定全局 `interface-name`**，使宿主机本机进程经 `127.0.0.1:7897` 命中 `internal-egress -> DIRECT` 时，出站连接能按 Linux 内核路由表自动走 `vpn0` 访问公司网段。
- 为避免本机进程经 `127.0.0.1:7897` 访问 Tailscale 节点（`100.64.0.0/10`、`*.ts.net`）或特殊直连网段时落入末尾 `MATCH,general-egress`，应在 `policy.yaml` 顶部与私网规则一并列出 `IP-CIDR,100.64.0.0/10,DIRECT,no-resolve` 及 `DOMAIN-SUFFIX,ts.net,DIRECT`。
