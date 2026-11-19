"""The committed example is exactly what the publisher writes for the synthetic fixture."""
from datetime import datetime
import json
import os
from pathlib import Path
import tempfile
import unittest

import process as p

EXAMPLES = Path(__file__).resolve().parent.parent / 'examples'


def render() -> dict:
    fixture = json.loads((EXAMPLES / 'fixture.json').read_text(encoding='utf-8'))
    cache = p.new_cache()
    p.save_entry(cache, fixture['entry'])
    with tempfile.TemporaryDirectory() as td:
        vault = Path(td)
        (vault / 'notes').mkdir()
        p.publish_bundle(fixture['bundle'], vault, cache, datetime.fromisoformat(fixture['now']))
        return {'example-note.md': (vault / 'notes' / 'instagram-EXAMPLE.md').read_text(encoding='utf-8'),
                'example-digest.md': (vault / 'digest.md').read_text(encoding='utf-8')}


class ExampleTests(unittest.TestCase):
    def test_committed_example_matches_publisher_output(self):
        for name, text in render().items():
            if os.environ.get('UPDATE_EXAMPLES') == '1':
                (EXAMPLES / name).write_text(text, encoding='utf-8')
            self.assertEqual((EXAMPLES / name).read_text(encoding='utf-8'), text, name)

    def test_example_note_passes_the_note_validator(self):
        note = p.parse_note((EXAMPLES / 'example-note.md').read_text(encoding='utf-8'))
        self.assertEqual(note['metadata']['source_id'], 'instagram-EXAMPLE')
        self.assertEqual(note['metadata']['digest_weeks'], ['2026-W02'])


if __name__ == '__main__':
    unittest.main()
