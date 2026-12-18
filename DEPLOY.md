# 云猎哨兵 CloudSentinel · iStoreOS 详细部署指南

本指南面向 iStoreOS（基于 OpenWrt 的软路由系统），从零到可用全程命令。端口：**8899**。

---

## 目录

1. [环境准备](#1-环境准备)
2. [上传项目到 iStoreOS](#2-上传项目到-istoreos)
3. [配置 .env](#3-配置-env)
4. [构建并启动](#4-构建并启动)
5. [访问与放行端口](#5-访问与放行端口)
6. [面板初始化配置](#6-面板初始化配置)
7. [日常运维命令](#7-日常运维命令)
8. [升级 / 备份 / 恢复](#8-升级--备份--恢复)
9. [常见问题排查](#9-常见问题排查)

---

## 1. 环境准备

### 1.1 确认硬件与系统

- iStoreOS 设备建议 **≥ 2GB 内存**（Playwright Chromium 会占用约 300~500MB）。
- 系统版本：iStoreOS 22.03 或更高。
- 磁盘剩余空间 ≥ 5GB（构建镜像 + Chromium）。

### 1.2 安装 Docker

两种方式任选其一：

**方式 A：图形界面（推荐新手）**

1. 登录 iStoreOS 管理页（默认 `http://192.168.1.1`）。
2. 打开「iStore」应用商店 → 搜索 `Docker` → 安装 **Docker 管理器**（dockerman）。
3. 安装完成后，左侧菜单出现「Docker」→ 打开，确认状态为「运行中」。

**方式 B：SSH 命令行**

```bash
# SSH 登录 iStoreOS
ssh root@192.168.1.1

# 安装 Docker（iStoreOS 软件源）
opkg update
opkg install docker dockerd docker-compose

# 启动 Docker 服务
/etc/init.d/dockerd enable
/etc/init.d/dockerd start

# 验证
docker version
docker compose version
```

> 如果 `opkg` 找不到 docker-compose，可只装 `docker`，然后用 `docker run` 方式部署（见 4.2）。

### 1.3 开启 SSH（图形界面用户）

管理页 → 系统 → 管理权 → SSH 访问 → 勾选「允许 root 登录」→ 保存。后面用 SSH 上传和构建更方便。

---

## 2. 上传项目到 iStoreOS

### 方式 A：Git 克隆（设备能联网时最省事）

```bash
# 选择一个持久化目录，建议放在 /opt 或挂载的硬盘上
cd /opt
git clone <你的仓库地址> oracle
cd /opt/oracle
```

> 项目尚未推送到 Git 仓库时，用方式 B。

### 方式 B：本地上传（Windows → iStoreOS）

在本机 PowerShell / Git Bash 执行（把 IP 换成你的 iStoreOS 地址）：

```bash
# 用 scp 上传整个项目目录（Windows 自带 scp）
scp -r D:/VSCodeWorkspace/oracle root@192.168.1.1:/opt/

# 或者用 WinSCP 图形工具：
#   主机 192.168.1.1，用户 root，协议 SFTP
#   把 oracle 文件夹拖到 /opt/ 下
```

上传后 SSH 进入设备确认：

```bash
ssh root@192.168.1.1
cd /opt/oracle
ls -la
# 应能看到 Dockerfile、docker-compose.yml、backend、frontend 等
```

### 2.1 挂载点建议

iStoreOS 根分区通常较小。如果你有外接硬盘/U 盘，建议把数据目录挂到硬盘上：

```bash
# 假设硬盘挂载在 /mnt/sda1
mkdir -p /mnt/sda1/oracle-data

# 在 docker-compose.yml 里把 volumes 改为：
#   - /mnt/sda1/oracle-data:/app/data
```

---

## 3. 配置 .env

```bash
cd /opt/oracle
cp .env.example .env
vi .env
```

**必须修改** `PANEL_SECRET_KEY`，用一个随机长字符串（生成方法）：

```bash
# 生成随机密钥
openssl rand -hex 32
# 把输出填到 PANEL_SECRET_KEY= 后面
```

`.env` 关键项说明：

```ini
PANEL_SECRET_KEY=<粘贴随机密钥>      # 必改，且之后不要变，否则已存凭证无法解密
PANEL_PASSWORD=                       # 面板登录密码，强烈建议设置；留空则自动生成随机密码
GRAB_INTERVAL=60                      # 抢机间隔（秒）
BUDGET_CHECK_INTERVAL=600             # 预算检查间隔（秒）
MAIL_CHECK_INTERVAL=60                # 邮箱检查间隔（秒）
ARM_ALLOW_HIGH_SPEC=false             # 保持 false：只抢 1+6 / 2+12
DRY_RUN=false                         # 首次部署建议先 true 演练，确认链路后再改 false
```

> 首次部署强烈建议 `DRY_RUN=true` 跑几天，确认预算/邮件告警链路通畅后再切 false。

---

## 4. 构建并启动

### 4.1 docker compose（推荐）

```bash
cd /opt/oracle

# 构建镜像并后台启动（首次会下载基础镜像 + 编译前端 + 安装 Chromium，约 5~15 分钟）
docker compose up -d --build

# 查看构建/启动日志
docker compose logs -f
```

看到日志出现 `Uvicorn running on http://0.0.0.0:8899` 即启动成功。按 `Ctrl+C` 退出日志查看（容器继续运行）。

### 4.2 无 docker-compose 时用 docker run

```bash
cd /opt/oracle

# 先手动构建镜像
docker build -t cloudsentinel:latest .

# 再启动
docker run -d --name cloudsentinel \
  --restart unless-stopped \
  -p 8899:8899 \
  -v /opt/oracle/data:/app/data \
  -e PANEL_SECRET_KEY="$(openssl rand -hex 32)" \
  -e DRY_RUN=true \
  cloudsentinel:latest
```

> 注意：用 `docker run` 时 `-e PANEL_SECRET_KEY` 的密钥要自己保存好，写进一个固定文件，避免重建时密钥变化。

---

## 5. 访问与放行端口

### 5.1 访问面板

浏览器打开：

```
http://<iStoreOS地址>:8899
```

例如 `http://192.168.1.1:8899`。

首次访问会跳转到登录页，输入面板密码。密码获取方式：

- **已设置 `PANEL_PASSWORD`**：用 `.env` 里填的密码登录。
- **未设置**：首次启动自动生成随机密码，查看容器日志或文件：

```bash
# 查看自动生成的初始密码
docker compose logs grabber | grep '初始密码'
cat /opt/oracle/data/panel_password.txt
```

登录后到「设置 → 修改登录密码」可改成自己的密码。改密后所有设备立即失效需重新登录。

### 5.2 放行防火墙（如需从外网访问）

iStoreOS 默认只放行少量端口。若要从局域网外访问：

**图形界面**：管理页 → 网络 → 防火墙 → 通信规则 → 添加：

| 项目 | 值 |
|---|---|
| 名称 | allow-grabber |
| 协议 | TCP |
| 源区域 | WAN |
| 目标端口 | 8899 |
| 动作 | 接受 |

**SSH 命令行**（OpenWrt 防火墙规则）：

```bash
uci add firewall rule
uci set firewall.@rule[-1].name='allow-grabber'
uci set firewall.@rule[-1].src='wan'
uci set firewall.@rule[-1].dest_port='8899'
uci set firewall.@rule[-1].proto='tcp'
uci set firewall.@rule[-1].target='ACCEPT'
uci commit firewall
/etc/init.d/firewall restart
```

> ⚠️ 安全建议：面板现已启用登录鉴权（密码 + JWT），但仍**不建议直接暴露到公网**。如需外网访问，请配合 iStoreOS 的 WireGuard/OpenVPN 组网，或在路由器上做 IP 白名单，并务必设置一个强密码。

### 5.3 修改端口

如需换成其他端口（例如 9000），编辑 `docker-compose.yml`：

```yaml
ports:
  - "9000:8899"    # 宿主 9000 → 容器 8899
```

改宿主端口只需 `docker compose up -d`（无需重新 build）。容器内部端口固定 8899。

---

## 6. 面板初始化配置

按顺序在 Web 面板完成以下配置：

### 6.1 账号与密钥

进入「账号与密钥」→ 新建账号：

- **Oracle Cloud**（抢机必填）：
  - User OCID、Tenancy OCID、API Key Fingerprint、Region（如 `ap-tokyo-1`）
  - Private Key：OCI 控制台生成的 PEM 私钥，整段粘贴
  - Compartment OCID：可选，留空则用 Tenancy
  - 保护实例 OCID：熔断时不停这些实例（防止停掉面板自身所在的机器）

> OCI 密钥生成：OCI 控制台 → 用户 → API Keys → Add API Key → 下载私钥和指纹。

### 6.2 通知中心

进入「通知中心」：

1. 配置 SMTP（QQ 邮箱 `smtp.qq.com:465`，163 邮箱 `smtp.163.com:465`）。
2. 填入发件邮箱和**授权码**（不是登录密码）。
3. 填收件邮箱（多个用逗号分隔）。
4. 点「发送测试邮件」确认收到。
5. 配置 IMAP 监控（QQ `imap.qq.com:993`，163 `imap.163.com:993`），填同一授权码。

### 6.3 预算与熔断

1. 「设置」页确认熔断关键词（默认已含 budget exceeded / 预算已超 等）。
2. 「预算与熔断」页设置预算阈值（建议 $0.01~0.70）。
3. 首次部署保持 `DRY_RUN` 开启，观察几天告警链路。
4. 确认无误后关闭 DRY_RUN。

### 6.4 抢机任务

进入「抢机任务」→ 新建：

- 选择平台（Oracle）和规格：
  - 默认可用 `AMD E2.1.Micro`、`ARM 1+6`、`ARM 2+12`
  - `ARM 3+18 / 4+24` 需勾选 `allow_high_spec`（可能计费，谨慎）
- 关联账号、设置间隔（建议 45~60 秒）。
- 启动后可在「概览仪表盘」看到实时状态。

### 6.5 兜底建议

平台内熔断依赖 OCI 账单 API（有延迟）。**强烈建议同时在 OCI 控制台配置原生预算告警**（$0.01），作为第一道防线；平台熔断作为第二道。

---

## 7. 日常运维命令

```bash
cd /opt/oracle

# 查看容器状态
docker compose ps

# 查看实时日志
docker compose logs -f grabber

# 重启 / 停止 / 启动
docker compose restart
docker compose stop
docker compose start

# 进入容器内部排查
docker exec -it cloudsentinel sh

# 查看资源占用
docker stats cloudsentinel

# 健康检查
curl http://127.0.0.1:8899/api/health
```

图形界面用户：Docker 管理器 → 容器 → 找到 `cloudsentinel` → 可查看日志、状态、重启。

---

## 8. 升级 / 备份 / 恢复

### 8.1 升级

```bash
cd /opt/oracle

# 拉取最新代码（git 方式）
git pull

# 重新构建并启动（数据卷保持不变，不会丢配置）
docker compose up -d --build

# 如果是上传方式，覆盖 backend/ 和 frontend/ 源码后同样执行上面命令
```

### 8.2 备份

所有数据都在 `./data` 目录（数据库 + 配置），框架代码可随时重建。

```bash
# 打包备份
cd /opt/oracle
tar czf cloudsentinel-backup-$(date +%Y%m%d).tar.gz data/ .env

# 传到本机留存
scp root@192.168.1.1:/opt/oracle/cloudsentinel-backup-*.tar.gz ./
```

### 8.3 恢复

```bash
cd /opt/oracle
# 停容器 → 解压备份 → 重启
docker compose down
tar xzf cloudsentinel-backup-XXXXXXXX.tar.gz
docker compose up -d
```

> ⚠️ 恢复时 `.env` 里的 `PANEL_SECRET_KEY` 必须与备份时一致，否则加密凭证无法解密。

---

## 9. 常见问题排查

### Q1：构建卡在 `playwright install chromium`

网络下载 Chromium 慢。可先在国内机器构建好镜像再 `docker save` / `docker load` 到 iStoreOS：

```bash
# 本机构建
docker build -t cloudsentinel:latest .
docker save cloudsentinel:latest -o cloudsentinel.tar
scp cloudsentinel.tar root@192.168.1.1:/opt/

# iStoreOS 上加载
docker load -i /opt/cloudsentinel.tar
```

### Q2：容器起不来

```bash
# 看日志定位
docker compose logs grabber

# 常见原因：
# - .env 缺失 PANEL_SECRET_KEY → 补上
# - 端口 8899 被占用 → 改 compose 宿主端口
# - 内存不足 → 增加 swap 或换更大设备
```

### Q3：邮箱监控不触发

- 确认 QQ/163 邮箱已开启 IMAP 并使用的是**授权码**而非登录密码。
- 「事件日志」页查看 mailwatch 相关事件，会写明失败原因。
- 检查关键词是否匹配告警邮件标题/正文。

### Q4：熔断误触发

- 开启 DRY_RUN 观察，确认是关键词过宽还是真实超支。
- 「设置」页收紧熔断关键词。
- 熔断后需在「预算与熔断」页人工解除，任务保持暂停，需逐个重新启用。

### Q5：页面打不开

```bash
# 确认容器在跑
docker compose ps

# 确认端口监听
netstat -tlnp | grep 8899

# 确认防火墙（同 5.2）
```

### Q6：OCI 抢机报 "Out of host capacity"

正常现象，免费 ARM 经常缺货。脚本会自动重试并轮换可用域。可在任务配置的 `availability_domains` 里填多个可用域提高成功率。

---

## 附：ARM 架构 iStoreOS 注意

iStoreOS 有 x86 和 ARM 版本。Dockerfile 使用多架构基础镜像，Playwright 会下载匹配架构的 Chromium。ARM 设备上若 Chromium 启动失败，可：

1. 只用 HTTP 模式监控（不装 Playwright），把 WHMCS 任务的 `mode` 设为 `http`。
2. 或在 Dockerfile 里注释掉 `playwright install chromium` 重新构建。

Oracle 抢机本身不依赖 Playwright，纯 OCI SDK 调用，ARM 设备可正常使用。
