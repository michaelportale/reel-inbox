"""Status is a read-only projection of the publication and its capture snapshot."""
import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from datetime import timedelta

import process as p
from test_process import capture, entry, note_text, NOW


class DigestStatusTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.vault = self.root / 'vault'
        self.notes = self.vault / 'notes'
        self.notes.mkdir(parents=True)
        self.digest = self.vault / 'digest.md'
        self.inbox = self.vault / 'inbox.md'
        self.state = p.new_cache()

    def note(self, code, filename=None, **metadata):
        path = self.notes / (filename or f'instagram-{code}.md')
        text = note_text(f'instagram-{code}', capture(code)['original_url'], **metadata)
        path.write_text(text.replace('## Claim', f'# Title {code}\n\n## Claim', 1))
        return path

    def publish(self, items=(), now=NOW):
        self.state = p.reconcile_notes(self.notes, self.state)
        recommendations = [{'source_id': f'instagram-{code}', 'benefit': 'Useful', 'effort': 'Small',
                            'uncertainty': 'Check', 'next_action': 'Evaluate'} for code in items]
        bundle = {'digest': recommendations, 'digest_expected_sha256':
                  p.url_hash(self.digest.read_text()) if self.digest.exists() else None}
        result = p.publish_bundle(bundle, self.vault, self.state, now)
        return result, self.digest.read_text()

    def test_counts_links_and_eligibility_across_digest_weeks(self):
        self.inbox.write_text(p.HEADER + '\n')
        kept = self.note('Keep', 'Renamed keep.md', review='keep')
        before = kept.read_bytes()
        self.note('Later', review='later')
        self.note('Done', review='keep', acted_on='2026-10-15')
        self.note('Ref', review='keep', reference_only=True)
        self.note('Blocked', review='keep', status='blocked', blocked_reason='private')
        new = self.note('New', digest_weeks=['2026-W41'])
        self.note('Old', digest_weeks=['2026-W39', '2026-W40'])
        for _ in range(2):
            result, digest = self.publish(['New'])
            top, footer = digest.split('## Status')
            self.assertEqual(result['digest_items'], 1)
            self.assertEqual(top.count('[[notes/'), 1)
            self.assertIn('1 kept pending', footer)
            self.assertIn('[[notes/Renamed keep|Title Keep]]', footer)
            self.assertEqual(footer.count('[[notes/'), 1)
            self.assertIn('1 later', footer)
            self.assertIn('1 unreviewed after two digest weeks', footer)
            self.assertEqual(p.read_note(new)['metadata']['digest_weeks'], ['2026-W41', '2026-W42'])
        _, digest = self.publish(now=NOW + timedelta(weeks=1))
        self.assertIn('2 unreviewed after two digest weeks', digest)
        self.assertEqual(kept.read_bytes(), before)

    def test_more_than_five_keeps_show_only_count(self):
        for i in range(6):
            self.note(str(i), review='keep')
        _, digest = self.publish()
        self.assertIn('6 kept pending', digest)
        self.assertNotIn('[[notes/', digest)
        self.assertFalse((self.vault / 'open-loops.md').exists())

    def test_kept_link_opens_the_renamed_note_with_a_heading_delimiter(self):
        self.note('Keep', 'Plan #1.md', review='keep')
        _, digest = self.publish()
        self.assertIn('[Title Keep](notes/Plan%20%231.md)', digest)

    def test_share_distinguishes_no_known_types_and_zero_carousels(self):
        self.note('Legacy', status='blocked', blocked_reason='not-video')
        _, digest = self.publish()
        self.assertIn('1 blocked (1 not-video)', digest)
        self.assertIn('Carousel share unavailable', digest)
        self.note('Video', media_kind='video', media_kind_evidence={
            'origin': 'metadata', 'observed_at': NOW.isoformat()})
        _, digest = self.publish()
        self.assertIn('0 of 1 known media sources (0.0%)', digest)
        self.note('Mixed', media_kind='mixed', media_kind_evidence={
            'origin': 'user-confirmed', 'observed_at': NOW.isoformat()})
        _, digest = self.publish()
        self.assertIn('1 of 2 known media sources (50.0%)', digest)

    def test_missing_snapshot_in_direct_call_does_not_report_zero_waiting(self):
        _, digest = self.publish()
        self.assertIn('Waiting count unavailable', digest)
        self.assertNotIn('0 waiting', digest)

    def test_direct_call_rejects_malformed_inbox_before_note_writes(self):
        path = self.note('New')
        self.inbox.write_text('offloaded or corrupt')
        before = path.read_bytes()
        with self.assertRaises(p.InputError):
            self.publish(['New'])
        self.assertEqual(path.read_bytes(), before)
        self.assertFalse(self.digest.exists())

    def test_cli_reports_waiting_reasons_from_snapshot_and_rejects_stale_digest(self):
        work = self.root / 'work'
        model = self.root / 'model'
        work.mkdir()
        model.mkdir()
        (model / 'config.json').write_text('{}')
        (model / 'weights.npz').touch()
        (work / 'config.json').write_text(json.dumps({'vault': str(self.vault), 'model': str(model)}))
        login, fresh = capture('Login'), capture('Fresh')
        p.save_entry(self.state, entry(login, temporary_reason='login'))
        p.write_cache(work / 'url-cache.json', self.state)
        self.inbox.write_text(p.HEADER + '\n' + ''.join(
            c['saved_at'] + ' | ' + c['original_url'] + '\n' for c in (fresh, login, login)))
        bundle = work / 'bundle.json'
        bundle.write_text('{"notes":[],"digest":[],"digest_expected_sha256":null}')
        cmd = ['--publish', str(bundle), '--work-dir', str(work)]
        with contextlib.redirect_stdout(io.StringIO()) as stdout:
            self.assertEqual(p.main(cmd), 0)
        digest = self.digest.read_text()
        self.assertIn('2 waiting (1 login, 1 never-attempted)', digest)
        self.assertIn(p.LOGIN_MESSAGE, digest)
        stats = json.loads(stdout.getvalue())['summary']
        self.assertEqual((stats['waiting'], stats['later']), (2, 0))
        self.digest.write_text('Human change')
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(p.main(cmd), 2)
        self.assertEqual(self.digest.read_text(), 'Human change')


if __name__ == '__main__':
    unittest.main()
