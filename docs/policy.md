# 分流策略

网关的分流规则来自策略目录，由策略源（例如 yadm net-policy）针对网关主机选出。网关自身负责节点订阅、出口角色、TPROXY/NAT、DNS、VPN 和运行时。

策略源不参与网关运行时；网关不读取 yadm 的仓库、密码库或模板。

## 策略目录

策略目录固定安装在：

```text
/opt/home-gateway/config/policy/
  policy.yaml
  rules/*.list
```

`policy.yaml` 只包含两个标准 Mihomo 字段：

```yaml
rule-providers:
  ai:
    type: file
    behavior: classical
    format: text
    path: ./rules/AI-domains.list
rules:
  - IP-CIDR,127.0.0.0/8,DIRECT,no-resolve
  - RULE-SET,ai,ai-egress
  - MATCH,general-egress
```

要求：

- 顶层只能是 `rules` 和 `rule-providers`；
- `rules` 必须以 `MATCH` 结尾，且只能出现一次；
- `RULE-SET` 引用的名字必须在 `rule-providers` 中定义；
- 规则目标只能是 Mihomo 内置目标（`DIRECT`、`REJECT`、`REJECT-DROP`、`PASS`、`COMPATIBLE`）或 `policy.roles` 中映射的角色；
- `rule-providers` 支持 `file` 和 `inline`；`file` 的 `path` 相对于策略目录，解析后必须仍在策略目录内且文件存在；
- 策略不包含 `proxies`、`proxy-groups`、`proxy-providers`、运行时端口、controller、TUN、DNS、IPv6 或凭据；
- 不需要 `schema`、`roles` 或 `metadata` 字段。

策略文件本身可以是普通文件，也可以是 yadm 选出的符号链接；部署工具会读取实际内容并打包成目标上的普通文件。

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

规则加载：

- 策略始终是必需的；不存在“未启用策略时使用订阅自带规则”的模式；
- 订阅只提供 `proxies`、`proxy-providers` 和 `proxy-groups`；订阅自带的 `rules` 与 `rule-providers` 会被忽略；
- `subscription.required_groups` 校验角色包装所需的订阅分组；
- `runtime.mihomo` 不得包含 `proxies`、`proxy-groups`、`proxy-providers`、`rules`、`rule-providers` 这些策略或节点字段；运行时字段仍由 home-gateway 覆盖；
- 规则文件随策略目录一起备份和回滚；订阅刷新不改写它们。

## 部署输入

操作机部署配置增加一个顶层 `policy_dir`，指向已经选好的策略目录：

```json
"policy_dir": "~/.config/net-policy/gateway",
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

部署工具读取目录中的普通文件（跟随文件符号链接）并安装到目标的 `config/policy/`。`policy.yaml` 必须存在。

## 与 yadm 的分工

yadm 按 host/class 选出每台机器的配置：

- `mac` 使用 airport provider 和本机运行时；
- `company` 使用公司 provider 和 company 规则；
- `gateway` 使用静态 home 规则，节点、角色映射、OpenConnect 和运行时由 home-gateway 提供。

规则列表是独立文件组，规则顺序和 provider 定义放在静态 ruleset 中。网关主机通过 yadm `##` 条件选出 `~/.config/net-policy/gateway/policy.yaml`，同目录下的 `rules/` 是它的规则组。网关不需要 yadm 模板渲染，也不需要导出器或内联规则。

其他主机继续使用各自的 profile；Mac/company 的 profile 仍用少量模板注入私有 provider 和运行参数。网关运行不依赖 yadm。
