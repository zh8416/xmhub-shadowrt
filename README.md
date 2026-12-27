# ShadoWRT 旁路由（Xiaomi NAS Plugin Hub 扩展）

在小米智能存储中运行一个独立的路由分身，让手机或电脑把上网网关指到它上面，就能使用分流、广告过滤、DNS 过滤等功能；NAS 自身联网方式不受影响。外观与交互沿用上游 HyperGlass 设计系统（`styles.css` 与上游逐字节一致）。

## 新用户如何订阅并安装

1. 在小米 NAS 插件市场 → 软件源 → 添加源：
   - 源地址：`https://raw.githubusercontent.com/zh8416/xmhub-shadowrt/catalog/catalog.json`
   - 源公钥指纹：`340af05d7d43dbe9425537d8f2aad130f9d432cf4026a69ca325ded0070b7061`
2. 在扩展市场找到「ShadoWRT 旁路由」，点安装。
3. 打开插件 → 「安装」页：选 IP 协议（静态地址 / 从路由器获取 DHCP）、填分身后台密码、选镜像来源，点「保存配置」→「安装并启动」。也可先在「镜像」页提前下载镜像并查看进度。
4. 回到「概览」页，点击分身地址（默认 `10.20.3.11`）即可进入分身管理页面，用刚才设置的密码登录；点实例行的「编辑」可修改地址、获取方式、网关/DNS、镜像来源与后台密码。
5. 若分身内部异常、页面打不开或网络异常，在「概览」点「一键恢复宿主网络」即可停掉分身并逐项比对安装前快照还原；不会删除配置、密码或镜像。

## 重要边界

- **IP 协议可自由选择**：静态地址（默认 `10.20.3.11/22`）或从主路由获取 DHCP；后者固定容器 MAC 并动态读取租约地址。
- **分身绝不提供 DHCP 下发**：安装页不提供该选项，后端拒绝 `dhcp_server` 字段；容器默认 `dhcp.lan.ignore=1`、禁用 dnsmasq/odhcpd 与 QuickStart 的 DHCP/DNS 引导；10 秒守护同时检查宿主与容器内 67/547 端口，一旦发现下发立即停容器并回滚。请不要在分身后台自行开启 DHCP 服务器。
- **镜像不进插件包**：插件包仅含编排与看护代码。首次安装自动获取镜像，按 `docker.1panel.live`、`docker.1ms.run`、`docker.xuanyuan.me`、`hub.rat.dev`、`docker.m.daocloud.io` 顺序尝试加速器（公开镜像模式），或按官方源多源重试导入官方原版 armsr rootfs（默认）。若官方源不可达，也可通过 SSH 手动 `docker import` 为 `istoreos-official:arm64` 后重试。

## 宿主机网络兜底（五层）

1. **安装前全量快照 + 离线可跑回滚脚本**：`/data/backup/plugins/shadowrt/rollback.sh`，纯 POSIX sh，不依赖 Python/Docker/网络/Hub，一行命令还原原厂单口网络。
2. **原子事务 + 90 秒独立 watchdog**：部署/启停/卸载全在设备本地单脚本执行，失败自动回滚，不依赖 SSH 会话存活。
3. **10 秒健康守护** `shadowrt-guard.service`：纠正 dhcpcd 续租写回的物理口地址与竞争路由，复查 67/547 无 DHCP 服务，连续 3 次真实故障自动回滚。
4. **开机自愈** `shadowrt-boot.service` + `minas.boot_check.service.d/90-shadowrt-guard.conf` drop-in：按启用标记幂等重建或清理，重建失败自动退回原厂单口。
5. **一键恢复**：概览页「恢复宿主网络」按钮；即使页面打不开，断电重启也会收敛回 `10.20.3.10/22`，无需恢复出厂设置、不动硬盘数据。

铁律：**绝不修改 `/etc/dhcpcd.conf`、绝不重启 dhcpcd、不使用 `denyinterfaces`**。卸载末尾与安装前快照做全量 diff 校验（IP、路由、iptables/nat、dhcpcd.conf 哈希、容器清单），完全一致才算卸载成功。

## 平台依赖

- 小米智能存储 `linux-arm64`，内核需支持 `CONFIG_BRIDGE` 与 squashfs
- 设备自带 Docker 客户端 `/data/docker/docker`
- Hub SDK ≥ 1.3.4（声明 `dataVersion: 1` 的最低合法值；已在 Hub 1.6.0 实机验证）

## 开发与发布

```sh
python3 xmhub-plugin.pyz check .
python3 xmhub-plugin.pyz pack . --unsigned --out /tmp/out
```

提交到 `main` 后手动触发 `.github/workflows/release.yml`；仓库 Secret `PLUGIN_SOURCE_SIGNING_KEY`（P-256 私钥）用于签名并更新 `catalog` 分支。私钥不随仓库分发。

## 许可

本插件原创代码采用 GPL-3.0-or-later，详见 `LICENSE`；运行时获取的其他软件许可详见 `NOTICE.md`。
