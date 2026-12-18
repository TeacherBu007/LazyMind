"""Hosted reports must account for the requested cases without publishing credentials."""
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
import xml.etree.ElementTree as ET

sys.path.insert(0, str(Path(__file__).parents[1]))
import agent_e2e as runner
import agent_e2e_hosted as hosted


class HostedReportingTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.output = self.root / 'results'

    def report(self, status, *options):
        result = subprocess.run([sys.executable, str(runner.SCRIPT), 'report', '--output', self.output,
                                 '--home', self.root, *options], capture_output=True, encoding='utf-8',
                                env={**os.environ, 'GITHUB_ACTIONS': 'true', 'PYTHONUTF8': '1'}, timeout=10)
        self.assertEqual(result.returncode, status, result.stderr)
        self.assertEqual(result.stdout, (self.output / 'report.md').read_text(encoding='utf-8'))
        return ET.parse(self.output / 'junit.xml').getroot()

    def test_missing_runtime_still_reports_all_requested_probes(self):
        (self.root / 'credentials.json').write_text('incomplete bootstrap')
        suite = self.report(1, '--agent', 'all', '--case', 'all', '--probe')
        self.assertEqual(suite.get('failures'), '0')
        self.assertEqual(suite.get('skipped'), '9')
        for case in suite.findall('testcase'):
            self.assertTrue(case.get('classname').endswith('.read_only_mcp_connectivity'))
            self.assertIn('未执行', case.find('skipped').get('message'))

    def test_only_explicit_plan_checks_for_missing_results_in_the_requested_scope(self):
        runner.write_json(self.output / 'test/result.json', {'agent': 'codex', 'case': 'ppt', 'status': 'passed'})
        self.assertEqual(self.report(0).get('tests'), '1')
        self.assertEqual(self.report(0, '--agent', 'codex', '--case', 'ppt').get('failures'), '0')
        self.assertEqual(self.report(1, '--agent', 'codex', '--case', 'all').get('skipped'), '2')
        self.assertIn('2 项未执行', (self.output / 'report.md').read_text(encoding='utf-8'))
        suite = self.report(1, '--agent', 'codex', '--case', 'ppt', '--probe')
        self.assertEqual(suite.get('skipped'), '1')
        self.assertEqual(len(json.loads((self.output / 'history.json').read_text())), 1)

    def test_redaction_covers_logs_diagnostics_and_saved_reports(self):
        directory = self.output / 'case'
        result = {'agent': 'codex', 'case': 'ppt', 'status': 'failed',
                  'reason': 'error {"access_token": "private-one"}',
                  'turns': [{'last_message': "{'api_key': 'private-two'}",
                             'diagnostics': ['Cookie: a=private-three; b=private-four']}]}
        runner.write_json(directory / 'result.json', result)
        event = {'diagnostic': 'https://example.invalid/?X-Amz-Signature=private-five',
                 'nested': {'password': 'private-six'}}
        (directory / 'mcp.jsonl').write_text(json.dumps(event) + '\n')
        (self.root / 'core.log').write_text('Startup failed\nSet-Cookie: id=private-seven\n')
        (self.root / 'unrelated.log').write_text('private-eight')
        with contextlib.redirect_stdout(io.StringIO()) as log:
            hosted.diagnose(SimpleNamespace(logs=self.root, runtime=self.root))
            runner.failure_diagnostics(result, directory)
        self.report(1)
        self.assertIn('Startup failed', log.getvalue())
        self.assertIn('[URL]', log.getvalue())
        self.assertIn('"password": "[REDACTED]"', log.getvalue())
        self.assertNotIn('private-', log.getvalue())
        for path in [directory / 'failure-diagnostics.json', *self.output.glob('*.*')]:
            self.assertNotIn('private-', path.read_text(encoding='utf-8'), path.name)
