# SWE Agent Server

SWE Agent Server 是一个多用户编程任务平台，复用了命令行助手 [SWE Agent](https://github.com/tf-ava/swe-agent) 的核心代码。你可以在浏览器中添加公开的 GitHub 仓库，让 Agent 阅读代码、修改文件、运行测试，最后下载代码补丁。

## 主要功能

- **项目与会话。** 每个用户管理自己的项目。同一个仓库可以创建多个会话，各自保留对话历史和代码修改，互不影响。
- **后台执行。** 不同会话的任务可以并发运行。关闭网页后任务继续执行，重新打开会话就能查看进度和结果。
- **实时进度与审批。** 任务运行时可以补充要求或取消任务。默认情况下，写入文件、删除文件和执行 Shell 命令需要你批准。
- **用量管理。** 服务端可以限制每位用户发消息的频率、每天能创建的任务数，以及同时排队、运行或等待审批的任务总数。页面显示今日剩余额度和每轮任务的 Token 用量。

## 快速开始

需要 Python 3.12 或更高版本、uv、Docker（含 Docker Compose），以及支持 OpenAI Responses API 和工具调用的模型服务。以下命令在项目根目录执行，示例使用 PowerShell。

### 1. 安装依赖并配置服务

```powershell
uv sync
```

首次配置时，复制配置模板并生成两个随机值。已有 `.env` 时跳过这一步。

```powershell
Copy-Item .env.example .env
uv run python -c "import secrets; print(secrets.token_hex(32), secrets.token_hex(32), sep='\n')"
```

将两行随机值分别填入 `.env` 的 `POSTGRES_PASSWORD` 和 `JWT_SECRET`。

在 `.env` 中设置主模型 `SESSION_DEFAULTS__MODEL` 和摘要模型 `SESSION_DEFAULTS__COMPRESS_MODEL`，两者可以相同。修改会话默认配置后，重启 API 服务。新配置只对新建的会话生效。其他选项见[配置示例](.env.example)。

### 2. 启动数据库和 API 服务

启动 Docker 后，在第一个终端执行以下命令。Compose 启动 PostgreSQL 和 Redis，`docker build` 构建 Agent 执行工具所需的镜像。

```powershell
docker compose up -d
docker build -f docker/Dockerfile -t swe-agent-server-tools:dev .
uv run uvicorn swe_agent_server.main:app
```

API 启动时自动建表，同时提供 Web 页面。

### 3. 启动 Worker

在第二个终端执行以下命令，按提示输入模型密钥。使用兼容服务时，取消第二行的注释并替换 API 地址。请勿将模型密钥写入共享的 `.env`。

```powershell
$env:OPENAI_API_KEY = [System.Net.NetworkCredential]::new('', (Read-Host 'API Key' -AsSecureString)).Password
# $env:OPENAI_BASE_URL = "https://example.com/v1"
uv run python -m swe_agent_server.worker
```

### 4. 提交任务并下载补丁

打开 [http://127.0.0.1:8000](http://127.0.0.1:8000)，注册并登录。点击「添加项目」，填写公开仓库地址，例如 `https://github.com/octocat/Hello-World`。新建会话，试着发送下面的消息。

> 请读取 README，保留原有内容，在末尾追加一行 Hello from SWE Agent Server。

核对 Agent 准备写入的内容后，点击「批准」。任务结束后，可以展开「执行记录」查看工具调用，或点击「代码修改」查看并下载补丁。

补丁包含该会话自首次克隆以来的全部改动。将 `changes.patch` 放到对应的本地仓库根目录，检查通过后再应用。

```bash
git apply --check changes.patch
git apply changes.patch
```

## 一次任务怎么运行

```mermaid
flowchart LR
    Web[浏览器] -->|发送消息、审批、取消| API[FastAPI]
    API -->|任务 ID| Queue[Redis Streams]
    Queue --> Worker
    Worker -->|请求模型| Model[模型服务]
    Worker -->|执行工具| Docker[Docker 容器]
    Worker -->|执行进度| Events[Redis Pub/Sub]
    Events --> API
    API -->|SSE| Web
    API <--> DB[(PostgreSQL)]
    Worker <--> DB
```

1. FastAPI 验证用户身份和会话归属。会话空闲时，检查额度、保存任务并将任务 ID 写入队列。已有任务时，消息直接追加到该任务。
2. Worker 领取任务，启动容器并挂载会话的 Docker 数据卷。首次执行时克隆仓库，后续任务沿用已有的工作目录。
3. Agent 请求模型并按需调用工具。遇到需要审批的操作时，Worker 保存进度并删除容器。用户批准或拒绝后，原任务重新入队，从审批处继续。
4. 任务结束时，Worker 生成累计补丁，清理容器，将结果保存到 PostgreSQL。会话的数据卷保留到用户删除会话或项目为止。

当前版本适合在受控环境中单机部署。模型调用由服务端付费，工具容器可以联网。
