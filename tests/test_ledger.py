"""One row per tool across posts, with what the owner decided about it. All data is synthetic."""
import contextlib
import copy
from datetime import timedelta
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import process as p
from test_decisions import FIXTURE, NOW, OTHER, SID

REPO = 'https://github.com/acme/tool'


def tool(name='Acme Tool', link=REPO, job='code review', source_id=SID, **fields):
    item = {'name': name, 'job': job, 'source_id': source_id, **fields}
    if link is not None:
        item['link'] = link
    return item


def said(choice, words='my private words', **fields):
    return {'choice': choice, 'said': words, **fields}


class LedgerTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.vault = self.root / 'vault'
        self.notes = self.vault / 'notes'
        self.notes.mkdir(parents=True)
        self.ledger_path = self.vault / 'ledger.json'
        self.cache = p.new_cache()
        p.save_entry(self.cache, copy.deepcopy(FIXTURE['entry']))
        other = copy.deepcopy(FIXTURE['entry'])
        other.update(source_id=OTHER, source_urls=['https://www.instagram.com/reel/OTHER/'])
        p.save_entry(self.cache, other)

    def path(self, sid=SID):
        return self.notes / f'{sid}.md'

    def sha(self, sid=SID):
        return p.url_hash(self.path(sid).read_text(encoding='utf-8')) if self.path(sid).exists() else None

    def note(self, sid=SID, **fields):
        return {**FIXTURE['bundle']['notes'][0], 'source_id': sid, 'expected_sha256': self.sha(sid), **fields}

    def publish(self, *items, notes=None, now=NOW):
        bundle = {'notes': [self.note(), self.note(OTHER)] if notes is None else notes, 'items': list(items)}
        return p.publish_bundle(bundle, self.vault, self.cache, now)

    def decide(self, payload, now=NOW):
        return p.record_decisions(payload, self.vault, now)

    def rows(self):
        return p.read_ledger(self.ledger_path)['items']

    def snapshot(self):
        files = [*self.notes.glob('*.md'), *self.vault.glob('ledger.json*')]
        return {path.name: path.read_bytes() for path in files}

    def config(self):
        work = self.root / 'work'
        work.mkdir(exist_ok=True)
        (work / 'config.json').write_text(json.dumps({'vault': str(self.vault)}))
        return work

    def run_main(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = p.main([*args, '--work-dir', str(self.config())])
        return code, out.getvalue(), err.getvalue()

    def test_missing_ledger_is_empty(self):
        self.assertEqual(p.read_ledger(self.ledger_path), {'version': 1, 'items': {}, 'trials': {}})

    def test_item_key_prefers_the_link(self):
        self.assertEqual(p.item_key('Acme Tool', 'github.com/Acme/Tool/blob/main/x'), REPO)
        self.assertEqual(p.item_key('Acme  Tool', None), 'name:acme-tool')
        self.assertNotEqual(p.item_key('C++', None), p.item_key('C', None))
        with self.assertRaises(p.InputError):
            p.item_key('Acme Tool', 'not a link')

    def test_same_repo_from_two_posts_is_one_row_with_two_sources(self):
        result = self.publish(tool(), tool(link=REPO + '.git', source_id=OTHER, finding='Works.',
                                            checked_on='2026-01-05'))
        self.assertEqual(result, {'notes_written': 2, 'decisions_recorded': 0, 'items_recorded': 2})
        self.assertEqual(self.rows(), {REPO: {
            'name': 'Acme Tool', 'link': REPO, 'job': 'code review', 'finding': 'Works.',
            'checked_on': '2026-01-05', 'sources': [SID, OTHER], 'decision': None, 'history': []}})

    def test_name_only_mention_joins_the_linked_row(self):
        self.publish(tool())
        self.publish(tool(name='acme tool', link=None, source_id=OTHER))
        self.assertEqual(list(self.rows()), [REPO])
        self.assertEqual(self.rows()[REPO]['sources'], [SID, OTHER])

    def test_a_link_found_later_takes_over_the_name_only_row(self):
        self.publish(tool(link=None, decision=said('decline')))
        self.publish(tool(source_id=OTHER))
        self.assertEqual(list(self.rows()), [REPO])
        row = self.rows()[REPO]
        self.assertEqual((row['link'], row['sources'], row['decision']['choice']), (REPO, [SID, OTHER], 'decline'))

    def test_two_linked_rows_with_the_same_name_stay_separate(self):
        self.publish(tool(), tool(link='https://example.org/acme'))
        self.assertEqual(len(self.rows()), 2)
        before = self.snapshot()
        with self.assertRaisesRegex(p.InputError, 'link'):
            self.publish(tool(link=None, source_id=OTHER))
        self.assertEqual(self.snapshot(), before)

    def test_changed_mind_keeps_history(self):
        self.publish(tool(decision=said('decline')))
        self.decide({'items': [tool(decision=said('adopt', used_on='2026-01-04'))]})
        row = self.rows()[REPO]
        self.assertEqual((row['decision']['choice'], row['decision']['used_on']), ('adopt', '2026-01-04'))
        self.assertEqual([d['choice'] for d in row['history']], ['decline'])

    def test_repeating_a_decision_adds_no_history_and_keeps_its_day(self):
        self.decide({'items': [tool(source_id=None, decision=said('adopt'))]})
        before = self.ledger_path.read_bytes()
        self.decide({'items': [tool(source_id=None, decision=said('adopt'))]}, now=NOW + timedelta(days=2))
        self.assertEqual(self.ledger_path.read_bytes(), before)
        self.assertEqual(self.rows()[REPO]['sources'], [])

    def test_two_different_decisions_for_one_row_are_refused(self):
        with self.assertRaisesRegex(p.InputError, 'Two decisions'):
            self.publish(tool(decision=said('adopt')), tool(source_id=OTHER, decision=said('decline')))
        self.assertEqual(self.snapshot(), {})

    def test_seeing_an_item_again_does_not_clear_its_decision(self):
        self.publish(tool(decision=said('decline'), finding='Old.'))
        self.publish(tool(source_id=OTHER))
        row = self.rows()[REPO]
        self.assertEqual((row['decision']['choice'], row['finding'], row['history']), ('decline', 'Old.', []))

    def test_same_bundle_twice_is_idempotent(self):
        notes = [self.note(decision=said('adopt')), self.note(OTHER)]
        items = [tool(decision=said('adopt'))]
        later = NOW + timedelta(days=1)  # The rerun may happen after midnight.
        with mock.patch.object(p, 'write_ledger', side_effect=OSError('stopped')), self.assertRaises(OSError):
            self.publish(*items, notes=notes)
        written = self.snapshot()
        self.assertEqual(set(written), {f'{SID}.md', f'{OTHER}.md'})
        self.assertEqual(self.publish(*items, notes=notes, now=later),
                         {'notes_written': 0, 'decisions_recorded': 0, 'items_recorded': 1})
        self.assertEqual({k: v for k, v in self.snapshot().items() if k != 'ledger.json'}, written)
        self.assertEqual(self.rows()[REPO]['sources'], [SID])
        finished = self.snapshot()
        self.publish(*items, notes=notes, now=later)
        self.assertEqual(self.snapshot(), finished)

    def test_publish_command_finishes_an_interrupted_run(self):
        work = self.config()
        model = self.root / 'model'
        model.mkdir()
        for name in ('config.json', 'weights.npz'):
            (model / name).write_text('{}')
        (work / 'config.json').write_text(json.dumps({'vault': str(self.vault), 'model': str(model)}))
        (self.vault / 'inbox.md').write_text(p.HEADER + '\n', encoding='utf-8')
        p.write_cache(work / 'url-cache.json', self.cache)
        bundle = work / 'bundle.json'
        bundle.write_text(json.dumps({'notes': [self.note(decision=said('adopt'))], 'items': [tool()]}))
        command = ['--publish', str(bundle), '--work-dir', str(work)]
        with mock.patch.object(p, 'write_ledger', side_effect=OSError('stopped')), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(p.main(command), 2)
        note = self.path().read_bytes()
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(p.main(command), 0)
        self.assertEqual(json.loads(out.getvalue())['notes_written'], 0)
        self.assertEqual((self.path().read_bytes(), self.rows()[REPO]['sources']), (note, [SID]))

    def test_an_unrelated_file_at_a_note_path_is_still_a_conflict(self):
        self.path().write_text('not a note', encoding='utf-8')
        with self.assertRaises(p.ConflictError):
            self.publish(tool(), notes=[{**self.note(), 'expected_sha256': None}])
        self.assertEqual(self.snapshot(), {f'{SID}.md': b'not a note'})

    def test_a_rerun_with_any_other_difference_is_still_a_conflict(self):
        notes = [self.note(decision=said('adopt'))]
        self.publish(notes=notes)
        before = self.snapshot()
        for changed in ({'claim': 'Different.'}, {'title': 'Different'}, {'decision': said('decline')},
                        {'expected_sha256': '0' * 64, 'verdict': 'Different.'}):
            with self.assertRaises(p.ConflictError, msg=changed):
                self.publish(tool(), notes=[{**notes[0], **changed}])
            self.assertEqual(self.snapshot(), before)

    def test_same_decide_file_twice_is_idempotent(self):
        self.publish()
        payload = {'decisions': [{'source_id': SID, 'expected_sha256': self.sha(), **said('trial')}],
                   'items': [tool(decision=said('trial'))],
                   'trials': [{'action': 'open', 'question': 'Does it help?', 'job': 'code review', 'items': [REPO],
                               'limit_minutes': 30, 'success': 'Finds one bug.', 'project': 'sample-app',
                               'next_step': 'Install it.', 'due_on': '2026-01-06', 'said': 'try it'}]}
        with mock.patch.object(p, 'write_ledger', side_effect=OSError('stopped')), self.assertRaises(OSError):
            self.decide(payload)
        note = self.path().read_bytes()
        result = self.decide(payload, now=NOW + timedelta(days=1))
        self.assertEqual((result['decisions_recorded'], result['items_recorded'], result['trials_recorded']), (0, 1, 1))
        self.assertEqual(self.path().read_bytes(), note)
        self.assertEqual(self.rows()[REPO]['decision']['choice'], 'trial')

    def test_one_bad_item_writes_nothing(self):
        bad = [tool(name=''), tool(name='two\nlines'), tool(name='x' * 101), tool(job=' '), tool(job=None),
               tool(link='not a link'), tool(link=''), tool(finding=3), tool(checked_on='Monday'),
               tool(source_id='instagram-MISSING'), tool(source_id=None), tool(usedOn='2026-01-04'),
               tool(decision={'choice': 'adopt'}), tool(decision=said('adopt', usedOn='2026-01-04'))]
        for item in bad:
            with self.assertRaises(p.InputError, msg=repr(item)):
                self.publish(tool(), item)
            self.assertEqual(self.snapshot(), {})
        for items in ('x', ['x'], {}):
            with self.assertRaises(p.InputError, msg=repr(items)):
                p.publish_bundle({'notes': [self.note()], 'items': items}, self.vault, self.cache, NOW)
            self.assertEqual(self.snapshot(), {})

    def test_an_item_may_name_a_note_already_in_the_vault(self):
        self.publish()
        self.publish(tool(), notes=[])
        self.assertEqual(self.rows()[REPO]['sources'], [SID])

    def test_unknown_decision_keys_are_refused(self):
        with self.assertRaisesRegex(p.InputError, 'usedOn'):
            self.publish(notes=[self.note(decision=said('adopt', usedOn='2026-01-04'))])
        self.assertEqual(self.snapshot(), {})
        self.publish()
        before = self.snapshot()
        with self.assertRaisesRegex(p.InputError, 'usedOn'):
            self.decide({'decisions': [{'source_id': SID, 'expected_sha256': self.sha(),
                                        **said('adopt', usedOn='2026-01-04')}]})
        self.assertEqual(self.snapshot(), before)

    def test_unknown_top_level_keys_are_refused_before_any_write(self):
        with self.assertRaisesRegex(p.InputError, 'itmes'):
            p.publish_bundle({'notes': [self.note()], 'itmes': [tool()]}, self.vault, self.cache, NOW)
        self.assertEqual(self.snapshot(), {})
        self.publish()
        before = self.snapshot()
        choice = {'source_id': SID, 'expected_sha256': self.sha(), **said('adopt')}
        for extra in ({'itmes': [tool()]}, {'notes': []}, {'digest': []}):
            with self.assertRaisesRegex(p.InputError, next(iter(extra)), msg=extra):
                self.decide({'decisions': [choice], **extra})
            self.assertEqual(self.snapshot(), before)

    def test_a_ledger_still_in_icloud_is_not_read_as_empty(self):
        placeholder = self.vault / '.ledger.json.icloud'
        placeholder.write_bytes(b'placeholder')
        with self.assertRaisesRegex(p.InputError, 'sync'):
            p.read_ledger(self.ledger_path)
        with self.assertRaisesRegex(p.InputError, 'sync'):
            self.publish(tool())
        self.assertEqual((list(self.notes.glob('*.md')), self.ledger_path.exists()), ([], False))
        placeholder.unlink()
        self.assertEqual(p.read_ledger(self.ledger_path), p.new_ledger())

    def test_text_the_ledger_cannot_store_is_refused_before_any_write(self):
        for item in (tool(finding='cut \ud83d off'), tool(decision=said('adopt', 'cut \ud83d off'))):
            with self.assertRaisesRegex(p.InputError, 'ledger', msg=repr(item)):
                self.publish(item)
            self.assertEqual(list(self.vault.rglob('*.*')), [])

    def test_a_name_only_row_is_not_handed_to_one_of_several_links(self):
        self.publish(tool('Orca', None, decision=said('decline')))
        before = self.snapshot()
        first, second = tool('Orca', 'https://github.com/a/orca'), tool('Orca', 'https://github.com/b/orca')
        for items in ((first, second), (second, first)):
            with self.assertRaisesRegex(p.InputError, 'Orca'):
                self.publish(*items)
            self.assertEqual(self.snapshot(), before)
        self.publish(first)
        self.publish(second)
        decisions = {key: row['decision'] and row['decision']['choice'] for key, row in self.rows().items()}
        self.assertEqual(decisions, {'https://github.com/a/orca': 'decline', 'https://github.com/b/orca': None})

    def test_another_tool_in_the_same_repository_does_not_inherit_the_row(self):
        pdf = tool('PDF skill', 'https://github.com/acme/skills/tree/main/pdf', decision=said('decline'))
        docx = tool('Docx skill', 'https://github.com/acme/skills/tree/main/docx', source_id=OTHER)
        with self.assertRaisesRegex(p.InputError, 'PDF skill.*Docx skill.*leave out the link'):
            self.publish(pdf, docx)
        self.assertEqual(self.snapshot(), {})
        self.publish(pdf)
        before = self.snapshot()
        with self.assertRaisesRegex(p.InputError, 'PDF skill.*Docx skill.*leave out the link'):
            self.publish(docx)
        self.assertEqual(self.snapshot(), before)
        unlinked = {key: value for key, value in docx.items() if key != 'link'}
        for _ in range(2):
            self.publish(unlinked)
        self.assertEqual(list(self.rows()), ['https://github.com/acme/skills', 'name:docx-skill'])
        row = self.rows()['name:docx-skill']
        self.assertEqual((row['sources'], row['decision']), ([OTHER], None))

    def test_known_command_finds_a_short_name_asked_for_whole(self):
        self.publish(tool('Zed', None, decision=said('decline')))
        for text, names in (('zed', ['Zed']), (' ZED ', ['Zed']), ('is Zed fast', [])):
            code, out, _ = self.run_main('--known', text)
            self.assertEqual((code, [row['name'] for row in json.loads(out)['items']]), (0, names), text)

    def test_known_command_lists_every_job_once(self):
        self.publish(tool(), tool('Rival', None, job='Code Review'), tool('Painter', None, job='app design'))
        code, out, _ = self.run_main('--known', 'AI code review')
        self.assertEqual((code, json.loads(out)), (0, {'mode': 'known', 'items': [],
                                                       'jobs': ['app design', 'Code Review']}))

    def test_known_command_finds_an_address_without_its_scheme(self):
        self.publish(tool('Zed', 'https://zed.dev'), tool('Page', 'https://example.org/page'))
        for text, names in (('zed.dev', ['Zed']), (' www.Zed.dev/ ', ['Zed']), ('example.org/page', ['Page']),
                            ('example.org', []), ('is zed.dev fast', [])):
            code, out, _ = self.run_main('--known', text)
            self.assertEqual((code, [row['name'] for row in json.loads(out)['items']]), (0, names), text)

    def test_a_second_name_for_a_website_is_refused_in_words_that_fit(self):
        self.publish(tool('Zed', 'https://zed.dev'))
        with self.assertRaisesRegex(p.InputError, 'Zed, not Other.*leave out the link') as raised:
            self.publish(tool('Other', 'https://zed.dev'))
        self.assertNotIn('repository', str(raised.exception))

    def test_missing_source_id_is_named(self):
        note = self.note()
        del note['source_id']
        for call in (lambda: self.publish(notes=[note]), lambda: self.decide({'decisions': [said('adopt')]})):
            with self.assertRaisesRegex(p.InputError, 'source_id'):
                call()
        (self.vault / 'inbox.md').write_text(p.HEADER + '\n', encoding='utf-8')
        bundle = self.root / 'bundle.json'
        bundle.write_text(json.dumps({'notes': [note]}))
        work = self.config()
        model = self.root / 'model'
        model.mkdir()
        for name in ('config.json', 'weights.npz'):
            (model / name).write_text('{}')
        (work / 'config.json').write_text(json.dumps({'vault': str(self.vault), 'model': str(model)}))
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(p.main(['--publish', str(bundle), '--work-dir', str(work)]), 2)
        self.assertIn('source_id', err.getvalue())

    def test_damaged_ledger_is_refused_and_left_alone(self):
        row = {'name': 'A', 'link': None, 'job': 'x', 'finding': None, 'checked_on': None,
               'sources': [], 'decision': None, 'history': []}
        whole = {'version': 1, 'items': {'name:a': row}, 'trials': {}}
        damaged = ['', '{', '[]', '{"version": 2, "items": {}, "trials": {}}', '{"version": 1, "items": {}}',
                   '{"version": 1, "items": [], "trials": {}}']
        for field, value in (('name', ''), ('job', None), ('sources', 'x'), ('history', None),
                             ('decision', {'choice': 'adopt'}), ('history', [{'choice': 'no'}]), ('link', 3)):
            damaged.append(json.dumps({**whole, 'items': {'name:a': {**row, field: value}}}))
        damaged.append(json.dumps({**whole, 'items': {'name:a': {k: v for k, v in row.items() if k != 'sources'}}}))
        for text in damaged:
            self.ledger_path.write_text(text, encoding='utf-8')
            with self.assertRaisesRegex(p.InputError, 'ledger.json', msg=text):
                p.read_ledger(self.ledger_path)
            with self.assertRaises(p.InputError, msg=text):
                self.publish(tool())
            self.assertEqual(self.snapshot(), {'ledger.json': text.encode()})

    def test_symlinked_ledger_is_refused(self):
        outside = self.root / 'outside.json'
        outside.write_text(json.dumps(p.new_ledger()))
        self.ledger_path.symlink_to(outside)
        before = outside.read_bytes()
        with self.assertRaises(p.InputError):
            self.publish(tool())
        self.assertEqual((outside.read_bytes(), list(self.notes.glob('*.md'))), (before, []))

    def test_a_ledger_changed_during_the_run_is_not_overwritten(self):
        self.publish(tool())
        edited = json.dumps(p.new_ledger())
        real = p.merge_items

        def change_then_merge(*args):
            self.ledger_path.write_text(edited, encoding='utf-8')
            return real(*args)

        with mock.patch.object(p, 'merge_items', change_then_merge), self.assertRaises(p.ConflictError):
            self.publish(tool(source_id=OTHER))
        self.assertEqual(self.ledger_path.read_text(encoding='utf-8'), edited)

    def test_decide_needs_decisions_or_items(self):
        for bad in ({}, {'decisions': [], 'items': []}, {'items': 'x'}, {'items': [tool()], 'decisions': 'x'}):
            with self.assertRaises(p.InputError, msg=repr(bad)):
                self.decide(bad)
        self.assertEqual(self.snapshot(), {})

    def test_known_items_match_links_and_whole_names_only(self):
        self.publish(tool('Orca', 'https://github.com/acme/orca'), tool('Zed', 'https://example.org/zed'),
                     tool('Deep Search Kit', None, decision=said('decline')))
        ledger = p.read_ledger(self.ledger_path)

        def names(text):
            return [row['name'] for row in p.known_items(text, ledger)]

        self.assertEqual(names('try Orca today'), ['Orca'])
        self.assertEqual(names('orcas and Orcadian'), [])
        self.assertEqual(names('see https://github.com/other/orca'), [])
        self.assertEqual(names('see github.com/Acme/Orca/tree/main'), ['Orca'])
        self.assertEqual(names('acme/orca'), ['Orca'])
        self.assertEqual(names('Zed is fast'), [])
        self.assertEqual(names('https://example.org/zed'), ['Zed'])
        self.assertEqual(names('DEEP SEARCH\nKIT and orca'), ['Orca', 'Deep Search Kit'])

    def test_known_items_cap_keeps_decided_rows_first(self):
        items = [tool(f'Widget{i:02}', None, source_id=None) for i in range(61)]
        items[-1]['decision'] = said('adopt')
        self.decide({'items': items})
        rows = p.known_items(' '.join(item['name'] for item in items), p.read_ledger(self.ledger_path))
        self.assertEqual((len(rows), rows[0]['name']), (60, 'Widget60'))

    def test_known_command_never_prints_the_owners_words(self):
        self.publish(tool(decision=said('decline')), tool('Rival', None, job='Code Review', source_id=OTHER))
        self.decide({'items': [tool(decision=said('adopt', 'other private words'))]})
        before = self.snapshot()
        with mock.patch.object(p, 'MediaAdapter', side_effect=AssertionError('no retrieval')):
            code, out, _ = self.run_main('--known', 'code review')
            self.assertEqual(code, 0)
            data = json.loads(out)
            self.assertEqual([row['name'] for row in data['items']], ['Acme Tool', 'Rival'])
            self.assertEqual(data['items'][0]['decision']['choice'], 'adopt')
            for hidden in ('private words', '"said"', 'history'):
                self.assertNotIn(hidden, out)
            code, out, _ = self.run_main('--known', 'is Rival any good for code review?')
        self.assertEqual([row['name'] for row in json.loads(out)['items']], ['Rival'])
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(sorted(path.name for path in (self.root / 'work').iterdir()), ['config.json'])

    def test_known_is_exclusive_with_the_other_modes(self):
        for other in (['--publish', 'x.json'], ['--preview'], ['--decide', 'x.json'], ['--reopen', SID]):
            with contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit):
                p.main(['--known', 'x', *other])
            self.assertRegex(err.getvalue(), r'error: .*--known.*(mutually exclusive|cannot be combined)')

    def test_decide_builds_no_prior_note_index(self):
        self.publish()
        (self.vault / 'inbox.md').write_text(p.HEADER + '\n', encoding='utf-8')
        request = self.root / 'decisions.json'
        request.write_text(json.dumps({'items': [tool()]}))
        with mock.patch.object(p, 'prior_note_summary', side_effect=AssertionError('unused index')):
            code, out, _ = self.run_main('--decide', str(request))
        self.assertEqual((code, json.loads(out)),
                         (0, {'mode': 'decided', 'decisions_recorded': 0, 'items_recorded': 1}))

    def test_preparation_lists_known_items_and_stops_on_a_damaged_ledger(self):
        self.decide({'items': [tool(source_id=None, decision=said('decline'))]})
        work = self.config()
        model = self.root / 'model'
        model.mkdir()
        for name in ('config.json', 'weights.npz'):
            (model / name).write_text('{}')
        (work / 'config.json').write_text(json.dumps({'vault': str(self.vault), 'model': str(model)}))
        (self.vault / 'inbox.md').write_text(p.HEADER + '\n', encoding='utf-8')
        state = p.new_cache()
        new = p.initial_entry({'source_id': 'instagram-CURRENT', 'saved_at': '2026-01-01T09:00:00+00:00',
                               'original_url': 'https://www.instagram.com/reel/CURRENT/'})
        p.save_entry(state, p.apply_result(new, {'kind': 'ready', 'assets': {'caption': 'try ' + REPO}}, 'run1'))
        p.write_cache(work / 'url-cache.json', state)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(p.main(['--work-dir', str(work)]), 0)
        entry, = json.loads(out.getvalue())['pending_notes']
        self.assertEqual([row['name'] for row in entry['known_items']], ['Acme Tool'])
        self.ledger_path.write_text('{', encoding='utf-8')
        with contextlib.redirect_stderr(io.StringIO()) as err, \
                mock.patch.object(p, 'run_batch', side_effect=AssertionError('no retrieval')):
            self.assertEqual(p.main(['--work-dir', str(work)]), 2)
        self.assertIn('ledger.json', err.getvalue())


if __name__ == '__main__':
    unittest.main()
