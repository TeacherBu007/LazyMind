#!/usr/bin/env python3
"""Bootstrap a disposable, source-built LazyMind on a GitHub-hosted VM."""
import argparse
import hashlib
import json
import os
import queue
from pathlib import Path
from platform import machine
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import zipfile
from types import SimpleNamespace

import agent_e2e as e2e
import agent_e2e_platform as platform

ROOT = Path(__file__).resolve().parents[1]
WORKBUDDY_RELEASE = '5.11.4.44121853'
STARTUP_LOGS = ('chat.log', 'core.log', 'auth-service.log', 'channel-gateway.log', 'process-compose.log')
# The Apple Silicon stable DMG and its archived release build have identical bytes.
OFFICE_DMG_SHA256 = '66524a2350123ab7dfd48c76be86f3e8e371fb2e2acb606cd0e734e9aa455454'
OFFICE_DMG_SOURCES = (
    ('https://download.documentfoundation.org/libreoffice/stable/26.8.3/mac/aarch64/LibreOffice_26.8.3_MacOS_aarch64.dmg', 300),
    ('https://downloadarchive.documentfoundation.org/libreoffice/old/26.8.3.1/mac/aarch64/LibreOffice_26.8.3.1_MacOS_aarch64.dmg', 600),
)


def run(command, *, cwd=ROOT, env=None, timeout=1800):
    print('Running ' + Path(command[0]).name + ' ' + command[1], flush=True)
    subprocess.run(command, cwd=cwd, env=env, check=True, timeout=timeout)


def paths(root):
    logs = Path(os.environ['LOCALAPPDATA']) / 'LazyMind/Logs' if platform.IS_WINDOWS else Path.home() / 'Library/Logs/LazyMind'
    return SimpleNamespace(root=root, runtime=root / 'runtime', build=root / 'build',
                           home=root / 'connector', output=root / 'results',
                           logs=logs,
                           manager=root / 'bin' / platform.executable_name('local-runtime-manager'))


def runtime_args(p):
    return ['--profile', 'local', '--repo-root', str(ROOT), '--runtime-root', str(p.runtime),
            '--build-root', str(p.build), '--resources-root', str(ROOT)]


def environment(p, create=False):
    private = p.root / 'runtime-environment.json'
    if create and not private.exists():
        values = {name: secrets.token_urlsafe(32) for name in
                  ('LAZYMIND_BOOTSTRAP_ADMIN_PASSWORD', 'LAZYMIND_JWT_SECRET',
                   'LAZYMIND_AUTH_SERVICE_INTERNAL_TOKEN', 'LAZYMIND_FILE_WATCHER_AGENT_TOKEN')}
        e2e.private_config(private, json.dumps(values))
    values = json.loads(private.read_text(encoding='utf-8'))
    for value in values.values():
        print('::add-mask::' + value, flush=True)
    env = dict(os.environ)
    env.update(values)
    env.update(LAZYMIND_RAG_ENABLED='false', LAZYMIND_LOCAL_ENABLE_EVO='false',
               LAZYMIND_BOOTSTRAP_ADMIN_USERNAME='ci-admin', LAZYMIND_LOCAL_UP_TIMEOUT='600',
               LAZYMIND_RUNTIME_ROOT=str(p.runtime), LAZYMIND_LOCAL_BUILD_ROOT=str(p.build),
               CGO_ENABLED='0' if platform.IS_WINDOWS else '1', PYTHONUTF8='1', PYTHONIOENCODING='utf-8')
    if (p.root / 'fonts/NotoSansSC.ttf').exists():
        env['LAZYMIND_MEME_FONT_PATH'] = str(p.root / 'fonts/NotoSansSC.ttf')
    return env


def start_runtime(p, env):
    """Recover one gateway readiness timeout before authentication or Agent execution."""
    command = [str(p.manager), 'up', *runtime_args(p)]
    try:
        run(command, env=env, timeout=2700)
    except subprocess.CalledProcessError:
        try:
            state = json.loads((p.runtime / 'state/runtime-state.json').read_text(encoding='utf-8'))
        except (OSError, ValueError):
            state = {}
        detail = state.get('diagnostic') if isinstance(state, dict) else None
        if not (isinstance(detail, dict) and state.get('overallStatus') == 'failed'
                and detail.get('operation') == 'up' and detail.get('phase') == 'service-readiness'
                and detail.get('service') == 'channel-gateway' and detail.get('retryable') is True
                and detail.get('code') == 'RUNTIME_HEALTH_TIMEOUT'):
            raise
        print('::warning::channel-gateway readiness timed out. Retrying disposable startup once.', flush=True)
        diagnose(p)
        run([str(p.manager), 'down', *runtime_args(p)], env=env, timeout=180)
        run(command, env=env, timeout=2700)


def verify_macos_arm64(*, with_node):
    """Check the actual tools, since a translated process can select x64 dependencies."""
    go = json.loads(subprocess.check_output(['go', 'env', '-json', 'GOHOSTARCH', 'GOARCH'],
                                            text=True, timeout=30))
    arch = {'runner': os.environ.get('RUNNER_ARCH', '').lower(), 'python': machine().lower(),
            'go_host': go['GOHOSTARCH'], 'go_target': go['GOARCH']}
    if with_node:
        arch['node'] = subprocess.check_output(['node', '-p', 'process.arch'], text=True, timeout=30).strip()
    print('macOS architectures: ' + json.dumps(arch), flush=True)
    if any(value != 'arm64' for value in arch.values()):
        raise RuntimeError('The macOS hosted job requires native ARM64 tools')


def start(p):
    if sys.platform == 'darwin':
        verify_macos_arm64(with_node=True)
    p.manager.parent.mkdir(parents=True, exist_ok=True)
    install_font(p)
    env = environment(p, create=True)
    run(['go', 'build', '-o', str(p.manager), '.'], cwd=ROOT / 'local/local-runtime-manager', env=env)
    if platform.IS_WINDOWS:
        # Chat waits five minutes for Core. A cold Go build on a two-CPU VM
        # can take longer, so populate the normal compiler cache before services
        # start. The runtime manager still builds and runs its own Core binary.
        print('Preparing Windows Core before the service readiness window.', flush=True)
        run([sys.executable, str(ROOT / 'frontend/scripts/generate_upstream_model_catalog.py'),
             '--backend-out', str(ROOT / 'backend/core/config/upstream_model_catalog.json'),
             '--frontend-out', str(ROOT / 'frontend/src/modules/modelProvider/upstreamModelCatalog.json')],
            env=env, timeout=240)
        run(['go', 'build', '-buildvcs=false', '-o', str(p.manager.parent / 'core-build-check.exe'), '.'],
            cwd=ROOT / 'backend/core', env=env)
    finished = threading.Event()
    def startup_errors():
        seen = {}
        while not finished.wait(20):
            for path in p.logs.glob('*.log'):
                if path.name not in STARTUP_LOGS or path.is_symlink():
                    continue
                try:
                    with path.open('rb') as stream:
                        stream.seek(max(0, path.stat().st_size - 16384))
                        tail = stream.read().decode('utf-8', errors='replace')
                    if tail != seen.get(str(path)) and any(marker in tail for marker in
                            ('Traceback', 'ModuleNotFoundError', 'ImportError', 'ERROR', 'failed:')):
                        seen[str(path)] = tail
                        print('Startup diagnostic: ' + path.name, flush=True)
                        for line in tail.splitlines()[-20:]:
                            print(e2e.safe_diagnostic(line), flush=True)
                except OSError:
                    continue
    monitor = threading.Thread(target=startup_errors, daemon=True)
    monitor.start()
    try:
        start_runtime(p, env)
    finally:
        finished.set()
        monitor.join(timeout=2)
    args = SimpleNamespace(output=str(p.output))
    e2e.build_cli(args, retry_downloads=True)
    cli = p.output / 'bin' / platform.executable_name('lazymind')
    # The normal connector credential store obtains a real local admin session.
    # Never manufacture JWTs or copy credentials from another runtime.
    p.home.mkdir(mode=0o700, exist_ok=True)
    client = e2e.MCP(str(cli), e2e.clean_env(p.home, 'http://localhost:8090', 'codex'), timeout=120)
    try:
        listing = client.call('workflow.list')
        workflows = [{k: item.get(k) for k in ('workflow_id', 'revision_id', 'revision_no')}
                     for item in listing.get('workflows', [])
                     if item.get('workflow_id') in {case[0] for case in e2e.CASES.values()}]
        if len(workflows) != 3:
            raise RuntimeError('Expected all three built-in workflows in fresh runtime')
        for item in workflows:
            client.call('workflow.get', workflow_id=item['workflow_id'], revision_id=item['revision_id'])
    finally:
        client.close()
    # Catalog reads do not allocate an Agent Host identity. Initialize it via
    # the product's normal adapter constructor, using a separate CI Codex home.
    identity_env = e2e.clean_env(p.home, 'http://localhost:8090', 'codex')
    identity_env['CODEX_HOME'] = str(p.root / 'identity-bootstrap/codex')
    Path(identity_env['CODEX_HOME']).mkdir(parents=True, mode=0o700, exist_ok=True)
    subprocess.run([str(cli), 'internal', 'agent', 'codex', 'status'], env=identity_env,
                   stdout=subprocess.DEVNULL, check=True, timeout=60)
    if not (p.home / 'connector-host-id').is_file():
        raise RuntimeError('Normal connector initialization did not create its host identity')
    e2e.write_json(p.output / 'hosted-runtime.json', {
        'status': 'passed', 'platform': sys.platform, 'architecture': machine().lower(),
        'authentication': 'normal local admin-session bootstrap',
        'source_sha': subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip(),
        'workflows': workflows, 'business_cases_executed': False})
    print('Fresh LazyMind runtime and all three MCP workflow revisions verified.', flush=True)
    with open(os.environ['GITHUB_ENV'], 'a', encoding='utf-8') as stream:
        for key, value in {'HOSTED_ROOT': p.root, 'LAZYMIND_HOME': p.home,
                           'LAZYMIND_CI_RUNTIME_PROVENANCE': p.output / 'hosted-runtime.json',
                           'LAZYMIND_SERVER_URL': 'http://localhost:8090'}.items():
            stream.write(f'{key}={value}\n')


def stop(p):
    if p.manager.exists() and (p.root / 'runtime-environment.json').exists():
        run([str(p.manager), 'down', *runtime_args(p)], env=environment(p), timeout=180)


def diagnose(p):
    """Expose bounded, redacted startup errors, never the private runtime tree."""
    for name in STARTUP_LOGS:
        path = p.logs / name
        if path.is_symlink() or not path.is_file():
            continue
        try:
            with path.open('rb') as stream:
                offset = max(0, path.stat().st_size - 16384)
                stream.seek(offset)
                lines = stream.read(16384).decode('utf-8', errors='replace').splitlines()
        except OSError:
            continue
        print(name, flush=True)
        # The first fragment of a truncated header may not include its key.
        for line in lines[bool(offset):][-15:]:
            print(e2e.safe_diagnostic(line), flush=True)


def install_font(p):
    from PIL import ImageFont
    destination = p.root / 'fonts'
    destination.mkdir(exist_ok=True)
    commit = '5bd87dfc525c8a0d1d8529d3684716e00c3fc59a'
    base = f'https://raw.githubusercontent.com/google/fonts/{commit}/ofl/notosanssc/'
    font = destination / 'NotoSansSC.ttf'
    with urllib.request.urlopen(base + 'NotoSansSC%5Bwght%5D.ttf', timeout=120) as response:
        data = response.read(20 * 1024 * 1024)
    if hashlib.sha256(data).hexdigest() != 'a3041811a78c361b1de50f953c805e0244951c21c5bd412f7232ef0d899af0da':
        raise RuntimeError('Noto Sans SC font SHA-256 mismatch')
    font.write_bytes(data)
    with urllib.request.urlopen(base + 'OFL.txt', timeout=60) as response:
        (destination / 'OFL.txt').write_bytes(response.read(32768))
    rendered = ImageFont.truetype(str(font), size=48)
    if bytes(rendered.getmask('收')) == bytes(rendered.getmask('到')):
        raise RuntimeError('Chinese caption font glyph check failed')
    if platform.IS_WINDOWS:
        import ctypes
        from ctypes import wintypes
        import winreg
        installed = Path(os.environ['LOCALAPPDATA']) / 'Microsoft/Windows/Fonts/NotoSansSC.ttf'
        installed.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(font, installed)
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, r'Software\Microsoft\Windows NT\CurrentVersion\Fonts') as key:
            winreg.SetValueEx(key, 'Noto Sans SC (TrueType)', 0, winreg.REG_SZ, str(installed))
        register = ctypes.windll.gdi32.AddFontResourceExW
        register.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_void_p]
        register.restype = ctypes.c_int
        if not register(str(installed), 0, None):
            raise RuntimeError('Could not register the CI Chinese font for Chromium')
    else:
        installed = Path.home() / 'Library/Fonts/NotoSansSC.ttf'
        installed.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(font, installed)
    print('Verified pinned Noto Sans SC and Chinese caption glyphs.', flush=True)


def setup_codex_windows_sandbox(p, command):
    """Use Codex's normal setup API; no unsandboxed Agent fallback."""
    home = p.root / 'codex-home'
    home.mkdir(mode=0o700, exist_ok=True)
    env = e2e.clean_env(p.home, 'http://localhost:8090')
    env['CODEX_HOME'] = str(home)
    tree = platform.ProcessTree(command + ['--config', 'windows.sandbox="elevated"',
        '--config', 'sandbox_mode="workspace-write"', '--config', 'sandbox_workspace_write.network_access=true',
        'app-server'], cwd=p.output, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    messages = queue.Queue()
    def read():
        for line in tree.process.stdout:
            try:
                messages.put(json.loads(line))
            except ValueError:
                pass
        messages.put({'error': {'message': 'Codex setup process exited'}})
    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    def send(message):
        tree.process.stdin.write((json.dumps(message) + '\n').encode())
        tree.process.stdin.flush()
    def receive(*, request_id=None, method=None):
        deadline = time.monotonic() + 180
        while time.monotonic() < deadline:
            try:
                message = messages.get(timeout=max(.01, deadline - time.monotonic()))
            except queue.Empty:
                raise RuntimeError('Codex Windows sandbox setup timed out') from None
            if message.get('error'):
                raise RuntimeError('Codex Windows sandbox setup RPC failed: ' + e2e.safe_diagnostic(message['error']))
            if (request_id is not None and message.get('id') == request_id) or (method and message.get('method') == method):
                return message.get('result', message.get('params', {}))
        raise RuntimeError('Codex Windows sandbox setup timed out')
    try:
        send({'id': 1, 'method': 'initialize', 'params': {'clientInfo': {'name': 'lazymind-ci', 'version': '1'},
                                                     'capabilities': {'experimentalApi': True}}})
        receive(request_id=1)
        send({'method': 'initialized', 'params': {}})
        send({'id': 2, 'method': 'windowsSandbox/readiness', 'params': {}})
        state = receive(request_id=2)
        if state.get('status') != 'ready':
            print('Initializing the official elevated Codex Windows sandbox.', flush=True)
            send({'id': 3, 'method': 'windowsSandbox/setupStart', 'params': {'mode': 'elevated', 'cwd': str(p.output)}})
            if not receive(request_id=3).get('started'):
                raise RuntimeError('Codex Windows sandbox setup did not start')
            completion = receive(method='windowsSandbox/setupCompleted')
            if not completion.get('success'):
                raise RuntimeError('Codex Windows sandbox setup failed: ' + e2e.safe_diagnostic(completion.get('error')))
        print('Official Codex Windows sandbox setup passed.', flush=True)
    finally:
        tree.process.stdin.close()
        tree.close()
        tree.process.wait(timeout=15)
        reader.join(timeout=2)
        tree.process.stdout.close()
    return home


def download_workbuddy(root):
    # Pin the official distribution bytes for each hosted platform.
    # Keep a fixed version; do not silently follow a new latest installer.
    distributions = {
        'darwin-arm64': ('zip', 'fe5d9be52791bb10df320ff7f66a24923a279f588dfe55284911f30a64eaeef8'),
        'win32-x64-user': ('exe', '38841a16a766e488eeba9adf322b92239e69cbb7a309dac7a35fee495496441c')}
    target = 'win32-x64-user' if platform.IS_WINDOWS else 'darwin-arm64'
    ext, digest = distributions[target]
    url = f'https://download.codebuddy.ai/workbuddy/saas/{target}/WorkBuddy-{target}-{WORKBUDDY_RELEASE}-0026dff0.{ext}'
    archive = root / ('workbuddy-download.' + ext)
    print(f'Downloading official WorkBuddy {WORKBUDDY_RELEASE} for {target}', flush=True)
    with urllib.request.urlopen(url, timeout=120) as response, archive.open('wb') as stream:
        shutil.copyfileobj(response, stream)
    with archive.open('rb') as stream:
        if hashlib.file_digest(stream, 'sha256').hexdigest() != digest:
            raise RuntimeError('Official WorkBuddy installer SHA-256 mismatch')
    return archive, digest


def install_workbuddy_windows(archive, destination):
    # The vendor executable is NSIS 3.11. /D= must be the last argument.
    run([str(archive), '/S', '/D=' + str(destination)], timeout=600)


def verify_workbuddy_desktop(p):
    """Install the pinned desktop release and exercise native auto-discovery."""
    if sys.platform not in ('win32', 'darwin'):
        raise RuntimeError('WorkBuddy desktop verification requires a macOS or Windows hosted runner')
    if sys.platform == 'darwin':
        verify_macos_arm64(with_node=False)
    archive, digest = download_workbuddy(p.root)
    print('Verified official WorkBuddy package SHA-256: ' + digest, flush=True)
    if platform.IS_WINDOWS:
        installed = p.root / 'workbuddy-desktop'
        if installed.exists():
            raise RuntimeError('WorkBuddy test installation directory already exists')
        install_workbuddy_windows(archive, installed)
        expected = installed / 'WorkBuddyAI.exe'
        if not expected.is_file():
            raise RuntimeError(f'Official installer did not install {expected}')
    else:
        unpacked = p.root / 'workbuddy-unpacked'
        run(['/usr/bin/ditto', '-x', '-k', str(archive), str(unpacked)], timeout=600)
        bundle = unpacked / 'WorkBuddy AI.app'
        if not (bundle / 'Contents/Resources/app.asar').is_file():
            raise RuntimeError(f'Official ZIP did not contain the desktop bundle {bundle}')
        expected = Path.home() / 'Applications' / bundle.name
        if os.path.lexists(expected):
            raise RuntimeError('WorkBuddy is already installed at the intended test path')
        expected.parent.mkdir(parents=True, exist_ok=True)
        run(['/usr/bin/ditto', str(bundle), str(expected)], timeout=600)
    # The fourth segment identifies the official release build. The desktop
    # manifest records its three-part version.
    env = dict(os.environ, LAZYMIND_TEST_WORKBUDDY_DESKTOP=str(expected),
               LAZYMIND_TEST_WORKBUDDY_DESKTOP_VERSION=WORKBUDDY_RELEASE.rsplit('.', 1)[0])
    name = 'TestInstalledWorkBuddyDesktopDiscovery'
    result = subprocess.run(
        ['go', 'test', './internal/workbuddyhost', '-count=1', '-json', '-run', f'^{name}$'],
        cwd=ROOT / 'local/lazymind-cli', env=env, timeout=600, stdout=subprocess.PIPE, encoding='utf-8',
    )
    print(result.stdout, end='', flush=True)
    result.check_returncode()
    events = (json.loads(line) for line in result.stdout.splitlines() if line.startswith('{'))
    if not any(event.get('Test') == name and event.get('Action') == 'pass' for event in events):
        raise RuntimeError(f'{name} did not run and pass')
    archive.unlink()


def install_npm_agent(p, agent, node):
    tools = p.root / 'agent-tools' / agent
    tools.mkdir(parents=True, exist_ok=True)
    for name in ('package.json', 'package-lock.json'):
        shutil.copy2(ROOT / 'scripts/ci-agent-tools' / agent / name, tools / name)
    npm = shutil.which('npm.cmd' if platform.IS_WINDOWS else 'npm')
    if not npm:
        raise RuntimeError('npm is required to install ' + agent)
    npm_command = [node, str(Path(npm).parent / 'node_modules/npm/bin/npm-cli.js')] if platform.IS_WINDOWS else [npm]
    run([*npm_command, 'ci', '--no-audit', '--no-fund'], cwd=tools, timeout=900)
    entrypoints = {'codex': '@openai/codex/bin/codex.js',
                   'deepseek-harness': '@deepseek-ai/dsh/lib/bin.js'}
    return [node, str(tools / 'node_modules' / entrypoints[agent])]


def install_workbuddy(p, node):
    archive, digest = download_workbuddy(p.root)
    buddy = p.root / 'workbuddy'
    if platform.IS_WINDOWS:
        # The signed NSIS installer embeds a 7z payload. Launching the desktop
        # installer leaves the CLI in a live, auto-updating application tree.
        extractor = shutil.which('7z') or str(Path(os.environ['ProgramFiles']) / '7-Zip/7z.exe')
        run([extractor, 'x', '-t7z', '-y', '-o' + str(buddy), str(archive),
             'resources/app.asar.unpacked/cli/*'], timeout=600)
    else:
        with zipfile.ZipFile(archive) as source:
            # Only the genuine bundled CLI is needed for headless CI.
            for entry in source.infolist():
                if '/app.asar.unpacked/cli/' in entry.filename and not entry.is_dir():
                    rel = Path(entry.filename)
                    if rel.is_absolute() or '..' in rel.parts:
                        raise RuntimeError('Unsafe WorkBuddy archive entry')
                    extracted = Path(source.extract(entry, buddy))
                    # ZipFile drops the executable bit on native helpers such as rg and spawn-helper.
                    if (entry.external_attr >> 16) & 0o100:
                        extracted.chmod(extracted.stat().st_mode | 0o100)
    launchers = list(buddy.rglob('codebuddy'))
    launchers = [path for path in launchers if path.is_file() and path.parent.name == 'bin'
                 and (path.parent.parent / 'product.json').is_file()]
    if len(launchers) != 1:
        # Give public layout clues, without dumping app files or user data.
        print('WorkBuddy CLI candidates: ' + json.dumps([str(x.relative_to(buddy)) for x in buddy.rglob('*codebuddy*')][:20]))
        raise RuntimeError('Expected one genuine WorkBuddy bundled CLI')
    launcher = launchers[0]
    command = [node, str(launcher)]
    if platform.IS_WINDOWS:
        # --version reads package.json without loading the Windows startup
        # modules, the actual bundle or its lazy chunks.
        cli = launcher.parent.parent
        chunks = cli / 'dist/lazy-lite-wb'
        manifest = json.loads((chunks / 'manifest.json').read_text(encoding='utf-8'))
        if (not (cli / 'dist/codebuddy-lite-wb.mjs').is_file() or not manifest.get('lazy_files')
                or any(not (chunks / name).is_file() for name in manifest['lazy_files'])):
            raise RuntimeError('Incomplete WorkBuddy CLI bundle')
        env = {**os.environ, **e2e.workbuddy_environment(launcher, p.root / 'workbuddy-config')}
        subprocess.run([*command, '--help'], env=env, check=True, timeout=60, stdout=subprocess.DEVNULL)
    archive.unlink()
    return command, digest


def install_agents(p, agent='all'):
    """Install pinned vendor distributions for the selected Agent or full suite."""
    p.output.mkdir(parents=True, exist_ok=True)
    node = shutil.which('node')
    if not node:
        raise RuntimeError('Node.js is required to install Agent CLIs')

    commands = {}
    workbuddy_digest = None
    exported_paths = {'HOSTED_ROOT': p.root, 'LAZYMIND_CI_AGENT_COMMANDS': p.root / 'agent-commands.json'}
    for name in e2e.AGENTS if agent == 'all' else (agent,):
        if name == 'workbuddy':
            commands[name], workbuddy_digest = install_workbuddy(p, node)
            exported_paths['WORKBUDDY_CONFIG_DIR'] = p.root / 'workbuddy-config'
        else:
            commands[name] = install_npm_agent(p, name, node)
        if name == 'deepseek-harness':
            dsh_home = p.root / 'dsh'
            subprocess.run(commands[name] + ['--profile', 'lazymind-ci', '--from-default-profile', 'headless', '--dump-config'],
                           env={**os.environ, 'DSH_HOME': str(dsh_home)}, timeout=120, check=True, stdout=subprocess.DEVNULL)
            exported_paths['DSH_HOME'] = dsh_home

    versions = {name: e2e.version(command) for name, command in commands.items()}
    if any(value == 'unavailable' for value in versions.values()):
        raise RuntimeError('An installed Agent could not report its version')
    sandbox_home = None
    if platform.IS_WINDOWS and 'codex' in commands:
        sandbox_home = setup_codex_windows_sandbox(p, commands['codex'])
        exported_paths['LAZYMIND_CI_CODEX_HOME'] = sandbox_home
    e2e.private_config(exported_paths['LAZYMIND_CI_AGENT_COMMANDS'], json.dumps(commands))
    e2e.write_json(p.output / 'installed-agents.json', {'versions': versions, 'workbuddy_distribution_sha256': workbuddy_digest,
                   'codex_windows_sandbox': 'elevated setup passed' if sandbox_home else 'not applicable'})
    with open(os.environ['GITHUB_ENV'], 'a', encoding='utf-8') as stream:
        for key, value in exported_paths.items():
            stream.write(f'{key}={value}\n')


def install_office_arm64(root):
    app = root / 'LibreOffice.app'
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        dmg = Path(tmp) / 'office.dmg'
        mount = Path(tmp) / 'volume'
        mount.mkdir()
        for url, seconds in OFFICE_DMG_SOURCES:
            print('Downloading ' + url, flush=True)
            try:
                subprocess.run(['curl', '-fsSL', '--proto', '=https', '--proto-redir', '=https',
                                '--connect-timeout', '20', '--max-time', str(seconds),
                                '--speed-limit', '32768', '--speed-time', '45', '-o', dmg, url],
                               check=True, timeout=seconds + 10)
                with dmg.open('rb') as stream:
                    if hashlib.file_digest(stream, 'sha256').hexdigest() == OFFICE_DMG_SHA256:
                        print('Verified LibreOffice ARM64 DMG SHA-256: ' + OFFICE_DMG_SHA256, flush=True)
                        break
                print('::warning::LibreOffice DMG checksum mismatch', flush=True)
            except subprocess.SubprocessError as error:
                print(f'::warning::LibreOffice download failed ({error})', flush=True)
            dmg.unlink(missing_ok=True)
        else:
            raise RuntimeError('Neither official source supplied the verified ARM64 LibreOffice DMG')
        subprocess.run(['hdiutil', 'attach', '-readonly', '-nobrowse', '-noautoopen',
                        '-mountpoint', mount, '-quiet', dmg], check=True, timeout=90)
        try:
            subprocess.run(['ditto', mount / app.name, app], check=True, timeout=180)
        finally:
            subprocess.run(['hdiutil', 'detach', mount, '-quiet'], check=True, timeout=30)
    return app / 'Contents/MacOS/soffice'


def supports_macos_arm64(binary):
    # Check the binary before executing even --version to avoid starting Rosetta.
    return binary.is_file() and subprocess.run(
        ['/usr/bin/lipo', binary, '-verify_arch', 'arm64'], capture_output=True, timeout=30).returncode == 0


def prepare_ppt_review(p):
    # Keep the interpreter symlink intact so it finds the algorithm venv.
    deps = p.build / 'deps/python'
    if platform.IS_WINDOWS:
        python = deps / 'windows-amd64/algorithm/Scripts/python.exe'
        office = Path(os.environ['ProgramFiles']) / 'LibreOffice/program/soffice.com'
    else:
        python = deps / 'darwin-arm64/algorithm/bin/python'
        office = Path('/Applications/LibreOffice.app/Contents/MacOS/soffice')
    subprocess.run([python, '-c', 'import fitz, pptx'], check=True, timeout=60)
    if not office.is_file():
        existing = shutil.which('soffice') or shutil.which('libreoffice')
        if existing:
            office = Path(existing).resolve(strict=True)
        elif platform.IS_WINDOWS:
            subprocess.run(['choco', 'install', 'libreoffice-fresh', '-y', '--no-progress'], check=True, timeout=900)
    if not platform.IS_WINDOWS and not supports_macos_arm64(office):
        office = install_office_arm64(p.root)
        if not supports_macos_arm64(office):
            raise RuntimeError(f'LibreOffice lacks native ARM64 support: {office}')
    version = subprocess.check_output([office, '--version'], text=True, timeout=120).strip()
    if not version.startswith('LibreOffice '):
        raise RuntimeError(f'Unexpected LibreOffice version from {office}: {version!r}')
    print(f'{office}: {version}')
    with open(os.environ['GITHUB_ENV'], 'a', encoding='utf-8') as env:
        env.write(f'LAZYMIND_LIBREOFFICE_PATH={office}\n')
        env.write(f'LAZYMIND_CI_PPT_PYTHON={python}\n')


def main():
    if os.environ.get('GITHUB_ACTIONS') != 'true' or os.environ.get('RUNNER_ENVIRONMENT') != 'github-hosted':
        raise SystemExit('This bootstrap runs only on a disposable GitHub Actions VM.')
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('start', 'stop', 'diagnose', 'install-agents',
                                          'prepare-ppt-review', 'verify-workbuddy-desktop'))
    parser.add_argument('--agent', choices=('all', *e2e.AGENTS), default='all', help='Agent CLI to install')
    parser.add_argument('--root', type=Path, default=Path(os.environ['RUNNER_TEMP']) / 'lazymind-hosted')
    args = parser.parse_args()
    root = args.root.resolve()
    if root.is_relative_to(ROOT):
        raise SystemExit('Runtime secrets and credentials must be outside the checkout.')
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding='utf-8')
    p = paths(root)
    if args.action == 'install-agents':
        install_agents(p, args.agent)
    else:
        {'start': start, 'stop': stop, 'diagnose': diagnose,
         'prepare-ppt-review': prepare_ppt_review,
         'verify-workbuddy-desktop': verify_workbuddy_desktop}[args.action](p)


if __name__ == '__main__':
    main()
