"""Offline contracts for carousel slide evidence."""
import contextlib
import copy
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zlib

import process as p
from tests.test_visual_text import fixture_visual_command, install_stub_vision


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


PAGE = 'https://www.instagram.com/p/Ab_1/'
IMAGE_HOST = 'https://scontent.cdninstagram.com/'
JPEG = b'\xff\xd8\xff synthetic'
WEBP = b'RIFF\x00\x00\x00\x00WEBP synthetic'


class FakeTimeout(Exception):
    pass


class FakeConnectionError(Exception):
    pass


class FakeChunkedError(Exception):
    pass


class ReadTimeoutError(Exception):
    pass


class LoginRequired(Exception):
    pass


class PostChanged(Exception):
    pass


class FakeResponse:
    def __init__(self, status, body):
        self.status_code, self.body, self.chunks_read, self.closed = status, body, 0, False

    def iter_content(self, size):
        for part in (self.body if isinstance(self.body, list) else [self.body]):
            if isinstance(part, Exception):
                raise part
            self.chunks_read += 1
            yield part

    def close(self):
        self.closed = True

    @property
    def content(self):
        return self._content


class FakeWeb:
    """Stands in for requests and instaloader, so every fetch still passes through Session.request."""

    def __init__(self, post=None, responses=None):
        web = self
        self.post, self.responses, self.requests, self.options = post, responses or {}, [], None

        class Session:
            trust_env = True

            def get_redirect_target(self, response):
                return 'https://www.instagram.com/elsewhere'

            def request(self, method, url, **kwargs):
                web.requests.append(SimpleNamespace(url=url, kwargs=kwargs, trust_env=self.trust_env,
                                                    redirect_target=self.get_redirect_target(None)))
                answer = web.responses.get(url, (200, JPEG))
                if isinstance(answer, Exception):
                    raise answer
                web.last_response = FakeResponse(*answer)
                return web.last_response

            def get(self, url, **kwargs):
                return self.request('GET', url, **kwargs)

        self.original = Session.request
        self.requests_module = SimpleNamespace(Session=Session, exceptions=SimpleNamespace(
            Timeout=FakeTimeout, ConnectionError=FakeConnectionError, ChunkedEncodingError=FakeChunkedError))

        class Loader:
            def __init__(self, **options):
                web.options = options
                self.context = SimpleNamespace(_session=Session(),
                                               error=lambda *a, **k: print('instaloader noise'))

        class Post:
            @staticmethod
            def from_shortcode(context, code):
                context.error('before the page')
                context._session.get(PAGE)
                if isinstance(web.post, Exception):
                    raise web.post
                return web.post

        self.instaloader_module = SimpleNamespace(Instaloader=Loader, Post=Post,
                                                  LoginRequiredException=LoginRequired,
                                                  PostChangedException=PostChanged, __version__='99.0')

    def media_requests(self):
        return [r.url for r in self.requests if r.url != PAGE]


def image(number):
    return SimpleNamespace(is_video=False, display_url=f'{IMAGE_HOST}{number}.jpg')


def video(number):
    return SimpleNamespace(is_video=True, display_url=f'{IMAGE_HOST}{number}.jpg')


def sidecar(*nodes, code='Ab_1', caption='A caption'):
    return SimpleNamespace(shortcode=code, typename='GraphSidecar', caption=caption,
                           get_sidecar_nodes=lambda: iter(nodes))


class FetchWorkerTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.directory = Path(scratch.name).resolve()
        self.now = 100.0
        self.slept = []

        def sleep(seconds):
            self.slept.append(seconds)
            self.now += seconds

        for name, fake in (('sleep', sleep), ('monotonic', lambda: self.now)):
            patcher = patch(f'process.time.{name}', side_effect=fake)
            patcher.start()
            self.addCleanup(patcher.stop)

    @contextlib.contextmanager
    def web(self, post=None, responses=None):
        fake = FakeWeb(post, responses)
        with patch.dict(sys.modules, {'requests': fake.requests_module, 'instaloader': fake.instaloader_module}):
            yield fake
        self.assertIs(fake.requests_module.Session.request, fake.original)

    def fetch(self, post=None, responses=None):
        with self.web(post, responses) as fake, contextlib.redirect_stdout(io.StringIO()) as output:
            result = p.fetch_slides('Ab_1', Path(tempfile.mkdtemp(dir=self.directory)))
        self.assertEqual(output.getvalue(), '')
        return result, fake

    def test_only_instagram_https_hosts_are_allowed(self):
        for url in ('https://www.instagram.com/p/x/', 'https://a.cdninstagram.com/x.jpg',
                    'https://a.b.fbcdn.net:443/x.jpg?n=1'):
            with self.subTest(url=url):
                self.assertTrue(p.slide_request_allowed(url))
        for url in ('http://www.instagram.com/', 'https://www.instagram.com.example.test/',
                    'https://evilfbcdn.net/', 'https://user@www.instagram.com/', 'https://:pw@a.fbcdn.net/',
                    'https://www.instagram.com:444/', 'https://www.instagram.com:bad/', 'https://instagram.com/',
                    'https://fbcdn.net/', 'https://example.test\\.fbcdn.net/', 'https://example.test%2f.fbcdn.net/',
                    'https://a.fbcdn.net/\nx', 'https://[::1', '', None, 7):
            with self.subTest(url=url):
                self.assertFalse(p.slide_request_allowed(url))

    def test_image_types_come_from_the_signature(self):
        for data, kind in ((JPEG, 'jpg'), (b'\x89PNG\r\n\x1a\n...', 'png'), (WEBP, 'webp'),
                           (b'\x00\x00\x00\x18ftypheic...', 'heic'), (b'\x00\x00\x00\x18ftypmif1...', 'heic'),
                           (b'\x00\x00\x00\x18ftypisom...', None), (b'<!DOCTYPE html>', None),
                           (b'RIFF\x00\x00\x00\x00WAVE', None), (b'', None)):
            with self.subTest(data=data):
                self.assertEqual(p.image_extension(data), kind)

    def test_mixed_post_keeps_original_slide_numbers(self):
        with self.web(sidecar(image(1), video(2), image(3)), {f'{IMAGE_HOST}3.jpg': (200, WEBP)}) as fake:
            result = p.fetch_slides('Ab_1', self.directory)
        self.assertEqual(result, {'outcome': 'fetched', 'shortcode': 'Ab_1', 'caption': 'A caption', 'expected': 3,
                                  'slides': [{'slide': 1, 'kind': 'image', 'file': 'slide-01.jpg'},
                                             {'slide': 2, 'kind': 'video'},
                                             {'slide': 3, 'kind': 'image', 'file': 'slide-03.webp'}]})
        self.assertEqual((self.directory / 'slide-01.jpg').read_bytes(), JPEG)
        self.assertEqual((self.directory / 'slide-03.webp').read_bytes(), WEBP)
        self.assertEqual(len(list(self.directory.iterdir())), 2)
        self.assertEqual(fake.media_requests(), [f'{IMAGE_HOST}1.jpg', f'{IMAGE_HOST}3.jpg'])

    def test_an_existing_slide_file_is_not_overwritten(self):
        (self.directory / 'slide-01.jpg').write_bytes(b'earlier')
        with self.web(sidecar(image(1))):
            result = p.fetch_slides('Ab_1', self.directory)
        self.assertEqual(result, {'outcome': 'local-slide-write-error'})
        self.assertEqual((self.directory / 'slide-01.jpg').read_bytes(), b'earlier')

    def test_full_disk_is_not_a_refusal(self):
        with patch.object(Path, 'open', side_effect=OSError(28, 'No space left on device')):
            self.assertEqual(self.fetch(sidecar(image(1)))[0], {'outcome': 'local-slide-write-error'})

    def test_outdated_instaloader_asks_instagram_for_nothing(self):
        pinned = p.pinned_instaloader()
        self.assertGreater(pinned, (4, 0))
        older = f'{pinned[0]}.{pinned[1] - 1}.9'
        for version, outcome, requests in ((older, 'local-fetch-setup-error', 0), ('99.0', 'fetched', 2)):
            with self.subTest(version), self.web(sidecar(image(1))) as fake:
                fake.instaloader_module.__version__ = version
                result = p.fetch_slides('Ab_1', Path(tempfile.mkdtemp(dir=self.directory)))
                self.assertEqual((result['outcome'], len(fake.requests)), (outcome, requests))

    def test_single_photo_and_single_video_posts(self):
        photo = SimpleNamespace(shortcode='Ab_1', typename='GraphImage', caption=None, url=f'{IMAGE_HOST}1.jpg')
        result, _ = self.fetch(photo)
        self.assertEqual(result, {'outcome': 'fetched', 'shortcode': 'Ab_1', 'caption': '', 'expected': 1,
                                  'slides': [{'slide': 1, 'kind': 'image', 'file': 'slide-01.jpg'}]})
        result, fake = self.fetch(SimpleNamespace(shortcode='Ab_1', typename='GraphVideo', caption='c'))
        self.assertEqual(result, {'outcome': 'video'})
        self.assertEqual(fake.media_requests(), [])

    def test_each_failure_has_its_own_outcome(self):
        good = sidecar(image(1))
        first = f'{IMAGE_HOST}1.jpg'
        unavailable = 'carousel-fetch-unavailable'
        cases = [
            ('429 page', good, {PAGE: (429, b'')}, 'rate-limit'),
            ('429 image', good, {first: (429, b'')}, 'rate-limit'),
            ('timeout', good, {PAGE: FakeTimeout()}, 'timeout'),
            ('timeout while reading', good,
             {first: (200, [b'x', FakeConnectionError(ReadTimeoutError())])}, 'timeout'),
            ('connection', good, {PAGE: FakeConnectionError('refused')}, 'network'),
            ('connection dropped', good, {first: (200, [b'x', FakeChunkedError()])}, 'network'),
            ('404 page', good, {PAGE: (404, b'')}, 'post-unavailable'),
            ('gated post', LoginRequired(), {}, 'post-unavailable'),
            ('404 image host', good, {first: (404, b'')}, unavailable),
            ('post changed', PostChanged(), {}, 'identity-conflict'),
            ('other shortcode', sidecar(image(1), code='other'), {}, 'identity-conflict'),
            ('all videos', sidecar(video(1), video(2)), {}, 'carousel-not-readable'),
            ('login redirect', good, {PAGE: (302, b'')}, unavailable),
            ('401', good, {PAGE: (401, b'')}, unavailable),
            ('403', good, {first: (403, b'')}, unavailable),
            ('500', good, {PAGE: (500, b'')}, unavailable),
            ('partial content', good, {first: (206, JPEG)}, unavailable),
            ('disallowed host', sidecar(SimpleNamespace(is_video=False, display_url='https://example.test/a')),
             {}, unavailable),
            ('missing url', sidecar(SimpleNamespace(is_video=False, display_url=None)), {}, unavailable),
            ('unknown image', good, {first: (200, b'<html>')}, unavailable),
            ('unknown post type', SimpleNamespace(shortcode='Ab_1', typename='GraphStory', caption=''), {},
             unavailable),
            ('other exception', RuntimeError('boom'), {}, unavailable),
        ]
        for name, post, responses, outcome in cases:
            with self.subTest(name):
                expected = {'outcome': outcome}
                if name == 'other exception':
                    expected['detail'] = 'RuntimeError: boom'
                self.assertEqual(self.fetch(post, responses)[0], expected)

    def test_size_limits_stop_the_read_part_way(self):
        first = f'{IMAGE_HOST}1.jpg'
        for limit, post, responses in (
                ('SLIDE_PAGE_BYTES', sidecar(image(1)), {PAGE: (200, [b'x' * 6] * 5)}),
                ('SLIDE_BYTES', sidecar(image(1)), {first: (200, [JPEG[:6]] * 5)}),
                ('SLIDE_POST_BYTES', sidecar(image(1)), {PAGE: (200, b''), first: (200, [JPEG[:6]] * 5)})):
            with self.subTest(limit), patch.object(p, limit, 10):
                result, fake = self.fetch(post, responses)
                self.assertEqual(result, {'outcome': 'carousel-not-readable'})
                self.assertEqual(fake.last_response.chunks_read, 2)
                self.assertTrue(fake.last_response.closed)
        with patch.object(p, 'SLIDE_POST_BYTES', len(JPEG) * 3):
            result, fake = self.fetch(sidecar(*(image(n) for n in range(1, 5))))
        self.assertEqual(result, {'outcome': 'carousel-not-readable'})
        self.assertEqual(len(fake.media_requests()), 3)

    def test_twenty_slides_pass_and_twenty_one_do_not(self):
        result, fake = self.fetch(sidecar(*(image(n) for n in range(1, 21))))
        self.assertEqual((result['outcome'], result['expected'], len(fake.media_requests())), ('fetched', 20, 20))
        result, fake = self.fetch(sidecar(*(image(n) for n in range(1, 22))))
        self.assertEqual(result, {'outcome': 'carousel-not-readable'})
        self.assertEqual(fake.media_requests(), [])

    def test_requests_are_spaced_and_ignore_the_environment(self):
        _, fake = self.fetch(sidecar(image(1), image(2)))
        self.assertEqual(self.slept, [0, 3, 3])
        for request in fake.requests:
            self.assertFalse(request.trust_env)
            self.assertIs(request.kwargs['allow_redirects'], False)
            self.assertEqual(request.kwargs['timeout'], 25)
        self.assertEqual(fake.options, {'quiet': True, 'max_connection_attempts': 1, 'request_timeout': 25,
                                        'iphone_support': False, 'download_comments': False,
                                        'save_metadata': False})

    def test_requests_sees_no_redirect_target_so_leaves_the_body_unread(self):
        # requests reads a whole 3xx body to work out the next hop, ahead of any size limit.
        _, fake = self.fetch(sidecar(image(1)))
        self.assertEqual([request.redirect_target for request in fake.requests], [None, None])

    def test_worker_mode_prints_only_json_and_needs_no_config(self):
        for responses, outcome in (({}, 'fetched'), ({PAGE: (429, b'')}, 'rate-limit')):
            target = Path(tempfile.mkdtemp(dir=self.directory))
            with self.subTest(outcome), self.web(sidecar(image(1)), responses), \
                    patch('process.run_lock', side_effect=AssertionError('no lock')), \
                    contextlib.redirect_stdout(io.StringIO()) as output:
                code = p.main(['--fetch-slides=Ab_1', '--output', str(target),
                               '--work-dir', str(self.directory / 'absent')])
                self.assertEqual((code, json.loads(output.getvalue())['outcome']), (0, outcome))
        self.assertFalse((self.directory / 'absent').exists())

    def test_worker_mode_accepts_a_code_that_starts_with_a_dash(self):
        with patch('process.fetch_slides', return_value={'outcome': 'video'}) as fetch, \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(p.main(['--fetch-slides=-Ab_1', '--output', str(self.directory)]), 0)
        fetch.assert_called_once_with('-Ab_1', self.directory)

    def test_worker_mode_rejects_bad_arguments(self):
        output = ['--output', str(self.directory)]
        with patch('process.fetch_slides') as fetch, contextlib.redirect_stderr(io.StringIO()):
            for argv in (['--fetch-slides=', *output], ['--fetch-slides=a/b', *output],
                         ['--fetch-slides=a?b', *output], ['--fetch-slides=Ab\n', *output],
                         ['--fetch-slides=Ab'], ['--fetch-slides=Ab', '--output', str(self.directory / 'absent')]):
                with self.subTest(argv=argv):
                    self.assertEqual(p.main(argv), 2)
            with self.assertRaises(SystemExit) as raised:
                p.main(['--fetch-slides=', '--preview', *output])
            self.assertEqual(raised.exception.code, 2)
        fetch.assert_not_called()


def slides(total, videos=()):
    return [{'slide': n, 'kind': 'video'} if n in videos else
            {'slide': n, 'kind': 'image', 'file': f'slide-{n:02d}.jpg'} for n in range(1, total + 1)]


class SlidePreparationTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.work = Path(scratch.name).resolve()
        install_stub_vision(self.work)
        self.adapter = p.InstagramSlideAdapter(self.work, 'run', None)
        sleeper = patch('process.time.sleep')
        self.sleep = sleeper.start()
        self.addCleanup(sleeper.stop)
        self.fetches = []
        self.unread, self.error = set(), 'unreadable'

    def worker(self, result, files=None):
        """A stand-in for both subprocesses: the fetch worker, then the OCR helper."""
        def run(cmd, **kwargs):
            if Path(cmd[0]).name == 'vision-ocr':
                done = fixture_visual_command(cmd)
                report = json.loads(done.stdout)
                for row in report['frames']:
                    if row['image'] in self.unread:
                        row['error'] = self.error
                done.stdout = json.dumps(report)
                return done
            self.fetches.append((cmd, kwargs))
            if isinstance(result, BaseException):
                raise result
            directory = Path(cmd[cmd.index('--output') + 1])
            names = files
            if names is None:
                rows = (result.get('slides') or []) if isinstance(result, dict) else []
                names = [row['file'] for row in rows if isinstance(row, dict) and isinstance(row.get('file'), str)]
            for name in names:
                (directory / name).write_bytes(JPEG + name.encode())
            if isinstance(result, subprocess.CompletedProcess):
                return result
            return subprocess.CompletedProcess(cmd, 0, json.dumps(result), '')
        return patch('process.bounded_run', side_effect=run)

    def fetched(self, total, videos=(), *, code='Ab_1', caption='A caption'):
        return {'outcome': 'fetched', 'shortcode': code, 'caption': caption, 'expected': total,
                'slides': slides(total, videos)}

    def fetch(self, result, code='Ab_1', files=None):
        with self.worker(result, files):
            return self.adapter.fetch({'source_id': f'instagram-{code}'})

    def receipt(self, code='Ab_1'):
        return self.work / 'assets' / f'instagram-{code}' / 'prepared.json'

    def test_complete_carousel_is_ready(self):
        result = self.fetch(self.fetched(8, caption='See github.com/example/tool'))
        self.assertEqual((result['kind'], result['media_kind'], result['platform']),
                         ('ready', 'carousel', 'instagram'))
        self.assertEqual(result['media_kind_evidence']['origin'], 'metadata')
        assets = result['assets']
        self.assertEqual([frame['slide'] for frame in assets['frames']], list(range(1, 9)))
        self.assertEqual((assets['slides_expected'], assets['slides_read'], assets['slide_source']), (8, 8, 'fetched'))
        self.assertEqual(assets['gaps'], ['No transcript: this is an image post.'])
        self.assertEqual(assets['caption'], 'See github.com/example/tool')
        self.assertEqual(Path(assets['ocr']).parent, self.receipt().parent / 'run-slides')
        report = json.loads(Path(assets['ocr']).read_text())
        self.assertIn('github_repo', [c['kind'] for c in report['candidates']])
        video = p.PublicInstagramAdapter(self.work, self.work, 'later')
        self.assertEqual(video._receipt(self.receipt(), 'instagram-Ab_1'), result)

    def test_slides_without_text_are_still_ready(self):
        result = self.fetch(self.fetched(2))
        report = json.loads(Path(result['assets']['ocr']).read_text())
        self.assertEqual([row['lines'] for row in report['frames']], [[], []])
        self.assertEqual(result['kind'], 'ready')

    def test_video_slide_or_unreadable_slide_is_partial(self):
        result = self.fetch(self.fetched(8, videos=(3,)))
        assets = result['assets']
        self.assertEqual((result['kind'], result['media_kind'], assets['slides_read'], assets['slides_expected']),
                         ('partial', 'mixed', 7, 8))
        self.assertIn('Slide 3 is a video and was not read.', assets['gaps'])
        self.unread = {'slide-02.jpg'}
        result = self.fetch(self.fetched(3, code='B'), code='B')
        self.assertEqual((result['kind'], result['media_kind'], result['assets']['slides_read']),
                         ('partial', 'carousel', 2))
        self.assertEqual(result['assets']['gaps'],
                         ['No transcript: this is an image post.', 'Slide 2 could not be read.'])

    def test_slide_with_an_empty_error_is_not_counted_as_read(self):
        self.unread, self.error = {'slide-02.jpg'}, ''
        result = self.fetch(self.fetched(2))
        self.assertEqual((result['kind'], result['assets']['slides_read']), ('partial', 1))
        self.assertIn('Slide 2 could not be read.', result['assets']['gaps'])

    def test_single_photo_is_an_image(self):
        result = self.fetch(self.fetched(1))
        self.assertEqual((result['kind'], result['media_kind']), ('ready', 'image'))

    def test_screenshots_are_always_partial(self):
        directory = self.work / 'assets' / 'instagram-Ab_1' / 'shots'
        directory.mkdir(parents=True)
        image = directory / 'slide-01.jpg'
        image.write_bytes(JPEG)
        with self.worker({}):
            result = self.adapter.finish('instagram-Ab_1', directory, [{'slide': 1, 'path': str(image)}],
                                         caption='', expected=1, source='screenshots', media_kind='carousel',
                                         gaps=['A given gap.'], extra={'screenshot_sha256': ['x']})
        self.assertEqual(result['kind'], 'partial')
        self.assertEqual(result['assets']['screenshot_sha256'], ['x'])
        self.assertIn('A given gap.', result['assets']['gaps'])

    def test_video_post_is_handed_back(self):
        self.assertEqual(self.fetch({'outcome': 'video'}), {'kind': 'video'})
        self.assertFalse(self.receipt().exists())

    def test_worker_gets_the_code_as_one_argument_after_the_gap(self):
        self.adapter.last_request = time.monotonic()
        self.fetch({'outcome': 'video'}, code='-Ab_1')
        (cmd, kwargs), = self.fetches
        self.assertIn('--fetch-slides=-Ab_1', cmd)
        self.assertEqual(kwargs['timeout'], 300)
        self.assertEqual(kwargs['deadline'], self.adapter.deadline)
        self.assertTrue(2 < self.sleep.call_args_list[0].args[0] <= 3)
        self.assertGreaterEqual(time.monotonic(), self.adapter.last_request)

    def test_unsafe_source_identity_runs_nothing(self):
        for sid in ('instagram-../x', 'instagram-', 'tiktok-1', 'instagram-a\n'):
            with self.subTest(sid=sid), self.worker({}):
                self.assertEqual(self.adapter.fetch({'source_id': sid}), {'kind': 'identity-conflict'})
        self.assertEqual(self.fetches, [])

    def test_failed_fetch_writes_no_receipt(self):
        saved = ['slide-01.jpg', 'slide-02.jpg']
        for outcome in ('rate-limit', 'post-unavailable', 'carousel-not-readable', 'timeout', 'network',
                        'identity-conflict', 'carousel-fetch-unavailable', 'local-slide-write-error'):
            with self.subTest(outcome):
                self.adapter = p.InstagramSlideAdapter(self.work, f'run-{outcome}', None)
                self.assertEqual(self.fetch({'outcome': outcome}, files=saved), {'kind': outcome})
                self.assertFalse(self.receipt().exists())
        # A retry starts in its own directory, so the leftover slides are never picked up.
        self.adapter = p.InstagramSlideAdapter(self.work, 'retry', None)
        result = self.fetch(self.fetched(1))
        self.assertEqual([Path(f['path']).parent.name for f in result['assets']['frames']], ['retry-slides'])

    def test_broken_worker_is_a_setup_error(self):
        broken = subprocess.CompletedProcess([], 1, json.dumps({'outcome': 'carousel-fetch-unavailable'}), 'boom')
        garbage = [subprocess.CompletedProcess([], 0, text, '') for text in ('', 'noise', '[' * 100000)]
        for index, result in enumerate([broken, *garbage, [], {}, {'outcome': 'new'}, {'outcome': ['video']}]):
            with self.subTest(index=index):
                self.adapter.run_id = f'run-{index}'
                expected = {'kind': 'local-fetch-setup-error', **({'detail': 'boom'} if result is broken else {})}
                self.assertEqual(self.fetch(result), expected)
        self.assertEqual(self.adapter.refused, set())

    def test_worker_limits_and_timeouts(self):
        for index, (error, kind) in enumerate((
                (p.BudgetExceeded('source-time-limit'), 'timeout'),
                (p.BudgetExceeded('source-disk-limit'), 'carousel-not-readable'),
                (p.BudgetExceeded('metadata-output-limit'), 'carousel-not-readable'),
                (subprocess.TimeoutExpired('worker', 300), 'timeout'),
                (OSError('no spawn'), 'local-preparation-error'))):
            with self.subTest(index=index):
                self.adapter.run_id = f'run-{index}'
                self.assertEqual(self.fetch(error), {'kind': kind})

    def test_worker_output_is_not_trusted(self):
        self.assertEqual(self.fetch(self.fetched(1, code='other')), {'kind': 'identity-conflict'})
        good = self.fetched(2)
        first, second = good['slides']
        outside = self.work / 'slide-02.jpg'
        outside.write_bytes(JPEG)
        cases = [
            {'slides': [first, {**second, 'file': '../slide-02.jpg'}]},
            {'slides': [first, {**second, 'file': str(outside)}]},
            {'slides': [first, {**second, 'file': 'slide-01.jpg'}]},
            {'slides': [first, {**second, 'file': 'slide-02.mp4'}]},
            {'slides': [first, {**second, 'file': 'slide-02.jpg\n'}]},
            {'slides': [first, {**second, 'file': 7}]},
            {'slides': [first, {**second, 'kind': 'audio'}]},
            {'slides': [first, {**second, 'slide': 3, 'file': 'slide-03.jpg'}]},
            {'slides': [first, first]}, {'slides': [first]}, {'slides': [first, 'slide']}, {'slides': None},
            {'slides': [{**first, 'slide': True}, second]},
            {'expected': 0, 'slides': []}, {'expected': 21, 'slides': slides(21)}, {'expected': True},
            {'expected': None}, {'caption': None},
            {'slides': slides(2, videos=(1, 2))},
        ]
        for index, change in enumerate(cases):
            with self.subTest(change=change):
                self.adapter.run_id = f'run-{index}'
                self.assertEqual(self.fetch({**good, **change}), {'kind': 'local-preparation-error'})
        self.adapter.run_id = 'missing'
        self.assertEqual(self.fetch(good, files=['slide-01.jpg']), {'kind': 'local-preparation-error'})

        def link(cmd, **kwargs):
            directory = Path(cmd[cmd.index('--output') + 1])
            (directory / 'slide-01.jpg').write_bytes(JPEG)
            (directory / 'slide-02.jpg').symlink_to(outside)
            return subprocess.CompletedProcess(cmd, 0, json.dumps(good), '')
        self.adapter.run_id = 'linked'
        with patch('process.bounded_run', side_effect=link):
            self.assertEqual(self.adapter.fetch({'source_id': 'instagram-Ab_1'}),
                             {'kind': 'local-preparation-error'})
        self.assertFalse(self.receipt().exists())

    def test_two_refused_posts_stop_further_fetches(self):
        refusal = {'outcome': 'carousel-fetch-unavailable'}
        self.fetch({'outcome': 'post-unavailable'}, code='gone')
        self.fetch(refusal, code='A')
        self.assertEqual(self.fetch({'outcome': 'video'}, code='V'), {'kind': 'video'})
        self.fetch(refusal, code='B')
        self.assertEqual(len(self.fetches), 4)
        self.assertEqual(self.fetch(self.fetched(1, code='C'), code='C'), SKIPPED)
        self.assertEqual(len(self.fetches), 4)
        self.assertEqual(self.adapter.refused, {'instagram-A', 'instagram-B'})

    def test_missing_ocr_helper_is_found_before_fetching(self):
        (self.work / 'bin' / 'vision-ocr').unlink()
        self.assertEqual(self.fetch(self.fetched(1)), {'kind': 'local-ocr-setup-error'})
        self.assertEqual(self.fetches, [])

    def test_post_with_no_readable_image_does_not_blame_the_ocr_helper(self):
        self.unread = {'slide-01.jpg', 'slide-02.jpg'}
        self.assertEqual(self.fetch(self.fetched(2)), {'kind': 'slide-images-unreadable'})
        self.assertFalse(self.receipt().exists())

    def test_broken_ocr_helper_writes_no_receipt(self):
        with patch('process.read_frames', side_effect=p.VisionSetupError('helper failed')):
            self.assertEqual(self.fetch(self.fetched(1)), {'kind': 'local-ocr-setup-error'})
        self.assertFalse(self.receipt().exists())


SKIPPED = {'kind': 'carousel-fetch-skipped'}
PNG = b'\x89PNG\r\n\x1a\n synthetic '


class ScreenshotFolderTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.base = Path(scratch.name).resolve()
        self.work = self.base / 'work'
        self.work.mkdir()
        install_stub_vision(self.work)
        self.vault = self.base / 'vault'
        self.vault.mkdir()
        self.root = self.vault / 'slides'
        self.capture = {'source_id': 'instagram-Ab-_1', 'saved_at': '2026-12-20T23:30:00-05:00'}
        self.folder = self.root / '2026-12-20 Ab-_1'
        self.adapter = p.InstagramSlideAdapter(self.work, 'run', self.root)

    def add(self, *names, data=None, folder=None):
        folder = folder or self.folder
        folder.mkdir(parents=True, exist_ok=True)
        for name in names:
            (folder / name).write_bytes(PNG + name.encode() if data is None else data)

    def read(self, run_id='run'):
        def worker(cmd, **kwargs):
            self.assertEqual(Path(cmd[0]).name, 'vision-ocr')
            return fixture_visual_command(cmd)
        self.adapter.run_id = run_id
        with patch('process.bounded_run', side_effect=worker):
            return self.adapter.from_folder(self.capture)

    def snapshot(self):
        return {path.name: path.read_bytes() for path in self.folder.iterdir()}

    def test_screenshots_become_partial_evidence(self):
        names = [f'IMG_{n}.PNG' for n in range(1, 6)]
        self.add(*names)
        before = self.snapshot()
        result = self.read()
        assets = result['assets']
        self.assertEqual((result['kind'], result['media_kind'], result['media_kind_evidence']['origin']),
                         ('partial', 'carousel', 'user-confirmed'))
        self.assertEqual((assets['slides_expected'], assets['slides_read'], assets['slide_source']),
                         (None, 5, 'screenshots'))
        self.assertEqual(assets['gaps'], ['No transcript: this is an image post.',
                                          '5 screenshots supplied, total unknown.'])
        self.assertEqual(assets['screenshot_sha256'],
                         [hashlib.sha256(before[name]).hexdigest() for name in names])
        copies = [Path(frame['path']) for frame in assets['frames']]
        self.assertEqual([path.name for path in copies], [f'slide-{n:02d}.png' for n in range(1, 6)])
        self.assertEqual({path.parent for path in copies}, {self.work / 'assets' / 'instagram-Ab-_1' / 'run-slides'})
        self.assertEqual([path.read_bytes() for path in copies], [before[name] for name in names])
        self.assertEqual(self.snapshot(), before)
        p.verify_visual_evidence(assets, 'instagram-Ab-_1', self.work)

    def test_names_sort_by_number(self):
        self.add('IMG_1001.PNG', 'img_1000.png', 'IMG_999.PNG', 'b.png', 'B.png')
        listed = [path.name for path in p.read_slides_folder(self.folder)['images']]
        # A case-insensitive disk keeps only one of b.png and B.png.
        self.assertEqual(listed[-3:], ['IMG_999.PNG', 'img_1000.png', 'IMG_1001.PNG'])
        self.assertEqual(len(listed), len(list(self.folder.iterdir())))

    def test_unfinished_files_keep_the_save_waiting(self):
        self.add('IMG_1.PNG', 'IMG_2.PNG')
        for name in ('IMG_3.PNG', '.IMG_3.PNG.icloud'):
            with self.subTest(name=name):
                self.add(name, data=b'' if not name.startswith('.') else b'placeholder')
                self.assertEqual(self.read(name.strip('.')), {'kind': 'slides-not-synced'})
                (self.folder / name).unlink()
        self.add('IMG_3.PNG')
        lstat, opener, opened = Path.lstat, Path.open, []

        def dataless(path):
            info = lstat(path)
            if path.name != 'IMG_3.PNG':
                return info
            return SimpleNamespace(st_mode=info.st_mode, st_size=info.st_size, st_flags=0x40000000)

        def record(path, *args, **kwargs):
            opened.append(path.name)
            return opener(path, *args, **kwargs)

        # Only the file system can set the dataless flag, so it is reported for one file here.
        with patch.object(Path, 'lstat', dataless), patch.object(Path, 'open', record):
            self.assertEqual(self.read('dataless'), {'kind': 'slides-not-synced'})
        self.assertNotIn('IMG_3.PNG', opened)
        self.assertFalse((self.work / 'assets').exists())

    def test_files_that_change_before_the_copy_keep_the_save_waiting(self):
        changes = {'vanished': Path.unlink,
                   'shorter': lambda path: path.write_bytes(PNG),
                   'emptied': lambda path: path.write_bytes(b''),
                   'replaced': lambda path: path.write_bytes(b'x' * path.stat().st_size)}
        helper = self.adapter._helper
        for name, change in changes.items():
            with self.subTest(name):
                self.add('IMG_1.PNG')

                def alter(change=change):
                    change(self.folder / 'IMG_1.PNG')
                    return helper()

                # The helper check runs between listing and copying.
                with patch.object(self.adapter, '_helper', side_effect=alter):
                    self.assertEqual(self.read(name), {'kind': 'slides-not-synced'})
        self.assertFalse((self.work / 'assets' / 'instagram-Ab-_1' / 'prepared.json').exists())

    def test_screenshot_rewritten_at_the_same_size_is_refused(self):
        self.add('IMG_1.PNG')
        path = self.folder / 'IMG_1.PNG'
        listed = path.lstat()
        self.assertEqual(p.read_screenshot(path, listed), (PNG + b'IMG_1.PNG', 'png'))
        path.write_bytes(PNG + b'IMG_2.PNG')
        os.utime(path, ns=(listed.st_atime_ns, listed.st_mtime_ns + 10**9))
        self.assertEqual(path.stat().st_size, listed.st_size)
        self.assertIsNone(p.read_screenshot(path, listed))

    def test_screenshot_evicted_after_listing_is_not_opened(self):
        self.add('IMG_1.PNG')
        helper, lstat, evicted = self.adapter._helper, Path.lstat, []

        def flagged(path):
            info = lstat(path)
            if path.name not in evicted:
                return info
            return SimpleNamespace(st_mode=info.st_mode, st_size=info.st_size, st_mtime_ns=info.st_mtime_ns,
                                   st_flags=0x40000000)

        def evict():
            evicted.append('IMG_1.PNG')
            return helper()

        # The helper check runs between listing and copying; opening an evicted file would wait on a download.
        with patch.object(Path, 'lstat', flagged), patch.object(self.adapter, '_helper', side_effect=evict), \
                patch('process.os.open', side_effect=AssertionError('opened an evicted file')):
            self.assertEqual(self.read(), {'kind': 'slides-not-synced'})
        self.assertEqual(evicted, ['IMG_1.PNG'])

    @unittest.skipIf(os.geteuid() == 0, 'root can read everything')
    def test_unreadable_root_counts_as_no_folder(self):
        self.add('IMG_1.PNG')
        self.root.chmod(0)
        try:
            self.assertIsNone(self.read())
        finally:
            self.root.chmod(0o700)

    @unittest.skipIf(os.geteuid() == 0, 'root can read everything')
    def test_unreadable_post_folder_keeps_the_save_waiting(self):
        self.add('IMG_1.PNG')
        self.folder.chmod(0)
        try:
            self.assertEqual(self.read(), {'kind': 'slides-not-synced'})
        finally:
            self.folder.chmod(0o700)

    @unittest.skipIf(os.geteuid() == 0, 'root can read everything')
    def test_unreadable_image_keeps_the_save_waiting(self):
        self.add('IMG_1.PNG')
        (self.folder / 'IMG_1.PNG').chmod(0)
        self.assertEqual(self.read(), {'kind': 'slides-not-synced'})

    def test_other_files_are_ignored_and_reported(self):
        self.add('clip.mov', 'notes.txt', '.DS_Store', data=b'not an image')
        (self.folder / 'sub.png').mkdir()
        self.assertIsNone(self.read())
        self.add('IMG_1.PNG')
        result = self.read()
        self.assertEqual(result['assets']['slides_read'], 1)
        self.assertEqual(result['assets']['gaps'][1:], ['1 screenshot supplied, total unknown.',
                                                        '2 files in the folder were not supported images.'])

    def test_nothing_to_use_returns_none(self):
        self.assertIsNone(self.read())
        self.folder.mkdir(parents=True)
        self.assertIsNone(self.read())
        self.add('IMG_1.PNG')
        self.adapter.slides_root = None
        self.assertIsNone(self.read())
        self.assertIsNone(self.adapter.offer_folder(self.capture))

    def test_over_limit_folder_waits(self):
        self.add(*[f'IMG_{n}.PNG' for n in range(21)])
        self.assertEqual(self.read(), {'kind': 'screenshots-over-limit'})
        for path in self.folder.iterdir():
            path.unlink()
        self.add('IMG_1.PNG')
        with (self.folder / 'IMG_1.PNG').open('r+b') as stream:
            stream.truncate(20 * 1024**2 + 1)
        self.assertEqual(self.read(), {'kind': 'screenshots-over-limit'})
        for n in range(1, 14):
            self.add(f'IMG_{n}.PNG')
            with (self.folder / f'IMG_{n}.PNG').open('r+b') as stream:
                stream.truncate(20 * 1024**2)
        self.assertEqual(self.read(), {'kind': 'screenshots-over-limit'})
        self.assertFalse((self.work / 'assets').exists())

    def test_local_failures_are_named(self):
        self.add('IMG_1.PNG')
        self.adapter.deadline = time.monotonic() - 1
        self.assertEqual(self.read('late'), {'kind': 'timeout'})
        self.adapter.deadline = None
        with patch('process.read_frames', side_effect=p.BudgetExceeded('source-time-limit')):
            self.assertEqual(self.read('slow-ocr'), {'kind': 'timeout'})
        self.assertEqual(self.read('taken')['kind'], 'partial')
        self.assertEqual(self.read('taken'), {'kind': 'local-preparation-error'})
        self.capture['source_id'] = 'instagram-../x'
        self.assertEqual(self.read('unsafe'), {'kind': 'identity-conflict'})
        self.assertIsNone(self.adapter.offer_folder(self.capture))
        self.capture['source_id'] = 'instagram-Ab-_1'
        receipt = self.work / 'assets' / 'instagram-Ab-_1' / 'prepared.json'
        receipt.unlink()
        receipt.symlink_to(self.base / 'elsewhere.json')
        self.assertEqual(self.read('linked'), {'kind': 'local-assets-unavailable'})
        receipt.unlink()
        (self.work / 'bin' / 'vision-ocr').unlink()
        self.assertEqual(self.read('no-helper'), {'kind': 'local-ocr-setup-error'})

    def test_links_cannot_reach_outside_the_folder(self):
        outside = self.base / 'outside'
        self.add('IMG_9.PNG', folder=outside)
        self.add('IMG_1.PNG')
        (self.folder / 'IMG_2.PNG').symlink_to(outside / 'IMG_9.PNG')
        listing = p.read_slides_folder(self.folder)
        self.assertEqual(([path.name for path in listing['images']], listing['ignored']), (['IMG_1.PNG'], 1))
        linked = self.root / '2026-12-20 Cd'
        linked.symlink_to(outside, target_is_directory=True)
        self.capture['source_id'] = 'instagram-Cd'
        self.assertIsNone(self.read())
        self.assertIsNone(self.adapter.offer_folder(self.capture))
        other = self.base / 'other-vault'
        other.mkdir()
        (other / 'slides').symlink_to(self.root, target_is_directory=True)
        self.adapter.slides_root = other / 'slides'
        self.capture['source_id'] = 'instagram-Ab-_1'
        self.assertIsNone(self.read())
        self.assertIsNone(self.adapter.offer_folder(self.capture))

    def test_folder_is_created_once(self):
        self.assertEqual(self.adapter.offer_folder(self.capture), self.folder)
        self.assertTrue(self.folder.is_dir())
        later = {**self.capture, 'saved_at': '2026-12-22T08:00:00Z'}
        self.assertEqual(self.adapter.offer_folder(later), self.folder)
        self.assertEqual(list(self.root.iterdir()), [self.folder])
        with self.assertRaises(p.InputError):
            self.adapter.offer_folder({'source_id': 'instagram-New', 'saved_at': '../../x'})
        self.assertEqual(list(self.root.iterdir()), [self.folder])

    def test_missing_vault_is_not_recreated(self):
        self.adapter.slides_root = self.base / 'gone' / 'slides'
        self.assertIsNone(self.adapter.offer_folder(self.capture))
        self.assertFalse((self.base / 'gone').exists())

    def test_post_id_match_is_exact_and_prefers_images(self):
        self.add('IMG_1.PNG', folder=self.root / '2026-11-30 ab-_1')
        self.add('IMG_1.PNG', folder=self.root / '2026-12-01 xAb-_1')
        self.assertIsNone(p.slides_folder(self.root, 'instagram-Ab-_1'))
        empty = self.root / '2026-12-01 Ab-_1'
        empty.mkdir()
        self.folder.mkdir()
        self.assertEqual(p.slides_folder(self.root, 'instagram-Ab-_1'), empty)
        # Choosing the empty folder over one still syncing would fetch, or make evidence without those images.
        self.add('.IMG_1.PNG.icloud', data=b'placeholder')
        self.assertEqual(p.slides_folder(self.root, 'instagram-Ab-_1'), self.folder)
        (self.folder / '.IMG_1.PNG.icloud').unlink()
        self.add('IMG_1.PNG')
        self.assertEqual(p.slides_folder(self.root, 'instagram-Ab-_1'), self.folder)


NOT_VIDEO = 'ERROR: There is no video in this post'
LOGIN = 'ERROR: The webpage request was redirected to the login page'
REFUSAL = {'outcome': 'carousel-fetch-unavailable'}
WAIT = {'kind': 'carousel-fetch-unavailable'}


class SlideRoutingTests(unittest.TestCase):
    """Real adapters throughout; only the subprocesses they start are replaced."""
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        base = Path(scratch.name).resolve()
        self.work = base / 'work'
        self.work.mkdir()
        install_stub_vision(self.work)
        (base / 'vault').mkdir()
        self.root = base / 'vault' / 'slides'
        self.slides, self.videos, self.calls = {}, {}, []
        self.now = datetime(2026, 12, 20, 12, tzinfo=timezone.utc)
        self.runs = 0
        self.new_adapter()
        sleeper = patch('process.time.sleep')
        self.sleep = sleeper.start()
        self.addCleanup(sleeper.stop)
        worker = patch('process.bounded_run', side_effect=self.command)
        worker.start()
        self.addCleanup(worker.stop)

    def new_adapter(self):
        self.runs += 1
        self.run_id = f'run-{self.runs}'
        self.adapter = p.MediaAdapter(self.work, self.work, self.run_id, slides_root=self.root)

    def command(self, cmd, **kwargs):
        done = subprocess.CompletedProcess(cmd, 0, '', '')
        fetch = next((arg for arg in cmd if arg.startswith('--fetch-slides=')), None)
        if fetch:
            code = fetch.partition('=')[2]
            self.calls.append(('slides', code))
            answer = self.slides[code]
            if answer == 'ready':
                (Path(cmd[cmd.index('--output') + 1]) / 'slide-01.jpg').write_bytes(JPEG)
                answer = {'outcome': 'fetched', 'shortcode': code, 'caption': '', 'expected': 1, 'slides': slides(1)}
            done.stdout = json.dumps(answer)
        elif '--dump-single-json' in cmd:
            code = p.urlsplit(cmd[-1]).path.strip('/').split('/')[-1]
            self.calls.append(('video', code))
            answer = self.videos[code]
            if isinstance(answer, BaseException):
                raise answer
            if isinstance(answer, str) and answer != 'ready':
                done.returncode, done.stderr = 1, answer
            else:
                done.stdout = json.dumps({'id': code} if answer == 'ready' else answer)
        elif '--load-info-json' in cmd:
            (Path(cmd[-1]).parent / 'media.mp4').write_bytes(b'synthetic video')
        elif cmd[0] == 'ffprobe':
            done.stdout = '{"format":{"duration":"1"},"streams":[{"codec_type":"audio"}]}'
        elif '--transcribe' in cmd:
            Path(cmd[-1]).write_text('{"text":"speech","segments":[]}')
        else:
            return fixture_visual_command(cmd)
        return done

    def capture(self, link, saved_at='2026-12-01T00:00:00Z'):
        return {'original_url': f'https://www.instagram.com/{link}', 'saved_at': saved_at, 'context': ''}

    def prepare(self, link, **extra):
        """Resolve and prepare one save with a fresh adapter; returns its result and the network calls."""
        self.new_adapter()
        self.calls = []
        capture = self.capture(link)
        resolution = self.adapter.resolve(capture)
        result = self.adapter.prepare({**capture, 'retrieval_url': p.clean_url(capture['original_url']),
                                       **resolution, **extra})
        # The markers are for the queue, whose tests go through run_batch.
        return {key: value for key, value in result.items()
                if key not in {'slide_attempt', 'screenshots_wanted'}}, self.calls

    def run_batch(self, captures, cache):
        self.new_adapter()
        self.calls = []
        self.now += timedelta(days=1)
        selected = p.select_batch(captures, cache, self.now)
        return p.run_batch(selected, self.adapter.prepare, cache, self.run_id,
                           resolve=self.adapter.resolve, now=self.now)

    def folder(self, code):
        return p.slides_folder(self.root, f'instagram-{code}')

    def screenshot(self, code, data=PNG):
        folder = self.root / f'2026-12-01 {code}'
        folder.mkdir(parents=True, exist_ok=True)
        (folder / 'IMG_1.PNG').write_bytes(data)

    def test_post_link_uses_slides_first(self):
        self.slides['A'] = 'ready'
        result, calls = self.prepare('p/A/')
        self.assertEqual((result['kind'], result['media_kind'], calls), ('ready', 'image', [('slides', 'A')]))
        self.slides['V'], self.videos['V'] = {'outcome': 'video'}, 'ready'
        result, calls = self.prepare('p/V/')
        self.assertEqual((result['kind'], result['media_kind'], calls),
                         ('ready', 'video', [('slides', 'V'), ('video', 'V')]))
        self.assertFalse(self.root.exists())

    def test_reel_link_never_fetches_slides_when_it_is_a_video(self):
        for path in ('reel', 'reels', 'tv'):
            with self.subTest(path):
                self.videos[path] = 'ready'
                result, calls = self.prepare(f'{path}/{path}/')
                self.assertEqual((result['kind'], result['media_kind'], calls), ('ready', 'video', [('video', path)]))

    def test_link_from_the_middle_of_a_carousel_fetches_the_whole_post(self):
        self.slides['A'] = 'ready'
        result, calls = self.prepare('p/A/?img_index=3')
        self.assertEqual((result['kind'], calls), ('ready', [('slides', 'A')]))

    def test_reel_link_with_no_video_uses_slides(self):
        for code, answer in (('A', NOT_VIDEO), ('B', {'_type': 'playlist', 'id': 'B'})):
            self.slides[code], self.videos[code] = 'ready', answer
            result, calls = self.prepare(f'reel/{code}/')
            self.assertEqual((result['kind'], calls), ('ready', [('video', code), ('slides', code)]))
        for code, answer, kind in (('L', LOGIN, 'login'), ('T', subprocess.TimeoutExpired('metadata', 90), 'timeout'),
                                   ('M', 'ERROR: something else', 'ambiguous')):
            with self.subTest(kind):
                self.videos[code] = answer
                expected = {'kind': kind, **({'detail': answer} if isinstance(answer, str) else {})}
                self.assertEqual(self.prepare(f'reel/{code}/'), (expected, [('video', code)]))
        self.assertFalse(self.root.exists())

    def test_share_link_to_a_carousel_uses_slides(self):
        self.videos['S'], self.slides['A'] = {'_type': 'playlist', 'id': 'A'}, 'ready'
        result, calls = self.prepare('share/S/')
        self.assertEqual((result['kind'], result['media_kind'], calls),
                         ('ready', 'image', [('video', 'S'), ('slides', 'A')]))

    def test_share_link_to_a_reel_asks_once(self):
        self.videos['S'] = {'id': 'R'}
        result, calls = self.prepare('share/reel/S/')
        self.assertEqual((result['kind'], result['media_kind'], calls), ('ready', 'video', [('video', 'S')]))

    def test_share_link_without_a_post_id_still_closes(self):
        self.videos['S'] = NOT_VIDEO
        entry, = self.run_batch([self.capture('share/S/')], p.new_cache())['attempts']
        self.assertEqual((entry['blocked_reason'], self.calls), ('not-video', [('video', 'S')]))

    def test_closed_share_carousel_is_recovered_by_reopening(self):
        capture, cache = self.capture('share/S/'), p.new_cache()
        entry = p.initial_entry({**capture, 'source_id': 'instagram-A'})
        p.save_entry(cache, p.apply_result(entry, {'kind': 'blocked', 'blocked_reason': 'not-video',
                                                   'evidence': 'Recorded before share links used slides.'}, 'old'))
        p.reopen_sources(cache, {'instagram-A'})
        self.videos['A'], self.slides['A'] = NOT_VIDEO, 'ready'
        entry, = self.run_batch([capture, self.capture('p/A/', '2026-12-02T00:00:00Z')], cache)['attempts']
        self.assertEqual((entry['source_id'], entry['outcome']), ('instagram-A', 'ready'))
        self.assertIn(('slides', 'A'), self.calls)

    def test_refused_post_link_still_tries_video_once(self):
        self.slides['A'], self.videos['A'] = REFUSAL, 'ready'
        result, calls = self.prepare('p/A/')
        self.assertEqual((result['kind'], calls), ('ready', [('slides', 'A'), ('video', 'A')]))
        self.assertIsNone(self.folder('A'))
        for code, answer in (('B', NOT_VIDEO), ('C', LOGIN), ('D', 'ERROR: something else')):
            with self.subTest(answer):
                self.slides[code], self.videos[code] = REFUSAL, answer
                self.assertEqual(self.prepare(f'p/{code}/'), (WAIT, [('slides', code), ('video', code)]))
                self.assertTrue(self.folder(code).is_dir())
        for code, answer, kind in (('E', 'HTTP Error 429', 'rate-limit'), ('F', 'network is unreachable', 'network')):
            with self.subTest(kind):
                self.slides[code], self.videos[code] = REFUSAL, answer
                self.assertEqual(self.prepare(f'p/{code}/')[0], {'kind': kind, 'detail': answer})

    def test_login_from_a_post_known_to_be_a_video_is_unchanged(self):
        self.slides['A'], self.videos['A'] = {'outcome': 'video'}, LOGIN
        self.assertEqual(self.prepare('p/A/')[0], {'kind': 'login', 'detail': LOGIN})
        self.assertIsNone(self.folder('A'))

    def test_paths_that_blame_each_other_wait(self):
        for link in ('p/A/', 'reel/B/'):
            with self.subTest(link):
                code = link.split('/')[1]
                self.slides[code], self.videos[code] = {'outcome': 'video'}, NOT_VIDEO
                result, calls = self.prepare(link)
                self.assertEqual((result, len(calls)), (WAIT, 2))
                self.assertTrue(self.folder(code).is_dir())

    def test_slide_failures_offer_a_folder_unless_retrying_or_local(self):
        for index, (outcome, kind, offered) in enumerate((
                ('post-unavailable', 'post-unavailable', True), ('carousel-not-readable', 'carousel-not-readable', True),
                ('timeout', 'timeout', True), ('identity-conflict', 'identity-conflict', True),
                ('rate-limit', 'rate-limit', False), ('network', 'network', False),
                ('unknown', 'local-fetch-setup-error', False),
                ('local-slide-write-error', 'local-slide-write-error', False))):
            for path in ('p', 'reel'):
                with self.subTest(outcome=outcome, path=path):
                    code = f'{path}{index}'
                    self.slides[code], self.videos[code] = {'outcome': outcome}, NOT_VIDEO
                    self.assertEqual(self.prepare(f'{path}/{code}/')[0], {'kind': kind})
                    self.assertEqual(self.folder(code) is not None, offered)

    def test_unreadable_slide_images_offer_a_folder(self):
        self.slides['A'] = 'ready'
        with patch('process.read_frames', side_effect=p.UnreadableImages('no image could be read')):
            self.assertEqual(self.prepare('p/A/'), ({'kind': 'slide-images-unreadable'}, [('slides', 'A')]))
        self.assertTrue(self.folder('A').is_dir())

    def test_folder_that_cannot_be_made_keeps_the_result(self):
        self.root.write_text('a file is in the way')
        self.slides['A'], self.videos['A'] = REFUSAL, NOT_VIDEO
        self.assertEqual(self.prepare('p/A/')[0], WAIT)

    def test_folder_images_skip_every_download(self):
        for link in ('p/A/', 'reel/B/'):
            with self.subTest(link):
                code = link.split('/')[1]
                self.screenshot(code)
                result, calls = self.prepare(link)
                self.assertEqual((result['kind'], result['assets']['slide_source'], calls),
                                 ('partial', 'screenshots', []))

    def test_receipt_is_reused_unless_a_refresh_is_requested(self):
        self.slides['A'] = 'ready'
        first, _ = self.prepare('p/A/')
        self.screenshot('A', b'')
        self.assertEqual(self.prepare('p/A/'), (first, []))
        self.assertEqual(self.prepare('p/A/', refresh_requested=True), ({'kind': 'slides-not-synced'}, []))
        Path(first['assets']['frames'][0]['path']).unlink()
        self.assertEqual(self.prepare('p/A/'), ({'kind': 'local-assets-unavailable'}, []))

    def test_clock_and_deadline_are_shared_with_the_video_path(self):
        self.slides['A'], self.videos['A'] = REFUSAL, NOT_VIDEO
        self.prepare('p/A/')
        waits = [call.args[0] for call in self.sleep.call_args_list]
        self.assertEqual(waits[0], 0)
        self.assertTrue(2 < waits[1] <= 3)
        adapter = self.adapter
        self.assertEqual(adapter.slides.last_request, adapter.instagram.last_request)
        adapter.slides.deadline = 0
        adapter.resolve(self.capture('p/B/'))
        self.assertEqual(adapter.slides.deadline, adapter.instagram.deadline)
        self.assertGreater(adapter.slides.deadline, time.monotonic())

    def test_slides_wait_three_seconds_after_a_slow_video_attempt(self):
        clock, started = [1000.0], []

        def command(cmd, **kwargs):
            done = self.command(cmd, **kwargs)
            if self.calls[-1][0] not in [kind for kind, _, _ in started]:
                begun = clock[0]
                if '--dump-single-json' in cmd:
                    clock[0] += 5
                started.append((self.calls[-1][0], begun, clock[0]))
            return done

        self.slides['A'], self.videos['A'] = REFUSAL, NOT_VIDEO
        self.videos['R'] = LOGIN
        self.sleep.side_effect = lambda seconds: clock.__setitem__(0, clock[0] + seconds)
        with patch('process.time.monotonic', side_effect=lambda: clock[0]), \
                patch('process.bounded_run', side_effect=command):
            self.prepare('reel/A/')
            (_, _, video_end), (_, slides_begin, _) = started
            self.assertEqual(slides_begin - video_end, 3)
            # Between two reels the gap still counts from the start of the first request.
            started.clear()
            self.prepare('reel/R/')
            self.sleep.reset_mock()
            self.adapter.prepare({'source_id': 'instagram-R', 'retrieval_url': 'https://www.instagram.com/reel/R/'})
            self.assertEqual([call.args[0] for call in self.sleep.call_args_list], [0])

    def test_broken_or_slow_fetch_of_a_post_link_tries_video_once(self):
        for outcome, kind, offered in (('unknown', 'local-fetch-setup-error', False), ('timeout', 'timeout', True)):
            for index, (answer, expected) in enumerate((
                    ('ready', 'ready'), ('HTTP Error 429', 'rate-limit'), ('network is unreachable', 'network'),
                    (NOT_VIDEO, kind), (LOGIN, kind), ('ERROR: something else', kind))):
                with self.subTest(kind=kind, answer=answer):
                    code = f'{outcome}{index}'
                    self.slides[code], self.videos[code] = {'outcome': outcome}, answer
                    result, calls = self.prepare(f'p/{code}/')
                    self.assertEqual((result['kind'], calls), (expected, [('slides', code), ('video', code)]))
                    self.assertEqual(self.folder(code) is not None, offered and expected != 'ready')

    def test_failing_slide_saves_do_not_starve_a_waiting_reel(self):
        captures = [self.capture(f'p/C{n}/', f'2026-11-{n + 1:02d}T00:00:00Z') for n in range(10)]
        captures.append(self.capture('reel/R/', '2026-11-20T00:00:00Z'))
        self.videos.update({f'C{n}': NOT_VIDEO for n in range(10)}, R='ERROR: something else')
        cache, missed = p.new_cache(), False
        for run, outcome in enumerate(('unknown', 'unknown', 'unknown', 'timeout', 'timeout', 'identity-conflict')):
            self.slides.update({f'C{n}': {'outcome': outcome} for n in range(10)})
            tried = [entry['source_id'] for entry in self.run_batch(captures, cache)['attempts']]
            with self.subTest(run=run):
                # Ten saves fill a run, so the reel can be passed over, but never twice in a row.
                self.assertTrue('instagram-R' in tried or not missed)
            missed = 'instagram-R' not in tried
        entries = p.entries_by_source(cache)
        self.assertIn('last_attempt_at', entries['instagram-R'])
        self.assertFalse(any('slide_attempt' in entry for entry in entries.values()))

    def test_failing_screenshots_give_up_their_turn(self):
        self.screenshot('A')
        (self.work / 'bin' / 'vision-ocr').unlink()
        entry, = self.run_batch([self.capture('reel/A/')], p.new_cache())['attempts']
        self.assertEqual((entry['temporary_reason'], entry['last_attempt_at']),
                         ('local-ocr-setup-error', self.now.isoformat()))

    def test_finished_download_of_a_post_link_resumes_without_a_slide_request(self):
        self.slides['A'], self.videos['A'] = {'outcome': 'video'}, 'ready'

        def interrupted(cmd, **kwargs):
            if '--transcribe' in cmd:
                raise subprocess.TimeoutExpired('transcribe', 300)
            return self.command(cmd, **kwargs)

        with patch('process.bounded_run', side_effect=interrupted):
            self.assertEqual(self.prepare('p/A/')[0], {'kind': 'timeout'})
        self.slides['A'] = {'outcome': 'post-unavailable'}
        result, calls = self.prepare('p/A/')
        self.assertEqual((result['kind'], result['media_kind'], calls), ('ready', 'video', []))

    def test_unfinished_download_of_a_post_link_still_asks_for_slides(self):
        self.slides['A'], self.videos['A'] = {'outcome': 'video'}, 'ready'

        def interrupted(cmd, **kwargs):
            if '--load-info-json' in cmd:
                raise subprocess.TimeoutExpired('download', 180)
            return self.command(cmd, **kwargs)

        with patch('process.bounded_run', side_effect=interrupted):
            self.assertEqual(self.prepare('p/A/')[0], {'kind': 'timeout'})
        self.assertEqual(self.prepare('p/A/')[1], [('slides', 'A'), ('video', 'A')])

    def test_reel_that_once_used_slides_keeps_taking_turns(self):
        captures, cache = [self.capture('reel/A/')], p.new_cache()
        self.slides['A'], self.videos['A'] = REFUSAL, NOT_VIDEO
        self.run_batch(captures, cache)
        self.videos['A'] = 'ERROR: something else'
        entry, = self.run_batch(captures, cache)['attempts']
        self.assertEqual((entry['temporary_reason'], entry['last_attempt_at']), ('ambiguous', self.now.isoformat()))
        stamp = entry['last_attempt_at']
        self.videos['A'] = 'network is unreachable'
        entry, = self.run_batch(captures, cache)['attempts']
        self.assertEqual((entry['temporary_reason'], entry['last_attempt_at']), ('network', stamp))

    def test_skipped_post_keeps_its_turn_when_its_video_attempt_fails(self):
        captures, cache = [self.capture('p/A/')], p.new_cache()
        self.slides['A'], self.videos['A'] = REFUSAL, NOT_VIDEO
        self.run_batch(captures, cache)
        stamp = self.now.isoformat()
        self.videos['A'] = subprocess.TimeoutExpired('metadata', 90)
        with patch('process.InstagramSlideAdapter.fetch', return_value=SKIPPED):
            entry, = self.run_batch(captures, cache)['attempts']
        self.assertEqual((entry['temporary_reason'], entry['last_attempt_at']), ('timeout', stamp))

    def test_rate_limit_keeps_a_carousels_place(self):
        captures = [self.capture('p/A/', '2026-11-01T00:00:00Z'), self.capture('reel/R/', '2026-11-02T00:00:00Z')]
        self.videos.update(A=NOT_VIDEO, R='ERROR: something else')
        for answer in ('rate-limit', 'network'):
            with self.subTest(answer):
                cache = p.new_cache()
                self.slides['A'] = REFUSAL
                self.run_batch(captures, cache)
                stamp = self.now.isoformat()
                self.slides['A'] = {'outcome': answer}
                self.assertEqual(self.run_batch(captures, cache)['attempts'][-1]['temporary_reason'], answer)
                self.assertEqual(p.entries_by_source(cache)['instagram-A']['last_attempt_at'], stamp)
                # The reel took its turn in the same run as the carousel, so the older save is first again.
                self.assertEqual([c['source_id'] for c in p.select_batch(captures, cache, self.now)],
                                 ['instagram-A', 'instagram-R'])
                fresh = p.new_cache()
                self.run_batch(captures[:1], fresh)
                self.assertNotIn('last_attempt_at', p.entries_by_source(fresh)['instagram-A'])

    def test_refusal_lets_reels_continue_but_rate_limit_stops(self):
        captures = [self.capture('p/A/'), self.capture('reel/R/', '2026-12-02T00:00:00Z')]
        self.videos.update(A=LOGIN, R='ready')
        for answer, kinds, unattempted in ((REFUSAL, ['carousel-fetch-unavailable', None], []),
                                           ({'outcome': 'rate-limit'}, ['rate-limit'], ['instagram-R'])):
            with self.subTest(answer):
                self.slides['A'] = answer
                manifest = self.run_batch(captures, p.new_cache())
                self.assertEqual([entry['temporary_reason'] for entry in manifest['attempts']], kinds)
                self.assertEqual((manifest['unattempted'], manifest['messages']), (unattempted, []))

    def test_only_post_specific_failures_retire(self):
        for kind in ('post-unavailable', 'carousel-not-readable'):
            with self.subTest(kind):
                self.slides[kind] = {'outcome': kind}
                captures, cache = [self.capture(f'p/{kind}/')], p.new_cache()
                outcomes = [self.run_batch(captures, cache)['attempts'][0]['outcome'] for _ in range(3)]
                self.assertEqual(outcomes, [None, None, 'blocked'])
                entry, = p.entries_by_source(cache).values()
                self.assertEqual(entry['blocked_reason'], 'retrieval-failed')
                self.assertIn(kind, entry['evidence'])
                self.assertEqual(p.select_batch(captures, cache, self.now), [])
        self.slides['refused'], self.videos['refused'] = REFUSAL, NOT_VIDEO
        self.screenshot('empty', b'')
        self.screenshot('huge')
        with (self.root / '2026-12-01 huge' / 'IMG_1.PNG').open('r+b') as stream:
            stream.truncate(p.SLIDE_BYTES + 1)
        waiting = {'refused': 'carousel-fetch-unavailable', 'empty': 'slides-not-synced',
                   'huge': 'screenshots-over-limit'}
        for code, kind in waiting.items():
            with self.subTest(kind):
                captures, cache = [self.capture(f'p/{code}/')], p.new_cache()
                for _ in range(4):
                    entry, = self.run_batch(captures, cache)['attempts']
                    self.assertEqual((entry['temporary_reason'], entry['outcome'], entry['ambiguous_failures']),
                                     (kind, None, 0))
                self.assertEqual(len(p.select_batch(captures, cache, self.now)), 1)

    def test_waiting_carousels_take_turns(self):
        captures = [self.capture(f'p/C{n:02d}/', f'2026-11-{n + 1:02d}T00:00:00Z') for n in range(12)]
        for n in range(12):
            self.slides[f'C{n:02d}'], self.videos[f'C{n:02d}'] = REFUSAL, NOT_VIDEO
        cache = p.new_cache()

        def order(extra=()):
            return [c['source_id'].removeprefix('instagram-')
                    for c in p.select_batch([*captures, *extra], cache, self.now)]

        asked = []
        for _ in range(6):
            self.run_batch(captures, cache)
            asked.append([code for kind, code in self.calls if kind == 'slides'])
        # Two refusals end each run's fetches. New saves go first, then the ones that were passed over.
        self.assertEqual(asked, [['C00', 'C01'], ['C10', 'C11'], ['C02', 'C03'], ['C04', 'C05'],
                                 ['C06', 'C07'], ['C08', 'C09']])
        # Once each has been refused, the oldest refusal is next.
        self.assertEqual(order()[:4], ['C00', 'C01', 'C10', 'C11'])
        new = self.capture('p/New/', '2026-12-19T00:00:00Z')
        self.assertEqual(order([new])[:3], ['New', 'C00', 'C01'])

    def refuse_two(self):
        """Use up this run's fetches, as two refused posts do."""
        self.adapter.slides.refused = {'instagram-X', 'instagram-Y'}

    def test_healthy_carousel_gets_its_turn_after_two_refused_ones(self):
        captures = [self.capture(f'p/{code}/', f'2026-11-0{n}T00:00:00Z') for n, code in
                    enumerate(('Dead1', 'Dead2', 'Good'), 1)]
        self.slides.update(Dead1=REFUSAL, Dead2=REFUSAL, Good='ready')
        self.videos.update({code: NOT_VIDEO for code in ('Dead1', 'Dead2', 'Good')})
        cache = p.new_cache()
        first = self.run_batch(captures, cache)['attempts']
        self.assertEqual([(entry['temporary_reason'], 'last_attempt_at' in entry) for entry in first],
                         [('carousel-fetch-unavailable', True)] * 2 + [('carousel-fetch-skipped', False)])
        second = self.run_batch(captures, cache)['attempts']
        self.assertEqual((second[0]['source_id'], second[0]['outcome']), ('instagram-Good', 'ready'))

    def test_skipped_post_link_still_tries_video_once(self):
        for index, (answer, expected) in enumerate((
                ('ready', 'ready'), (NOT_VIDEO, 'carousel-fetch-skipped'), (LOGIN, 'carousel-fetch-skipped'),
                ('ERROR: something else', 'carousel-fetch-skipped'), ('HTTP Error 429', 'rate-limit'),
                ('network is unreachable', 'network'),
                (subprocess.TimeoutExpired('metadata', 90), 'timeout'))):
            with self.subTest(answer=answer):
                code = f'S{index}'
                self.videos[code] = answer
                self.new_adapter()
                self.refuse_two()
                self.calls = []
                cache, capture = p.new_cache(), self.capture(f'p/{code}/')
                manifest = p.run_batch(p.select_batch([capture], cache, self.now), self.adapter.prepare, cache,
                                       self.run_id, resolve=self.adapter.resolve, now=self.now)
                entry, = manifest['attempts']
                self.assertEqual(entry['temporary_reason'] or entry['outcome'], expected)
                self.assertEqual((self.calls, manifest['messages']), ([('video', code)], []))
                self.assertNotIn('last_attempt_at', entry)
        self.assertFalse(self.root.exists())

    def test_skipped_reel_link_waits_without_a_folder(self):
        self.videos['A'] = NOT_VIDEO
        self.new_adapter()
        self.refuse_two()
        self.assertEqual(self.adapter.prepare({'source_id': 'instagram-A',
                                               'retrieval_url': 'https://www.instagram.com/reel/A/'})['kind'],
                         'carousel-fetch-skipped')
        self.assertFalse(self.root.exists())

    def test_skipping_keeps_an_earlier_turn_and_never_closes_a_save(self):
        captures, cache = [self.capture('p/A/')], p.new_cache()
        self.slides['A'], self.videos['A'] = REFUSAL, NOT_VIDEO
        self.run_batch(captures, cache)
        stamp = self.now.isoformat()
        for _ in range(4):
            self.new_adapter()
            self.refuse_two()
            self.now += timedelta(days=1)
            manifest = p.run_batch(p.select_batch(captures, cache, self.now), self.adapter.prepare, cache,
                                   self.run_id, resolve=self.adapter.resolve, now=self.now)
            entry, = manifest['attempts']
            self.assertEqual((entry['temporary_reason'], entry['outcome'], entry['ambiguous_failures'],
                              entry['last_attempt_at']), ('carousel-fetch-skipped', None, 0, stamp))

    def test_waiting_reels_keep_their_saved_order(self):
        captures = [self.capture(f'reel/R{n}/', f'2026-11-{n + 1:02d}T00:00:00Z') for n in range(3)]
        self.videos.update({f'R{n}': 'ERROR: something else' for n in range(3)})
        cache = p.new_cache()
        self.run_batch(captures[1:], cache)
        self.run_batch(captures, cache)
        self.assertEqual([c['source_id'] for c in p.select_batch(captures, cache, self.now)],
                         ['instagram-R0', 'instagram-R1', 'instagram-R2'])
        # A tried reel now goes behind an untried one, even an older tried one.
        new = self.capture('reel/New/', '2026-12-19T00:00:00Z')
        self.assertEqual([c['source_id'] for c in p.select_batch([*captures, new], cache, self.now)],
                         ['instagram-New', 'instagram-R0', 'instagram-R1', 'instagram-R2'])
        self.assertTrue(all('last_attempt_at' in entry for entry in cache['urls'].values()))

    def test_turns_compare_moments_not_text(self):
        captures = [self.capture('p/A/'), self.capture('p/B/')]
        cache = p.new_cache()
        for capture, tried in zip(captures, ('2026-12-20T09:00:00+00:00', '2026-12-20T10:00:00+05:00')):
            entry = p.initial_entry({**capture, 'source_id': p.source_id(capture['original_url'])})
            p.save_entry(cache, {**entry, 'attempted': True, 'last_attempt_at': tried})
        self.assertEqual([c['source_id'] for c in p.select_batch(captures, cache, self.now)],
                         ['instagram-B', 'instagram-A'])

    def test_turn_is_forgotten_when_the_save_stops_waiting(self):
        captures = [self.capture('p/A/')]
        self.slides['A'], self.videos['A'] = REFUSAL, NOT_VIDEO
        cache = p.new_cache()
        entry, = self.run_batch(captures, cache)['attempts']
        self.assertEqual(entry['last_attempt_at'], self.now.isoformat())
        reopened = copy.deepcopy(cache)
        p.reopen_sources(reopened, {'instagram-A'})
        self.slides['A'] = 'ready'
        self.assertEqual(self.run_batch(captures, cache)['attempts'][0]['outcome'], 'ready')
        for state in (reopened, cache):
            self.assertNotIn('last_attempt_at', p.entries_by_source(state)['instagram-A'])

    def test_existing_blocked_carousel_is_not_selected(self):
        capture = self.capture('p/A/')
        cache = p.new_cache()
        entry = p.initial_entry({**capture, 'source_id': 'instagram-A'})
        p.save_entry(cache, p.apply_result(entry, {'kind': 'blocked', 'blocked_reason': 'not-video',
                                                   'evidence': 'Recorded before slides were supported.'}, 'old'))
        self.assertEqual(p.select_batch([capture], cache, self.now), [])
        p.reopen_sources(cache, {'instagram-A'})
        self.assertEqual(len(p.select_batch([capture], cache, self.now)), 1)



def png(shade):
    """A valid one-pixel PNG whose bytes differ for each shade."""
    def chunk(kind, data):
        return struct.pack('>I', len(data)) + kind + data + struct.pack('>I', zlib.crc32(kind + data))
    return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', 1, 1, 8, 0, 0, 0, 0))
            + chunk(b'IDAT', zlib.compress(bytes([0, shade]))) + chunk(b'IEND', b''))


FOLDER_HELP = ('Instagram refused the slide fetch. Add screenshots to the listed folder, '
               'or check for a newer instaloader.')


UNREADABLE = 'The slides folder in the vault cannot be read. Check it in Finder.'


class SlideCommandTests(unittest.TestCase):
    """The real command against a temporary vault; only the subprocesses it starts are replaced."""
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        base = Path(scratch.name).resolve()
        self.work, self.vault, self.model = base / 'work', base / 'vault', base / 'model'
        for directory in (self.work, self.vault, self.model):
            directory.mkdir()
        install_stub_vision(self.work)
        (self.model / 'config.json').write_text('{}')
        (self.model / 'weights.safetensors').write_text('fixture')
        self.config = base / 'config.json'
        self.config.write_text(json.dumps({'vault': str(self.vault), 'model': str(self.model)}))
        self.inbox, self.notes, self.root = self.vault / 'inbox.md', self.vault / 'notes', self.vault / 'slides'
        self.cache = self.work / 'url-cache.json'
        self.slides, self.videos = {}, {}
        for patcher in (patch('process.time.sleep'), patch('process.bounded_run', side_effect=self.command)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def command(self, cmd, **kwargs):
        done = subprocess.CompletedProcess(cmd, 0, '', '')
        fetch = next((arg for arg in cmd if arg.startswith('--fetch-slides=')), None)
        if fetch:
            code = fetch.partition('=')[2]
            answer = self.slides[code]
            if isinstance(answer, int):
                rows = [{'slide': n, 'kind': 'image', 'file': f'slide-{n:02d}.png'} for n in range(1, answer + 1)]
                for row in rows:
                    (Path(cmd[cmd.index('--output') + 1]) / row['file']).write_bytes(png(row['slide']))
                answer = {'outcome': 'fetched', 'shortcode': code, 'caption': 'A caption', 'expected': answer,
                          'slides': rows}
            done.stdout = json.dumps(answer)
        elif '--dump-single-json' in cmd:
            done.returncode, done.stderr = 1, self.videos[p.urlsplit(cmd[-1]).path.strip('/').split('/')[-1]]
        else:
            self.assertEqual(Path(cmd[0]).name, 'vision-ocr')
            done = fixture_visual_command(cmd)
            report = json.loads(done.stdout)
            for row in report['frames']:
                if row['image'] == 'slide-02.png':
                    row['lines'] = [{'text': 'Synthetic slide text', 'confidence': 0.9}]
            done.stdout = json.dumps(report)
        return done

    def save(self, *links):
        self.inbox.write_text(p.HEADER + '\n' + ''.join(
            f'2026-12-{day:02d}T09:00:00-05:00 | https://www.instagram.com/{link}\n'
            for day, link in enumerate(links, 1)))

    def screenshots(self, code, *numbers):
        folder = self.root / f'2026-12-01 {code}'
        folder.mkdir(parents=True, exist_ok=True)
        for number in numbers:
            (folder / f'IMG_{number}.PNG').write_bytes(png(number))
        return folder

    def run_main(self, *extra):
        with contextlib.redirect_stdout(io.StringIO()) as output, contextlib.redirect_stderr(io.StringIO()) as error:
            code = p.main(['--config', str(self.config), '--work-dir', str(self.work), *extra])
        return code, output.getvalue(), error.getvalue()

    def prepare(self, *extra):
        code, output, error = self.run_main(*extra)
        self.assertEqual((code, error), (0, ''))
        return json.loads(output)

    def publish(self, *pending):
        """Publish what an agent would write for these prepared entries."""
        def current(path):
            return p.url_hash(path.read_text()) if path.exists() else None
        bundle = {'notes': [{'source_id': entry['source_id'], 'preparation_run_id': entry['preparation_run_id'],
                             'expected_sha256': current(self.notes / f"{entry['source_id']}.md"),
                             'title': 'Synthetic carousel', 'claim': 'Claim', 'verdict': 'Verdict',
                             'artifacts': 'Slide 2', 'next_action': 'Try it.'} for entry in pending]}
        path = self.work / 'bundle.json'
        path.write_text(json.dumps(bundle))
        return self.run_main('--publish', str(path))

    def entry(self, code='Ab_1'):
        return p.entries_by_source(p.read_cache(self.cache))[f'instagram-{code}']

    def files(self):
        return {str(path): path.read_bytes() for root in (self.vault, self.work)
                for path in root.rglob('*') if path.is_file()}

    def test_carousel_goes_from_inbox_to_published_note(self):
        self.save('p/Ab_1/')
        self.slides['Ab_1'] = 3
        before = self.inbox.read_bytes()
        manifest = self.prepare()
        pending, = manifest['pending_notes']
        self.assertEqual((manifest['waiting_slides'], manifest['messages']), ([], []))
        self.assertEqual([Path(frame['path']).read_bytes() for frame in pending['assets']['frames']],
                         [png(n) for n in (1, 2, 3)])
        report = json.loads(Path(pending['assets']['ocr']).read_text())
        self.assertEqual([[line['text'] for line in row['lines']] for row in report['frames']],
                         [[], ['Synthetic slide text'], []])
        code, output, error = self.publish(pending)
        self.assertEqual((code, error), (0, ''))
        note = p.read_note(self.notes / 'instagram-Ab_1.md')['metadata']
        self.assertEqual((note['status'], note['media_kind']), ('ready', 'carousel'))
        summary = json.loads(output)['summary']
        self.assertEqual((summary['carousel_sources'], summary['known_media_sources']), (1, 1))
        self.assertEqual(self.inbox.read_bytes(), before)
        self.assertEqual(self.prepare()['pending_notes'], [])
        self.assertFalse(self.root.exists())

    def test_refused_fetch_reports_the_folder(self):
        self.save('p/Ab_1/', 'p/Cd_2/')
        for code in ('Ab_1', 'Cd_2'):
            self.slides[code], self.videos[code] = REFUSAL, NOT_VIDEO
        manifest = self.prepare()
        first, second = manifest['waiting_slides']
        self.assertEqual({key: value for key, value in first.items() if key != 'days_waiting'},
                         {'source_id': 'instagram-Ab_1', 'saved_at': '2026-12-01T09:00:00-05:00',
                          'reason': 'carousel-fetch-unavailable', 'folder': str(self.root / '2026-12-01 Ab_1')})
        self.assertIs(type(first['days_waiting']), int)
        self.assertEqual(second['source_id'], 'instagram-Cd_2')
        self.assertTrue(Path(first['folder']).is_dir())
        self.assertEqual(manifest['messages'], [FOLDER_HELP])
        self.assertEqual(json.loads(Path(manifest['manifest_path']).read_text()), manifest)
        self.screenshots('Ab_1', 1)
        (Path(second['folder']) / 'IMG_1.PNG').touch()
        manifest = self.prepare()
        self.assertEqual([(row['source_id'], row['reason']) for row in manifest['waiting_slides']],
                         [('instagram-Cd_2', 'slides-not-synced')])
        self.assertEqual(manifest['messages'], [])

    def test_save_whose_folder_could_not_be_made_is_listed(self):
        self.save('p/Ab_1/', 'reel/Re_2/')
        self.root.write_text('a file is in the way')
        self.slides['Ab_1'], self.videos['Ab_1'] = REFUSAL, NOT_VIDEO
        self.videos['Re_2'] = 'ERROR: something else'
        expected = [('instagram-Ab_1', 'carousel-fetch-unavailable', None)]

        def rows(manifest):
            return [(row['source_id'], row['reason'], row['folder']) for row in manifest['waiting_slides']]

        self.assertEqual(rows(self.prepare()), expected)
        # A later run that does not try it must still list it.
        cache = p.read_cache(self.cache)
        cache['retry_after'] = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
        p.write_cache(self.cache, cache)
        manifest = self.prepare()
        self.assertEqual((manifest['attempts'], rows(manifest)), ([], expected))
        cache['retry_after'] = None
        p.write_cache(self.cache, cache)
        self.slides['Ab_1'] = 2
        self.assertEqual(rows(self.prepare()), [])
        self.assertNotIn('screenshots_wanted', self.entry())

    def test_skipped_fetch_is_not_reported_as_refused(self):
        self.save('p/Ab_1/')
        self.videos['Ab_1'] = NOT_VIDEO
        folder = self.screenshots('Ab_1')
        # One save cannot use up a run's two refusals, so the skip itself is supplied here.
        with patch('process.InstagramSlideAdapter.fetch', return_value=SKIPPED):
            manifest = self.prepare()
        self.assertEqual([(row['reason'], row['folder']) for row in manifest['waiting_slides']],
                         [('carousel-fetch-skipped', str(folder))])
        self.assertEqual(manifest['summary']['waiting_reasons'], {'carousel-fetch-skipped': 1})
        self.assertEqual(manifest['messages'], [])

    def test_waiting_slides_are_dated_and_ordered(self):
        cache, now = p.new_cache(), datetime(2026, 12, 20, 12, tzinfo=timezone.utc)
        saves = {'Late': ('2026-12-18T01:00:00+05:00', None), 'Early': ('2026-12-17T19:30:00Z', None),
                 'Future': ('2026-12-21T00:00:00Z', None), 'Done': ('2026-12-01T00:00:00Z', 'partial'),
                 'NoFolder': ('2026-12-01T00:00:00Z', None)}
        for code, (saved_at, outcome) in saves.items():
            entry = p.initial_entry({'source_id': f'instagram-{code}', 'saved_at': saved_at,
                                     'original_url': f'https://www.instagram.com/p/{code}/'})
            p.save_entry(cache, {**entry, 'outcome': outcome})
            if code != 'NoFolder':
                self.screenshots(code)
        rows = p.waiting_slides(cache, self.root, now)
        self.assertEqual([(row['source_id'], row['days_waiting'], row['reason']) for row in rows],
                         [('instagram-Early', 2, 'never-attempted'), ('instagram-Late', 2, 'never-attempted'),
                          ('instagram-Future', 0, 'never-attempted')])
        self.assertEqual(p.waiting_slides(cache, self.vault / 'missing', now), [])

    def test_screenshots_added_after_preparation_are_prepared_again(self):
        self.save('p/Ab_1/')
        self.screenshots('Ab_1', 1, 2, 3)
        first, = self.prepare()['pending_notes']
        self.assertEqual(len(first['assets']['frames']), 3)
        again, = self.prepare()['pending_notes']
        self.assertEqual(again['preparation_run_id'], first['preparation_run_id'])
        self.screenshots('Ab_1', 4, 5)
        second, = self.prepare()['pending_notes']
        self.assertNotEqual(second['preparation_run_id'], first['preparation_run_id'])
        self.assertEqual([Path(frame['path']).read_bytes() for frame in second['assets']['frames']],
                         [png(n) for n in range(1, 6)])

    def test_changed_save_missing_from_the_inbox_keeps_its_evidence(self):
        self.save('p/Ab_1/')
        self.screenshots('Ab_1', 1)
        first, = self.prepare()['pending_notes']
        self.save()
        self.screenshots('Ab_1', 2)
        manifest = self.prepare()
        self.assertEqual(self.entry()['preparation_run_id'], first['preparation_run_id'])
        self.assertEqual(self.entry()['outcome'], 'partial')
        # Nothing can prepare it again, so it is reported instead of being offered for a note that would be refused.
        self.assertEqual(manifest['pending_notes'], [])
        row, = manifest['unavailable_evidence']
        self.assertEqual(row['source_id'], 'instagram-Ab_1')
        self.assertEqual(row['saved_at'], '2026-12-01T09:00:00-05:00')
        self.assertIn('no longer in inbox.md', row['message'])
        code, _, error = self.publish(first)
        self.assertEqual((code, error.strip()), (2, row['message']))
        self.save('p/Ab_1/')
        self.assertEqual(len(self.prepare()['pending_notes'][0]['assets']['frames']), 2)

    def test_changed_save_that_must_wait_is_not_offered(self):
        self.save('p/Ab_1/')
        self.screenshots('Ab_1', 1, 2, 3)
        self.assertEqual(len(self.prepare()['pending_notes']), 1)
        self.screenshots('Ab_1', 4)
        cache = p.read_cache(self.cache)
        cache['retry_after'] = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
        p.write_cache(self.cache, cache)
        manifest = self.prepare()
        self.assertEqual((manifest['selected'], manifest['attempts'], manifest['pending_notes']), ([], [], []))
        self.assertEqual(manifest['summary']['pending_notes'], 0)
        self.assertEqual([(row['source_id'], row['reason']) for row in manifest['waiting_slides']],
                         [('instagram-Ab_1', 'screenshots-changed')])
        self.assertEqual(manifest['summary']['waiting_reasons'], {'screenshots-changed': 1})
        # Once the wait is over, the save is prepared from the full folder.
        cache = p.read_cache(self.cache)
        cache['retry_after'] = None
        p.write_cache(self.cache, cache)
        pending, = self.prepare()['pending_notes']
        self.assertEqual(len(pending['assets']['frames']), 4)

    def test_what_counts_as_changed_screenshots(self):
        self.save('p/Ab_1/')
        folder = self.screenshots('Ab_1', 1, 2)
        self.prepare()
        entry = self.entry()

        def changed(**fields):
            return p.screenshots_changed({**entry, **fields}, self.root)

        self.assertFalse(changed())
        (folder / 'IMG_1.PNG').rename(folder / 'IMG_01.PNG')
        (folder / 'notes.txt').write_text('not an image')
        self.assertFalse(changed())
        (folder / 'IMG_01.PNG').rename(folder / 'IMG_3.PNG')
        self.assertTrue(changed())
        self.assertFalse(changed(processed=True))
        self.assertFalse(changed(outcome=None))
        self.assertFalse(changed(assets={**entry['assets'], 'slide_source': 'fetched'}))
        self.assertFalse(changed(assets={}))
        (folder / 'IMG_3.PNG').rename(folder / 'IMG_1.PNG')
        self.assertFalse(changed())
        (folder / 'IMG_2.PNG').write_bytes(png(9))
        self.assertTrue(changed())
        (folder / 'IMG_2.PNG').write_bytes(png(2))
        placeholder = folder / '.IMG_3.PNG.icloud'
        placeholder.write_bytes(b'placeholder')
        self.assertTrue(changed())
        placeholder.unlink()
        if os.geteuid():  # Root can read the folder whatever its mode.
            folder.chmod(0)
            try:
                self.assertTrue(changed())
            finally:
                folder.chmod(0o700)
        real = os.fstat

        def growing(descriptor):
            info = real(descriptor)
            return SimpleNamespace(st_size=info.st_size, st_mtime_ns=info.st_mtime_ns + 1)

        with patch('process.os.fstat', side_effect=growing):
            self.assertTrue(changed())
        for path in folder.glob('*.PNG'):
            path.unlink()
        self.assertFalse(changed())
        (folder / 'notes.txt').unlink()
        folder.rmdir()
        self.assertFalse(changed())

    def test_publish_refuses_when_screenshots_changed(self):
        self.save('p/Ab_1/', 'p/Cd_2/')
        self.screenshots('Ab_1', 1, 2, 3)
        self.screenshots('Cd_2', 1)
        first, second = sorted(self.prepare()['pending_notes'], key=lambda entry: entry['source_id'])
        self.screenshots('Ab_1', 4)
        (self.work / 'bundle.json').touch()
        before = self.files()
        code, output, error = self.publish(second, first)
        self.assertEqual((code, output), (2, ''))
        self.assertEqual(error, 'Screenshots for instagram-Ab_1 changed after preparation. '
                                'Run process.py again before publishing.\n')
        after = self.files()
        after[str(self.work / 'bundle.json')] = b''
        self.assertEqual(after, before)
        # A save outside the bundle does not hold up the others.
        code, _, error = self.publish(second)
        self.assertEqual((code, error), (0, ''))
        self.assertEqual([path.name for path in self.notes.iterdir()], ['instagram-Cd_2.md'])
        self.assertEqual(self.entry()['preparation_run_id'], first['preparation_run_id'])

    @unittest.skipIf(os.geteuid() == 0, 'root can read everything')
    def test_unreadable_slides_root_affects_no_other_save(self):
        self.save('p/Ab_1/', 'p/Cd_2/', 'reel/Re_3/')
        self.screenshots('Ab_1', 1)
        self.slides['Cd_2'], self.videos['Re_3'] = {'outcome': 'network'}, 'ERROR: something else'
        first, = self.prepare()['pending_notes']
        self.slides['Cd_2'] = 2
        for mode in (0, 0o400):  # Unlistable, then listable but with nothing in it reachable.
            with self.subTest(mode=mode):
                self.root.chmod(mode)
                try:
                    manifest = self.prepare()
                    published = self.publish(first)
                finally:
                    self.root.chmod(0o700)
                self.assertEqual(manifest['messages'], [UNREADABLE])
                reasons = {entry['source_id']: entry['temporary_reason'] or entry['outcome']
                           for entry in manifest['attempts']}
                self.assertEqual(reasons['instagram-Re_3'], 'ambiguous')
                self.assertEqual(self.entry('Cd_2')['outcome'], 'ready')
                # The finished evidence stays, but cannot be published until it can be compared.
                self.assertIn(first['preparation_run_id'],
                              [entry['preparation_run_id'] for entry in manifest['pending_notes']])
                self.assertEqual(published[0], 2)
                self.assertIn('Screenshots for instagram-Ab_1 changed', published[2])
        self.assertEqual(self.prepare()['messages'], [])
        self.assertEqual(self.publish(first)[::2], (0, ''))

    @unittest.skipIf(os.geteuid() == 0, 'root can read everything')
    def test_unreadable_post_folder_never_closes_its_save(self):
        self.save('p/Ab_1/')
        self.screenshots('Ab_1', 1)
        self.slides['Ab_1'] = {'outcome': 'post-unavailable'}
        folder, = self.root.iterdir()
        folder.chmod(0)
        try:
            for _ in range(4):
                manifest = self.prepare()
                self.assertIsNone(self.entry()['outcome'])
                self.assertEqual([row['reason'] for row in manifest['waiting_slides']], ['slides-not-synced'])
        finally:
            folder.chmod(0o700)
        self.assertEqual(self.prepare()['pending_notes'][0]['assets']['slide_source'], 'screenshots')

    @unittest.skipIf(os.geteuid() == 0, 'root can read everything')
    def test_unreadable_duplicate_folder_never_closes_its_save(self):
        self.save('p/Ab_1/')
        self.screenshots('Ab_1', 1)
        self.slides['Ab_1'] = {'outcome': 'post-unavailable'}
        folder, = self.root.iterdir()
        (self.root / '2000-01-01 Ab_1').mkdir()
        folder.chmod(0)
        try:
            for _ in range(4):
                manifest = self.prepare()
                self.assertIsNone(self.entry()['outcome'])
                self.assertEqual([(row['reason'], Path(row['folder']).name) for row in manifest['waiting_slides']],
                                 [('slides-not-synced', folder.name)])
        finally:
            folder.chmod(0o700)
        self.assertEqual(self.prepare()['pending_notes'][0]['assets']['slide_source'], 'screenshots')

    def test_missing_slides_root_is_not_unreadable(self):
        self.save()
        self.assertEqual(self.prepare()['messages'], [])
        self.assertFalse(self.root.exists())

    def test_reopen_uses_the_folder(self):
        self.save('p/Ab_1/')
        self.screenshots('Ab_1', 1, 2, 3)
        self.assertEqual(self.publish(*self.prepare()['pending_notes'])[0], 0)
        path = self.notes / 'instagram-Ab_1.md'
        path.write_text(path.read_text().replace('Try it.', 'My own step.')
                        .replace('## Human notes\n', '## Human notes\nMy decision.\n'))
        human = p.human_sections(p.read_note(path)['body'])
        self.screenshots('Ab_1', 4, 5)
        # A published note changes only when its owner asks.
        self.assertEqual(self.prepare()['pending_notes'], [])
        pending, = self.prepare('--reopen', 'instagram-Ab_1')['pending_notes']
        self.assertEqual(len(pending['assets']['frames']), 5)
        self.assertEqual(self.publish(pending)[::2], (0, ''))
        note = p.read_note(path)
        self.assertEqual(note['metadata']['preparation_run_id'], pending['preparation_run_id'])
        self.assertIn('My own step.', human['Next action'])
        self.assertIn('My decision.', human['Human notes'])
        self.assertEqual(p.human_sections(note['body']), human)

    def test_republish_keeps_text_under_the_owners_own_headings(self):
        self.save('p/Ab_1/')
        self.screenshots('Ab_1', 1)
        self.assertEqual(self.publish(*self.prepare()['pending_notes'])[0], 0)
        path = self.notes / 'instagram-Ab_1.md'
        text = path.read_text()
        start = text.index('## Next action')
        owned = ('## Next action\n\nTry it.\n\n## Steps\n1. First.\n\n### Detail\nMore.\n\n'
                 '## Human notes\nFirst thoughts.\n\n```\n## Role\nCopied prompt.\n```\n\nAfter the prompt.\n\n'
                 '## My follow-up\nSecond thoughts.  \n\n\nLast line without a newline')
        path.write_text(text[:start] + owned)
        for number in (2, 3):  # A second republish must not wear the text down either.
            self.screenshots('Ab_1', number)
            pending, = self.prepare('--reopen', 'instagram-Ab_1')['pending_notes']
            self.assertEqual(self.publish(pending)[::2], (0, ''))
            after = path.read_text()
            self.assertIn(pending['preparation_run_id'], after)
            self.assertEqual(after[after.index('## Next action'):], owned)

    def republished(self, protected):
        """Give a published note this text from its first protected heading on, then publish it twice more."""
        self.save('p/Ab_1/')
        self.screenshots('Ab_1', 1)
        self.assertEqual(self.publish(*self.prepare()['pending_notes'])[0], 0)
        path = self.notes / 'instagram-Ab_1.md'
        text = path.read_text()
        path.write_text(text[:text.index('## Next action')] + protected)
        for number in (2, 3):
            self.screenshots('Ab_1', number)
            pending, = self.prepare('--reopen', 'instagram-Ab_1')['pending_notes']
            self.assertEqual(self.publish(pending)[::2], (0, ''))
            text = path.read_text()
            self.assertIn(pending['preparation_run_id'], text)
        return text

    def test_republish_keeps_owner_text_that_reuses_the_agents_headings(self):
        mine = '## Claim\nMy claim.\n\n## Verdict and why\nMy verdict.\n\n## Artifacts and evidence\nMy links.  \n\n'
        owned = f'## Next action\nMy step.\n\n{mine}## Human notes\nMy thoughts.\n\n{mine}The end'
        text = self.republished(owned)
        self.assertTrue(text.endswith(owned))
        self.assertEqual(text.count('## Claim'), 3)

    def test_republish_keeps_both_sections_of_a_reordered_note(self):
        human = '## Human notes\nMy thoughts.\n\n## Claim\nMy claim.\n\n'
        action = '## Next action\nMy step.\n\n## Artifacts and evidence\nMy links.\n\n'
        self.assertTrue(self.republished(human + action).endswith(action + human))

    def test_republish_keeps_a_reordered_note_without_a_final_newline(self):
        human, action = '## Human notes\nMy thoughts.\n\n', '## Next action\nMy step.'
        self.assertTrue(self.republished(human + action).endswith(action + '\n' + human))

    def test_write_gate_allows_only_a_missing_final_newline(self):
        old = '## Human notes\nMine.\n\n## Next action\nMy step.'
        self.assertTrue(p.sections_preserved(old, '## Next action\nMy step.\n## Human notes\nMine.\n\n'))
        for new in ('## Next action\nMy step.\n\n## Human notes\nMine.\n\n',
                    '## Next action\nMy step\n## Human notes\nMine.\n\n',
                    '## Next action\nMy step.\n## Human notes\nMine.\n', '## Next action\nMy step.\n'):
            with self.subTest(new=new):
                self.assertFalse(p.sections_preserved(old, new))

    def test_republish_repeats_rather_than_drops_what_follows_a_protected_section(self):
        # Nothing shows whether an agent heading below an owner's section is the agent's text or theirs.
        action = '## Next action\nMy step.\n\n## Claim\nOld claim.\n\n'
        human = '## Human notes\nMy thoughts.\n'
        text = self.republished(action + human)
        self.assertTrue(text.endswith(action + human))
        self.assertEqual((text.count('## Claim'), text.count('Old claim.')), (2, 1))

    def test_write_gate_sees_text_under_the_owners_own_headings(self):
        self.save('p/Ab_1/')
        self.screenshots('Ab_1', 1)
        self.assertEqual(self.publish(*self.prepare()['pending_notes'])[0], 0)
        path = self.notes / 'instagram-Ab_1.md'
        plain = path.read_text()
        for heading in ('## Next action\n', '## Human notes\n'):
            with self.subTest(heading):
                owned = plain.replace(heading, heading + 'Mine.\n\n## My heading\nMore of mine.\n')
                path.write_text(owned)
                with self.assertRaises(p.ConflictError):
                    p.safe_write_note(path, owned.replace('More of mine.\n', ''), owned)
                self.assertEqual(path.read_text(), owned)

    def test_preview_creates_no_slides_folder(self):
        self.save('p/Ab_1/')
        self.notes.mkdir()
        preview = ('--preview', '--inbox', str(self.inbox), '--notes', str(self.notes))
        manifest = self.prepare(*preview)
        self.assertFalse(self.root.exists())
        self.assertFalse({'waiting_slides', 'messages'} & manifest.keys())
        self.screenshots('Ab_1', 1)
        self.prepare()
        self.screenshots('Ab_1', 2)
        # Preview only reports the queue, so a changed folder is left for the next real run.
        self.assertEqual(len(self.prepare(*preview)['pending_notes']), 1)
        self.assertEqual(self.entry()['outcome'], 'partial')


if __name__ == '__main__':
    unittest.main()
