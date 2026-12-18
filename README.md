# 云猎哨兵 CloudSentinel

一个运行在 iStoreOS Docker 上的自托管抢机管理平台。单容器、单进程，Web 页面操作简单、结果可视化。

「云猎」——猎取云端免费/特价机器；「哨兵」——预算与邮箱双触发熔断，超支立即停机兜底。攻守兼备。

支持 Oracle Cloud（AMD / ARM 免费机）、DMIT 特价机、WAP/HiNet、以及任意 WHMCS 商家补货监控，内置**预算 API + 邮箱双触发全局熔断**：一旦检测到预算超支，立即停止所有机器并暂停全部抢机任务。

[![Build and Push Docker Image](https://github.com/3055909481/cloudsentinel/actions/workflows/docker.yml/badge.svg)](https://github.com/3055909481/cloudsentinel/actions/workflows/docker.yml)

**预构建镜像**（GitHub Actions 自动构建推送，支持 amd64 / arm64）：

```bash
docker pull ghcr.io/3055909481/cloudsentinel:latest
# 或固定版本
docker pull ghcr.io/3055909481/cloudsentinel:1.2.2
```

**发版流程**（只在推 tag 时触发一次镜像构建，推 main 不构建）：

```bash
git add -A && git commit -m "说明"
git push origin main                 # 只更新代码，不触发构建
git tag -a v1.2.3 -m "v1.2.3"
git push origin v1.2.3               # 触发唯一一次构建，打 1.2.3 + latest 标签
```

## 功能

- **抢机任务**：Oracle AMD E2.1.Micro、ARM A1.Flex（1+6 / 2+12 默认；3+18 / 4+24 需手动开启）、DMIT 隐藏套餐、WAP 台湾 IPv6、通用 WHMCS 补货
- **多规格批量探测**：一个 Oracle 任务可填多个候选规格（如 `A1:4:24,A1:2:12,A1:1:6,VM.Standard.E2.1.Micro`），**一次容量报告 API 调用探测全部组合**，按优先级选第一个有货的创建，不重复探测、不逐个 launch
- **多账号**：凭证 Fernet 加密存储，支持 OCI API Key、邮箱授权码、Cookie
- **全局熔断**：OCI Usage/Budgets API 定时查账 + QQ/163 邮箱 IMAP 关键词扫描，双路任一命中即停所有实例、暂停所有任务、邮件告警；人工确认才能恢复；支持 DRY_RUN 演练
- **可视化**：仪表盘实时展示任务状态、抢到统计、本月费用、预算进度、事件流（SSE 实时推送）
- **限流与退避**：Oracle 任务默认 300 秒间隔（下限 120 秒）+ 随机抖动；先用容量报告 API 探测再创建，减少无效调用；命中 429 自动指数退避冷却（15 分钟起，翻倍至 4 小时封顶）；认证错误自动停任务，配额超限只跳过当前规格
- **扩展**：所有抢机器实现统一 `Provider` 接口，新增商家只加一个文件，前端表单自动生成

## 部署（iStoreOS / 任意 Docker 主机）

> iStoreOS 完整部署步骤（SSH + 图形界面、防火墙放行、初始化、备份恢复、排错）见 **[DEPLOY.md](DEPLOY.md)**。端口：**8899**。

```bash
# 1. 进入项目目录
cd /path/to/oracle

# 2. 生成配置
cp .env.example .env
# 编辑 .env，把 PANEL_SECRET_KEY 改成随机长字符串

# 3. 构建并启动
docker compose up -d --build

# 4. 访问
# http://<iStoreOS地址>:8899
```

首次启动会构建前端 + 安装 Playwright Chromium，约需几分钟。全部数据持久化在 `./data` 目录。

**登录密码**：面板已启用登录鉴权。密码优先级：设置页修改的密码 > 环境变量 `PANEL_PASSWORD` > 首次启动自动生成（打印在容器日志并写入 `data/panel_password.txt`）。登录后在「设置」页可修改密码，改密后所有设备立即失效需重新登录。

iStoreOS 上建议给容器至少 1GB 内存；若 ARM 小主机资源紧张，可去掉 Playwright 相关能力（仅用 HTTP 模式监控 WHMCS 站点）。

## 快速上手

0. **登录**：浏览器打开 `http://<地址>:8899`，输入面板密码（见上方说明）。
1. **账号与密钥**：添加 Oracle 账号（User/Tenancy OCID、指纹、Region、Private Key）。
2. **通知中心**：配置 SMTP（QQ/163 授权码）和收件邮箱，点「发送测试邮件」验证。
3. **预算与熔断**：设置预算阈值（建议 $0.01~0.70）；配置 IMAP 邮箱监控与熔断关键词。
4. **抢机任务**：新建任务，选择平台、规格、账号、间隔，启动。
5. **概览仪表盘**：观察抢机进度、事件流与预算状态。

> Oracle 重要提示：2026 年 6 月起 Always Free ARM 额度从 4C24G 减半为 2C12G；PAYG 账户上运行 3+18 / 4+24 是否计费存在争议。本系统默认只抢 1+6 / 2+12，高规格需你在任务中手动开启，并依赖熔断兜底。

## 目录结构

```
oracle/
├── Dockerfile              # 多阶段构建：前端编译 + Python 运行
├── docker-compose.yml      # 单容器部署
├── .env.example            # 环境变量模板
├── backend/
│   ├── requirements.txt
│   └── app/
│       ├── main.py         # FastAPI 入口 + 静态托管
│       ├── config.py       # 配置
│       ├── database.py     # SQLite 会话
│       ├── models.py       # ORM 模型
│       ├── security.py     # 凭证加密
│       ├── engine.py       # 调度引擎
│       ├── breaker.py      # 熔断中心
│       ├── mailwatch.py    # 邮箱监控
│       ├── notifier.py     # 邮件通知
│       ├── events.py       # 事件总线/SSE
│       ├── providers/      # 抢机插件（oracle/dmit/wap/whmcs）
│       ├── api/            # REST 路由
│       └── static/         # 前端构建产物
└── frontend/               # Vue3 + Vite 源码
```

## 扩展新商家

1. 在 `backend/app/providers/` 新建文件，继承 `BaseProvider`，实现：
   - `spec_options()` — 规格选项
   - `attempt(task, account, credentials)` — 一次抢机尝试，返回 `AttemptResult`
   - `stop_all(account, credentials)` — 熔断停机
   - `config_fields()` — 前端表单字段（可选）
2. 在 `backend/app/providers/registry.py` 的 `_REGISTRY` 注册。
3. 刷新页面即可看到新 Provider，配置表单自动生成。

## 本地开发

```bash
# 后端
cd backend
pip install -r requirements.txt
uvicorn app.main:app --reload --port 8899

# 前端（另开终端）
cd frontend
npm install
npm run dev
```

API 文档：启动后访问 `http://localhost:8899/docs`。
