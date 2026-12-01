#!/usr/bin/env python3
"""Standard JSON-RPC 2.0 stdio MCP Server for Antigravity <-> Gemini Bridge v2.
Zero external MCP SDK dependency — runs directly on Python 3.9+.
"""

from __future__ import annotations

import json
import os
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Any, Dict, List

from bridge_core import (
    BridgeEntry,
    EMAIL_EXCERPT_LIMIT,
    EMAIL_INLINE_LIMIT,
    GoogleBridgeClient,
    MAX_ROUNDS,
    generate_task_id,
    is_gemini_actor,
    next_seq,
    parse_entries,
    utc_now_iso,
    validate_update,
)

SERVER_INFO = {
    "name": "antigravity-gemini-bridge",
    "version": "2.0.0",
}

TOOLS = [
    {
        "name": "bridge_create_session",
        "description": (
            "【Phase 0 高智力开机建联】按创建时间戳由代码确定性生成唯一 PAIR_ID，在 Google Drive 创建"
            " 1:1 独立会话目录与专属只增不减协作日志，打包上传 00_bootstrap_pack/（含脱敏项目树、上下文文件与开机交接提示词），"
            "并返回可直接粘贴给新建云端 Gemini 对话的开机首条提示词。敏感密钥文件会被代码层硬拦截。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_name": {"type": "string", "description": "项目名称，例如 my-web-app / api-service"},
                "workspace_path": {"type": "string", "description": "本机项目根目录绝对路径"},
                "project_overview": {
                    "type": "string",
                    "description": "项目全貌、当前现状、核心架构、技术栈与必须遵守的硬规则（供零记忆的云端新对话一次读懂）",
                },
                "local_only_capabilities": {
                    "type": "string",
                    "description": "必须留在本地执行的能力清单（如本地构建单测、公司内网、本地登录授权、本地生图工具等）",
                },
                "current_objective": {
                    "type": "string",
                    "description": "本次 1:1 会话要达成的目标与明确边界",
                },
                "context_files": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "需要打包进 00_bootstrap_pack/context_files/ 的本地参考文件绝对路径列表（自动拦截 .env/密钥）",
                },
                "include_tree_depth": {
                    "type": "integer",
                    "default": 2,
                    "minimum": 1,
                    "maximum": 4,
                    "description": "自动生成的脱敏目录树最大层级（默认 2）",
                },
            },
            "required": [
                "project_name",
                "workspace_path",
                "project_overview",
                "local_only_capabilities",
                "current_objective",
            ],
        },
    },
    {
        "name": "bridge_list_sessions",
        "description": "列出本机已绑定的全部 1:1 会话（PAIR_ID、项目名、工作区路径、云端目录与专属日志链接），方便降级后的 Hydrogen 快速找回当前会话。",
        "inputSchema": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "bridge_get_session",
        "description": "查询指定 pair_id 的完整 1:1 会话绑定信息（专属目录链接、专属日志链接、唯一邮件标签、本地开机交接包路径）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "pair_id": {"type": "string", "description": "由 bridge_create_session 生成的唯一 PAIR_ID"},
            },
            "required": ["pair_id"],
        },
    },
    {
        "name": "bridge_check_updates",
        "description": (
            "【非阻塞检查更新】检查指定 pair_id 专属协作日志与 Gmail [AG-PAIR:<PAIR_ID>] 增量邮件。"
            "若云端 Gemini 发出 NEED_LOCAL / DONE / FINAL_DECISION，自动下载对应 outbox 产物与 LOCAL_PLAYBOOK.md 供本地执行；"
            "若仅为 PROGRESS_ONLY 或暂无新指令则平和返回现状（无超时判死）。同时附带日志尾部原文与最新邮件摘要兜底防卡死。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "pair_id": {"type": "string", "description": "1:1 会话唯一 PAIR_ID"},
                "task_id": {"type": "string", "description": "可选，仅过滤指定 Task-ID"},
                "since_seq": {
                    "type": "integer",
                    "default": 0,
                    "description": "可选，只看序号大于 since_seq 的云端新条目（默认 0 查看最新状态）",
                },
                "download_outbox": {
                    "type": "boolean",
                    "default": True,
                    "description": "检测到 NEED_LOCAL / DONE / FINAL_DECISION 时是否自动下载 outbox 产物（默认 true）",
                },
                "local_download_dir": {
                    "type": "string",
                    "description": "本地下载目录，默认 ./.gemini_bridge/artifacts/<pair_id>/<task_id>/seq_<NN>",
                },
                "include_emails": {
                    "type": "boolean",
                    "default": True,
                    "description": "是否同时拉取该 PAIR_ID 的最新 Gmail 增量进度邮件摘要（默认 true）",
                },
            },
            "required": ["pair_id"],
        },
    },
    {
        "name": "bridge_send_update",
        "description": (
            "【严格增量上行】向指定 pair_id 发送一条增量消息（默认前文双方已知，只发新变化）："
            "上传新增本地文件/日志到专属 inbox（代码硬拦截密钥文件；超长 delta_details 自动转存 Drive 防邮件超长），"
            "追加专属日志，并按 send_email 发送带 [AG-PAIR:<PAIR_ID>] 的轻量增量邮件。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "pair_id": {"type": "string", "description": "1:1 会话唯一 PAIR_ID"},
                "task_id": {
                    "type": "string",
                    "description": "任务编号（可选，不填则由代码按时间戳自动生成 TASK-YYYYMMDD-HHMMSS）",
                },
                "round_num": {
                    "type": "integer",
                    "default": 1,
                    "minimum": 1,
                    "maximum": 3,
                    "description": "同一子任务内的沟通轮次（1..3，默认 1；PROGRESS_ONLY 不受轮次限制）",
                },
                "action": {
                    "type": "string",
                    "enum": ["NEW_TASK", "LOCAL_REPORT", "PROGRESS_ONLY", "FOLLOWUP"],
                    "default": "LOCAL_REPORT",
                    "description": "消息动作类型：NEW_TASK（新子任务）/ LOCAL_REPORT（本地执行结果回传）/ PROGRESS_ONLY（纯进度同步）/ FOLLOWUP（补充事实）",
                },
                "summary": {
                    "type": "string",
                    "description": "一句话增量摘要（只写本次新变化，不重复前文已知背景）",
                },
                "delta_details": {
                    "type": "string",
                    "description": "本次新增的本地事实、原始命令输出、报错信息或需 Gemini 判断的点（超 1800 字自动转存 Drive 文件）",
                },
                "input_files": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "本次新增上传到专属 inbox 的本地文件路径列表（自动拦截 .env/密钥）",
                },
                "send_email": {
                    "type": "boolean",
                    "default": True,
                    "description": "是否同时发送带 [AG-PAIR:<PAIR_ID>] 标签的轻量增量邮件（默认 true）",
                },
            },
            "required": ["pair_id", "summary", "delta_details"],
        },
    },
    {
        "name": "bridge_accept_result",
        "description": "子任务产物已按 Gemini 要求落地并验证完成后，在专属日志末尾追加 ACCEPTED 正式结案。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "pair_id": {"type": "string"},
                "task_id": {"type": "string"},
                "round_num": {"type": "integer", "minimum": 1, "maximum": 3},
                "summary": {"type": "string", "description": "简明增量结案说明"},
            },
            "required": ["pair_id", "task_id", "round_num", "summary"],
        },
    },
    {
        "name": "bridge_finalize_gemini_wins",
        "description": (
            "同一子任务沟通达 3 轮上限仍有分歧时，按 v2 规则以云端 Gemini 最终方案为准落地执行，"
            "在专属日志末尾追加 RESOLVED_GEMINI_WINS 正式关闭该子任务，并留档本地环境备注。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "pair_id": {"type": "string"},
                "task_id": {"type": "string"},
                "round_num": {"type": "integer", "minimum": 1, "maximum": 3, "default": 3},
                "gemini_final_decision": {
                    "type": "string",
                    "description": "云端 Gemini 最终拍板并已由本地落地执行的方案摘要",
                },
                "local_notes": {
                    "type": "string",
                    "description": "本地执行时的环境备注或原分歧留档（无则写 NONE）",
                },
            },
            "required": ["pair_id", "task_id", "gemini_final_decision", "local_notes"],
        },
    },
    {
        "name": "bridge_get_task_history",
        "description": "读取指定 pair_id 专属只增不减协作日志中的全部历史记录（可按 task_id 过滤，或省略 task_id 查看整个会话历史）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "pair_id": {"type": "string"},
                "task_id": {"type": "string", "description": "可选，过滤特定 Task-ID"},
            },
            "required": ["pair_id"],
        },
    },
]


def get_client() -> GoogleBridgeClient:
    base = Path(__file__).resolve().parent
    return GoogleBridgeClient(
        sessions_dir=os.environ.get("BRIDGE_SESSIONS_DIR", str(base / "sessions")),
        credentials_path=os.environ.get("BRIDGE_CREDENTIALS_PATH", str(base / "credentials.json")),
        token_path=os.environ.get("BRIDGE_TOKEN_PATH", str(base / "token.json")),
        target_email=os.environ.get("BRIDGE_TARGET_EMAIL", "").strip(),
    )


def handle_tool_call(name: str, args: Dict[str, Any], client: GoogleBridgeClient) -> Dict[str, Any]:
    if name == "bridge_create_session":
        res = client.create_session(
            project_name=args["project_name"],
            workspace_path=args["workspace_path"],
            project_overview=args["project_overview"],
            local_only_capabilities=args["local_only_capabilities"],
            current_objective=args["current_objective"],
            context_files=args.get("context_files") or [],
            include_tree_depth=int(args.get("include_tree_depth", 2)),
        )
        return {
            "status": "ok",
            "pair_id": res["pair_id"],
            "email_tag": res["email_tag"],
            "session_folder_url": res["session_folder_url"],
            "log_doc_url": res["log_doc_url"],
            "local_handoff_prompt_path": res["local_handoff_prompt_path"],
            "uploaded_context_files": res["uploaded_context_files"],
            "paste_to_gemini_prompt": res["paste_to_gemini_prompt"],
            "next_step_for_user": (
                f"1) 新建 1 个云端 Gemini 对话，粘贴上方开机提示词（本地已同步保存至 {res['local_handoff_prompt_path']}）建立 1:1 绑定（Gemini 会自动拍板开干，不再因常规偏好停下来反问）；"
                "2) 将本 Antigravity 对话切到低配模型（如 Hydrogen）并回一句「开始自动盯盘」，本端即自动挂起定时巡检、自动按 Playbook 执行并回传，仅遇到重大决策（NEED_USER_DECISION）时才主动找你拍板。"
            ),
        }

    if name == "bridge_list_sessions":
        sessions = client.list_sessions()
        return {"status": "ok", "count": len(sessions), "sessions": sessions}

    if name == "bridge_get_session":
        cfg = client.load_session(args["pair_id"])
        return {"status": "ok", "session": cfg}

    if name == "bridge_send_update":
        pair_id = args["pair_id"]
        task_id = (args.get("task_id") or "").strip() or generate_task_id()
        round_num = int(args.get("round_num", 1))
        action = (args.get("action") or "LOCAL_REPORT").upper()
        summary = args["summary"]
        delta_details = args["delta_details"]
        input_files = args.get("input_files") or []
        send_email = bool(args.get("send_email", True))

        doc_text = client.read_doc_text(pair_id)
        all_entries = parse_entries(doc_text)
        check = validate_update(all_entries, task_id, round_num, action, summary, delta_details)
        if not check["ok"]:
            return {"status": "blocked", **check}

        seq = next_seq(all_entries)
        uploaded = client.upload_files_to_inbox(pair_id, task_id, seq, input_files)

        offloaded_file = None
        if len(delta_details) > EMAIL_INLINE_LIMIT:
            offloaded_file = client.upload_text_to_inbox(
                pair_id, task_id, seq, f"delta_seq_{seq:02d}.md", delta_details
            )
            uploaded.append(offloaded_file)
            delta_for_email = (
                delta_details[:EMAIL_EXCERPT_LIMIT].rstrip()
                + f"\n...（原文共 {len(delta_details)} 字，完整版已自动转存 Drive 文件 {offloaded_file['name']}）"
            )
            delta_for_doc = delta_for_email
        else:
            delta_for_email = delta_details
            delta_for_doc = delta_details

        artifacts_str = (
            ", ".join(f"{u['name']} ({u.get('url', '')})" for u in uploaded) if uploaded else "NONE"
        )
        entry_status = "PROGRESS" if action == "PROGRESS_ONLY" else "PENDING"
        entry = BridgeEntry(
            pair_id=pair_id,
            seq=seq,
            task_id=task_id,
            round_num=round_num,
            max_rounds=MAX_ROUNDS,
            actor="ANTIGRAVITY_RUNNER",
            action=action,
            status=entry_status,
            timestamp=utc_now_iso(),
            artifacts=artifacts_str,
            summary=summary,
            delta_details=delta_for_doc,
        )
        client.append_doc_entry(pair_id, entry)

        email_res = None
        if send_email:
            email_res = client.send_incremental_email(
                pair_id=pair_id,
                seq=seq,
                task_id=task_id,
                round_num=round_num,
                action=action,
                summary=summary,
                delta_excerpt=delta_for_email,
                uploaded_files=uploaded,
                offloaded_file=offloaded_file,
            )

        return {
            "status": "sent",
            "pair_id": pair_id,
            "seq": seq,
            "task_id": task_id,
            "round": f"{round_num}/{MAX_ROUNDS}",
            "action": action,
            "uploaded_files": uploaded,
            "auto_offloaded_to_drive": offloaded_file is not None,
            "email": email_res,
        }

    if name == "bridge_check_updates":
        pair_id = args["pair_id"]
        task_id = (args.get("task_id") or "").strip() or None
        since_seq = int(args.get("since_seq", 0))
        download_outbox = bool(args.get("download_outbox", True))
        include_emails = bool(args.get("include_emails", True))

        doc_text = client.read_doc_text(pair_id)
        entries = parse_entries(doc_text, task_id=task_id)
        # Track by deterministic physical entry_index so reused Seq numbers from Gemini never get missed
        gemini_entries = [e for e in entries if is_gemini_actor(e.actor) and e.entry_index > since_seq]
        recent_emails = client.fetch_pair_emails(pair_id, max_results=5) if include_emails else []
        raw_tail = doc_text[-2000:] if len(doc_text) > 2000 else doc_text

        if not gemini_entries:
            return {
                "status": "idle",
                "pair_id": pair_id,
                "latest_entry_index": max((e.entry_index for e in entries), default=0),
                "latest_seq": max((e.seq for e in entries), default=0),
                "message": "暂无云端 Gemini 的新结构化指令（它可能仍在自主工作或无需本地介入）；可查看下方 recent_emails 与 raw_doc_tail 核实。",
                "recent_emails": recent_emails,
                "raw_doc_tail": raw_tail,
            }

        latest = gemini_entries[-1]
        act = latest.action or latest.status
        is_progress_only = act == "PROGRESS_ONLY" or latest.status == "PROGRESS"
        needs_download = download_outbox and not is_progress_only

        downloaded: List[str] = []
        download_errors: List[Dict[str, str]] = []
        if needs_download:
            local_dir = args.get("local_download_dir")
            if not local_dir:
                try:
                    ws = client.load_session(pair_id).get("workspace_path", "")
                except Exception:
                    ws = ""
                base_dir = Path(ws) if ws else Path(".")
                local_dir = str(
                    base_dir
                    / ".gemini_bridge"
                    / "artifacts"
                    / pair_id
                    / latest.task_id
                    / f"entry_{latest.entry_index:02d}"
                )
            artifact_hints = f"{latest.artifacts}\n{latest.delta_details}"
            try:
                dl_res = client.download_outbox_artifacts(
                    pair_id,
                    latest.task_id,
                    latest.seq,
                    latest.round_num,
                    local_dir,
                    artifact_hints=artifact_hints,
                )
                if isinstance(dl_res, dict):
                    downloaded = dl_res.get("downloaded", [])
                    download_errors = dl_res.get("errors", [])
                else:
                    downloaded = list(dl_res)
            except Exception as dl_exc:
                download_errors = [{"target": "download_outbox_artifacts", "error": str(dl_exc)}]

        if is_progress_only:
            result_status = "progress_only"
            hint = "云端 Gemini 发来阶段进度汇报（PROGRESS_ONLY），无需本地执行任何操作，静默等待下一轮即可。"
        elif act == "NEED_USER_DECISION" or latest.status == "NEED_USER_DECISION":
            result_status = "need_user_decision"
            hint = (
                "云端 Gemini 遇到重大决策项（NEED_USER_DECISION）。请立即把问题背景、备选方案与 Gemini 的推荐意见清晰转述给用户拍板，"
                "拿到用户决定后通过 bridge_send_update(action='FOLLOWUP') 增量回传给 Gemini 继续推进。"
            )
        elif act == "NEED_LOCAL" or latest.status == "NEED_LOCAL":
            result_status = "need_local"
            hint = (
                "云端 Gemini 请求本地协助（NEED_LOCAL）。请严格按下载的 LOCAL_PLAYBOOK.md / Delta_Details 执行本地动作，"
                "不要擅自修改架构；执行完毕后把原始命令输出/产物通过 bridge_send_update(action='LOCAL_REPORT') 增量回传给 Gemini 验收。"
            )
        elif act == "FINAL_DECISION" or latest.status == "FINAL_DECISION" or latest.round_num >= MAX_ROUNDS:
            result_status = "final_decision"
            hint = (
                "云端 Gemini 已给出最终裁决（或已达 3/3 最终轮）。按 v2 规则以 Gemini 方案为准落地执行，"
                "完成后调用 bridge_finalize_gemini_wins（或无分歧时调用 bridge_accept_result）结案。"
            )
        else:
            result_status = "done"
            hint = (
                "云端 Gemini 已交付本轮产物（DONE）。请按其说明落盘并按需执行本地验证；"
                "若全部完成请调用 bridge_accept_result 结案；若发现明确的本地环境报错且未满 3 轮，请一次性整理原始报错通过 bridge_send_update 回传。"
            )

        return {
            "status": result_status,
            "pair_id": pair_id,
            "latest_entry_index": latest.entry_index,
            "latest_gemini_entry": asdict(latest),
            "new_gemini_entries_count": len(gemini_entries),
            "downloaded_files": downloaded,
            "download_errors": download_errors,
            "next_step_hint": hint,
            "recent_emails": recent_emails,
            "raw_doc_tail": raw_tail,
        }

    if name == "bridge_accept_result":
        pair_id = args["pair_id"]
        doc_text = client.read_doc_text(pair_id)
        seq = next_seq(parse_entries(doc_text))
        entry = BridgeEntry(
            pair_id=pair_id,
            seq=seq,
            task_id=args["task_id"],
            round_num=int(args["round_num"]),
            max_rounds=MAX_ROUNDS,
            actor="ANTIGRAVITY_RUNNER",
            action="ACCEPT",
            status="ACCEPTED",
            timestamp=utc_now_iso(),
            artifacts="NONE",
            summary=args["summary"],
            delta_details="云端交付已落地完成，本子任务正式结案。",
        )
        client.append_doc_entry(pair_id, entry)
        return {"status": "accepted", "pair_id": pair_id, "entry": asdict(entry)}

    if name == "bridge_finalize_gemini_wins":
        pair_id = args["pair_id"]
        doc_text = client.read_doc_text(pair_id)
        seq = next_seq(parse_entries(doc_text))
        entry = BridgeEntry(
            pair_id=pair_id,
            seq=seq,
            task_id=args["task_id"],
            round_num=int(args.get("round_num", MAX_ROUNDS)),
            max_rounds=MAX_ROUNDS,
            actor="ANTIGRAVITY_RUNNER",
            action="FINALIZE_GEMINI_WINS",
            status="RESOLVED_GEMINI_WINS",
            timestamp=utc_now_iso(),
            artifacts="NONE",
            summary=args["gemini_final_decision"],
            delta_details=f"【以云端 Gemini 最终裁决为准落盘结案｜本地备注】\n{args['local_notes']}",
        )
        client.append_doc_entry(pair_id, entry)
        return {"status": "resolved_gemini_wins", "pair_id": pair_id, "entry": asdict(entry)}

    if name == "bridge_get_task_history":
        pair_id = args["pair_id"]
        task_id = (args.get("task_id") or "").strip() or None
        doc_text = client.read_doc_text(pair_id)
        entries = parse_entries(doc_text, task_id=task_id)
        return {
            "status": "ok",
            "pair_id": pair_id,
            "count": len(entries),
            "entries": [asdict(e) for e in entries],
            "raw_doc_tail": doc_text[-2000:] if len(doc_text) > 2000 else doc_text,
        }

    raise ValueError(f"Unknown tool: {name}")


def process_jsonrpc_message(msg: Dict[str, Any], client: GoogleBridgeClient) -> Dict[str, Any] | None:
    method = msg.get("method")
    req_id = msg.get("id")

    if method == "notifications/initialized":
        return None
    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}
    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": SERVER_INFO,
            },
        }
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        params = msg.get("params", {})
        try:
            res = handle_tool_call(params["name"], params.get("arguments", {}), client)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False, indent=2)}],
                    "isError": False,
                },
            }
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [
                        {"type": "text", "text": json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False)}
                    ],
                    "isError": True,
                },
            }
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def main() -> None:
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    client = get_client()
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        resp = process_jsonrpc_message(msg, client)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
