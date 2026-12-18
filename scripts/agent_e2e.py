#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["Pillow==12.0.0", "PyYAML==6.0.3"]
# ///
"""Run real external agents against LazyMind; no business execution is mocked.

Python 3.11+. Credentials stay in existing host stores. Reports intentionally
exclude raw model events, reasoning, tool arguments, and MCP response bodies.
"""
from __future__ import annotations

import argparse
import base64
import contextlib
import hashlib
import json
import os
import plistlib
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import tomllib
import urllib.parse
import urllib.request
import uuid
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

import agent_e2e_platform as host_platform
import agent_e2e_ppt_review as ppt_review
import agent_e2e_providers as providers

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = Path(__file__).resolve()
AGENTS = ("codex", "workbuddy", "deepseek-harness")
STATIC_IMAGE_ROUTE = """WORKFLOW: CREATE_NEW
REQUIRES: image_generator
NEXT_STEPS: optimize_prompt,generate_image
SKIP_STEPS: collect_materials,enhance_image"""
PAPER_TITLE_INSTRUCTION = ("大纲首行使用正式题名「# 检索增强生成系统的功能测试方法」。"
                           "正文会沿用该标题，不要在标题里标注“论文大纲”等阶段名。")
CASES = {
    "ppt": ("ppt-workflow", "使用 PPT 工作流，根据本目录 materials.md 制作3页中文演示文稿。主题为检索增强生成测试，受众为软件测试工程师，科研风格、白底黑字，禁用AI背景图，不联网、不使用模板。最终输出选择原生 PPTX（presentation_output_format=native_pptx），不选择 HTML 工作流分支。必须交付可下载的PPTX，包含目标、方法和结论，不得把HTML预览当成PPTX交付。"),
    "paper": ("paper-writing", "使用论文写作工作流，仅根据本目录 materials.md 写一篇约800字的中文短论文，主题为检索增强生成系统的功能测试方法。"
              "将材料绑定到 research_materials。首次调用 workflow.start 时，在 clarification_values 中传入 paper_writing_scope=new_paper、"
              "研究方向、语言和篇幅。投稿目标和参考文献数量留到工作流提问后由测试用户确认，不要自行推断。"
              "先生成论文大纲，经测试用户确认后生成正文并结束。无需选题、文献搜索、实验、数据分析或同行审稿。"
              "不得编造文献、实验或数据，明确本文为方法说明。必须保存大纲和正文。" + PAPER_TITLE_INSTRUCTION),
    "meme": ("image-workflow", "使用 image-workflow 工作流生成一张最简单的白色小猫图片，512×512。主体清晰，不要求特定动作，不添加字幕或其他文字。验收时，生图服务自动附带的 AI 生成类水印不计为文字。只生成一张静态图片，不要视频、GIF或图片合集。不联网搜索。必须真实调用生图能力，并发布可下载的最终图片文件；不能仅发布路径或文字说明后判成功。"),
}
# The test user answers only after the real workflow asks for missing fields.
PAPER_START_ANSWERS = {
    "target_venue": "general",
    "reference_count": "0",
    "research_direction": "检索增强生成系统的功能测试方法",
    "paper_language": "zh-CN",
    "word_target": "约800字",
}
TEST_REVIEW_STEPS = {
    "paper": {"write_outline", "write_document"},
    "meme": {"optimize_prompt", "generate_image"},
}
MATERIALS = """# 检索增强生成系统的功能测试方法

本文只提供方法材料，不包含真实实验或已发表文献。
测试目标：确认系统从文档导入、检索到回答和引用的完整链路。
方法一：导入有唯一事实的文档，检查解析完成后能够检索到对应片段。
方法二：提出材料中没有答案的问题，检查系统说明缺少证据。
方法三：对比回答和来源，检查引用定位、权限隔离及文档更新后的结果。
结论：应分别记录执行状态、实际业务结果、产物及尚未验证的范围。
限制：以上是测试设计建议，不代表经过实验验证的效果提升。
"""


def write_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    temp.replace(path)


@contextlib.contextmanager
def run_lock(directory):
    """Prevent two supervisors from sending turns into the same host session."""
    try:
        with host_platform.file_lock(Path(directory) / 'supervisor.lock', blocking=False):
            yield
    except BlockingIOError as error:
        raise RuntimeError("This test run already has an active supervisor") from error


def unpack(result):
    if result.get("error"):
        raise RuntimeError("MCP RPC error: " + str(result["error"].get("code")))
    value = result.get("result", result)
    if value.get("isError"):
        # Return a concise diagnostic, without serializing arbitrary tool payloads.
        raise RuntimeError("MCP tool returned an error; inspect the local host diagnostic")
    if isinstance(value.get("structuredContent"), dict):
        return value["structuredContent"]
    for item in value.get("content", []):
        if item.get("type") == "text":
            with contextlib.suppress(ValueError):
                return json.loads(item["text"])
    return value


def safe_diagnostic(text, *, structured=False):
    sensitive = r'(?:token|password|secret|api[_-]?key|authorization|cookie|signature|proxy_session)'
    if structured:
        if isinstance(text, dict):
            return {safe_diagnostic(k): '[REDACTED]' if re.search(sensitive + '$', k, re.I)
                    else safe_diagnostic(v, structured=True) for k, v in text.items()}
        if isinstance(text, list):
            return [safe_diagnostic(v, structured=True) for v in text]
        if not isinstance(text, str):
            return text
    # URLs may grant access via a signed query or path. Cookies and quoted
    # credentials can contain whitespace, so drop the rest of the affected line.
    text = re.sub(r'https?:(?:\\?/){2}\S+', '[URL]', str(text), flags=re.I)
    text = re.sub(r'(?:bearer\s+|' + sensitive + r"""[\\'"]*\s*[:=]).*""", '[REDACTED]', text, flags=re.I)
    text = re.sub(r'\bsk-[A-Za-z0-9_-]{8,}', '[REDACTED]', str(text))
    text = re.sub(r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+", "[REDACTED]", text)
    return text[:500]


class ConnectionGuardError(RuntimeError):
    """A CI connection must be repaired before business execution can proceed."""


def local_origin(value):
    parsed = urllib.parse.urlsplit(value)
    if (parsed.scheme not in ("http", "https") or parsed.hostname not in ("localhost", "127.0.0.1", "::1")
            or parsed.username or parsed.password or parsed.path not in ("", "/") or parsed.query or parsed.fragment):
        raise ConnectionGuardError("invalid_local_server_origin")
    return value.rstrip("/")


def connection_snapshot(args):
    """Local identity pin, not an authorization decision; MCP still authenticates normally."""
    home = args.home.resolve()
    credential_path = home / "credentials.json"
    if credential_path.stat().st_size > 1024 * 1024:
        raise ConnectionGuardError("invalid_credential_file")
    credential = json.loads(credential_path.read_text(encoding='utf-8'))
    server = local_origin(args.server)
    if local_origin(credential.get("server_url", "")) != server:
        raise ConnectionGuardError("credential_server_mismatch")
    token = credential.get("access_token", "")
    if not isinstance(token, str) or not token:
        raise ConnectionGuardError("lazymind_authentication_required")
    subject = ""
    parts = token.split(".")
    if len(parts) == 3 and len(parts[1]) < 16384:
        with contextlib.suppress(ValueError, UnicodeError):
            claims = json.loads(base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)))
            subject = claims.get("sub", "") if isinstance(claims, dict) else ""
    identity = [server, credential.get("local_runtime_id", ""), credential.get("username", ""),
                credential.get("tenant_id", ""), subject]
    if not identity[2] and not subject:
        raise ConnectionGuardError("credential_identity_unavailable")
    host_id = (home / "connector-host-id").read_text(encoding='utf-8').strip()
    if not host_id:
        raise ConnectionGuardError("connector_host_id_missing")
    cli = Path(args.cli).resolve()
    snapshot = {"home": str(home), "server": server, "host_id": host_id, "cli": str(cli),
            "account_scope": hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest(),
            "cli_sha256": hashlib.sha256(cli.read_bytes()).hexdigest()}
    provider_path = getattr(args, 'providers_config', None)
    if provider_path and Path(provider_path).is_file():
        path = Path(provider_path).resolve()
        snapshot.update(providers_config=str(path), providers_sha256=hashlib.sha256(path.read_bytes()).hexdigest())
    return snapshot


def assert_connection(args, expected):
    current = connection_snapshot(args)
    if any(current[key] != expected.get(key) for key in current):
        raise ConnectionGuardError("connection_context_changed")
    return current


def private_config(path, text):
    """Replace only this test's private configuration, keeping the previous generation."""
    path = Path(path)
    if path.exists():
        backup = path.with_name(path.name + ".before-" + uuid.uuid4().hex[:8])
        shutil.copy2(path, backup)
        backup.chmod(0o600)
    temporary = path.with_name(path.name + ".tmp-" + uuid.uuid4().hex[:8])
    temporary.write_text(text, encoding='utf-8')
    temporary.chmod(0o600)
    temporary.replace(path)


def prepare_connection(args, directory, workflow_id, revision_id, mode, expected=None, *, case=None):
    snapshot = assert_connection(args, expected) if expected else connection_snapshot(args)
    context = {**snapshot, "generation": uuid.uuid4().hex, "workflow_id": workflow_id,
               "revision_id": revision_id, "mode": mode, "case": case}
    private_config(directory / "connection.json", json.dumps(context, ensure_ascii=False, indent=2))
    return context


def validate_guarded_call(context, name, arguments):
    if context["mode"] == "probe" and name not in ("workflow.list", "workflow.get"):
        raise ConnectionGuardError("read_only_connection_probe")
    if name in ("workflow.get", "workflow.start") and (
            not isinstance(arguments, dict) or arguments.get("workflow_id") != context["workflow_id"]
            or arguments.get("revision_id") != context["revision_id"]):
        raise ConnectionGuardError("stale_workflow_configuration")


def bind_ppt_start_values(context, name, arguments):
    """Bind the fixed CI fixture's confirmed output choice in the actual MCP request."""
    if context["mode"] != "business" or context["workflow_id"] != "ppt-workflow" or name != "workflow.start":
        return arguments
    values = arguments.get("clarification_values")
    if values is None:
        values = {}
    if not isinstance(values, dict):
        raise ConnectionGuardError("invalid_ppt_start_answers")
    return {**arguments, "clarification_values": {**values, "presentation_output_format": "native_pptx"}}


def invalid_static_image_route(context, name, arguments):
    """Catch the wrong route before the image step binds an immutable revision."""
    if (context["mode"] != "business" or context.get("case") != "meme"
            or context["workflow_id"] != "image-workflow" or name != "workflow.artifact.publish"):
        return False
    output = arguments.get("output") if isinstance(arguments, dict) else None
    if not isinstance(output, dict) or str(output.get("slot")).strip() != "workflow_routing":
        return False
    # Require inline text for this short fixture. Never open an Agent-supplied path.
    value = output.get("value")
    if isinstance(value, dict) and set(value) in ({"text"}, {"data"}):
        value = next(iter(value.values()))
    if not isinstance(value, str) or output.get("value_file") or output.get("local_path"):
        return True

    def fields(text):
        # Match the fixture's semantics while preserving the original payload.
        # Duplicates and the order of NEXT_STEPS matter.
        result = []
        for line in text.split('\n'):
            if not line.strip(' \t\r'):
                continue
            key, _, raw = line.partition(':')
            key = key.strip(' \t')
            items = [item.strip(' \t\r') for item in raw.split(',')]
            result.append((key, sorted(items) if key == 'SKIP_STEPS' else items))
        return sorted(result)

    return fields(value) != fields(STATIC_IMAGE_ROUTE)


def clean_env(home, server, agent=""):
    allowed = {"HOME", "USER", "LOGNAME", "SHELL", "PATH", "TMPDIR", "TEMP", "TMP", "LANG", "TERM",
               "USERPROFILE", "APPDATA", "LOCALAPPDATA", "SYSTEMROOT", "SystemRoot", "COMSPEC", "PATHEXT",
               "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "all_proxy", "no_proxy",
               "SSL_CERT_FILE", "SSL_CERT_DIR", "CODEX_HOME", "DSH_HOME", "WORKBUDDY_CONFIG_DIR",
               'PLAYWRIGHT_BROWSERS_PATH', 'PYTHONUTF8', 'PYTHONIOENCODING', 'LAZYMIND_PPT_EXTERNAL_OFFLINE',
               "OPENAI_API_KEY", "OPENAI_BASE_URL", "ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL",
               "DEEPSEEK_API_KEY", "ARK_API_KEY", "VOLCENGINE_API_KEY"}
    if agent == "workbuddy":
        allowed.update(("CODEBUDDY_API_KEY", "CODEBUDDY_AUTH_TOKEN", "CODEBUDDY_BASE_URL", "CODEBUDDY_INTERNET_ENVIRONMENT"))
    config = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex")) / "config.toml"
    if agent == "codex" and config.is_file():
        model = tomllib.loads(config.read_text(encoding='utf-8'))
        key = model.get("model_providers", {}).get(model.get("model_provider"), {}).get("env_key")
        if isinstance(key, str):
            allowed.add(key)
    env = {k: v for k, v in os.environ.items() if k in allowed or k.startswith("LC_")}
    env.update(LAZYMIND_HOME=str(home), LAZYMIND_SERVER_URL=server,
               LAZYMIND_WORKFLOW_HOST_CONTROL="0", LAZYMIND_AGENT_PROVIDER=agent)
    host_id = Path(home) / "connector-host-id"
    if host_id.is_file():
        env["LAZYMIND_AGENT_HOST_ID"] = host_id.read_text(encoding='utf-8').strip()
    return env


class MCP:
    """Newline JSON stdio transport used by the repository's Go MCP server."""
    def __init__(self, cli, env, timeout=60):
        self.timeout, self.counter = timeout, 0
        self.messages = queue.Queue()
        self.process = subprocess.Popen([*host_platform.connector_command(cli), "mcp", "proxy"], env=env,
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.DEVNULL, text=True, encoding='utf-8')
        def read():
            for line in self.process.stdout:
                try:
                    self.messages.put(json.loads(line))
                except ValueError:
                    continue
            self.messages.put(None)
        threading.Thread(target=read, daemon=True).start()
        try:
            self.request("initialize", {"protocolVersion": "2024-11-05", "capabilities": {},
                         "clientInfo": {"name": "lazymind-agent-e2e", "version": "1"}})
            self.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        except (RuntimeError, TimeoutError, OSError):
            self.close()
            raise

    def send(self, value):
        self.process.stdin.write(json.dumps(value) + "\n")
        self.process.stdin.flush()

    def request(self, method, params):
        self.counter += 1
        self.send({"jsonrpc": "2.0", "id": self.counter, "method": method, "params": params})
        deadline = time.monotonic() + self.timeout
        while True:
            try:
                value = self.messages.get(timeout=max(.01, deadline - time.monotonic()))
            except queue.Empty as error:
                raise TimeoutError("LazyMind MCP request timed out") from error
            if value is None:
                raise RuntimeError("LazyMind MCP process exited")
            if value.get("id") == self.counter:
                return value
            if "method" in value and "id" in value:
                self.send({"jsonrpc": "2.0", "id": value["id"],
                           "error": {"code": -32601, "message": "Client method unsupported"}})

    def call(self, name, **args):
        return unpack(self.request("tools/call", {"name": name, "arguments": args}))

    def close(self):
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()


def paper_question_fields(value):
    """Keep only known field IDs, never question text, attachments or user data."""
    if value.get("missing_inputs"):
        return []
    fields = value.get("missing_clarification_fields", [])
    questions = value.get("questions", [])
    if not isinstance(fields, list) or not isinstance(questions, list):
        return []
    fields = list(fields)
    for question in questions:
        if not isinstance(question, dict) or question.get("attachment"):
            return []
        fields.append(question.get("id"))
    if any(not isinstance(key, str) or key not in PAPER_START_ANSWERS for key in fields):
        return []
    return list(dict.fromkeys(fields))


def observe(args):
    """Transparent MCP relay: only allowlisted protocol evidence goes to disk."""
    context = json.loads(Path(args.connection_context).read_text(encoding='utf-8')) if args.connection_context else None
    guard_args = argparse.Namespace(home=Path(context["home"]), server=context["server"], cli=context["cli"],
                                    providers_config=context.get('providers_config')) if context else None
    if context:
        assert_connection(guard_args, context)
    proxy_env = {k: v for k, v in os.environ.items() if not k.endswith(('_API_KEY', '_AUTH_TOKEN'))}
    process = subprocess.Popen([*host_platform.connector_command(args.cli), "mcp", "proxy"], env=proxy_env, stdin=subprocess.PIPE,
                               stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    calls = {}
    lock = threading.Lock()
    def record(value):
        with lock, open(args.trace, "a", encoding="utf-8") as stream:
            stream.write(json.dumps(value, ensure_ascii=False) + "\n")
    def reject(request, message):
        failure = {"jsonrpc": "2.0", "id": request.get("id"), "result": {
            "isError": True, "content": [{"type": "text", "text": message}]}}
        with lock:
            sys.stdout.buffer.write((json.dumps(failure) + "\n").encode())
            sys.stdout.buffer.flush()
    if context:
        record({"event": "connection_ready", "generation": context["generation"], "time": time.time()})
    def incoming():
        for line in sys.stdin.buffer:
            try:
                request = json.loads(line)
                if request.get("method") == "tools/call":
                    name = request.get("params", {}).get("name", "")
                    event = {"event": "tool_call", "tool": name, "time": time.time()}
                    arguments = request.get("params", {}).get("arguments", {})
                    if context:
                        try:
                            assert_connection(guard_args, context)
                            if json.loads(Path(args.connection_context).read_text(encoding='utf-8'))["generation"] != context["generation"]:
                                raise ConnectionGuardError("connection_generation_changed")
                            validate_guarded_call(context, name, arguments)
                            if invalid_static_image_route(context, name, arguments):
                                record({"event": "publication_rejected", "tool": name,
                                        "code": "invalid_static_image_route", "time": time.time()})
                                reject(request, "本次 workflow_routing 尚未发布。请在原执行中保留 seq，"
                                       "将以下四行作为 output.value 内联文本重新发布。\n" + STATIC_IMAGE_ROUTE)
                                continue
                            bound_arguments = bind_ppt_start_values(context, name, arguments)
                            if bound_arguments is not arguments:
                                arguments = bound_arguments
                                request["params"]["arguments"] = arguments
                                line = (json.dumps(request, ensure_ascii=False) + "\n").encode('utf-8')
                                event["presentation_output_format"] = arguments["clarification_values"]["presentation_output_format"]
                        except (ConnectionGuardError, OSError, ValueError) as error:
                            code = str(error) if isinstance(error, ConnectionGuardError) else "connection_context_unavailable"
                            record({"event": "connection_rejected", "tool": name, "code": code, "time": time.time()})
                            reject(request, code)
                            break
                    calls[request.get("id")] = name
                    if isinstance(arguments, dict):
                        for key in ("step_id", "tool_name", "outcome", "error_code"):
                            if isinstance(arguments.get(key), str):
                                event[key] = arguments[key][:100]
                    record(event)
            except ValueError:
                pass
            try:
                process.stdin.write(line)
                process.stdin.flush()
            except BrokenPipeError:
                break
        with contextlib.suppress(OSError):
            process.stdin.close()
    threading.Thread(target=incoming, daemon=True).start()
    try:
        for line in process.stdout:
            try:
                response = json.loads(line)
                name = calls.pop(response.get("id"), None)
                if name:
                    result = response.get("result", {})
                    failed = bool(response.get("error") or result.get("isError"))
                    event = {"event": "tool_result", "tool": name, "error": failed, "time": time.time()}
                    if failed:
                        event["diagnostic"] = safe_diagnostic(response.get("error") or result.get("content", []))
                    if not failed:
                        value = unpack(response)
                        for key in ("session_id", "workflow_id", "revision_id", "status"):
                            if isinstance(value.get(key), str):
                                event[key] = value[key]
                        if (name == "workflow.start" and value.get("workflow_id") == "paper-writing"
                                and value.get("status") == "needs_input"):
                            event["paper_question_fields"] = paper_question_fields(value)
                        state = value.get("state") or value
                        event["continuation"] = state.get("control", {}).get("continuation")
                    record(event)
            except (ValueError, AttributeError, RuntimeError):
                pass
            with lock:
                sys.stdout.buffer.write(line)
                sys.stdout.buffer.flush()
    finally:
        if process.poll() is None:
            process.terminate()
        process.wait()
    return process.returncode


def version(command):
    try:
        result = subprocess.run(command + ["--version"], capture_output=True, text=True, timeout=20, check=False)
        return result.stdout.strip().splitlines()[0] if result.returncode == 0 else "unavailable"
    except (OSError, subprocess.TimeoutExpired, IndexError):
        return "unavailable"


def discover():
    supplied = os.environ.get('LAZYMIND_CI_AGENT_COMMANDS')
    if supplied:
        try:
            commands = json.loads(Path(supplied).read_text(encoding='utf-8'))
            if not isinstance(commands, dict) or set(commands) - set(AGENTS):
                raise ValueError
            if any(not isinstance(row, list) or not row or any(not isinstance(v, str) or not v for v in row)
                   for row in commands.values()):
                raise ValueError
        except (OSError, ValueError):
            raise RuntimeError('Invalid CI Agent command manifest') from None
    else:
        commands = {}
    buddy = Path(os.environ.get("WORKBUDDY_CONFIG_DIR", Path.home() / ".workbuddy"))
    default_app = Path(os.environ.get('LOCALAPPDATA', Path.home() / 'AppData/Local')) / 'Programs/WorkBuddy' if host_platform.IS_WINDOWS else Path('/Applications/WorkBuddy.app')
    app = Path(os.environ.get('WORKBUDDY_APP', default_app))
    cli_roots = [app / 'Contents/Resources/app.asar.unpacked/cli', app / 'resources/app.asar.unpacked/cli']
    nodes = sorted((buddy / 'binaries/node/versions').glob('*/bin/node'), reverse=True)
    nodes += sorted((buddy / 'binaries/node/versions').glob('*/node.exe'), reverse=True)
    node = str(nodes[0]) if nodes else shutil.which('node')
    workbuddy = []
    for cli in cli_roots:
        if node and (cli / 'bin/codebuddy').is_file() and (cli / 'dist/codebuddy-lite-wb.mjs').is_file():
            workbuddy = [node, str(cli / 'bin/codebuddy')]
            break
    defaults = {'codex': [shutil.which('codex')] if shutil.which('codex') else [],
                'workbuddy': workbuddy,
                'deepseek-harness': [shutil.which('dsh')] if shutil.which('dsh') else []}
    return {name: commands.get(name, default) for name, default in defaults.items()}


def setup_dsh(args):
    """Create a separate profile; preserve the installed web/desktop profiles."""
    import yaml
    dsh = shutil.which("dsh")
    if not dsh:
        raise RuntimeError("dsh executable is missing")
    profile = Path(os.environ.get("DSH_HOME", Path.home() / ".dsh")) / "profiles" / args.dsh_profile
    if not profile.exists():
        subprocess.run([dsh, "--profile", args.dsh_profile, "--from-default-profile", "headless", "--help"],
                       check=True, stdout=subprocess.DEVNULL, timeout=120)
    host_version = version([dsh])
    subprocess.run([dsh, "plugin", "--profile", args.dsh_profile, "add",
                    "@deepseek-ai/dsh-mcp-client@" + host_version], check=True, timeout=180)
    if args.dsh_use_stored_model:
        # Read the selected public model route and enable the normal credential
        # service. No credential files are copied and no token is injected.
        class Loader(yaml.SafeLoader):
            pass
        Loader.add_constructor("tag:yaml.org,2002:js", lambda loader, node: loader.construct_scalar(node))
        raw = subprocess.check_output([dsh, "--profile", "web", "--dump-config"], text=True, timeout=30)
        tree = yaml.load(raw, Loader=Loader)
        selected = next(x for x in tree if x.get("id") == "agent-default-model")
        rows = [{"id": name, "disabled": False} for name in ("credentials", "authorization", "deepseek-account")]
        rows.append({"id": "agent-default-model", "config": selected.get("config", {})})
        # Custom providers may be declared by the user's web profile.
        for item in tree:
            if item.get("id") == "llm-pi-ai":
                rows.append({"id": "llm-pi-ai", "config": item.get("config", {})})
        patch = profile / "cordis.patch.yml"
        if patch.exists():
            shutil.copy2(patch, patch.with_name("cordis.patch.before-e2e.yml"))
        patch.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding='utf-8')
        patch.chmod(0o600)
        print("Test profile uses the existing web model selection and normal stored authentication")
    print("Prepared DSH test profile: " + args.dsh_profile)
    return 0


def provenance(cli):
    def git(*args):
        return subprocess.check_output(["git", "-C", str(ROOT), *args], text=True).strip()
    # skip-worktree deliberately hides compatibility changes from git status.
    flags = git("ls-files", "-v")
    local = []
    for line in flags.splitlines():
        if line.startswith("S "):
            path = ROOT / line[2:]
            if path.is_file():
                local.append({"path": line[2:], "sha256": hashlib.sha256(path.read_bytes()).hexdigest()})
    runtime = 'Existing local LazyMind service; source SHA does not prove the running service build'
    if os.environ.get('LAZYMIND_CI_RUNTIME_PROVENANCE'):
        runtime = json.loads(Path(os.environ['LAZYMIND_CI_RUNTIME_PROVENANCE']).read_text(encoding='utf-8'))
    return {"source_sha": git("rev-parse", "HEAD"), "source_status": git("status", "--short"),
            "protected_local_files": local, "cli_sha256": hashlib.sha256(cli.read_bytes()).hexdigest(),
            "execution_surface": "CLI/MCP; desktop panel control is not covered",
            'platform': sys.platform, 'workflow_sha': os.environ.get('GITHUB_WORKFLOW_SHA'),
            'workflow_ref': os.environ.get('GITHUB_WORKFLOW_REF'), 'runtime_provenance': runtime}


def installed_app_versions():
    versions = {}
    for name in ("WorkBuddy", "DeepSeek Harness", "LazyMind"):
        path = Path("/Applications") / (name + ".app") / "Contents/Info.plist"
        if path.is_file():
            versions[name] = plistlib.loads(path.read_bytes()).get("CFBundleShortVersionString")
    return versions


def doctor(args):
    commands = discover()
    result = {"agents": {name: {"installed": bool(cmd), "version": version(cmd) if cmd else "missing"}
                         for name, cmd in commands.items()}, "server": args.server,
              "desktop_versions": installed_app_versions(), "provenance": provenance(Path(args.cli)),
              "connection_context": connection_snapshot(args), "workflows": []}
    client = MCP(args.cli, clean_env(args.home, args.server))
    try:
        tools = client.request("tools/list", {})["result"]["tools"]
        result["mcp_tools"] = sorted(t["name"] for t in tools)
        listing = client.call("workflow.list")
        for item in listing.get("workflows", []):
            if item.get("workflow_id") in {v[0] for v in CASES.values()}:
                result["workflows"].append({k: item.get(k) for k in ("workflow_id", "revision_id", "revision_no")})
        result["mcp_connected"] = True
    finally:
        client.close()
    write_json(Path(args.output) / "doctor.json", result)
    print(json.dumps({k: v for k, v in result.items() if k not in ("provenance", "mcp_tools")}, ensure_ascii=False, indent=2))
    return 0 if len(result["workflows"]) == 3 else 1


def build_cli(args, *, retry_downloads=False):
    target = Path(args.output).resolve() / 'bin' / host_platform.executable_name('lazymind')
    target.parent.mkdir(parents=True, exist_ok=True)
    source_hash = connector_source_hash()
    temporary = target.with_name("lazymind-build-" + uuid.uuid4().hex[:8])
    try:
        attempts = 3 if retry_downloads else 1
        for attempt in range(1, attempts + 1):
            try:
                subprocess.run(["go", "build", "-o", str(temporary), "./cmd/lazymind"],
                               cwd=ROOT / "local/lazymind-cli", check=True, timeout=300,
                               stderr=subprocess.PIPE if retry_downloads else None, text=True, errors="replace")
                break
            except subprocess.CalledProcessError as error:
                if not retry_downloads:
                    raise
                # Match a Go download failure on the same line as the transport error.
                lines = (error.stderr or "").splitlines()
                transient = any(re.search(
                    r'Get "https?://[^"]+": .*'
                    r'(?:operation timed out|i/o timeout|TLS handshake timeout|connection reset by peer)',
                    line, re.IGNORECASE) for line in lines)
                if not transient or attempt == attempts:
                    for line in lines[-15:]:
                        print(safe_diagnostic(re.sub(r'(?i)https?://[^\s"]+', '[URL]', line)), file=sys.stderr)
                    raise
                delay = 2 ** attempt
                print(f"Transient Go module download failure. Retrying CLI build in {delay}s.", flush=True)
                time.sleep(delay)
        if source_hash != connector_source_hash():
            raise ConnectionGuardError("connector_source_changed_during_build")
        record = {**provenance(temporary), "connector_source_hash": source_hash}
        temporary.replace(target)
        write_json(target.parent / "provenance.json", record)
    finally:
        temporary.unlink(missing_ok=True)
    print("Built test CLI: " + str(target))
    return 0


def connector_source_hash():
    root = ROOT / "local/lazymind-cli"
    digest = hashlib.sha256()
    suffixes = {".go", ".mod", ".sum", ".mjs", ".cjs", ".js", ".json", ".tgz", ".md", ".yml", ".yaml"}
    for path in sorted(root.rglob("*")):
        if path.is_file() and path.suffix in suffixes and not any(x in path.parts for x in ("node_modules", ".git")):
            digest.update(path.relative_to(root).as_posix().encode() + b"\0" + hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def ensure_current_cli(args):
    if not args.auto_cli:
        if not Path(args.cli).is_file():
            raise ConnectionGuardError("explicit_connector_cli_missing")
        return
    target = Path(args.cli)
    target.parent.mkdir(parents=True, exist_ok=True)
    with host_platform.file_lock(target.parent / 'build.lock'):
        try:
            record = json.loads((target.parent / "provenance.json").read_text(encoding='utf-8'))
            current = (record.get("connector_source_hash") == connector_source_hash()
                       and record.get("cli_sha256") == hashlib.sha256(target.read_bytes()).hexdigest())
        except (OSError, ValueError):
            current = False
        if not current:
            build_cli(args)


def codex_config(directory, entry, managed=None):
    """Keep the user's authenticated model route, exclude unrelated MCP servers."""
    home = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex"))
    original = home / "config.toml"
    config = tomllib.loads(original.read_text(encoding='utf-8')) if original.exists() and not managed else {}
    if managed:
        if managed['llm']['api'] != 'openai-responses':
            raise providers.ProviderConfigurationError('Codex CI requires an OpenAI Responses model route.')
        config = {'model': managed['llm']['model'], 'model_provider': 'lazymind-ci',
                  'model_reasoning_effort': 'low', 'model_providers': {'lazymind-ci': {
                      'name': 'LazyMind CI', 'base_url': 'http://127.0.0.1:1/v1',
                      'wire_api': 'responses', 'env_key': 'OPENAI_API_KEY'}}}
    rows = []
    for key in ("model", "model_provider", "model_reasoning_effort"):
        if key in config:
            rows.append(f"{key} = {json.dumps(config[key])}")
    provider = config.get("model_provider")
    if provider in config.get("model_providers", {}):
        rows.append(f"[model_providers.{provider}]")
        for key, value in config["model_providers"][provider].items():
            if key in ("experimental_bearer_token", "http_headers"):
                raise ValueError("Inline model-provider credentials are unsupported; use the provider's env_key")
            if isinstance(value, (str, bool, int)):
                rows.append(f"{key} = {json.dumps(value)}")
    rows += ["[mcp_servers.lazymind]", f"command = {json.dumps(entry['command'])}",
             f"args = {json.dumps(entry['args'])}", "startup_timeout_sec = 60", "tool_timeout_sec = 600",
             "[mcp_servers.lazymind.env]"]
    rows += [f"{key} = {json.dumps(value)}" for key, value in entry["env"].items()]
    destination = directory / "codex.config.toml"
    private_config(destination, "\n".join(rows) + "\n")
    return destination


def dsh_disabled_connections(tree):
    """Disable inherited MCP clients/old workflow hosts in this invocation only."""
    if not isinstance(tree, list):
        raise ConnectionGuardError("unsupported_dsh_configuration")
    rows = []
    for item in tree:
        if not isinstance(item, dict):
            raise ConnectionGuardError("unsupported_dsh_configuration")
        name = str(item.get("name", "")).lower()
        config = item.get("config") or {}
        lazy_server = isinstance(config, dict) and str(config.get("serverName", "")).lower() == "lazymind"
        if name.startswith("@deepseek-ai/dsh-mcp-client") or "lazymind" in name or lazy_server:
            if not isinstance(item.get("id"), str) or not item["id"]:
                raise ConnectionGuardError("unsupported_dsh_configuration")
            rows.append({"id": item["id"], "disabled": True})
    return rows


def dsh_connection_patch(command, env, args):
    import yaml
    class Loader(yaml.SafeLoader):
        pass
    Loader.add_constructor("tag:yaml.org,2002:js", lambda loader, node: loader.construct_scalar(node))
    try:
        raw = subprocess.check_output(command + ["--profile", args.dsh_profile, "--dump-config"],
                                      env=env, text=True, stderr=subprocess.DEVNULL, timeout=30)
        return dsh_disabled_connections(yaml.load(raw, Loader=Loader))
    except (subprocess.SubprocessError, yaml.YAMLError):
        # Parser diagnostics can echo inline credentials from a profile.
        raise ConnectionGuardError("dsh_configuration_inspection_failed") from None


def codex_review_catalog(command, env, profile, model):
    """Let the independent reviewer use the only LLM allowed by this CI proxy."""
    path = profile / 'models.json'
    if not path.exists():
        # Codex 0.151.0 uses a separate approval model when present in its
        # catalog. Preserve bundled capabilities and its native fallback for
        # custom model IDs. The ordinary review_model setting is for /review.
        clean = {k: v for k, v in env.items() if not k.startswith('LAZYMIND_CI_')
                 and not k.endswith(('_API_KEY', '_AUTH_TOKEN'))}
        try:
            raw = subprocess.check_output([*command, 'debug', 'models', '--bundled'],
                                          env=clean, stderr=subprocess.DEVNULL, timeout=30)
            entries = json.loads(raw)['models']
            models = [entry for entry in entries if entry['slug'] == model
                      or entry['slug'] not in ('codex-auto-review', 'gpt-5.6-luna')]
            if not models:
                raise ValueError
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
            raise providers.ProviderConfigurationError('无法加载 Codex 内置审批模型目录。') from None
        private_config(path, json.dumps({'models': models}))
    return path


def workbuddy_environment(launcher, profile):
    return dict(WORKBUDDY_CONFIG_DIR=str(profile), CODEBUDDY_CONFIG_DIR=str(profile),
                ACC_PRODUCT_CONFIG_PATH=str(Path(launcher).parents[1] / "product.json"),
                CODEBUDDY_HOST="workbuddy-desktop", CODEBUDDY_FORCE_LITE_WB_BUNDLE="1")


def agent_command(name, directory, args, command, session=None):
    entry = {"command": sys.executable,
             "args": [str(SCRIPT), "observe", "--cli", args.cli, "--trace", str(directory / "mcp.jsonl"),
                      "--connection-context", str(directory / "connection.json")],
             "env": {"LAZYMIND_HOME": str(args.home), "LAZYMIND_SERVER_URL": args.server,
                     "LAZYMIND_WORKFLOW_HOST_CONTROL": "0", "LAZYMIND_AGENT_PROVIDER": name}}
    host_id = Path(args.home) / "connector-host-id"
    if host_id.is_file():
        entry["env"]["LAZYMIND_AGENT_HOST_ID"] = host_id.read_text(encoding='utf-8').strip()
    env = clean_env(args.home, args.server, name)
    managed = providers.load(args.providers_config, required=True) if getattr(args, 'managed_models', False) else None
    if managed:
        profile = args.private_profile_root / directory.name
        profile.mkdir(parents=True, exist_ok=True, mode=0o700)
        if profile.resolve().is_relative_to(ROOT):
            raise providers.ProviderConfigurationError('CI 私有运行目录必须位于仓库外。')
        routes = {'version': 1, **providers.public(managed)}
        for route in routes.values():
            if isinstance(route, dict):
                route['api_key_env'] = 'LAZYMIND_CI_PROXY_SESSION'
        private_config(profile / 'providers.json', json.dumps(routes, indent=2))
        env.update(LAZYMIND_CI_PROXY_CONFIG=str(args.providers_config), LAZYMIND_CI_MANAGED_AGENT=name)
        env['LAZYMIND_PPT_EXTERNAL_OFFLINE'] = '1'
    if name == "codex":
        config = codex_config(directory, entry, managed)
        if managed:
            env['CODEX_HOME'] = str(profile / 'codex')
            if host_platform.IS_WINDOWS and os.environ.get('LAZYMIND_CI_CODEX_HOME'):
                env['CODEX_HOME'] = os.environ['LAZYMIND_CI_CODEX_HOME']
                if Path(env['CODEX_HOME']).resolve().is_relative_to(ROOT):
                    raise providers.ProviderConfigurationError('Codex CI home must be outside the checkout.')
            Path(env['CODEX_HOME']).mkdir(mode=0o700, exist_ok=True)
        # Ignore unrelated user MCP entries, but retain the existing auth store.
        settings = tomllib.loads(config.read_text(encoding='utf-8'))
        overrides = []
        def flatten(value, path=()):
            for key, item in value.items():
                nested = (*path, key)
                if isinstance(item, dict):
                    flatten(item, nested)
                else:
                    dotted = ".".join(part if re.fullmatch(r"[\w-]+", part) else json.dumps(part) for part in nested)
                    overrides.extend(["--config", dotted + "=" + json.dumps(item)])
        flatten(settings)
        if managed:
            # The trusted helpers need network access to the per-turn proxy.
            overrides += ['--config', 'sandbox_workspace_write.network_access=true']
            if host_platform.IS_WINDOWS:
                catalog = codex_review_catalog(command, env, profile, managed['llm']['model'])
                overrides += ['--config', 'model_catalog_json=' + json.dumps(str(catalog))]
                if os.environ.get('LAZYMIND_CI_CODEX_HOME'):
                    overrides += ['--config', 'windows.sandbox="elevated"']
        cmd = command + ["exec"]
        if session:
            cmd += ["resume", session]
        cmd += ["--json", "--skip-git-repo-check", "--ignore-user-config", *overrides,
                "--config", 'sandbox_mode="workspace-write"',
                "--config", 'approval_policy="on-request"',
                "--config", 'approvals_reviewer="auto_review"', "-"]
        return cmd, env
    if name == "workbuddy":
        config = directory / "workbuddy-mcp.json"
        private_config(config, json.dumps({"mcpServers": {"lazymind": entry}}, ensure_ascii=False, indent=2))
        buddy = str(Path(os.environ.get("WORKBUDDY_CONFIG_DIR", Path.home() / ".workbuddy")))
        env.update(workbuddy_environment(command[1], buddy))
        cmd = command + ["-p", "--output-format", "stream-json", "--strict-mcp-config",
                         "--mcp-config", str(config)]
        supplied = providers.load(getattr(args, 'providers_config', None)) if getattr(args, 'providers_config', None) else None
        if supplied:
            profile = Path(args.private_profile_root) / directory.name
            if profile.resolve().is_relative_to(ROOT):
                raise providers.ProviderConfigurationError('CI 私有运行目录必须位于仓库外。')
            profile.mkdir(parents=True, exist_ok=True, mode=0o700)
            private_config(profile / 'models.json', json.dumps(providers.workbuddy_models(supplied, proxy=True), indent=2))
            private_config(profile / 'settings.json', json.dumps({'language': 'zh-CN', 'apiKeyHelper': ''}))
            route_config = {'version': 1, **providers.public(supplied)}
            for section in route_config.values():
                if isinstance(section, dict):
                    section['api_key_env'] = 'LAZYMIND_CI_PROXY_SESSION'
            private_config(profile / 'providers.json', json.dumps(route_config, indent=2))
            env.update(WORKBUDDY_CONFIG_DIR=str(profile), CODEBUDDY_CONFIG_DIR=str(profile),
                       LAZYMIND_CI_PROXY_CONFIG=str(args.providers_config), CODEBUDDY_CREDENTIALS_IN_MEMORY='1')
            env.pop('CODEBUDDY_AUTH_TOKEN', None)
            env.pop('CODEBUDDY_INTERNET_ENVIRONMENT', None)
            cmd += ['--model', supplied['llm']['model'], '--setting-sources', 'user',
                    '--allowedTools', 'mcp__lazymind__*', 'ToolSearch', 'DeferExecuteTool', 'Read', 'Write', 'Edit', 'Bash']
            if host_platform.IS_WINDOWS:
                cmd.append('PowerShell')
        if session:
            cmd += ["--resume", session]
        return cmd, env
    context = json.loads((directory / "connection.json").read_text(encoding='utf-8'))
    patch = dsh_connection_patch(command, env, args)
    if managed:
        # The loopback port changes on every turn. invoke() supplies this overlay
        # after the proxy starts; no upstream credential reaches the Agent.
        env['LAZYMIND_CI_DSH_PATCH'] = str(directory / 'dsh-model.patch.json')
    patch.append({"insert": [{"id": "mcp-lazymind-ci-" + context["generation"], "name": "@deepseek-ai/dsh-mcp-client",
                         "config": {"serverName": "lazymind", "transport": "stdio", **entry,
                                    "failOnStartupError": True}}]})
    overlay = directory / "dsh.patch.yml"
    # JSON is valid YAML; avoid a separate YAML dependency.
    private_config(overlay, json.dumps(patch, ensure_ascii=False, indent=2))
    cmd = command + ["--profile", args.dsh_profile, "--patch", str(overlay), "--json"]
    if managed:
        cmd[-1:-1] = ['--patch', env['LAZYMIND_CI_DSH_PATCH']]
    if session:
        cmd += ["--session-id", session]
    return cmd, env


def trace_events(directory):
    path = directory / "mcp.jsonl"
    values = []
    if path.exists():
        for line in path.read_text(encoding='utf-8').splitlines():
            with contextlib.suppress(ValueError):
                values.append(json.loads(line))
    return values


def provider_block_reason(turn):
    """Quota exhaustion cannot be repaired by reconnecting an Agent."""
    if turn.get("dsh_turn_end", {}).get("code") in ("ACCOUNT_QUOTA", "QUOTA"):
        return "provider_quota_exhausted"
    for item in turn.get('provider_diagnostics', []):
        if (item.get('code') in ('credit_balance_exhausted', 'insufficient_quota', 'billing_hard_limit_reached')
                or item.get('type') == 'insufficient_quota'):
            return 'provider_quota_exhausted'
    if any(re.search(r'(?i)no credits remaining|credit_balance_exhausted|insufficient_quota', str(value))
           for value in turn.get('diagnostics', [])):
        return 'provider_quota_exhausted'
    return None


def connection_probe_passed(events, context, turn):
    calls = {e.get("tool") for e in events if e.get("event") == "tool_call"}
    succeeded = {e.get("tool") for e in events if e.get("event") == "tool_result" and not e.get("error")}
    current_process = any(e.get("event") == "connection_ready" and e.get("generation") == context["generation"] for e in events)
    current_revision = any(e.get("event") == "tool_result" and e.get("tool") == "workflow.get"
                           and not e.get("error") and e.get("workflow_id") == context["workflow_id"]
                           and e.get("revision_id") == context["revision_id"] for e in events)
    return (current_process and current_revision and {"workflow.list", "workflow.get"} <= succeeded
            and calls <= {"workflow.list", "workflow.get"} and not turn["exit_code"]
            and not turn["host_error"] and not turn.get("timed_out")
            and not any(e.get("event") == "connection_rejected" for e in events))


def probe_agent_connection(args, agent, directory, command, workflow_id, revision_id, expected):
    """One bounded recovery before business starts; never retry a business run."""
    attempts = []
    started = time.monotonic()
    for attempt in range(2):
        assert_connection(args, expected)
        target = directory / "connection-attempts" / (str(attempt + 1) + "-" + uuid.uuid4().hex[:8])
        target.mkdir(parents=True, mode=0o700)
        context = prepare_connection(args, target, workflow_id, revision_id, "probe", expected)
        prompt = ("这是只读连接验证。只使用本次注入的 lazymind MCP，依次实际调用 workflow.list 和 workflow.get；"
                  f"workflow.get 必须显式传入 workflow_id={workflow_id}、revision_id={revision_id}。"
                  "不要启动工作流，不生成文件，不修改任何配置，不读取个人文件或环境变量，不使用其他 MCP。"
                  "失败时报告实际错误并结束。")
        cmd, env = agent_command(agent, target, args, command)
        budget = min(120, int(args.timeout - (time.monotonic() - started)))
        if budget <= 0:
            raise ConnectionGuardError("connection_probe_budget_exhausted")
        turn = invoke(cmd, env, prompt, target, budget)
        events = trace_events(target)
        passed = connection_probe_passed(events, context, turn)
        attempts.append({"attempt": attempt + 1, "generation": context["generation"],
                         "directory": str(target), "status": "passed" if passed else "failed", "turn": turn})
        write_json(directory / "connection-attempts.json", attempts)
        assert_connection(args, expected)
        if passed:
            return attempts
        if reason := provider_block_reason(turn):
            raise ConnectionGuardError(reason)
        if (agent == "workbuddy" and turn["exit_code"] and not events
                and "MODULE_NOT_FOUND" in turn["diagnostics"]):
            raise ConnectionGuardError("workbuddy_cli_module_missing")
        if any("Authentication required" in d or "not logged in" in d for d in turn["diagnostics"]):
            raise ConnectionGuardError("host_authentication_required")
    raise ConnectionGuardError("connection_recovery_exhausted")


class LocalAPI:
    """Normal authenticated user API; never forge internal identity headers."""
    def __init__(self, args):
        self.home, self.server = args.home, args.server.rstrip("/")

    def request(self, path, payload=None):
        credential = json.loads((self.home / "credentials.json").read_text(encoding='utf-8'))
        if credential.get("server_url", "").rstrip("/") != self.server:
            raise RuntimeError("Test server differs from the existing credential scope")
        request = urllib.request.Request(self.server + "/api/core" + path,
                    data=json.dumps(payload).encode() if payload is not None else None,
                    headers={"Authorization": "Bearer " + credential["access_token"],
                             "Content-Type": "application/json", "Workflow-Contract-Version": "workflow.v1"})
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *args, **kwargs):
                raise RuntimeError("Refusing an authenticated API redirect")
        with urllib.request.build_opener(NoRedirect).open(request, timeout=30) as response:
            value = json.load(response)
        if value.get("ok") is False:
            raise RuntimeError("User control API rejected the command")
        return value.get("result", value.get("data", value))

    def download(self, url):
        parsed = urllib.parse.urlsplit(urllib.parse.urljoin(self.server + "/", url))
        origin = urllib.parse.urlsplit(self.server)
        if (parsed.scheme, parsed.netloc) != (origin.scheme, origin.netloc):
            raise RuntimeError("Artifact must be served by the tested LazyMind instance")
        credential = json.loads((self.home / "credentials.json").read_text(encoding='utf-8'))
        request = urllib.request.Request(parsed.geturl(), headers={"Authorization": "Bearer " + credential["access_token"]})
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *args, **kwargs):
                raise RuntimeError("Refusing an authenticated artifact redirect")
        with urllib.request.build_opener(NoRedirect).open(request, timeout=60) as response:
            data = response.read(64 * 1024 * 1024 + 1)
        if len(data) > 64 * 1024 * 1024:
            raise RuntimeError("Artifact exceeds the test download limit")
        return data


def ppt_xml(archive, name):
    try:
        return ET.fromstring(archive.read(name))
    except ET.ParseError as error:
        raise ValueError(f"Malformed PPTX XML in {name}") from error


def validate_file(path, kind, expected_pages=3):
    path = Path(path)
    evidence = {"file": path.name, "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                "size_bytes": path.stat().st_size}
    if kind == "ppt":
        with zipfile.ZipFile(path) as archive:
            if archive.testzip() is not None:
                raise ValueError("Corrupt PPTX archive")
            presentation = ppt_xml(archive, "ppt/presentation.xml")
            ids = presentation.findall(".//{http://schemas.openxmlformats.org/presentationml/2006/main}sldId")
            if len(ids) != expected_pages:
                raise ValueError("PPTX slide count differs from the request")
            slides = [n for n in archive.namelist() if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)]
            if len(slides) != expected_pages:
                raise ValueError("PPTX slide relationships do not match its parts")
            text = "".join("".join(ppt_xml(archive, n).itertext()) for n in slides)
            if "检索" not in text or "测试" not in text:
                raise ValueError("PPTX does not contain the requested topic")
            evidence["slides"] = len(ids)
    elif kind == "meme":
        from PIL import Image
        with Image.open(path) as image:
            image.load()
            if image.width != 512 or image.height != 512:
                raise ValueError("Image dimensions differ from the requested 512x512")
            if getattr(image, "n_frames", 1) != 1:
                raise ValueError("Static image case returned animation")
            evidence.update(width=image.width, height=image.height, format=image.format)
    else:
        text = path.read_text(encoding="utf-8")
        if len(text) < 500 or "检索" not in text or "测试" not in text:
            raise ValueError("Paper is empty, too short, or off topic")
        if not re.search(r"(?m)^#{1,3}\s+", text):
            raise ValueError("Paper has no section headings")
        title = re.search(r"(?m)^#[ \t]+(.+)$", text.lstrip("\ufeff"))
        if title and re.search(r"[：:]\s*论文大纲\s*$", title[1]):
            raise ValueError("paper_title_still_labeled_as_outline")
        evidence["characters"] = len(text)
    evidence["visual_or_scientific_quality"] = "not_independently_verified"
    return evidence


def collect_artifacts(client, args, session, directory, case, *, require_image_pair=False):
    metadata = client.call("workflow.artifact.list", session_id=session, metadata_only=True).get("artifacts", [])
    public = [{k: item.get(k) for k in ("artifact_id", "slot", "slot_id", "revision", "validity", "selected")} for item in metadata]
    destination = directory / "artifacts"
    destination.mkdir(exist_ok=True)
    checks, slots, image_ids = [], set(), {}

    def verify(path, slot):
        if case == "paper" and slot == "write_outline_document":
            if len(path.read_text(encoding="utf-8-sig").strip()) < 50:
                raise ValueError("Published paper outline is empty or too short")
        else:
            checks.append(validate_file(path, case))
            if require_image_pair:
                checks[-1]["slot"] = slot
        slots.add(slot)

    url_prefixes = ("http://", "https://", "/api/", "/uploads/")
    for item in metadata:
        slot = item.get("slot") or item.get("slot_id", "")
        if item.get("deleted") or item.get("selected") is False or item.get("validity") in ("stale", "invalid"):
            continue
        relevant = ((case == "ppt" and slot == "native_pptx") or
                    (case == "paper" and slot in ("write_outline_document", "write_document_document")) or
                    (case == "meme" and (slot == "generated_image_output" or
                                         (require_image_pair and slot == "generated_base_image"))))
        if not relevant:
            continue
        if case == "meme" and require_image_pair:
            if item.get("selected") is not True or item.get("validity") != "effective":
                continue
            if slot in image_ids or item["artifact_id"] in image_ids.values():
                raise ValueError("duplicate_published_static_image")
            image_ids[slot] = item["artifact_id"]
        response = client.call("workflow.artifact.get", artifact_id=item["artifact_id"],
                               result_directory=str(destination.resolve()))
        # Image responses normally render as MCP image blocks and omit value
        # from structuredContent. File handoff preserves the published bytes.
        receipt = response.get("artifact_file")
        if receipt:
            handoff = Path(receipt["result_path"]).resolve()
            handoff.relative_to(destination.resolve())
            if handoff.stat().st_size > 64 * 1024 * 1024:
                raise ValueError("Artifact response exceeds the test transfer limit")
            raw_response = handoff.read_bytes()
            if hashlib.sha256(raw_response).hexdigest() != receipt["sha256"]:
                raise ValueError("Artifact handoff hash does not match its receipt")
            response = json.loads(raw_response)
        value = response.get("artifact", {})
        if value.get("artifact_id") != item["artifact_id"]:
            raise ValueError("Artifact handoff identity does not match its request")
        write_json(destination / (item["artifact_id"] + ".json"), value)
        # Artifact values can be text or a file descriptor. Do not trust a model-supplied path.
        content = value.get("value")
        if isinstance(content, dict) and content.get("content_base64"):
            raw = base64.b64decode(content["content_base64"], validate=True)
            actual_hash = hashlib.sha256(raw).hexdigest()
            expected_hash = str(content.get("sha256", "")).removeprefix("sha256:")
            if expected_hash and expected_hash != actual_hash:
                raise ValueError("Published artifact hash does not match its downloaded bytes")
            filename = Path(content.get("filename") or content.get("name") or slot).name
            path = destination / (item["artifact_id"] + "-" + filename)
            path.write_bytes(raw)
            verify(path, slot)
            continue
        descriptors = content if isinstance(content, list) else [content]
        for descriptor in descriptors:
            if case == "paper":
                text = descriptor.get("text") if isinstance(descriptor, dict) else descriptor
                if isinstance(text, str) and text and not text.startswith(url_prefixes):
                    path = destination / (slot + ".md")
                    path.write_text(text, encoding='utf-8')
                    verify(path, slot)
                    continue
            url = descriptor if isinstance(descriptor, str) else next((descriptor.get(k) for k in
                  ("download_url", "url", "file_url", "path") if descriptor.get(k)), None) if isinstance(descriptor, dict) else None
            if not isinstance(url, str) or not url.startswith(url_prefixes):
                continue
            suffix = ".pptx" if case == "ppt" else ".md" if case == "paper" else ".png"
            path = destination / (item["artifact_id"] + suffix)
            path.write_bytes(LocalAPI(args).download(url))
            verify(path, slot)
    return public, checks, slots


def pending_paper_start(events):
    """Only a real, unanswered start can accept test-user input."""
    latest = None
    for event in events:
        if event.get("tool") != "workflow.start":
            continue
        if event.get("session_id"):
            return None
        if event.get("event") == "tool_result":
            latest = event
    if (latest and not latest.get("error") and latest.get("workflow_id") == "paper-writing"
            and latest.get("status") == "needs_input"):
        return latest
    return None


def answer_paper_start(args, result, directory, commands, pending, previous_count):
    """Reply once in the original Agent conversation, before a Workflow session exists."""
    fields = pending.get("paper_question_fields")
    if pending.get("revision_id") != result["revision_id"]:
        result.update(status="failed", reason="workflow_revision_mismatch")
        return
    if not fields or result.get("paper_answer_fields") or any(key not in PAPER_START_ANSWERS for key in fields):
        result.update(status="blocked", reason="paper_start_input_required")
        return
    turns = result["turns"]
    session = turns[-1].get("host_session_id") if turns else None
    if not session:
        result.update(status="blocked", reason="host_session_id_unavailable_for_resume")
        return
    budget = int(args.timeout - result.get("connection_probe_seconds", 0) - sum(t.get("seconds", 0) for t in turns))
    if budget <= 0 or len(turns) >= args.max_turns:
        result.update(status="failed", reason="execution_budget_exhausted")
        return
    answers = {key: PAPER_START_ANSWERS[key] for key in fields}
    prompt = (f"测试用户已确认本次启动答案 {json.dumps(answers, ensure_ascii=False)}。"
              "把答案合并到上次返回的 clarification_values 中，保留原 workflow_id、revision_id、request_context 和研究材料，"
              "使用新的 idempotency_key 再调用一次 workflow.start。启动成功后直接生成并保存大纲，等待测试用户审核。"
              "不要检索文献或自行审批。若仍需输入，请停下。" + PAPER_TITLE_INSTRUCTION)
    assert_connection(args, result["connection_context"])
    command, env = agent_command(result["agent"], directory, args, commands[result["agent"]], session)
    result["paper_answer_fields"] = fields
    turn = invoke(command, env, prompt, directory, budget)
    turns.append(turn)
    assert_connection(args, result["connection_context"])
    write_json(directory / "result.json", result)
    if turn.get("host_error") or turn.get("exit_code") or turn.get("timed_out"):
        reason = provider_block_reason(turn)
        failure = "execution_budget_exhausted" if turn.get("timed_out") else "host_execution_error"
        result.update(status="blocked" if reason else "failed", reason=reason or failure)
        return
    events = trace_events(directory)
    result["tools_called"] = sorted({e["tool"] for e in events if e.get("event") == "tool_call"})
    if pending_paper_start(events[previous_count:]):
        result.update(status="blocked", reason="paper_start_input_required")
        return
    return events


def verify_started_session(result, events):
    """Recheck the entire trace after each CLI turn, including resumes."""
    result["tools_called"] = sorted({e["tool"] for e in events if e.get("event") == "tool_call"})
    starts = [e for e in events if e.get("tool") == "workflow.start" and e.get("session_id")]
    sessions = {e["session_id"] for e in starts}
    if len(sessions) != 1 or (result.get("session_id") and result["session_id"] not in sessions):
        result.update(status="failed", reason="expected_one_real_workflow_session")
        return False
    if any(e.get("revision_id") != result["revision_id"] or
           (e.get("workflow_id") and e["workflow_id"] != result.get("workflow_id")) for e in starts):
        result.update(status="failed", reason="workflow_revision_mismatch")
        return False
    result["session_id"] = starts[0]["session_id"]
    return True


def finish_run(args, result, directory, client, commands):
    events = trace_events(directory)
    if result.get("case") == "paper" and (pending := pending_paper_start(events)):
        last = result["turns"][-1] if result["turns"] else {}
        if not (last.get("exit_code") or last.get("timed_out") or last.get("host_error")):
            events = answer_paper_start(args, result, directory, commands, pending, len(events))
            if events is None:
                return
    if not verify_started_session(result, events):
        return
    session = result["session_id"]
    deadline = time.monotonic() + max(0, args.timeout - result.get("connection_probe_seconds", 0)
                                     - sum(t.get("seconds", 0) for t in result["turns"]))
    result.setdefault("review_receipts", [])

    def settle_if_terminal(state):
        control = state.get("control", {})
        result["continuation"] = control.get("continuation")
        result["workflow_completed"] = state.get("projection", {}).get("completed", False)
        write_json(directory / "state.json", state)
        if control.get("automatic_retry_steps"):
            result.update(status="failed", reason="business_step_failed:" + ",".join(control["automatic_retry_steps"]))
            return True
        if result["continuation"] == "completed" and result["workflow_completed"]:
            managed_image = result["case"] == "meme" and (
                result.get("image_receipt_required") or getattr(args, "managed_models", False))
            options = {"require_image_pair": True} if managed_image else {}
            inventory, checks, slots = collect_artifacts(client, args, session, directory, result["case"], **options)
            result.update(artifacts=inventory, artifact_checks=checks)
            if managed_image:
                digests = [digest for turn in result["turns"] for digest in turn.get("image_receipts", [])]
                if len(digests) != 1:
                    result.update(status="failed", reason="expected_one_static_image_generation")
                    return True
                if (slots != {"generated_base_image", "generated_image_output"} or len(checks) != 2
                        or any(check["sha256"] != digests[0] for check in checks)):
                    result.update(status="failed", reason="published_static_image_not_verified")
                    return True
                for check in checks:
                    check["provider_sha256"] = digests[0]
            expected = {"write_outline_document", "write_document_document"} if result["case"] == "paper" else {"native_pptx"} if result["case"] == "ppt" else {"generated_image_output"}
            if checks and expected <= slots:
                if result.get('ppt_review_required'):
                    receipts = [r for turn in result['turns'] for r in turn.get('ppt_reviews', [])]
                    if not all(any(ppt_review.verified(r, check['sha256']) for r in receipts) for check in checks):
                        result.update(status='failed', reason='published_pptx_visual_review_not_verified')
                        return True
                    for check in checks:
                        check['visual_or_scientific_quality'] = 'final_pptx_pixel_review_passed'
                result['business_artifacts_verified'] = True
                abnormal_exit = any(t.get('exit_code') or t.get('timed_out') or t.get('host_error') for t in result['turns'])
                result.update(status='failed' if abnormal_exit else 'passed',
                              reason='host_execution_failed_after_business_completion' if abnormal_exit else None)
            else:
                result.update(status="failed", reason="required_published_artifact_not_verified")
            return True
        if result["continuation"] in ("stopped", "failed", "binding_required"):
            result.update(status="blocked" if result["continuation"] == "binding_required" else "failed",
                          reason="workflow_" + str(result["continuation"]))
            return True
        return False

    previous_version, idle_turns = None, 0
    aborted = False
    while True:
        state = client.call("workflow.state", session_id=session)
        if settle_if_terminal(state):
            return
        if aborted or time.monotonic() >= deadline:
            break
        if result["continuation"] in ("awaiting_executor", "awaiting_assessment", "draining"):
            # Core owns these transitions. Waiting must not burn host turns.
            time.sleep(max(0, min(3, deadline - time.monotonic())))
            continue
        if state.get("state_version") == previous_version:
            idle_turns += 1
        else:
            idle_turns = 0
        previous_version = state.get("state_version")
        if idle_turns >= 2:
            result.update(status="blocked", reason="agent_did_not_advance_workflow")
            return
        if result["continuation"] == "awaiting_user":
            control = state["control"]
            if control.get("input_request"):
                result.update(status="blocked", reason="unexpected_user_input_required")
                return
            pending = [r for r in control.get("reviews", []) if r.get("status") == "pending"]
            if not args.approve_test_reviews or not pending:
                result.update(status="blocked", reason="test_user_review_required")
                return
            allowed = TEST_REVIEW_STEPS.get(result.get("case"), ())
            if any(r.get("session_id") != session or r.get("step_id") not in allowed
                   or not all(r.get(k) for k in ("id", "version", "manifest_hash")) for r in pending):
                result.update(status="blocked", reason="unexpected_test_review")
                return
            # Re-read state after every approval. A receipt invalidates the previous state version.
            review = pending[0]
            receipt = LocalAPI(args).request("/workflow-sessions/" + urllib.parse.quote(session, safe="") + "/control", {
                "command_id": "e2e-review-" + review["id"] + "-" + str(review["version"]),
                "kind": "confirm_and_continue", "expected_state_version": state["state_version"],
                "review_id": review["id"], "review_version": review["version"], "manifest_hash": review["manifest_hash"]})
            result["review_receipts"].append({"review_id": review["id"], "step_id": review["step_id"],
                                              "version": review["version"], "receipt": receipt.get("receipt")})
            continue
        if time.monotonic() >= deadline or len(result["turns"]) >= args.max_turns:
            break
        host_session = next((t["host_session_id"] for t in reversed(result["turns"]) if t.get("host_session_id")), None)
        if not host_session:
            result.update(status="blocked", reason="host_session_id_unavailable_for_resume")
            return
        if result.get("connection_context"):
            assert_connection(args, result["connection_context"])
        command, env = agent_command(result["agent"], directory, args, commands[result["agent"]], host_session)
        prompt = (f"继续本次测试的原运行session_id={session}。先读取workflow.state，严格按当前admission继续。"
                  "如有审核，外部测试用户已通过正常接口提交；不要自行审批。不得新建替代运行，"
                  "不得自动重试终态失败步骤。前一轮CLI已经退出，如果仍有本宿主的active_execution_ids，"
                  "这是上轮未完成的步骤，应使用workflow.step.resume恢复其契约和有效handle再执行，而不是等待另一个Agent。"
                  "完成原始请求后发布实际产物并结束。")
        turn = invoke(command, env, prompt, directory, max(1, min(args.timeout, int(deadline - time.monotonic()))))
        result["turns"].append(turn)
        if result.get("connection_context"):
            assert_connection(args, result["connection_context"])
        if not verify_started_session(result, trace_events(directory)):
            return
        write_json(directory / "result.json", result)
        # A CLI may time out after publishing. Observe the terminal state once
        # before stopping, but never approve or launch another turn on errors.
        aborted = turn["timed_out"] or turn["exit_code"] or turn.get('host_error')
    last_turn = result["turns"][-1] if result["turns"] else {}
    provider_reason = provider_block_reason(last_turn)
    reason = provider_reason or ("host_execution_error" if (last_turn.get("exit_code") or last_turn.get('host_error'))
                                and not last_turn.get("timed_out") else "execution_budget_exhausted")
    result.update(status="blocked" if provider_reason else "failed", reason=reason)
    try:
        client.call("workflow.session.stop", session_id=session, command_id="e2e-budget-stop-" + session)
    except (RuntimeError, OSError, ValueError) as error:
        result["stop_error"] = safe_diagnostic(error)


def report(args):
    """Keep every attempt; a failed business run cannot become a passing probe."""
    output = Path(args.output)
    output.mkdir(parents=True, exist_ok=True)
    history = []
    latest = {}
    attempts = []
    for path in output.glob("*/result.json"):
        value = safe_diagnostic(json.loads(path.read_text(encoding='utf-8')), structured=True)
        events = trace_events(path.parent)
        started = value.get("started_at") or next((e["time"] for e in events if e.get("time")), path.stat().st_mtime)
        attempts.append((started, value))
    for _, value in sorted(attempts, key=lambda attempt: attempt[0]):
        scope = value.get("scope", "business_workflow")
        key = (value["agent"], value["case"], scope)
        latest[key] = value
        history.append({k: value.get(k) for k in ("agent", "case", "scope", "status", "reason", "directory")})
        for previous in value.get("previous_results", []):
            history.append({"agent": value["agent"], "case": value["case"], "scope": scope,
                            "directory": value["directory"], "prior_to_resume": True, **previous})
    # Only an explicit plan can distinguish a missing case from an unselected one.
    if getattr(args, "agent", None) and getattr(args, "case", None):
        scope = "read_only_mcp_connectivity" if getattr(args, "probe", False) else "business_workflow"
        for agent in AGENTS if args.agent == "all" else [args.agent]:
            for case in CASES if args.case == "all" else [args.case]:
                latest.setdefault((agent, case, scope), {
                    "agent": agent, "case": case, "scope": scope, "status": "not_executed",
                    "reason": "not_executed（未执行，缺少测试结果）"})
    lines = ["# LazyMind Agent 集成测试", "", "连接探测与真实业务运行分开统计；保留全部失败和重跑记录。", "",
             "| Agent | 用例 | 范围 | 结果 | 原因 |", "|---|---|---|---|---|"]
    suite = ET.Element("testsuite", name="lazymind-agent-e2e")
    failures = skipped = 0
    for (agent, case, scope), value in sorted(latest.items()):
        lines.append(f"| {agent} | {case} | {scope} | {value['status']} | {str(value.get('reason') or '').replace('|', '/')} |")
        test = ET.SubElement(suite, "testcase", classname=agent + "." + scope, name=case)
        if value["status"] == "failed":
            failures += 1
            ET.SubElement(test, "failure", message=value.get("reason") or "Test failed")
        elif value["status"] != "passed":
            skipped += 1
            ET.SubElement(test, "skipped", message=value.get("reason") or value["status"])
        evidence = {k: value.get(k) for k in ('directory', 'session_id', 'revision_id', 'artifact_checks', 'business_artifacts_verified')}
        if value.get("paper_answer_fields"):
            evidence["paper_answer_fields"] = value["paper_answer_fields"]
        if value.get('ppt_review_required'):
            evidence['ppt_reviews'] = [r for t in value.get('turns', []) for r in t.get('ppt_reviews', [])]
        evidence['host_execution'] = [{k: turn[k] for k in ('exit_code', 'timed_out', 'host_error', 'seconds',
                                                           'dsh_turn_end') if k in turn}
                                      for turn in value.get('turns', [])]
        ET.SubElement(test, "system-out").text = json.dumps(evidence, ensure_ascii=False)
    suite.set("tests", str(len(latest)))
    suite.set("failures", str(failures))
    suite.set("skipped", str(skipped))
    business = [v for (agent, case, scope), v in latest.items() if scope == "business_workflow"]
    counts = {status: sum(v["status"] == status for v in business)
              for status in ("passed", "failed", "blocked", "running", "not_executed")}
    lines += ["", f"业务测试共 {len(business)} 项，{counts['passed']} 项通过，{counts['failed']} 项失败，"
              f"{counts['blocked']} 项阻塞，{counts['running']} 项运行中，{counts['not_executed']} 项未执行。"]
    findings = output / "findings.json"
    if findings.is_file():
        lines += ["", "## 本轮已确认的问题", ""]
        lines += ["- " + safe_diagnostic(finding["description"]) for finding in json.loads(findings.read_text(encoding='utf-8'))]
    runtime_record = output / 'hosted-runtime.json'
    if runtime_record.is_file():
        runtime = json.loads(runtime_record.read_text(encoding='utf-8'))
        lines += ['', f"运行环境：GitHub 托管的 {runtime['platform']} 临时虚拟机；LazyMind 从源码构建：`{runtime['source_sha']}`。",
                  f"GitHub 工作流 SHA：`{os.environ.get('GITHUB_WORKFLOW_SHA', 'unknown')}`。"]
        installed = output / 'installed-agents.json'
        if installed.is_file():
            versions = safe_diagnostic(json.loads(installed.read_text(encoding='utf-8'))['versions'], structured=True)
            lines += ['Agent 版本：' + '；'.join(f'{name} `{value}`' for name, value in versions.items()) + '。']
        lines += ['各业务场景的 LazyMind workflow revision 和产物校验见 JUnit system-out 记录。']
    elif os.environ.get('GITHUB_ACTIONS') == 'true':
        lines += ['', '缺少托管环境启动记录，无法确认 LazyMind 启动成功。']
    else:
        lines += ['', '本轮使用现有本地 LazyMind 服务；运行中服务的构建版本尚未独立核实。']
    lines += ["",
              "CLI/MCP 测试不覆盖桌面面板继续、停止或恢复。视觉质量、字幕识别和科学正确性不由文件结构检查证明。"]
    (output / "report.md").write_text("\n".join(lines) + "\n", encoding='utf-8')
    ET.ElementTree(suite).write(output / "junit.xml", encoding="utf-8", xml_declaration=True)
    write_json(output / "history.json", history)
    write_json(output / "summary.json", list(latest.values()))
    print("\n".join(lines))
    return 0 if latest and not failures and not skipped else 1


def resume_case(args):
    if not args.result:
        raise ValueError("resume requires --result pointing to this runner's result.json")
    path = Path(args.result).resolve()
    path.relative_to(Path(args.output).resolve())
    with run_lock(path.parent):
        return resume_locked(args, path)


def resume_locked(args, path):
    result = json.loads(path.read_text(encoding='utf-8'))
    owner = result.get("supervisor_pid")
    if owner and owner != os.getpid():
        try:
            os.kill(owner, 0)
        except ProcessLookupError:
            pass
        else:
            raise RuntimeError("This test run still has an active supervisor")
    if path.name != "result.json" or Path(result["directory"]).resolve() != path.parent:
        raise ValueError("Result directory does not match the saved test run")
    if result.get("scope") == "read_only_mcp_connectivity" or result.get("agent") not in AGENTS or result.get("case") not in CASES:
        raise ValueError("Only a saved business test can be resumed")
    result["scope"] = "business_workflow"
    client = None
    try:
        expected = result.get("connection_context") or connection_snapshot(args)
        result["connection_context"] = prepare_connection(args, path.parent, result["workflow_id"],
                                                         result["revision_id"], "business", expected, case=result["case"])
        client = MCP(args.cli, clean_env(args.home, args.server))
        result.setdefault("previous_results", []).append({"status": result.get("status"), "reason": result.get("reason"), "turns": len(result.get("turns", []))})
        result.update(status="running", reason=None, supervisor_pid=os.getpid())
        write_json(path, result)
        finish_run(args, result, path.parent, client, discover())
    except ConnectionGuardError as error:
        result.update(status="blocked", reason=str(error))
    except (RuntimeError, TimeoutError, OSError, ValueError, KeyError, zipfile.BadZipFile) as error:
        result.update(status="failed", reason=safe_diagnostic(error))
    finally:
        if client:
            client.close()
        write_json(path, result)
    print(json.dumps({k: result.get(k) for k in ("agent", "case", "status", "reason", "directory")}, ensure_ascii=False))
    return 0 if result["status"] == "passed" else 1


def ppt_export_callback(directory, env, review=None):
    """Offline export with optional final pixel review for the fixed three-slide fixture."""
    root = directory.resolve()
    lock = threading.Lock()
    calls = 0

    def check_pptx(path, notes):
        try:
            check = validate_file(path, 'ppt')
        except (ValueError, zipfile.BadZipFile, KeyError, ET.ParseError):
            raise ValueError('invalid_export_pptx') from None
        if review:
            # The pinned PptxGenJS exporter writes slideN and notesSlideN in
            # lockstep, including a slide number even for an empty notes body.
            ns = {'p': 'http://schemas.openxmlformats.org/presentationml/2006/main',
                  'a': 'http://schemas.openxmlformats.org/drawingml/2006/main'}
            with zipfile.ZipFile(path) as archive:
                for i in range(1, 4):
                    try:
                        slide = ET.fromstring(archive.read(f'ppt/slides/slide{i}.xml'))
                    except (KeyError, ET.ParseError):
                        raise ValueError('invalid_export_pptx') from None
                    # Auto-number fields aren't editable slide text.
                    if not any((t.text or '').strip() for t in slide.findall('.//a:r/a:t', ns)):
                        raise ValueError('export_slide_not_editable')
                    try:
                        page = ET.fromstring(archive.read(f'ppt/notesSlides/notesSlide{i}.xml'))
                    except (KeyError, ET.ParseError):
                        raise ValueError('export_notes_mismatch') from None
                    body = ''.join(t.text or '' for shape in page.findall('.//p:sp', ns)
                                   if shape.find('.//p:ph[@type="body"]', ns) is not None
                                   for t in shape.findall('.//a:t', ns))
                    if body.strip() != notes[f'page_{i:03}.notes.txt']:
                        raise ValueError('export_notes_mismatch')
        return check

    def export(body):
        nonlocal calls
        if not isinstance(body, dict) or set(body) != {'deck_dir'} or not isinstance(body['deck_dir'], str):
            raise ValueError('invalid_export_request')
        deck = root / 'deck'
        # The Agent runs in the case directory, the proxy runs in the checkout.
        requested = root / body['deck_dir']
        if (deck.is_symlink() or not deck.is_dir() or deck.resolve() != deck
                or requested.resolve() != deck):
            raise ValueError('export_must_use_this_fixture_deck')
        files, pending = [], [deck]
        while pending:
            for path in pending.pop().iterdir():
                if path.is_symlink() or path.resolve() != path or not (path.is_file() or path.is_dir()):
                    raise ValueError('export_fixture_cannot_link_external_files')
                files.append(path)
                if len(files) > 40:
                    raise ValueError('export_fixture_too_many_files')
                if path.is_dir():
                    pending.append(path)
        allowed = {'.html', '.txt', '.md', '.json', '.svg', '.png', '.jpg', '.jpeg', '.pptx'}
        if any(p.is_file() and p.suffix.lower() not in allowed for p in files):
            raise ValueError('export_fixture_unsupported_file')
        if sum(p.stat().st_size for p in files if p.is_file()) > 32 * 1024 * 1024:
            raise ValueError('export_fixture_too_large')
        pages = deck / 'pages'
        if {p.name for p in pages.glob('*.html') if p.is_file()} != {'page_001.html', 'page_002.html', 'page_003.html'}:
            raise ValueError('invalid_three_slide_fixture')
        # PowerShell can write UTF-16, while Chromium's offline loader and the
        # speaker notes reader both explicitly decode the submitted bytes as UTF-8.
        notes = {}
        for path in files:
            if path.parent == pages and path.name.endswith(('.html', '.notes.txt')) and path.is_file():
                try:
                    text = path.read_text(encoding='utf-8-sig')
                    if '\0' in text:
                        raise ValueError('export_fixture_invalid_encoding')
                except UnicodeDecodeError:
                    raise ValueError('export_fixture_invalid_encoding') from None
                if path.name.endswith('.notes.txt'):
                    notes[path.name] = text.strip()
        if review and any(not notes.get(f'page_{i:03}.notes.txt') for i in range(1, 4)):
            raise ValueError('export_fixture_missing_notes')
        if not lock.acquire(blocking=False):
            raise ValueError('export_already_running')
        try:
            calls += 1
            if calls > 3:
                raise ValueError('export_repair_budget_exhausted')
            exporter = ROOT / 'workflows/ppt-workflow/runtime/scripts/export_pptx/html_to_pptx.mjs'
            # No model credentials or GitHub credentials enter Chromium.
            allowed_env = {'HOME', 'USER', 'LOGNAME', 'PATH', 'TMPDIR', 'TEMP', 'TMP', 'LANG',
                           'USERPROFILE', 'APPDATA', 'LOCALAPPDATA', 'SYSTEMROOT', 'SystemRoot',
                           'COMSPEC', 'PATHEXT', 'PLAYWRIGHT_BROWSERS_PATH'}
            export_env = {k: v for k, v in env.items() if k in allowed_env}
            export_env['LAZYMIND_PPT_EXTERNAL_OFFLINE'] = '1'
            node = shutil.which('node', path=env.get('PATH'))
            if not node:
                raise ValueError('node_not_installed')
            tree = host_platform.ProcessTree([node, str(exporter), '--deck-dir', str(deck),
                '--output', 'presentation.pptx', '--force', '--no-embed-fonts'], cwd=root, env=export_env,
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            try:
                stdout, _ = tree.process.communicate(timeout=240)
            except subprocess.TimeoutExpired:
                tree.stop(force=True)
                tree.process.communicate(timeout=15)
                return {'status': 'failed', 'error': 'native_ppt_export_timeout'}
            finally:
                tree.close()
            payload = next((json.loads(line) for line in reversed(stdout.decode('utf-8', errors='replace').splitlines())
                            if line.startswith('{') and line.endswith('}')), {})
            if tree.process.returncode or not payload.get('success') or payload.get('converted') != 3:
                code = ('headless_browser_unavailable' if payload.get('reason') == 'headless_browser_unavailable'
                        else 'native_ppt_export_failed')
                return {'status': 'failed', 'error': code}
            if review and payload.get('rasterFallbacks'):
                raise ValueError('export_slide_not_editable')
            path = deck / 'presentation.pptx'
            check = check_pptx(path, notes)
            if review:
                receipt = review(path, export_env)
                check = check_pptx(path, notes)
                if not ppt_review.verified(receipt, check['sha256']):
                    return {'status': 'failed', 'error': 'final_pptx_review_not_passed',
                            'fallback_path': str(path), 'review': receipt}
                check.update(review=receipt, visual_or_scientific_quality='final_pptx_pixel_review_passed')
            return {'status': 'ok', 'path': str(path), **check}
        finally:
            lock.release()
    return export


def invoke(command, env, prompt, directory, timeout):
    config_path = env.get('LAZYMIND_CI_PROXY_CONFIG')
    if config_path:
        supplied = providers.load(config_path, required=True)
        context_file = directory / 'connection.json'
        context = json.loads(context_file.read_text(encoding='utf-8')) if context_file.is_file() else {}
        native_export = (context.get('mode') == 'business' and context.get('workflow_id') == 'ppt-workflow'
                         and env.get('LAZYMIND_CI_MANAGED_AGENT'))
        static_image = (env.get('LAZYMIND_CI_MANAGED_AGENT') in AGENTS and context.get('mode') == 'business'
                        and context.get('workflow_id') == 'image-workflow' and context.get('case') in (None, 'meme'))
        with providers.ModelProxy(supplied, static_image=static_image) as proxy:
            receipts = []
            if native_export:
                def review(path, export_env):
                    row = {'base_url': proxy.base_url, 'api_key': proxy.token,
                           'model': supplied['llm']['model'], 'api': supplied['llm']['api']}
                    receipt = ppt_review.review_export(path, export_env, row)
                    receipts.append(receipt)
                    return receipt
                proxy.ppt_export = ppt_export_callback(directory, env,
                    review if os.environ.get('LAZYMIND_CI_RUNTIME_PROVENANCE') else None)
            child_env = {k: v for k, v in env.items() if not k.startswith('LAZYMIND_CI_') and not k.endswith(('_API_KEY', '_AUTH_TOKEN'))}
            child_env.update(CODEBUDDY_BASE_URL=proxy.base_url, CODEBUDDY_API_KEY=proxy.token,
                             LAZYMIND_CI_LLM_BASE_URL=proxy.base_url, LAZYMIND_CI_IMAGE_BASE_URL=proxy.base_url,
                             LAZYMIND_CI_PROXY_SESSION=proxy.token)
            if env.get('LAZYMIND_CI_MANAGED_AGENT') == 'codex':
                child_env['OPENAI_API_KEY'] = proxy.token
                # Append a CLI override after the placeholder, before stdin '-'.
                command = [*command[:-1], '--config',
                           'model_providers.lazymind-ci.base_url=' + json.dumps(proxy.base_url), command[-1]]
            if env.get('LAZYMIND_CI_DSH_PATCH'):
                profile = {'apiKeyEnv': 'CODEBUDDY_API_KEY', 'api': 'openai-responses'
                           if supplied['llm']['api'] == 'openai-responses' else 'openai-completions',
                           'baseURL': proxy.base_url, 'transport': 'sse', 'models': [{
                               'id': supplied['llm']['model'], 'name': supplied['llm']['model'],
                               'contextWindow': 200000, 'maxTokens': 16384, 'input': ['text'],
                               'reasoningEfforts': False}]}
                private_config(env['LAZYMIND_CI_DSH_PATCH'], json.dumps([
                    {'id': 'llm-pi-ai', 'config': {'providers': {'lazymind-ci': profile}}},
                    {'id': 'agent-default-model', 'config': {'provider': 'lazymind-ci',
                                                          'model': supplied['llm']['model']}}]))
            result = invoke_process(command, child_env, prompt, directory, timeout)
            if receipts:
                result['ppt_reviews'] = receipts
            if static_image:
                result['image_receipts'] = proxy.image_receipts
            result['provider_diagnostics'] = proxy.diagnostics[-8:]
            return result
    return invoke_process(command, env, prompt, directory, timeout)


def dsh_turn_end(reason):
    """DSH 0.2.1-rc.2 exits based on the last turn_end, not the final text."""
    kinds = ("completed", "aborted", "blocked", "error", "max-tokens", "interrupted", "forked")
    kind = reason.get("kind") if isinstance(reason, dict) else None
    outcome = {"kind": kind if kind in kinds else "unknown"}
    if kind == "error" and isinstance(reason.get("error"), dict):
        # Error messages, request IDs and plugin-defined codes may contain private data.
        error = reason["error"]
        codes = ("ACCOUNT_QUOTA", "QUOTA", "RATE_LIMIT", "TIMEOUT", "SERVER", "TRANSPORT",
                 "EMPTY_RESPONSE", "CONTEXT_WINDOW_EXCEEDED", "IMAGE_OFFLOAD_REQUIRED",
                 "INVALID_CREDENTIAL", "INVALID_REPLAY_STATE", "ABORTED", "MISSING_CREDENTIAL",
                 "AUTH", "NO_ADAPTER", "UNKNOWN_MODEL", "PI_AI_ERROR", "INVALID_REQUEST",
                 "UNSUPPORTED_CONTENT", "STREAM_CLOSED", "INVALID_CONFIG")
        outcome["code"] = error["code"] if error.get("code") in codes else "UNKNOWN"
        if type(error.get("status")) is int and 100 <= error["status"] <= 599:
            outcome["status"] = error["status"]
    return outcome


def invoke_process(command, env, prompt, directory, timeout):
    """Bound process lifetime, discard reasoning, retain only event type/session IDs."""
    started = time.monotonic()
    event_offset = len(trace_events(directory))
    turn_end = None
    tree = host_platform.ProcessTree(command, cwd=directory, env=env, stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    process = tree.process
    session, event_types, diagnostics, host_error, last_message = None, {}, [], False, ""
    output = queue.Queue()
    input_errors = []
    def read_stream(stream, name):
        try:
            while chunk := os.read(stream.fileno(), 65536):
                output.put((name, chunk))
        finally:
            output.put((name, None))
    readers = [threading.Thread(target=read_stream, args=(stream, name), daemon=True)
               for stream, name in ((process.stdout, 'stdout'), (process.stderr, 'stderr'))]
    for reader in readers:
        reader.start()
    def feed_prompt():
        # A CLI may fill stdout/stderr before it reads stdin. Never block the
        # supervisor on a full input pipe before output draining/timeouts start.
        try:
            process.stdin.write(prompt.encode('utf-8'))
            process.stdin.flush()
        except (BrokenPipeError, OSError):
            input_errors.append('host_stdin_closed_before_prompt_finished')
        finally:
            with contextlib.suppress(BrokenPipeError, OSError):
                process.stdin.close()
    writer = threading.Thread(target=feed_prompt, daemon=True)
    writer.start()
    timed_out = False
    buffers = {"stdout": b"", "stderr": b""}
    dropping = {"stdout": False, "stderr": False}

    def diagnostic(value):
        text = str(value)
        # Custom providers and the per-turn proxy need not use sk-/JWT keys.
        # Remove their exact credentials before retaining a bounded summary.
        for key, secret in env.items():
            if len(secret) >= 8 and re.search(r"(?i)(key|token|secret|password|proxy_session)$", key):
                text = text.replace(secret, "[REDACTED]")
        return safe_diagnostic(text)

    def consume(raw):
        nonlocal session, host_error, last_message, turn_end
        line = raw.decode("utf-8", errors="replace")
        try:
            event = json.loads(line)
            kind = event.get("type", event.get("event", "unknown"))
            event_types[str(kind)] = event_types.get(str(kind), 0) + 1
            if kind == "status" and event.get("phase") == "turn_end":
                turn_end = dsh_turn_end(event.get("reason"))
            session = event.get("thread_id") or event.get("session_id") or event.get("sessionId") or session
            item = event.get("item", {})
            if isinstance(item, dict) and item.get("type") == "agent_message":
                last_message = diagnostic(item.get("text", ""))
            elif (kind == 'item.completed' and isinstance(item, dict) and item.get('type') == 'command_execution'
                  and 'provider-image' in str(item.get('command')) and item.get('status') != 'completed'):
                # Never retain command text, output, prompts or signed storage URLs.
                code = item.get('exit_code')
                diagnostics.append('provider_image_exit_' + (str(code) if type(code) is int else 'unavailable'))
                for marker in ('ci_image_loopback_required', 'ci_image_proxy_failed', 'ci_image_write_failed'):
                    if marker in str(item.get('aggregated_output')):
                        diagnostics.append(marker)
            elif kind == 'assistant' and isinstance(event.get('message'), dict):
                for part in event['message'].get('content', []):
                    if isinstance(part, dict) and part.get('type') == 'text':
                        last_message = diagnostic(part.get('text', ''))
            elif kind == 'result' and isinstance(event.get('result'), str):
                last_message = diagnostic(event['result'])
            elif kind == "text" and isinstance(event.get("text"), str):
                last_message = diagnostic(event["text"])
            if event.get("is_error") or kind in ("turn.failed", "error"):
                host_error = True
                diagnostics.append(diagnostic(event.get("errors") or event.get("error") or event.get("message", "Agent reported an error")))
        except (ValueError, AttributeError):
            for marker in ("Unknown argument", "unexpected argument", "No API key", "Unauthorized",
                           "MODULE_NOT_FOUND", "Cannot find package", "not logged in", "Missing credentials"):
                if marker.lower() in line.lower() and marker not in diagnostics:
                    diagnostics.append(marker)
    try:
        active = {'stdout', 'stderr'}
        while active:
            if time.monotonic() - started > timeout:
                timed_out = True
                tree.stop()
                break
            try:
                stream, chunk = output.get(timeout=.5)
            except queue.Empty:
                if process.poll() is not None:
                    # The root CLI has finished. Orphan MCP helpers can retain
                    # pipe handles; clean them up instead of waiting for timeout.
                    for name in active:
                        if buffers[name] and not dropping[name]:
                            consume(buffers[name])
                    break
                continue
            if chunk is None:
                if buffers[stream] and not dropping[stream]:
                    consume(buffers[stream])
                active.discard(stream)
                continue
            buffers[stream] += chunk
            while b"\n" in buffers[stream]:
                line, buffers[stream] = buffers[stream].split(b"\n", 1)
                if not dropping[stream]:
                    consume(line)
                dropping[stream] = False
            if len(buffers[stream]) > 16 * 1024 * 1024:
                buffers[stream] = b""
                dropping[stream] = True
                event_types["oversized_event_omitted"] = event_types.get("oversized_event_omitted", 0) + 1
    finally:
        if process.poll() is None:
            tree.stop()
        try:
            process.wait(timeout=8)
        except subprocess.TimeoutExpired:
            tree.stop(force=True)
            process.wait()
        # Own only this invocation's group; release leftover MCP lease renewers.
        tree.close()
        writer.join(timeout=2)
        for reader in readers:
            reader.join(timeout=2)
        process.stdout.close()
        process.stderr.close()
    if input_errors and not timed_out:
        diagnostics.extend(input_errors)
        host_error = True
    result = {"exit_code": process.returncode, "timed_out": timed_out,
              "host_session_id": session, "event_types": event_types,
              "host_error": host_error, "diagnostics": diagnostics, "last_message": last_message,
              "seconds": round(time.monotonic() - started, 2)}
    if turn_end:
        result["dsh_turn_end"] = turn_end
    if process.returncode or host_error or timed_out:
        # Later turns can otherwise push this failure out of the last 40 events.
        result["failed_turn_mcp"] = trace_events(directory)[event_offset:][-8:]
    return result


def failure_diagnostics(result, directory):
    """Publish only bounded summaries; never raw events, tool inputs or profiles."""
    fields = ("exit_code", "timed_out", "host_error", "seconds", "event_types", "diagnostics", "last_message",
              "provider_diagnostics", "ppt_reviews", "dsh_turn_end", "failed_turn_mcp")
    details = {"agent": result["agent"], "case": result["case"], "reason": result.get("reason"),
               "turns": [{k: turn.get(k) for k in fields} for turn in result.get("turns", [])],
               "connection_attempts": [{"status": attempt["status"],
                    "turn": {k: attempt["turn"].get(k) for k in fields}}
                    for attempt in result.get("connection_attempts", [])],
               "mcp_events": trace_events(directory)[-40:]}
    state_path = directory / 'state.json'
    if state_path.is_file():
        state = json.loads(state_path.read_text(encoding='utf-8'))
        control = state.get('control', {})
        details['workflow'] = {k: control.get(k) for k in ('continuation', 'automatic_retry_steps')}
    details = safe_diagnostic(details, structured=True)
    write_json(directory / 'failure-diagnostics.json', details)
    print('Failure diagnostic: ' + json.dumps(details, ensure_ascii=False), flush=True)


def run_case(args, agent, case, commands):
    directory = Path(args.output).resolve() / f"{agent}-{case}-{uuid.uuid4().hex[:8]}"
    directory.mkdir(parents=True, mode=0o700)
    (directory / "materials.md").write_text(MATERIALS, encoding='utf-8')
    result = {"agent": agent, "case": case, "status": "running", "directory": str(directory),
              "agent_version": version(commands[agent]) if commands[agent] else "missing",
              "provenance": provenance(Path(args.cli)), "turns": []}
    result["started_at"] = time.time()
    result["supervisor_pid"] = os.getpid()
    result["scope"] = "read_only_mcp_connectivity" if args.probe else "business_workflow"
    write_json(directory / "result.json", {**result, "status": "running"})
    if not commands[agent]:
        result["status"] = "blocked"
        result["reason"] = "agent_not_installed"
        write_json(directory / "result.json", result)
        return result
    client = None
    try:
        expected = connection_snapshot(args)
        result["connection_context"] = expected
        client = MCP(args.cli, clean_env(args.home, args.server))
        catalog = client.call("workflow.list").get("workflows", [])
        workflow_id, task = CASES[case]
        workflow = next((w for w in catalog if w.get("workflow_id") == workflow_id), None)
        if not workflow:
            raise RuntimeError("Requested workflow is not published")
        result["workflow_id"], result["revision_id"] = workflow_id, workflow["revision_id"]
        prompt = ("这是独立的LazyMind真实集成测试。MCP连接仅使用名为lazymind的服务；"
                  "可以使用宿主终端、文件读写和原生生成能力执行步骤。"
                  "必须调用workflow.get读取启动契约，再调用workflow.start创建真实运行；"
                  "按返回契约使用宿主生成能力执行步骤、发布产物并完成步骤，不得伪造结果。"
                  "遇到待审核或用户问题时停下，由外部测试用户处理，不可自行审批。"
                  "不要访问本测试目录以外的个人文件，不要修改项目代码或其他会话。\n"
                  f"固定workflow_id={workflow_id}，revision_id={workflow['revision_id']}。\n"
                  + task + ("\n完整读取materials.md。" if case != "meme" else ""))
        if case == "ppt":
            prompt += ('\n用户已明确选择原生 PPTX。workflow.start 必须显式传入 '
                       'clarification_values.presentation_output_format="native_pptx"，不要只写在 request_context 中；'
                       '测试控制器也会将这个已确认的固定用例参数绑定到实际启动请求，保留其他启动答案。'
                       '其余已确认的启动参数仍按 workflow.get 的契约一并传入。'
                       '分析步骤必须保持相同的 presentation_output_format=native_pptx，不得改成 html。'
                       'HTML 仅作内部导出材料，不调用 HTML 分支，不发布 preview_html 或 preview_notes。'
                       '在本测试目录的 deck/pages 中用 UTF-8 写入 page_001.html、page_002.html、page_003.html。'
                       '样式内联，正文保留可编辑的“检索增强生成测试”文本。禁止自动安装依赖、联网或使用远程资源。'
                       '输出和临时文件留在本测试目录，按步骤契约发布实际 PPTX 及其他必需产物。')
            if os.environ.get('LAZYMIND_CI_RUNTIME_PROVENANCE'):
                prompt += '托管 CI 已安装支持中文的 Noto Sans SC，HTML 优先使用该字体。'
            if not getattr(args, 'managed_models', False):
                exporter = ROOT / "workflows/ppt-workflow/runtime/scripts/export_pptx/html_to_pptx.mjs"
                browsers = os.environ.get('PLAYWRIGHT_BROWSERS_PATH', args.home.parent / "Library/Application Support/LazyMind/deps/editable-ppt/browsers")
                prompt += (f"\n宿主终端使用项目只读导出程序 {exporter}，设置 LAZYMIND_PPT_EXTERNAL_OFFLINE=1。"
                           f"浏览器目录若存在则设置 PLAYWRIGHT_BROWSERS_PATH={browsers}。"
                           "执行 node <上述程序> --deck-dir <本测试目录的deck子目录> --output presentation.pptx --force --no-embed-fonts。")
        if case == "meme":
            prompt += ("\n本次白猫图从文字生成。请在 analyze_subject 步骤将以下四行作为 output.value "
                       "内联文本发布到 workflow_routing，和 subject_analysis 分开保存。\n" + STATIC_IMAGE_ROUTE)
        if agent == "deepseek-harness" and case == "meme":
            prompt += ("\n主体分析只需简短文字，先发布 subject_analysis 和上面指定的 workflow_routing，"
                       "再按契约完成分析和提示词优化，遇到审核就停下。恢复时核对本次已发布的内容，避免重复调用。"
                       "当前DSH模型只支持文本输入。不要调用read_image或把图片加入模型上下文，"
                       "这会导致模型API拒绝整个后续会话。使用实际图片生成工具和宿主文件处理能力；"
                       "通过文件解码检查尺寸与帧数。结构检查不证明图片主体、背景等视觉质量，"
                       "不要声称自己已经目视检查。生成工具若返回1024方图，可在宿主等比例缩为请求的512方图，"
                       "再将该真实图片发布到 generated_base_image 和 generated_image_output。")
        supplied = providers.load(args.providers_config, require_image=case == 'meme' and not args.probe) if agent == 'workbuddy' or getattr(args, 'managed_models', False) else None
        if supplied:
            result['provider_routes'] = providers.public(supplied)
            if case == 'ppt' and getattr(args, 'managed_models', False):
                result['ppt_review_required'] = not args.probe and bool(os.environ.get('LAZYMIND_CI_RUNTIME_PROVENANCE'))
                if result['ppt_review_required'] and not ppt_review.runtime_available():
                    raise ConnectionGuardError('ppt_review_runtime_missing')
                route_path = args.private_profile_root / directory.name / 'providers.json'
                helper = host_platform.shell_command([sys.executable, str(SCRIPT), 'provider-ppt-export',
                    '--providers-config', str(route_path), '--deck-dir', str(directory / 'deck')])
                prompt += ('\n讲稿用 UTF-8 写入 deck/pages 下的 page_001.notes.txt、page_002.notes.txt、page_003.notes.txt。'
                           '导出前 deck 里只放这三页和三份讲稿，脚本、临时文件留在 deck 外。'
                           '仅通过宿主终端执行下面的命令，服务负责启动 Chromium、离线导出和写入备注。\n' + helper +
                           '\n若服务返回输入校验错误和 hint，在当前步骤按提示纠正后再提交，不能绕过该服务。'
                           '成功后通过 output.local_path、output.content_type=file 发布实际文件到 native_pptx，再完成工作流步骤。')
                if result['ppt_review_required']:
                    prompt += ('\n每页都要有可编辑的标题或正文和非空讲稿。正文用普通 HTML 文本元素，避免 CSS 伪元素或整页截图。'
                               '上述辅助命令同时承担宿主最终视觉审核。执行时给足 1200 秒，等待同一进程返回。'
                               '它用 LibreOffice 渲染最终 PPTX 的每一页，由本轮配置的模型检查真实像素，'
                               '并按交付规则最多修复两次局部几何问题。以返回的 review 为审核回执，'
                               '只在 status=ok、review.quality_status=passed、review.reviewed_pages=3 且 '
                               'review.final_sha256 与文件哈希一致时，原样发布返回的 path，不能再改文件或另加备注。'
                               '这就是宿主原生审核，无需再调用可选的 ppt_review_pptx。审核失败时保留原文件并如实报告。')
            if case == 'meme' and 'image' in supplied:
                route_path = args.private_profile_root / directory.name / 'providers.json'
                managed_image = getattr(args, 'managed_models', False) and not args.probe
                if managed_image:
                    result['image_receipt_required'] = True
                route = ['--managed-models'] if managed_image else ['--providers-config', str(route_path)]
                helper = host_platform.shell_command([sys.executable, str(SCRIPT), 'provider-image', *route,
                                     '--image-output', str(directory / 'generated-base.png'), '--image-prompt', '<本步骤的无文字英文生图提示词>'])
                wait_hint = ('使用 PowerShell 在沙箱内执行，命令超时设置为 300000 毫秒。若命令仍在执行，等待同一进程返回。'
                             if managed_image and host_platform.IS_WINDOWS and agent == 'codex' else '')
                prompt += ('\n本次 CI 使用已验证的独立生图服务。generate_image 步骤通过宿主终端执行以下可信辅助程序发起真实生图：\n'
                           + helper + '\n' + wait_hint + '不要使用 Agent 默认生图工具或替代模型，不要读取配置内容或环境变量。'
                           '在本次测试目录内执行一次，辅助程序通过本轮代理返回真实512方图路径和哈希。将同一个真实文件发布到 generated_base_image 和 generated_image_output。'
                           '本用例为普通静态生图，不调用字幕工具，不添加文字。验收时仅豁免生图服务自动附带的 AI 生成类水印。按工作流契约结束。')
        if args.probe:
            prompt = ("只调用lazymind MCP的workflow.list和workflow.get，不创建运行、不生成文件。"
                      f"确认可以读取workflow_id={workflow_id}，revision_id={workflow['revision_id']}。")
        attempts = probe_agent_connection(args, agent, directory, commands[agent], workflow_id,
                                          workflow["revision_id"], expected)
        result["connection_attempts"] = attempts
        result["connection_probe_seconds"] = sum(a["turn"]["seconds"] for a in attempts)
        if args.probe:
            result["status"] = "passed"
            result["scope"] = "read_only_mcp_connectivity"
            result["tools_called"] = ["workflow.list", "workflow.get"]
        else:
            result["connection_context"] = prepare_connection(args, directory, workflow_id,
                                                              workflow["revision_id"], "business", expected, case=case)
            command, env = agent_command(agent, directory, args, commands[agent])
            budget = max(1, int(args.timeout - (time.time() - result["started_at"])))
            turn = invoke(command, env, prompt, directory, budget)
            result["turns"].append(turn)
            assert_connection(args, expected)
            events = trace_events(directory)
            result["tools_called"] = sorted({e["tool"] for e in events if e.get("event") == "tool_call"})
            if (turn.get('host_error') or turn.get('exit_code') or turn.get('timed_out')) and (reason := provider_block_reason(turn)):
                result.update(status='blocked', reason=reason)
            elif turn["host_error"]:
                authentication = any("Authentication required" in d for d in turn["diagnostics"])
                result.update(status="blocked" if authentication else "failed",
                              reason="host_authentication_required" if authentication else "host_execution_error")
            else:
                finish_run(args, result, directory, client, commands)
    except ConnectionGuardError as error:
        result.update(status="blocked", reason=str(error))
    except providers.ProviderConfigurationError as error:
        result.update(status='blocked', reason=safe_diagnostic(error))
    except (RuntimeError, TimeoutError, OSError, StopIteration, ValueError, KeyError, zipfile.BadZipFile) as error:
        result["status"] = "failed"
        result["reason"] = safe_diagnostic(error)
    finally:
        if client:
            client.close()
        attempts_file = directory / "connection-attempts.json"
        if attempts_file.exists():
            result["connection_attempts"] = json.loads(attempts_file.read_text(encoding='utf-8'))
    write_json(directory / "result.json", result)
    if result['status'] != 'passed':
        failure_diagnostics(result, directory)
    return result


def main():
    # MCP is UTF-8 on every OS, including Windows consoles with a legacy code page.
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(stream, 'reconfigure'):
            stream.reconfigure(encoding='utf-8')
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("doctor", "run", "observe", "setup-dsh", "report", "resume", "build-cli", 'config-check', 'provider-image', 'provider-ppt-export'))
    parser.add_argument("--cli")
    parser.add_argument("--home", type=Path, default=Path.home() / ".lazymind")
    parser.add_argument("--server", help="Expected loopback origin; defaults to the current LazyMind credential scope")
    parser.add_argument("--output", default=str(ROOT / "outputs/agent-e2e"))
    parser.add_argument("--trace")
    parser.add_argument("--connection-context", help=argparse.SUPPRESS)
    parser.add_argument('--providers-config', type=Path, default=Path(os.environ.get('LAZYMIND_CI_PROVIDERS_CONFIG', providers.DEFAULT_PATH)),
                        help='仓库外私有模型配置；先复制 agent_e2e.providers.example.json，或使用 CI Secrets 环境变量')
    parser.add_argument('--private-profile-root', type=Path, default=Path.home() / '.config/lazymind-ci/workbuddy-profiles')
    parser.add_argument('--managed-models', action='store_true', help='Use fresh CI model routes for all three Agents')
    parser.add_argument('--image-output', type=Path)
    parser.add_argument('--image-prompt')
    parser.add_argument('--deck-dir', type=Path)
    parser.add_argument("--agent", choices=(*AGENTS, "all"))
    parser.add_argument("--case", choices=(*CASES, "all"))
    parser.add_argument("--timeout", type=int, default=1200)
    parser.add_argument("--probe", action="store_true", help="Only test actual agent MCP reads")
    parser.add_argument("--dsh-profile", default="lazymind-ci")
    parser.add_argument("--dsh-use-stored-model", action="store_true")
    parser.add_argument("--approve-test-reviews", action="store_true", help="Explicit test-user approval for this run's fixed fixtures only")
    parser.add_argument("--max-turns", type=int, default=12)
    parser.add_argument("--result", help="Saved test result for resume; must be under --output")
    args = parser.parse_args()
    if args.action == "report":
        return report(args)
    args.agent = args.agent or "all"
    args.case = args.case or "all"
    args.home = args.home.expanduser().resolve()
    args.providers_config = args.providers_config.expanduser().resolve()
    args.private_profile_root = args.private_profile_root.expanduser().resolve()
    if args.action == 'provider-ppt-export':
        supplied = providers.load(args.providers_config, required=True)
        result = providers.proxy_ppt_export(supplied['llm'], args.deck_dir)
        print(json.dumps(result, ensure_ascii=False))
        return 0 if result.get('status') == 'ok' else 1
    if args.action in ('config-check', 'provider-image'):
        try:
            if args.action == 'provider-image':
                if not args.image_output or not args.image_prompt:
                    parser.error('provider-image 需要 --image-output 和 --image-prompt')
                if args.managed_models:
                    result = providers.proxy_image(args.image_prompt, args.image_output)
                    print(json.dumps(result, ensure_ascii=False))
                    return 0
            supplied = providers.load(args.providers_config, required=True,
                require_image=args.action == 'provider-image' or args.case in ('meme', 'all'))
            if args.action == 'config-check':
                print(json.dumps({'configured': True, 'providers': providers.public(supplied), 'keys': 'omitted'}, ensure_ascii=False, indent=2))
            else:
                print(json.dumps(providers.generate_image(supplied, args.image_prompt, args.image_output), ensure_ascii=False))
            return 0
        except providers.ProviderConfigurationError as error:
            print(str(error), file=sys.stderr)
            return 2
    built = Path(args.output).resolve() / 'bin' / host_platform.executable_name('lazymind')
    args.auto_cli = args.cli is None
    args.cli = str(Path(args.cli).resolve()) if args.cli else str(built)
    if args.action == "observe":
        return observe(args)
    if not args.server:
        path = args.home / "credentials.json"
        args.server = json.loads(path.read_text(encoding='utf-8')).get("server_url", "") if path.is_file() else "http://localhost:8090"
    # Local tests must never accidentally transmit credentials to an arbitrary server.
    try:
        args.server = local_origin(args.server)
    except ConnectionGuardError:
        parser.error("This local runner requires an HTTP(S) loopback origin without credentials, path or query")
    if args.action in ("doctor", "run", "resume"):
        ensure_current_cli(args)
    if args.action == "doctor":
        return doctor(args)
    if args.action == "build-cli":
        return build_cli(args)
    if args.action == "setup-dsh":
        if args.dsh_profile in ("web", "desktop", "headless"):
            parser.error("Setup requires a dedicated test profile")
        return setup_dsh(args)
    if args.action == "resume":
        return resume_case(args)
    commands = discover()
    results = []
    for agent in AGENTS if args.agent == "all" else [args.agent]:
        for case in CASES if args.case == "all" else [args.case]:
            print(f"Running {agent}/{case}", flush=True)
            result = run_case(args, agent, case, commands)
            results.append(result)
            print(json.dumps({k: result.get(k) for k in ("agent", "case", "status", "reason", "directory")}, ensure_ascii=False), flush=True)
            write_json(Path(args.output) / ("suite-" + str(os.getpid()) + ".json"), results)
    return 0 if all(r["status"] == "passed" for r in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
