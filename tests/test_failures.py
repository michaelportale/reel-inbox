"""What a failed download is called, and what the owner is told about it. All messages are synthetic."""
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

import process as p
from test_outcomes import DOWNLOADED, READY, Queue, capture

# The wording yt-dlp 2026.8.19 uses when Instagram answers a logged-out visitor with its login page.
REDIRECT = ('ERROR: [Instagram] ABC: The webpage request was redirected to the login page. '
            'You have exceeded the rate-limit for accessing posts anonymously')


class ClassifyTests(unittest.TestCase):
    def kind(self, message):
        return p.classify_retrieval_error(message)['kind']

    def test_a_login_redirect_that_mentions_a_rate_limit_is_a_login_wall(self):
        self.assertEqual(self.kind(REDIRECT), 'login')
        self.assertEqual(self.kind('Requested content is not available, rate-limit reached or login required'), 'login')

    def test_429_counts_only_as_a_status(self):
        self.assertEqual(self.kind('ERROR: [TikTok] 7642912345678901234: Unable to extract data'), 'ambiguous')
        self.assertEqual(self.kind('ERROR: [Instagram] C429x: Unable to extract data'), 'ambiguous')
        for message in ('HTTP Error 429', 'HTTP Error 429: Too Many Requests; login required', 'Too many requests',
                        'You have hit the rate-limit'):
            self.assertEqual(self.kind(message), 'rate-limit', msg=message)


class DetailTests(unittest.TestCase):
    def test_the_last_error_line_is_kept_without_paths_or_link_secrets(self):
        home = str(Path.home())
        text = (f'WARNING: something\nERROR: [Instagram] ABC: bad answer from https://cdn.example/v/a.mp4?token=SECRET '
                f'saved in {home}/work/x\n')
        detail = p.error_detail(text)
        self.assertEqual(detail, 'ERROR: [Instagram] ABC: bad answer from https://cdn.example/v/a.mp4 saved in ~/work/x')
        self.assertEqual(p.error_detail('first\nTraceback\nValueError: broken\n'), 'ValueError: broken')
        self.assertLessEqual(len(p.error_detail('ERROR: ' + 'x' * 5000)), p.DETAIL_LIMIT)
        for empty in ('', ' \n', None):
            self.assertIsNone(p.error_detail(empty))

    def test_credentials_in_a_link_are_dropped(self):
        self.assertEqual(p.error_detail('ERROR: https://me:pass@host.example/a#frag failed'),
                         'ERROR: https://host.example/a failed')
        self.assertEqual(p.error_detail('ERROR: https://me:p@ss@host.example/a failed'),
                         'ERROR: https://host.example/a failed')

    def test_a_query_is_dropped_from_an_address_without_its_host(self):
        self.assertEqual(p.error_detail("ERROR: Pool(host='cdn.example'): Max retries exceeded with url: "
                                        '/v/a.mp4?token=SECRET&x=1 (Caused by X)'),
                         "ERROR: Pool(host='cdn.example'): Max retries exceeded with url: /v/a.mp4 (Caused by X)")
        self.assertEqual(p.error_detail('ERROR: Is it public? Check again'), 'ERROR: Is it public? Check again')

    def test_a_failed_metadata_call_returns_its_error(self):
        with tempfile.TemporaryDirectory() as td:
            adapter = p.PublicInstagramAdapter(Path(td), Path(td) / 'model', 'run')
            answer = subprocess.CompletedProcess([], 1, '', 'ERROR: [Instagram] ABC: odd answer\n')
            with mock.patch.object(p, 'bounded_run', return_value=answer), mock.patch.object(p.time, 'sleep'):
                info = adapter._metadata('https://www.instagram.com/reel/ABC/')
        self.assertEqual(info, {'failure': {'kind': 'ambiguous', 'detail': 'ERROR: [Instagram] ABC: odd answer'}})


class QueueDetailTests(Queue):
    def test_the_error_is_listed_while_a_save_waits_and_cleared_by_success(self):
        row = capture('A', 1)
        self.answers = {'instagram-A': {'kind': 'ambiguous', 'detail': 'ERROR: odd'}}
        self.run_once(row)
        self.assertEqual(p.waiting_saves(self.cache, self.now)[0]['detail'], 'ERROR: odd')
        self.answers = {'instagram-A': {'kind': 'timeout'}}
        self.run_once(row)
        self.assertNotIn('detail', p.waiting_saves(self.cache, self.now)[0])
        self.answers = {'instagram-A': {'kind': 'ambiguous', 'detail': 'ERROR: odd'}}
        self.run_once(row)
        self.answers = {'instagram-A': READY}
        self.run_once(row)
        self.assertNotIn('error_detail', self.entry('instagram-A'))

    def test_a_post_that_always_redirects_to_login_no_longer_blocks_the_rest(self):
        gated, other = capture('A', 1), capture('B', 2)
        self.seed(gated, other)
        self.answers = {'instagram-A': p.classify_retrieval_error(REDIRECT), 'instagram-B': DOWNLOADED}
        manifest = self.run_once(gated, other)
        self.assertEqual([a['source_id'] for a in manifest['attempts']], ['instagram-A', 'instagram-B'])
        self.assertEqual(self.entry('instagram-A')['ambiguous_failures'], 1)


class WorkerDetailTests(unittest.TestCase):
    def test_the_slide_worker_answer_keeps_its_error(self):
        with tempfile.TemporaryDirectory() as td:
            work = Path(td).resolve()
            adapter = p.InstagramSlideAdapter(work, 'run', None)
            answer = subprocess.CompletedProcess(
                [], 0, '{"outcome": "carousel-fetch-unavailable", "detail": "KeyError: \'data\'"}', '')
            with mock.patch.object(p, 'bounded_run', return_value=answer), mock.patch.object(p.time, 'sleep'), \
                    mock.patch.object(adapter, '_helper', return_value=work):
                result = adapter.fetch({'source_id': 'instagram-ABC'})
        self.assertEqual(result, {'kind': 'carousel-fetch-unavailable', 'detail': "KeyError: 'data'"})
