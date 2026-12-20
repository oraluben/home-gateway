# 分流策略与网关角色

策略与网关运行时分开维护：

- 外部策略源（例如 yadm 的 net-policy）提供规则、规则集和默认分流；
- home-gateway 提供节点订阅、代理分组、TPROXY/NAT、DNS、VPN 和服务监督；
- 策略源不在网关上运行，也不需要网关读取它的仓库、密码库或模板。

当策略源是 yadm net-policy 时，网关的规则应来自 yadm 为**网关这台主机**渲染出的策略。yadm 继续按 host/class 选择具体规则；网关主机应有一个明确的 yadm profile/class，Mac 和其他 Linux 的 profile 保持不变。默认分流由网关主机的 yadm profile 决定，home-gateway 不硬编码它，只消费最终规则并实现节点、出口分组和运行时。导出时必须使用网关主机的渲染结果；如果在其他主机执行导出，需要显式指定目标 host/class，否则会误用当前操作机的规则。

## 策略文件

策略文件是 YAML 映射，放在网关配置目录下，例如 `config/policy/gateway-policy.yaml`。路径相对于网关配置目录。

```yaml
schema: 1
roles:
  - internal-egress
  - ai-egress
  - general-egress
rule-providers:
  internal:
    type: file
    behavior: classical
    format: text
    path: rules/DeepSeek-internal.list
  ai:
    type: file
    behavior: classical
    format: text
    path: rules/AI-domains.list
rules:
  - IP-CIDR,127.0.0.0/8,DIRECT,no-resolve
  - RULE-SET,internal,internal-egress
  - RULE-SET,ai,ai-egress
  - GEOSITE,cn,DIRECT
  - GEOIP,CN,DIRECT
  - MATCH,general-egress
metadata:
  profile: gateway
```

要求：

- `schema` 目前只能是 `1`；
- `roles` 声明规则允许使用的网关角色名；
- 规则的目标只能是已声明的角色或 Mihomo 内置目标，例如 `DIRECT`、`REJECT`、`REJECT-DROP`、`PASS`、`COMPATIBLE`；
- `RULE-SET` 引用的名字必须在 `rule-providers` 中定义；
- 规则必须以 `MATCH` 结尾，且只能出现一次；
- `rule-providers` 中 `type: file` 的相对路径按策略文件所在目录解析；
- `metadata` 仅作版本和来源标记，不参与运行配置；
- 策略文件不能设置端口、controller、TUN、DNS、IPv6 等运行时字段，也不能定义节点或分组。

## 网关配置

在目标网关配置中启用策略并实现角色：

```yaml
policy:
  enabled: true
  file: policy/gateway-policy.yaml
  roles:
    internal-egress: DIRECT
    ai-egress: 🤖AI服务
    general-egress: 🚀代理线路
```

通过 pass 部署时，这些字段位于部署 JSON 的 `runtime.policy` 下。`roles` 的值可以是订阅中的分组、订阅中的代理名，或 `DIRECT` 等内置目标。home-gateway 会为每个角色生成一个 `select` 包装组，并保留订阅中该目标分组自己的节点选择。

策略文件源同时由操作机部署配置中的顶层 `policy_bundle` 指定：

```json
"policy_bundle": "~/.local/state/home-gateway/policy",
"runtime": {
  "policy": {
    "enabled": true,
    "file": "policy/gateway-policy.yaml",
    "roles": {
      "internal-egress": "DIRECT",
      "ai-egress": "🤖AI服务",
      "general-egress": "🚀代理线路"
    }
  }
}
```

`policy_bundle` 是一个操作机目录，其根目录对应网关的 `config/policy/`。上面的例子要求该目录包含 `gateway-policy.yaml`，规则集路径相对于策略文件解析。部署工具把整个目录打包送到目标并校验；目录中不能有符号链接。操作机上的策略源（如 yadm 导出）只需产出这个目录，不需要进入网关运行时。启用策略时必须提供 `policy_bundle`；关闭策略时不能提供它。

启用策略后：

- 订阅只提供 `proxies`、`proxy-providers` 和 `proxy-groups`；订阅自带的 `rules` 与 `rule-providers` 不再进入运行配置；
- `subscription.required_groups` 仍校验角色包装所需的订阅分组；
- `runtime.mihomo` 不得包含 `proxies`、`proxy-groups`、`proxy-providers`、`rules`、`rule-providers` 这些策略或节点字段；运行时字段仍由 home-gateway 覆盖；
- 每个声明的角色必须在 `policy.roles` 中有映射，代理目标必须存在于订阅或内置目标中；
- 未启用策略时保持原来的订阅规则行为。

策略文件及规则列表由部署步骤安装到网关配置目录，并随部署回滚一起恢复。策略源（yadm 或其他导出流程）负责生成策略文件和资源；网关服务只读取已安装的文件，因此网关运行不依赖策略源工具。
