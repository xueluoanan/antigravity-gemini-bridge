import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bridge_core import (
    BridgeEntry,
    EMAIL_INLINE_LIMIT,
    MAX_ROUNDS,
    SCOPES,
    assert_safe_upload_paths,
    build_doc_header,
    build_sanitized_project_tree,
    email_tag_for_pair,
    extract_drive_file_ids,
    generate_pair_id,
    is_gemini_actor,
    is_sensitive_path,
    parse_entries,
    render_handoff_prompt,
    sanitize_filename,
    validate_update,
)
from mcp_server import process_jsonrpc_message


class FakeBridgeClientV2:
    """In-memory fake GoogleBridgeClient simulating multiple 1:1 isolated sessions."""

    def __init__(self, sessions_dir: Path):
        self.sessions_dir = sessions_dir
        self.sessions = {}
        self.docs = {}
        self.emails = []
        self.uploads = []
        self.offloads = []

    def create_session(
        self,
        *,
        project_name,
        workspace_path,
        project_overview,
        local_only_capabilities,
        current_objective,
        context_files=None,
        include_tree_depth=2,
    ):
        assert_safe_upload_paths(list(context_files or []))
        pair_id = generate_pair_id()
        tag = email_tag_for_pair(pair_id)
        folder_url = f"https://drive.google.com/drive/folders/{pair_id}"
        doc_url = f"https://docs.google.com/document/d/doc-{pair_id}/edit"
        doc_name = f"协作日志-{pair_id}"
        self.docs[pair_id] = build_doc_header(pair_id, project_name, workspace_path, tag)
        uploaded_ctx = [
            {"id": f"ctx-{i}", "name": Path(p).name, "url": f"https://drive.google.com/file/d/ctx-{i}"}
            for i, p in enumerate(context_files or [])
        ]
        handoff = render_handoff_prompt(
            pair_id=pair_id,
            email_tag=tag,
            project_name=project_name,
            workspace_path=workspace_path,
            session_folder_url=folder_url,
            log_doc_name=doc_name,
            log_doc_url=doc_url,
            project_overview=project_overview,
            local_only_capabilities=local_only_capabilities,
            current_objective=current_objective,
            uploaded_context_files=uploaded_ctx,
            target_email="developer@example.com",
        )
        local_handoff = self.sessions_dir / f"{pair_id}_HANDOFF_PROMPT.md"
        local_handoff.write_text(handoff, encoding="utf-8")
        cfg = {
            "version": 2,
            "pair_id": pair_id,
            "email_tag": tag,
            "project_name": project_name,
            "workspace_path": workspace_path,
            "session_folder_url": folder_url,
            "log_doc_name": doc_name,
            "log_doc_url": doc_url,
            "uploaded_context_files": uploaded_ctx,
            "local_handoff_prompt_path": str(local_handoff),
            "paste_to_gemini_prompt": handoff,
        }
        self.sessions[pair_id] = cfg
        return cfg

    def list_sessions(self):
        return [
            {"pair_id": k, "project_name": v["project_name"], "email_tag": v["email_tag"]}
            for k, v in self.sessions.items()
        ]

    def load_session(self, pair_id):
        if pair_id not in self.sessions:
            raise FileNotFoundError(f"session not found: {pair_id}")
        return self.sessions[pair_id]

    def read_doc_text(self, pair_id):
        return self.docs[pair_id]

    def append_doc_entry(self, pair_id, entry: BridgeEntry):
        self.docs[pair_id] += entry.format_block()

    def upload_files_to_inbox(self, pair_id, task_id, seq, local_paths):
        assert_safe_upload_paths(local_paths)
        self.uploads.append((pair_id, task_id, seq, list(local_paths)))
        return [
            {"id": f"f-{i}", "name": Path(p).name, "url": f"https://drive.google.com/file/d/{pair_id}-{i}"}
            for i, p in enumerate(local_paths)
        ]

    def upload_text_to_inbox(self, pair_id, task_id, seq, filename, content):
        self.offloads.append((pair_id, task_id, seq, filename, len(content)))
        return {"id": "off-1", "name": filename, "url": f"https://drive.google.com/file/d/{pair_id}-{filename}"}

    def send_incremental_email(
        self,
        *,
        pair_id,
        seq,
        task_id,
        round_num,
        action,
        summary,
        delta_excerpt,
        uploaded_files,
        offloaded_file=None,
    ):
        tag = self.sessions[pair_id]["email_tag"]
        subject = f"{tag} #{seq:02d} {action} | {summary[:50]}"
        rec = {
            "pair_id": pair_id,
            "seq": seq,
            "subject": subject,
            "delta_excerpt": delta_excerpt,
            "offloaded": offloaded_file is not None,
        }
        self.emails.append(rec)
        return {"message_id": f"m-{len(self.emails)}", "subject": subject, "to": "developer@example.com"}

    def fetch_pair_emails(self, pair_id, max_results=5):
        return [
            {"id": f"e-{i}", "subject": e["subject"], "snippet": e["delta_excerpt"][:80]}
            for i, e in enumerate(self.emails)
            if e["pair_id"] == pair_id
        ][-max_results:]

    def download_outbox_artifacts(self, pair_id, task_id, seq, round_num, local_dir, artifact_hints=""):
        self.last_download_dir = local_dir
        self.last_artifact_hints = artifact_hints
        return {"downloaded": [f"{local_dir}/LOCAL_PLAYBOOK.md", f"{local_dir}/deliverable.py"], "errors": []}


class TestBridgeV2(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_timestamp_pair_id_deterministic_and_unique(self):
        fixed1 = generate_pair_id(now_ns=1_796_090_000_123_456_789)
        fixed2 = generate_pair_id(now_ns=1_796_090_000_123_456_789)
        self.assertEqual(fixed1, fixed2)
        self.assertRegex(fixed1, r"^PAIR-\d{8}-\d{6}-[0-9A-Z]{4}$")

        # Rapid sequential generation must never collide
        ids = {generate_pair_id() for _ in range(20)}
        self.assertEqual(len(ids), 20)

    def test_sensitive_file_guardrail_blocks_secrets_and_allows_examples(self):
        blocked_cases = [
            ".env",
            ".env.local",
            ".env.production",
            ".dev.vars",
            "credentials.json",
            "client_secret_12345.apps.googleusercontent.com.json",
            "token.json",
            "my-service-account.json",
            "prod.pem",
            "private.key",
            "id_rsa",
        ]
        for name in blocked_cases:
            self.assertTrue(is_sensitive_path(name), f"should block {name}")
            with self.assertRaises(ValueError):
                assert_safe_upload_paths([f"C:/proj/{name}"])

        allowed_cases = [
            ".env.example",
            ".dev.vars.example",
            "README.md",
            "AGENTS.md",
            "id_rsa.pub",
            "antigravity_mcp_config.example.json",
        ]
        for name in allowed_cases:
            self.assertFalse(is_sensitive_path(name), f"should allow {name}")
        assert_safe_upload_paths(allowed_cases)

    def test_sanitized_project_tree_skips_noise_and_secrets(self):
        (self.tmp_path / "src").mkdir()
        (self.tmp_path / "src" / "app.ts").write_text("export {}", encoding="utf-8")
        (self.tmp_path / "node_modules").mkdir()
        (self.tmp_path / "node_modules" / "pkg.js").write_text("", encoding="utf-8")
        (self.tmp_path / ".env").write_text("SECRET=1", encoding="utf-8")
        (self.tmp_path / ".env.example").write_text("SECRET=", encoding="utf-8")

        tree = build_sanitized_project_tree(self.tmp_path, max_depth=2)
        self.assertIn("src/", tree)
        self.assertIn("app.ts", tree)
        self.assertIn(".env.example", tree)
        self.assertNotIn("node_modules", tree)
        self.assertNotIn("├── .env\n", tree)
        self.assertNotIn("└── .env\n", tree)

    def test_forgiving_parser_tolerates_markdown_and_chinese_colons(self):
        messy_doc = """
        **=== BRIDGE_ENTRY_START ===**
        - **Pair-ID**：PAIR-20261201-101830-00AA
        - **Seq**: #02
        - **Task-ID**：TASK-01
        - **Round**：2 / 3
        - **Actor**: gemini
        - **Action**: need_local
        - **Status**: NEED_LOCAL
        - **Timestamp**: 2026-12-01T02:20:00Z
        - **Artifacts**: LOCAL_PLAYBOOK.md
        - **Summary**：需要本地跑一次 npm test
        - **Delta_Details**：请按 Playbook 运行测试并回传失败日志
        **=== BRIDGE_ENTRY_END ===**
        """
        entries = parse_entries(messy_doc)
        self.assertEqual(len(entries), 1)
        e = entries[0]
        self.assertEqual(e.pair_id, "PAIR-20261201-101830-00AA")
        self.assertEqual(e.seq, 2)
        self.assertEqual(e.task_id, "TASK-01")
        self.assertEqual(e.round_num, 2)
        self.assertEqual(e.actor, "GEMINI")
        self.assertEqual(e.action, "NEED_LOCAL")
        self.assertEqual(e.status, "NEED_LOCAL")
        self.assertIn("npm test", e.summary)

    def test_two_sessions_isolated_and_gemini_driven_lifecycle(self):
        client = FakeBridgeClientV2(self.tmp_path)
        doc_file = self.tmp_path / "README.md"
        doc_file.write_text("# Demo Project", encoding="utf-8")

        # Create two isolated 1:1 sessions
        def call(tool_name, arguments, req_id=1):
            resp = process_jsonrpc_message(
                {"jsonrpc": "2.0", "id": req_id, "method": "tools/call", "params": {"name": tool_name, "arguments": arguments}},
                client,
            )
            return resp["result"]["isError"], json.loads(resp["result"]["content"][0]["text"])

        err, s1 = call(
            "bridge_create_session",
            {
                "project_name": "DemoWebApp",
                "workspace_path": str(self.tmp_path),
                "project_overview": "Frontend & API workspace",
                "local_only_capabilities": "wrangler dev / npm test",
                "current_objective": "Refactor exporter module",
                "context_files": [str(doc_file)],
            },
            1,
        )
        self.assertFalse(err)
        pair_a = s1["pair_id"]
        self.assertIn(pair_a, s1["paste_to_gemini_prompt"])
        self.assertIn("总大脑", s1["paste_to_gemini_prompt"])
        self.assertIn("NEED_USER_DECISION", s1["paste_to_gemini_prompt"])
        self.assertIn("默认全权拍板", s1["paste_to_gemini_prompt"])
        self.assertTrue(Path(s1["local_handoff_prompt_path"]).is_file())

        err, s2 = call(
            "bridge_create_session",
            {
                "project_name": "DemoPipeline",
                "workspace_path": str(self.tmp_path),
                "project_overview": "Batch data pipeline",
                "local_only_capabilities": "local GPU CLI script",
                "current_objective": "Optimize batch worker",
            },
            2,
        )
        self.assertFalse(err)
        pair_b = s2["pair_id"]
        self.assertNotEqual(pair_a, pair_b)
        self.assertNotEqual(s1["email_tag"], s2["email_tag"])

        # Attempting to upload .env in bridge_send_update must be hard-blocked
        env_file = self.tmp_path / ".env"
        env_file.write_text("API_KEY=secret", encoding="utf-8")
        err, blocked_env = call(
            "bridge_send_update",
            {
                "pair_id": pair_a,
                "task_id": "TASK-A1",
                "action": "LOCAL_REPORT",
                "summary": "尝试传 env",
                "delta_details": "测试拦截",
                "input_files": [str(env_file)],
            },
            3,
        )
        self.assertTrue(err)
        self.assertIn("安全硬拦截", blocked_env["error"])

        # Long delta_details auto-offloads to Drive to keep email short
        long_text = "详细日志行\n" * 600
        self.assertGreater(len(long_text), EMAIL_INLINE_LIMIT)
        err, sent_long = call(
            "bridge_send_update",
            {
                "pair_id": pair_a,
                "task_id": "TASK-A1",
                "round_num": 1,
                "action": "LOCAL_REPORT",
                "summary": "本地测试跑完，附长日志",
                "delta_details": long_text,
            },
            4,
        )
        self.assertFalse(err)
        self.assertTrue(sent_long["auto_offloaded_to_drive"])
        self.assertEqual(len(client.offloads), 1)
        self.assertLess(len(client.emails[-1]["delta_excerpt"]), 900)
        self.assertIn(s1["email_tag"], client.emails[-1]["subject"])

        # Session B must remain completely idle (zero leakage from Session A)
        err, check_b = call("bridge_check_updates", {"pair_id": pair_b}, 5)
        self.assertFalse(err)
        self.assertEqual(check_b["status"], "idle")
        self.assertEqual(len(check_b["recent_emails"]), 0)

        # Gemini posts a PROGRESS_ONLY update to Session A (should not trigger local execution)
        client.append_doc_entry(
            pair_a,
            BridgeEntry(
                pair_id=pair_a,
                seq=2,
                task_id="TASK-A1",
                round_num=1,
                max_rounds=MAX_ROUNDS,
                actor="GEMINI",
                action="PROGRESS_ONLY",
                status="PROGRESS",
                timestamp="2026-12-01T02:25:00Z",
                artifacts="NONE",
                summary="正在深度分析日志，暂无需本地操作",
                delta_details="预计 20 分钟后出补丁",
            ),
        )
        err, chk_prog = call("bridge_check_updates", {"pair_id": pair_a, "since_seq": 1}, 6)
        self.assertFalse(err)
        self.assertEqual(chk_prog["status"], "progress_only")
        self.assertEqual(chk_prog["downloaded_files"], [])

        # Gemini posts NEED_LOCAL with Playbook
        client.append_doc_entry(
            pair_a,
            BridgeEntry(
                pair_id=pair_a,
                seq=3,
                task_id="TASK-A1",
                round_num=2,
                max_rounds=MAX_ROUNDS,
                actor="GEMINI",
                action="NEED_LOCAL",
                status="NEED_LOCAL",
                timestamp="2026-12-01T02:45:00Z",
                artifacts="LOCAL_PLAYBOOK.md, deliverable.py",
                summary="请按 Playbook 替换文件并执行 npm test",
                delta_details="详见 outbox 里的 LOCAL_PLAYBOOK.md",
            ),
        )
        err, chk_local = call("bridge_check_updates", {"pair_id": pair_a, "since_seq": 2}, 7)
        self.assertFalse(err)
        self.assertEqual(chk_local["status"], "need_local")
        self.assertEqual(len(chk_local["downloaded_files"]), 2)

        # Gemini escalates a major decision via NEED_USER_DECISION
        client.append_doc_entry(
            pair_a,
            BridgeEntry(
                pair_id=pair_a,
                seq=4,
                task_id="TASK-A1",
                round_num=2,
                max_rounds=MAX_ROUNDS,
                actor="GEMINI",
                action="NEED_USER_DECISION",
                status="NEED_USER_DECISION",
                timestamp="2026-12-01T02:50:00Z",
                artifacts="NONE",
                summary="是否切换到付费高配云端队列（涉及额外付费额度）",
                delta_details="选项 A：保持当前免费调度（推荐，0 费用）；选项 B：升级付费队列",
            ),
        )
        err, chk_user = call("bridge_check_updates", {"pair_id": pair_a, "since_seq": 3}, 70)
        self.assertFalse(err)
        self.assertEqual(chk_user["status"], "need_user_decision")
        self.assertIn("转述给用户", chk_user["next_step_hint"])

        # Round 4 must be blocked and point to CALL_BRIDGE_FINALIZE_GEMINI_WINS
        r4 = validate_update(parse_entries(client.read_doc_text(pair_a)), "TASK-A1", 4, "FOLLOWUP", "s", "d")
        self.assertFalse(r4["ok"])
        self.assertEqual(r4["action_required"], "CALL_BRIDGE_FINALIZE_GEMINI_WINS")

        # Finalize with Gemini winning
        err, fin = call(
            "bridge_finalize_gemini_wins",
            {
                "pair_id": pair_a,
                "task_id": "TASK-A1",
                "round_num": 3,
                "gemini_final_decision": "按云端 Gemini 第 3 轮最终导出方案落地",
                "local_notes": "本地单测已全部通过，原命名分歧已按 Gemini 方案统一",
            },
            8,
        )
        self.assertFalse(err)
        self.assertEqual(fin["status"], "resolved_gemini_wins")
        entries_a = parse_entries(client.read_doc_text(pair_a), "TASK-A1")
        self.assertEqual(entries_a[-1].status, "RESOLVED_GEMINI_WINS")

        # Closed task rejects further non-progress updates
        err, after_close = call(
            "bridge_send_update",
            {
                "pair_id": pair_a,
                "task_id": "TASK-A1",
                "round_num": 3,
                "action": "FOLLOWUP",
                "summary": "已关任务再发",
                "delta_details": "应被拦",
            },
            9,
        )
        self.assertFalse(err)
        self.assertEqual(after_close["status"], "blocked")

    def test_mcp_initialize_ping_and_tools_list(self):
        client = FakeBridgeClientV2(self.tmp_path)
        init_resp = process_jsonrpc_message({"jsonrpc": "2.0", "id": 1, "method": "initialize"}, client)
        self.assertEqual(init_resp["result"]["serverInfo"]["version"], "2.0.0")
        ping_resp = process_jsonrpc_message({"jsonrpc": "2.0", "id": 2, "method": "ping"}, client)
        self.assertEqual(ping_resp["result"], {})
        list_resp = process_jsonrpc_message({"jsonrpc": "2.0", "id": 3, "method": "tools/list"}, client)
        names = [t["name"] for t in list_resp["result"]["tools"]]
        self.assertEqual(
            names,
            [
                "bridge_create_session",
                "bridge_list_sessions",
                "bridge_get_session",
                "bridge_check_updates",
                "bridge_send_update",
                "bridge_accept_result",
                "bridge_finalize_gemini_wins",
                "bridge_get_task_history",
            ],
        )

    def test_robustness_fixes_scopes_urls_duplicate_seq_and_workspace_download(self):
        # 1. SCOPES must include drive.readonly so cloud-created files never 403/404
        self.assertIn("https://www.googleapis.com/auth/drive.readonly", SCOPES)
        self.assertIn("https://www.googleapis.com/auth/drive.file", SCOPES)

        # 2. Drive/Docs URL extraction & deduplication
        text = (
            "CG_SPEC.json (https://drive.google.com/file/d/1DemoDriveFileId00000000000001/view), "
            "LOCAL_PLAYBOOK.md (https://docs.google.com/document/d/1DemoGoogleDocId00000000000002/edit), "
            "dup https://drive.google.com/file/d/1DemoDriveFileId00000000000001/view?usp=drivesdk"
        )
        ids = extract_drive_file_ids(text)
        self.assertEqual(
            ids,
            ["1DemoDriveFileId00000000000001", "1DemoGoogleDocId00000000000002"],
        )

        # 3. Filename sanitization & forgiving Gemini actor check
        self.assertEqual(sanitize_filename('Round 3: build/output?.md'), "Round 3_ build_output_.md")
        self.assertTrue(is_gemini_actor("GEMINI"))
        self.assertTrue(is_gemini_actor("Cloud Gemini Pro"))
        self.assertFalse(is_gemini_actor("ANTIGRAVITY_RUNNER"))

        # 4. Reused Seq number (regression test for reused seq numbers) must still be caught via entry_index
        client = FakeBridgeClientV2(self.tmp_path)
        ws_dir = self.tmp_path / "my_workspace"
        ws_dir.mkdir()
        resp = process_jsonrpc_message(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "bridge_create_session",
                    "arguments": {
                        "project_name": "Demo",
                        "workspace_path": str(ws_dir),
                        "project_overview": "o",
                        "local_only_capabilities": "c",
                        "current_objective": "g",
                    },
                },
            },
            client,
        )
        pair_id = json.loads(resp["result"]["content"][0]["text"])["pair_id"]
        # Entry 1: GEMINI seq=1; Entry 2: LOCAL seq=2; Entry 3: Cloud Gemini REUSES seq=2!
        client.append_doc_entry(
            pair_id,
            BridgeEntry(pair_id=pair_id, seq=1, task_id="T1", round_num=1, max_rounds=3, actor="GEMINI", action="PROGRESS_ONLY", status="PROGRESS", timestamp="t1", artifacts="NONE", summary="s1", delta_details="d1"),
        )
        client.append_doc_entry(
            pair_id,
            BridgeEntry(pair_id=pair_id, seq=2, task_id="T1", round_num=1, max_rounds=3, actor="ANTIGRAVITY_RUNNER", action="LOCAL_REPORT", status="PENDING", timestamp="t2", artifacts="NONE", summary="s2", delta_details="d2"),
        )
        client.append_doc_entry(
            pair_id,
            BridgeEntry(pair_id=pair_id, seq=2, task_id="T1", round_num=1, max_rounds=3, actor="Cloud Gemini", action="NEED_LOCAL", status="NEED_LOCAL", timestamp="t3", artifacts="https://drive.google.com/file/d/1DemoDriveFileId00000000000001/view", summary="s3", delta_details="d3"),
        )
        chk_resp = process_jsonrpc_message(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "bridge_check_updates", "arguments": {"pair_id": pair_id, "since_seq": 2}},
            },
            client,
        )
        chk = json.loads(chk_resp["result"]["content"][0]["text"])
        self.assertEqual(chk["status"], "need_local")
        self.assertEqual(chk["latest_entry_index"], 3)
        self.assertTrue(str(client.last_download_dir).startswith(str(ws_dir)))
        self.assertIn("1DemoDriveFileId00000000000001", client.last_artifact_hints)
        self.assertEqual(chk["download_errors"], [])


if __name__ == "__main__":
    unittest.main()
