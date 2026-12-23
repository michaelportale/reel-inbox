"""Offline contracts for carousel slide evidence."""
import hashlib
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

import process as p
from tests.test_visual_text import fixture_visual_command


class SlideEvidenceTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.work = Path(scratch.name).resolve()
        self.run_dir = self.work / 'assets' / 'instagram-A' / 'run'
        self.run_dir.mkdir(parents=True)
        self.helper = self.work / 'vision-ocr'
        self.helper.touch(mode=0o700)

    def read(self, positions, text=None):
        """Run OCR over one synthetic image per position and return its receipt."""
        frames = []
        for index, position in enumerate(positions):
            image = self.run_dir / f'slide-{index:02d}.jpg'
            image.write_bytes(f'fixture image {index}'.encode())
            frames.append({**position, 'path': str(image)})

        def worker(cmd, **kwargs):
            result = fixture_visual_command(cmd)
            if text:
                report = json.loads(result.stdout)
                for row, frame in zip(report['frames'], frames):
                    if frame.get('slide') == 2:
                        row['lines'] = [{'text': text, 'confidence': 0.9}]
                result.stdout = json.dumps(report)
            return result

        with patch('process.bounded_run', side_effect=worker):
            ocr = p.read_frames(frames, self.run_dir, time.monotonic() + 60, '', {}, self.helper, [])
        return {'frames': frames, 'ocr': str(ocr), 'ocr_sha256': hashlib.sha256(ocr.read_bytes()).hexdigest()}

    def verify(self, assets):
        p.verify_visual_evidence(assets, 'instagram-A', self.work)

    def test_position_is_exactly_one_of_seconds_or_slide(self):
        self.assertEqual(p.frame_position({'slide': 3, 'path': 'x'}), {'slide': 3})
        self.assertEqual(p.frame_position({'seconds': 0, 'path': 'x'}), {'seconds': 0})
        for frame in ({}, {'slide': 1, 'seconds': 1}, {'slide': 0}, {'slide': 21}, {'slide': True},
                      {'slide': 1.0}, {'seconds': -1}, {'seconds': True}, {'seconds': float('nan')},
                      {'seconds': float('inf')}, {'seconds': '1'}):
            with self.subTest(frame=frame), self.assertRaises(ValueError):
                p.frame_position(frame)

    def test_slides_are_read_and_verified(self):
        assets = self.read([{'slide': 1}, {'slide': 2}, {'slide': 4}])
        report = json.loads(Path(assets['ocr']).read_text())
        self.assertEqual([row['slide'] for row in report['frames']], [1, 2, 4])
        self.assertFalse(any('seconds' in row for row in report['frames']))
        self.verify(assets)

    def test_changed_slide_image_or_number_is_rejected(self):
        assets = self.read([{'slide': 1}, {'slide': 2}])
        image = Path(assets['frames'][0]['path'])
        original = image.read_bytes()
        image.write_bytes(b'altered image')
        with self.assertRaises(p.InputError):
            self.verify(assets)
        image.write_bytes(original)
        self.verify(assets)
        assets['frames'][1]['slide'] = 3
        with self.assertRaises(p.InputError):
            self.verify(assets)
        for slides in ((2, 1), (2, 2)):
            with self.subTest(slides=slides), self.assertRaises(p.InputError):
                self.verify(self.read([{'slide': n} for n in slides]))

    def test_slides_and_seconds_cannot_share_a_report(self):
        for positions in ([{'slide': 1}, {'seconds': 2}], [{'seconds': 0}, {'slide': 2}]):
            with self.subTest(positions=positions), self.assertRaises(p.InputError):
                self.verify(self.read(positions))

    def test_link_on_a_slide_cites_its_slide(self):
        assets = self.read([{'slide': 1}, {'slide': 2}], text='github.com/example/tool')
        report = json.loads(Path(assets['ocr']).read_text())
        repo, = (c for c in report['candidates'] if c['kind'] == 'github_repo')
        self.assertEqual(repo['evidence'], [{'source': 'ocr', 'slide': 2, 'line': 1}])


if __name__ == '__main__':
    unittest.main()
