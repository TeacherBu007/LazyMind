"""A published three-slide deck must match a real, successful review receipt."""
import base64
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zipfile

sys.path.insert(0, str(Path(__file__).parents[1]))
import agent_e2e as runner
import agent_e2e_ppt_review as review


def passed(digest):
    return {'quality_status': 'passed', 'final_sha256': digest, 'reviewed_pages': 3,
            'checks': [{'status': 'passed', 'reviewed_pages': 3, 'pptx_sha256': digest}],
            'cost': {'model_requests': 1}}


def write_test_pages(root):
    pages = root / 'deck/pages'
    pages.mkdir(parents=True)
    for i in range(1, 4):
        (pages / f'page_{i:03}.html').write_text('page')
        (pages / f'page_{i:03}.notes.txt').write_text(f'讲稿 {i}', encoding='utf-8')
    return root / 'deck/presentation.pptx'


def write_test_deck(target, *, empty_page=None, empty_notes=None):
    ns = ('xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
          'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"')
    with zipfile.ZipFile(target, 'w') as archive:
        ids = ''.join(f'<p:sldId id="{i}"/>' for i in range(1, 4))
        archive.writestr('ppt/presentation.xml', f'<p:presentation {ns}>{ids}</p:presentation>')
        for i in range(1, 4):
            text = '' if empty_page == i else '检索增强生成测试'
            notes = '' if empty_notes == i else f'讲稿 {i}'
            archive.writestr(f'ppt/slides/slide{i}.xml',
                f'<p:sld {ns}><p:sp><p:txBody><a:p><a:r><a:t>{text}</a:t></a:r>'
                f'<a:fld type="slidenum"><a:t>{i}</a:t></a:fld></a:p></p:txBody></p:sp></p:sld>')
            archive.writestr(f'ppt/notesSlides/notesSlide{i}.xml', f'<p:notes {ns}>'
                f'<p:sp><p:ph type="body"/><p:txBody><a:t>{notes}</a:t></p:txBody></p:sp>'
                f'<p:sp><p:ph type="sldNum"/><p:txBody><a:t>{i}</a:t></p:txBody></p:sp></p:notes>')


class FinalPptxReviewTests(unittest.TestCase):
    def test_export_helper_corrects_rejected_inputs_then_uses_the_case_deck_and_receipt(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            case = root / 'CI 用例'
            deck = case / 'deck'
            pages = deck / 'pages'
            pages.mkdir(parents=True)
            config = root / 'route.json'
            config.write_text(json.dumps({'version': 1, 'llm': {'api_key_env': 'FIXTURE_SESSION',
                'base_url': 'https://model.example/v1', 'model': 'test-model'}}))
            target = deck / 'presentation.pptx'

            def helper(path):
                env = {**os.environ, 'LAZYMIND_CI_LLM_BASE_URL': proxy.base_url, 'FIXTURE_SESSION': proxy.token}
                result = subprocess.run([sys.executable, str(runner.SCRIPT), 'provider-ppt-export',
                    '--providers-config', str(config), '--deck-dir', str(path)], cwd=case, env=env,
                    capture_output=True, encoding='utf-8', timeout=10)
                self.assertNotIn(proxy.token, result.stdout + result.stderr)
                self.assertNotIn('private-fixture', result.stdout + result.stderr)
                self.assertEqual(result.stderr, '')
                data = json.loads(result.stdout)
                self.assertEqual(result.returncode, 0 if data['status'] == 'ok' else 1)
                return data

            def rejected(path, code):
                data = helper(path)
                self.assertEqual(data['error'], code)
                self.assertTrue(data['hint'])
                self.assertEqual(proxy.diagnostics[-1], {'route': '/ci/ppt-export', 'code': code, 'status': 400})

            def render(timeout):
                write_test_deck(target)
                return b'{"success":true,"converted":3}', b''

            export = runner.ppt_export_callback(case, {}, lambda path, env: passed(hashlib.sha256(path.read_bytes()).hexdigest()))
            with (runner.providers.ModelProxy({}, ppt_export=export) as proxy,
                  patch.object(runner.shutil, 'which', return_value='node'),
                  patch.object(runner.host_platform, 'ProcessTree') as tree):
                rejected('../private-fixture', 'export_must_use_this_fixture_deck')
                rejected('deck', 'invalid_three_slide_fixture')
                for i in range(1, 4):
                    (pages / f'page_{i:03}.html').write_text('<h1>检索测试</h1>', encoding='utf-8')
                extra = deck / 'private-fixture.ps1'
                extra.touch()
                rejected(deck, 'export_fixture_unsupported_file')
                extra.unlink()
                notes = pages / 'page_001.notes.txt'
                notes.write_text('讲稿', encoding='utf-16')
                rejected('deck', 'export_fixture_invalid_encoding')
                notes.write_text('讲稿 1\r\n', encoding='utf-8-sig')
                rejected('deck', 'export_fixture_missing_notes')
                (pages / 'page_002.notes.txt').write_text('讲稿 2', encoding='utf-8')
                (pages / 'page_003.notes.txt').write_text('  ', encoding='utf-8')
                rejected('deck', 'export_fixture_missing_notes')
                (pages / 'page_003.notes.txt').write_text('讲稿 3', encoding='utf-8')
                tree.assert_not_called()
                tree.return_value.process.returncode = 0
                tree.return_value.process.communicate.side_effect = render
                for path in ('deck', deck):
                    result = helper(path)
                    self.assertEqual(result['status'], 'ok')
                    self.assertEqual(Path(result['path']), target)
                    self.assertTrue(review.verified(result['review'], hashlib.sha256(target.read_bytes()).hexdigest()))
                    self.assertIn(str(deck), tree.call_args.args[0])
                    self.assertEqual(tree.call_args.kwargs['env'], {'LAZYMIND_PPT_EXTERNAL_OFFLINE': '1'})

    def test_hosted_export_rejects_raster_slides_missing_text_and_number_only_notes_before_review(self):
        with (tempfile.TemporaryDirectory() as tmp, patch.object(runner.shutil, 'which', return_value='node'),
              patch.object(runner.host_platform, 'ProcessTree') as tree):
            root = Path(tmp)
            target = write_test_pages(root)
            export = runner.ppt_export_callback(root, {}, lambda *_: self.fail('invalid export reached review'))
            tree.return_value.process.returncode = 0
            with runner.providers.ModelProxy({}, ppt_export=export) as proxy:
                row = {'base_url': proxy.base_url, 'api_key': proxy.token}
                for options, raster, code in (({}, 1, 'export_slide_not_editable'),
                                              ({'empty_page': 2}, 0, 'export_slide_not_editable'),
                                              ({'empty_notes': 3}, 0, 'export_notes_mismatch')):
                    write_test_deck(target, **options)
                    payload = {'success': True, 'converted': 3, 'rasterFallbacks': raster}
                    tree.return_value.process.communicate.return_value = json.dumps(payload).encode(), b''
                    result = runner.providers.proxy_ppt_export(row, 'deck')
                    self.assertEqual(result['error'], code)
                    self.assertTrue(result['hint'])
            # Non-hosted exports retain their existing optional notes policy.
            (root / 'deck/pages/page_002.notes.txt').unlink()
            self.assertEqual(runner.ppt_export_callback(root, {})({'deck_dir': 'deck'})['status'], 'ok')

    def test_export_business_failures_keep_safe_diagnostics_and_review_receipt(self):
        with (tempfile.TemporaryDirectory() as tmp, patch.object(runner.shutil, 'which', return_value='node'),
              patch.object(runner.host_platform, 'ProcessTree') as tree):
            root = Path(tmp)
            write_test_deck(write_test_pages(root))
            receipt = {'quality_status': 'needs_revision'}
            tree.return_value.process.returncode = 0
            tree.return_value.process.communicate.side_effect = [
                (b'{"error":"private-fixture"}', b'private-stderr'),
                subprocess.TimeoutExpired('node', 240), (b'', b''),
                (b'{"success":true,"converted":3}', b'')]
            export = runner.ppt_export_callback(root, {}, lambda *_: receipt)
            with runner.providers.ModelProxy({}, ppt_export=export) as proxy:
                row = {'base_url': proxy.base_url, 'api_key': proxy.token}
                for code in ('native_ppt_export_failed', 'native_ppt_export_timeout', 'final_pptx_review_not_passed'):
                    result = runner.providers.proxy_ppt_export(row, 'deck')
                    self.assertEqual((result['status'], result['error']), ('failed', code))
                    self.assertEqual(proxy.diagnostics[-1], {'route': '/ci/ppt-export', 'status': 200, 'code': code})
                    self.assertNotIn('private-', json.dumps(result))
                self.assertEqual(result['review'], receipt)
                self.assertTrue(Path(result['fallback_path']).is_file())

    def test_review_sends_each_rendered_page_to_the_configured_model(self):
        with tempfile.TemporaryDirectory() as tmp:
            pages = [Path(tmp) / f'{n}.png' for n in range(3)]
            for n, p in enumerate(pages):
                p.write_bytes(b'page-' + bytes([n]))
            for api in ('openai-responses', 'openai-compatible'):
                with self.subTest(api=api), patch.object(review.providers, 'request_json') as call:
                    row = {'model': 'ci-model', 'api': api}
                    call.return_value = {'status': 'completed', 'output': [{'type': 'message',
                        'content': [{'type': 'output_text', 'text': 'review text'}]}],
                        'choices': [{'message': {'content': 'review text'}}]}
                    self.assertEqual(review.vision(row, 'system', 'inspect', pages), 'review text')
                    call.assert_called_once()
                    route, suffix, payload = call.call_args.args
                    self.assertIs(route, row)
                    self.assertEqual(payload['model'], row['model'])
                    if api == 'openai-responses':
                        self.assertEqual(suffix, '/responses')
                        self.assertEqual(payload['instructions'], 'system')
                        urls = [part['image_url'] for part in payload['input'][0]['content'][1:]]
                    else:
                        self.assertEqual(suffix, '/chat/completions')
                        urls = [p['image_url']['url'] for p in payload['messages'][1]['content'][1:]]
                    self.assertEqual(urls, ['data:image/png;base64,' + base64.b64encode(p.read_bytes()).decode()
                                            for p in pages])

    def test_review_worker_keeps_token_out_of_office_and_only_adopts_verified_repairs(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / 'presentation.pptx'
            row = {'api_key': 'temporary-proxy-session'}
            digest = hashlib.sha256(b'repaired').hexdigest()
            original = hashlib.sha256(b'original').hexdigest()
            def worker(raw, timeout):
                self.assertEqual(json.loads(raw), row)
                root = tree.call_args.kwargs['cwd']
                self.assertEqual((root / 'input.pptx').read_bytes(), b'original')
                (root / 'receipt.json').write_text(json.dumps(receipt))
                (root / 'accepted.pptx').write_bytes(b'repaired')
            for changes, accepted in (({}, True), ({'quality_status': 'unavailable'}, False),
                    ({'source_sha256': 'different'}, False), ({'final_sha256': 'different'}, False),
                    ({'reviewed_pages': 2}, False), ({'cost': {'model_requests': 0}}, False)):
                with (self.subTest(changes=changes), patch.object(review.host_platform, 'ProcessTree') as tree,
                      patch.dict(os.environ, {'LAZYMIND_CI_PPT_PYTHON': sys.executable,
                                              'LAZYMIND_LIBREOFFICE_PATH': sys.executable})):
                    source.write_bytes(b'original')
                    receipt = {**passed(digest), 'source_sha256': original, **changes}
                    tree.return_value.process.communicate.side_effect = worker
                    tree.return_value.process.returncode = 0
                    result = review.review_export(source, {}, row)
                    self.assertEqual(review.verified(result, digest), accepted)
                    self.assertEqual(source.read_bytes(), b'repaired' if accepted else b'original')
                    self.assertNotIn(row['api_key'], str(tree.call_args))
                    tree.return_value.close.assert_called_once()

    def test_missing_renderer_does_not_report_success_or_start_process(self):
        with patch.dict(os.environ, {}, clear=True), patch.object(review.host_platform, 'ProcessTree') as tree:
            result = review.review_export(Path('fixture.pptx'), {}, {})
            self.assertEqual(result['error'], 'ppt_review_runtime_missing')
            self.assertFalse(review.verified(result, 'any'))
            tree.assert_not_called()

    def test_completed_workflow_checks_downloaded_pptx_against_controller_receipt(self):
        class Client:
            def call(self, name, **kwargs):
                return {'control': {'continuation': 'completed'}, 'projection': {'completed': True}}
        for receipts, expected in (([], 'failed'), ([passed('prior')], 'failed'), ([passed('final')], 'passed')):
            with self.subTest(receipts=receipts), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                (root / 'mcp.jsonl').write_text(json.dumps({'tool': 'workflow.start', 'session_id': 'session',
                                                            'revision_id': 'revision'}))
                result = {'case': 'ppt', 'revision_id': 'revision', 'ppt_review_required': True,
                          'turns': [{'seconds': 1, 'ppt_reviews': receipts}]}
                with patch.object(runner, 'collect_artifacts', return_value=(
                        [], [{'sha256': 'final', 'slides': 3}], {'native_pptx'})):
                    runner.finish_run(SimpleNamespace(timeout=10, max_turns=3), result, root, Client(), {})
                self.assertEqual(result['status'], expected)
                if expected == 'failed':
                    self.assertEqual(result['reason'], 'published_pptx_visual_review_not_verified')
                    self.assertFalse(result.get('business_artifacts_verified'))
                else:
                    self.assertTrue(result['business_artifacts_verified'])


if __name__ == '__main__':
    unittest.main()
