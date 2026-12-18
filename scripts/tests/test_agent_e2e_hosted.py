"""Verify hosted Agent installation and sandbox setup."""
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import call, patch

sys.path.insert(0, str(Path(__file__).parents[1]))
import agent_e2e_hosted as hosted


class HostedArchitectureTests(unittest.TestCase):
    def check_tools(self, *, runner='ARM64', python='arm64', host='arm64', target='arm64', node='arm64'):
        outputs = [json.dumps({'GOHOSTARCH': host, 'GOARCH': target})]
        if node is not None:
            outputs.append(node + '\n')
        with (
            patch.dict(os.environ, {'RUNNER_ARCH': runner}),
            patch.object(hosted, 'machine', return_value=python),
            patch.object(subprocess, 'check_output', side_effect=outputs) as tools,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            hosted.verify_macos_arm64(with_node=node is not None)
        self.assertEqual(tools.call_count, len(outputs))

    def test_native_tools_and_desktop_without_node(self):
        self.check_tools()
        self.check_tools(node=None)

    def test_rejects_mixed_architectures(self):
        for tool, arch in [('runner', 'X64'), ('python', 'x86_64'), ('host', 'amd64'),
                           ('target', 'amd64'), ('node', 'x64')]:
            with self.subTest(tool=tool), self.assertRaisesRegex(RuntimeError, 'ARM64'):
                self.check_tools(**{tool: arch})


class HostedCliBuildTests(unittest.TestCase):
    timeout = ('internal/adapters/codex/adapter.go:12:2: github.com/pelletier/go-toml/v2@v2.4.3: '
               'Get "https://proxy.example.invalid/v2.zip?signature=private-fixture": '
               'dial tcp 192.0.2.1:443: connect: operation timed out')

    def test_download_timeout_recovers_before_publishing_cli(self):
        def build(command, **kwargs):
            self.assertEqual(kwargs['stderr'], subprocess.PIPE)
            if run.call_count == 1:
                raise subprocess.CalledProcessError(1, command, stderr=self.timeout)
            Path(command[3]).write_bytes(b'fixture')

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(hosted.e2e, 'connector_source_hash', return_value='digest'),
            patch.object(hosted.e2e, 'provenance', return_value={}),
            patch.object(subprocess, 'run', side_effect=build) as run,
            patch.object(hosted.time, 'sleep') as sleep,
            contextlib.redirect_stdout(io.StringIO()) as output,
            contextlib.redirect_stderr(io.StringIO()) as errors,
        ):
            hosted.e2e.build_cli(SimpleNamespace(output=tmp), retry_downloads=True)
            self.assertEqual(run.call_count, 2)
            sleep.assert_called_once_with(2)
            self.assertNotIn('private-fixture', output.getvalue() + errors.getvalue())
            folder = Path(tmp) / 'bin'
            self.assertEqual((folder / hosted.platform.executable_name('lazymind')).read_bytes(), b'fixture')
            self.assertEqual(json.loads((folder / 'provenance.json').read_text())['connector_source_hash'], 'digest')

    def test_download_retries_are_bounded_and_hosted_only(self):
        for enabled, message, delays in (
            (True, self.timeout, [call(2), call(4)]),
            (True, 'go: downloading example.org/module v1.0.0\nmain.go:1: undefined: value', []),
            (True, 'Get "https://proxy.example.invalid/v2.zip": 403 Forbidden', []),
            (False, self.timeout, []),
        ):
            failure = subprocess.CalledProcessError(1, ['go', 'build'], stderr=message)
            with (
                self.subTest(enabled=enabled, message=message),
                tempfile.TemporaryDirectory() as tmp,
                patch.object(hosted.e2e, 'connector_source_hash', return_value='digest'),
                patch.object(subprocess, 'run', side_effect=failure) as run,
                patch.object(hosted.time, 'sleep') as sleep,
                contextlib.redirect_stdout(io.StringIO()) as output,
                contextlib.redirect_stderr(io.StringIO()) as errors,
            ):
                with self.assertRaises(subprocess.CalledProcessError):
                    hosted.e2e.build_cli(SimpleNamespace(output=tmp), retry_downloads=enabled)
                self.assertEqual(run.call_count, len(delays) + 1)
                self.assertEqual(sleep.call_args_list, delays)
                self.assertNotIn('private-fixture', output.getvalue() + errors.getvalue())
                self.assertFalse(list((Path(tmp) / 'bin').iterdir()))


class HostedRuntimeTests(unittest.TestCase):
    def test_only_retryable_gateway_readiness_timeout_can_restart_once(self):
        error = subprocess.CalledProcessError(1, ['manager', 'up'])
        timeout = dict(code='RUNTIME_HEALTH_TIMEOUT', operation='up', phase='service-readiness',
                       service='channel-gateway', retryable=True)
        for override, outcomes, expected in (
            ({}, [error, None, None], ['up', 'down', 'up']),
            ({}, [error, None, error], ['up', 'down', 'up']),
            ({}, [error, error], ['up', 'down']),
            ({'retryable': False}, [error], ['up']),
            ({'service': 'core'}, [error], ['up']),
            ({'code': 'RUNTIME_UNKNOWN'}, [error], ['up']),
            (None, [error], ['up']),
        ):
            with (self.subTest(override=override, outcomes=outcomes), tempfile.TemporaryDirectory() as tmp,
                  patch.object(hosted, 'run', side_effect=outcomes) as run,
                  contextlib.redirect_stdout(io.StringIO()) as output):
                root = Path(tmp)
                p = SimpleNamespace(runtime=root, manager=root / 'manager', build=root / 'build', logs=root)
                (root / 'channel-gateway.log').write_text('Gateway unavailable. Cookie: sid=private-marker')
                if override is not None:
                    hosted.e2e.write_json(root / 'state/runtime-state.json', {
                        'overallStatus': 'failed', 'diagnostic': {**timeout, **override}})
                if outcomes[-1]:
                    with self.assertRaises(subprocess.CalledProcessError):
                        hosted.start_runtime(p, {})
                else:
                    hosted.start_runtime(p, {})
                self.assertEqual([c.args[0][1] for c in run.call_args_list], expected)
                self.assertEqual('Gateway unavailable' in output.getvalue(), len(expected) > 1)
                self.assertNotIn('private-marker', output.getvalue())


class HostedOfficeTests(unittest.TestCase):
    def test_macos_uses_native_soffice_before_running_even_the_version_probe(self):
        for installed, downloaded in (('arm64', None), ('intel', 'arm64'), (None, 'arm64'), (None, 'intel')):
            with self.subTest(installed=installed, downloaded=downloaded), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                default = Path('/Applications/LibreOffice.app/Contents/MacOS/soffice')
                pinned = root / 'LibreOffice.app/Contents/MacOS/soffice'
                python = root / 'build/deps/python/darwin-arm64/algorithm/bin/python'
                exported = root / 'github-env'
                binaries = {default: installed, pinned: downloaded}
                probes = []

                def execute(command, **kwargs):
                    if command[0] == python:
                        self.assertEqual(command[1:], ['-c', 'import fitz, pptx'])
                        return
                    self.assertEqual(command, ['/usr/bin/lipo', command[1], '-verify_arch', 'arm64'])
                    probes.append(command[1])
                    return subprocess.CompletedProcess(command, int(binaries[command[1]] != 'arm64'))

                with (
                    patch.object(hosted.platform, 'IS_WINDOWS', False),
                    patch.dict(os.environ, {'GITHUB_ENV': str(exported)}),
                    patch.object(Path, 'is_file', lambda path: bool(binaries.get(path))),
                    patch.object(hosted.shutil, 'which', return_value=None),
                    patch.object(hosted, 'install_office_arm64', return_value=pinned) as install,
                    patch.object(subprocess, 'run', side_effect=execute) as run,
                    patch.object(subprocess, 'check_output', return_value='LibreOffice 26.8.3') as version,
                    contextlib.redirect_stdout(io.StringIO()),
                ):
                    p = SimpleNamespace(root=root, build=root / 'build')
                    if downloaded == 'intel':
                        with self.assertRaisesRegex(RuntimeError, 'native ARM64'):
                            hosted.prepare_ppt_review(p)
                        version.assert_not_called()
                        self.assertFalse(exported.exists())
                    else:
                        hosted.prepare_ppt_review(p)
                        selected = pinned if downloaded else default
                        version.assert_called_once_with([selected, '--version'], text=True, timeout=120)
                        self.assertIn(f'LAZYMIND_LIBREOFFICE_PATH={selected}', exported.read_text())
                        self.assertIn(f'LAZYMIND_CI_PPT_PYTHON={python}', exported.read_text())
                    self.assertEqual(run.call_args_list[0].args[0][0], python)
                    self.assertEqual(install.call_count, int(bool(downloaded)))
                    self.assertEqual(probes, [path for path, arch in binaries.items() if arch])

    def test_windows_keeps_its_existing_renderer_and_interpreter(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            office = root / 'LibreOffice/program/soffice.com'
            office.parent.mkdir(parents=True)
            office.touch()
            exported = root / 'github-env'
            with (
                patch.object(hosted.platform, 'IS_WINDOWS', True),
                patch.dict(os.environ, {'GITHUB_ENV': str(exported), 'ProgramFiles': str(root)}),
                patch.object(subprocess, 'run') as run,
                patch.object(subprocess, 'check_output', return_value='LibreOffice 26.8.3') as version,
                contextlib.redirect_stdout(io.StringIO()),
            ):
                hosted.prepare_ppt_review(SimpleNamespace(root=root, build=root / 'build'))
            python = root / 'build/deps/python/windows-amd64/algorithm/Scripts/python.exe'
            run.assert_called_once_with([python, '-c', 'import fitz, pptx'], check=True, timeout=60)
            version.assert_called_once_with([office, '--version'], text=True, timeout=120)
            self.assertIn(f'LAZYMIND_LIBREOFFICE_PATH={office}', exported.read_text())

    def test_archive_replaces_interrupted_or_corrupt_download_before_mounting(self):
        for failure in ('eof', 'checksum', 'both_failed', 'copy_failed'):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                calls = []

                def execute(command, **kwargs):
                    calls.append(command[0])
                    self.assertGreater(kwargs['timeout'], 0)
                    if command[0] == 'curl':
                        output = command[command.index('-o') + 1]
                        self.assertFalse(output.exists())
                        self.assertEqual(command[-1], hosted.OFFICE_DMG_SOURCES[len(calls) - 1][0])
                        self.assertIn('/mac/aarch64/', command[-1])
                        self.assertTrue(command[-1].endswith('_MacOS_aarch64.dmg'))
                        for flag in ('--proto', '--proto-redir'):
                            self.assertEqual(command[command.index(flag) + 1], '=https')
                        if len(calls) == 1 or failure == 'both_failed':
                            output.write_bytes(b'partial')
                            if failure == 'eof':
                                raise subprocess.CalledProcessError(56, command)
                        else:
                            output.write_bytes(b'good')
                    elif command[:2] == ['hdiutil', 'attach']:
                        self.assertIn('-readonly', command)
                        self.assertEqual(command[-1].read_bytes(), b'good')
                    elif command[0] == 'ditto' and failure == 'copy_failed':
                        raise subprocess.CalledProcessError(1, command)

                with (patch.object(hosted, 'OFFICE_DMG_SHA256', hashlib.sha256(b'good').hexdigest()),
                      patch.object(subprocess, 'run', side_effect=execute),
                      contextlib.redirect_stdout(io.StringIO())):
                    if failure == 'both_failed':
                        with self.assertRaisesRegex(RuntimeError, 'Neither official'):
                            hosted.install_office_arm64(root)
                        self.assertEqual(calls, ['curl', 'curl'])
                        continue
                    if failure == 'copy_failed':
                        with self.assertRaises(subprocess.CalledProcessError):
                            hosted.install_office_arm64(root)
                    else:
                        self.assertEqual(hosted.install_office_arm64(root), root / 'LibreOffice.app/Contents/MacOS/soffice')
                    self.assertEqual(calls, ['curl', 'curl', 'hdiutil', 'ditto', 'hdiutil'])


class HostedAgentInstallTests(unittest.TestCase):
    def test_windows_workbuddy_extracts_and_loads_pinned_cli_without_launching_desktop(self):
        for missing in ('', 'bundle', 'chunk', 'startup'):
            with self.subTest(missing=missing), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                archive = root / 'workbuddy.exe'
                archive.touch()
                cli = root / 'workbuddy/resources/app.asar.unpacked/cli'
                launcher = cli / 'bin/codebuddy'
                chunks = cli / 'dist/lazy-lite-wb'

                def extract(command, **kwargs):
                    self.assertEqual(command, ['7z.exe', 'x', '-t7z', '-y', '-o' + str(root / 'workbuddy'),
                                               str(archive), 'resources/app.asar.unpacked/cli/*'])
                    launcher.parent.mkdir(parents=True)
                    (cli / 'product.json').write_text('{}')
                    chunks.mkdir(parents=True)
                    (chunks / 'manifest.json').write_text('{"lazy_files":["fixture.mjs"]}')
                    if missing != 'chunk':
                        (chunks / 'fixture.mjs').touch()
                    if missing != 'bundle':
                        (cli / 'dist/codebuddy-lite-wb.mjs').touch()
                    launcher.write_text(
                        'import os,sys,pathlib\n'
                        'assert sys.argv[1:] == ["--help"]\n'
                        'assert os.environ["CODEBUDDY_FORCE_LITE_WB_BUNDLE"] == "1"\n'
                        'assert os.environ["CODEBUDDY_HOST"] == "workbuddy-desktop"\n'
                        'assert pathlib.Path(os.environ["ACC_PRODUCT_CONFIG_PATH"]).is_file()\n'
                        'pathlib.Path(__file__).with_suffix(".loaded").touch()\n'
                        f'sys.exit({int(missing == "startup")})\n')

                with (patch.object(hosted.platform, 'IS_WINDOWS', True),
                      patch.object(hosted, 'download_workbuddy', return_value=(archive, 'digest')),
                      patch.object(hosted.shutil, 'which', return_value='7z.exe'),
                      patch.object(hosted, 'run', side_effect=extract)):
                    if missing:
                        error = subprocess.CalledProcessError if missing == 'startup' else RuntimeError
                        with self.assertRaises(error):
                            hosted.install_workbuddy(SimpleNamespace(root=root), sys.executable)
                    else:
                        command, digest = hosted.install_workbuddy(SimpleNamespace(root=root), sys.executable)
                        self.assertEqual((command, digest), ([sys.executable, str(launcher)], 'digest'))
                        self.assertFalse(archive.exists())
                self.assertEqual(launcher.with_suffix('.loaded').exists(), missing in ('', 'startup'))

    def test_windows_install_only_prepares_selected_agents(self):
        for selected in (*hosted.e2e.AGENTS, 'all'):
            with (
                self.subTest(agent=selected),
                tempfile.TemporaryDirectory() as tmp,
                patch.object(hosted.platform, 'IS_WINDOWS', True),
                patch.object(hosted.shutil, 'which', return_value='node.exe'),
                patch.object(hosted, 'install_npm_agent', side_effect=lambda p, agent, node: [node, agent]) as npm,
                patch.object(hosted, 'install_workbuddy', return_value=(['node.exe', 'workbuddy'], 'digest')) as buddy,
                patch.object(hosted.subprocess, 'run') as init_profile,
                patch.object(hosted.e2e, 'version', return_value='test-version'),
                patch.object(hosted, 'setup_codex_windows_sandbox', return_value=Path(tmp) / 'codex-home') as sandbox,
            ):
                root = Path(tmp)
                p = SimpleNamespace(root=root, output=root / 'results')
                exported = root / 'github-env'
                with patch.dict(os.environ, {'GITHUB_ENV': str(exported)}):
                    hosted.install_agents(p, selected)

                expected = set(hosted.e2e.AGENTS) if selected == 'all' else {selected}
                commands = json.loads((root / 'agent-commands.json').read_text())
                versions = json.loads((p.output / 'installed-agents.json').read_text())
                self.assertEqual(set(commands), expected)
                self.assertEqual(set(versions['versions']), expected)
                self.assertEqual({call.args[1] for call in npm.call_args_list}, expected - {'workbuddy'})
                self.assertEqual(buddy.call_count, int('workbuddy' in expected))
                self.assertEqual(init_profile.call_count, int('deepseek-harness' in expected))
                self.assertEqual(sandbox.call_count, int('codex' in expected))
                self.assertEqual('LAZYMIND_CI_CODEX_HOME=' in exported.read_text(), 'codex' in expected)


class HostedSandboxSetupTests(unittest.TestCase):
    def test_setup_waits_for_completion_and_rejects_failure(self):
        for success in (True, False):
            with self.subTest(success=success), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                script = root / 'setup-fixture.py'
                script.write_text('''import json,sys
for line in sys.stdin:
 request=json.loads(line); method=request['method']; ident=request.get('id')
 if method=='initialized': continue
 if method=='initialize': result={}
 elif method=='windowsSandbox/readiness': result={'status':'updateRequired'}
 elif method=='windowsSandbox/setupStart':
  assert request['params']['mode']=='elevated'
  print(json.dumps({'id':ident,'result':{'started':True}}),flush=True)
  print(json.dumps({'method':'windowsSandbox/setupCompleted','params':{'success':SUCCESS,'error':None if SUCCESS else 'fixture failure'}}),flush=True)
  continue
 else: raise AssertionError(method)
 print(json.dumps({'id':ident,'result':result}),flush=True)
'''.replace('SUCCESS', repr(success)), encoding='utf-8')
                args = SimpleNamespace(root=root, home=root / 'connector', output=root)
                with patch.object(hosted.e2e, 'clean_env', return_value=os.environ.copy()), contextlib.redirect_stdout(io.StringIO()):
                    if success:
                        self.assertEqual(hosted.setup_codex_windows_sandbox(args, [sys.executable, str(script)]), root / 'codex-home')
                    else:
                        with self.assertRaisesRegex(RuntimeError, 'sandbox setup failed'):
                            hosted.setup_codex_windows_sandbox(args, [sys.executable, str(script)])


if __name__ == '__main__':
    unittest.main()
