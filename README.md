# ShadoWRT 旁路由（Xiaomi NAS Plugin Hub 扩展）

在小米智能存储中运行一个独立的路由分身，让手机或电脑把上网网关指到它上面，就能使用分流、广告过滤、DNS 过滤等功能；NAS 自身联网方式不受影响。外观与交互沿用上游 HyperGlass 设计系统（`styles.css` 与上游逐字节一致）。

## 新用户如何订阅并安装

1. 在小米 NAS 插件市场 → 软件源 → 添加源：
   - 源地址：`https://raw.githubusercontent.com/zh8416/xmhub-shadowrt/catalog/catalog.json`
   - 源公钥指纹：`340af05d7d43dbe9425537d8f2aad130f9d432cf4026a69ca325ded0070b7061`
2. 在扩展市场找到「ShadoWRT 旁路由」，点安装。
3. 打开插件 → 「安装」页：确认分身静态地址（默认 `10.20.3.11`）、填分身后台密码、选镜像来源，点「保存配置」→「安装并启动」。也可先在「镜像」页提前下载镜像并查看进度。
4. 回到「概览」页，点击分身地址（默认 `10.20.3.11`）即可进入分身管理页面，用刚才设置的密码登录；点实例行的「编辑」可修改地址、网关/DNS、镜像来源与后台密码。
5. 若分身异常或 NAS 联网异常，只要 APP 页面还能打开，可在「概览」点「一键恢复宿主网络」停掉分身并逐项比对安装前快照还原；不会删除配置、密码或镜像。页面打不开时请断电重启 NAS（开机自愈会自动还原），或通过 SSH 执行 `/data/backup/plugins/shadowrt/rollback.sh`。

## 分身数据存放与恢复出厂

- 分身的可持久数据（UCI 配置、root 家目录、SSH 主机密钥、分身后台密码哈希）通过 bind mount 存放在机主机械硬盘目录 `/nas/pool0/u<机主ID>/plugin/shadowrt/shadowrt1/`，不在 9.7G 的 `/data` 分区；镜像的离线备份包存放在同目录的 `images/`。
- Docker 全局 `data-root` 保持系统默认 `/data/docker_data`（由 `/etc/config/mi_docker` 决定，重启固定、恢复出厂重置）；`/nas/pool0` 为 fuse.cfs，不支持作为 overlay2 数据目录，因此不改 Docker 设置。
- NAS 恢复出厂设置但保留硬盘数据后，重装插件会自动扫描历史分身数据文件夹并载入配置；镜像优先从机械盘离线包导入，无需重新联网下载，点「安装并启动」即可按原配置继续运行。
- 卸载顺序：先在插件「卸载」页点「一键清理」（还原宿主网络、按镜像识别并删除所有 ShadoWRT 相关容器与镜像、按固定文件名删除机械盘上的镜像离线备份包、清理 `/data` 状态与兜底单元；机械盘分身配置目录与用户自行挂载的其他目录保留），再到插件市场卸载本插件并选择「仅卸载程序（保留全部配置与状态）」。不要直接从插件市场卸载。

## 重要边界

- **分身固定使用静态地址**（默认 `10.20.3.11`）：本机单网口与 NAS 共用物理地址，分身的 DHCP 广播无法送达主路由，故 1.0.6 起收起 DHCP 客户端选项，接口与部署脚本均仅接受静态地址；历史配置会自动收敛为静态。概览页展示的也是局域网侧地址（`10.20.3.11`），不再显示 Docker 内网地址 `172.30.0.2`。
- **网络方式**：分身通过宿主 IP 转发 + `proxy_arp` 接入局域网，无 NAT；NAS 主网卡 `enu1u3` 不加入任何桥、不进入混杂模式，分身与 NAS 共用宿主 MAC（这是为规避本机 RTL8153 USB 网卡在桥接混杂模式下卡死而做的取舍）。
- **分身绝不提供 DHCP 下发**：安装页不提供该选项，后端拒绝 `dhcp_server` 字段；容器默认 `dhcp.lan.ignore=1`、禁用 dnsmasq/odhcpd 与 QuickStart 的 DHCP/DNS 引导；10 秒守护同时检查宿主与容器内 67/547 端口，一旦发现下发立即停容器并回滚。请不要在分身后台自行开启 DHCP 服务器。
- **镜像不进插件包**：插件包仅含编排与看护代码。首次安装自动获取镜像，按 `docker.1panel.live`、`docker.1ms.run`、`docker.xuanyuan.me`、`hub.rat.dev`、`docker.m.daocloud.io` 顺序尝试加速器（公开镜像模式），或按官方源多源重试导入官方原版 armsr rootfs（默认）。若官方源不可达，也可通过 SSH 手动 `docker import` 为 `istoreos-official:arm64` 后重试。

## 宿主机网络兜底（五层）

1. **安装前全量快照 + 离线可跑回滚脚本**：`/data/backup/plugins/shadowrt/rollback.sh`，纯 POSIX sh，不依赖 Python/Docker/网络/Hub，一行命令还原原厂单口网络。
2. **原子事务 + 90 秒独立 watchdog**：部署/启停/卸载全在设备本地单脚本执行，失败自动回滚，不依赖 SSH 会话存活。
3. **10 秒健康守护** `shadowrt-guard.service`：纠正 dhcpcd 续租写回的物理口地址与竞争路由，复查 67/547 无 DHCP 服务，连续 3 次真实故障自动回滚。
4. **开机自愈** `shadowrt-boot.service` + `minas.boot_check.service.d/90-shadowrt-guard.conf` drop-in：按启用标记幂等重建或清理，重建失败自动退回原厂单口。
5. **一键恢复**：概览页「恢复宿主网络」按钮，仅在 APP 页面可访问时可用，用于停止分身并还原宿主网络；页面打不开时靠断电重启或 SSH 离线脚本收敛回 `10.20.3.10/22`，无需恢复出厂设置、不动硬盘数据。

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
