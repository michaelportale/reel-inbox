"""Policy tests use simulated sources only; never contact a platform."""
import copy
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from datetime import datetime, timezone

import process as p

NOW = datetime(2026, 10, 15, 12, tzinfo=timezone.utc)


def capture(code, day=1, query=''):
    return {'original_url': f'https://www.instagram.com/reel/{code}/{query}',
            'saved_at': f'2026-10-{day:02}T09:00:00-04:00', 'context': ''}


def key(c):
    return hashlib.sha256(c['original_url'].encode()).hexdigest()


def cache():
    return {'version': 1, 'urls': {}, 'retry_after': None}


def entry(c, **fields):
    return {'source_id': 'instagram-' + c['original_url'].split('/')[4],
            'source_urls': [c['original_url']], 'saved_at': c['saved_at'],
            'attempted': False, 'outcome': None, 'processed': False,
            'ambiguous_failures': 0, 'last_counted_run_id': None,
            'retry_after': None, 'note_path': None, 'assets': {}, **fields}


class QueueTests(unittest.TestCase):
    def test_fresh_sources_beat_ten_old_retries_and_cap_before_fetch(self):
        old = [capture(f'old{i}') for i in range(10)]
        fresh = capture('fresh', 10)
        state = cache()
        state['urls'] = {key(c): entry(c, attempted=True) for c in old}
        chosen = p.select_batch(old + [fresh], state, NOW)
        self.assertEqual(len(chosen), 10)
        self.assertEqual(chosen[0]['original_url'], fresh['original_url'])
        calls = []
        p.run_batch(chosen, lambda c: calls.append(c) or {'kind': 'timeout'}, state, 'run1')
        self.assertEqual(len(calls), 10)

    def test_oldest_capture_wins_despite_input_order_and_timezone(self):
        a, b = capture('A', 2), capture('B', 1)
        self.assertEqual([c['original_url'] for c in p.select_batch([a, b], cache(), NOW)],
                         [b['original_url'], a['original_url']])

    def test_known_tracking_and_post_aliases_deduplicate_without_network(self):
        a, b = capture('ABC', 2, '?igsh=abc'), capture('ABC', 1)
        b['original_url'] = 'https://instagram.com/p/ABC/?utm_source=share'
        result = p.select_batch([a, b], cache(), NOW)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]['original_url'], b['original_url'])
        self.assertEqual(set(result[0]['source_urls']), {a['original_url'], b['original_url']})

    def test_unknown_identity_hashes_exact_url_and_retains_identity_query(self):
        url = 'https://example.org/watch?id=42&igsh=x'
        self.assertEqual(p.source_id(url), 'url-' + hashlib.sha256(url.encode()).hexdigest())
        self.assertEqual(p.clean_url(url), 'https://example.org/watch?id=42')

    def test_skip_ready_partial_blocked_and_retry_after(self):
        rows = [capture(x) for x in ['A', 'B', 'C', 'D', 'E']]
        state = cache()
        for c, outcome in zip(rows, ['ready', 'partial', 'blocked', None, None]):
            state['urls'][key(c)] = entry(c, outcome=outcome)
        state['urls'][key(rows[3])]['retry_after'] = '2026-10-16T12:00:00Z'
        self.assertEqual([c['source_id'] for c in p.select_batch(rows, state, NOW)], ['instagram-E'])
        state['retry_after'] = '2026-10-16T12:00:00Z'
        self.assertEqual(p.select_batch(rows, state, NOW), [])

    def test_cached_short_alias_deduplicates_with_full_url(self):
        a, b = capture('ABC'), capture('ignored')
        b['original_url'] = 'https://www.instagram.com/share/example'
        state = cache()
        state['urls'][key(b)] = entry(b, source_id='instagram-ABC', attempted=True)
        chosen = p.select_batch([a, b], state, NOW)
        self.assertEqual(len(chosen), 1)
        self.assertEqual(chosen[0]['source_id'], 'instagram-ABC')

    def test_snapshot_never_rewrites_and_reports_bad_rows(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / 'inbox.md'
            data = 'Capture log — do not edit by hand; use source notes for decisions.\n2026-10-15T09:00:00-04:00\thttps://www.instagram.com/reel/ABC/?igsh=x\tWhy I saved it\n'
            path.write_text(data)
            self.assertEqual(p.read_snapshot(path)[0]['context'], 'Why I saved it')
            self.assertEqual(path.read_text(), data)
            path.write_text(data + 'bad row\n')
            with self.assertRaisesRegex(p.InputError, 'line 3'):
                p.read_snapshot(path)
            path.write_text('')
            with self.assertRaises(p.InputError):
                p.read_snapshot(path)
            with self.assertRaises(p.InputError):
                p.read_snapshot(Path(td) / 'offloaded.md')


class RetryTests(unittest.TestCase):
    def ambiguous(self):
        return {'kind': 'ambiguous', 'network_usable': True, 'login_usable': True,
                'source_specific': True}

    def test_three_separate_runs_escalate_but_same_run_cannot_count_twice(self):
        e = entry(capture('A'))
        for run, expected in [('one', 1), ('one', 1), ('two', 2), ('three', 3)]:
            e = p.apply_result(e, self.ambiguous(), run)
            self.assertEqual(e['ambiguous_failures'], expected)
        self.assertEqual(e['outcome'], 'blocked')
        self.assertEqual(e['blocked_reason'], 'retrieval-failed')
        self.assertFalse(e['processed'])

    def test_temporary_and_unproven_ambiguous_never_block(self):
        for kind in ['network', 'timeout', 'rate-limit', 'login', 'sync', 'ambiguous']:
            e = entry(capture('A'))
            for run in range(4):
                e = p.apply_result(e, {'kind': kind}, str(run))
            self.assertEqual(e['ambiguous_failures'], 0, kind)
            self.assertIsNone(e['outcome'], kind)
            self.assertFalse(e['processed'])

    def test_deterministic_refusals_block_after_three_separate_runs(self):
        for kind in ['unsupported-url', 'unsupported-platform', 'unsafe-redirect', 'duration-limit']:
            e = entry(capture('A'))
            for run, expected in [('one', 1), ('one', 1), ('two', 2)]:
                e = p.apply_result(e, {'kind': kind}, run)
                self.assertEqual(e['ambiguous_failures'], expected, kind)
                self.assertIsNone(e['outcome'], kind)
            e = p.apply_result(e, {'kind': kind}, 'three')
            self.assertEqual(e['outcome'], 'blocked', kind)
            self.assertEqual(e['blocked_reason'], 'retrieval-failed', kind)
            self.assertIn(kind, e['evidence'])
            self.assertFalse(e['processed'])
            state = cache()
            state['urls'][key(capture('A'))] = e
            self.assertEqual(len(p.select_batch([capture('A')], state, NOW)), 0, kind)

    def test_success_clears_retry_count_and_reopen_resets_allowance(self):
        e = entry(capture('A'), ambiguous_failures=2, last_counted_run_id='old')
        result = p.apply_result(e, {'kind': 'ready', 'assets': {'transcript': 'A.json'}}, 'new')
        self.assertEqual(result['ambiguous_failures'], 0)
        self.assertIsNone(result['last_counted_run_id'])
        self.assertFalse(result['processed'])
        state = cache()
        state['urls'][key(capture('A'))] = entry(capture('A'), outcome='blocked', ambiguous_failures=3)
        p.reopen_sources(state, {'instagram-A'})
        self.assertEqual(state['urls'][key(capture('A'))]['ambiguous_failures'], 0)
        self.assertEqual(len(p.select_batch([capture('A')], state, NOW)), 1)

    def test_confirmed_terminal_requires_evidence(self):
        for reason in ['not-video', 'removed', 'private', 'unresolved-url']:
            for evidence, expected in [(None, None), ('metadata reference', 'blocked')]:
                result = p.apply_result(entry(capture('A')), {'kind': 'blocked',
                    'blocked_reason': reason, 'evidence': evidence}, 'r')
                self.assertEqual(result['outcome'], expected)

    def test_stop_errors_leave_unattempted_queued_and_preserve_retry_after(self):
        for kind in ['network', 'rate-limit', 'login']:
            state = cache()
            selected = p.select_batch([capture('A'), capture('B')], state, NOW)
            calls = []
            result = p.run_batch(selected, lambda c: calls.append(c) or {
                'kind': kind, 'retry_after': '2026-10-16T12:00:00Z'}, state, kind)
            self.assertEqual(len(calls), 1)
            self.assertFalse(state['urls'].get(key(capture('B')), {}).get('attempted', False))
            self.assertEqual(result['unattempted'], ['instagram-B'])
            if kind == 'login':
                self.assertIn('Re-login to the dedicated profile; affected links remain queued.', result['messages'])
            if kind == 'rate-limit':
                self.assertEqual(state['retry_after'], '2026-10-16T12:00:00Z')

    def test_newly_resolved_alias_does_not_retrieve_or_count_twice(self):
        a, b = capture('A'), capture('B')
        for c in (a, b):
            c['original_url'] = c['original_url'].replace('/reel/', '/share/')
        state = cache()
        calls = []
        result = p.run_batch(p.select_batch([a, b], state, NOW),
            lambda c: calls.append(c) or self.ambiguous(), state, 'run',
            resolve=lambda c: {'source_id': 'instagram-SAME'})
        self.assertEqual(len(calls), 1)
        self.assertEqual(state['urls'][key(a)]['ambiguous_failures'], 1)
        self.assertEqual(state['urls'][key(b)]['ambiguous_failures'], 1)
        self.assertEqual(len(result['attempts']), 1)

    def test_interruption_persists_started_and_completed_attempts(self):
        state, saved = cache(), []
        def fetch(c):
            if c['source_id'] == 'instagram-B':
                raise KeyboardInterrupt()
            return {'kind': 'ready', 'assets': {'transcript': 'evidence.json'}}
        with self.assertRaises(KeyboardInterrupt):
            p.run_batch(p.select_batch([capture('A'), capture('B')], state, NOW),
                fetch, state, 'run', persist=lambda s: saved.append(copy.deepcopy(s)))
        self.assertEqual(saved[-1]['urls'][key(capture('A'))]['outcome'], 'ready')
        self.assertTrue(saved[-1]['urls'][key(capture('B'))]['attempted'])
        self.assertFalse(saved[-1]['urls'][key(capture('A'))]['processed'])


if __name__ == '__main__':
    unittest.main()


def note_text(sid='instagram-A', url='https://www.instagram.com/reel/A/', **changes):
    meta = {'source_id': sid, 'source_url': url, 'source_urls': [url],
            'saved_at': '2026-10-01T09:00:00-04:00', 'processed_at': '2026-10-15T12:00:00Z',
            'status': 'ready', 'blocked_reason': None, 'review': 'new', 'acted_on': None,
            'reference_only': False, 'digest_weeks': []}
    meta.update(changes)
    # JSON scalar values are valid YAML and make fixtures independent of PyYAML.
    return '---\n' + ''.join(f'{k}: {json.dumps(v)}\n' for k, v in meta.items()) + \
        '---\n\n## Claim\nCreator says X.\n\n## Next action\nTry my small experiment.\n\n## Human notes\nKeep my edit.\n'


class NoteTests(unittest.TestCase):
    def test_cache_loss_recovers_outcomes_and_aliases_without_new_notes(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / 'my-human-filename.md'
            a = capture('A')
            alias = a['original_url'] + '?igsh=tracking'
            path.write_text(note_text(review='keep', source_urls=[a['original_url'], alias]))
            state = p.reconcile_notes(Path(td), cache())
            self.assertTrue(state['urls'][key(a)]['processed'])
            self.assertEqual(state['urls'][key(a)]['note_path'], str(path.resolve()))
            self.assertEqual(state['urls'][hashlib.sha256(alias.encode()).hexdigest()]['outcome'], 'ready')
            self.assertEqual(p.select_batch([a], state, NOW), [])
            self.assertEqual(len(list(Path(td).glob('*.md'))), 1)
            self.assertIn('Keep my edit.', path.read_text())

    def test_refresh_survives_reconciliation_with_old_note(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / 'a.md'
            path.write_text(note_text())
            state = p.reconcile_notes(Path(td), cache())
            p.reopen_sources(state, {'instagram-A'})
            state = p.reconcile_notes(Path(td), state)
            self.assertEqual(len(p.select_batch([capture('A')], state, NOW)), 1)
            self.assertEqual(state['urls'][key(capture('A'))]['note_path'], str(path.resolve()))

    def test_duplicate_identity_or_yaml_fields_is_a_conflict(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / 'a.md'
            path.write_text(note_text())
            (Path(td) / 'b.md').write_text(note_text())
            with self.assertRaises(p.ConflictError):
                p.reconcile_notes(Path(td), cache())
            path.write_text(note_text().replace('review: "new"', 'review: "new"\nreview: "skip"'))
            with self.assertRaises(p.InputError):
                p.read_note(path)

    def test_safe_update_rejects_intervening_edit_and_human_field_loss(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / 'a.md'
            before = note_text(review='keep', digest_weeks=['2026-W40'])
            path.write_text(before)
            proposed = before.replace('Creator says X.', 'Creator says Y.')
            edited = before.replace('Keep my edit.', 'New human edit.')
            path.write_text(edited)
            with self.assertRaises(p.ConflictError):
                p.safe_write_note(path, proposed, before)
            self.assertEqual(path.read_text(), edited)
            with self.assertRaises(p.ConflictError):
                p.safe_write_note(path, edited.replace('review: "keep"', 'review: "new"'), edited)
            with self.assertRaises(p.ConflictError):
                p.safe_write_note(path, edited.replace('New human edit.', 'Erased.'), edited)
            p.safe_write_note(path, edited.replace('Creator says X.', 'Verified claim.'), edited)
            self.assertIn('New human edit.', path.read_text())
            self.assertIn('Verified claim.', path.read_text())

    def test_pending_notes_are_reoffered_without_fetch_until_note_exists(self):
        state = cache()
        c = capture('A')
        state['urls'][key(c)] = entry(c, outcome='blocked', blocked_reason='not-video')
        self.assertEqual(len(p.pending_notes(state)), 1)
        self.assertEqual(p.select_batch([c], state, NOW), [])
        self.assertEqual(len(p.pending_notes(state)), 1)

    def test_unknown_fields_preserved_and_invalid_human_values_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / 'a.md'
            before = note_text(custom='my custom value')
            path.write_text(before)
            with self.assertRaises(p.ConflictError):
                p.safe_write_note(path, before.replace('custom: "my custom value"\n', ''), before)
            path.write_text(note_text(reference_only='false'))
            with self.assertRaises(p.InputError):
                p.read_note(path)


class DigestTests(unittest.TestCase):
    def test_two_iso_weeks_and_same_week_regeneration(self):
        note = {'status': 'ready', 'review': 'new', 'digest_weeks': []}
        for week in ['2026-W40', '2026-W40', '2026-W41']:
            self.assertTrue(p.digest_eligible(note, week))
            note = p.record_digest_week(note, week)
        self.assertEqual(note['digest_weeks'], ['2026-W40', '2026-W41'])
        self.assertFalse(p.digest_eligible(note, '2026-W42'))
        self.assertEqual(p.iso_week(datetime(2027, 1, 1, tzinfo=timezone.utc)), '2026-W53')
        for review in ['keep', 'skip', 'later']:
            self.assertFalse(p.digest_eligible({**note, 'review': review}, '2026-W41'))
        self.assertFalse(p.digest_eligible({**note, 'status': 'blocked'}, '2026-W41'))

    def test_kept_pending_uses_all_required_conditions(self):
        note = {'status': 'ready', 'review': 'keep', 'acted_on': None, 'reference_only': False}
        self.assertTrue(p.kept_pending(note))
        for changes in [{'status': 'blocked'}, {'review': 'new'}, {'acted_on': '2026-10-15'}, {'reference_only': True}]:
            self.assertFalse(p.kept_pending({**note, **changes}))

    def test_summary_counts_unique_sources_and_distinguishes_waiting_blocked_carousel(self):
        rows = [capture(code) for code in ['A', 'B', 'C', 'D']]
        state = cache()
        for c, fields in zip(rows, [{'outcome': 'ready'}, {'outcome': 'blocked', 'blocked_reason': 'not-video'},
                                   {'outcome': 'blocked', 'blocked_reason': 'removed'}, {'temporary_reason': 'timeout'}]):
            state['urls'][key(c)] = entry(c, **fields)
        state['urls']['alias'] = copy.deepcopy(state['urls'][key(rows[1])])
        summary = p.summarize(rows, state)
        self.assertEqual(summary['waiting'], 1)
        self.assertEqual(summary['blocked'], 2)
        self.assertEqual(summary['not_video'], 1)
        self.assertEqual(summary['classified'], 3)
        self.assertAlmostEqual(summary['carousel_share'], 1 / 3)
        self.assertEqual(summary['waiting_reasons'], {'timeout': 1})


class StorageTests(unittest.TestCase):
    def test_cache_roundtrip_and_corruption_are_not_empty_queue(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / 'url-cache.json'
            state = cache()
            state['urls'][key(capture('A'))] = entry(capture('A'), ambiguous_failures=2)
            p.write_cache(path, state)
            self.assertEqual(p.read_cache(path), state)
            path.write_text('{bad')
            with self.assertRaises(p.InputError):
                p.read_cache(path)

    def test_lock_blocks_overlap_but_releases_without_deleting_file(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / 'process.lock'
            with p.run_lock(path):
                with self.assertRaises(p.ConflictError):
                    with p.run_lock(path):
                        pass
            self.assertTrue(path.exists())
            with p.run_lock(path):
                pass


class HandoffTests(unittest.TestCase):
    def test_old_note_does_not_consume_refreshed_preparation(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / 'a.md'
            path.write_text(note_text())
            state = p.reconcile_notes(Path(td), cache())
            p.reopen_sources(state, {'instagram-A'})
            p.run_batch(p.select_batch([capture('A')], state, NOW), lambda c: {
                'kind': 'blocked', 'blocked_reason': 'not-video', 'evidence': 'confirmed metadata'}, state, 'new')
            state = p.reconcile_notes(Path(td), state)
            self.assertEqual(len(p.pending_notes(state)), 1)
            self.assertEqual(p.pending_notes(state)[0]['blocked_reason'], 'not-video')
            path.write_text(note_text(status='blocked', blocked_reason='not-video', preparation_run_id='new'))
            state = p.reconcile_notes(Path(td), state)
            self.assertEqual(p.pending_notes(state), [])

    def test_preview_cli_reports_queue_without_attempts_or_inbox_writes(self):
        import subprocess
        import sys
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            inbox, notes, work = root / 'inbox.md', root / 'notes', root / 'work'
            notes.mkdir()
            original = p.HEADER + '\n2026-10-01T09:00:00-04:00\thttps://www.instagram.com/reel/A/\n'
            inbox.write_text(original)
            result = subprocess.run([sys.executable, 'process.py', '--preview', '--inbox', str(inbox),
                '--notes', str(notes), '--work-dir', str(work)], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            data = json.loads(result.stdout)
            self.assertEqual(data['summary']['waiting'], 1)
            self.assertEqual(len(data['selected']), 1)
            self.assertEqual(data['mode'], 'preview-no-retrieval')
            self.assertEqual(inbox.read_text(), original)
            self.assertEqual(p.read_cache(work / 'url-cache.json')['urls'], {})
            self.assertTrue(Path(data['manifest_path']).exists())

    def test_cli_without_preview_refuses_unconfigured_live_processing(self):
        import subprocess
        import sys
        with tempfile.TemporaryDirectory() as td:
            result = subprocess.run([sys.executable, 'process.py', '--work-dir', td], capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('not enabled', result.stderr)


class ReviewRegressionTests(unittest.TestCase):
    def test_human_only_edit_does_not_complete_pending_preparation(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / 'a.md'
            before = note_text()
            path.write_text(before)
            state = p.reconcile_notes(Path(td), cache())
            p.reopen_sources(state, {'instagram-A'})
            p.run_batch(p.select_batch([capture('A')], state, NOW), lambda c: {
                'kind': 'blocked', 'blocked_reason': 'not-video', 'evidence': 'metadata'}, state, 'new-run')
            path.write_text(before.replace('Keep my edit.', 'My newer human edit.'))
            state = p.reconcile_notes(Path(td), state)
            self.assertEqual(len(p.pending_notes(state)), 1)
            self.assertEqual(p.pending_notes(state)[0]['blocked_reason'], 'not-video')
            self.assertIn('My newer human edit.', path.read_text())
            path.write_text(note_text(status='blocked', blocked_reason='not-video', preparation_run_id='new-run'))
            self.assertEqual(p.pending_notes(p.reconcile_notes(Path(td), state)), [])

    def test_alias_resolution_honors_known_source_retry_after(self):
        a, alias = capture('A'), capture('alias')
        alias['original_url'] = 'https://www.instagram.com/share/alias'
        state = cache()
        state['urls'][key(a)] = entry(a, attempted=True, retry_after='2026-10-16T12:00:00Z')
        fetched = []
        p.run_batch(p.select_batch([a, alias], state, NOW),
            lambda c: fetched.append(c) or {'kind': 'timeout'}, state, 'run',
            resolve=lambda c: {'source_id': 'instagram-A'}, now=NOW)
        self.assertEqual(fetched, [])
        self.assertEqual(state['urls'][key(alias)]['retry_after'], '2026-10-16T12:00:00Z')

    def test_duplicate_protected_headings_cannot_hide_a_human_edit(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / 'a.md'
            before = note_text() + '\n## Human notes\nSecond human note.\n'
            path.write_text(before)
            with self.assertRaises(p.ConflictError):
                p.safe_write_note(path, before.replace('Keep my edit.', 'Erased first section.'), before)
            self.assertEqual(path.read_text(), before)


class CaptureSetupTests(unittest.TestCase):
    def test_repeated_setup_header_preserves_log_and_reads_captures(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / 'inbox.md'
            original = (p.HEADER + '\n' + p.HEADER + '\n'
                        '2026-10-15T09:00:00-04:00\thttps://www.instagram.com/reel/A/\n')
            path.write_text(original)
            self.assertEqual(len(p.read_snapshot(path)), 1)
            self.assertEqual(path.read_text(), original)

    def test_visible_phone_separator_preserves_original_url_and_context(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / 'inbox.md'
            url = 'https://www.instagram.com/reel/A/?igsh=original'
            original = (p.HEADER + '\n2026-10-15T17:05:44-04:00 | ' + url +
                        ' | Check claim | compare evidence\n')
            path.write_text(original)
            rows = p.read_snapshot(path)
            self.assertEqual(rows, [{'saved_at': '2026-10-15T17:05:44-04:00',
                                    'original_url': url,
                                    'context': 'Check claim | compare evidence'}])
            self.assertEqual(path.read_text(), original)
            path.write_text(p.HEADER + '\n2026-10-15T17:05:44-04:00' + url + '\n')
            with self.assertRaises(p.InputError):
                p.read_snapshot(path)
