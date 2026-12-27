# 第三方组件与镜像说明

本插件包（`shadowrt-1.0.0.mihub`）**不打包任何第三方二进制程序或容器镜像**，仅包含本插件原创的 Python 后端、POSIX sh 脚本与前端功能代码（GPL-3.0-or-later，见 `LICENSE`）；前端样式 `ui/styles.css` 与上游主插件逐字节一致，沿用其许可。

## 运行时可选获取的镜像

首次安装时，用户可选择下列两种来源之一，均由设备在本地获取，不随插件包分发：

| 模式 | 内容 | 获取方式 | 许可 |
|---|---|---|---|
| 官方原版（默认） | iStoreOS 24.10.8 / 25.12.6 `armsr-squashfs-combined-efi.img.gz` 的分区 2 rootfs，经 `docker import` 生成 `istoreos-official:arm64` | 官方固件源 `fw.d4ctech.com` / `fw.koolcenter.com` / `downloads.istoreos.com`，多源重试；或用户通过 SSH 手动导入 | iStoreOS / OpenWrt 项目，GPL-2.0-or-later 及随附组件各自许可，详见 https://github.com/istoreos/istoreos |
| 公开镜像 | `wukongdaily/openwrt-istoreos:arm64-latest`（第三方预置插件镜像） | Docker Hub 及国内加速器 `docker.1panel.live`、`docker.1ms.run`、`docker.xuanyuan.me`、`hub.rat.dev`、`docker.m.daocloud.io`，失败回退直连 | 遵循镜像发布者声明；仅作为可选快速通道，默认不启用 |

官方原版模式不含第三方预置插件，是推荐选项。插件提供的所有网络看护、DHCP 下发禁止与基线还原逻辑均在宿主侧执行，不依赖镜像内任何定制脚本。

## 设备侧依赖

- `openssl`（用于生成容器 root 密码 SHA-512 哈希）、`curl`、`gzip`、`tar`、`losetup`、`mount`（squashfs）、`iptables`、`ip`、`systemctl`
- `/data/docker/docker`（设备自带 Docker 客户端）
- 以上均为设备系统自带组件，不由本插件分发。
