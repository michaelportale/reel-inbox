"""Check privacy exclusions using synthetic paths in an isolated Git index."""
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(shutil.which('git'), 'Git is required to check ignore rules')
class GitIgnoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.repo = Path(self.temp.name)
        subprocess.run(['git', 'init', '--quiet', str(self.repo)], check=True)
        # Avoid relying on the owner's global excludes or macOS case folding.
        self.git = ['git', '-c', 'core.excludesFile=/dev/null',
                    '-c', 'core.ignorecase=false']
        (self.repo / '.gitignore').write_bytes((ROOT / '.gitignore').read_bytes())

    def ignored(self, paths):
        result = subprocess.run(
            self.git + ['check-ignore', '--no-index', '--stdin', '-z'],
            cwd=self.repo, input='\0'.join(paths) + '\0',
            text=True, capture_output=True, check=False,
        )
        self.assertIn(result.returncode, (0, 1), result.stderr)
        return set(result.stdout.rstrip('\0').split('\0')) if result.stdout else set()

    def assert_ignored(self, paths):
        self.assertEqual(self.ignored(paths), set(paths))

    def test_current_runtime_and_vault_outputs_are_ignored(self):
        self.assert_ignored([
            '.work/config.json', '.work/url-cache.json', '.work/manifest-run.json',
            '.work/review-bundle.json', '.work/assets/instagram-EXAMPLE/prepared.json',
            '.work/assets/instagram-EXAMPLE/run/metadata.json',
            '.work/assets/instagram-EXAMPLE/run/transcript.json',
            '.work/assets/instagram-EXAMPLE/run/frame-0001s.jpg',
            '.work/assets/instagram-EXAMPLE/run/media.mp4',
            'inbox.md', 'digest.md', 'profile.md', 'ledger.json', 'notes/instagram-EXAMPLE.md',
            'nested/notes/tiktok-123.md', 'transcripts/source.json',
            'media/source.mp4', 'models/weights.safetensors',
        ])

    def test_copied_breakdowns_and_runtime_records_are_ignored(self):
        self.assert_ignored([
            'inbox.md.before-change', 'digest.md.backup', 'profile.md.bak',
            'ledger.json.backup', 'ledger.json.abc.part', 'nested/ledger.json',
            'instagram-EXAMPLE.md', 'nested/tiktok-123.md', 'url-abc.md.backup',
            'github-acme--tool.md', 'nested/github-acme--tool.md.backup',
            'breakdowns/source.md', 'captures/links.txt', 'exports/review.csv',
            'reels/source.json', 'frames/frame.jpg',
            'metadata.json', 'prepared.json', 'resume.json', 'download-complete.json',
            'ocr.json', 'ocr.json.partial', 'nested/ocr.json',
            'url-cache.json.backup', 'manifest-run.json.before-change',
            'triage-run.json.backup', 'review-bundle.json', 'review-bundle-run.json',
            'bundle.json', 'BUNDLE.json', 'breakdown-source.md',
            'breakdown-source.json', 'breakdown-source.txt',
            'transcript.txt', 'source-transcript.md', 'transcript.csv',
            'transcript.jsonl', 'captions/source.txt', 'source.vtt', 'source.srt',
            'capture.log', 'digest.md.abc.part', 'media.mp4.part', 'source.ytdl',
            'source.info.json', 'source.description',
        ])

    def test_media_extensions_are_ignored_in_either_case(self):
        extensions = (
            'mp4', 'webm', 'mkv', 'mov', 'm4v', 'avi',
            'mp3', 'wav', 'm4a', 'aac', 'aif', 'aiff', 'flac', 'ogg', 'opus',
            'jpg', 'jpeg', 'png', 'webp', 'gif', 'heic', 'heif', 'avif',
        )
        self.assert_ignored([
            f'copied/source.{suffix}'
            for extension in extensions for suffix in (extension, extension.upper())
        ])

    def test_authentication_files_are_ignored_without_reading_them(self):
        self.assert_ignored([
            '.env', '.env.local', '.mcp.json', '.claude/settings.local.json',
            'cookies.txt', 'cookies.json', 'cookies.sqlite', 'cookies.sqlite-wal',
            'credentials-example.json', 'service-account-example.json',
            'id_rsa', 'id_ed25519', 'certificate.pem', 'private.key',
            'certificate.p12', 'certificate.pfx',
        ])

    def test_technical_source_docs_and_synthetic_tests_stay_trackable(self):
        paths = [
            '.gitignore', '.python-version', 'README.md', 'docs/setup.md',
            'process.py', 'requirements.txt', 'prompts/triage.md',
            'tests/test_process.py', 'tests/test_live.py', 'tests/test_media.py',
            'tests/test_gitignore.py', 'docs/ARCHITECTURE.md',
            'tests/fixtures/synthetic-source.json',
        ]
        self.assertEqual(self.ignored(paths), set())

    def test_normal_add_omits_private_outputs(self):
        for path in ['review-bundle.json', 'instagram-EXAMPLE.md', 'clip.MOV',
                     'cookies.json', 'technical.py']:
            (self.repo / path).write_text('Synthetic test data only.\n')
        subprocess.run(self.git + ['add', '--all'], cwd=self.repo, check=True)
        tracked = subprocess.check_output(
            ['git', 'ls-files'], cwd=self.repo, text=True,
        ).splitlines()
        self.assertEqual(tracked, ['.gitignore', 'technical.py'])


if __name__ == '__main__':
    unittest.main()
