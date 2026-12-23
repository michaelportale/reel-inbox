"""Offline contracts for carousel slide evidence."""
import contextlib
import hashlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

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
                                                  PostChangedException=PostChanged)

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
        self.assertEqual(result, {'outcome': 'carousel-fetch-unavailable'})
        self.assertEqual((self.directory / 'slide-01.jpg').read_bytes(), b'earlier')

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
                self.assertEqual(self.fetch(post, responses)[0], {'outcome': outcome})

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
        self.unread = set()

    def worker(self, result, files=None):
        """A stand-in for both subprocesses: the fetch worker, then the OCR helper."""
        def run(cmd, **kwargs):
            if Path(cmd[0]).name == 'vision-ocr':
                done = fixture_visual_command(cmd)
                report = json.loads(done.stdout)
                for row in report['frames']:
                    if row['image'] in self.unread:
                        row['error'] = 'unreadable'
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
                        'identity-conflict', 'carousel-fetch-unavailable'):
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
                self.assertEqual(self.fetch(result), {'kind': 'local-fetch-setup-error'})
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
        self.assertEqual(self.fetch(self.fetched(1, code='C'), code='C'), {'kind': 'carousel-fetch-unavailable'})
        self.assertEqual(len(self.fetches), 4)
        self.assertEqual(self.adapter.refused, {'instagram-A', 'instagram-B'})

    def test_missing_ocr_helper_is_found_before_fetching(self):
        (self.work / 'bin' / 'vision-ocr').unlink()
        self.assertEqual(self.fetch(self.fetched(1)), {'kind': 'local-ocr-setup-error'})
        self.assertEqual(self.fetches, [])

    def test_broken_ocr_helper_writes_no_receipt(self):
        self.unread = {'slide-01.jpg'}
        self.assertEqual(self.fetch(self.fetched(1)), {'kind': 'local-ocr-setup-error'})
        self.assertFalse(self.receipt().exists())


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
        self.add('IMG_1.PNG')
        self.assertEqual(p.slides_folder(self.root, 'instagram-Ab-_1'), self.folder)


if __name__ == '__main__':
    unittest.main()
