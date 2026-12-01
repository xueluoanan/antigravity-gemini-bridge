# Antigravity ↔ Gemini Cloud Bridge (`antigravity-gemini-bridge` v2)

> **100% 合规走官方 Google Drive / Docs / Gmail API** 的异步协同桥梁——无需任何反代、抓包或模拟点击，让 **云端 Gemini 网页版（Ultra / Pro）担任总大脑与主执行者**，本地 **Antigravity** 在开机建联后即可降级为低成本快模型（如 `Hydrogen`），专注“文件搬运 + 本地编译跑测 + 真机验收”。

## 为什么做这个项目？

很多个人开发者已经订阅了 **Google AI Pro / Ultra**，网页端 Gemini（尤其是 Ultra）每周可用额度极高，但存在两个天然瓶颈：
1. **官方服务条款严禁反代 / 第三方 OAuth 套壳**：将官方授权 Token 抽取给第三方代理使用会触发风控甚至限制服务。
2. **云端网页版触达不到本地环境**：无法直接读写本地仓库、跑单元测试、启动本地服务或调试本地端口。

**`antigravity-gemini-bridge` 提供了一条完全合规的曲线路径：**
利用 Gemini 原生连接的 **Google Workspace 扩展（Drive / Docs / Gmail）** 作为异步消息总线与产物仓库，通过确定性 MCP Server 打通「本地 IDE Agent ↔ 云端 Gemini」的自动化闭环。

```mermaid
flowchart LR
    subgraph Local["本地环境 (Antigravity)"]
        A1["Phase 0: 高智力模型<br/>打包项目全貌 & 目录树"]
        A2["Phase 1+: 低成本快模型 (Hydrogen)<br/>定时巡检 / 执行 LOCAL_PLAYBOOK / 跑测"]
    end

    subgraph Google["官方 Google Workspace API (零反代)"]
        G1["Google Drive<br/>1:1 隔离目录 (inbox / outbox)"]
        G2["Google Docs<br/>Append-Only 协作日志"]
        G3["Gmail<br/>[AG-PAIR:...] 增量通知"]
    end

    subgraph Cloud["云端 Gemini (Ultra / Pro 网页版)"]
        C1["总大脑 & 主执行者<br/>架构设计 / 代码生成 / 文档审查"]
    end

    A1 -->|"bridge_create_session"| G1
    A2 <-->|"bridge_check_updates / send_update"| G2
    A2 <-->|"轻量增量邮件"| G3
    G1 <-->|"Workspace 扩展"| C1
    G2 <-->|"Workspace 扩展"| C1
    G3 <-->|"邮件触发自动唤醒"| C1
```

---

## 核心特性（v2 架构）

1. **严格 1:1 会话隔离（绝不串线）**
   - 1 个本地 Antigravity 对话 ↔ 1 个云端 Gemini 对话。
   - Python 代码按微秒时间戳确定性生成唯一 `PAIR_ID`（如 `PAIR-20261201-101830-3K8P`，绝不靠模型编造）。
   - 每对会话独享 Google Drive 目录 `Antigravity-Gemini-Bridge/sessions/<PAIR_ID>/`、只增不减协作日志 `协作日志-<PAIR_ID>`，以及唯一邮件标签 `[AG-PAIR:<PAIR_ID>]`。
2. **主从倒置，大幅节省本地订阅额度**
   - **Phase 0（高智力建联）**：本地高智力模型通读仓库结构，一键打包 `00_bootstrap_pack/`（脱敏目录树 + 核心上下文 + 开机交接提示词）。
   - **Phase 1+（低成本巡检执行）**：将本地 Antigravity 切换为低成本快模型（如 `Hydrogen`），开启定时巡检。云端 Gemini 承担重思考与代码编写，本地只按零歧义 `LOCAL_PLAYBOOK.md` 执行构建、测试、截图并回传原始日志。
3. **默认全自动推进 + 严格增量轻量邮件**
   - 云端 Gemini 对常规设计/实现直接拍板推进，**仅重大决策（不可逆破坏、额外费用、方向大改）** 才通过 `NEED_USER_DECISION` 转呈用户。
   - 前文默认已知，每轮只传新增变化；正文超过 `1800` 字自动转存 Google Drive 文件，避免邮件超长。
4. **代码级安全硬拦截 + 冲突终裁**
   - 内置敏感文件硬拦截：自动拒绝 `.env`、`.env.*`、`.dev.vars`、`credentials.json`、`token.json`、`*.key`、`*.pem` 等一切密钥/凭据上传（同时放行 `.env.example` 等模板文件）。
   - 同一子任务分歧达 3 轮上限时，调用 `bridge_finalize_gemini_wins`（`RESOLVED_GEMINI_WINS`），以云端 Gemini 最终方案为准落地，防止死循环。

---

## 目录结构

```text
antigravity-gemini-bridge/
├── bridge_core.py                    # 核心协议、1:1 会话管理、防泄密拦截与 Google API 客户端
├── mcp_server.py                     # 零额外 MCP SDK 依赖的标准 JSON-RPC 2.0 stdio MCP Server
├── SKILL.md                          # 给本地 Antigravity 读取的双阶段执行手册
├── requirements.txt                  # Google API 官方 Python SDK 依赖
├── antigravity_mcp_config.example.json
├── prompts/
│   ├── antigravity_bootstrap_prompt.md  # 本地开机建联提示词模板
│   └── gemini_worker_prompt.md          # 云端 Gemini 侧协议规范存档
└── tests/
    └── test_bridge.py                # 全流程单元测试（隔离/防泄密/转存/容错解析/3轮终裁）
```

---

## 快速上手

### 1. 安装依赖

要求 Python 3.9+：

```bash
pip install -r requirements.txt
```

### 2. 开启 Gemini 侧 Google Workspace 扩展

在 Gemini 网页版 **设置 → 扩展 / 应用（Extensions / Apps）** 中，启用并授权 **Google Workspace（Google Drive / Gmail / Docs）**。

### 3. 准备 Google Cloud OAuth 桌面凭据（一次性，免费）

1. 打开 [Google Cloud Console](https://console.cloud.google.com/)，新建或选择一个项目。
2. 在 **API 和服务 → 库** 中依次启用：
   - **Google Drive API**
   - **Google Docs API**
   - **Gmail API**
3. 在 **API 和服务 → OAuth 同意屏幕** 选择 **External（外部）**，将你自己的 Gmail 地址添加到 **Test users（测试用户）**。
4. 在 **API 和服务 → 凭据 → 创建凭据 → OAuth 客户端 ID** 选择 **桌面应用（Desktop App）**，下载 JSON 并重命名为 `credentials.json` 放到本仓库根目录（已在 `.gitignore` 中排除）。

### 4. 在 Antigravity 中挂载 MCP Server

参考 [`antigravity_mcp_config.example.json`](./antigravity_mcp_config.example.json) 将 `mcp_server.py` 添加到你的 MCP 配置中：

```json
{
  "mcpServers": {
    "antigravity-gemini-bridge": {
      "command": "python3",
      "args": ["/ABSOLUTE/PATH/TO/antigravity-gemini-bridge/mcp_server.py"],
      "env": {
        "PYTHONUTF8": "1",
        "PYTHONIOENCODING": "utf-8",
        "BRIDGE_TARGET_EMAIL": "your-email@gmail.com"
      }
    }
  }
}
```

> 若未显式设置 `BRIDGE_TARGET_EMAIL`，首次认证后客户端会自动通过 Gmail API `getProfile(userId="me")` 读取当前授权账号邮箱。

同时可将 [`SKILL.md`](./SKILL.md) 放入本地 Agent 的 Skills 目录，以便自动遵循 Phase 0 → Phase 1+ 双阶段协作流程。

### 5. 开启首个 1:1 协作会话

1. 保持本地 Antigravity 在高智力档位，复制 [`prompts/antigravity_bootstrap_prompt.md`](./prompts/antigravity_bootstrap_prompt.md) 中的提示词（替换为你的项目路径与目标）发给它。
2. Antigravity 会调用 `bridge_create_session` 自动生成 `PAIR_ID`、创建云端目录并输出 `01_GEMINI_HANDOFF_PROMPT.md`（首次运行会弹出浏览器完成 OAuth 授权，生成本地 `token.json`）。
3. 在浏览器新建一个 **云端 Gemini 对话**，将 `01_GEMINI_HANDOFF_PROMPT.md` 粘贴过去。
4. 将本地 Antigravity 切换降级为低成本快模型（如 `Hydrogen`），回复「开始自动盯盘」，即可进入全自动异步协同。

---

## MCP 工具一览（8 个）

| 工具名 | 阶段 | 作用 |
| :--- | :--- | :--- |
| `bridge_create_session` | Phase 0 | 生成确定性 `PAIR_ID`，创建 1:1 Drive 目录、日志并上传脱敏开机包 |
| `bridge_list_sessions` | Phase 1+ | 列出本机所有已绑定的 1:1 会话 |
| `bridge_get_session` | Phase 1+ | 查询指定 `pair_id` 的目录、日志链接与邮件标签 |
| `bridge_check_updates` | Phase 1+ | 非阻塞检查云端日志与增量邮件，自动下载 `outbox/` 产物与 `LOCAL_PLAYBOOK.md` |
| `bridge_send_update` | Phase 1+ | 严格增量上行：上传本地产物（带防泄密拦截）、追加日志并发送轻量邮件 |
| `bridge_accept_result` | 结案 | 产物验收通过后追加 `ACCEPTED` 正式结案 |
| `bridge_finalize_gemini_wins` | 终裁 | 同一子任务分歧达 3 轮上限时以云端 Gemini 最终方案结案 |
| `bridge_get_task_history` | 审计 | 读取指定 `pair_id` 的完整结构化历史条目 |

---

## 运行单元测试

```bash
python -m unittest discover -s tests -v
```

## License

[MIT](./LICENSE)
