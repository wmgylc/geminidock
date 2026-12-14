#!/usr/bin/env python3
"""Minimal stdio MCP server for gemini-app-run (zero third-party dependencies, Python 3.9+)."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
_DEFAULT_BIN = SCRIPT_DIR / "gemini-app-run"
CLI_BIN = Path(os.environ.get("GEMINI_APP_RUN_BIN") or (str(_DEFAULT_BIN) if _DEFAULT_BIN.exists() else (shutil.which("gemini-app-run") or str(_DEFAULT_BIN))))
STATE_DIR = Path(os.environ.get("GEMINI_APP_RUN_STATE_DIR", "/tmp/gemini-app-run-state"))
MCP_CONV_PREFIX = "[MCP]"
MAX_CONV_TITLE_CHARS = 28
AUTO_CLEANUP_INTERVAL_SEC = 3600.0

_STANDARD_PATHS = [
    "/opt/homebrew/bin",
    "/opt/homebrew/sbin",
    "/usr/local/bin",
    str(Path.home() / ".local" / "bin"),
    "/usr/bin",
    "/bin",
    "/usr/sbin",
    "/sbin",
]


def _subprocess_env() -> dict[str, str]:
    env = os.environ.copy()
    cur = [p for p in env.get("PATH", "").split(":") if p]
    for p in _STANDARD_PATHS:
        if p not in cur:
            cur.append(p)
    env["PATH"] = ":".join(cur)
    return env

SERVER_INFO = {"name": "gemini-app", "version": "1.0.0"}
PROTOCOL_VERSION = "2024-11-05"

TOOLS = [
    {
        "name": "dispatch",
        "description": "向本机 Gemini App 任务模式派发一件新任务并等待 result.md 完成。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "dir": {"type": "string", "description": "目标项目文件夹绝对路径"},
                "brief_text": {"type": "string", "description": "任务书正文内容"},
                "title": {"type": "string", "description": "可选对话标题（自动确保以 [MCP] 开头）"},
                "timeout": {"type": "number", "description": "超时时间（分钟），默认 15", "default": 15},
            },
            "required": ["dir", "brief_text"],
        },
    },
    {
        "name": "followup",
        "description": "在已有 Gemini App 对话（conv_id）中继续追问并等待结果。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "conv_id": {"type": "string", "description": "要追问的会话 ID"},
                "dir": {"type": "string", "description": "目标项目文件夹绝对路径"},
                "text": {"type": "string", "description": "追问内容"},
                "timeout": {"type": "number", "description": "超时时间（分钟），默认 15", "default": 15},
            },
            "required": ["conv_id", "dir", "text"],
        },
    },
    {
        "name": "status",
        "description": "查看 gemini-app-run 当前在跑和最近的任务状态。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "all": {"type": "boolean", "description": "是否包含全部历史任务", "default": False},
            },
        },
    },
]


def _find_conv_id_for_result(result_path: str) -> str:
    tasks_dir = STATE_DIR / "tasks"
    if not tasks_dir.is_dir():
        return ""
    for path in sorted(tasks_dir.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if data.get("result_path") == result_path and data.get("conv_id"):
                return str(data["conv_id"])
        except Exception:
            continue
    return ""


def _format_mcp_conv_title(project_dir: str, brief_text: str, explicit_title: str = "") -> str:
    """构造以 [MCP] 开头的侧栏会话标题，严格不超过 28 字。"""
    raw = " ".join(str(explicit_title or "").split()).strip()
    if raw:
        if raw.startswith(MCP_CONV_PREFIX):
            return raw[:MAX_CONV_TITLE_CHARS]
        return f"{MCP_CONV_PREFIX} {raw}"[:MAX_CONV_TITLE_CHARS]

    summary = ""
    for line in str(brief_text or "").splitlines():
        cleaned = re.sub(r"^(?:[#>*\-\s]+|\[重\]\s*|\[方案\]\s*)+", "", line).strip()
        if cleaned:
            summary = " ".join(cleaned.split())
            break
    if not summary:
        summary = Path(project_dir).name or "任务"
    return f"{MCP_CONV_PREFIX} {summary}"[:MAX_CONV_TITLE_CHARS]


def _mcp_registry_path() -> Path:
    if os.environ.get("GEMINI_APP_RUN_STATE_DIR", "").strip():
        return Path(os.environ["GEMINI_APP_RUN_STATE_DIR"]) / "mcp_conversations.json"
    return Path.home() / ".local" / "state" / "geminidock" / "mcp_conversations.json"


def _maybe_trigger_stale_mcp_cleanup():
    """后台节流触发过期 [MCP] 对话清理（每小时最多一次），不阻塞当前 MCP 调用。"""
    if os.environ.get("GEMINI_APP_MCP_AUTO_CLEANUP", "1").strip() in ("0", "false", "no"):
        return
    if not CLI_BIN.exists():
        return
    reg_path = _mcp_registry_path()
    last_ts = 0.0
    if reg_path.is_file():
        try:
            data = json.loads(reg_path.read_text(encoding="utf-8"))
            last_ts = float(data.get("last_cleanup_ts") or 0.0)
        except Exception:
            last_ts = 0.0
    if time.time() - last_ts < AUTO_CLEANUP_INTERVAL_SEC:
        return
    try:
        subprocess.Popen(
            [str(CLI_BIN), "cleanup-mcp"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
            env=_subprocess_env(),
        )
    except OSError:
        pass


def _run_dispatch(project_dir: str, brief_text: str, timeout: float, conv_id: str = "", title: str = "") -> dict:
    _maybe_trigger_stale_mcp_cleanup()
    with tempfile.NamedTemporaryFile("w", suffix=".md", prefix="mcp-brief-", delete=False, encoding="utf-8") as tf:
        tf.write(brief_text)
        brief_path = tf.name
    try:
        cmd = [str(CLI_BIN), "--dir", project_dir, "--brief", brief_path, "--timeout", str(timeout), "--mcp-managed"]
        if conv_id:
            cmd.extend(["--conv-id", conv_id])
        else:
            cmd.extend(["--conv-title", _format_mcp_conv_title(project_dir, brief_text, title)])
        env = _subprocess_env()
        env["GEMINI_APP_MCP_MANAGED"] = "1"
        proc = subprocess.run(cmd, capture_output=True, text=True, env=env)
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
            return {"isError": True, "content": [{"type": "text", "text": f"执行失败 (exit {proc.returncode}): {err}"}]}
        result_path = (proc.stdout or "").strip().splitlines()[-1] if (proc.stdout or "").strip() else ""
        result_text = ""
        if result_path and Path(result_path).is_file():
            result_text = Path(result_path).read_text(encoding="utf-8", errors="replace")
        found_cid = conv_id or (_find_conv_id_for_result(result_path) if result_path else "")
        payload = {
            "result_path": result_path,
            "conv_id": found_cid,
            "result": result_text,
        }
        return {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}]}
    finally:
        try:
            os.unlink(brief_path)
        except OSError:
            pass


def _run_status(show_all: bool = False) -> dict:
    _maybe_trigger_stale_mcp_cleanup()
    cmd = [str(CLI_BIN), "status"]
    if show_all:
        cmd.append("--all")
    proc = subprocess.run(cmd, capture_output=True, text=True, env=_subprocess_env())
    text = (proc.stdout or proc.stderr or "").strip()
    return {
        "isError": proc.returncode != 0,
        "content": [{"type": "text", "text": text or f"exit {proc.returncode}"}],
    }


def handle_request(req: dict) -> dict | None:
    method = req.get("method")
    req_id = req.get("id")
    params = req.get("params") or {}

    if method == "notifications/initialized" or req_id is None:
        return None

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": SERVER_INFO,
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        name = params.get("name")
        args = params.get("arguments") or {}
        if name == "dispatch":
            res = _run_dispatch(args["dir"], args["brief_text"], float(args.get("timeout", 15)), title=str(args.get("title") or ""))
        elif name == "followup":
            res = _run_dispatch(args["dir"], args["text"], float(args.get("timeout", 15)), conv_id=args["conv_id"])
        elif name == "status":
            res = _run_status(bool(args.get("all", False)))
        else:
            return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Unknown tool: {name}"}}
        return {"jsonrpc": "2.0", "id": req_id, "result": res}

    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}


def main() -> int:
    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError as exc:
            resp = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {exc}"}}
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()
            continue
        resp = handle_request(req)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
