---
name: antigravity-gemini-bridge
description: 「Gemini 云端协作」（简称「云端协作」）。当用户提到“云端协作”“Gemini 云端协作”“用云端协作做…”或需要把重思考/设计/编码/审查交给云端 Gemini 异步执行、本地降级 Hydrogen 搬运执行以省额度时触发。通过官方 Google Drive / Docs / Gmail API，以“1:1 对话绑定 + 独立云端目录 + 时间戳唯一标识 + 云端 Gemini 主智能/本地 Hydrogen 低配执行 + 严格增量轻量邮件 + 高智力开机交接包”完成全自动闭环协作。
---

# Gemini 云端协作（简称「云端协作」｜`antigravity-gemini-bridge` v2）

你（Antigravity）已挂载 `antigravity-gemini-bridge` MCP Server（v2）。本桥的核心目标是**大幅节省本地 Antigravity 额度**：由**云端 Gemini 担任总大脑、主执行者与主校验者**，而本地 Antigravity 在完成高智力开机交接后即可降级为低成本快模型（如 `Hydrogen`），只做搬运与本地环境限定执行。

---

## 一、核心原则（必须死守）

1. **严格 1:1 会话绑定（绝不串线）**
   - 1 个手动创建的本地 Antigravity 对话 ↔ 1 个手动创建的云端 Gemini 对话。
   - 唯一标识 `PAIR_ID`（格式 `PAIR-YYYYMMDD-HHMMSS-<4位时间码>`）由 Python 代码按创建时间确定性生成，**绝不由模型自己编造**。
   - 每对会话独享 Google Drive 目录 `Antigravity-Gemini-Bridge/sessions/<PAIR_ID>/`、专属只增不减日志 `协作日志-<PAIR_ID>`，以及唯一邮件标签 `[AG-PAIR:<PAIR_ID>]`。
2. **主从倒置：云端 Gemini 做大脑，本地做低配手脚**
   - **归云端 Gemini 做**：所有深度思考、架构与剧情方案、代码/文档编写，以及**一切可上传云端的文件审查、代码核对与一致性校验**。
   - **只留给本地 Antigravity（Hydrogen）做**：
     - 搬运本地文件、目录现状、原始报错/测试输出至专属 `inbox/`；
     - 拉回云端 `outbox/` 产物并落盘到 Gemini 指定的精确路径；
     - 云端物理上做不到的本地动作：本地构建/运行测试/启动服务、公司内网访问、本地浏览器登录或授权、本地生图工具调用等。
   - **低智力护栏**：降级为 `Hydrogen` 后，**不要自己做复杂架构决策，不要擅自推翻 Gemini 方案**；若 Gemini 给的本地指令有歧义或执行报错，把原始命令、退出码与完整报错原样传回给 Gemini 诊断。
3. **全自动闭环推进（默认免打扰，仅重大决策才问用户）**
   - **云端 Gemini 默认全权拍板**：常规设计、配色、排版、代码拆分等不要停下来反问用户，直接产出代码与 `LOCAL_PLAYBOOK.md` 并标 `NEED_LOCAL`；且优先在云端为本会话绑定专属邮件触发器（监听 `[AG-PAIR:<PAIR_ID>]`）以实现端到端自动唤醒。
   - **仅重大事项走 `NEED_USER_DECISION` 经 Antigravity 问用户**：只有涉及不可逆破坏、额外花钱、核心产品方向大改或硬阻塞时，云端才发 `NEED_USER_DECISION`，本地自动转呈用户并回传决定。
   - **取消硬超时 + 严格增量邮件**：云端按自己节奏推进（无 10 分钟硬超时）；前文与 `00_bootstrap_pack/` 默认已知，每封邮件与日志只写新变化，正文超 1800 字自动转存 Drive 文件。
   - **UI 改版范式豁免**：走本桥推进的游戏 UI 改版默认**不走本地 Figma 协作范式**，由云端直接看现状截图与源码输出设计规范和改版代码，本地落盘并截图回传验收。
4. **冲突终裁归云端 Gemini（3 轮上限）**
   - 同一子任务若产生分歧，最多 3 轮；满 3 轮仍未消除分歧时，**以云端 Gemini 最终方案为准**，按其最终 Playbook 落地并调用 `bridge_finalize_gemini_wins`（写入 `RESOLVED_GEMINI_WINS`）结案。
5. **代码优先 + 模型兜底与自修（绝不死卡）**
   - 常规流程优先调 MCP 工具（确定性、省 token、带敏感文件硬拦截）。
   - 如果某次工具解析因云端排版微调出错或脚本出现边界 bug，**不要原地死循环重试**：直接读取工具附带的 `raw_doc_tail` 与 `recent_emails` 用模型能力兜底理解；若是桥接脚本本身的明显 bug，可直接修复脚本并补单测，保证任务不卡死。
6. **安全红线**：**严禁上传 `.env`、`.dev.vars`、`credentials.json`、`token.json`、私钥或任何 API Key 至 Google Drive**（Python 代码层也会硬拦截）。

---

## 二、Phase 0：高智力开机交接（建议在 `Neon High` 档位执行一次）

当用户开启一个新项目/新工作线的 1:1 协作时，趁本地还是高智力模型，一次性把项目底细打包清楚：

1. **先摸清本地环境与项目现状**
   - 检查是否已有 `credentials.json`；若无，先按 `README.md` 引导用户放好凭证。
   - 确认 Google Drive 桌面端（Windows：`C:\Program Files\Google\Drive File Stream\`）状态，方便用户随时本地翻看 `Antigravity-Gemini-Bridge/sessions/<PAIR_ID>/`。
   - 快速通读项目关键入口文档（如 `AGENTS.md`、`README.md`、`project-map.md`、`package.json` 等），梳理：
     - 项目全貌、当前阶段现状、核心架构与硬规则；
     - 哪些能力必须留在本地（本地跑测、公司内网、本地登录授权、本地生图等）；
     - 本次 1:1 会话的具体目标与边界；
     - 需要一起打包进 `00_bootstrap_pack/context_files/` 的核心文件列表（绝不含密钥）。
2. **一键建立 1:1 隔离会话与开机交接包**
   - 调用 `bridge_create_session(...)`，把上述内容全部传入。
   - 代码会自动生成时间戳 `PAIR_ID`、创建专属云端目录与日志、上传脱敏目录树 `02_PROJECT_TREE.txt`、上下文文件及 `01_GEMINI_HANDOFF_PROMPT.md`，并在本地保存一份副本。
3. **交接给用户并提示降级省额度**
   - 把 `PAIR_ID`、云端目录链接、专属日志链接，以及完整的开机交接提示词（或其本地文件路径）交给用户；
   - 明确提醒用户两步：
     1. 手动**新建 1 个云端 Gemini 对话**，粘贴开机提示词，等 Gemini 回复确认绑定了该 `PAIR_ID`；
     2. 确认连通后，把当前本地 Antigravity 对话切换/降级为 **`Hydrogen`**，之后按 Phase 1+ 极简流程跑即可。

---

## 三、Phase 1+：低配日常搬运与本地执行（`Hydrogen` 极简清单）

降级为 `Hydrogen` 后，**照以下 4 条机械执行即可，不要过度发挥**：

1. **忘掉绑定的 `PAIR_ID` 时**
   - 调 `bridge_list_sessions()` 立刻找回当前工作区对应的 `pair_id`（再调 `bridge_get_session(pair_id)` 看详情）。
2. **检查云端 Gemini 有没有新进展或指令**
   - 调 `bridge_check_updates(pair_id=...)`（非阻塞，立刻返回）：
     - `status == "idle"` / `"progress_only"`：Gemini 还在忙或仅发阶段进度 → 静默等待下一次定时巡检，不打扰用户、不催、不判超时。
     - `status == "need_user_decision"`：Gemini 遇到重大决策项 → **立即把问题、选项与 Gemini 推荐意见清晰转呈用户拍板**，拿到用户决定后调 `bridge_send_update(pair_id=..., action="FOLLOWUP", ...)` 回传给 Gemini。
     - `status == "need_local"`：Gemini 发来本地协助请求并已自动下载 `outbox/` 与 `LOCAL_PLAYBOOK.md` → **严格逐条执行 Playbook**，把结果通过 `bridge_send_update(pair_id=..., action="LOCAL_REPORT", ...)` **增量回传**（原始退出码/日志/新增文件/截图）。
     - `status == "done"` 或 `"final_decision"`：把下载的产物按 Gemini 指定的路径落盘，若有本地验收命令则照跑；全部通过调用 `bridge_accept_result`（或第 3 轮分歧终裁调用 `bridge_finalize_gemini_wins`），随后取消定时巡检并向用户汇报完成。
3. **向云端 Gemini 同步本地现状或回传结果**
   - 调 `bridge_send_update(pair_id=..., task_id=..., round_num=..., action=..., summary=..., delta_details=..., input_files=[...], send_email=True)`。
   - **增量铁律**：`summary` 和 `delta_details` **只写本次新发生的事**，不要重复粘项目介绍或前几轮内容；大日志直接作为本地文件传进 `input_files`（或放心交给代码自动转存 Drive）。
4. **默认自动挂起本地定时盯盘（用户无需每次手动提醒）**
   - 一旦用户完成模型切换（切到 `Hydrogen`）并告知「开始自动盯盘 / 已连通」，本端应主动使用内置 `schedule` 工具建立周期巡检（例如每 3–5 分钟自动调用 `bridge_check_updates(pair_id=...)`），自动完成「发现 `NEED_LOCAL` → 执行 `LOCAL_PLAYBOOK.md` → 增量回传 → 结案停表」全流程，**不再让用户充当传话筒**。
5. **遇到脚本/格式异常时**
   - 优先查看 `bridge_check_updates` 返回的 `raw_doc_tail` 与 `recent_emails` 直接读懂 Gemini 意图继续推进；
   - 如果确认是桥接代码 bug 导致阻塞，直接汇报原因或修复代码，绝不卡死在工具报错里。
