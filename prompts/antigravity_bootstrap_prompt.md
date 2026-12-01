# 给本地 Antigravity 的开机建联提示词（v2：先高智力建联，再降级省额度）

在开始一个新项目或新任务线时，**先保持本地 Antigravity 为高智力档位（如 `Neon High`）**，把下面这段话发给它：

```text
我要开启一个新的 1:1 云端 Gemini 协作会话（antigravity-gemini-bridge v2），当前项目路径在：
<请替换为你的本地项目绝对路径，例如 /path/to/your/project>

本次协作的目标是：
<请简述这次想和云端 Gemini 一起推进什么任务>

请你按 antigravity-gemini-bridge Skill 的 Phase 0 规范帮我完成开机建联：
1. 先通读本项目的核心入口文档（AGENTS.md、README.md 等）和目录结构，摸清项目现状、架构约束，以及哪些能力必须留在本地执行（本地跑测、内网、本地登录授权、本地生图等）。
2. 调用 bridge_create_session 自动生成时间戳唯一 PAIR_ID、创建 Google Drive 独立会话目录与专属日志，并打包上传 00_bootstrap_pack/（严禁包含 .env 或任何密钥文件）。
3. 把生成的 PAIR_ID、云端专属目录链接，以及完整的 01_GEMINI_HANDOFF_PROMPT.md 交给我，我会手动新建一个云端 Gemini 对话粘贴进去完成 1:1 绑定。
4. 绑定成功后，我会把当前对话切换降级为低成本档位（如 Hydrogen）并让你开启自动定时盯盘（每 3–5 分钟巡检一次 `bridge_check_updates`）：云端 Gemini 默认全权拍板推进并下发 `LOCAL_PLAYBOOK.md`，你自动按清单执行并增量回传，仅在云端发出 `NEED_USER_DECISION` 重大决策时才来问我。
```
