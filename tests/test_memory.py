"""Prior-note matching uses local synthetic evidence and never retrieves a URL."""
import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest

import process as p
from test_process import cache, note_text


class PriorNoteTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.notes = self.root / 'notes'
        self.notes.mkdir()
        self.work = self.root / 'work'
        self.work.mkdir()

    def note(self, code, title, claim='', artifacts='', human='', **fields):
        path = self.notes / f'custom-{code}.md'
        header = note_text(f'instagram-{code}', f'https://instagram.com/reel/{code}/', **fields).split('\n## Claim')[0]
        path.write_text(f'{header}\n# {title}\n\n## Claim\n{claim}\n\n## Artifacts and evidence\n{artifacts}'
                        f'\n\n## Next action\nLeave unchanged.\n\n## Human notes\n{human}\n')
        return path

    def index(self):
        notes = []
        p.reconcile_notes(self.notes, cache(), prior_index=notes)
        return notes

    def matches(self, text='', assets=None):
        entry = {'source_id': 'instagram-CURRENT', 'outcome': 'ready', 'assets': {'caption': text, **(assets or {})}}
        return p.related_prior_notes(entry, self.index(), self.work)

    def test_exact_repo_and_url_outrank_keywords_and_exclude_self(self):
        self.note('CURRENT', 'Overlap', artifacts='https://example.org/ingredient')
        self.note('Topic', 'Ingredient labeling', 'Ingredient labeling and test panels.')
        self.note('Repo', 'Useful package', artifacts='https://github.com/Acme/Toolkit/blob/main/README.md')
        self.note('Link', 'Study', artifacts='[Paper](https://example.org/ingredient?utm_campaign=old)')
        matches = self.matches('Acme/toolkit, https://example.org/ingredient, ingredient labeling')
        self.assertEqual({m['source_id'] for m in matches[:2]}, {'instagram-Repo', 'instagram-Link'})
        self.assertEqual(matches[2]['source_id'], 'instagram-Topic')
        self.assertEqual(len(matches), 3)
        self.assertTrue(all('human_notes' not in m for m in matches))

    def test_prior_canonical_repo_identifies_unmarked_lowercase_reference_in_prose(self):
        self.note('A', 'Earlier package', artifacts='https://github.com/acme/toolkit')
        match, = self.matches('They prefer acme/toolkit alongside another package.')
        self.assertEqual(match['source_id'], 'instagram-A')

    def test_stable_cap_and_excerpt_size_and_no_mutation(self):
        for i in reversed(range(7)):
            self.note(f'X{i}', 'A' * 500, 'relevant ' * 450, 'acme/repo', 'human ' * 500, review='keep')
        before = {p: p.read_bytes() for p in self.notes.iterdir()}
        matches = self.matches('acme/repo')
        self.assertEqual([m['source_id'] for m in matches], [f'instagram-X{i}' for i in range(5)])
        self.assertTrue(all(len(m['claim']) < 400 and len(m['human_notes']) < 400 and len(m['title']) < 200
                            and m['review'] == 'keep' for m in matches))
        self.assertEqual(before, {p: p.read_bytes() for p in self.notes.iterdir()})

    def test_private_urls_paths_and_generic_boilerplate_never_create_matches(self):
        secret = 'private-placeholder'
        self.note('Private', 'Private package', f'Link https://alice:{secret}@example.com/widget',
                  f'[One](https://example.net/watch?id={secret}) [Two](https://alice:{secret}@example.org/package) '
                  f'[File](</Users/test/{secret}/transcript.json>) https://localhost/page acme/pkg')
        self.assertEqual(self.matches('The creator shows a video about this new tool and GitHub project.'), [])
        self.assertEqual(self.matches('https://example.net/watch?id=other https://example.org/package'), [])
        match, = self.matches('acme/pkg')
        self.assertNotIn(secret, json.dumps(match))
        self.assertNotIn('localhost', json.dumps(match))

    def test_nested_url_punctuation_does_not_expose_signed_queries(self):
        self.assertEqual(p.memory_excerpt('See https://example.org/study(a)?signature=private-value', 300), 'See')
        self.assertEqual(p.artifact_references('[Study](https://example.org/study(a))'),
                         {'https://example.org/study(a)'})
        self.assertEqual(p.artifact_references('https://[::1]/page?token=private-value'), set())
        self.assertEqual(p.artifact_references('5 grams/day. Run scripts/worker.py.'), set())

    def test_units_and_slash_delimited_prose_never_disclose_an_unrelated_prior_note(self):
        vocabulary = 'mg/day CI/CD and/or vitamin/mineral input/output [[notes/instagram-old]]'
        self.note('Folate', 'Folate', 'Folate intake measured in mg/day.', vocabulary, 'private human decision')
        self.assertEqual(self.matches('Caffeine intake measured in mg/day.'), [])
        self.assertEqual(p.artifact_references(vocabulary), set())
        self.assertEqual(p.artifact_references('08/sc 83/100 63/180 83/300'), set())
        self.assertEqual(p.artifact_references('https://github.com/08/sc'), {'https://github.com/08/sc'})
        self.assertEqual(p.artifact_references('https://github.com/ci/cd'), {'https://github.com/ci/cd'})

    def test_transcript_evidence_is_confined_including_legacy_paths(self):
        self.note('A', 'Rare tool', artifacts='acme/rarity')
        sid = 'instagram-CURRENT'
        outside = self.root / 'transcript.json'
        outside.write_text('{"text":"acme/rarity"}')
        batch = self.work / 'assets' / sid / 'run1'
        batch.mkdir(parents=True)
        t = batch / 'transcript.json'
        t.symlink_to(outside)
        self.assertEqual(self.matches(assets={'transcript': str(t)}), [])
        self.assertEqual(self.matches(assets={'transcript': str(outside)}), [])
        t.unlink()
        t.write_bytes(outside.read_bytes())
        self.assertEqual(len(self.matches(assets={'transcript': str(t)})), 1)
        legacy = self.work / 'extraction' / '20261015-183335' / 'CURRENT' / 'transcript-large-v3-turbo.json'
        legacy.parent.mkdir(parents=True)
        legacy.write_bytes(outside.read_bytes())
        self.assertEqual(len(self.matches(assets={'transcript': str(legacy)})), 1)

    def test_timestamped_ocr_lines_can_find_repeated_repository_without_a_transcript(self):
        self.note('A', 'Prior', artifacts='https://github.com/Acme/toolkit')
        directory = self.work / 'assets' / 'instagram-CURRENT' / 'current-run'
        directory.mkdir(parents=True)
        ocr = directory / 'ocr.json'
        ocr.write_text(json.dumps({'frames': [{'seconds': 3.2, 'lines': [{'text': 'github.com/acme/toolkit'}]}]}))
        match, = self.matches(assets={'ocr': str(ocr)})
        self.assertEqual(match['source_id'], 'instagram-A')
        ocr.write_text('{"frames":')
        self.assertEqual(self.matches(assets={'ocr': str(ocr)}), [])
        ocr.write_text('{"frames":[{"lines":"acme/toolkit"}]}')
        self.assertEqual(self.matches(assets={'ocr': str(ocr)}), [])

    def test_full_note_bodies_do_not_enter_index_output_or_affect_relevance(self):
        self.note('A', 'A nutrition claim', artifacts='acme/example',
                  human='A hidden topic is acme/private-tool', custom='my-custom-value')
        self.assertEqual(self.matches('acme/private-tool'), [])
        match, = self.matches('acme/example')
        self.assertNotIn('custom', match)
        self.assertNotIn('Leave unchanged.', json.dumps(match))
        self.assertEqual(match['filename'], 'custom-A.md')
        self.assertEqual(match['references'], ['https://github.com/acme/example'])

    def test_source_note_symlinks_fail_closed(self):
        path = self.note('A', 'private')
        target = self.root / 'private.md'
        path.rename(target)
        path.symlink_to(target)
        with self.assertRaises(p.InputError):
            self.index()

    def test_manifest_names_the_configured_agent_provider(self):
        inbox = self.root / 'inbox.md'
        inbox.write_text(p.HEADER + '\n')
        model = self.root / 'model'
        model.mkdir()
        for name in ('config.json', 'weights.npz'):
            (model / name).touch()
        base = {'vault': str(self.root), 'model': str(model)}
        for extra, expected in [({'agent_provider': 'Anthropic'}, 'sent to Anthropic'),
                                ({}, "reviewing agent's provider")]:
            (self.work / 'config.json').write_text(json.dumps({**base, **extra}))
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(p.main(['--work-dir', str(self.work)]), 0)
            limitations = ' '.join(json.loads(out.getvalue())['limitations'])
            self.assertIn(expected, limitations)
            self.assertNotIn('OpenAI', limitations)
        (self.work / 'config.json').write_text(json.dumps({**base, 'agent_provider': ''}))
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(p.main(['--work-dir', str(self.work)]), 2)

    def test_live_pending_evidence_only_no_prior_data_in_cache_or_preview(self):
        self.note('Prior', 'Skin label test', artifacts='acme/test-kit', human='private comment for triage')
        inbox = self.root / 'inbox.md'
        inbox.write_text(p.HEADER + '\n')
        model = self.root / 'model'
        model.mkdir()
        for key in ('config.json', 'weights.npz'):
            (model / key).touch()
        (self.work / 'config.json').write_text(json.dumps({'vault': str(self.root), 'model': str(model)}))
        state = cache()
        new = p.initial_entry({'source_id': 'instagram-CURRENT', 'saved_at': '2026-10-01T09:00:00-04:00',
                               'original_url': 'https://instagram.com/reel/CURRENT/'})
        p.save_entry(state, p.apply_result(new, {'kind': 'ready', 'assets': {'caption': 'acme/test-kit'}}, 'run1'))
        p.write_cache(self.work / 'url-cache.json', state)
        for flags in ([], ['--preview', '--inbox', str(inbox), '--notes', str(self.notes)]):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(p.main(['--work-dir', str(self.work), *flags]), 0)
            data = json.loads(out.getvalue())
            if flags:
                self.assertNotIn('private comment', out.getvalue())
                self.assertNotIn('related_prior_notes', out.getvalue())
            else:
                match, = data['pending_notes'][0]['related_prior_notes']
                self.assertEqual(match['human_notes'], 'private comment for triage')
                self.assertIn('prior-note', ' '.join(data['limitations']).lower())
            self.assertNotIn('private comment', (self.work / 'url-cache.json').read_text())
