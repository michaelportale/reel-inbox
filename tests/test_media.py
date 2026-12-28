"""Synthetic media routing tests; no network or real saved content."""
from pathlib import Path
import subprocess
import copy
import sys
import time
import tempfile
import unittest
from unittest.mock import patch

import process as p
from test_visual_text import fixture_visual_command, install_stub_vision
from test_process import NOW, capture, entry


class ResourceBudgetTests(unittest.TestCase):
    def test_pipeline_does_not_receipt_oversized_download(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            install_stub_vision(root)
            a = p.PublicTikTokAdapter(root, root, 'run')
            def command(cmd, **kwargs):
                if '--load-info-json' in cmd:
                    directory = Path(cmd[-1]).parent
                    for name in ('media.mp4', 'media.fvideo.mp4', 'media.faudio.mp3'):
                        with (directory/name).open('wb') as f:
                            f.truncate(90*1024**2)
                return subprocess.CompletedProcess(cmd, 0, '{}', '')
            info = {'id': '123', 'extractor_key': 'TikTok', 'requested_formats': [
                    {'format_id': 'video', 'ext': 'mp4'}, {'format_id': 'audio', 'ext': 'mp3'}]}
            with patch.object(a, '_metadata', return_value=info), patch('process.bounded_run', side_effect=command):
                result = a.prepare({'source_id': 'tiktok-123', 'retrieval_url': 'https://www.tiktok.com/@one/video/123'})
            self.assertEqual(result['kind'], 'media-byte-limit')
            self.assertFalse((root/'assets/tiktok-123/prepared.json').exists())

    def test_runner_bounds_output_and_wall_clock(self):
        with self.assertRaises(p.BudgetExceeded) as error:
            p.bounded_run([sys.executable, '-c', 'import sys,time; print("x"*65536,flush=True); time.sleep(5)'],
                          timeout=10, output_limit=1024)
        self.assertEqual(error.exception.kind, 'metadata-output-limit')
        with self.assertRaises(p.BudgetExceeded) as error:
            p.bounded_run([sys.executable, '-c', 'import time; time.sleep(5)'],
                          timeout=10, deadline=time.monotonic()+0.1)
        self.assertEqual(error.exception.kind, 'source-time-limit')

    def test_runner_monitors_retained_files(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            program = 'import pathlib,time; pathlib.Path(__import__("sys").argv[1]).write_bytes(b"x"*65536); time.sleep(5)'
            with self.assertRaises(p.BudgetExceeded) as error:
                p.bounded_run([sys.executable, '-c', program, str(root/'media.mp4.part')],
                              timeout=10, directory=root, media_limit=1024)
            self.assertEqual(error.exception.kind, 'media-byte-limit')
            self.assertTrue((root/'media.mp4.part').exists())

    def test_runner_media_accounting_survives_file_renaming(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            program = ('import pathlib,time,sys; p=pathlib.Path(sys.argv[1]); '
                       '(p/"media.first.part").write_bytes(b"x"*600); time.sleep(.2); '
                       '(p/"media.first.part").rename(p/"retained.data"); '
                       '(p/"media.second.part").write_bytes(b"x"*600); time.sleep(5)')
            with self.assertRaises(p.BudgetExceeded) as error:
                p.bounded_run([sys.executable, '-c', program, str(root)], timeout=2,
                              directory=root, media_limit=1024)
            self.assertEqual(error.exception.kind, 'media-byte-limit')

    def test_source_disk_json_and_cumulative_media_limits(self):
        for filename, size, kind in [('frame.jpg', 251*1024**2, 'source-disk-limit'),
                                     ('transcript.json', 11*1024**2, 'derived-json-limit')]:
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                with (root/filename).open('wb') as f:
                    f.truncate(size)
                with self.assertRaises(p.BudgetExceeded) as error:
                    p.check_source_budget(root)
                self.assertEqual(error.exception.kind, kind)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for name in ('media.mp4', 'media.fvideo.mp4', 'media.faudio.mp3'):
                with (root/name).open('wb') as f:
                    f.truncate(90*1024**2)
            with self.assertRaises(p.BudgetExceeded) as error:
                p.check_source_budget(root, media_limit=100*1024**2)
            self.assertEqual(error.exception.kind, 'media-byte-limit')


class IdentityTests(unittest.TestCase):
    def test_resolution_pacing_is_global_even_after_failure(self):
        with tempfile.TemporaryDirectory() as td:
            a = p.MediaAdapter(Path(td), Path(td), 'run', tiktok_enabled=True)
            a.last_request = 100
            with patch('process.time.monotonic', return_value=101), patch('process.time.sleep') as sleep, patch('process.bounded_run', side_effect=subprocess.TimeoutExpired('metadata', 20)):
                self.assertEqual(a.resolve({'original_url': 'https://instagram.com/share/ABC/'})['kind'], 'timeout')
                sleep.assert_called_once_with(2)
            self.assertEqual(a.last_request, 101)
            self.assertEqual(a.tiktok.last_request, 101)
            a.request = lambda url, ip: {'status': 429}
            a.resolver = lambda host: ['93.184.216.34']
            with patch('process.time.monotonic', return_value=102), patch('process.time.sleep') as sleep:
                self.assertEqual(a.resolve({'original_url': 'https://vm.tiktok.com/ABC/'})['kind'], 'rate-limit')
                sleep.assert_called_once_with(2)
            self.assertEqual(a.instagram.last_request, 102)

    def test_short_rate_limit_preserves_retry_after(self):
        for value in ('120', 'Thu, 15 Oct 2026 12:02:00 GMT'):
            result = p.resolve_tiktok_short('https://vm.tiktok.com/ABC/',
                lambda url, ip: {'status': 429, 'retry_after': value},
                resolver=lambda host: ['93.184.216.34'], now=NOW)
            self.assertEqual(result['retry_after'], '2026-10-15T12:02:00+00:00')
            cache = p.new_cache()
            c = capture('A')
            selected = p.select_batch([c], cache, NOW)
            p.run_batch(selected, lambda c: result, cache, 'run', now=NOW)
            self.assertEqual(cache['retry_after'], result['retry_after'])
            self.assertEqual(p.select_batch([c], cache, NOW), [])

    def test_tiktok_identity_aliases(self):
        for url in ('https://www.tiktok.com/@one/video/1234567890?tracking=x',
                    'https://m.tiktok.com/@two/video/1234567890',
                    'https://tiktok.com/share/video/1234567890'):
            self.assertEqual(p.source_id(url), 'tiktok-1234567890')
            self.assertEqual(p.parse_source_url(url)['kind'], 'canonical')
        with tempfile.TemporaryDirectory() as td:
            a = p.MediaAdapter(Path(td), Path(td), 'run', tiktok_enabled=True)
            c = {'original_url': 'https://vm.tiktok.com/ABC/', 'source_id': 'tiktok-1234567890'}
            with patch.object(a, 'request', side_effect=AssertionError('cached alias must not resolve again')):
                self.assertEqual(a.resolve(c)['source_id'], 'tiktok-1234567890')
            self.assertEqual(c['original_url'], 'https://vm.tiktok.com/ABC/')

    def test_invalid_tiktok_urls(self):
        urls = ['https://www.tiktok.com/@one', 'https://www.tiktok.com/@one/live',
                'https://www.tiktok.com/music/123', 'https://www.tiktok.com/@one/photo/123',
                'https://user@www.tiktok.com/@one/video/123',
                'https://www.tiktok.com:444/@one/video/123',
                'https://www.tiktok.com/@one/video/notnumeric']
        for url in urls:
            self.assertEqual(p.parse_source_url(url)['kind'], 'unsupported')
        # A lookalike host is an ordinary web page, never a TikTok post.
        lookalike = p.parse_source_url('https://www.tiktok.com.evil.test/@one/video/123')
        self.assertEqual((lookalike['platform'], lookalike['source_id'][:4]), ('web', 'url-'))
        with tempfile.TemporaryDirectory() as td:
            a = p.MediaAdapter(Path(td), Path(td), 'run', tiktok_enabled=True)
            with patch('process.bounded_run', side_effect=AssertionError('no downloader')):
                for url in urls:
                    self.assertNotIn('source_id', a.resolve({'original_url': url}))

    def test_short_redirect_guard(self):
        start = 'https://vm.tiktok.com/ABC/'
        public = lambda host: ['93.184.216.34']
        for location in ('http://127.0.0.1/', 'https://evil.test/', 'https://www.tiktok.com/@one'):
            result = p.resolve_tiktok_short(start, lambda url, ip: {'status': 302, 'location': location}, resolver=public)
            self.assertNotIn('source_id', result)
        calls = []
        def redirect(url, ip):
            calls.append(url)
            return {'status': 302, 'location': '/ABC/'}
        self.assertNotIn('source_id', p.resolve_tiktok_short(start, redirect, resolver=public))
        self.assertEqual(len(calls), 6)
        with patch('process.https_head', side_effect=AssertionError('no private connection')):
            self.assertNotIn('source_id', p.resolve_tiktok_short(start, p.https_head, resolver=lambda host: ['127.0.0.1']))
        result = p.resolve_tiktok_short(start, lambda url, ip: {'status': 302, 'location': 'https://www.tiktok.com/@one/video/1234567890'}, resolver=public)
        self.assertEqual(result['source_id'], 'tiktok-1234567890')

    def test_mixed_platform_cap(self):
        captures = [capture(str(i), day=i+1) for i in range(11)]
        captures[0]['original_url'] = 'https://vm.tiktok.com/ABC/'
        captures[1]['original_url'] = 'https://www.tiktok.com/@one/video/1234567890'
        cache = p.new_cache()
        selected = p.select_batch(captures, cache, NOW)
        events = []
        def resolve(c):
            events.append('resolve')
            return {'source_id': 'tiktok-1234567890' if 'tiktok.com' in c['original_url'] else c['source_id'],
                    'retrieval_url': 'https://www.tiktok.com/@one/video/1234567890'}
        def fetch(c):
            events.append('fetch')
            self.assertEqual(c['retrieval_url'], 'https://www.tiktok.com/@one/video/1234567890')
            return {'kind': 'ready', 'assets': {}}
        result = p.run_batch(selected, fetch, cache, 'run', resolve=resolve)
        self.assertEqual(len(selected), 10)
        self.assertEqual(len(result['attempts']), 9)
        self.assertEqual(events, ['resolve', 'fetch'] * 9)

    def test_tiktok_disabled_by_default(self):
        with tempfile.TemporaryDirectory() as td:
            a = p.MediaAdapter(Path(td), Path(td), 'run')
            self.assertEqual(a.resolve({'original_url': 'https://www.tiktok.com/@one/video/123'})['kind'], 'unsupported-platform')

    def test_tiktok_metadata_must_match_platform_and_id(self):
        with tempfile.TemporaryDirectory() as td:
            a = p.MediaAdapter(Path(td), Path(td), 'run', tiktok_enabled=True)
            for info in ({'id': '123', 'extractor_key': 'Generic'}, {'id': '999', 'extractor_key': 'TikTok'},
                         {'id': '123', 'extractor_key': 'TikTok', '_type': 'playlist'}):
                with patch.object(a.tiktok, '_metadata', return_value=info), patch('process.bounded_run', side_effect=AssertionError('no download')):
                    result = a.prepare({'source_id': 'tiktok-123', 'retrieval_url': 'https://www.tiktok.com/@one/video/123'})
                self.assertNotIn(result['kind'], {'ready', 'partial'})

    def test_tiktok_video_reuses_pipeline_and_rejects_unexpected_output(self):
        for unexpected in (False, True, 'kept-intermediates'):
            with self.subTest(unexpected=unexpected), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                install_stub_vision(root)
                a = p.MediaAdapter(root, root, 'run', tiktok_enabled=True)
                def command(cmd, **kwargs):
                    if '--load-info-json' in cmd:
                        directory = Path(cmd[-1]).parent
                        (directory / 'media.mp4').write_bytes(b'synthetic video')
                        if unexpected is True:
                            (directory / 'media.html').write_text('not video')
                        if unexpected == 'kept-intermediates':
                            (directory / 'media.fvideo-one.mp4').write_bytes(b'video')
                            (directory / 'media.faudio.mp3').write_bytes(b'audio')
                    if cmd[0] == 'ffprobe':
                        return subprocess.CompletedProcess(cmd, 0, '{"format":{"duration":"1"},"streams":[]}', '')
                    if result := fixture_visual_command(cmd):
                        return result
                    return subprocess.CompletedProcess(cmd, 0, '', '')
                c = {'source_id': 'tiktok-123', 'retrieval_url': 'https://www.tiktok.com/@one/video/123'}
                info = {'id': '123', 'extractor_key': 'TikTok', 'ext': 'mp4',
                        'requested_formats': [{'format_id': 'video-one', 'ext': 'mp4'}, {'format_id': 'audio', 'ext': 'mp3'}]}
                with patch.object(a.tiktok, '_metadata', return_value=info), patch('process.bounded_run', side_effect=command):
                    result = a.prepare(c)
                self.assertEqual(result['kind'], 'unexpected-media-output' if unexpected is True else 'partial')
                if unexpected is not True:
                    self.assertEqual(result['platform'], 'tiktok')
                    self.assertEqual(result['media_kind'], 'video')
                    self.assertEqual(len(result['assets']['frames']), 2)
                    with patch('process.bounded_run', side_effect=AssertionError('reuse receipt')):
                        self.assertEqual(a.prepare(c), result)


class MediaLifecycleTests(unittest.TestCase):
    def metadata(self, kind='video', origin='metadata'):
        return {'platform': 'instagram', 'media_kind': kind,
                'media_kind_evidence': {'origin': origin, 'observed_at': NOW.isoformat()}}

    def test_video_kind_published_and_recovered_without_legacy_guess(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root/'notes').mkdir()
            c = capture('A')
            e = p.apply_result(entry(c), {'kind': 'ready', 'assets': {}, **self.metadata()}, 'run')
            self.assertEqual(e['media_kind'], 'video')
            cache = p.new_cache()
            p.save_entry(cache, e)
            bundle = {'notes': [{'source_id': 'instagram-A', 'preparation_run_id': 'run', 'expected_sha256': None,
                       'title': 'Fixture', 'claim': 'Claim', 'verdict': 'Verdict', 'artifacts': 'Evidence', 'next_action': 'Review'}]}
            p.publish_bundle(bundle, root, cache, NOW)
            recovered = p.reconcile_notes(root/'notes', p.new_cache())
            self.assertEqual(p.entries_by_source(recovered)['instagram-A']['media_kind'], 'video')
            self.assertEqual(p.summarize([c], recovered)['completed_notes'], 1)

    def test_confirmation_survives_reopen_and_conflicting_metadata(self):
        c = capture('A')
        e = p.apply_result(entry(c), {'kind': 'blocked', 'blocked_reason': 'not-video', 'evidence': 'Confirmed',
                          **self.metadata('carousel', 'user-confirmed')}, 'run')
        cache = p.new_cache()
        p.save_entry(cache, e)
        p.reopen_sources(cache, {'instagram-A'})
        reopened = p.entries_by_source(cache)['instagram-A']
        self.assertEqual(reopened['media_kind'], 'carousel')
        updated = p.apply_result(reopened, {'kind': 'ready', 'assets': {}, **self.metadata()}, 'run2')
        self.assertEqual(updated['media_kind'], 'carousel')
        self.assertEqual(len(updated['media_kind_history']), 2)
        self.assertTrue(updated['media_kind_conflicts'])
        p.save_entry(cache, updated)
        summary = p.summarize([c], cache)
        self.assertEqual(summary['carousel_sources'], 1)
        self.assertEqual(summary['carousel_share_known_media'], 1)

    def test_unknown_legacy_excluded_from_media_denominator(self):
        cache = p.new_cache()
        p.save_entry(cache, entry(capture('A'), outcome='blocked', blocked_reason='not-video'))
        p.save_entry(cache, entry(capture('B'), outcome='ready'))
        p.save_entry(cache, {**entry(capture('C'), outcome='partial'), **self.metadata('mixed', 'user-confirmed')})
        summary = p.summarize([], cache)
        self.assertEqual(summary['known_media_sources'], 1)
        self.assertEqual(summary['unknown_media_sources'], 2)
        self.assertEqual(summary['carousel_share_known_media'], 1)
        self.assertEqual(summary['not_video'], 1)
        fresh = p.summarize([capture('new')], cache)
        self.assertEqual(fresh['unknown_media_sources'], 3)

    def test_media_provenance_cannot_contradict_source_platform(self):
        with self.assertRaises(p.InputError):
            p.apply_result(entry(capture('A')), {'kind': 'ready', **self.metadata(), 'platform': 'tiktok'}, 'run')

    def test_note_validation_and_history_cannot_be_erased(self):
        from test_live import PublishingTests
        fixture = PublishingTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        p.publish_bundle(fixture.bundle, fixture.vault, fixture.state, NOW)
        path = fixture.notes/'instagram-A.md'
        doc = p.read_note(path)
        metadata = doc['metadata']
        metadata.update(self.metadata('carousel', 'user-confirmed'))
        metadata['media_kind_history'] = [{'kind': 'carousel', **metadata['media_kind_evidence']}]
        import yaml
        original = '---\n' + yaml.safe_dump(metadata) + '---\n' + doc['body']
        path.write_text(original)
        changed = copy.deepcopy(metadata)
        changed['media_kind_history'] = []
        text = '---\n' + yaml.safe_dump(changed) + '---\n' + doc['body']
        with self.assertRaises(p.ConflictError):
            p.safe_write_note(path, text, original)
        for field, value in [('platform', 'other'), ('media_kind', 'audio'),
                             ('media_kind_evidence', {'origin': 'guess', 'observed_at': NOW.isoformat()})]:
            bad = {**metadata, field: value}
            with self.assertRaises(p.InputError):
                p.parse_note('---\n' + yaml.safe_dump(bad) + '---\n' + doc['body'])
