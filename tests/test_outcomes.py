"""Failure rules, driven through the real queue; sources are synthetic and nothing is requested."""
import ast
import contextlib
import copy
from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import process as p
from tests import test_slides

NOW = datetime(2026, 12, 27, 12, tzinfo=timezone.utc)
READY = {'kind': 'ready', 'assets': {'transcript': 'synthetic.json'}}
DOWNLOADED = p.Downloaded(READY)


def capture(code, day=1, url=None):
    return {'original_url': url or f'https://www.instagram.com/reel/{code}/',
            'saved_at': f'2026-12-{day:02}T09:00:00-05:00', 'context': ''}


def tiktok(number, day=1):
    return capture(None, day, f'https://www.tiktok.com/@example/video/{number}')


class Queue(unittest.TestCase):
    def setUp(self):
        self.cache, self.answers, self.now, self.runs, self.saved = p.new_cache(), {}, NOW, 0, []

    def seed(self, *captures, **fields):
        for item in captures:
            entry = p.initial_entry({**item, 'source_id': p.source_id(item['original_url'])})
            p.save_entry(self.cache, {**entry, 'attempted': True, **fields})

    def run_once(self, *captures, run_id=None):
        self.runs += 1
        self.now += timedelta(days=1)
        selected = p.select_batch(list(captures), self.cache, self.now)
        return p.run_batch(selected, lambda c: copy.copy(self.answers[c['source_id']]), self.cache,
                           run_id or f'run-{self.runs}', now=self.now,
                           persist=lambda state: self.saved.append(json.loads(json.dumps(state))))

    def entry(self, sid):
        return p.entries_by_source(self.cache)[sid]


class LoginTests(Queue):
    def test_one_login_wall_does_not_block_other_retries(self):
        rows = [capture(code, day) for day, code in enumerate('ABCD', 1)]
        self.seed(*rows)
        self.answers = {'instagram-A': {'kind': 'login'}, **{f'instagram-{c}': READY for c in 'BCD'}}
        manifest = self.run_once(*rows)
        self.assertEqual([entry['outcome'] for entry in manifest['attempts']], [None, 'ready', 'ready', 'ready'])
        self.assertEqual((manifest['unattempted'], manifest['messages']), ([], []))

    def test_second_login_wall_stops_the_run(self):
        rows = [capture(code, day) for day, code in enumerate('ABC', 1)]
        self.answers = {'instagram-A': {'kind': 'login'}, 'instagram-B': {'kind': 'login'}}
        manifest = self.run_once(*rows)
        self.assertEqual(manifest['unattempted'], ['instagram-C'])
        self.assertEqual(manifest['messages'], [
            'The run stopped because two posts led to a login page, which this tool does not use. If the posts are '
            'public, the site may be limiting visitors for now, so run again later.'])
        self.assertFalse(self.entry_exists('instagram-C'))

    def entry_exists(self, sid):
        return sid in p.entries_by_source(self.cache)

    def test_login_closes_after_three_proven_runs(self):
        wall = capture('A')
        self.answers = {'instagram-A': {'kind': 'login'}}
        for n in range(3):
            self.answers[f'instagram-G{n}'] = DOWNLOADED
            self.run_once(wall, capture(f'G{n}', 2))
        self.assertEqual(self.entry('instagram-A')['outcome'], 'blocked')


class TurnTests(Queue):
    def test_ten_dead_saves_do_not_starve_an_eleventh(self):
        rows = [capture(f'D{n}', n + 1) for n in range(10)] + [capture('Late', 20)]
        self.seed(*rows)
        self.answers = {p.source_id(row['original_url']): {'kind': 'timeout'} for row in rows}
        tried = [entry['source_id'] for _ in range(2) for entry in self.run_once(*rows)['attempts']]
        self.assertIn('instagram-Late', tried)

    def test_only_results_about_the_save_take_a_turn(self):
        for kind, takes in (('timeout', True), ('ambiguous', True), ('login', True), ('local-ocr-setup-error', True),
                            ('something-new', True), ('rate-limit', False), ('network', False),
                            ('carousel-fetch-skipped', False)):
            with self.subTest(kind):
                self.cache = p.new_cache()
                self.answers = {'instagram-A': {'kind': kind}}
                self.run_once(capture('A'))
                self.assertEqual('last_attempt_at' in self.entry('instagram-A'), takes)


class ProofTests(Queue):
    def test_ambiguous_closes_after_three_proven_runs_only(self):
        dead = capture('A')
        self.answers = {'instagram-A': {'kind': 'ambiguous'}}
        for _ in range(5):
            self.run_once(dead)
        self.assertEqual((self.entry('instagram-A')['outcome'], self.entry('instagram-A')['ambiguous_failures']),
                         (None, 0))
        for n in range(3):
            self.assertIsNone(self.entry('instagram-A')['outcome'])
            self.answers[f'instagram-G{n}'] = DOWNLOADED
            # The failed save is older, so it is tried before the save that proves the run.
            manifest = self.run_once(dead, capture(f'G{n}', 2))
        entry = self.entry('instagram-A')
        self.assertEqual((entry['outcome'], entry['blocked_reason'], entry['preparation_run_id'], entry['processed']),
                         ('blocked', 'retrieval-failed', 'run-8', False))
        self.assertEqual(entry['evidence'],
                         'Retrieval failed in three separate runs (last failure: ambiguous). In the last run another '
                         'post from the same platform downloaded. This is not a verdict on the content.')
        self.assertNotIn('last_attempt_at', entry)
        attempt, = (row for row in manifest['attempts'] if row['source_id'] == 'instagram-A')
        self.assertEqual(attempt, entry)
        self.assertEqual(p.entries_by_source(self.saved[-1])['instagram-A'], entry)
        self.assertIn('instagram-A', [row['source_id'] for row in p.pending_notes(self.cache)])
        self.assertEqual(p.select_batch([dead], self.cache, self.now), [])

    def test_refusals_then_a_proven_login_close_with_a_true_sentence(self):
        save = capture('A')
        for kind in ('post-unavailable', 'post-unavailable'):
            self.answers = {'instagram-A': {'kind': kind}}
            self.run_once(save)
        self.answers = {'instagram-A': {'kind': 'login'}, 'instagram-G': DOWNLOADED}
        self.run_once(save, capture('G', 2))
        entry = self.entry('instagram-A')
        self.assertEqual((entry['outcome'], entry['evidence']), (
            'blocked', 'Retrieval failed in three separate runs (last failure: login). In the last run another '
                       'post from the same platform downloaded. This is not a verdict on the content.'))

    def test_proof_after_an_early_stop_still_counts(self):
        self.answers = {'instagram-A': {'kind': 'ambiguous'}, 'instagram-G': DOWNLOADED,
                        'instagram-N': {'kind': 'network'}}
        self.run_once(capture('A'), capture('G', 2), capture('N', 3))
        self.assertEqual(self.entry('instagram-A')['ambiguous_failures'], 1)

    def test_one_run_counts_once_and_the_mark_is_never_cached(self):
        dead = capture('A')
        self.answers = {'instagram-A': {'kind': 'ambiguous'}, 'instagram-G': DOWNLOADED,
                        'instagram-H': DOWNLOADED}
        self.run_once(dead, capture('G', 2), run_id='same')
        manifest = self.run_once(dead, capture('H', 2), run_id='same')
        self.assertEqual(self.entry('instagram-A')['ambiguous_failures'], 1)
        self.assertEqual([row['source_id'] for row in manifest['attempts'] if row.get('downloaded')], ['instagram-H'])
        self.assertNotIn('downloaded', json.dumps(self.saved))

    def test_proof_must_come_from_the_same_platform(self):
        unknown = capture(None, url='http://example.org/watch')
        self.answers = {'instagram-A': {'kind': 'ambiguous'}, 'tiktok-1': DOWNLOADED,
                        p.source_id(unknown['original_url']): {'kind': 'ambiguous'}}
        self.run_once(capture('A'), tiktok(1, 2), unknown)
        self.assertEqual(self.entry('instagram-A')['ambiguous_failures'], 0)
        self.answers['instagram-G'] = DOWNLOADED
        self.run_once(capture('A'), unknown, capture('G', 2))
        self.assertEqual(self.entry('instagram-A')['ambiguous_failures'], 1)
        self.assertEqual(self.entry(p.source_id(unknown['original_url']))['ambiguous_failures'], 0)

    def test_a_save_does_not_prove_itself(self):
        self.answers = {'instagram-A': p.Downloaded(kind='ambiguous')}
        self.run_once(capture('A'))
        self.assertEqual(self.entry('instagram-A')['ambiguous_failures'], 0)


class MarkTests(unittest.TestCase):
    """Real adapters; only the subprocesses they start are replaced."""
    setUp = test_slides.SlideRoutingTests.setUp
    new_adapter = test_slides.SlideRoutingTests.new_adapter
    command = test_slides.SlideRoutingTests.command
    capture = test_slides.SlideRoutingTests.capture
    screenshot = test_slides.SlideRoutingTests.screenshot
    run_batch = test_slides.SlideRoutingTests.run_batch

    def mark(self, link, cache=None, **fields):
        cache = p.new_cache() if cache is None else cache
        attempt, = self.run_batch([self.capture(link)], cache)['attempts']
        self.assertNotIn('downloaded', json.dumps(cache))
        return attempt.get('downloaded', False), attempt['outcome'] or attempt['temporary_reason']

    def test_resumed_files_and_screenshots_are_not_proof(self):
        self.videos['V'], self.slides['S'] = 'ready', 'ready'
        self.assertEqual(self.mark('reel/V/'), (True, 'ready'))
        self.assertEqual(self.mark('p/S/'), (True, 'ready'))
        # A new cache finds the same receipts, so nothing comes over the network.
        self.assertEqual(self.mark('reel/V/'), (False, 'ready'))
        self.assertEqual(self.mark('p/S/'), (False, 'ready'))
        self.screenshot('Shot')
        self.assertEqual(self.mark('p/Shot/'), (False, 'partial'))

    def test_a_download_counts_even_if_later_work_fails(self):
        self.videos['V'] = 'ready'

        def broken(cmd, **kwargs):
            if '--transcribe' in cmd:
                raise subprocess.TimeoutExpired('transcribe', 300)
            return self.command(cmd, **kwargs)

        with patch('process.bounded_run', side_effect=broken):
            self.assertEqual(self.mark('reel/V/'), (True, 'timeout'))
        # The finished download is reused, and the cached metadata alone proves nothing.
        self.assertEqual(self.mark('reel/V/'), (False, 'ready'))
        self.slides['S'] = 'ready'
        with patch('process.read_frames', side_effect=p.UnreadableImages('no image could be read')):
            self.assertEqual(self.mark('p/S/'), (True, 'slide-images-unreadable'))

    def test_failed_download_is_not_proof(self):
        self.videos['V'] = 'ERROR: something else'
        self.assertEqual(self.mark('reel/V/'), (False, 'ambiguous'))


class RuleTests(Queue):
    def test_every_returned_failure_kind_has_a_rule_with_advice(self):
        tree = ast.parse(Path(p.__file__).read_text(encoding='utf-8'))

        def texts(node):
            return {n.value for n in ast.walk(node) if isinstance(n, ast.Constant) and isinstance(n.value, str)}

        kinds = set(p.SLIDE_FAILURES)
        for node in ast.walk(tree):
            if isinstance(node, ast.Dict):
                for key, value in zip(node.keys, node.values):
                    if isinstance(key, ast.Constant) and key.value == 'kind':
                        if isinstance(value, ast.Constant):
                            kinds.add(value.value)
                        elif isinstance(value, ast.IfExp):
                            kinds |= texts(value.body) | texts(value.orelse)
            elif isinstance(node, ast.Call):
                name = getattr(node.func, 'id', getattr(node.func, 'attr', None))
                if name == 'BudgetExceeded' and isinstance(node.args[0], ast.Constant):
                    kinds.add(node.args[0].value)
                elif name == '_local_failure':
                    kinds |= texts(node.args[1])
        # Outcomes, verdicts and what a post or slide is; none of these is a failure.
        kinds -= {'ready', 'partial', 'blocked', 'video', 'image', 'unsupported'}
        self.assertEqual(kinds - p.RULES.keys(), set())
        self.assertGreater(len(kinds), 25)
        for kind, rule in p.RULES.items():
            with self.subTest(kind):
                self.assertTrue(rule.advice.strip())
                self.assertNotIn('\u2014', rule.advice)
                self.assertIn(rule.stops, {'never', 'now', 'second'})
                self.assertIn(rule.closes, {'never', 'three-runs', 'three-proven-runs'})

    def test_unknown_kind_neither_stops_nor_closes(self):
        rows = [capture('A'), capture('B', 2)]
        self.answers = {'instagram-A': {'kind': 'something-new'}, 'instagram-B': DOWNLOADED}
        for _ in range(4):
            self.run_once(*rows)
        self.assertIsNone(self.entry('instagram-A')['outcome'])
        self.assertEqual(p.waiting_saves(self.cache, self.now)[0]['advice'], p.rule_for('other').advice)

    def test_waiting_lists_tried_unfinished_saves_longest_wait_first(self):
        self.seed(capture('New', 20), temporary_reason='an-old-reason')
        self.seed(capture('Old', 2), temporary_reason='timeout')
        self.seed(capture('Done', 1), outcome='ready')
        self.seed(capture('Untried', 1), attempted=False)
        rows = p.waiting_saves(self.cache, NOW)
        self.assertEqual([row['saved_at'] for row in rows],
                         [capture('Old', 2)['saved_at'], capture('New', 20)['saved_at']])
        self.assertEqual([(row['source_id'], row['reason'], row['days_waiting']) for row in rows],
                         [('instagram-Old', 'timeout', 24), ('instagram-New', 'an-old-reason', 6)])
        self.assertEqual(rows[0]['advice'], p.RULES['timeout'].advice)
        self.assertEqual(rows[1]['advice'], p.rule_for('other').advice)


class DropTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        base = Path(scratch.name).resolve()
        self.vault, self.work, self.resolved = base / 'vault', base / 'work', {}
        self.vault.mkdir()
        self.work.mkdir()
        (self.vault / 'inbox.md').write_text(p.HEADER + ''.join(
            f'\n2026-12-{day:02}T09:00:00-05:00\thttps://www.instagram.com/reel/{code}/'
            for day, code in ((10, 'A'), (11, 'Done'))) + '\n')
        state = p.new_cache()
        for day, code, fields in ((10, 'A', {'temporary_reason': 'timeout', 'last_attempt_at': NOW.isoformat(),
                                             'screenshots_wanted': True}),
                                  (11, 'Done', {'outcome': 'blocked', 'blocked_reason': 'removed',
                                                'processed': False, 'preparation_run_id': 'old'})):
            entry = p.initial_entry({**capture(code, day), 'source_id': f'instagram-{code}'})
            p.save_entry(state, {**entry, 'attempted': True, **fields})
        self.cache = self.work / 'url-cache.json'
        p.write_cache(self.cache, state)
        self.configure()

    def configure(self, model=None):
        config = {'vault': str(self.vault), **({'model': str(model)} if model else {})}
        (self.work / 'config.json').write_text(json.dumps(config))

    def main(self, *arguments):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = p.main([*arguments, '--work-dir', str(self.work)])
            except SystemExit as exc:
                code = exc.code
        return code, out.getvalue(), err.getvalue()

    def entry(self, sid='instagram-A'):
        return p.entries_by_source(p.read_cache(self.cache))[sid]

    def test_drop_closes_a_waiting_save_and_reopen_restores_it(self):
        with patch('process.bounded_run') as worker, patch('process.MediaAdapter') as adapter:
            code, out, err = self.main('--drop', 'instagram-A', '--drop', 'instagram-A')
        self.assertEqual((code, err), (0, ''))
        self.assertEqual(json.loads(out), {'mode': 'dropped', 'closed': ['instagram-A']})
        worker.assert_not_called()
        adapter.assert_not_called()
        self.assertEqual(list(self.work.glob('manifest-*')), [])
        entry = self.entry()
        self.assertEqual((entry['outcome'], entry['blocked_reason'], entry['evidence'], entry['processed']),
                         ('blocked', 'retrieval-failed', 'Closed by the owner.', False))
        self.assertTrue(entry['preparation_run_id'])
        self.assertNotIn('last_attempt_at', entry)
        self.assertNotIn('screenshots_wanted', entry)

        model = self.work / 'model'
        model.mkdir()
        (model / 'config.json').touch()
        (model / 'weights.npz').touch()
        self.configure(model)
        code, out, err = self.main()
        self.assertEqual((code, err), (0, ''))
        manifest = json.loads(out)
        self.assertEqual(sorted(row['source_id'] for row in manifest['pending_notes']),
                         ['instagram-A', 'instagram-Done'])
        self.assertEqual((manifest['selected'], manifest['waiting']), ([], []))

        state = p.read_cache(self.cache)
        p.reopen_sources(state, {'instagram-A'})
        self.assertIsNone(p.entries_by_source(state)['instagram-A']['outcome'])
        self.assertEqual([c['source_id'] for c in p.select_batch(
            p.read_snapshot(self.vault / 'inbox.md'), state, NOW)], ['instagram-A'])

    def with_model(self):
        model = self.work / 'model'
        model.mkdir(exist_ok=True)
        (model / 'config.json').touch()
        (model / 'weights.npz').touch()
        self.configure(model)

    def run_once(self, answers, *arguments):
        """Run the real command with these answers in place of retrieval."""
        with patch('process.MediaAdapter') as adapter:
            adapter.return_value.resolve.side_effect = lambda c: {
                'source_id': self.resolved.get(c['source_id'], c['source_id'])}
            adapter.return_value.prepare.side_effect = lambda c: copy.copy(answers[c['source_id']])
            code, out, err = self.main(*arguments)
        self.assertEqual((code, err), (0, ''))
        return json.loads(out)

    def test_waiting_rows_say_when_the_save_was_made(self):
        self.with_model()
        manifest = self.run_once({'instagram-A': {'kind': 'timeout'}})
        row, = manifest['waiting']
        self.assertEqual({key: value for key, value in row.items() if key != 'days_waiting'}, {
            'source_id': 'instagram-A', 'saved_at': '2026-12-10T09:00:00-05:00', 'reason': 'timeout',
            'advice': p.RULES['timeout'].advice})
        self.assertEqual(json.loads(Path(manifest['manifest_path']).read_text())['waiting'], manifest['waiting'])

    def published(self, sid='instagram-Done'):
        """Publish a source as a ready note the owner adopted; returns its path and bytes."""
        self.with_model()
        state = p.read_cache(self.cache)
        p.save_entry(state, {**self.entry(sid), 'outcome': 'ready', 'blocked_reason': None})
        p.write_cache(self.cache, state)
        bundle = self.work / 'bundle.json'
        bundle.write_text(json.dumps({'notes': [{
            'source_id': sid, 'preparation_run_id': 'old', 'expected_sha256': None, 'title': 'Synthetic',
            'claim': 'Claim', 'verdict': 'Verdict', 'artifacts': 'None', 'next_action': 'Try it.',
            'decision': {'choice': 'adopt', 'said': 'I use it'}}]}))
        self.run_once({}, '--publish', str(bundle))
        note = self.vault / 'notes' / f'{sid}.md'
        return note, note.read_bytes()

    def assert_note_stands(self, manifest, note, before):
        self.assertEqual(note.read_bytes(), before)
        for rows in ('pending_notes', 'waiting', 'waiting_slides'):
            self.assertNotIn('instagram-Done', [row['source_id'] for row in manifest[rows]], rows)
        entry = self.entry('instagram-Done')
        self.assertEqual((entry['outcome'], entry['blocked_reason'], entry['processed'], entry['refresh_requested']),
                         ('ready', None, True, False))

    def test_dropping_a_reopened_save_keeps_its_note(self):
        note, before = self.published()
        answers = {f'instagram-{code}': {'kind': 'timeout'} for code in ('A', 'Done')}
        manifest = self.run_once(answers, '--reopen', 'instagram-Done')
        self.assertIn('instagram-Done', [row['source_id'] for row in manifest['waiting']])
        self.assertEqual(self.run_once({}, '--drop', 'instagram-Done', '--drop', 'instagram-A'),
                         {'mode': 'dropped', 'closed': ['instagram-A'], 'kept_notes': ['instagram-Done']})
        manifest = self.run_once({})
        self.assertEqual([row['source_id'] for row in manifest['pending_notes']], ['instagram-A'])
        self.assert_note_stands(manifest, note, before)

    def test_a_reopened_save_that_keeps_failing_keeps_its_note(self):
        for kind in ('login', 'post-unavailable'):
            with self.subTest(kind):
                self.setUp()
                note, before = self.published()
                inbox = self.vault / 'inbox.md'
                for number in range(3):
                    fresh = f'{kind}{number}'
                    inbox.write_text(inbox.read_text() + f'2026-12-12T09:00:00-05:00\t'
                                     f'https://www.instagram.com/reel/{fresh}/\n')
                    manifest = self.run_once(
                        {'instagram-A': {'kind': 'timeout'}, 'instagram-Done': {'kind': kind},
                         f'instagram-{fresh}': p.Downloaded(kind='ready', assets={'caption': 'Synthetic'})},
                        *(['--reopen', 'instagram-Done'] if number == 0 else []))
                    waiting = [row['source_id'] for row in manifest['waiting']]
                    self.assertEqual('instagram-Done' in waiting, number < 2)
                self.assert_note_stands(manifest, note, before)

    def published_share(self, url='https://www.instagram.com/share/reel/Synthetic1/', resolved='instagram-Real'):
        """Publish a share link whose post was unknown; from now on it resolves to that post."""
        sid = p.source_id(url)
        self.assertTrue(sid.startswith('url-'))
        self.save(url)
        state = p.read_cache(self.cache)
        entry = p.initial_entry({**capture(None, 12, url), 'source_id': sid})
        p.save_entry(state, {**entry, 'attempted': True, 'preparation_run_id': 'old'})
        p.write_cache(self.cache, state)
        note, before = self.published(sid)
        self.resolved[sid] = resolved
        return sid, note, before

    def save(self, url):
        with (self.vault / 'inbox.md').open('a') as inbox:
            inbox.write(f'2026-12-12T09:00:00-05:00\t{url}\n')

    def refresh(self, sid, manifest, note):
        """Publish the refreshed evidence for a note, as triage would."""
        pending, = [row for row in manifest['pending_notes'] if row['source_id'] == sid]
        self.assertEqual(pending['note_path'], str(note))
        bundle = self.work / 'refresh.json'
        bundle.write_text(json.dumps({'notes': [{
            'source_id': sid, 'preparation_run_id': pending['preparation_run_id'],
            'expected_sha256': p.url_hash(note.read_text()), 'title': 'Refreshed', 'claim': 'New claim',
            'verdict': 'New verdict', 'artifacts': 'None', 'next_action': 'Agent text.'}]}))
        self.run_once({}, '--publish', str(bundle))

    def notes(self):
        return sorted(path.name for path in (self.vault / 'notes').iterdir())

    def test_a_reopened_share_link_that_finds_its_post_keeps_its_note(self):
        for url, real, link in (
                ('https://www.instagram.com/share/reel/Synthetic1/', 'instagram-Real',
                 'https://www.instagram.com/reel/Real/'),
                ('https://vm.tiktok.com/Synthetic1/', 'tiktok-123', 'https://www.tiktok.com/@example/video/123')):
            with self.subTest(real):
                self.setUp()
                sid, note, before = self.published_share(url, real)
                note.write_text(before.decode().replace('## Human notes\n', '## Human notes\n\nMine.\n')
                                .replace('# Synthetic\n', '# Synthetic ACME\n'))
                old = p.read_note(note)
                answers = {'instagram-A': {'kind': 'timeout'}, 'instagram-Done': {'kind': 'timeout'},
                           real: {'kind': 'ready', 'assets': {'caption': 'Synthetic ACME claim.'}}}
                manifest = self.run_once(answers, '--reopen', sid)
                self.assertEqual(p.read_note(note), old)
                pending, = [row for row in manifest['pending_notes'] if row['source_id'] == real]
                self.assertEqual(pending['related_prior_notes'], [])
                self.refresh(real, self.run_once(answers), note)
                new = p.read_note(note)
                self.assertEqual(new['metadata']['source_id'], real)
                for field in ('source_url', 'saved_at', 'first_published_at', 'review', 'acted_on', 'decision'):
                    self.assertEqual(new['metadata'][field], old['metadata'][field], field)
                self.assertEqual(p.human_sections(new['body']), p.human_sections(old['body']))
                self.assertIn('Mine.', new['body'])
                self.assertIn('Try it.', new['body'])
                self.assertIn('New claim', new['body'])
                with self.assertRaisesRegex(p.ConflictError, 'source_id'):  # Only a stand-in ID may change.
                    p.safe_write_note(note, new['text'].replace(real, real + '4', 1), new['text'])
                # The post's own link is the same save, even after the cache is lost.
                self.save(link)
                self.cache.unlink()
                manifest = self.run_once(answers)
                self.assertNotIn(real, [row['source_id'] for row in manifest['selected'] + manifest['pending_notes']])
                self.assertEqual(self.notes(), [note.name])

    def test_a_share_link_that_finds_its_post_keeps_its_note_when_the_refresh_ends(self):
        sid, note, before = self.published_share()
        answers = {'instagram-A': {'kind': 'timeout'}, 'instagram-Real': {'kind': 'timeout'}}
        self.run_once(answers, '--reopen', sid)
        self.assertEqual(self.run_once({}, '--drop', 'instagram-Real'),
                         {'mode': 'dropped', 'closed': [], 'kept_notes': ['instagram-Real']})
        manifest = self.run_once(answers)
        self.assertNotIn('instagram-Real', [row['source_id'] for row in manifest['waiting']])
        self.assertEqual(note.read_bytes(), before)
        entry = self.entry('instagram-Real')
        self.assertEqual((entry['outcome'], entry['processed']), ('ready', True))

    def test_a_share_link_that_finds_a_post_without_a_note_brings_its_own(self):
        prepared = {'outcome': 'ready', 'preparation_run_id': 'other', 'assets': {'caption': 'Synthetic claim.'}}
        for fields in ({'temporary_reason': 'timeout'}, prepared,
                       {'outcome': 'blocked', 'blocked_reason': 'retrieval-failed', 'preparation_run_id': 'other'}):
            with self.subTest(fields):
                self.setUp()
                sid, note, before = self.published_share()
                self.save('https://www.instagram.com/reel/Real/')
                state = p.read_cache(self.cache)
                entry = p.initial_entry({**capture('Real', 12), 'source_id': 'instagram-Real'})
                p.save_entry(state, {**entry, 'attempted': True, **fields})
                p.write_cache(self.cache, state)
                answers = {'instagram-A': {'kind': 'timeout'}, 'instagram-Real': {'kind': 'timeout'}}
                self.run_once(answers, '--reopen', sid)
                self.assertEqual(note.read_bytes(), before)
                answers['instagram-Real'] = {'kind': 'ready', 'assets': {'caption': 'Synthetic claim.'}}
                self.refresh('instagram-Real', self.run_once(answers), note)
                self.assertEqual(p.read_note(note)['metadata']['status'], 'ready')  # Not the other save's old block.
                self.assertEqual(self.notes(), [note.name])

    def test_two_notes_for_one_post_are_both_left_alone(self):
        sid, note, before = self.published_share(resolved='instagram-Done')
        other, other_before = self.published()
        answers = {'instagram-A': {'kind': 'timeout'}}
        manifest = self.run_once(answers, '--reopen', sid)
        self.assertEqual({row['source_id']: row['reason'] for row in manifest['waiting']},
                         {'instagram-A': 'timeout', sid: 'already-noted'})
        self.run_once({}, '--drop', sid)
        self.assertEqual(self.run_once(answers)['pending_notes'], [])
        self.assertEqual((note.read_bytes(), other.read_bytes()), (before, other_before))

    def test_a_note_whose_link_belongs_to_another_save_is_refused(self):
        sid, note, before = self.published_share()
        for note_path in (None, str(self.vault / 'notes' / 'instagram-Real.md')):
            with self.subTest(note_path):
                state = p.read_cache(self.cache)
                entry = next(e for e in state['urls'].values() if e['source_urls'][0].endswith('/share/reel/Synthetic1/'))
                p.save_entry(state, {**entry, 'source_id': 'instagram-Real', 'note_path': note_path})
                p.write_cache(self.cache, state)
                code, _, err = self.main()
                self.assertEqual(code, 2)
                self.assertIn('identity conflict', err)
                self.assertEqual(note.read_bytes(), before)

    def test_drop_refuses_and_changes_nothing(self):
        before = self.cache.read_bytes()
        for arguments, message in (
                (['--drop', 'instagram-A', '--drop', 'instagram-Missing'], 'unknown'),
                (['--drop', 'instagram-A', '--drop', 'instagram-Done'], 'already have an outcome'),
                *((['--drop', 'instagram-A', *extra], '--drop') for extra in (
                    ['--reopen', 'instagram-A'], ['--preview'], ['--publish', 'x.json'],
                    ['--decide', 'x.json'], ['--known', 'x']))):
            with self.subTest(arguments=arguments):
                code, _, err = self.main(*arguments)
                self.assertEqual(code, 2)
                self.assertIn(message, err)
                self.assertEqual(self.cache.read_bytes(), before)


if __name__ == '__main__':
    unittest.main()
