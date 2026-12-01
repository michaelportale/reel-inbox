"""Offline contracts for time-aligned frame selection and local OCR."""
import json
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

import process as p


def install_stub_vision(work):
    helper = work / 'bin' / 'vision-ocr'
    helper.parent.mkdir()
    helper.touch(mode=0o700)


def fixture_visual_command(cmd):
    if cmd[0] == 'ffmpeg':
        if cmd[-1] == '-':
            return subprocess.CompletedProcess(cmd, 0, '', '')
        Path(cmd[-1]).write_bytes(b'fixture frame')
        second = cmd[cmd.index('-ss') + 1]
        return subprocess.CompletedProcess(cmd, 0, '', f'[Parsed_showinfo_1 @ 0xa] n: 0 pts: 0 pts_time:{second} fmt:rgb')
    if Path(cmd[0]).name == 'vision-ocr':
        payload = {'engine': 'Apple Vision', 'revision': 3, 'settings': p.VISION_SETTINGS,
                   'frames': [{'image': Path(f).name, 'lines': []} for f in cmd[1:]]}
        return subprocess.CompletedProcess(cmd, 0, json.dumps(payload), '')


class VisualTextTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.media = self.root / 'media.mp4'
        self.media.write_bytes(b'media')
        self.helper = self.root / 'vision-ocr'
        self.helper.touch(mode=0o700)
        self.deadline = time.monotonic() + 60
        self.calls = []

    def fake_worker(self, cmd, **kwargs):
        self.calls.append((cmd, kwargs))
        if cmd[-1] == '-':
            return subprocess.CompletedProcess(cmd, 0, '', '')
        if cmd[0] == 'ffmpeg':
            # The first decoded frame follows the requested seek on a VFR source.
            actual = float(cmd[cmd.index('-ss') + 1]) + 0.033
            Path(cmd[-1]).write_bytes(b'fixture frame')
            return subprocess.CompletedProcess(cmd, 0, '', f'[Parsed_showinfo_1 @ 0x123] n:   0 pts: 33 pts_time:{actual:.3f} fmt:yuv420p')
        data = {'engine': 'Apple Vision', 'revision': 3, 'settings': {'recognition_level': 'accurate',
                'languages': ['en-US'], 'language_correction': False},
                'frames': [{'image': Path(f).name, 'lines': [{'text': 'Hello', 'confidence': 0.97}]} for f in cmd[1:]]}
        return subprocess.CompletedProcess(cmd, 0, json.dumps(data), '')

    def prepare(self):
        return p.prepare_visual_text(self.media, self.root, 8, self.deadline, '', {'segments': []}, self.helper)

    def test_scene_cap_spacing_and_full_duration_coverage(self):
        crowded = [n / 100 for n in range(400)] + list(range(5, 600))
        chosen = p.visual_sample_times(600, crowded)
        self.assertLessEqual(len(chosen), 24)
        self.assertEqual(chosen, sorted(chosen))
        self.assertTrue(all(b - a >= 0.75 for a, b in zip(chosen, chosen[1:])))
        self.assertTrue(any(t >= 525 for t in chosen))
        self.assertEqual(p.visual_sample_times(8, []), list(range(8)))
        self.assertEqual(p.visual_sample_times(0.4, []), [0])

    def test_no_cuts_fallback_checked_pts_hash_and_shared_budget(self):
        with patch('process.bounded_run', side_effect=self.fake_worker):
            frames, path = self.prepare()
        data = json.loads(path.read_text())
        self.assertEqual(len(frames), 8)
        self.assertEqual(frames[2]['seconds'], 2.033)
        self.assertEqual(data['frames'][2]['seconds'], 2.033)
        self.assertEqual(data['frames'][2]['image_sha256'], p.hashlib.sha256(b'fixture frame').hexdigest())
        self.assertEqual(data['frames'][2]['lines'], [{'text':'Hello', 'confidence':0.97}])
        self.assertEqual(data['revision'], 3)
        self.assertFalse(data['settings']['language_correction'])
        for cmd, kwargs in self.calls:
            if cmd[0] == 'ffmpeg':
                self.assertEqual(cmd[cmd.index('-protocol_whitelist') + 1], 'file')
                self.assertEqual(cmd[cmd.index('-format_whitelist') + 1], 'mov,matroska,webm')
            self.assertEqual(kwargs['directory'], self.root)
            self.assertEqual(kwargs['deadline'], self.deadline)

    def test_malformed_worker_cannot_publish_then_local_retry_repairs(self):
        def invalid(cmd, **kw):
            if cmd[0] == str(self.helper):
                return subprocess.CompletedProcess(cmd, 0, '{', '')
            return self.fake_worker(cmd, **kw)
        target = self.root / 'ocr.json'
        target.write_text('{incomplete')
        with patch('process.bounded_run', side_effect=invalid), self.assertRaises(p.InputError):
            self.prepare()
        self.assertEqual(target.read_text(), '{incomplete')
        with patch('process.bounded_run', side_effect=self.fake_worker):
            self.prepare()
        self.assertEqual(len(json.loads(target.read_text())['frames']), 8)

    def test_expired_source_and_derived_size_never_yield_ocr(self):
        for kind in ['source-time-limit', 'derived-json-limit', 'source-disk-limit']:
            with self.subTest(kind=kind):
                f = self.root / ('other.json' if kind=='derived-json-limit' else 'other.bin')
                with f.open('wb') as stream:
                    stream.truncate({'source-time-limit':0,'derived-json-limit':10*1024**2,
                                     'source-disk-limit':250*1024**2}[kind])
                self.deadline = time.monotonic() + (-1 if kind=='source-time-limit' else 60)
                with patch('process.bounded_run', side_effect=self.fake_worker), self.assertRaises(p.BudgetExceeded) as e:
                    self.prepare()
                self.assertEqual(e.exception.kind, kind)
                self.assertFalse((self.root/'ocr.json').exists())
                f.unlink()

    def test_missing_or_broken_helper_keeps_source_queued(self):
        adapter = p.PublicInstagramAdapter(self.root, self.root / 'model', 'new')
        capture = {'source_id':'instagram-A', 'retrieval_url':'https://instagram.com/reel/A/'}
        with patch.object(adapter, '_metadata', return_value={'id':'A'}), patch('process.bounded_run', side_effect=AssertionError('no download')):
            self.assertEqual(adapter.prepare(capture)['kind'], 'local-ocr-setup-error')
        def invalid(cmd, **kw):
            if cmd[0] == str(self.helper):
                raise OSError('Bad executable format')
            return self.fake_worker(cmd, **kw)
        with patch('process.bounded_run', side_effect=invalid), self.assertRaises(p.VisionSetupError):
            self.prepare()

    def test_ocr_receipt_fails_closed_on_bad_json_or_changed_frame(self):
        sid = 'instagram-A'
        work = self.root
        adapter = p.PublicInstagramAdapter(work, work, 'no-network')
        receipt = work / 'assets' / sid / 'prepared.json'
        run = receipt.parent / 'first'
        run.mkdir(parents=True)
        with patch('process.bounded_run', side_effect=self.fake_worker):
            frames, ocr = p.prepare_visual_text(self.media, run, 1, self.deadline, '', {}, self.helper)
        data = {'kind':'partial','source_id':sid,'assets':{'frames':frames,'ocr':str(ocr),
                                                           'ocr_sha256':p.hashlib.sha256(ocr.read_bytes()).hexdigest()}}
        receipt.write_text(json.dumps(data))
        self.assertEqual(adapter.prepare({'source_id':sid}), data)
        valid = ocr.read_bytes()
        ocr.write_text('{')
        self.assertEqual(adapter.prepare({'source_id':sid})['kind'], 'local-assets-unavailable')
        ocr.write_bytes(valid)
        Path(frames[0]['path']).write_bytes(b'changed')
        self.assertEqual(adapter.prepare({'source_id':sid})['kind'], 'local-assets-unavailable')

    def test_ocr_worker_reports_per_frame_gaps_and_all_error_is_deferred(self):
        def with_gap(cmd, **kw):
            result = self.fake_worker(cmd, **kw)
            if cmd[0] == str(self.helper):
                raw = json.loads(result.stdout)
                for i, row in enumerate(raw['frames']):
                    row['lines'] = []
                    if i or all_errors:
                        row['error'] = 'Vision could not read this image.'
                result.stdout = json.dumps(raw)
            return result
        for all_errors in (False, True):
            with patch('process.bounded_run', side_effect=with_gap):
                if all_errors:
                    with self.assertRaises(p.VisionSetupError):
                        self.prepare()
                else:
                    self.prepare()
            frames = json.loads((self.root / 'ocr.json').read_text())['frames']
            self.assertIn('error', frames[-1])
            self.assertIn('error' if all_errors else 'gap', frames[0])

    def test_explicit_reopen_prepares_new_ocr_from_legacy_receipt(self):
        sid = 'instagram-A'
        receipt = self.root / 'assets' / sid / 'prepared.json'
        receipt.parent.mkdir(parents=True)
        transcript = receipt.parent / 'old-transcript.json'
        transcript.write_text('{"text":"legacy","segments":[]}')
        receipt.write_text(json.dumps({'kind':'ready','source_id':sid,'assets':{'transcript':str(transcript)}}))
        adapter = p.PublicInstagramAdapter(self.root, self.root, 'second')
        capture = {'source_id': sid, 'retrieval_url': 'https://instagram.com/reel/A/'}
        with patch('process.bounded_run', side_effect=AssertionError('legacy must be reusable offline')):
            self.assertNotIn('ocr', adapter.prepare(capture)['assets'])
        install_stub_vision(self.root)
        def command(cmd, **kwargs):
            if '--load-info-json' in cmd:
                Path(cmd[-1]).with_name('media.mp4').write_bytes(b'fresh media')
            if cmd[0] == 'ffprobe':
                return subprocess.CompletedProcess(cmd, 0, '{"format":{"duration":1},"streams":[]}', '')
            return fixture_visual_command(cmd) or subprocess.CompletedProcess(cmd, 0, '', '')
        with patch.object(adapter, '_metadata', return_value={'id':'A'}), patch('process.bounded_run', side_effect=command):
            result = adapter.prepare({**capture, 'refresh_requested':True})
        self.assertEqual(result['kind'], 'partial')
        self.assertTrue(Path(result['assets']['ocr']).is_file())
        self.assertEqual(json.loads(receipt.read_text()), result)
        self.assertEqual(json.loads(transcript.read_text())['text'], 'legacy')

    def test_cli_interrupted_pending_ocr_cannot_surface_or_publish_tampered_evidence(self):
        import contextlib
        import io
        sid = 'instagram-A'
        vault = self.root / 'vault'
        notes = vault / 'notes'
        notes.mkdir(parents=True)
        (vault / 'inbox.md').write_text(p.HEADER + '\n')
        model = self.root / 'model'
        model.mkdir()
        (model/'config.json').write_text('{}')
        (model/'weights.npz').touch()
        (self.root/'config.json').write_text(json.dumps({'vault':str(vault),'model':str(model)}))
        run = self.root / 'assets' / sid / 'prep'
        run.mkdir(parents=True)
        with patch('process.bounded_run', side_effect=self.fake_worker):
            frames, ocr = p.prepare_visual_text(self.media, run, 1, self.deadline, '', {}, self.helper)
        good_ocr = ocr.read_bytes()
        assets = {'frames':frames, 'ocr':str(ocr), 'ocr_sha256':p.hashlib.sha256(good_ocr).hexdigest()}
        capture = {'source_id':sid,'original_url':'https://instagram.com/reel/A/','saved_at':'2026-10-15T00:00:00Z'}
        cache = p.new_cache()
        p.save_entry(cache, p.apply_result(p.initial_entry(capture), {'kind':'ready','assets':assets}, 'prep'))
        p.write_cache(self.root/'url-cache.json', cache)
        bundle = {'notes':[{'source_id':sid,'preparation_run_id':'prep','expected_sha256':None,
                            'title':'A','claim':'claim','verdict':'test','artifacts':'fixture','next_action':'review'}],
                  'digest':[],'digest_expected_sha256':None}
        review = self.root/'bundle.json'
        review.write_text(json.dumps(bundle))
        other = self.root/'other.json'
        other.write_text(json.dumps({**bundle,'notes':[]}))
        jpg = Path(frames[0]['path'])
        good_jpg = jpg.read_bytes()
        for corruption in ('missing', 'malformed', 'rewritten', 'frame'):
            with self.subTest(corruption=corruption):
                if corruption == 'missing':
                    ocr.unlink()
                elif corruption == 'malformed':
                    ocr.write_text('{')
                elif corruption == 'rewritten':
                    ocr.write_bytes(good_ocr.replace(b'Hello',b'Other'))
                else:
                    jpg.write_bytes(b'altered frame')
                out = io.StringIO()
                with contextlib.redirect_stdout(out), patch('process.bounded_run', side_effect=AssertionError('no retrieval')):
                    self.assertEqual(p.main(['--work-dir',str(self.root)]),0)
                manifest = json.loads(out.getvalue())
                self.assertEqual(manifest['pending_notes'], [])
                self.assertEqual(manifest['unavailable_evidence'][0]['source_id'], sid)
                self.assertIn('--reopen instagram-A', manifest['unavailable_evidence'][0]['message'])
                errors = io.StringIO()
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(errors):
                    self.assertEqual(p.main(['--work-dir',str(self.root),'--publish',str(review)]),2)
                self.assertIn('--reopen instagram-A', errors.getvalue())
                self.assertFalse(list(notes.iterdir()))
                self.assertFalse((vault/'digest.md').exists())
                ocr.write_bytes(good_ocr)
                jpg.write_bytes(good_jpg)
        # A fresh healthy source must still return triage evidence alongside the damaged one.
        ocr.unlink()
        (vault/'inbox.md').write_text(p.HEADER + '\n2026-10-15T09:00:00-04:00 | https://instagram.com/reel/B/\n')
        healthy = {'kind':'ready','assets':{'caption':'Healthy evidence'}}
        out = io.StringIO()
        with patch.object(p.MediaAdapter, 'prepare', return_value=healthy) as prepare, contextlib.redirect_stdout(out):
            self.assertEqual(p.main(['--work-dir', str(self.root)]),0)
        self.assertEqual([call.args[0]['source_id'] for call in prepare.call_args_list], ['instagram-B'])
        mixed = json.loads(out.getvalue())
        self.assertEqual([n['source_id'] for n in mixed['pending_notes']], ['instagram-B'])
        self.assertEqual([n['source_id'] for n in mixed['unavailable_evidence']], ['instagram-A'])
        self.assertNotIn(str(ocr), out.getvalue())
        self.assertEqual(mixed['summary']['cached_pending_notes'], 2)
        self.assertEqual(mixed['summary']['pending_notes'], 1)
        self.assertEqual(mixed['summary']['unavailable_pending_notes'], 1)
        retained = p.entries_by_source(p.read_cache(self.root/'url-cache.json'))[sid]
        self.assertFalse(retained['processed'])
        self.assertEqual(retained['assets'], assets)
        # A digest-only publication does not touch unrelated pending evidence.
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(p.main(['--work-dir',str(self.root),'--publish',str(other)]),0)
