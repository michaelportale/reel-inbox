"""Live-path contracts with local fixtures: no network or model downloads."""
import contextlib
from datetime import timedelta
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import process as p
from test_visual_text import fixture_visual_command, install_stub_vision
from test_process import capture, note_text, NOW


class AdapterTests(unittest.TestCase):
    def test_interrupted_transcription_reuses_download_on_next_run(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            c = {'source_id': 'instagram-A', 'retrieval_url': 'https://instagram.com/reel/A/'}
            install_stub_vision(root)
            first = p.PublicInstagramAdapter(root, root/'model', 'run1')
            calls = []
            def command(cmd, **kwargs):
                calls.append(cmd)
                if '--load-info-json' in cmd:
                    directory = Path(cmd[-1]).parent
                    (directory/'media.mp4').write_bytes(b'fixture media')
                if cmd[0] == 'ffprobe':
                    return subprocess.CompletedProcess(cmd, 0, '{"format":{"duration":"1"},"streams":[{"codec_type":"audio"}]}', '')
                if '--transcribe' in cmd:
                    if first.run_id == 'run1':
                        Path(cmd[-1]).write_text('{\"text\":')
                        return subprocess.CompletedProcess(cmd, 1, '', 'temporary local failure')
                    Path(cmd[-1]).write_text('{"text":"speech","segments":[{"start":0,"end":1,"text":"speech"}]}')
                if result := fixture_visual_command(cmd):
                    return result
                return subprocess.CompletedProcess(cmd, 0, '', '')
            with patch.object(first, '_metadata', return_value={'id': 'A', 'formats': [{}]}), patch('process.bounded_run', side_effect=command):
                self.assertEqual(first.prepare(c)['kind'], 'local-transcription-error')
            first.run_id = 'run2'
            with patch.object(first, '_metadata', side_effect=AssertionError('metadata must be reused')), patch('process.bounded_run', side_effect=command):
                self.assertEqual(first.prepare(c)['kind'], 'ready')
            self.assertEqual(sum('--load-info-json' in cmd for cmd in calls), 1)

    def test_failed_download_refreshes_metadata_on_later_run(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            c = {'source_id': 'instagram-A', 'retrieval_url': 'https://instagram.com/reel/A/'}
            install_stub_vision(root)
            for run in ('run1', 'run2'):
                adapter = p.PublicInstagramAdapter(root, root/'model', run)
                with patch.object(adapter, '_metadata', return_value={'id': 'A'}) as metadata, patch('process.bounded_run', return_value=subprocess.CompletedProcess([], 1, '', 'HTTP Error 403')):
                    self.assertEqual(adapter.prepare(c)['kind'], 'ambiguous')
                    metadata.assert_called_once()
            self.assertTrue((root/'assets/instagram-A/run1/metadata.json').exists())

    def test_cached_short_identity_needs_no_network(self):
        with tempfile.TemporaryDirectory() as td:
            a = p.PublicInstagramAdapter(Path(td), Path(td)/'model', 'run')
            with patch.object(a, '_metadata', side_effect=AssertionError('network forbidden')):
                self.assertEqual(a.resolve({'original_url': 'https://instagram.com/share/XYZ/', 'source_id': 'instagram-A'}), {'source_id': 'instagram-A'})

    def test_errors_require_positive_evidence_and_temporary_errors_do_not_escalate(self):
        for message, kind in [
            ('HTTP Error 429: Too Many Requests', 'rate-limit'),
            ('The webpage request was redirected to the login page', 'login'),
            ('Connection timed out', 'timeout'),
            ('Unable to resolve host: Name or service not known', 'network'),
            ('Instagram sent an empty media response. Check if accessible without being logged-in', 'ambiguous'),
            ('This video is unavailable', 'ambiguous'),
            ('Instagram sent an empty media response. Check if this post is accessible without being logged-in. If not, use --cookies-from-browser or --cookies for the authentication.', 'ambiguous'),
        ]:
            result = p.classify_retrieval_error(message)
            self.assertEqual(result['kind'], kind)
            self.assertNotIn('login_usable', result)
        result = p.classify_retrieval_error('There is no video in this post')
        self.assertEqual(result['blocked_reason'], 'not-video')

    def test_carousel_metadata_blocks_before_video_download(self):
        self.assertEqual(p.classify_metadata({'_type': 'playlist', 'entries': [{'formats': []}]}),
                         {'kind': 'blocked', 'blocked_reason': 'not-video',
                          'evidence': 'Instagram metadata identifies a carousel/playlist; image and mixed posts are outside this MVP.'})
        self.assertIsNone(p.classify_metadata({'id': 'A', 'formats': [{'vcodec': 'vp9'}]}))

    def test_unsupported_host_never_invokes_a_downloader(self):
        with tempfile.TemporaryDirectory() as td:
            a = p.PublicInstagramAdapter(Path(td), Path(td)/'model', 'run')
            with patch('process.bounded_run', side_effect=AssertionError('network forbidden')):
                result = a.resolve({'original_url': 'https://example.com/test'})
            self.assertEqual(result['kind'], 'unsupported-platform')

    def test_download_command_keeps_intermediates_and_ignores_external_config(self):
        with tempfile.TemporaryDirectory() as td:
            a = p.PublicInstagramAdapter(Path(td), Path(td)/'model', 'run')
            cmd = a.download_command(Path(td)/'metadata.json', Path(td))
            self.assertIn('--ignore-config', cmd)
            self.assertIn('--keep-video', cmd)
            self.assertIn('--no-overwrites', cmd)
            self.assertNotIn('--cookies-from-browser', cmd)
            self.assertIn('--load-info-json', cmd)

    def test_timeout_is_deferred_and_does_not_leak_output(self):
        with tempfile.TemporaryDirectory() as td:
            a = p.PublicInstagramAdapter(Path(td), Path(td)/'model', 'run')
            with patch('process.bounded_run', side_effect=subprocess.TimeoutExpired('cmd', 10)):
                result = a.resolve({'original_url': 'https://www.instagram.com/share/ABC/'})
            self.assertEqual(result['kind'], 'timeout')

    def test_receipt_reuses_assets_and_missing_file_does_not_silently_refetch(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            transcript = root/'transcript.json'
            transcript.write_text('{"text":"hello","segments":[]}')
            data = {'kind': 'partial', 'assets': {'transcript': str(transcript)}, 'source_id': 'instagram-A'}
            receipt = root/'assets/instagram-A/prepared.json'
            receipt.parent.mkdir(parents=True)
            receipt.write_text(json.dumps(data))
            a = p.PublicInstagramAdapter(root, root/'model', 'run')
            with patch('process.bounded_run', side_effect=AssertionError('must reuse')):
                self.assertEqual(a.prepare({'source_id': 'instagram-A'}), data)
            transcript.rename(root/'retained.json')
            with patch('process.bounded_run', side_effect=AssertionError('must not refetch missing evidence')):
                self.assertEqual(a.prepare({'source_id': 'instagram-A'})['kind'], 'local-assets-unavailable')


class PublishingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.vault = self.root/'vault'
        self.notes = self.vault/'notes'
        self.notes.mkdir(parents=True)
        self.state = p.new_cache()
        c = capture('A')
        c['source_id'] = 'instagram-A'
        entry = p.apply_result(p.initial_entry(c), {'kind': 'ready', 'assets': {}}, 'prepare-1')
        p.save_entry(self.state, entry)
        self.bundle = {'notes': [{'source_id': 'instagram-A', 'preparation_run_id': 'prepare-1',
                                 'expected_sha256': None, 'title': 'Test reel', 'claim': 'Claim',
                                 'verdict': 'Qualified verdict', 'artifacts': 'Evidence at 00:10',
                                 'next_action': 'Try a small experiment.'}],
                       'digest': [{'source_id': 'instagram-A', 'benefit': 'Useful', 'effort': 'Ten minutes',
                                   'uncertainty': 'Not benchmarked', 'next_action': 'Try it'}],
                       'digest_expected_sha256': None}

    def test_publishes_notes_before_digest_then_reconciliation_marks_processed(self):
        result = p.publish_bundle(self.bundle, self.vault, self.state, NOW)
        note = p.read_note(self.notes/'instagram-A.md')['metadata']
        self.assertEqual(note['preparation_run_id'], 'prepare-1')
        self.assertEqual(note['review'], 'new')
        self.assertEqual(note['digest_weeks'], ['2026-W42'])
        self.assertIn('[[notes/instagram-A|Test reel]]', (self.vault/'digest.md').read_text())
        reconciled = p.reconcile_notes(self.notes, self.state)
        self.assertTrue(p.entries_by_source(reconciled)['instagram-A']['processed'])
        self.assertEqual(result['notes_written'], 1)

    def test_wrong_preparation_marker_writes_nothing(self):
        self.bundle['notes'][0]['preparation_run_id'] = 'wrong'
        with self.assertRaises(p.ConflictError):
            p.publish_bundle(self.bundle, self.vault, self.state, NOW)
        self.assertEqual(list(self.notes.iterdir()), [])

    def test_stale_digest_and_note_preconditions_leave_existing_content_intact(self):
        (self.vault/'digest.md').write_text('Human digest')
        with self.assertRaises(p.ConflictError):
            p.publish_bundle(self.bundle, self.vault, self.state, NOW)
        self.assertEqual(list(self.notes.iterdir()), [])
        self.assertEqual((self.vault/'digest.md').read_text(), 'Human digest')

    def test_refresh_preserves_unknown_metadata_and_human_sections(self):
        p.publish_bundle(self.bundle, self.vault, self.state, NOW)
        path = self.notes/'instagram-A.md'
        original = path.read_text().replace('review: new', 'review: keep').replace('## Human notes\n', '## Human notes\nMy decision.\n')
        original = original.replace('source_id:', 'custom_field: personal\nsource_id:', 1)
        path.write_text(original)
        self.bundle['notes'][0].update(expected_sha256=p.url_hash(original), next_action='DO NOT REPLACE')
        self.bundle['digest'] = []
        self.bundle['digest_expected_sha256'] = p.url_hash((self.vault/'digest.md').read_text())
        p.publish_bundle(self.bundle, self.vault, self.state, NOW)
        updated = p.read_note(path)
        self.assertEqual(updated['metadata']['review'], 'keep')
        self.assertEqual(updated['metadata']['custom_field'], 'personal')
        self.assertEqual(p.human_sections(updated['body']), p.human_sections(p.parse_note(original)['body']))

    def republish(self, now):
        text = (self.notes/'instagram-A.md').read_text()
        self.bundle['notes'][0]['expected_sha256'] = p.url_hash(text)
        self.bundle['digest'] = []
        digest = self.vault/'digest.md'
        self.bundle['digest_expected_sha256'] = p.url_hash(digest.read_text()) if digest.exists() else None
        p.publish_bundle(self.bundle, self.vault, self.state, now)
        return p.read_note(self.notes/'instagram-A.md')['metadata']

    def test_new_note_records_its_first_publish_date(self):
        p.publish_bundle(self.bundle, self.vault, self.state, NOW)
        note = p.read_note(self.notes/'instagram-A.md')['metadata']
        self.assertEqual(note.get('first_published_at'), NOW.isoformat())

    def test_republishing_keeps_the_first_publish_date(self):
        p.publish_bundle(self.bundle, self.vault, self.state, NOW)
        for days in (30, 60):
            later = NOW + timedelta(days=days)
            note = self.republish(later)
            self.assertEqual(note.get('first_published_at'), NOW.isoformat())
            self.assertEqual(note['processed_at'], later.isoformat())

    def test_republishing_a_note_without_the_field_uses_its_previous_processed_date(self):
        (self.notes/'instagram-A.md').write_text(note_text(processed_at='2026-10-01T12:00:00+00:00'))
        note = self.republish(NOW)
        self.assertEqual(note.get('first_published_at'), '2026-10-01T12:00:00+00:00')

    def test_invalid_first_publish_date_is_rejected(self):
        for value in (None, 'October', '2026-10-01T12:00:00'):
            with self.subTest(value=value), self.assertRaises(p.InputError):
                p.parse_note(note_text(first_published_at=value))

    def test_digest_rejects_more_than_three_and_ineligible_notes(self):
        self.bundle['digest'] *= 4
        with self.assertRaises(p.InputError):
            p.publish_bundle(self.bundle, self.vault, self.state, NOW)
        self.assertEqual(list(self.notes.iterdir()), [])

    def test_note_counts_track_kept_and_exhausted_new(self):
        p.publish_bundle(self.bundle, self.vault, self.state, NOW)
        path = self.notes/'instagram-A.md'
        original = path.read_text()
        path.write_text(original.replace('review: new', 'review: keep'))
        self.assertEqual(p.note_counts(self.notes, '2026-W44')['kept_pending'], 1)
        path.write_text(original.replace('- 2026-W42', '- 2026-W42\n- 2026-W43'))
        self.assertEqual(p.note_counts(self.notes, '2026-W44')['exhausted_unreviewed'], 1)
        self.assertEqual(p.note_counts(self.notes, '2026-W43')['exhausted_unreviewed'], 0)

    def test_cli_modes_are_mutually_exclusive(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as error:
            p.main(['--preview', '--publish', 'bundle.json', '--inbox', 'inbox.md', '--notes', 'notes'])
        self.assertEqual(error.exception.code, 2)

    def test_cli_live_with_mock_adapter_prepares_without_mutating_inbox(self):
        inbox = self.vault/'inbox.md'
        original = p.HEADER+'\n2026-10-15T09:00:00-04:00 | https://www.instagram.com/reel/A/\n'
        inbox.write_text(original)
        model = self.root/'model'
        model.mkdir()
        (model/'config.json').write_text('{}')
        (model/'weights.safetensors').write_text('fixture')
        config = self.root/'config.json'
        config.write_text(json.dumps({'vault': str(self.vault), 'model': str(model)}))
        with patch.object(p.PublicInstagramAdapter, 'resolve', return_value={'source_id': 'instagram-A'}), \
             patch.object(p.PublicInstagramAdapter, 'prepare', return_value={'kind': 'ready', 'assets': {}}), \
             contextlib.redirect_stdout(io.StringIO()) as output:
            code = p.main(['--config', str(config), '--work-dir', str(self.root/'work')])
        self.assertEqual(code, 0)
        manifest = json.loads(output.getvalue())
        self.assertEqual(manifest['mode'], 'prepared-evidence')
        self.assertEqual(len(manifest['pending_notes']), 1)
        self.assertEqual(inbox.read_text(), original)
        self.assertEqual(list(self.notes.iterdir()), [])


if __name__ == '__main__':
    unittest.main()
