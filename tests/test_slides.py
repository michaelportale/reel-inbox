"""Offline contracts for carousel slide evidence."""
import contextlib
import hashlib
import io
import json
from pathlib import Path
import sys
import tempfile
import time
from types import SimpleNamespace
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


if __name__ == '__main__':
    unittest.main()
