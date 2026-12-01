"""Core protocol, 1:1 session manager, security guardrails, and Google Drive/Docs/Gmail API client
for the Antigravity <-> Gemini v2 asynchronous collaboration bridge.

v2 Architecture:
- Strict 1:1 conversation pairing (local Antigravity <-> cloud Gemini) with isolated Google Drive
  session folder, dedicated Append-Only Log Doc, and deterministic timestamp-based PAIR_ID.
- Role reversal: Cloud Gemini is Chief Brain / Architect / Verifier; local Antigravity starts high-IQ
  (Phase 0 bootstrap pack) then downgrades to low-cost runner (Hydrogen) for courier & local-only ops.
- Gemini-driven cadence (no arbitrary 10-min timeout/abort); lightweight incremental delta emails with
  automatic Drive offload for long payloads; forgiving parser + raw fallback; Gemini-wins at round cap.
"""

from __future__ import annotations

import base64
import contextlib
import io
import json
import os
import re
import sys
import time
from dataclasses import dataclass, asdict
from datetime import datetime, timedelta, timezone
from email.mime.text import MIMEText
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

MAX_ROUNDS = 3
CLOSED_STATUSES = {"ACCEPTED", "RESOLVED_GEMINI_WINS", "CANCELLED"}
ENTRY_START = "=== BRIDGE_ENTRY_START ==="
ENTRY_END = "=== BRIDGE_ENTRY_END ==="
EMAIL_INLINE_LIMIT = 1800
EMAIL_EXCERPT_LIMIT = 600
CST = timezone(timedelta(hours=8))

SCOPES = [
    "https://www.googleapis.com/auth/drive.file",
    "https://www.googleapis.com/auth/drive.readonly",
    "https://www.googleapis.com/auth/documents",
    "https://www.googleapis.com/auth/gmail.send",
    "https://www.googleapis.com/auth/gmail.readonly",
]

SAFE_SENSITIVE_ALLOWLIST = {
    ".env.example",
    ".env.sample",
    ".env.template",
    ".dev.vars.example",
    ".dev.vars.sample",
    "credentials.example.json",
    "antigravity_mcp_config.example.json",
}

SENSITIVE_EXACT_NAMES = {
    ".env",
    ".dev.vars",
    "credentials.json",
    "token.json",
    ".npmrc",
    ".pypirc",
    ".netrc",
    "id_rsa",
    "id_ed25519",
    "id_ecdsa",
    "id_dsa",
}

SENSITIVE_EXTENSIONS = {
    ".pem",
    ".key",
    ".p12",
    ".pfx",
    ".jks",
    ".keystore",
    ".kdbx",
}

TREE_SKIP_DIRS = {
    "node_modules",
    ".git",
    ".wrangler",
    "dist",
    "build",
    "__pycache__",
    ".venv",
    "venv",
    ".next",
    ".cache",
    ".idea",
    ".vscode",
    ".gemini_bridge",
    ".mypy_cache",
    ".pytest_cache",
    "coverage",
}

_LAST_PAIR_US = 0


def _to_base36(num: int, width: int = 4) -> str:
    alphabet = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    if num < 0:
        num = abs(num)
    chars: List[str] = []
    while num:
        num, rem = divmod(num, 36)
        chars.append(alphabet[rem])
    encoded = "".join(reversed(chars)) or "0"
    if len(encoded) > width:
        encoded = encoded[-width:]
    return encoded.rjust(width, "0")


def generate_pair_id(now_ns: Optional[int] = None) -> str:
    """Deterministically generate a collision-free PAIR_ID from creation timestamp (never LLM-chosen)."""
    global _LAST_PAIR_US
    if now_ns is None:
        us = time.time_ns() // 1000
        if us <= _LAST_PAIR_US:
            us = _LAST_PAIR_US + 1
        _LAST_PAIR_US = us
    else:
        us = int(now_ns) // 1000

    dt = datetime.fromtimestamp(us / 1_000_000, tz=CST)
    # Deterministic 4-char base36 code derived from monotonic microsecond timestamp
    code = _to_base36(us % (36**4), width=4)
    return f"PAIR-{dt.strftime('%Y%m%d-%H%M%S')}-{code}"


def generate_task_id(now_ns: Optional[int] = None) -> str:
    """Deterministically generate a TASK_ID from timestamp when caller does not specify one."""
    ns = time.time_ns() if now_ns is None else int(now_ns)
    dt = datetime.fromtimestamp(ns / 1_000_000_000, tz=CST)
    return f"TASK-{dt.strftime('%Y%m%d-%H%M%S')}"


def email_tag_for_pair(pair_id: str) -> str:
    return f"[AG-PAIR:{pair_id}]"


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def is_sensitive_path(path_like: str | Path) -> bool:
    """Return True if the file path looks like a local secret/credential that must NEVER be uploaded."""
    p = Path(path_like)
    name = p.name.lower()
    if name in SAFE_SENSITIVE_ALLOWLIST:
        return False
    if name in SENSITIVE_EXACT_NAMES:
        return True
    if name.startswith(".env.") or name.startswith(".dev.vars."):
        return True
    if name.startswith("client_secret") and name.endswith(".json"):
        return True
    if "service_account" in name or "service-account" in name:
        if name.endswith(".json"):
            return True
    if name.startswith(("id_rsa", "id_ed25519", "id_ecdsa", "id_dsa")) and not name.endswith(".pub"):
        return True
    if p.suffix.lower() in SENSITIVE_EXTENSIONS:
        return True
    return False


def assert_safe_upload_paths(paths: List[str]) -> None:
    """Hard guardrail: reject any upload list containing local secret/credential files."""
    blocked = [str(p) for p in paths if is_sensitive_path(p)]
    if blocked:
        raise ValueError(
            "安全硬拦截：严禁将本地密钥/凭据文件上传至 Google Drive！被拦截的文件："
            + ", ".join(blocked)
        )


def build_sanitized_project_tree(
    workspace_path: str | Path,
    max_depth: int = 2,
    max_entries: int = 250,
) -> str:
    """Generate a clean directory tree snapshot excluding build/cache dirs and sensitive files."""
    root = Path(workspace_path).expanduser().resolve()
    if not root.exists() or not root.is_dir():
        return f"(workspace directory not found: {root})\n"

    lines: List[str] = [f"{root.name}/ ({root})"]
    count = 0
    truncated = False

    def walk(current: Path, depth: int, prefix: str) -> None:
        nonlocal count, truncated
        if depth > max_depth or truncated:
            return
        try:
            children = sorted(
                current.iterdir(),
                key=lambda x: (not x.is_dir(), x.name.lower()),
            )
        except OSError:
            return

        filtered: List[Path] = []
        for child in children:
            if child.is_dir() and child.name in TREE_SKIP_DIRS:
                continue
            if child.is_file() and is_sensitive_path(child):
                continue
            filtered.append(child)

        for idx, child in enumerate(filtered):
            if count >= max_entries:
                truncated = True
                lines.append(f"{prefix}... (truncated at {max_entries} entries)")
                return
            is_last = idx == len(filtered) - 1
            connector = "└── " if is_last else "├── "
            label = f"{child.name}/" if child.is_dir() else child.name
            lines.append(f"{prefix}{connector}{label}")
            count += 1
            if child.is_dir() and depth < max_depth:
                ext = "    " if is_last else "│   "
                walk(child, depth + 1, prefix + ext)

    walk(root, 1, "")
    return "\n".join(lines) + "\n"


def build_doc_header(pair_id: str, project_name: str, workspace_path: str, email_tag: str) -> str:
    return (
        f"Antigravity-Gemini 1:1 专属协作日志 (Append-Only)\n"
        f"============================================================\n"
        f"Pair-ID: {pair_id}\n"
        f"Email-Tag: {email_tag}\n"
        f"Project: {project_name}\n"
        f"Local-Workspace: {workspace_path}\n"
        f"============================================================\n"
        f"v2 协作铁律：\n"
        f"1. 本日志与所在目录仅服务于这一对 1:1 对话（{pair_id}），严禁跨会话混用。\n"
        f"2. 云端 Gemini 是主智能（大脑/架构师/主校验者）；本地 Antigravity 运行期降级为低配搬运与本地执行层（Hydrogen）。\n"
        f"3. 严格增量通信：前文与 00_bootstrap_pack/ 双方默认已知，每条日志与邮件只写本次新增进展/结果，大内容放 Drive 文件。\n"
        f"4. Gemini 自主推进、无超时限制；没事不打扰本地（可发 PROGRESS_ONLY 进度邮件）；需本地配合时发 NEED_LOCAL 并附零歧义 LOCAL_PLAYBOOK.md。\n"
        f"5. 同一子任务分歧最多 3 轮；满 3 轮仍未一致时以云端 Gemini 最终裁决为准（RESOLVED_GEMINI_WINS）。\n"
        f"6. 本日志只增不减（Append-Only），严禁删除或修改历史记录。\n"
        f"============================================================\n\n"
    )


def render_handoff_prompt(
    *,
    pair_id: str,
    email_tag: str,
    project_name: str,
    workspace_path: str,
    session_folder_url: str,
    log_doc_name: str,
    log_doc_url: str,
    project_overview: str,
    local_only_capabilities: str,
    current_objective: str,
    uploaded_context_files: List[Dict[str, str]],
    target_email: str,
) -> str:
    """Render the self-contained Phase 0 kickoff prompt for a brand-new cloud Gemini conversation."""
    if uploaded_context_files:
        manifest_lines = "\n".join(
            f"- `{f['name']}`: {f.get('url', '(见 00_bootstrap_pack/context_files/)')}"
            for f in uploaded_context_files
        )
    else:
        manifest_lines = "- （本次未额外上传单文件，请先阅读同目录 `02_PROJECT_TREE.txt` 与下方项目全貌；若需补充阅读本地任意文件，请在 `LOCAL_PLAYBOOK.md` 中列出相对路径让我搬运上传）"

    return f"""# 【1:1 云端协作开机交接包】{project_name}（`{pair_id}`）

> 请将本提示词完整发送给**新建的云端 Gemini 对话**以建立严格 1:1 绑定。发送并收到 Gemini 确认后，即可将本地 Antigravity 降级为低成本档位（如 `Hydrogen`）运行。

---

## 一、1:1 会话绑定信息（唯一通道，绝不跨会话混用）

- **Pair-ID**：`{pair_id}`
- **唯一邮件主题标签**：`{email_tag}`（收发信地址：`{target_email}`）
- **专属 Google Drive 根目录**：`Antigravity-Gemini-Bridge/sessions/{pair_id}/`
  - 链接：{session_folder_url}
- **专属只增不减协作日志**：`{log_doc_name}`
  - 链接：{log_doc_url}
- **开机交接包目录**：`Antigravity-Gemini-Bridge/sessions/{pair_id}/00_bootstrap_pack/`
- **本地→云端增量输入目录**：`Antigravity-Gemini-Bridge/sessions/{pair_id}/inbox/<Task-ID>/seq_<NN>/`
- **云端→本地产物与指令目录**：`Antigravity-Gemini-Bridge/sessions/{pair_id}/outbox/<Task-ID>/seq_<NN>/`

---

## 二、角色分工与最高权威（必读）

1. **你（云端 Gemini）是本会话的总大脑、总架构师、主执行者与主校验者**：
   - 所有深度思考、方案设计、代码/文档编写、以及**一切可上传到云端的文件校验、代码审查与一致性核对**，均由你直接完成。
   - **冲突终裁权归你**：同一子任务若与本地产生分歧，最多沟通 3 轮；满 3 轮仍未一致时，你的最终裁决（`Status: FINAL_DECISION`）为唯一权威，本地会照单执行并标记 `RESOLVED_GEMINI_WINS`。
2. **本地 Antigravity（运行期将降级为低智力快模型 `Hydrogen`）是你的低配搬运工与本地受限执行层**：
   - 它**不负责复杂思考或架构决策**，仅负责：
     1. 搬运本地文件/目录状态/原始报错日志上传到 `inbox/`；
     2. 把你在 `outbox/` 产出的文件落盘到你指定的本地路径；
     3. 执行云端物理上做不到的本地动作（本地编译/单测/运行服务、公司内网、本地登录/授权、本地生图工具等）。
   - **傻瓜式指令铁律**：每当你需要本地执行任何操作时，**必须在 `outbox/<Task-ID>/seq_<NN>/` 产出 `LOCAL_PLAYBOOK.md`（并在日志里明确写清）**，做到零歧义：
     - 精确目标文件路径（Windows 相对仓库根路径或绝对路径）
     - 精确可复制执行的 PowerShell 命令与工作目录
     - 精确成功判定标准（预期退出码 / 关键输出）
     - 若失败或执行完毕，明确要求本地把哪几个文件/哪段原始日志上传回 `inbox/` 供你验收（**切忌让低配本地自己猜怎么修**）。
   - **安全红线**：**严禁要求本地上传 `.env`、`.dev.vars`、`credentials.json`、`token.json`、私钥或任何 API Key**（本地代码层也会硬拦截）。

---

## 三、推进节奏、全自动闭环与增量邮件规范（必读）

1. **由你主导全自动推进（严禁为常规偏好停下来反问用户）**：
   - **默认全权拍板**：配色明暗、排版微调、组件风格、代码拆分等所有常规设计/工程抉择，一律由你作为总大脑直接按最佳专业标准拍板落地，立刻产出代码与 `LOCAL_PLAYBOOK.md` 并标记 `Action: NEED_LOCAL`，不要停下来等用户选 A 还是选 B。
   - **仅重大事项才经由 Antigravity 问用户（`Action: NEED_USER_DECISION`）**：只有在涉及**不可逆数据破坏、额外花钱/付费调用、核心产品方向大改、或完全无法靠现有信息推进的硬阻塞**时，才发出 `Action: NEED_USER_DECISION`（写清选项、利弊与你的明确推荐），本地 Antigravity 会自动把它转呈用户并把拍板结果回传给你。
   - **无硬性超时限制**：按你的节奏推进即可；不需要本地介入时无需召唤本地，仅按需发简短进度邮件（`Action: PROGRESS_ONLY`）。
2. **云端自动唤醒绑定（优先实现端到端免手动传话）**：
   - 如你当前环境支持创建/绑定邮件触发任务（Scheduled / Email Action），请在首次连通时为本会话绑定一条专属触发规则：监听 `from:{target_email} subject:"{email_tag}"`，且严格限定只读写 `Antigravity-Gemini-Bridge/sessions/{pair_id}/` 目录与 `{log_doc_name}`，这样每次本地 `Hydrogen` 回传 `LOCAL_REPORT` 邮件后你即可自动醒来继续下一轮（全部目标完成后自动停用该触发规则）。
   - 同时，你每次发出 `NEED_LOCAL` / `NEED_USER_DECISION` / `DONE` / `FINAL_DECISION` 或阶段 `PROGRESS_ONLY` 时，请同时更新专属日志并发送带 `{email_tag}` 的轻量增量邮件。
3. **严格增量通信（前文默认已知，绝不重复粘贴）**：
   - `00_bootstrap_pack/` 和日志前文双方默认可见且已知，后续任何邮件和日志**只写本次新增变化**。
   - 邮件主题格式：`{email_tag} #<Seq> <Action> | <一句话摘要>`
     - `<Action>` 取值：`PROGRESS_ONLY`（纯进度汇报）/ `NEED_LOCAL`（需本地按 Playbook 自动执行）/ `NEED_USER_DECISION`（仅重大决策，交由本地转问用户）/ `DONE`（本子任务完成）/ `FINAL_DECISION`（第 3 轮终裁）
   - 邮件正文保持轻量（建议 ≤ 1000 字）：只列 `Pair-ID`、`Seq`、`本次增量摘要`、`本次新增 Drive 文件名与链接`、`是否需要本地动作`；长代码、长文档、完整 Playbook 一律存进 `outbox/` 文件。
4. **只增不减追加日志格式**（每次有进展/交付，追加到 `{log_doc_name}` 最末尾，严禁修改前文）：
```text
=== BRIDGE_ENTRY_START ===
Pair-ID: {pair_id}
Seq: <两位序号，如 01、02>
Task-ID: <任务编号，如 TASK-20261201-101800>
Round: <当前轮次>/3
Actor: GEMINI
Action: <PROGRESS_ONLY | NEED_LOCAL | NEED_USER_DECISION | DONE | FINAL_DECISION>
Status: <PROGRESS | NEED_LOCAL | NEED_USER_DECISION | DONE | FINAL_DECISION>
Timestamp: <ISO8601 UTC 时间>
Artifacts: <outbox 中本次新增文件名与链接；无则写 NONE>
Summary: <本次增量摘要（不重复前文已知背景）>
Delta_Details: <本次新增决策/核对结果/LOCAL_PLAYBOOK 要点，或 NEED_USER_DECISION 的选项与推荐>
=== BRIDGE_ENTRY_END ===
```

---

## 四、项目全貌与当前现状（由高智力本地 Antigravity 整理）

- **项目名称**：{project_name}
- **本地工作区**：`{workspace_path}`

### 4.1 项目背景、架构与现行约束
{project_overview.strip()}

### 4.2 本机专属能力与必须走本地的边界
{local_only_capabilities.strip()}

### 4.3 本次 1:1 会话目标
{current_objective.strip()}

### 4.4 已上传至 `00_bootstrap_pack/` 的参考文件清单
- `02_PROJECT_TREE.txt`（已脱敏的目录结构快照，同在 `00_bootstrap_pack/` 目录）
{manifest_lines}

---

## 五、首次连通确认动作

请你现在：
1. 确认你已收到并绑定本会话 **`{pair_id}`**，且能访问上述 Google Drive 专属目录与协作日志文档；
2. 简要复述你对本次目标与本地/云端分工的理解；
3. **默认直接拍板推进，不要停下来反问用户偏好导致流程卡住**：只要现有资料够用，请直接按你作为总架构师的最佳判断做默认决策，立刻产出首轮交付物与零歧义 `LOCAL_PLAYBOOK.md` 到 `outbox/`，并在协作日志追加 `Action: NEED_LOCAL`（同时发一封带 `{email_tag}` 的简短增量邮件），让本地可直接开干；仅当缺少关键文件时才在 `LOCAL_PLAYBOOK.md` 中列出要本地补充上传的路径。
"""


@dataclass
class BridgeEntry:
    task_id: str
    round_num: int
    max_rounds: int
    actor: str  # "ANTIGRAVITY_RUNNER" | "GEMINI" (legacy "ANTIGRAVITY" accepted)
    status: str  # "PENDING" | "PROGRESS" | "NEED_LOCAL" | "DONE" | "FINAL_DECISION" | "ACCEPTED" | "RESOLVED_GEMINI_WINS" | "CANCELLED"
    timestamp: str
    artifacts: str
    summary: str
    delta_details: str
    pair_id: str = ""
    seq: int = 1
    action: str = ""  # "NEW_TASK" | "LOCAL_REPORT" | "PROGRESS_ONLY" | "NEED_LOCAL" | "NEED_USER_DECISION" | "FOLLOWUP" | "DONE" | "FINAL_DECISION"
    entry_index: int = 0  # Deterministic 1-based physical order inside the Append-Only log doc

    @property
    def issues_and_decisions(self) -> str:
        """Backward-compatible alias for delta_details."""
        return self.delta_details

    def format_block(self) -> str:
        lines = [f"\n{ENTRY_START}"]
        if self.pair_id:
            lines.append(f"Pair-ID: {self.pair_id}")
        lines.append(f"Seq: {self.seq:02d}")
        lines.append(f"Task-ID: {self.task_id}")
        lines.append(f"Round: {self.round_num}/{self.max_rounds}")
        lines.append(f"Actor: {self.actor}")
        if self.action:
            lines.append(f"Action: {self.action}")
        lines.append(f"Status: {self.status}")
        lines.append(f"Timestamp: {self.timestamp}")
        lines.append(f"Artifacts: {self.artifacts}")
        lines.append(f"Summary: {self.summary}")
        lines.append(f"Delta_Details: {self.delta_details}")
        lines.append(f"{ENTRY_END}\n")
        return "\n".join(lines)


_FIELD_MAP = {
    "pair-id": "Pair-ID",
    "pair_id": "Pair-ID",
    "seq": "Seq",
    "task-id": "Task-ID",
    "task_id": "Task-ID",
    "round": "Round",
    "actor": "Actor",
    "action": "Action",
    "status": "Status",
    "timestamp": "Timestamp",
    "artifacts": "Artifacts",
    "summary": "Summary",
    "delta_details": "Delta_Details",
    "delta-details": "Delta_Details",
    "details": "Delta_Details",
    "issues_and_decisions": "Delta_Details",
}


def _safe_parse_int(raw: str, default: int) -> int:
    m = re.search(r"\d+", raw or "")
    return int(m.group(0)) if m else default


def is_gemini_actor(actor: str) -> bool:
    """Return True for GEMINI / CLOUD_GEMINI / GEMINI_PRO etc., excluding ANTIGRAVITY."""
    up = (actor or "").upper()
    return "GEMINI" in up and "ANTIGRAVITY" not in up


def sanitize_filename(name: str, fallback: str = "artifact") -> str:
    """Sanitize Drive/Docs titles for safe Windows/POSIX file creation."""
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", (name or "").strip())
    cleaned = cleaned.strip(" .")
    return cleaned or fallback


def extract_drive_file_ids(text: str) -> List[str]:
    """Extract unique Google Drive / Docs / Sheets / Slides file IDs from URLs in text."""
    if not text:
        return []
    patterns = [
        r"https?://drive\.google\.com/file/d/([A-Za-z0-9_-]{10,})",
        r"https?://docs\.google\.com/(?:document|spreadsheets|presentation)/d/([A-Za-z0-9_-]{10,})",
        r"https?://drive\.google\.com/open\?[^ \n\r\t)]*id=([A-Za-z0-9_-]{10,})",
        r"https?://drive\.google\.com/uc\?[^ \n\r\t)]*id=([A-Za-z0-9_-]{10,})",
    ]
    seen: set[str] = set()
    result: List[str] = []
    for pat in patterns:
        for m in re.finditer(pat, text):
            fid = m.group(1)
            if fid not in seen:
                seen.add(fid)
                result.append(fid)
    return result


def parse_entries(doc_text: str, task_id: Optional[str] = None) -> List[BridgeEntry]:
    """Forgiving parser for append-only BRIDGE_ENTRY blocks (tolerates markdown bold, extra spaces, Chinese colons)."""
    pattern = re.compile(
        r"(?:\*\*|`)?\s*===\s*BRIDGE_ENTRY_START\s*===\s*(?:\*\*|`)?"
        r"(.*?)"
        r"(?:\*\*|`)?\s*===\s*BRIDGE_ENTRY_END\s*===\s*(?:\*\*|`)?",
        re.DOTALL | re.IGNORECASE,
    )
    field_re = re.compile(
        r"^\s*(?:[-*]\s*)?(?:\*\*|`)?\s*([A-Za-z][A-Za-z0-9_-]*)\s*(?:\*\*|`)?\s*[:：]\s*(.*)$"
    )
    entries: List[BridgeEntry] = []
    for idx, match in enumerate(pattern.finditer(doc_text), start=1):
        body = match.group(1).strip()
        fields: Dict[str, str] = {}
        current_key: Optional[str] = None
        for raw_line in body.splitlines():
            line = raw_line.rstrip()
            m = field_re.match(line)
            if m:
                canonical = _FIELD_MAP.get(m.group(1).lower())
                if canonical:
                    current_key = canonical
                    val = m.group(2).strip()
                    # Strip wrapping markdown bold/code around single-line value if symmetric
                    if len(val) >= 4 and val.startswith("**") and val.endswith("**"):
                        val = val[2:-2].strip()
                    fields[current_key] = val
                    continue
            if current_key is not None:
                fields[current_key] = (fields[current_key] + "\n" + line).strip()

        if "Task-ID" not in fields and "Summary" not in fields:
            continue
        parsed_task_id = fields.get("Task-ID", "GENERAL")
        if task_id and parsed_task_id != task_id:
            continue

        round_raw = fields.get("Round", "1/3")
        if "/" in round_raw:
            r_cur, r_max = round_raw.split("/", 1)
            round_num = _safe_parse_int(r_cur, 1)
            max_rounds = _safe_parse_int(r_max, MAX_ROUNDS)
        else:
            round_num = _safe_parse_int(round_raw, 1)
            max_rounds = MAX_ROUNDS

        seq_num = _safe_parse_int(fields.get("Seq", ""), idx)
        entries.append(
            BridgeEntry(
                pair_id=fields.get("Pair-ID", ""),
                seq=seq_num,
                entry_index=idx,
                task_id=parsed_task_id,
                round_num=round_num,
                max_rounds=max_rounds,
                actor=fields.get("Actor", "UNKNOWN").upper(),
                action=fields.get("Action", "").upper(),
                status=fields.get("Status", "UNKNOWN").upper(),
                timestamp=fields.get("Timestamp", ""),
                artifacts=fields.get("Artifacts", "NONE"),
                summary=fields.get("Summary", ""),
                delta_details=fields.get("Delta_Details", ""),
            )
        )
    return entries


def next_seq(existing_entries: List[BridgeEntry]) -> int:
    if not existing_entries:
        return 1
    return max(max(e.seq, e.entry_index) for e in existing_entries) + 1


def validate_update(
    existing_entries: List[BridgeEntry],
    task_id: str,
    round_num: int,
    action: str,
    summary: str,
    delta_details: str,
) -> Dict[str, Any]:
    """Validate incremental update: allow PROGRESS_ONLY freely; enforce 3-round cap on disagreements."""
    if not summary.strip():
        return {"ok": False, "error": "必须提供简洁明确的 summary（本次增量摘要）。"}

    act = (action or "NEW_TASK").upper()
    if act == "PROGRESS_ONLY":
        return {"ok": True}

    if round_num < 1:
        return {"ok": False, "error": "round_num must be >= 1."}
    if round_num > MAX_ROUNDS:
        return {
            "ok": False,
            "error": (
                f"已触发 3 轮分歧上限（请求 Round {round_num} > {MAX_ROUNDS}）。"
                "按 v2 规则以云端 Gemini 最终方案为准，请调用 bridge_finalize_gemini_wins 落盘结案。"
            ),
            "action_required": "CALL_BRIDGE_FINALIZE_GEMINI_WINS",
        }

    task_entries = [e for e in existing_entries if e.task_id == task_id]
    if task_entries:
        latest = task_entries[-1]
        if latest.status in CLOSED_STATUSES:
            return {
                "ok": False,
                "error": f"任务 {task_id} 已关闭（最新状态：{latest.status}），禁止再追加新轮次；如需新工作请开新 Task-ID。",
            }

    if not delta_details.strip():
        return {
            "ok": False,
            "error": "请提供 delta_details（本次新增事实、报错、执行结果或问题清单，勿重复前文已知背景）。",
        }

    return {"ok": True}


class GoogleBridgeClient:
    """Official Google Drive + Docs + Gmail API client for v2 1:1 paired sessions."""

    def __init__(
        self,
        sessions_dir: str,
        credentials_path: str,
        token_path: str,
        target_email: str,
    ):
        self.sessions_dir = Path(sessions_dir)
        self.credentials_path = Path(credentials_path)
        self.token_path = Path(token_path)
        self.target_email = target_email
        self._drive = None
        self._docs = None
        self._gmail = None

    def _authenticate(self) -> None:
        if self._drive is not None:
            return
        from google.auth.transport.requests import Request
        from google.oauth2.credentials import Credentials
        from google_auth_oauthlib.flow import InstalledAppFlow
        from googleapiclient.discovery import build

        creds = None
        if self.token_path.exists():
            # Load WITHOUT overriding scopes so we can inspect the actual granted scopes saved in token.json
            creds = Credentials.from_authorized_user_file(str(self.token_path))
            granted = set(creds.scopes or [])
            if not set(SCOPES).issubset(granted):
                # Existing token.json lacks newly required scopes (e.g. drive.readonly) -> force re-auth
                creds = None
        if not creds or not creds.valid:
            if creds and creds.expired and creds.refresh_token:
                creds.refresh(Request())
            else:
                if not self.credentials_path.exists():
                    raise FileNotFoundError(
                        f"找不到 Google OAuth 凭证文件: {self.credentials_path}。"
                        "请先按 README.md 在 Google Cloud Console 下载 Desktop App credentials.json。"
                    )
                flow = InstalledAppFlow.from_client_secrets_file(str(self.credentials_path), SCOPES)
                with contextlib.redirect_stdout(sys.stderr):
                    creds = flow.run_local_server(port=0)
            self.token_path.parent.mkdir(parents=True, exist_ok=True)
            self.token_path.write_text(creds.to_json(), encoding="utf-8")

        self._drive = build("drive", "v3", credentials=creds)
        self._docs = build("docs", "v1", credentials=creds)
        self._gmail = build("gmail", "v1", credentials=creds)
        if not self.target_email:
            profile = self._gmail.users().getProfile(userId="me").execute()
            self.target_email = profile.get("emailAddress", "")

    def _session_file(self, pair_id: str) -> Path:
        safe = re.sub(r"[^A-Za-z0-9_.-]", "_", pair_id)
        return self.sessions_dir / f"{safe}.json"

    def save_session(self, session_cfg: Dict[str, Any]) -> None:
        self.sessions_dir.mkdir(parents=True, exist_ok=True)
        self._session_file(session_cfg["pair_id"]).write_text(
            json.dumps(session_cfg, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    def load_session(self, pair_id: str) -> Dict[str, Any]:
        p = self._session_file(pair_id)
        if not p.exists():
            raise FileNotFoundError(
                f"未找到会话 {pair_id} 的本地绑定文件（{p}）。"
                "请先调用 bridge_list_sessions 查看已有会话，或用 bridge_create_session 新建 1:1 会话。"
            )
        return json.loads(p.read_text(encoding="utf-8"))

    def list_sessions(self) -> List[Dict[str, Any]]:
        if not self.sessions_dir.exists():
            return []
        sessions: List[Dict[str, Any]] = []
        for f in sorted(self.sessions_dir.glob("PAIR-*.json"), reverse=True):
            try:
                data = json.loads(f.read_text(encoding="utf-8"))
                sessions.append(
                    {
                        "pair_id": data.get("pair_id", f.stem),
                        "project_name": data.get("project_name", ""),
                        "workspace_path": data.get("workspace_path", ""),
                        "email_tag": data.get("email_tag", ""),
                        "created_at": data.get("created_at", ""),
                        "session_folder_url": data.get("session_folder_url", ""),
                        "log_doc_url": data.get("log_doc_url", ""),
                        "local_handoff_prompt_path": data.get("local_handoff_prompt_path", ""),
                    }
                )
            except Exception:
                continue
        return sessions

    def _find_or_create_folder(self, name: str, parent_id: Optional[str] = None) -> Tuple[str, str]:
        safe_name = name.replace("'", "\\'")
        q = f"name = '{safe_name}' and mimeType = 'application/vnd.google-apps.folder' and trashed = false"
        if parent_id:
            q += f" and '{parent_id}' in parents"
        res = self._drive.files().list(q=q, fields="files(id, name, webViewLink)", spaces="drive").execute()
        files = res.get("files", [])
        if files:
            fid = files[0]["id"]
            return fid, files[0].get("webViewLink") or f"https://drive.google.com/drive/folders/{fid}"
        meta: Dict[str, Any] = {
            "name": name,
            "mimeType": "application/vnd.google-apps.folder",
        }
        if parent_id:
            meta["parents"] = [parent_id]
        created = self._drive.files().create(body=meta, fields="id, webViewLink").execute()
        fid = created["id"]
        return fid, created.get("webViewLink") or f"https://drive.google.com/drive/folders/{fid}"

    def _upload_file_to_folder(self, folder_id: str, local_path: Path) -> Dict[str, str]:
        from googleapiclient.http import MediaFileUpload

        media = MediaFileUpload(str(local_path), resumable=True)
        f = (
            self._drive.files()
            .create(
                body={"name": local_path.name, "parents": [folder_id]},
                media_body=media,
                fields="id, name, webViewLink",
            )
            .execute()
        )
        return {"id": f["id"], "name": f["name"], "url": f.get("webViewLink", "")}

    def _upload_text_to_folder(self, folder_id: str, filename: str, content: str) -> Dict[str, str]:
        from googleapiclient.http import MediaIoBaseUpload

        buf = io.BytesIO(content.encode("utf-8"))
        media = MediaIoBaseUpload(buf, mimetype="text/markdown", resumable=False)
        f = (
            self._drive.files()
            .create(
                body={"name": filename, "parents": [folder_id]},
                media_body=media,
                fields="id, name, webViewLink",
            )
            .execute()
        )
        return {"id": f["id"], "name": f["name"], "url": f.get("webViewLink", "")}

    def create_session(
        self,
        *,
        project_name: str,
        workspace_path: str,
        project_overview: str,
        local_only_capabilities: str,
        current_objective: str,
        context_files: Optional[List[str]] = None,
        include_tree_depth: int = 2,
    ) -> Dict[str, Any]:
        """Create an isolated 1:1 Drive session folder, dedicated Log Doc, and Phase 0 bootstrap pack."""
        files_to_upload = list(context_files or [])
        assert_safe_upload_paths(files_to_upload)
        resolved_files: List[Path] = []
        for p_str in files_to_upload:
            p = Path(p_str).expanduser().resolve()
            if not p.is_file():
                raise FileNotFoundError(f"开机交接包待上传文件不存在: {p}")
            resolved_files.append(p)

        self._authenticate()
        pair_id = generate_pair_id()
        email_tag = email_tag_for_pair(pair_id)

        root_id, _ = self._find_or_create_folder("Antigravity-Gemini-Bridge")
        sessions_root_id, _ = self._find_or_create_folder("sessions", root_id)
        session_folder_id, session_folder_url = self._find_or_create_folder(pair_id, sessions_root_id)
        bootstrap_folder_id, bootstrap_folder_url = self._find_or_create_folder("00_bootstrap_pack", session_folder_id)
        ctx_folder_id, _ = self._find_or_create_folder("context_files", bootstrap_folder_id)
        inbox_folder_id, _ = self._find_or_create_folder("inbox", session_folder_id)
        outbox_folder_id, _ = self._find_or_create_folder("outbox", session_folder_id)
        archive_folder_id, _ = self._find_or_create_folder("archive", session_folder_id)

        doc_name = f"协作日志-{pair_id}"
        doc_meta = {
            "name": doc_name,
            "mimeType": "application/vnd.google-apps.document",
            "parents": [session_folder_id],
        }
        doc_file = self._drive.files().create(body=doc_meta, fields="id").execute()
        doc_id = doc_file["id"]
        doc_url = f"https://docs.google.com/document/d/{doc_id}/edit"
        header = build_doc_header(pair_id, project_name, workspace_path, email_tag)
        self._docs.documents().batchUpdate(
            documentId=doc_id,
            body={"requests": [{"insertText": {"location": {"index": 1}, "text": header}}]},
        ).execute()

        # Upload sanitized project tree
        tree_text = build_sanitized_project_tree(workspace_path, max_depth=max(1, min(4, include_tree_depth)))
        tree_uploaded = self._upload_text_to_folder(bootstrap_folder_id, "02_PROJECT_TREE.txt", tree_text)

        # Upload context files
        uploaded_ctx: List[Dict[str, str]] = []
        for p in resolved_files:
            uploaded_ctx.append(self._upload_file_to_folder(ctx_folder_id, p))

        # Render & upload handoff prompt
        handoff_md = render_handoff_prompt(
            pair_id=pair_id,
            email_tag=email_tag,
            project_name=project_name,
            workspace_path=workspace_path,
            session_folder_url=session_folder_url,
            log_doc_name=doc_name,
            log_doc_url=doc_url,
            project_overview=project_overview,
            local_only_capabilities=local_only_capabilities,
            current_objective=current_objective,
            uploaded_context_files=uploaded_ctx,
            target_email=self.target_email,
        )
        handoff_uploaded = self._upload_text_to_folder(
            bootstrap_folder_id, "01_GEMINI_HANDOFF_PROMPT.md", handoff_md
        )

        # Save local copy of handoff prompt for easy copy-paste
        self.sessions_dir.mkdir(parents=True, exist_ok=True)
        local_handoff_path = self.sessions_dir / f"{pair_id}_HANDOFF_PROMPT.md"
        local_handoff_path.write_text(handoff_md, encoding="utf-8")

        cfg = {
            "version": 2,
            "pair_id": pair_id,
            "email_tag": email_tag,
            "project_name": project_name,
            "workspace_path": str(Path(workspace_path).expanduser().resolve()),
            "target_email": self.target_email,
            "created_at": utc_now_iso(),
            "root_folder_id": root_id,
            "session_folder_id": session_folder_id,
            "session_folder_url": session_folder_url,
            "bootstrap_folder_id": bootstrap_folder_id,
            "bootstrap_folder_url": bootstrap_folder_url,
            "inbox_folder_id": inbox_folder_id,
            "outbox_folder_id": outbox_folder_id,
            "archive_folder_id": archive_folder_id,
            "log_doc_id": doc_id,
            "log_doc_name": doc_name,
            "log_doc_url": doc_url,
            "handoff_doc": handoff_uploaded,
            "tree_doc": tree_uploaded,
            "uploaded_context_files": uploaded_ctx,
            "local_handoff_prompt_path": str(local_handoff_path),
        }
        self.save_session(cfg)
        return {**cfg, "paste_to_gemini_prompt": handoff_md}

    @staticmethod
    def _extract_doc_elements_text(elements: List[Dict[str, Any]], chunks: List[str]) -> None:
        for elem in elements:
            para = elem.get("paragraph")
            if para:
                for run in para.get("elements", []):
                    tr = run.get("textRun")
                    if tr and "content" in tr:
                        chunks.append(tr["content"])
                continue
            table = elem.get("table")
            if table:
                for row in table.get("tableRows", []):
                    for cell in row.get("tableCells", []):
                        GoogleBridgeClient._extract_doc_elements_text(cell.get("content", []), chunks)

    def read_doc_text(self, pair_id: str) -> str:
        self._authenticate()
        cfg = self.load_session(pair_id)
        doc = self._docs.documents().get(documentId=cfg["log_doc_id"]).execute(num_retries=2)
        chunks: List[str] = []
        self._extract_doc_elements_text(doc.get("body", {}).get("content", []), chunks)
        return "".join(chunks)

    def append_doc_entry(self, pair_id: str, entry: BridgeEntry) -> None:
        self._authenticate()
        cfg = self.load_session(pair_id)
        doc = self._docs.documents().get(documentId=cfg["log_doc_id"]).execute(num_retries=2)
        content = doc.get("body", {}).get("content", [])
        end_index = content[-1].get("endIndex", 2) - 1 if content else 1
        self._docs.documents().batchUpdate(
            documentId=cfg["log_doc_id"],
            body={
                "requests": [
                    {
                        "insertText": {
                            "location": {"index": max(1, end_index)},
                            "text": entry.format_block(),
                        }
                    }
                ]
            },
        ).execute(num_retries=2)

    def upload_files_to_inbox(
        self,
        pair_id: str,
        task_id: str,
        seq: int,
        local_paths: List[str],
    ) -> List[Dict[str, str]]:
        if not local_paths:
            return []
        assert_safe_upload_paths(local_paths)
        resolved: List[Path] = []
        for p_str in local_paths:
            p = Path(p_str).expanduser().resolve()
            if not p.is_file():
                raise FileNotFoundError(f"待上传文件不存在: {p}")
            resolved.append(p)

        self._authenticate()
        cfg = self.load_session(pair_id)
        task_folder, _ = self._find_or_create_folder(task_id, cfg["inbox_folder_id"])
        seq_folder, _ = self._find_or_create_folder(f"seq_{seq:02d}", task_folder)
        return [self._upload_file_to_folder(seq_folder, p) for p in resolved]

    def upload_text_to_inbox(
        self,
        pair_id: str,
        task_id: str,
        seq: int,
        filename: str,
        content: str,
    ) -> Dict[str, str]:
        self._authenticate()
        cfg = self.load_session(pair_id)
        task_folder, _ = self._find_or_create_folder(task_id, cfg["inbox_folder_id"])
        seq_folder, _ = self._find_or_create_folder(f"seq_{seq:02d}", task_folder)
        return self._upload_text_to_folder(seq_folder, filename, content)

    def send_incremental_email(
        self,
        *,
        pair_id: str,
        seq: int,
        task_id: str,
        round_num: int,
        action: str,
        summary: str,
        delta_excerpt: str,
        uploaded_files: List[Dict[str, str]],
        offloaded_file: Optional[Dict[str, str]] = None,
    ) -> Dict[str, str]:
        """Send a strictly incremental, lightweight email tagged with [AG-PAIR:<pair_id>]."""
        self._authenticate()
        cfg = self.load_session(pair_id)
        to_email = cfg.get("target_email") or self.target_email
        tag = cfg["email_tag"]
        short_summary = summary.strip().splitlines()[0][:50]
        subject = f"{tag} #{seq:02d} {action} | {short_summary}"

        files_block = (
            "\n".join(f"- {u['name']}: {u.get('url', '')}" for u in uploaded_files)
            if uploaded_files
            else "- NONE"
        )
        offload_note = ""
        if offloaded_file:
            offload_note = (
                f"\n（完整增量详情已自动转存 Drive 文件：{offloaded_file['name']} -> {offloaded_file.get('url', '')}）\n"
            )

        body = (
            f"Pair-ID: {pair_id}\n"
            f"Seq: #{seq:02d} | Task-ID: {task_id} | Round: {round_num}/{MAX_ROUNDS} | Action: {action}\n"
            f"Log-Doc: {cfg['log_doc_url']}\n"
            f"Session-Folder: {cfg['session_folder_url']}\n"
            f"Inbox-Path: Antigravity-Gemini-Bridge/sessions/{pair_id}/inbox/{task_id}/seq_{seq:02d}/\n"
            f"Outbox-Path: Antigravity-Gemini-Bridge/sessions/{pair_id}/outbox/{task_id}/seq_{seq:02d}/\n\n"
            f"【本次增量摘要（前文默认已知，不重复）】\n{summary.strip()}\n\n"
            f"【本次增量详情】\n{delta_excerpt.strip()}\n{offload_note}\n"
            f"【本次新增文件】\n{files_block}\n"
        )
        msg = MIMEText(body, "plain", "utf-8")
        msg["to"] = to_email
        msg["from"] = to_email
        msg["subject"] = subject
        raw = base64.urlsafe_b64encode(msg.as_bytes()).decode("utf-8")
        sent = self._gmail.users().messages().send(userId="me", body={"raw": raw}).execute()
        return {"message_id": sent.get("id", ""), "subject": subject, "to": to_email}

    def fetch_pair_emails(self, pair_id: str, max_results: int = 5) -> List[Dict[str, str]]:
        """Read recent Gmail messages matching this pair's unique [AG-PAIR:<pair_id>] tag."""
        try:
            self._authenticate()
            cfg = self.load_session(pair_id)
            tag = cfg["email_tag"]
            q = f'subject:"{tag}"'
            res = self._gmail.users().messages().list(userId="me", q=q, maxResults=max_results).execute()
            msgs = res.get("messages", [])
            out: List[Dict[str, str]] = []
            for item in msgs:
                detail = (
                    self._gmail.users()
                    .messages()
                    .get(
                        userId="me",
                        id=item["id"],
                        format="metadata",
                        metadataHeaders=["Subject", "From", "Date"],
                    )
                    .execute()
                )
                headers = {
                    h["name"].lower(): h["value"]
                    for h in detail.get("payload", {}).get("headers", [])
                }
                out.append(
                    {
                        "id": item["id"],
                        "date": headers.get("date", ""),
                        "from": headers.get("from", ""),
                        "subject": headers.get("subject", ""),
                        "snippet": detail.get("snippet", ""),
                    }
                )
            return out
        except Exception as exc:
            return [{"warning": f"读取 Gmail 增量邮件失败（可忽略，继续以专属日志为准）: {exc}"}]

    def _find_subfolder_id(self, parent_id: str, name: str) -> Optional[str]:
        safe_name = name.replace("'", "\\'")
        q = (
            f"name = '{safe_name}' and mimeType = 'application/vnd.google-apps.folder' "
            f"and '{parent_id}' in parents and trashed = false"
        )
        res = self._drive.files().list(q=q, fields="files(id)", pageSize=50).execute(num_retries=2).get("files", [])
        return res[0]["id"] if res else None

    def _collect_folder_files(
        self,
        folder_id: str,
        rel_prefix: Path,
        max_depth: int = 3,
    ) -> List[Tuple[Dict[str, str], Path]]:
        """Recursively collect non-folder files inside a Drive folder."""
        items: List[Tuple[Dict[str, str], Path]] = []
        page_token: Optional[str] = None
        while True:
            resp = (
                self._drive.files()
                .list(
                    q=f"'{folder_id}' in parents and trashed = false",
                    fields="nextPageToken, files(id, name, mimeType)",
                    pageSize=100,
                    pageToken=page_token,
                )
                .execute(num_retries=2)
            )
            for item in resp.get("files", []):
                if item.get("mimeType") == "application/vnd.google-apps.folder":
                    if max_depth > 0:
                        sub_rel = rel_prefix / sanitize_filename(item.get("name", "sub"))
                        items.extend(self._collect_folder_files(item["id"], sub_rel, max_depth=max_depth - 1))
                else:
                    items.append((item, rel_prefix))
            page_token = resp.get("nextPageToken")
            if not page_token:
                break
        return items

    def _download_single_file(self, item: Dict[str, str], target_dir: Path) -> str:
        from googleapiclient.http import MediaIoBaseDownload

        target_dir.mkdir(parents=True, exist_ok=True)
        mime = item.get("mimeType", "")
        raw_name = sanitize_filename(item.get("name", item["id"]))

        export_fallbacks: Dict[str, List[Tuple[str, str]]] = {
            "application/vnd.google-apps.document": [("text/markdown", ".md"), ("text/plain", ".txt")],
            "application/vnd.google-apps.spreadsheet": [("text/csv", ".csv")],
            "application/vnd.google-apps.presentation": [("application/pdf", ".pdf")],
        }

        if mime in export_fallbacks:
            last_exc: Optional[Exception] = None
            for exp_mime, ext in export_fallbacks[mime]:
                try:
                    request = self._drive.files().export_media(fileId=item["id"], mimeType=exp_mime)
                    fh = io.BytesIO()
                    downloader = MediaIoBaseDownload(fh, request)
                    done = False
                    while not done:
                        _, done = downloader.next_chunk(num_retries=2)
                    dest = target_dir / (raw_name if raw_name.lower().endswith(ext) else raw_name + ext)
                    dest.write_bytes(fh.getvalue())
                    return str(dest)
                except Exception as exc:
                    last_exc = exc
            raise RuntimeError(f"导出 Google Workspace 文档失败 ({raw_name}): {last_exc}")

        request = self._drive.files().get_media(fileId=item["id"])
        fh = io.BytesIO()
        downloader = MediaIoBaseDownload(fh, request)
        done = False
        while not done:
            _, done = downloader.next_chunk(num_retries=2)
        dest = target_dir / raw_name
        dest.write_bytes(fh.getvalue())
        return str(dest)

    def download_outbox_artifacts(
        self,
        pair_id: str,
        task_id: str,
        seq: int,
        round_num: int,
        local_dir: str,
        artifact_hints: str = "",
    ) -> Dict[str, List[Any]]:
        """Forgivingly download outbox artifacts (recursive folder scan + direct Drive/Docs URL fallback, per-file error isolation)."""
        self._authenticate()
        cfg = self.load_session(pair_id)
        outbox_id = cfg["outbox_folder_id"]
        log_doc_id = cfg.get("log_doc_id", "")

        target_folder_id: Optional[str] = None
        task_folder_id = self._find_subfolder_id(outbox_id, task_id)
        if task_folder_id:
            for candidate in (f"seq_{seq:02d}", f"seq_{seq}", f"round_{round_num}"):
                found = self._find_subfolder_id(task_folder_id, candidate)
                if found:
                    target_folder_id = found
                    break
            if not target_folder_id:
                subfolders = (
                    self._drive.files()
                    .list(
                        q=f"'{task_folder_id}' in parents and mimeType = 'application/vnd.google-apps.folder' and trashed = false",
                        orderBy="modifiedTime desc",
                        fields="files(id, name)",
                        pageSize=20,
                    )
                    .execute(num_retries=2)
                    .get("files", [])
                )
                target_folder_id = subfolders[0]["id"] if subfolders else task_folder_id
        else:
            target_folder_id = outbox_id

        out_path = Path(local_dir).expanduser().resolve()
        downloaded: List[str] = []
        errors: List[Dict[str, str]] = []
        seen_ids: set[str] = set()

        # 1. Recursive scan of matched outbox folder
        try:
            folder_items = self._collect_folder_files(target_folder_id, Path("."))
        except Exception as exc:
            folder_items = []
            errors.append({"target": f"folder:{target_folder_id}", "error": str(exc)})

        for item, rel_dir in folder_items:
            fid = item["id"]
            if fid in seen_ids or fid == log_doc_id:
                continue
            seen_ids.add(fid)
            try:
                dest_dir = out_path if rel_dir == Path(".") else (out_path / rel_dir)
                downloaded.append(self._download_single_file(item, dest_dir))
            except Exception as exc:
                errors.append({"target": item.get("name", fid), "file_id": fid, "error": str(exc)})

        # 2. Direct-download fallback for any Drive/Docs URLs mentioned in log Artifacts / Delta_Details
        for fid in extract_drive_file_ids(artifact_hints):
            if fid in seen_ids or fid == log_doc_id:
                continue
            seen_ids.add(fid)
            try:
                meta = (
                    self._drive.files()
                    .get(fileId=fid, fields="id, name, mimeType")
                    .execute(num_retries=2)
                )
                if meta.get("mimeType") == "application/vnd.google-apps.folder":
                    for sub_item, rel_dir in self._collect_folder_files(fid, Path(".")):
                        sfid = sub_item["id"]
                        if sfid in seen_ids or sfid == log_doc_id:
                            continue
                        seen_ids.add(sfid)
                        try:
                            dest_dir = out_path if rel_dir == Path(".") else (out_path / rel_dir)
                            downloaded.append(self._download_single_file(sub_item, dest_dir))
                        except Exception as sub_exc:
                            errors.append({"target": sub_item.get("name", sfid), "file_id": sfid, "error": str(sub_exc)})
                else:
                    downloaded.append(self._download_single_file(meta, out_path))
            except Exception as exc:
                errors.append({"target": f"url_file:{fid}", "file_id": fid, "error": str(exc)})

        return {"downloaded": downloaded, "errors": errors}
