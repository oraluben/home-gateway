# 分流策略

网关的分流规则来自一个单文件策略，由策略源（例如 yadm net-policy）针对网关主机渲染。网关自身负责节点订阅、出口角色、TPROXY/NAT、DNS、VPN 和运行时。

策略源不参与网关运行时；网关不读取 yadm 的仓库、密码库或模板。

## 策略文件

策略文件固定安装在：

```text
/opt/home-gateway/config/policy.yaml
```

它只包含两个标准 Mihomo 字段：

```yaml
rule-providers:
  internal:
    type: inline
    behavior: classical
    payload:
      - DOMAIN-SUFFIX,internal.example
  ai:
    type: inline
    behavior: classical
    payload:
      - DOMAIN-SUFFIX,ai.example
rules:
  - IP-CIDR,127.0.0.0/8,DIRECT,no-resolve
  - RULE-SET,internal,internal-egress
  - RULE-SET,ai,ai-egress
  - GEOSITE,cn,DIRECT
  - GEOIP,CN,DIRECT
  - MATCH,general-egress
```

要求：

- 顶层只能是 `rules` 和 `rule-providers`；
- `rules` 必须以 `MATCH` 结尾，且只能出现一次；
- `RULE-SET` 引用的名字必须在 `rule-providers` 中定义；
- 规则目标只能是 Mihomo 内置目标（`DIRECT`、`REJECT`、`REJECT-DROP`、`PASS`、`COMPATIBLE`）或 `runtime.policy.roles` 中映射的角色；
- `rule-providers` 必须使用 `type: inline`，`payload` 是字符串列表；这样策略是一个自包含文件，不会引用目标上的额外规则集文件；
- 策略不包含 `proxies`、`proxy-groups`、`proxy-providers`、运行时端口、controller、TUN、DNS、IPv6 或凭据；
- 不需要 `schema`、`roles` 或 `metadata` 字段。

## 网关角色

目标网关配置用 `policy.roles` 把规则中的角色映射到网关订阅：

```yaml
policy:
  roles:
    internal-egress: DIRECT
    ai-egress: 🤖AI服务
    general-egress: 🚀代理线路
```

通过 pass 部署时，这些字段位于部署 JSON 的 `runtime.policy` 下。`roles` 的值可以是订阅中的分组、订阅中的代理名，或 `DIRECT` 等内置目标。home-gateway 为每个角色生成一个 `select` 包装组，并保留订阅中目标分组自己的节点选择。

启用规则：

- 策略始终是必需的；不存在“未启用策略时使用订阅自带规则”的模式；
- 订阅只提供 `proxies`、`proxy-providers` 和 `proxy-groups`；订阅自带的 `rules` 与 `rule-providers` 会被忽略；
- `subscription.required_groups` 校验角色包装所需的订阅分组；
- `runtime.mihomo` 不得包含 `proxies`、`proxy-groups`、`proxy-providers`、`rules`、`rule-providers` 这些策略或节点字段；运行时字段仍由 home-gateway 覆盖。

## 部署输入

操作机部署配置增加一个顶层 `policy_file`，指向已经渲染好的策略 YAML：

```json
"policy_file": "~/.local/state/home-gateway/gateway-policy.yaml",
"runtime": {
  "policy": {
    "roles": {
      "internal-egress": "DIRECT",
      "ai-egress": "🤖AI服务",
      "general-egress": "🚀代理线路"
    }
  }
}
```

部署时读取该文件内容并安装到目标的 `config/policy.yaml`。策略文件随配置目录备份和回滚；它不是由订阅刷新改写的。

## 与 yadm 的分工

yadm 继续按 host/class 为每台机器渲染具体规则：

- `mac` 使用 airport provider 和本机运行时；
- `company` 使用 company provider 和 company 规则；
- 网关主机使用自己的 yadm profile/class，规则通常与 Mac 共用家庭规则（共享模块、直连例外、CN 直连默认），但节点、角色映射、OpenConnect 和运行时由 home-gateway 提供。

yadm 导出的产物只需是一个单文件策略：渲染该 host 的规则后，把规则列表内联进 `rule-providers` 的 `payload`。不需要复制 provider、节点凭据、分组或运行时。其他主机继续使用各自的 profile；网关运行不依赖 yadm。
