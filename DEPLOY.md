# 云猎哨兵 CloudSentinel · iStoreOS 详细部署指南

本指南面向 iStoreOS（基于 OpenWrt 的软路由系统），从零到可用全程命令。端口：**8899**。

---

## 快速开始（用现成镜像，推荐）

镜像已构建好并公开在 GHCR，**无需上传源码、无需本地构建**。在 iStoreOS SSH 上执行 5 步即可：

```bash
# 1. 创建目录
# 有外接硬盘/U盘（推荐）：挂到 /mnt 后再建目录，刷机/恢复出厂都不丢，空间也大
mkdir -p /mnt/sda1/cloudsentinel && cd /mnt/sda1/cloudsentinel
# 没有外接硬盘：退回根分区（重启保留，但恢复出厂会清空）
# mkdir -p /opt/cloudsentinel && cd /opt/cloudsentinel

# 2. 生成加密密钥（输出记下来，备份 .env 时要一起保存，之后不能变）
openssl rand -hex 32

# 3. 写 .env（把上一步的输出替换 <粘贴密钥>）
# PANEL_PASSWORD 可留空，首次启动自动生成随机密码（见日志 / data/panel_password.txt）
cat > .env <<'EOF'
PANEL_SECRET_KEY=<粘贴密钥>
PANEL_PASSWORD=你的强密码
DRY_RUN=true
BUDGET_CHECK_INTERVAL=600
MAIL_CHECK_INTERVAL=180
ARM_ALLOW_HIGH_SPEC=false
EOF

# 4. 写 docker-compose.yml（固定版本 1.1.0，需 latest 可自行替换标签）
cat > docker-compose.yml <<'EOF'
services:
  cloudsentinel:
    image: ghcr.io/3055909481/cloudsentinel:1.1.0
    container_name: cloudsentinel
    restart: unless-stopped
    ports:
      - "8899:8899"
    volumes:
      - ./data:/app/data
    environment:
      PANEL_SECRET_KEY: "${PANEL_SECRET_KEY}"
      PANEL_PASSWORD: "${PANEL_PASSWORD:-}"
      DRY_RUN: "${DRY_RUN:-true}"
      BUDGET_CHECK_INTERVAL: "${BUDGET_CHECK_INTERVAL:-600}"
      MAIL_CHECK_INTERVAL: "${MAIL_CHECK_INTERVAL:-180}"
      ARM_ALLOW_HIGH_SPEC: "${ARM_ALLOW_HIGH_SPEC:-false}"
EOF

# 5. 启动（仓库公开，无需 docker login）
docker compose up -d
docker compose ps
```

浏览器打开 `http://<iStoreOS地址>:8899`，用 `.env` 里的 `PANEL_PASSWORD` 登录。首次务必保持 `DRY_RUN=true` 演练，确认邮件/熔断链路后再改 false。

### 关于时区与事件时间

镜像默认设 `TZ=Asia/Shanghai`，事件流、任务时间均显示北京时间。若你自驾的 compose 覆盖了环境变量，确认 `TZ` 没有被清掉（用户自己写的 compose 要加一行 `TZ: "Asia/Shanghai"`，否则回到 UTC，事件时间会差 8 小时）。

> 升级到带时区修复的版本后，**新产生的事件**显示正确；升级前已入库的历史事件仍是旧时区时间，属正常现象，不影响功能。

### 关于「执行」按钮

面板任务列表的「执行」按钮会**强制运行一次**，即使任务处于暂停状态（方便手动验证 OCI 凭证/容量是否通）。但熔断中或限流冷却期内的任务仍不会执行——这是安全设计，需先解除熔断或冷却。

### 关于目录选择：/opt 还是 /mnt

- **`/opt`**：iStoreOS 根分区（overlayfs），重启保留，但**恢复出厂/刷机会清空**，空间受根分区限制。
- **`/mnt`**：外接硬盘/U 盘挂载点，空间大、刷机不丢。有外接硬盘就放这里，数据卷 `./data` 会跟着落在硬盘上。
- 程序文件（compose / .env）只有几 KB，放哪都行；**真正要紧的是 data 目录**（数据库 + 加密凭证 + 随机密码），长期运行建议放 `/mnt`。

### 关于"为什么要手动写 .env，不能全在 Web 配"

要分清两类配置：

| 类型 | 配置内容 | 在哪配 | 原因 |
|---|---|---|---|
| **部署引导配置** | `PANEL_SECRET_KEY`、`PANEL_PASSWORD`、`DRY_RUN`、端口、数据卷路径 | 容器启动前，手动写 `.env` / compose | **Web 还没起来**，无法在页面上配；且这些是容器启动的入参 |
| **业务配置** | Oracle 账号密钥、邮箱 SMTP/IMAP、预算阈值、熔断关键词、抢机任务、通知渠道 | **全部在 Web 面板配** | 存在数据库里，页面操作即可，无需碰文件 |

也就是说，只有 **3 个变量**需要手动写一次（其中 `PANEL_SECRET_KEY` 定了之后永不再动），其余全部在 Web 上完成。这是 Docker 应用的通用模式——引导配置在启动前，业务配置在 UI 里。

详细初始化与排错见下方正文。**下方第 2、4 节的"上传源码 + 本地构建"仅在你打算改代码时使用，用现成镜像可跳过。**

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
GRAB_INTERVAL=60                      # 全局兜底间隔（秒）；Oracle 任务默认 300 秒，以任务配置为准
BUDGET_CHECK_INTERVAL=600             # 预算检查间隔（秒）
MAIL_CHECK_INTERVAL=180                # 邮箱检查间隔（秒）
ARM_ALLOW_HIGH_SPEC=false             # 保持 false：只抢 1+6 / 2+12
DRY_RUN=true                          # 首次部署先 true 演练，确认链路后再改 false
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

**先明确一件事**：OCI 的访问权限**不在本面板里配**，也不在代码里配——在 **Oracle Cloud 控制台的 IAM** 里配。面板只填凭证（身份），能调用哪些 API 由 OCI 侧的 Policy（权限）决定。分两步：

#### 第一步：生成 API Key（凭证）

1. 登录 OCI 控制台 → 右上角头像 → **User settings** → **Tokens and keys** → **API Keys** → **Add API Key**
2. 选 **Generate API key pair** → **Download private key**（`.pem`，只此一次可下载，务必存好）
3. 点 **Add**，弹出 **Configuration file preview**，里面有 `user` / `fingerprint` / `tenancy` / `region` 四项，复制留存
4. 若是管理员给别的账号加：控制台 → **Identity & Security → Domains → Users** → 选中用户 → **Resources → API keys**
5. 注意 Identity Domain 用户的 **User capabilities** 必须勾选 **API keys**，否则密钥不可用

#### 第二步：授予 IAM Policy（权限）

控制台 → **Identity & Security → Policies** → **Create Policy**，放在根 compartment（tenancy），把 `<组名>` 换成该用户所属 IAM 组、`<compartment名>` 换成实例所在的 compartment（若实例建在根目录，把 `in compartment <compartment名>` 改成 `in tenancy`）：

```
Allow group <组名> to manage instance-family in compartment <compartment名>
Allow group <组名> to use volume-family in compartment <compartment名>
Allow group <组名> to use virtual-network-family in compartment <compartment名>
Allow group <组名> to read app-catalog-listing in tenancy
Allow group <组名> to manage compute-capacity-reports in tenancy
Allow group <组名> to read usage-budgets in tenancy
Allow group <组名> to read usage-report in tenancy
```

逐条对应本项目用到的 API：

| 语句 | 用途 |
|---|---|
| `manage instance-family` | launch / 查询 / STOP 实例（熔断停机） |
| `use volume-family` | 创建并挂载引导卷 |
| `use virtual-network-family` | 列出并使用已有 VCN / 子网 |
| `read app-catalog-listing` | 读取平台镜像 |
| **`manage compute-capacity-reports`** | **容量探测（最容易漏！缺它则探测失败、退化为直接 launch）** |
| `read usage-budgets` | 读预算金额（熔断查账） |
| `read usage-report` | 用 Usage API 查本月费用（USD） |

> 权限动词从小到大：`inspect` < `read` < `use` < `manage`。创建实例必须是 `manage instance-family`，`use` 只能操作已有实例。预算和用量两条**必须写 `in tenancy`**——官方规定所有预算都在根 compartment，授予根以外无意义。

#### 第三步：面板里填凭证

进入「账号与密钥」→ 新建账号：

- **Oracle Cloud**（抢机必填）：
  - User OCID、Tenancy OCID、API Key Fingerprint、Region（如 `ap-tokyo-1`）— 来自第一步的配置预览
  - Private Key：第一步下载的 `.pem` 私钥，整段粘贴
  - Compartment OCID：可选，留空则用 Tenancy（需与 Policy 里的 compartment 对应）
  - Home Region（可选）：查询费用/流量用。OCI 的 Cost & Usage API 数据只在租户 Home Region 提供，留空会自动识别；若预算核对报 `404 NotAuthorizedOrNotFound / target_service=usageapi`，手动填上 Home Region（如 `us-ashburn-1`）即可。可在控制台 Profile → Tenancy details 查看。
  - 保护实例 OCID：熔断时不停这些实例（防止停掉面板自身所在的机器）

### 6.2 通知中心

进入「通知中心」：

1. 配置 SMTP（QQ 邮箱 `smtp.qq.com:465`，163 邮箱 `smtp.163.com:465`）。
2. 填入发件邮箱和**授权码**（不是登录密码）。
3. 填收件邮箱（多个用逗号分隔）。
4. 点「发送测试邮件」确认收到。
5. 配置 IMAP 监控（QQ `imap.qq.com:993`，163 `imap.163.com:993`），填同一授权码。163/126 邮箱会自动发送 IMAP ID 自报家门，无需额外配置。
6. **发件人域名白名单**：默认 `oracle.com, oraclecloud.com`，只认 Oracle 官方告警邮件，防伪造。
7. **暗号 TRIGGER_TOKEN（推荐）**：填一个 ≥6 位随机串（如 `guard-x7k9p2`），并在 OCI 控制台把预算名称改成含这个暗号（如 `guard-x7k9p2`）。告警邮件会带上预算名，只有含暗号的邮件才触发——别人伪造邮件也触发不了。留空则不校验。

> **邮箱熔断命中条件（三重校验，全部满足）**：① 发件人域名在白名单 ② 主题或正文含熔断关键词 ③ 若填了暗号则正文含暗号。任一不满足都忽略。

### 6.2.1 熔断关键词在哪配

**熔断关键词有两个入口，改的是同一份配置**（在「预算与熔断」页或「设置」页改都行，自动同步）：

- 「预算与熔断」→ 熔断参数 → **邮箱熔断关键词**（推荐，就在熔断面板里）
- 「设置」页 → 熔断关键词

默认关键词：`budget exceeded` / `budget alert` / `over budget` / `预算已超` / `超出预算` / `费用警告` 等，逗号分隔可自行增删。**如果这里为空，邮箱监控不会触发**——改动后记得点保存。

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
  - 也可在 `candidates` 里填多个候选规格（如 `A1:4:24,A1:2:12,A1:1:6,VM.Standard.E2.1.Micro`），**一次容量探测覆盖全部规格**，按优先级抢第一个有货的
- 关联账号、设置间隔（**默认 300 秒**，下限 120 秒；低于 120 秒易触发 OCI 风控）。命中限流会自动冷却 15 分钟起并指数退避。
- **区域 (region) 可留空**：留空时自动使用账号凭证里填的 region（账户主区域）；要抢其他区域才在此单独指定。
- **免费额度保护**：创建前自动统计现有实例资源——AMD 已有 2 台不再抢；ARM 现有 + 目标叠加超过免费上限（普通档 2/12、高规格档 4/24）会跳过，防止旧机未终止干净时叠加规格产生费用。已终止（TERMINATED）的实例不计入。
- 启动后可在「概览仪表盘」看到实时状态；限流冷却时任务列表会显示倒计时，可手动「解除冷却」。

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

用 GHCR 现成镜像部署（推荐）时，compose 用 `:latest`，拉新镜像后**旧版本会变成 `<none>` 悬空镜像留在磁盘上，不会自动删除**。每个镜像含 Chromium，约 600MB~1GB，多次升级会累积占满磁盘。所以升级命令末尾带一步清理：

```bash
cd /mnt/sda4/Configs/cloudsentinel

# 1. 拉最新镜像 + 重启（数据卷 ./data 不变，配置不丢）
docker compose pull && docker compose up -d

# 2. 清理被新版本替换下来的悬空旧镜像（只删 <none>，不动正在用的 latest）
docker image prune -f

# 3. 早期用固定版本 tag 部署时留下的旧版本（如 1.1.0 / 1.2.0）不会被 prune 删除，
#    需显式删除；先确认没有容器在用它们，再删：
docker ps -a --format '{{.Names}} {{.Image}}'
docker rmi ghcr.io/3055909481/cloudsentinel:1.1.0 ghcr.io/3055909481/cloudsentinel:1.2.0
```

如果你的 compose 是本地构建方式（`build: .`），第 1 步改成 `docker compose up -d --build`，第 2 步再加一条 `docker builder prune -f` 清理构建缓存。

> 重要：`docker image prune -f` 只删**无标签的悬空镜像（`<none>`）**，带 tag 的旧版本（如 `:1.2.4`）即使没被容器使用也会一直留着，必须手动 `docker rmi` 删。升级残留的磁盘占用往往是这两部分之和。

> `docker image prune -f` 只删除**没有被任何容器引用的悬空镜像**，不会影响当前运行的容器和 `latest` 镜像，也不会碰 `./data` 里的配置/数据库，可放心执行。若想更彻底清理所有未使用镜像/网络，用 `docker system prune -f`（同样不删正在使用的镜像和具名卷）。

**查看当前镜像占用**（确认是不是旧镜像堆积）：

```bash
docker images --format '{{.Repository}}:{{.Tag}} {{.Size}}' | sort
docker system df          # 总占用：镜像 / 容器 / 数据卷 / 构建缓存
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

### Q3.5：邮箱监控报 `LOGIN Login error or password error`（但授权码是对的）

诊断：授权码、账号、SSL 都正确时，这个错通常是 **163/QQ 的 IMAP 登录限流**——检查太频繁（旧版 60 秒一次）或连接未正常关闭，服务端会临时拒绝登录，表现为通用的 LOGIN 错误。现象是**成功与失败交替出现**。

处理：
1. 升级到 v1.2.3+（修复了异常路径不关闭连接的问题，并把默认间隔从 60 秒调到 180 秒）
2. 若仍偶发，把 `.env` 的 `MAIL_CHECK_INTERVAL` 调到 300 秒：`docker compose up -d` 重启生效
3. 不要用多个客户端同时登录同一邮箱跑监控（会互相挤掉连接）

> 这个错是监控通道的临时故障，**不影响熔断主链路**（OCI 预算 API 每 10 分钟查账照常工作），也不影响抢机任务。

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
