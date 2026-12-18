"""Check the hosted WorkBuddy targets without downloading the desktop app."""
import io
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
import zipfile
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parents[1]))
import agent_e2e_hosted as hosted


class WorkBuddyDistributionTests(unittest.TestCase):
    def test_pinned_arm64_macos_and_x64_windows_packages(self):
        for windows, target, ext, expected in (
            (False, 'darwin-arm64', 'zip', 'fe5d9be52791bb10df320ff7f66a24923a279f588dfe55284911f30a64eaeef8'),
            (True, 'win32-x64-user', 'exe', '38841a16a766e488eeba9adf322b92239e69cbb7a309dac7a35fee495496441c'),
        ):
            with (self.subTest(target=target), tempfile.TemporaryDirectory() as tmp,
                  patch.object(hosted.platform, 'IS_WINDOWS', windows),
                  patch.object(hosted.urllib.request, 'urlopen', return_value=io.BytesIO(b'fixture')) as download,
                  patch.object(hosted.hashlib, 'file_digest') as checksum):
                checksum.return_value.hexdigest.return_value = expected
                archive, digest = hosted.download_workbuddy(Path(tmp))
                self.assertEqual(download.call_args.args[0], f'https://download.codebuddy.ai/workbuddy/saas/{target}/'
                                 f'WorkBuddy-{target}-5.11.4.44121853-0026dff0.{ext}')
                self.assertEqual((archive.suffix, archive.read_bytes(), digest), ('.' + ext, b'fixture', expected))
                self.assertEqual(checksum.call_args.args[1], 'sha256')

    @unittest.skipIf(os.name == 'nt', 'POSIX mode bits are used on macOS')
    def test_macos_cli_preserves_helper_execute_bits_only_where_set(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = root / 'workbuddy.zip'
            prefix = 'WorkBuddy AI.app/Contents/Resources/app.asar.unpacked/cli/'
            tool = 'vendor/ripgrep/arm64-darwin/rg'
            with zipfile.ZipFile(archive, 'w') as bundle:
                helper = zipfile.ZipInfo(prefix + tool)
                helper.external_attr = 0o100744 << 16
                bundle.writestr(helper, b'helper')
                bundle.writestr(prefix + 'product.json', b'{}')
                bundle.writestr(prefix + 'bin/codebuddy', b'launcher')
            with (patch.object(hosted.platform, 'IS_WINDOWS', False),
                  patch.object(hosted, 'download_workbuddy', return_value=(archive, 'digest'))):
                command, _ = hosted.install_workbuddy(SimpleNamespace(root=root), 'node')
            cli = Path(command[1]).parents[1]
            self.assertTrue((cli / tool).stat().st_mode & 0o100)
            self.assertFalse((cli / 'product.json').stat().st_mode & 0o111)

    def test_arm64_digest_mismatch_stops_before_extraction(self):
        with (tempfile.TemporaryDirectory() as tmp,
              patch.object(hosted.platform, 'IS_WINDOWS', False),
              patch.object(hosted.urllib.request, 'urlopen', return_value=io.BytesIO(b'wrong build')),
              self.assertRaisesRegex(RuntimeError, 'SHA-256 mismatch')):
            hosted.install_workbuddy(hosted.paths(Path(tmp)), 'node')
