"""The owner decides in chat; the publisher records the choice and the owner's words."""
import contextlib
import copy
from datetime import datetime, timedelta
import errno
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import process as p
from test_process import capture, entry

FIXTURE = json.loads((Path(__file__).resolve().parent.parent / 'examples' / 'fixture.json').read_text(encoding='utf-8'))
NOW = datetime.fromisoformat(FIXTURE['now'])
SID = FIXTURE['entry']['source_id']
OTHER = 'instagram-OTHER'


class DecisionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.vault = self.root / 'vault'
        self.notes = self.vault / 'notes'
        self.notes.mkdir(parents=True)
        self.cache = p.new_cache()
        p.save_entry(self.cache, copy.deepcopy(FIXTURE['entry']))
        other = copy.deepcopy(FIXTURE['entry'])
        other.update(source_id=OTHER, source_urls=['https://www.instagram.com/reel/OTHER/'])
        p.save_entry(self.cache, other)

    def path(self, sid=SID):
        return self.notes / f'{sid}.md'

    def sha(self, path):
        return p.url_hash(path.read_text(encoding='utf-8')) if path.exists() else None

    def item(self, sid=SID, decision=None):
        item = {**FIXTURE['bundle']['notes'][0], 'source_id': sid, 'expected_sha256': self.sha(self.path(sid))}
        if decision is not None:
            item['decision'] = decision
        return item

    def publish_items(self, *items, now=NOW):
        p.publish_bundle({'notes': list(items)}, self.vault, self.cache, now)

    def publish_command(self, bundle):
        """Run --publish on this JSON value; returns the exit code, the output and the errors."""
        work, model = self.root / 'work', self.root / 'model'
        for folder in (work, model):
            folder.mkdir(exist_ok=True)
        (model / 'config.json').write_text('{}')
        (model / 'weights.npz').touch()
        (work / 'config.json').write_text(json.dumps({'vault': str(self.vault), 'model': str(model)}))
        (self.vault / 'inbox.md').write_text(p.HEADER + '\n', encoding='utf-8')
        p.write_cache(work / 'url-cache.json', self.cache)
        request = work / 'bundle.json'
        request.write_text(json.dumps(bundle))
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = p.main(['--publish', str(request), '--work-dir', str(work)])
        return code, out.getvalue(), err.getvalue()

    def meta(self, sid=SID):
        return p.parse_note(self.path(sid).read_text(encoding='utf-8'))['metadata']

    def publish(self, decision=None, now=NOW):
        self.publish_items(self.item(decision=decision), now=now)
        return self.meta()

    def choice(self, choice, sid=SID, **fields):
        return {'source_id': sid, 'expected_sha256': self.sha(self.path(sid)),
                'choice': choice, 'said': 'my words', **fields}

    def decide(self, *items):
        return p.record_decisions({'decisions': list(items)}, self.vault, NOW)

    def snapshot(self):
        return {path.name: path.read_bytes() for path in self.notes.glob('*.md')}

    def test_publishing_never_touches_an_existing_digest(self):
        digest = self.vault / 'digest.md'
        digest.write_text('old digest')
        self.publish()
        # An empty list and a leftover precondition from an old bundle are ignored.
        p.publish_bundle({'notes': [self.item()], 'digest': [], 'digest_expected_sha256': '0' * 64},
                         self.vault, self.cache, NOW)
        self.assertEqual(digest.read_text(), 'old digest')

    def test_publishing_creates_no_digest(self):
        self.publish()
        self.assertFalse((self.vault / 'digest.md').exists())

    def test_bundle_with_digest_items_is_refused_before_any_write(self):
        with self.assertRaisesRegex(p.InputError, 'digest was retired'):
            p.publish_bundle({'notes': [self.item()], 'digest': [{'source_id': SID}]},
                             self.vault, self.cache, NOW)
        self.assertEqual(list(self.notes.glob('*.md')), [])
        self.assertFalse((self.vault / 'digest.md').exists())

    def test_old_digest_weeks_survive_and_new_notes_have_none(self):
        self.assertNotIn('digest_weeks', self.publish())
        text = self.path().read_text(encoding='utf-8')
        old = text.replace('reference_only: false\n', "reference_only: false\ndigest_weeks:\n- 2026-W41\n")
        self.path().write_text(old, encoding='utf-8')
        self.assertEqual(self.publish(now=NOW + timedelta(days=3))['digest_weeks'], ['2026-W41'])
        self.decide(self.choice('adopt'))
        self.assertEqual(self.meta()['digest_weeks'], ['2026-W41'])
        current = self.path().read_text(encoding='utf-8')
        for lost in ('digest_weeks: []\n', ''):
            with self.assertRaises(p.ConflictError):
                p.safe_write_note(self.path(), current.replace('digest_weeks:\n- 2026-W41\n', lost), current)
        for bad in ('digest_weeks: 2026-W41\n', 'digest_weeks:\n- 2026-W99\n',
                    'digest_weeks:\n- 2026-W41\n- 2026-W41\n', 'digest_weeks:\n'):
            with self.assertRaises(p.InputError, msg=bad):
                p.parse_note(current.replace('digest_weeks:\n- 2026-W41\n', bad))

    def test_direct_call_rejects_malformed_inbox_before_note_writes(self):
        self.publish()
        before = self.snapshot()
        (self.vault / 'inbox.md').write_text('offloaded or corrupt')
        with self.assertRaises(p.InputError):
            self.publish_items(self.item(), self.item(OTHER))
        self.assertEqual(self.snapshot(), before)

    def test_publish_command_reports_waiting_reasons_from_the_snapshot(self):
        work, model = self.root / 'work', self.root / 'model'
        work.mkdir()
        model.mkdir()
        (model / 'config.json').write_text('{}')
        (model / 'weights.npz').touch()
        (work / 'config.json').write_text(json.dumps({'vault': str(self.vault), 'model': str(model)}))
        login, fresh = capture('Login'), capture('Fresh')
        state = p.new_cache()
        p.save_entry(state, entry(login, temporary_reason='login'))
        p.write_cache(work / 'url-cache.json', state)
        (self.vault / 'inbox.md').write_text(p.HEADER + '\n' + ''.join(
            c['saved_at'] + ' | ' + c['original_url'] + '\n' for c in (fresh, login, login)))
        bundle = work / 'bundle.json'
        bundle.write_text('{"notes":[]}')
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(p.main(['--publish', str(bundle), '--work-dir', str(work)]), 0)
        result = json.loads(out.getvalue())
        self.assertEqual((result['mode'], result['notes_written']), ('published', 0))
        summary = result['summary']
        self.assertEqual((summary['waiting'], summary['later']), (2, 0))
        self.assertEqual(summary['waiting_reasons'], {'login': 1, 'never-attempted': 1})
        self.assertEqual(list(self.notes.glob('*.md')), [])

    def test_each_choice_sets_the_note_fields(self):
        for choice, review, reference in (('decline', 'skip', False), ('later', 'later', False),
                                          ('reference', 'keep', True), ('trial', 'keep', False),
                                          ('adopt', 'keep', False)):
            meta = self.publish(decision={'choice': choice, 'said': 'my words'})
            self.assertEqual((meta['review'], meta['reference_only'], meta['acted_on']), (review, reference, None))
            self.assertEqual(meta['decision'], {'choice': choice, 'said': 'my words', 'decided_on': '2026-01-05'})

    def test_no_decision_leaves_the_note_undecided(self):
        meta = self.publish()
        self.assertEqual(meta['review'], 'new')
        self.assertNotIn('decision', meta)

    def test_choice_without_the_owners_words_is_refused(self):
        for bad in ({'choice': 'adopt'}, {'choice': 'adopt', 'said': '  '}, {'choice': 'maybe', 'said': 'x'},
                    {'said': 'x'}, {'choice': ['adopt'], 'said': 'x'}, 'adopt'):
            with self.assertRaises(p.InputError):
                self.publish(decision=bad)
        self.assertEqual(list(self.notes.glob('*.md')), [])

    def test_one_bad_decision_in_a_bundle_writes_nothing(self):
        with self.assertRaises(p.InputError):
            self.publish_items(self.item(decision={'choice': 'adopt', 'said': 'yes'}),
                               self.item(OTHER, decision={'choice': 'adopt'}))
        self.assertEqual(list(self.notes.glob('*.md')), [])

    def test_unknown_note_fields_are_refused_before_any_write(self):
        spoken = {'choice': 'adopt', 'said': 'my words'}
        for extra in (spoken, {'decison': spoken}, {'status': 'ready'}):
            with self.assertRaisesRegex(p.InputError, 'Unknown note fields: ' + min(extra), msg=extra):
                self.publish_items(self.item(), {**self.item(OTHER), **extra})
            self.assertEqual(list(self.notes.iterdir()), [])
        self.publish_items({**self.item(decision=spoken), 'human_notes': 'Mine.'})
        self.assertIn('Mine.', self.path().read_text(encoding='utf-8'))

    def test_publish_command_reports_the_decisions_it_recorded(self):
        bundle = {'notes': [self.item(decision={'choice': 'adopt', 'said': 'my words'}), self.item(OTHER)]}
        for written, decided in ((2, 1), (0, 0)):  # The second time is a rerun, which writes nothing.
            code, out, err = self.publish_command(bundle)
            self.assertEqual((code, err), (0, ''))
            result = json.loads(out)
            self.assertEqual((result['notes_written'], result['decisions_recorded']), (written, decided))

    def test_a_bundle_that_is_not_a_mapping_is_refused(self):
        for bundle in ([], [self.item()], 'x', None):
            code, out, err = self.publish_command(bundle)
            self.assertEqual((code, out, err), (2, '', 'Each bundle must be a mapping.\n'), repr(bundle))

    def test_text_a_note_cannot_store_is_refused_before_any_write(self):
        code, _, err = self.publish_command({'notes': [self.item(), {**self.item(OTHER), 'claim': 'cut \ud83d off'}]})
        self.assertEqual(code, 2)
        self.assertIn(OTHER, err)
        self.assertEqual(list(self.notes.iterdir()), [])
        with self.assertRaises(p.InputError):
            p.safe_write_note(self.path(), (Path(p.__file__).parent / 'examples' / 'example-note.md').read_text(
                encoding='utf-8') + '\ud83d', None)
        self.assertEqual(list(self.notes.iterdir()), [])

    def test_a_new_note_appears_only_when_it_is_whole(self):
        with mock.patch('process.os.fsync', side_effect=OSError('disk full')), self.assertRaises(OSError):
            self.publish()
        self.assertEqual(list(self.notes.iterdir()), [])
        link = os.link

        def checked(source, target):
            self.assertEqual(list(self.notes.glob('*.md')), [])
            self.assertIn('## Human notes', Path(source).read_text(encoding='utf-8'))
            link(source, target)

        with mock.patch('process.os.link', side_effect=checked) as linked:
            self.publish()
        self.assertEqual(linked.call_count, 1)
        self.assertEqual(list(self.notes.iterdir()), [self.path()])

    def test_a_note_that_appears_meanwhile_is_not_overwritten(self):
        link = os.link
        for unsupported in (False, True):

            def appear(source, target):
                Path(target).write_text('someone else')
                if unsupported:
                    raise OSError(errno.ENOTSUP, 'no hard links')
                link(source, target)

            with mock.patch('process.os.link', side_effect=appear), self.assertRaises(p.ConflictError):
                self.publish()
            self.assertEqual([path.read_text() for path in self.notes.iterdir()], ['someone else'])
            self.path().unlink()

    def test_a_vault_without_hard_links_still_gets_its_note(self):
        with mock.patch('process.os.link', side_effect=OSError(errno.ENOTSUP, 'no hard links')):
            self.publish()
        self.assertEqual(list(self.notes.iterdir()), [self.path()])

    def test_an_unreadable_note_is_named(self):
        self.publish()
        for text in ('', 'not a note', '---\nsaved_at: 2026-13-45\n---\n'):
            self.path().write_text(text)
            with self.assertRaisesRegex(p.InputError, f'{SID}.md', msg=text):
                p.read_note(self.path())

    def test_used_on_sets_acted_on(self):
        meta = self.publish(decision={'choice': 'adopt', 'said': 'used it Monday', 'used_on': '2026-01-04'})
        self.assertEqual(meta['acted_on'], '2026-01-04')
        self.assertEqual(meta['decision']['used_on'], '2026-01-04')

    def test_used_on_must_be_a_real_day_that_is_not_in_the_future(self):
        for day in ('2026-01-06', '2026-02-30', '20260104', 'Monday', '', 20260104):
            with self.assertRaises(p.InputError, msg=repr(day)):
                self.publish(decision={'choice': 'adopt', 'said': 'x', 'used_on': day})
        self.assertEqual(list(self.notes.glob('*.md')), [])

    def test_decision_dates_use_the_new_york_day(self):
        meta = self.publish(decision={'choice': 'adopt', 'said': 'x'},
                            now=datetime.fromisoformat('2026-01-06T02:00:00+00:00'))
        self.assertEqual(meta['decision']['decided_on'], '2026-01-05')

    def test_a_later_decision_without_used_on_keeps_acted_on(self):
        self.publish(decision={'choice': 'adopt', 'said': 'used it', 'used_on': '2026-01-04'})
        self.decide(self.choice('decline'))
        self.assertEqual((self.meta()['review'], self.meta()['acted_on']), ('skip', '2026-01-04'))

    def test_later_decision_needs_the_current_hash_and_keeps_owner_text(self):
        self.publish()
        stale = self.choice('decline')
        text = self.path().read_text(encoding='utf-8') + 'My own words.\n\n## My heading\n\nMore of mine.\n'
        self.path().write_text(text, encoding='utf-8')
        body = p.parse_note(text)['body']
        for bad in (stale, {**stale, 'expected_sha256': None}):
            with self.assertRaises(p.ConflictError):
                self.decide(bad)
            self.assertEqual(self.path().read_text(encoding='utf-8'), text)
        self.assertEqual(self.decide(self.choice('decline')), {'decisions_recorded': 1})
        self.assertEqual(self.meta()['review'], 'skip')
        self.assertEqual(p.parse_note(self.path().read_text(encoding='utf-8'))['body'], body)

    def test_republish_without_a_decision_cannot_change_one(self):
        first = self.publish(decision={'choice': 'adopt', 'said': 'my words'})
        later = self.publish(now=NOW + timedelta(days=3))
        for field in ('decision', 'review', 'reference_only', 'acted_on'):
            self.assertEqual(later[field], first[field], field)

    def test_every_decision_is_checked_before_the_first_write(self):
        self.publish_items(self.item(), self.item(OTHER))
        before = self.snapshot()
        good = self.choice('adopt')
        for bad in (self.choice('adopt', OTHER, said=''), self.choice('adopt', OTHER, expected_sha256='0' * 64),
                    self.choice('adopt', 'instagram-MISSING'), self.choice('decline')):
            with self.assertRaises(p.InputError):
                self.decide(good, bad)
            self.assertEqual(self.snapshot(), before)

    def test_malformed_decision_payloads_are_refused(self):
        for bad in ([], {}, {'decisions': []}, {'decisions': 'x'}, {'decisions': ['x']}):
            with self.assertRaises(p.InputError, msg=repr(bad)):
                p.record_decisions(bad, self.vault, NOW)

    def test_symlinked_notes_are_not_followed(self):
        self.publish()
        outside = self.root / 'outside.md'
        self.path().rename(outside)
        self.path().symlink_to(outside)
        before = outside.read_bytes()
        with self.assertRaises(p.InputError):
            self.decide(self.choice('adopt'))
        self.assertEqual(outside.read_bytes(), before)

    def test_owner_words_that_look_like_a_frontmatter_fence_survive(self):
        for said in ('skip it ---', 'first\n---\nsecond'):
            self.assertEqual(self.publish(decision={'choice': 'decline', 'said': said})['decision']['said'], said)

    def test_decision_fields_change_only_with_the_matching_decision(self):
        self.publish()
        before = self.path().read_text(encoding='utf-8')
        note = p.parse_note(before)
        decision = p.checked_decision({'choice': 'adopt', 'said': 'x'}, NOW)
        changed = p.apply_decision(note['metadata'], decision)
        import yaml
        text = '---\n' + yaml.safe_dump(changed, sort_keys=False) + '---\n' + note['body']
        other = p.checked_decision({'choice': 'decline', 'said': 'x'}, NOW)
        for passed in (None, other):
            with self.assertRaises(p.ConflictError):
                p.safe_write_note(self.path(), text, before, decision=passed)
        self.assertEqual(self.path().read_text(encoding='utf-8'), before)
        self.assertNotIn('decision', note['metadata'])
        p.safe_write_note(self.path(), text, before, decision=decision)
        self.assertEqual(self.meta()['review'], 'keep')

    def test_hand_written_decisions_are_validated(self):
        self.publish()
        plain = self.path().read_text(encoding='utf-8')

        def note(block):
            return plain.replace('---\n# ', block + '---\n# ', 1)

        parsed = p.parse_note(note('decision:\n  choice: adopt\n  said: yes please\n  decided_on: 2026-01-05\n'
                                   '  used_on: 2026-01-04\n'))['metadata']['decision']
        self.assertEqual((parsed['decided_on'], parsed['used_on']), ('2026-01-05', '2026-01-04'))
        for block in ('decision:\n', 'decision: adopt\n',
                      'decision:\n  choice: maybe\n  said: x\n  decided_on: 2026-01-05\n',
                      'decision:\n  choice: adopt\n  said: " "\n  decided_on: 2026-01-05\n',
                      'decision:\n  choice: adopt\n  said: x\n',
                      'decision:\n  choice: adopt\n  said: x\n  decided_on: soon\n',
                      'decision:\n  choice: adopt\n  said: x\n  decided_on: 2026-01-05\n  used_on: soon\n'):
            with self.assertRaises(p.InputError, msg=block):
                p.parse_note(note(block))

    def test_decide_command_needs_no_model(self):
        self.publish()
        (self.vault / 'inbox.md').write_text(p.HEADER + '\n', encoding='utf-8')
        work = self.root / 'work'
        work.mkdir()
        (work / 'config.json').write_text(json.dumps({'vault': str(self.vault)}))
        request = work / 'decisions.json'
        request.write_text(json.dumps({'decisions': [self.choice('trial')]}))
        out = io.StringIO()
        with mock.patch.object(p, 'MediaAdapter', side_effect=AssertionError('no retrieval')), \
                contextlib.redirect_stdout(out):
            self.assertEqual(p.main(['--decide', str(request), '--work-dir', str(work)]), 0)
        self.assertEqual(json.loads(out.getvalue()), {'mode': 'decided', 'decisions_recorded': 1})
        self.assertEqual(self.meta()['decision']['choice'], 'trial')

    def test_decide_is_exclusive_with_the_other_modes(self):
        for other in (['--publish', 'x.json'], ['--preview'], ['--reopen', SID]):
            with contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit):
                p.main(['--decide', 'x.json', *other])
            self.assertRegex(err.getvalue(), r'error: .*--decide.*(mutually exclusive|cannot be combined)')


if __name__ == '__main__':
    unittest.main()
