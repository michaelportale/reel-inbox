"""Offline contracts for time-aligned frame selection and local OCR."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import process as p


def install_stub_vision(work):
    helper = work / 'bin' / 'vision-ocr'
    helper.parent.mkdir()
    helper.touch(mode=0o700)


def write_scan_image(cmd):
    """The closer text scan's pass, reduced to one image."""
    Path(cmd[-1] % 1).write_bytes(b'fixture scan frame')
    return subprocess.CompletedProcess(cmd, 0, '', '[Parsed_showinfo_2 @ 0xb] n: 0 pts: 0 pts_time:0 fmt:rgb')


def fixture_visual_command(cmd):
    if cmd[0] == 'ffmpeg':
        if cmd[-1] == '-':
            return subprocess.CompletedProcess(cmd, 0, '', '')
        if '%' in cmd[-1]:
            return write_scan_image(cmd)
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
        if '%' in cmd[-1]:
            return write_scan_image(cmd)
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
                            'title':'A','claim':'claim','verdict':'test','artifacts':'fixture','next_action':'review'}]}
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
        # A publication with no notes does not touch unrelated pending evidence.
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(p.main(['--work-dir',str(self.root),'--publish',str(other)]),0)


def cards(count, per_card=2, words=5):
    """One set of words per scan frame: each card is on screen for per_card frames."""
    return [{f'card{chr(97 + card)}{chr(97 + n) * 3}' for n in range(words)}
            for card in range(count) for _ in range(per_card)]


def words(prefix, count):
    return {f'{prefix}{n}' for n in range(count)}


class ScanSelectionTests(unittest.TestCase):
    def test_scan_times_are_one_per_second_and_capped(self):
        self.assertEqual(len(p.scan_times(30.0)), 30)
        self.assertEqual(p.scan_times(30.0)[:3], [0, 1, 2])
        self.assertEqual(len(p.scan_times(600.0)), 180)
        self.assertAlmostEqual(p.scan_times(600.0)[1], 600 / 180)
        self.assertLess(p.scan_times(600.0)[-1], 600)
        self.assertEqual(p.scan_times(1.5), [0, 0.75])
        self.assertEqual(p.scan_times(0.4), [0])

    def test_static_text_adds_no_frames(self):
        screen = {'title', 'subscribe', 'follow', 'today'}
        self.assertEqual(p.frames_worth_adding([screen], [screen] * 20), [])

    def test_fast_list_adds_a_frame_per_new_card(self):
        scan = cards(12)
        base = [scan[0], scan[2], scan[4]]
        self.assertEqual(p.frames_worth_adding(base, scan), [6, 8, 10, 12, 14, 16, 18, 20, 22])

    def test_word_seen_in_one_frame_is_ignored(self):
        noise = {'qwer', 'asdf', 'zxcv', 'uiop'}
        self.assertEqual(p.frames_worth_adding([], [set(), noise, set()]), [])
        self.assertEqual(p.frames_worth_adding([], [noise, set(), noise]), [])
        self.assertEqual(p.frames_worth_adding([], [noise]), [])
        self.assertEqual(p.frames_worth_adding([], []), [])
        self.assertEqual(p.frames_worth_adding([], [noise, noise]), [0])

    def test_richest_frames_win_the_limit_and_three_new_words_are_not_enough(self):
        few = {'alfa', 'bravo', 'delta'}
        self.assertEqual(p.frames_worth_adding([], [few, few]), [])
        small, large = {'aaaa', 'bbbb', 'cccc', 'dddd'}, {f'word{c * 3}' for c in 'efghij'}
        self.assertEqual(p.frames_worth_adding([], [small, small, large, large], limit=1), [2])

    def test_a_whole_card_seen_in_one_frame_is_added(self):
        self.assertEqual(p.frames_worth_adding([], [set(), words('card', 20), set()]), [1])
        self.assertEqual(p.frames_worth_adding([], [set(), words('card', 19), set()]), [])
        self.assertEqual(p.frames_worth_adding([words('card', 1)], [words('card', 20)]), [])

    def test_a_chosen_frame_covers_all_its_own_words(self):
        shared, extra = words('same', 4), words('once', 20)
        # The first frame is chosen for the words its neighbor confirms, and holds the whole card too.
        self.assertEqual(p.frames_worth_adding([], [shared | extra, shared, set(), extra]), [0])

    def test_the_second_pass_does_not_change_what_the_first_picks(self):
        card, other = words('card', 4), words('other', 4)
        # Frame 0 also shows frame 2's words once, which must not stop the first pass picking frame 2.
        self.assertEqual(p.frames_worth_adding([], [card | other, card, other, other]), [0, 2])

    def test_the_limit_holds_across_both_passes(self):
        confirmed = [words(f'pair{n}x', 5) for n in range(20) for _ in range(2)]
        single = [words(f'lone{n}x', 20) for n in range(10)]
        scan = confirmed + [frame for card in single for frame in (card, set())]
        chosen = p.frames_worth_adding([], scan)
        self.assertEqual(len(chosen), 24)
        self.assertEqual(chosen, sorted(chosen))
        self.assertEqual(sum(index < 40 for index in chosen), 20)

    def test_only_confident_words_of_four_or_more_letters_count(self):
        item = {'lines': [{'text': 'The Alpha-Relay: 2026 ok https', 'confidence': 0.5},
                          {'text': 'blurry guess', 'confidence': 0.49}]}
        self.assertEqual(p.confident_words(item), {'alpha', 'relay', 'https'})


class CloserScanTests(unittest.TestCase):
    """The scan only adds frames, and every way it can fail leaves the normal ones."""
    GAP = 'Closer text scan did not finish.'

    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.work = Path(scratch.name).resolve()
        self.run_dir = self.work / 'assets' / 'instagram-A' / 'run'
        self.run_dir.mkdir(parents=True)
        self.media = self.run_dir / 'media.mp4'
        self.media.write_bytes(b'media')
        self.helper = self.work / 'vision-ocr'
        self.helper.touch(mode=0o700)
        self.folder = self.run_dir / 'text-scan'
        # Scan frames: presentation time and the text on screen. Normal frames show nothing.
        self.scan = [(0.0, ''), (1.001, 'alpha bravo delta gamma'), (2.002, 'alpha bravo delta gamma'),
                     (3.003, 'kilo lima mike november'), (4.004, 'kilo lima mike november')]
        self.batches, self.calls = [], []
        self.scan_failure = self.helper_failure = None

    def worker(self, cmd, **kwargs):
        self.calls.append((cmd, kwargs))
        if cmd[-1] == '-':
            return subprocess.CompletedProcess(cmd, 0, '', '')
        if '%' in cmd[-1]:
            if self.scan_failure:
                raise self.scan_failure
            for number in range(1, len(self.scan) + 1):
                Path(cmd[-1] % number).write_bytes(f'scan {number}'.encode())
            log = ''.join(f'[Parsed_showinfo_2 @ 0xb] n: {n} pts: {n} pts_time:{second} fmt:yuv420p\n'
                          for n, (second, _) in enumerate(self.scan))
            return subprocess.CompletedProcess(cmd, 0, '', log)
        if cmd[0] == 'ffmpeg':
            return fixture_visual_command(cmd)
        paths = [Path(name) for name in cmd[1:]]
        self.batches.append(paths)
        scanning = paths[0].parent == self.folder
        if scanning and self.helper_failure:
            return self.helper_failure(cmd)
        rows = []
        for path in paths:
            text = self.scan[int(path.stem.rsplit('-', 1)[1]) - 1][1] if scanning else ''
            rows.append({'image': path.name, 'lines': [{'text': text, 'confidence': 0.9}] if text else []})
        report = {'engine': 'Apple Vision', 'revision': 3, 'settings': p.VISION_SETTINGS, 'frames': rows}
        return subprocess.CompletedProcess(cmd, 0, json.dumps(report), '')

    def prepare(self, duration=8, seconds=60):
        with patch('process.bounded_run', side_effect=self.worker):
            frames, ocr = p.prepare_visual_text(self.media, self.run_dir, duration, time.monotonic() + seconds,
                                                '', {'segments': []}, self.helper)
        return frames, ocr, json.loads(ocr.read_text())

    def verify(self, frames, ocr):
        assets = {'frames': frames, 'ocr': str(ocr), 'ocr_sha256': p.hashlib.sha256(ocr.read_bytes()).hexdigest()}
        p.verify_visual_evidence(assets, 'instagram-A', self.work)

    def assert_normal_only(self, frames, ocr, report):
        self.assertEqual([f['seconds'] for f in frames], list(range(8)))
        self.assertIn(self.GAP, report['gaps'])
        self.assertFalse(self.folder.exists())
        self.assertEqual(sorted(path.name for path in self.run_dir.glob('*.jpg')),
                         [Path(f['path']).name for f in frames])
        self.verify(frames, ocr)

    def test_new_text_is_added_in_time_order_and_verifies(self):
        frames, ocr, report = self.prepare()
        self.assertEqual([f['seconds'] for f in frames], [0, 1, 1.001, 2, 3, 3.003, 4, 5, 6, 7])
        self.assertEqual([row['seconds'] for row in report['frames']], [f['seconds'] for f in frames])
        self.assertEqual([row['image'] for row in report['frames']], [Path(f['path']).name for f in frames])
        self.assertEqual(sorted(path.name for path in self.run_dir.glob('*.jpg')),
                         sorted(Path(f['path']).name for f in frames))
        self.assertEqual(report['frames'][2]['lines'][0]['text'], 'alpha bravo delta gamma')
        self.assertNotIn(self.GAP, report['gaps'])
        self.assertFalse(self.folder.exists())
        read = [path for batch in self.batches for path in batch]
        self.assertEqual(len(read), len(set(read)))
        self.assertEqual(len(read), 13)
        self.verify(frames, ocr)

    def test_scan_is_one_pass_at_the_sampled_spacing_and_the_normal_scale(self):
        self.prepare()
        scans = [(cmd, kwargs) for cmd, kwargs in self.calls if cmd[0] == 'ffmpeg' and '%' in cmd[-1]]
        self.assertEqual(len(scans), 1)
        cmd, kwargs = scans[0]
        graph = cmd[cmd.index('-vf') + 1]
        self.assertIn('floor(t/1.000000', graph)
        self.assertIn('scale=720:-2,showinfo', graph)
        self.assertEqual(cmd[cmd.index('-frames:v') + 1], '8')
        self.assertEqual(cmd[cmd.index('-format_whitelist') + 1], 'mov,matroska,webm')
        self.assertTrue(0 < kwargs['timeout'] <= 60)
        self.assertEqual(kwargs['directory'], self.run_dir)

    def test_a_scan_frame_at_a_kept_time_is_dropped(self):
        self.scan = [(second, text) for second, (_, text) in zip([0, 1, 2, 3, 4], self.scan)]
        frames, ocr, _ = self.prepare()
        self.assertEqual([f['seconds'] for f in frames], list(range(8)))
        self.verify(frames, ocr)

    def test_long_videos_read_in_batches_and_keep_at_most_48_frames(self):
        # 60 cards of four words, each on screen for two scan frames.
        self.scan = [(n + 0.5, ' '.join(f'card{chr(97 + n // 2 // 26)}{chr(97 + n // 2 % 26)}{c * 2}' for c in 'wxyz'))
                     for n in range(120)]
        frames, ocr, _ = self.prepare(duration=120)
        self.assertTrue(all(len(batch) <= 24 for batch in self.batches))
        self.assertEqual(sum(len(batch) for batch in self.batches[1:]), 120)
        self.assertEqual(sum('visual-scan' in f['path'] for f in frames), 24)
        self.assertLessEqual(len(frames), 48)
        self.verify(frames, ocr)

    def test_failed_scan_keeps_normal_frames_and_says_so(self):
        failures = [subprocess.TimeoutExpired('ffmpeg', 60), subprocess.CalledProcessError(1, 'ffmpeg'),
                    p.BudgetExceeded('metadata-output-limit'), OSError('cannot write')]
        for failure in failures:
            with self.subTest(failure=failure):
                self.scan_failure = failure
                self.assert_normal_only(*self.prepare())

    def test_scan_with_no_images_counts_as_failed(self):
        self.scan = []
        self.assert_normal_only(*self.prepare())

    def test_failed_move_of_chosen_frames_keeps_the_normal_ones(self):
        replace = Path.replace
        moved = []

        def second_move_fails(path, target):
            if path.name.startswith('visual-scan'):
                moved.append(path)
                if len(moved) == 2:
                    raise OSError('cannot move')
            return replace(path, target)

        with patch.object(Path, 'replace', second_move_fails):
            result = self.prepare()
        self.assertEqual(len(moved), 2)
        self.assert_normal_only(*result)
        self.assertEqual([row['image'] for row in result[2]['frames']],
                         [Path(f['path']).name for f in result[0]])

    def test_failed_scan_reading_keeps_normal_frames_and_says_so(self):
        def nonzero(cmd):
            raise subprocess.CalledProcessError(1, cmd)

        def unreadable(cmd):
            return subprocess.CompletedProcess(cmd, 0, '{', '')

        def slow(cmd):
            raise subprocess.TimeoutExpired(cmd, 1)

        for failure in (nonzero, unreadable, slow):
            with self.subTest(failure=failure.__name__):
                self.helper_failure = failure
                self.assert_normal_only(*self.prepare())

    def test_helper_that_exits_with_an_error_during_the_scan_is_a_gap(self):
        # The real runner on a real process, which is what turns the exit status into an error.
        run = p.bounded_run
        self.helper_failure = lambda cmd: run([sys.executable, '-c', 'raise SystemExit(3)'], **self.calls[-1][1])
        self.assert_normal_only(*self.prepare())

    def test_scan_time_covers_extraction_and_reading_together(self):
        clock = [1000.0]

        def slow_extraction(cmd, **kwargs):
            if '%' in cmd[-1]:
                clock[0] += p.SCAN_SECONDS + 1
            return self.worker(cmd, **kwargs)

        with patch('process.time.monotonic', side_effect=lambda: clock[0]), \
                patch('process.bounded_run', side_effect=slow_extraction):
            frames, ocr = p.prepare_visual_text(self.media, self.run_dir, 8, 1900.0, '', {}, self.helper)
            self.assert_normal_only(frames, ocr, json.loads(ocr.read_text()))
        self.assertEqual(len(self.batches), 1)

    def test_launch_failure_of_the_helper_is_still_a_setup_error(self):
        def broken(cmd):
            raise OSError('Bad executable format')

        self.helper_failure = broken
        with self.assertRaises(p.VisionSetupError):
            self.prepare()
        self.assertFalse(self.folder.exists())

    def test_source_limits_still_stop_the_source_and_remove_the_folder(self):
        for kind in ('source-time-limit', 'source-disk-limit'):
            with self.subTest(kind=kind):
                self.scan_failure = p.BudgetExceeded(kind)
                with self.assertRaises(p.BudgetExceeded) as raised:
                    self.prepare()
                self.assertEqual(raised.exception.kind, kind)
                self.assertFalse(self.folder.exists())
                self.assertFalse((self.run_dir / 'ocr.json').exists())

    def test_leftover_folder_is_replaced_and_a_symlink_is_refused(self):
        self.folder.mkdir()
        (self.folder / 'visual-scan-099.jpg').write_bytes(b'left by an interrupted run')
        frames, _, _ = self.prepare()
        self.assertEqual(len(frames), 10)
        self.assertFalse(self.folder.exists())
        other = self.work / 'other'
        other.mkdir()
        (other / 'keep.txt').write_text('unrelated')
        self.folder.symlink_to(other)
        with self.assertRaises(p.InputError):
            self.prepare()
        self.assertTrue((other / 'keep.txt').exists())

    def test_evidence_with_more_than_48_frames_is_refused(self):
        items = []
        frames = []
        for index in range(49):
            image = self.run_dir / f'visual-{index:02d}.jpg'
            image.write_bytes(b'fixture frame')
            frames.append({'seconds': index, 'path': str(image)})
            items.append({'image': image.name, 'lines': [], 'seconds': index,
                          'image_sha256': p.hashlib.sha256(b'fixture frame').hexdigest()})
        ocr = self.run_dir / 'ocr.json'
        report = {'engine': 'Apple Vision', 'revision': 3, 'settings': p.VISION_SETTINGS}
        ocr.write_text(json.dumps({**report, 'frames': items[:48]}))
        self.verify(frames[:48], ocr)
        ocr.write_text(json.dumps({**report, 'frames': items}))
        with self.assertRaises(p.InputError):
            self.verify(frames, ocr)

    def test_text_past_the_24th_frame_still_matches_related_notes(self):
        ocr = self.run_dir / 'ocr.json'
        rows = [{'lines': []}] * 47 + [{'lines': [{'text': 'acme/widget'}]}]
        ocr.write_text(json.dumps({'frames': rows}))
        entry = {'source_id': 'instagram-A', 'assets': {'ocr': str(ocr)}}
        self.assertIn('acme/widget', p.source_text(entry, self.work))
