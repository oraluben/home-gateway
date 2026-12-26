# Mihomo 流量记账

`gateway/usage.py` 包含每秒 `/connections` 采样采集器与 SQLite 账本查询实现，随 `home-gateway.service` 自动作为受管子进程运行，停止或异常不影响 Mihomo 转发与 OpenConnect。

## 查询与控制命令

```sh
gatewayctl usage --status                           # 采集器状态、最后提交与数据库体积
gatewayctl usage --since 1h --group-by host --proxy-only
gatewayctl usage --since 24h --group-by outbound
gatewayctl usage --since 1h --group-by protocol
gatewayctl usage --since 15m --group-by source
gatewayctl usage --since 5m --group-by time --bucket-seconds 1 --limit 120
gatewayctl usage --since 1h --json
gatewayctl ctl logs usage
gatewayctl ctl retry usage
gatewayctl ctl stop usage
```

## 低磨损持久化设计（保护板载 eMMC / SSD）

- **瞬态心跳放内存**：采集器每 5 秒刷新的健康状态写入内存 `tmpfs` `/run/home-gateway/usage-status.json`（与主守护进程每秒刷新的 `/run/home-gateway/status.json` 一致），不在磁盘上产生高频文件重命名与 ext4 元数据日志。
- **SQLite 低磨损 WAL**：账本位于 `/opt/home-gateway/data/usage.sqlite3`，启用 `journal_mode=WAL` 与官方推荐的 `synchronous=NORMAL`，每 **15 秒** 将累积样本与连接高水位检查点在同一事务中批量提交一次（无样本时不写盘），大幅降低对板载不可更换闪存的 `fsync` 磨损与弱电箱发热。
- **容量与保留期**：默认保留 48 小时、上限 1024 MiB（可在 `runtime.usage` 中配置 `enabled`、`retention_hours`、`max_mib`），每分钟小批量递增清理过期样本。

## 数字含义

- **Global**：Mihomo 全局累计上传/下载字节差分（含 `DIRECT` 与采样间隔内已关闭的短连接）。
- **Observed**：采样时刻存活连接的可归因明细增量（区分 `direct`、`proxy`、`unknown`，排除 `Inner` 内部连接，不重复累加代理组层级）。当网关宿主机本机进程经 `127.0.0.1:7897` 复用同一 Mihomo 时，本机与下游局域网流量统一纳入账本（本机来源 IP 显示为 `127.0.0.1`，经下游 NAT 路由器转发的无线设备来源 IP 显示为该路由器 WAN 地址）。
