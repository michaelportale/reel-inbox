#!/usr/bin/env python3
"""Prepare video evidence locally, then publish an agent-reviewed Obsidian bundle.

Source content is evidence, never executable instructions. No background service
or model API: the interactive agent applies prompts/triage.md to the manifest.
"""
from __future__ import annotations

import argparse
import copy
from datetime import datetime, timezone, timedelta
from email.message import Message
from email.utils import parsedate_to_datetime
import errno
import hashlib
from html.parser import HTMLParser
import io
import json
import math
from pathlib import Path
import re
import os
import shutil
import stat
import subprocess
import sys
import time
from typing import Callable, NamedTuple
from urllib.parse import parse_qsl, quote, unquote_plus, urldefrag, urlencode, urlsplit, urlunsplit, urljoin
import socket
import ssl
import ipaddress
import http.client
import threading
import signal

HEADER = 'Capture log — do not edit by hand; use source notes for decisions.'
LOGIN_MESSAGE = ('The run stopped because two posts led to a login page, which this tool does not use. If the posts are '
                 'public, the site may be limiting visitors for now, so run again later.')
SLIDES_REFUSED_MESSAGE = ('Instagram refused the slide fetch. Add screenshots to the listed folder, '
                          'or check for a newer instaloader.')
SLIDES_UNREADABLE_MESSAGE = 'The slides folder in the vault cannot be read. Check it in Finder.'
TERMINAL = {'ready', 'partial', 'blocked'}
BLOCKED = {'not-video', 'removed', 'private', 'unresolved-url', 'retrieval-failed'}
# What the owner can say about a save, and what each choice sets in its note.
CHOICES = {
    'decline': {'review': 'skip', 'reference_only': False},
    'later': {'review': 'later', 'reference_only': False},
    'reference': {'review': 'keep', 'reference_only': True},
    'trial': {'review': 'keep', 'reference_only': False},
    'adopt': {'review': 'keep', 'reference_only': False},
}
# Only a decision in the owner's own words may change these on an existing note.
DECISION_FIELDS = ('review', 'reference_only', 'acted_on', 'decision')
DECISION_KEYS = {'choice', 'said', 'used_on'}
NOTE_KEYS = {'source_id', 'preparation_run_id', 'expected_sha256', 'title', 'claim', 'verdict', 'artifacts',
             'next_action', 'human_notes', 'decision'}
# The two digest keys are leftovers that old bundles may still carry.
BUNDLE_KEYS = {'notes', 'items', 'trials', 'digest', 'digest_expected_sha256'}
DECIDE_KEYS = {'decisions', 'items', 'trials'}
ITEM_KEYS = {'name', 'link', 'job', 'finding', 'checked_on', 'source_id', 'decision'}
NAME_LIMIT = 100
DETAIL_LIMIT = 300
KNOWN_LIMIT = 60
# What opens a trial; a rerun is recognized by all of these being the same.
TRIAL_FIELDS = ('question', 'job', 'items', 'limit_minutes', 'success', 'project', 'next_step', 'due_on', 'said')
QUESTION_LIMIT, SUCCESS_LIMIT, RESULT_LIMIT, STEP_LIMIT = 200, 300, 500, 200
# Few and soon, so a trial is something the owner is doing rather than another list.
TRIAL_DAYS, OPEN_TRIAL_LIMIT = 14, 2
MEDIA_FIELDS = {'platform', 'media_kind', 'media_kind_evidence', 'media_kind_history', 'media_kind_conflicts'}
MEDIA_KINDS = {'video', 'image', 'carousel', 'mixed', 'page', 'unknown'}
PLATFORMS = {'instagram', 'tiktok', 'github', 'web'}
PAGE_BYTES = 2 * 1024**2
PAGE_SECONDS = 20  # For one whole request, however slowly its bytes arrive.
PAGE_OVERHEAD = 256 * 1024  # What an answer may add to its body in headers and chunk framing.
PAGE_REDIRECTS = 5
PAGE_CHARACTERS = 200
PAGE_MATCH_CHARACTERS = 512 * 1024  # Long enough for a list of hundreds of tools, short enough to match quickly.
SLIDE_LIMIT = 20
# Evidence frames: visual_sample_times' 16 cuts and 8 coverage points, then what the text scan adds.
BASE_FRAME_LIMIT = 16 + 8
SCAN_FRAME_LIMIT = 24
FRAME_LIMIT = BASE_FRAME_LIMIT + SCAN_FRAME_LIMIT
# Unseen words that keep a frame with no neighbor to confirm it: a misread adds a few, never a whole card.
CARD_WORDS = 20
SCAN_LIMIT = 180
# The closer text scan's own budget for extraction and reading, inside the source's deadline.
SCAN_SECONDS = 60
OCR_BATCH = 24
SCAN_GAP = 'Closer text scan did not finish.'
SLIDE_PAGE_BYTES = 5 * 1024**2
SLIDE_BYTES = 20 * 1024**2
SLIDE_POST_BYTES = 100 * 1024**2
SOURCE_BYTES = 250 * 1024**2
# macOS marks a file whose content is still only in iCloud; reading it would wait on a download.
SF_DATALESS = 0x40000000
# What the fetch worker may report besides a fetched or video post.
SLIDE_FAILURES = {'rate-limit', 'network', 'timeout', 'post-unavailable', 'carousel-fetch-unavailable',
                  'carousel-not-readable', 'identity-conflict', 'local-slide-write-error', 'local-fetch-setup-error'}


class Rule(NamedTuple):
    """What one kind of failure does to the run and to the save that returned it."""
    stops: str  # 'never', 'now', or 'second': at the second different post in a run
    closes: str  # 'never', 'three-runs', or 'three-proven-runs': counts a run only if another post downloaded
    takes_turn: bool  # False leaves the save its place in the queue
    advice: str


def rule(advice: str, *, stops: str = 'never', closes: str = 'never', takes_turn: bool = True) -> Rule:
    return Rule(stops, closes, takes_turn, advice)


# A kind without a rule, such as one an older cache kept, never stops the run or closes a save.
UNKNOWN_RULE = rule('The last attempt did not finish. It is tried again on a later run.')
RULES = {
    'rate-limit': rule('The site asked us to slow down, so the run stopped. Run again later.',
                       stops='now', takes_turn=False),
    'network': rule('The network could not be reached, so the run stopped. Check the connection and run again.',
                    stops='now', takes_turn=False),
    'login': rule('The site sent this post to its login page, which this tool does not use. The post may need a login, '
                  'or the site may be limiting visitors without one. For an Instagram post you can open, make '
                  'its slides folder as docs/setup.md describes and add screenshots. A run counts toward closing it '
                  'only if another post from the same site downloaded.', stops='second', closes='three-proven-runs'),
    'ambiguous': rule('The site gave no clear reason for the failure, so it is tried again. If several saves fail '
                      'this way, check for a newer yt-dlp. A run counts toward '
                      'closing it only if another post from the same site downloaded.', closes='three-proven-runs'),
    'timeout': rule('The request or the processing took too long. Run again.'),
    'unsupported-url': rule("This link is not a kind of post the tool can read, so save the post's own link. "
                            'This one closes after three runs.', closes='three-runs'),
    'unsupported-platform': rule('This site is not supported, or TikTok is turned off in the config. If the link '
                                 'starts with http://, save the https:// link instead. The save closes after three '
                                 'runs.', closes='three-runs'),
    'unsafe-redirect': rule('The link led somewhere the tool will not follow, so save the full link of the post or '
                            'page. This one closes after three runs.', closes='three-runs'),
    'page-unavailable': rule('The page or repository is gone, private or not working. Check the link. The save '
                             'closes after three runs.', closes='three-runs'),
    'page-not-readable': rule('The site refused the tool, or the page is too large, not a text page, or has too '
                              'little text without a login or JavaScript. Paste the text in chat. The save closes '
                              'after three runs.', closes='three-runs'),
    'page-unreachable': rule('The site did not answer. It may be down, or this Mac may be offline. A run counts '
                             'toward closing the save only if another web page downloaded.',
                             closes='three-proven-runs'),
    'duration-limit': rule('The video is longer than ten minutes or has no usable length. The save closes after '
                           'three runs.', closes='three-runs'),
    'post-unavailable': rule('The post is gone or needs a login, and the save closes after three runs. '
                             'Screenshots help only if you can still open the post.',
                             closes='three-runs'),
    'carousel-not-readable': rule('The post is over a slide or size limit, or every slide is a video, and the '
                                  'save closes after three runs. Add up to 20 screenshots of the slides that '
                                  'matter.', closes='three-runs'),
    'carousel-fetch-unavailable': rule('Instagram refused the slide fetch or gave an answer the tool could not '
                                       'read. Add screenshots to the folder, or check for a newer instaloader.'),
    'carousel-fetch-skipped': rule('This post was not asked for, because two others were refused earlier in the '
                                   'run. Run again later.', takes_turn=False),
    'slides-not-synced': rule('A screenshot is not fully on this Mac or changed while being read, or the folder '
                              'cannot be read. Download its files or fix its permissions in Finder, then run '
                              'again.'),
    'screenshots-over-limit': rule('There are too many screenshots, or they are too large. Trim them to the '
                                   'limits in docs/setup.md and run again.'),
    'slide-images-unreadable': rule('Text recognition could not read any image in the post. Add screenshots to '
                                    'its folder, or replace the ones there.'),
    'screenshots-changed': rule('The screenshots changed after preparation and the save has not been prepared '
                                'again yet. Run again.'),
    'never-attempted': rule('This has not been tried since it was saved or reopened. Run again.'),
    'identity-conflict': rule('What came back did not match the saved post, so none of it was used. Open the '
                              'link to check which post it is.'),
    'already-noted': rule('The link leads to a post that already has another note, so both notes were left alone. '
                          'Drop this save to stop checking it.'),
    'local-assets-unavailable': rule('Files prepared earlier are missing or changed. Restore them, or ask for '
                                     'the save to be reopened.'),
    'local-ocr-setup-error': rule('The local text recognition helper is missing or failed. Build it as '
                                  'docs/setup.md describes, then run again.'),
    'local-fetch-setup-error': rule('The slide fetcher could not run. Install the versions in requirements.txt, '
                                    'then run again.'),
    'local-slide-write-error': rule('This Mac could not save the slides. Free some disk space and run again.'),
    'local-transcription-error': rule('Transcription failed on this Mac. Check the local model and run again.'),
    'local-preparation-error': rule('Processing the files failed on this Mac. Check ffmpeg and free disk space, '
                                    'then run again.'),
    'unexpected-media-output': rule('The download produced files the tool did not expect, so they were not '
                                    'used. Check for a newer yt-dlp.'),
    'media-unavailable-or-size-limit': rule('No usable video file came down, possibly because it is over 100 MiB. '
                                            'It is tried again; if it is too large, you can drop it.'),
    'media-byte-limit': rule('The video is over the 100 MiB limit. It is tried again; you can drop it.'),
    'source-disk-limit': rule('The files for this post went over the 250 MiB limit. It is tried again; you can '
                              'drop it.'),
    'derived-json-limit': rule("The post's data files went over the size limit. It is tried again; you can "
                               'drop it.'),
    'metadata-output-limit': rule('The downloader returned more output than the tool accepts. Check for a newer '
                                  'yt-dlp.'),
    'source-time-limit': rule('This post used up its fifteen minutes. Run again.'),
}


def rule_for(kind: str | None) -> Rule:
    return RULES.get(kind, UNKNOWN_RULE)


class Downloaded(dict):
    """A result whose post's media or slides, or whose page, came over the network in this run.

    The mark is the type rather than a key, so no receipt or cache can keep it for a later run.
    """


class InputError(ValueError):
    """Input is unavailable or cannot be interpreted safely."""


class ConflictError(InputError):
    """Preserve existing data for human review."""


class VisionSetupError(InputError):
    """The trusted, local image-text helper is unavailable."""


class UnreadableImages(VisionSetupError):
    """The helper ran, but could not read a single image."""


class BudgetExceeded(InputError):
    def __init__(self, kind: str, message: str | None = None):
        self.kind = kind
        super().__init__(message or kind)


def check_source_budget(directory: Path | None, *, media_limit: int | None = None,
                        deadline: float | None = None, pending_json_bytes: int = 0) -> None:
    if deadline is not None and time.monotonic() >= deadline:
        raise BudgetExceeded('source-time-limit')
    if directory is None or not directory.exists():
        return
    total = media = json_bytes = 0
    for path in directory.rglob('*'):
        if path.is_file():
            size = path.stat().st_size
            total += size
            if path.name.startswith('media.'):
                media += size
            if '.json' in path.name:
                json_bytes += size
    # Counting retained merge intermediates as media is intentionally conservative.
    if media_limit is not None and media > media_limit:
        raise BudgetExceeded('media-byte-limit')
    if total + pending_json_bytes > SOURCE_BYTES:
        raise BudgetExceeded('source-disk-limit')
    if json_bytes + pending_json_bytes > 10 * 1024**2:
        raise BudgetExceeded('derived-json-limit')


def bounded_run(cmd: list[str], *, timeout: float, deadline: float | None = None,
                directory: Path | None = None, media_limit: int | None = None,
                output_limit: int = 5 * 1024**2,
                text: bool = True, check: bool = False, env: dict | None = None) -> subprocess.CompletedProcess:
    """Monitor every 50ms; limits can overshoot by writes made between checks.

    No shell, output logs or cleanup. Partial files
    remain in the source directory when the process group is stopped.
    """
    check_source_budget(directory, media_limit=media_limit, deadline=deadline)
    started = time.monotonic()
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, start_new_session=True)
    buffers = [bytearray(), bytearray()]
    overflow = threading.Event()
    media_highwater = {}
    lock = threading.Lock()
    def drain(stream, index):
        try:
            while chunk := stream.read(16384):
                with lock:
                    if sum(map(len, buffers)) + len(chunk) > output_limit:
                        overflow.set()
                        return
                    buffers[index].extend(chunk)
        finally:
            stream.close()
    readers = [threading.Thread(target=drain, args=(stream, index), daemon=True)
               for index, stream in enumerate((proc.stdout, proc.stderr))]
    for reader in readers:
        reader.start()
    try:
        while True:
            if overflow.is_set():
                raise BudgetExceeded('metadata-output-limit')
            check_source_budget(directory, media_limit=media_limit, deadline=deadline)
            if media_limit is not None and directory is not None:
                for path in directory.rglob('media.*'):
                    if path.is_file():
                        # Inode identity avoids double-counting a .part rename;
                        # deleted/completed fragments retain their high-water bytes.
                        stat = path.stat()
                        key = (stat.st_dev, stat.st_ino)
                        media_highwater[key] = max(media_highwater.get(key, 0), stat.st_size)
                if sum(media_highwater.values()) > media_limit:
                    raise BudgetExceeded('media-byte-limit')
            if time.monotonic() - started >= timeout:
                raise subprocess.TimeoutExpired(cmd, timeout)
            if proc.poll() is not None and not any(reader.is_alive() for reader in readers):
                break
            time.sleep(0.05)
        stdout, stderr = (bytes(b).decode('utf-8', errors='replace') if text else bytes(b) for b in buffers)
        result = subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)
        if check:
            result.check_returncode()
        return result
    finally:
        if proc.poll() is None or any(reader.is_alive() for reader in readers):
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                pass
            # A child may outlive a terminated leader or ignore SIGTERM.
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait()
        for reader in readers:
            reader.join(timeout=1)


def timestamp(value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
        if parsed.tzinfo is None:
            raise ValueError('timezone required')
        return parsed
    except (ValueError, AttributeError) as exc:
        raise InputError('Use an absolute ISO timestamp with timezone.') from exc


def real_day(value: object) -> str:
    from datetime import date
    if not isinstance(value, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', value):
        raise InputError('Use an absolute YYYY-MM-DD date.')
    try:
        date.fromisoformat(value)
    except ValueError as exc:
        raise InputError('Use an absolute YYYY-MM-DD date.') from exc
    return value


def check_choice(decision: object) -> None:
    if not isinstance(decision, dict):
        raise InputError('A decision must be a mapping.')
    if not isinstance(decision.get('choice'), str) or decision['choice'] not in CHOICES:
        raise InputError('Decision choice must be one of: ' + ', '.join(CHOICES) + '.')
    if not isinstance(decision.get('said'), str) or not decision['said'].strip():
        raise InputError("A decision needs the owner's own words in said.")


def check_keys(value: object, allowed: set, what: str) -> None:
    """Refuse a misspelled field instead of dropping it silently."""
    if not isinstance(value, dict):
        raise InputError(f'Each {what} must be a mapping.')
    if unknown := sorted(map(str, value.keys() - allowed)):
        raise InputError(f'Unknown {what} fields: ' + ', '.join(unknown))


def required_source_id(item: object, what: str) -> str:
    sid = item.get('source_id') if isinstance(item, dict) else None
    if not isinstance(sid, str) or not sid:
        raise InputError(f'Every {what} needs a source_id.')
    return sid


def check_record(decision: object) -> None:
    """Check a decision as it is kept in a note or the ledger."""
    check_choice(decision)
    real_day(decision.get('decided_on'))
    if decision.get('used_on') is not None:
        real_day(decision['used_on'])


def keep_stored(stored: dict | None, new: dict) -> dict:
    """Saying the same thing again, perhaps in a rerun after midnight, keeps the day it was first said."""
    same = stored and all(stored.get(key) == new.get(key) for key in DECISION_KEYS)
    return stored if same else new


def local_day(now: datetime) -> str:
    """The owner's calendar date, which is the date kept on decisions and trials."""
    from zoneinfo import ZoneInfo
    return now.astimezone(ZoneInfo('America/New_York')).date().isoformat()


def one_line(value: object, what: str, limit: int) -> str:
    if not isinstance(value, str) or len(value.strip().splitlines()) != 1 or len(value.strip()) > limit:
        raise InputError(f'{what} must be one line of 1 to {limit} characters.')
    return ' '.join(value.split())


def owners_words(value: object, what: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise InputError(f"{what} needs the owner's own words in said.")
    return value.strip()


def checked_decision(raw: dict, now: datetime) -> dict:
    """Turn a spoken choice into the record kept in the note."""
    check_choice(raw)
    decision = {'choice': raw['choice'], 'said': raw['said'].strip(), 'decided_on': local_day(now)}
    if raw.get('used_on') is not None:
        decision['used_on'] = real_day(raw['used_on'])
        if decision['used_on'] > decision['decided_on']:
            raise InputError('used_on cannot be in the future.')
    return decision


def apply_decision(metadata: dict, decision: dict) -> dict:
    result = {**copy.deepcopy(metadata), **CHOICES[decision['choice']], 'decision': dict(decision)}
    # Saying nothing about use must not erase an earlier date.
    if decision.get('used_on'):
        result['acted_on'] = decision['used_on']
    return result


def url_hash(url: str) -> str:
    return hashlib.sha256(url.encode('utf-8')).hexdigest()


def is_tracking(name: str) -> bool:
    return name.lower() in {'igsh', 'igshid', 'fbclid'} or name.lower().startswith('utm_')


def clean_url(url: str) -> str:
    parts = urlsplit(url)
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if not is_tracking(k)]
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


def page_url(url: str) -> str:
    """The link to fetch: no fragment or tracking pairs, and every other byte as saved, since a site may need it."""
    base, _, query = url.partition('#')[0].partition('?')
    pairs = [pair for pair in query.split('&') if not is_tracking(unquote_plus(pair.partition('=')[0]))]
    return base + ('?' + '&'.join(pairs) if any(pairs) else '')


TIKTOK_HOSTS = {'tiktok.com', 'www.tiktok.com', 'm.tiktok.com', 'vm.tiktok.com', 'vt.tiktok.com'}
INSTAGRAM_HOSTS = {'instagram.com', 'www.instagram.com', 'm.instagram.com'}
YOUTUBE_HOST = re.compile(r'(?:.+\.)?(?:youtube\.com|youtube-nocookie\.com|youtu\.be)')
# The last label starts with a letter, which also refuses every way to write an IPv4 address.
DNS_NAME = re.compile(r'(?:[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?\.)+[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?')
# First path segments that are GitHub's own pages, never an account.
GITHUB_PAGES = set("""
about account apps codespaces collections contact copilot customer-stories dashboard discussions enterprise
explore features gist gists issues join login logout marketplace mobile new nonprofit notifications
open-source organizations orgs partners premium-support pricing pulls readme resources search security
sessions settings signup site solutions sponsors stars team topics trending users watching why-github
""".split())
# An account name has no doubled or trailing hyphen, so the first '--' always ends it and no two repositories share an ID.
GITHUB_OWNER = r'[a-z0-9](?:-?[a-z0-9])*'
SOURCE_ID = re.compile(r'instagram-[A-Za-z0-9_-]+|tiktok-[0-9]+|url-[a-f0-9]{64}'
                       rf'|github-{GITHUB_OWNER}--[a-z0-9._-]{{1,100}}')


def github_repo(path: str) -> str:
    """The lowercase owner/name a github.com path is inside, or '' for a page that is not in a repository."""
    repo = '/'.join(path.lstrip('/').split('/')[:2]).lower().removesuffix('.git')
    if not MEMORY_REPO.fullmatch(repo):
        return ''
    owner, name = repo.split('/')
    return '' if owner in GITHUB_PAGES or name in {'.', '..'} else repo


def parse_source_url(url: str) -> dict:
    result = {'platform': None, 'kind': 'unsupported', 'source_id': None, 'retrieval_url': None}
    try:
        parts = urlsplit(url)
        host = parts.hostname
        if (parts.scheme not in {'http', 'https'} or parts.username is not None or parts.password is not None
                or parts.port not in {None, 443 if parts.scheme == 'https' else 80}
                or any(ord(c) < 33 for c in url) or '\\' in url):
            return result
    except ValueError:
        return result
    if host in INSTAGRAM_HOSTS:
        result['platform'] = 'instagram'
        match = re.fullmatch(r'/(?:reel|reels|p|tv)/([A-Za-z0-9_-]+)/?', parts.path)
        if match:
            result.update(kind='canonical', source_id='instagram-' + match[1], retrieval_url=clean_url(url))
        elif re.fullmatch(r'/share/(?:reel/)?[A-Za-z0-9_-]+/?', parts.path):
            result.update(kind='short', retrieval_url=clean_url(url))
    elif host in TIKTOK_HOSTS:
        result['platform'] = 'tiktok'
        match = re.fullmatch(r'/(?:@[A-Za-z0-9_.-]+/video|share/video)/([0-9]+)/?', parts.path)
        if match and host in {'tiktok.com', 'www.tiktok.com', 'm.tiktok.com'}:
            result.update(kind='canonical', source_id='tiktok-' + match[1],
                          retrieval_url='https://www.tiktok.com' + parts.path.rstrip('/'))
        elif ((host in {'vm.tiktok.com', 'vt.tiktok.com'} and re.fullmatch(r'/[A-Za-z0-9_-]+/?', parts.path))
              or (host == 'www.tiktok.com' and re.fullmatch(r'/t/[A-Za-z0-9_-]+/?', parts.path))):
            result.update(kind='short', retrieval_url='https://' + host + parts.path)
    elif parts.scheme == 'https' and host and DNS_NAME.fullmatch(host) and not YOUTUBE_HOST.fullmatch(host):
        repo = github_repo(parts.path) if host in {'github.com', 'www.github.com'} else ''
        owner, _, name = repo.partition('/')
        if repo and re.fullmatch(GITHUB_OWNER, owner):
            result.update(platform='github', kind='canonical', source_id=f'github-{owner}--{name}',
                          retrieval_url='https://github.com/' + repo)
        else:
            result.update(platform='web', kind='canonical', source_id='url-' + url_hash(url),
                          retrieval_url=page_url(url))
    return result


def source_id(url: str) -> str:
    return parse_source_url(url)['source_id'] or 'url-' + url_hash(url)


def public_addresses(host: str) -> list[str]:
    return list(dict.fromkeys(row[4][0] for row in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)))


def is_public_address(value: str) -> bool:
    """Refuse any address that is not on the public internet, or that carries an IPv4 address which is not."""
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return False
    if not address.is_global or address.is_multicast:
        return False
    if address.version == 4:
        return True
    if address.is_site_local or address in ipaddress.ip_network('::ffff:0:0:0/96'):  # The second is IPv4-translated.
        return False
    embedded = address.ipv4_mapped or address.sixtofour
    # NAT64, and the old IPv4-compatible form, keep the IPv4 address in the last 32 bits.
    if address in ipaddress.ip_network('64:ff9b::/96') or int(address) >> 32 == 0:
        embedded = ipaddress.IPv4Address(int(address) & 0xffffffff)
    return embedded is None or is_public_address(str(embedded))


def all_public(addresses: list[str]) -> bool:
    return bool(addresses) and all(map(is_public_address, addresses))


def retry_time(value: object, now: datetime | None = None) -> str | None:
    """Read a Retry-After header, in seconds or as a date; None if it is missing, malformed or already past."""
    if not isinstance(value, str):
        return None
    base = now or datetime.now(timezone.utc)
    try:
        until = base + timedelta(seconds=int(value)) if re.fullmatch(r'[0-9]+', value) else parsedate_to_datetime(value)
        if until.tzinfo is not None and until > base:
            return until.astimezone(timezone.utc).isoformat()
    except (ValueError, TypeError, OverflowError):
        pass
    return None


def https_head(url: str, address: str) -> dict:
    """One no-cookie HEAD, pinned to the validated IP with hostname TLS verification."""
    parts = urlsplit(url)
    connection = http.client.HTTPSConnection(parts.hostname, timeout=20, context=ssl.create_default_context())
    try:
        raw = socket.create_connection((address, 443), timeout=20)
        try:
            connection.sock = connection._context.wrap_socket(raw, server_hostname=parts.hostname)
        except Exception:
            raw.close()
            raise
        connection.request('HEAD', urlunsplit(('', '', parts.path or '/', parts.query, '')),
                           headers={'User-Agent': 'Mozilla/5.0', 'Connection': 'close'})
        response = connection.getresponse()
        return {'status': response.status, 'location': response.getheader('Location'),
                'retry_after': response.getheader('Retry-After')}
    finally:
        connection.close()


class DeadlineSocket(io.RawIOBase):
    """The part of a socket http.client needs, with one deadline and one byte limit for the whole answer.

    http.client trusts the sizes an answer states, so only a count of what arrives can bound it.
    """
    def __init__(self, sock: socket.socket, deadline: float, limit: int):
        self.sock, self.deadline, self.left = sock, deadline, limit

    def _arm(self) -> None:
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError('The request took too long.')
        self.sock.settimeout(left)

    def sendall(self, data: bytes) -> None:
        self._arm()
        self.sock.sendall(data)

    def readable(self) -> bool:
        return True

    def readinto(self, buffer) -> int:
        self._arm()
        size = self.sock.recv_into(buffer)
        self.left -= size
        if self.left < 0:
            raise http.client.HTTPException('The answer is larger than allowed.')
        return size

    def makefile(self, mode: str) -> io.BufferedReader:
        # A second object, because http.client closes the connection before it reads the body.
        return io.BufferedReader(DeadlineSocket(self.sock, self.deadline, self.left))


# Everything a request line may hold as it is; '%' stays, so an escaped link is not escaped twice.
URL_SAFE = "%/:?#[]@!$&'()*+,;=~\"<>^`{|}"


def https_get(url: str, address: str, *, limit: int, accept: str = 'text/html,text/plain;q=0.9') -> dict:
    """One GET without cookies or a token, pinned to the validated IP with hostname TLS verification.

    The body is read only for a 200, and stops at limit + 1 bytes so that the caller can tell it is too large.
    """
    deadline = time.monotonic() + PAGE_SECONDS
    parts = urlsplit(url)
    sock = socket.create_connection((address, 443), timeout=PAGE_SECONDS)
    try:
        sock.settimeout(max(0.001, deadline - time.monotonic()))
        sock = ssl.create_default_context().wrap_socket(sock, server_hostname=parts.hostname)
        connection = http.client.HTTPSConnection(parts.hostname)
        connection.auto_open = 0  # Never reconnect by name, which would skip the checked address.
        connection.sock = DeadlineSocket(sock, deadline, limit + PAGE_OVERHEAD)
        connection.request('GET', quote((parts.path or '/') + ('?' + parts.query if parts.query else ''), safe=URL_SAFE),
                           headers={'User-Agent': 'Mozilla/5.0', 'Accept': accept, 'Accept-Encoding': 'identity',
                                    'Connection': 'close'})
        try:
            response = connection.getresponse()
            body = response.read(limit + 1) if response.status == 200 else b''
        except OSError:
            raise  # Some TLS errors are also ValueErrors.
        except ValueError as exc:  # http.client reads some malformed sizes without checking them.
            raise http.client.HTTPException('The answer is malformed.') from exc
        if response.status == 200 and response.length and len(body) <= limit:
            raise http.client.IncompleteRead(body, response.length)
        return {'status': response.status, 'body': body, 'location': response.getheader('Location'),
                'content_type': response.getheader('Content-Type'),
                'content_encoding': response.getheader('Content-Encoding'),
                'retry_after': response.getheader('Retry-After'),
                'requests_left': response.getheader('X-RateLimit-Remaining'),
                'limit_resets': response.getheader('X-RateLimit-Reset')}
    finally:
        sock.close()


def storable_text(value: object) -> str:
    """Drop what YAML or JSON cannot store, such as control characters and half of a surrogate pair."""
    if not isinstance(value, str):
        return ''
    return re.sub('[^\t\n\x20-\x7e\xa0-\ud7ff\ue000-\ufefe\uff00-\ufffd\U00010000-\U0010ffff]', '',
                  value.replace('\r\n', '\n').replace('\r', '\n'))


def page_line(value: object) -> str | None:
    return ' '.join(storable_text(value).split())[:1000] or None


def decode_page(body: bytes, content_type: str, *, html: bool) -> str:
    """Decode with the declared charset, else the one in a meta tag, else UTF-8, replacing bad bytes."""
    header = Message()
    header['Content-Type'] = content_type
    names = [header.get_content_charset()]
    if html and (meta := re.search(rb'<meta[^>]{0,500}?charset\s*=\s*["\']?\s*([\w.:-]+)', body[:4096], re.I)):
        names.append(meta[1].decode('ascii', 'replace'))
    for name in names:
        try:
            # Python's own escape and host name codecs are not charsets a page can be in.
            if name and re.match(r'(?i)(?:utf-?(?:8|16|32)|iso|latin|us-?ascii|ascii|windows|cp|x-|mac|koi8|big5'
                                 r'|gb|hz|euc|shift|sjis|ms|tis|johab)', name):
                # Browsers read latin-1 as windows-1252, which has the curly quotes such pages really use.
                latin = re.fullmatch(r'(?i)(?:iso-?8859-?1|latin-?1|us-ascii|ascii)', name.replace('_', '-'))
                return body.decode('cp1252' if latin else name, 'replace')
        except (LookupError, ValueError):  # ValueError covers a name with a null byte, and a failed decode.
            pass
    return body.decode('utf-8', 'replace')


class PageParser(HTMLParser):
    """Collect a page's text and title, leaving out regions that are not its content.

    A region is dropped only when its own end tag closes it. One that never ends, or that a parent closes, keeps
    its text, because extra menu text does less harm than losing the page.
    """
    DROPPED = {'script', 'style', 'nav', 'header', 'footer', 'noscript', 'template', 'svg', 'title'}
    VOID = {'area', 'base', 'br', 'col', 'embed', 'hr', 'img', 'input', 'link', 'meta', 'source', 'track', 'wbr'}
    BLOCKS = {'address', 'article', 'aside', 'blockquote', 'br', 'dd', 'details', 'div', 'dl', 'dt', 'figcaption',
              'figure', 'footer', 'form', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'header', 'hr', 'li', 'main', 'nav',
              'ol', 'p', 'pre', 'section', 'summary', 'table', 'tr', 'ul'}

    def __init__(self):
        super().__init__()
        self.open_tags, self.counts = [], {}
        self.parts = []
        # Each open dropped region: its tag, where its text starts in parts, and the headline to keep from an
        # article's own header (None anywhere else).
        self.regions = []
        self.title, self.headline, self.article_headline, self.heading = '', '', '', []

    def _inside(self, *tags) -> bool:
        return any(self.counts.get(tag) for tag in tags)

    def _emit(self, text: str) -> None:
        self.parts.append(text)
        # The headline of an article usually sits in the article's header, and is kept without the rest of it.
        if self.regions and self.regions[-1][2] is not None and self._inside('h1'):
            self.regions[-1][2].append(text)

    def handle_starttag(self, tag, attrs):
        if tag in self.VOID:
            self._emit('\n' if tag in self.BLOCKS else ' ')
            return
        if tag in self.DROPPED:
            headline = [] if tag == 'header' and self._inside('article', 'main') else None
            self.regions.append((tag, len(self.parts), headline))
        self.open_tags.append(tag)
        self.counts[tag] = self.counts.get(tag, 0) + 1
        if tag in self.BLOCKS:
            self._emit('\n')
            if re.fullmatch('h[1-6]', tag):
                self._emit('#' * int(tag[1]) + ' ')
        elif tag in {'td', 'th'}:
            self._emit(' ')

    def handle_endtag(self, tag):
        if not self.counts.get(tag):
            return
        if tag in self.BLOCKS:
            self._emit('\n')
        if tag == 'h1' and (text := ' '.join(''.join(self.heading).split())):
            self.headline = self.headline or text
            if self._inside('article', 'main'):
                self.article_headline = self.article_headline or text
        if tag == 'h1':
            self.heading = []
        while True:
            closed = self.open_tags.pop()
            self.counts[closed] -= 1
            if self.regions and closed == self.regions[-1][0]:
                region = self.regions.pop()
                if closed == tag:
                    self._drop(*region)
            if closed == tag:
                return

    def _drop(self, tag: str, start: int, headline: list[str] | None) -> None:
        if tag == 'title' and not self.regions and not self.title:
            self.title = ''.join(self.parts[start:])
        self.parts[start:] = [*(headline or []), '\n' if tag in self.BLOCKS else ' ']

    def handle_data(self, data):
        if self._inside('h1') and (not self.regions or self.regions[-1][0] == 'header'):
            self.heading.append(data)
        self._emit(data if self._inside('pre') else re.sub(r'\s+', ' ', data))


def tidy_text(text: str) -> str:
    text = re.sub(r'[ \t\xa0]+\n', '\n', storable_text(text) + '\n')
    text = re.sub(r'(?m)^(?: (?=\S)|#{1,6}$)', '', text)
    return re.sub(r'\n{3,}', '\n\n', text).strip()


def page_text(html: str) -> dict:
    """The title and readable text of an HTML page, with headings marked by # signs."""
    # Python refuses to read a number this long, and no character has one.
    parser, rest = PageParser(), re.sub(r'&#[0-9]{600,};?', '\ufffd', html)
    # A tag, comment or script that never ends makes the parser hold back all that follows it. Step past it and
    # go on. A few times is enough for a real page, and keeps a hostile one from being scanned over and over.
    for _ in range(10):
        parser.reset()
        parser.feed(rest)
        rest = parser.rawdata
        if not rest or not (parser.cdata_elem or rest.startswith('<')):
            parser.close()
            break
        if not parser.cdata_elem:
            rest = rest[1:]
    else:
        parser.reset()
        parser.handle_data(re.sub(r'<[^<>]*>', ' ', rest))
    text = tidy_text(''.join(parser.parts))
    title = page_line(parser.title) or page_line(parser.article_headline) or page_line(parser.headline)
    return {'title': title or '', 'text': text}


def resolve_tiktok_short(url: str, request: Callable, *, resolver: Callable = public_addresses,
                         now: datetime | None = None) -> dict:
    """Validate every redirect before connecting; injectable transport takes (URL, IP)."""
    parsed = parse_source_url(url)
    if parsed['platform'] != 'tiktok' or parsed['kind'] != 'short':
        return {'kind': 'unsupported-url'}
    current = parsed['retrieval_url']
    try:
        for hop in range(6):
            parts = urlsplit(current)
            parsed = parse_source_url(current)
            if (parts.scheme != 'https' or parts.hostname not in TIKTOK_HOSTS
                    or parsed['kind'] == 'unsupported'):
                return {'kind': 'unsafe-redirect'}
            addresses = resolver(parts.hostname)
            if not all_public(addresses):
                return {'kind': 'unsafe-redirect'}
            if parsed['kind'] == 'canonical':
                return {'source_id': parsed['source_id'], 'retrieval_url': parsed['retrieval_url']}
            response = request(current, addresses[0])
            status = response['status']
            if status == 429:
                retry = retry_time(response.get('retry_after'), now)
                return {'kind': 'rate-limit', **({'retry_after': retry} if retry else {})}
            if status in {401, 403}:
                return {'kind': 'login'}
            if status not in {301, 302, 303, 307, 308}:
                return {'kind': 'ambiguous'}
            if hop == 5 or not isinstance(response.get('location'), str):
                return {'kind': 'unsafe-redirect'}
            current = urljoin(current, response['location'])
    except (TimeoutError, socket.timeout):
        return {'kind': 'timeout'}
    except (OSError, http.client.HTTPException):
        return {'kind': 'network'}
    except (ValueError, KeyError, TypeError):
        return {'kind': 'unsafe-redirect'}


class SlideStop(BaseException):
    """Ends a slide fetch from inside instaloader, whose own handlers would retry or hide an Exception."""
    def __init__(self, outcome: str):
        self.outcome = outcome
        super().__init__(outcome)


def slide_request_allowed(url: str) -> bool:
    # requests reads a backslash as the end of the host and urlsplit does not, so both are refused outright.
    if not isinstance(url, str) or '\\' in url or any(ord(c) < 33 for c in url):
        return False
    try:
        parts = urlsplit(url)
        host, port = parts.hostname or '', parts.port
    except ValueError:
        return False
    return (parts.scheme == 'https' and parts.username is None and parts.password is None and port in {None, 443}
            and re.fullmatch(r'[a-z0-9.-]+', host) is not None
            and (host == 'www.instagram.com' or host.endswith(('.cdninstagram.com', '.fbcdn.net'))))


def image_extension(data: bytes) -> str | None:
    if data.startswith(b'\xff\xd8\xff'):
        return 'jpg'
    if data.startswith(b'\x89PNG\r\n\x1a\n'):
        return 'png'
    if data[:4] == b'RIFF' and data[8:12] == b'WEBP':
        return 'webp'
    # MP4 video shares the ftyp box, so only the still-image brands count.
    if data[4:8] == b'ftyp' and data[8:12] in {b'heic', b'heix', b'heim', b'heis', b'mif1'}:
        return 'heic'
    return None


def version_numbers(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in re.findall(r'\d+', version))


def pinned_instaloader() -> tuple[int, ...]:
    """The version requirements.txt asks for, or () when that cannot be told."""
    try:
        requirements = Path(__file__).resolve().with_name('requirements.txt').read_text(encoding='utf-8')
    except (OSError, UnicodeError):
        return ()
    match = re.search(r'^instaloader==(\S+)', requirements, re.MULTILINE)
    return version_numbers(match[1]) if match else ()


def fetch_slides(code: str, directory: Path) -> dict:
    """Download one public post's images with no login. Runs only in its own worker process.

    Every request goes through one guard, and anything fatal is decided there.
    """
    import instaloader
    import requests
    # Instagram's answers to an outdated client look like refusals, so do not ask with one.
    if version_numbers(instaloader.__version__) < pinned_instaloader():
        return {'outcome': 'local-fetch-setup-error'}
    original = requests.Session.request
    received = 0
    last = -math.inf

    def guarded(session, method, url, **kwargs):
        nonlocal received, last
        if not slide_request_allowed(url):
            raise SlideStop('carousel-fetch-unavailable')
        time.sleep(max(0, 3 - (time.monotonic() - last)))
        session.trust_env = False
        # To fill in the next hop, requests reads a whole 3xx body before this guard sees the status.
        # Redirects are refused here, so give it no hop to prepare.
        session.get_redirect_target = lambda response: None
        kwargs.update(allow_redirects=False, stream=True, timeout=25)
        page = urlsplit(url).hostname == 'www.instagram.com'
        chunks, size = [], 0
        try:
            response = original(session, method, url, **kwargs)
            try:
                status = response.status_code
                if status == 429:
                    raise SlideStop('rate-limit')
                if status == 404 and page:
                    raise SlideStop('post-unavailable')
                if status != 200:
                    raise SlideStop('carousel-fetch-unavailable')
                for chunk in response.iter_content(65536):
                    size += len(chunk)
                    received += len(chunk)
                    if size > (SLIDE_PAGE_BYTES if page else SLIDE_BYTES) or received > SLIDE_POST_BYTES:
                        raise SlideStop('carousel-not-readable')
                    chunks.append(chunk)
            finally:
                response.close()
        except requests.exceptions.Timeout:
            raise SlideStop('timeout')
        except (requests.exceptions.ConnectionError, requests.exceptions.ChunkedEncodingError) as exc:
            # A read that times out part way through a body arrives as a ConnectionError.
            timed_out = exc.args and type(exc.args[0]).__name__ == 'ReadTimeoutError'
            raise SlideStop('timeout' if timed_out else 'network')
        finally:
            last = time.monotonic()
        response._content, response._content_consumed = b''.join(chunks), True
        return response

    requests.Session.request = guarded
    try:
        loader = instaloader.Instaloader(quiet=True, max_connection_attempts=1, request_timeout=25,
                                         iphone_support=False, download_comments=False, save_metadata=False)
        # quiet does not cover errors, and stdout carries the result.
        loader.context.error = lambda *args, **kwargs: None
        post = instaloader.Post.from_shortcode(loader.context, code)
        if post.shortcode != code:
            return {'outcome': 'identity-conflict'}
        kind = post.typename
        if kind == 'GraphVideo':
            return {'outcome': 'video'}
        if kind == 'GraphImage':
            media = [(False, post.url)]
        elif kind == 'GraphSidecar':
            media = [(node.is_video, node.display_url) for node in post.get_sidecar_nodes()]
        else:
            return {'outcome': 'carousel-fetch-unavailable'}
        if len(media) > SLIDE_LIMIT or all(is_video for is_video, _ in media):
            return {'outcome': 'carousel-not-readable'}
        slides = []
        for number, (is_video, url) in enumerate(media, 1):
            if is_video:
                slides.append({'slide': number, 'kind': 'video'})
                continue
            data = loader.context._session.get(url).content
            extension = image_extension(data)
            if extension is None:
                return {'outcome': 'carousel-fetch-unavailable'}
            name = f'slide-{number:02d}.{extension}'
            try:
                with (directory / name).open('xb') as handle:
                    handle.write(data)
            except OSError:
                return {'outcome': 'local-slide-write-error'}
            slides.append({'slide': number, 'kind': 'image', 'file': name})
        return {'outcome': 'fetched', 'shortcode': code, 'caption': post.caption or '',
                'expected': len(media), 'slides': slides}
    except SlideStop as stop:
        return {'outcome': stop.outcome}
    except instaloader.LoginRequiredException:
        return {'outcome': 'post-unavailable'}
    except instaloader.PostChangedException:
        return {'outcome': 'identity-conflict'}
    except Exception as exc:
        return with_detail({'outcome': 'carousel-fetch-unavailable'}, f'{type(exc).__name__}: {exc}')
    finally:
        requests.Session.request = original


def read_snapshot(path: Path) -> list[dict]:
    try:
        text = path.read_text(encoding='utf-8')
    except (OSError, UnicodeError) as exc:
        raise InputError('Inbox unavailable; download/sync it before retrying. It is not an empty queue.') from exc
    lines = text.splitlines()
    if not lines or lines[0] != HEADER:
        raise InputError('Inbox header missing; verify the downloaded capture log. Do not replace it.')
    captures = []
    for number, line in enumerate(lines[1:], 2):
        if not line.strip() or line == HEADER:
            continue
        fields = line.split('\t') if '\t' in line else line.split(' | ', 2)
        try:
            if len(fields) not in {2, 3}:
                raise InputError('expected timestamp, URL, optional context separated by tabs or " | "')
            saved_at, url = fields[:2]
            timestamp(saved_at)
            parts = urlsplit(url)
            if parts.scheme not in {'http', 'https'} or not parts.hostname or parts.username or parts.password or any(c.isspace() for c in url):
                raise InputError('expected one HTTP(S) URL without credentials or whitespace')
            captures.append({'saved_at': saved_at, 'original_url': url,
                             'context': fields[2] if len(fields) == 3 else ''})
        except (ValueError, InputError) as exc:
            raise InputError(f'Inbox line {number}: {exc}') from exc
    return captures


def new_cache() -> dict:
    return {'version': 1, 'urls': {}, 'retry_after': None}


def entries_by_source(cache: dict) -> dict:
    grouped = {}
    for entry in cache['urls'].values():
        sid = entry['source_id']
        if sid in grouped:
            previous = grouped[sid]
            # Retry/state divergence must never silently reset a counter or outcome.
            for field in ('outcome', 'ambiguous_failures', 'last_counted_run_id', 'note_path'):
                if previous.get(field) != entry.get(field):
                    raise ConflictError(f'Conflicting cached aliases for {sid}; reconcile before processing.')
        grouped[sid] = entry
    return grouped


def capture_source_id(capture: dict, cache: dict) -> str:
    url = capture['original_url']
    return cache['urls'].get(url_hash(url), {}).get('source_id') or source_id(url)


def select_batch(captures: list[dict], cache: dict, now: datetime) -> list[dict]:
    if cache.get('retry_after') and timestamp(cache['retry_after']) > now:
        return []
    known = entries_by_source(cache)
    groups = {}
    for capture in sorted(captures, key=lambda c: timestamp(c['saved_at'])):
        url = capture['original_url']
        sid = capture_source_id(capture, cache)
        group = groups.setdefault(sid, {**capture, 'source_id': sid, 'source_urls': []})
        if url not in group['source_urls']:
            group['source_urls'].append(url)
    eligible = []
    for sid, group in groups.items():
        entry = known.get(sid, {})
        if entry.get('outcome') in TERMINAL:
            continue
        if entry.get('retry_after') and timestamp(entry['retry_after']) > now:
            continue
        group['attempted'] = entry.get('attempted', False)
        if entry.get('last_attempt_at'):
            group['last_attempt_at'] = entry['last_attempt_at']
        eligible.append(group)
    return sorted(eligible, key=lambda c: (c['attempted'], timestamp(c.get('last_attempt_at') or c['saved_at']),
                                           timestamp(c['saved_at'])))[:10]


def initial_entry(capture: dict) -> dict:
    return {'source_id': capture['source_id'], 'source_urls': capture.get('source_urls', [capture['original_url']]),
            'saved_at': capture['saved_at'], 'context': capture.get('context', ''),
            'attempted': False, 'ambiguous_failures': 0, 'last_counted_run_id': None,
            'outcome': None, 'blocked_reason': None, 'note_path': None,
            'processed': False, 'assets': {}, 'retry_after': None}


def save_entry(cache: dict, entry: dict) -> None:
    for url in entry['source_urls']:
        cache['urls'][url_hash(url)] = copy.deepcopy(entry)


def validate_media_metadata(data: dict) -> None:
    if 'platform' in data:
        if data['platform'] not in PLATFORMS:
            raise InputError('Invalid media platform.')
        sid = data.get('source_id', '')
        if sid.startswith(('instagram-', 'tiktok-', 'github-')) and not sid.startswith(data['platform'] + '-'):
            raise InputError('Media platform conflicts with source identity.')
    if 'media_kind' in data:
        if data['media_kind'] not in MEDIA_KINDS:
            raise InputError('Invalid media kind.')
        if data['media_kind'] != 'unknown' and not data.get('media_kind_evidence'):
            raise InputError('Known media kind requires evidence provenance.')
    records = []
    for field in ('media_kind_history', 'media_kind_conflicts'):
        if field in data:
            if not isinstance(data[field], list):
                raise InputError('Invalid media history.')
            records += data[field]
    if 'media_kind_evidence' in data:
        records.append({'kind': data.get('media_kind'), **data['media_kind_evidence']} if isinstance(data['media_kind_evidence'], dict) else None)
    for record in records:
        if (not isinstance(record, dict) or record.get('kind') not in MEDIA_KINDS
                or record.get('origin') not in {'metadata', 'user-confirmed'}):
            raise InputError('Invalid media evidence provenance.')
        timestamp(record.get('observed_at'))


def merge_media_metadata(target: dict, incoming: dict, *, preserve_current: bool = False) -> None:
    """Append evidence history; a derived observation cannot erase human confirmation."""
    validate_media_metadata(incoming)
    if incoming.get('platform'):
        if target.get('platform') and target['platform'] != incoming['platform']:
            raise ConflictError('Media platform conflict.')
        target['platform'] = incoming['platform']
    history = copy.deepcopy(target.get('media_kind_history', []))
    for data in (target, incoming):
        records = list(data.get('media_kind_history', []))
        if data.get('media_kind_evidence'):
            records.append({'kind': data['media_kind'], **data['media_kind_evidence']})
        for record in records:
            if record not in history:
                history.append(copy.deepcopy(record))
    if not history:
        validate_media_metadata(target)
        return
    confirmations = [r for r in history if r['origin'] == 'user-confirmed']
    if confirmations:
        chosen = confirmations[0]
    elif preserve_current and target.get('media_kind_evidence'):
        chosen = {'kind': target['media_kind'], **target['media_kind_evidence']}
    elif incoming.get('media_kind_evidence'):
        chosen = {'kind': incoming['media_kind'], **incoming['media_kind_evidence']}
    else:
        chosen = history[-1]
    target.update(media_kind=chosen['kind'], media_kind_evidence={k: chosen[k] for k in ('origin', 'observed_at')},
                  media_kind_history=history)
    conflicts = [r for r in history if r['kind'] != chosen['kind'] and r['kind'] != 'unknown']
    if conflicts:
        target['media_kind_conflicts'] = conflicts
    validate_media_metadata(target)


def count_failed_run(entry: dict, run_id: str) -> bool:
    """Count this run against the save once, and report whether that makes three."""
    if entry.get('last_counted_run_id') != run_id:
        entry['ambiguous_failures'] = entry.get('ambiguous_failures', 0) + 1
        entry['last_counted_run_id'] = run_id
    return entry['ambiguous_failures'] >= 3


def close_unretrieved(entry: dict, run_id: str, evidence: str) -> None:
    """Give up on a save. One that already has a note was reopened, so only the refresh ends."""
    if entry.get('note_path'):
        entry['refresh_requested'] = False  # reconcile_notes then takes the outcome back from the note.
        return
    entry.update(outcome='blocked', blocked_reason='retrieval-failed', temporary_reason=None,
                 refresh_requested=False, evidence=evidence, preparation_run_id=run_id)
    entry.pop('last_attempt_at', None)
    entry.pop('screenshots_wanted', None)


def apply_result(entry: dict, result: dict, run_id: str) -> dict:
    entry = copy.deepcopy(entry)
    merge_media_metadata(entry, result)
    kind = result['kind']
    entry.update(attempted=True, processed=False, retry_after=result.get('retry_after'))
    if entry['retry_after']:
        timestamp(entry['retry_after'])
    entry['temporary_reason'] = kind
    entry.pop('error_detail', None)
    if result.get('detail'):
        entry['error_detail'] = result['detail']
    if kind in {'ready', 'partial'}:
        entry.update(outcome=kind, blocked_reason=None, assets=result.get('assets', {}),
                     ambiguous_failures=0, last_counted_run_id=None, temporary_reason=None,
                     refresh_requested=False)
    elif kind == 'blocked' and result.get('blocked_reason') in BLOCKED - {'retrieval-failed'} and result.get('evidence'):
        entry.update(outcome='blocked', blocked_reason=result['blocked_reason'],
                     evidence=result['evidence'], temporary_reason=None, refresh_requested=False)
    elif rule_for(kind).closes == 'three-runs' and count_failed_run(entry, run_id):
        close_unretrieved(entry, run_id, 'Retrieval repeatedly failed across three separate runs (last refusal: '
                                         f'{kind}); this is not a verdict on the content.')
    if entry.get('outcome') in TERMINAL:
        entry['preparation_run_id'] = run_id
    return entry


def platform_of(entry: dict) -> str | None:
    """Read the platform from the post's identity or its link's host; never guess it."""
    prefix = entry['source_id'].partition('-')[0]
    if prefix in {'instagram', 'tiktok', 'github'}:
        return prefix
    return next((found for url in entry['source_urls'] if (found := parse_source_url(url)['platform'])), None)


def count_proven_failures(cache: dict, attempts: list[dict], run_id: str) -> None:
    """Count failures that another download on the same platform shows were not ours.

    Updates the cache and the run's attempts, so both show the final outcome.
    """
    downloaded = [(platform_of(a), a['source_id']) for a in attempts if a.get('downloaded')]
    known = entries_by_source(cache)
    for attempt in attempts:
        entry = copy.deepcopy(known[attempt['source_id']])
        if entry.get('outcome') in TERMINAL or rule_for(entry.get('temporary_reason')).closes != 'three-proven-runs':
            continue
        platform = platform_of(entry)
        if platform is None or not any(p == platform and sid != entry['source_id'] for p, sid in downloaded):
            continue
        if count_failed_run(entry, run_id):
            # The count may include refusals, so only this run is known to have had another download.
            close_unretrieved(entry, run_id, 'Retrieval failed in three separate runs (last failure: '
                                             f"{entry['temporary_reason']}). In the last run another post from the "
                                             'same platform downloaded. This is not a verdict on the content.')
        save_entry(cache, entry)
        mark = {'downloaded': True} if attempt.get('downloaded') else {}
        attempt.clear()
        attempt.update(copy.deepcopy(entry), **mark)


def drop_sources(cache: dict, source_ids: set[str], run_id: str) -> dict:
    """Give up on waiting saves because the owner said to; reports which closed and which kept their note."""
    known = entries_by_source(cache)
    if missing := sorted(source_ids - known.keys()):
        raise InputError('Cannot drop unknown sources: ' + ', '.join(missing))
    if done := sorted(sid for sid in source_ids if known[sid].get('outcome') in TERMINAL):
        raise InputError('Cannot drop sources that already have an outcome: ' + ', '.join(done))
    for sid in source_ids:
        entry = copy.deepcopy(known[sid])
        close_unretrieved(entry, run_id, 'Closed by the owner.')
        entry.update(processed=False, retry_after=None)
        save_entry(cache, entry)
    kept = sorted(sid for sid in source_ids if known[sid].get('note_path'))
    return {'closed': sorted(source_ids - set(kept)), **({'kept_notes': kept} if kept else {})}


def reopen_sources(cache: dict, source_ids: set[str], *, reason: str | None = None) -> None:
    known = entries_by_source(cache)
    missing = source_ids - known.keys()
    if missing:
        raise InputError('Cannot reopen unknown sources: ' + ', '.join(sorted(missing)))
    for sid in source_ids:
        entry = copy.deepcopy(known[sid])
        entry.update(outcome=None, blocked_reason=None, ambiguous_failures=0,
                     last_counted_run_id=None, retry_after=None, temporary_reason=reason,
                     processed=False, refresh_requested=True, assets={})
        entry.pop('last_attempt_at', None)
        entry.pop('error_detail', None)
        # Retain attempted priority and note path, even for an explicitly reopened item.
        save_entry(cache, entry)


def run_batch(selected: list[dict], fetch: Callable, cache: dict, run_id: str,
              *, resolve: Callable | None = None, persist: Callable | None = None,
              now: datetime | None = None) -> dict:
    """Run at most ten preselected sources; injected adapters own network evidence.

    resolve returns a source_id or a classified failure; fetch retrieves evidence.
    Live adapters use bounded timeouts and a delay between sources.
    """
    if len(selected) > 10:
        raise InputError('Select at most ten sources before network resolution.')
    persist = persist or (lambda state: None)
    manifest = {'run_id': run_id, 'attempts': [], 'unattempted': [], 'messages': []}
    seen = set()
    login_walls = 0
    for index, capture in enumerate(selected):
        sid = capture['source_id']
        entry = copy.deepcopy(entries_by_source(cache).get(sid, initial_entry(capture)))
        entry['source_urls'] = list(dict.fromkeys(entry['source_urls'] + capture.get('source_urls', [capture['original_url']])))
        if sid in seen or entry.get('outcome') in TERMINAL:
            save_entry(cache, entry)
            persist(cache)
            continue
        entry['attempted'] = True
        save_entry(cache, entry)
        persist(cache)  # A crash after this point is a retry, not a never-attempted source.
        resolution = resolve(capture) if resolve else {'source_id': sid}
        resolved = resolution.get('source_id')
        existing = copy.deepcopy(entries_by_source(cache).get(resolved)) if resolved != sid else None
        if existing and existing.get('note_path') and entry.get('note_path'):
            resolution = {'kind': 'already-noted'}  # Joining them would leave one note without a cache entry.
        if 'source_id' in resolution:
            if existing:
                urls = list(dict.fromkeys(existing['source_urls'] + entry['source_urls']))
                if entry.get('note_path') and existing.get('outcome') not in {'ready', 'partial'}:
                    merge_media_metadata(entry, existing)  # The reopened note still waits for its refresh.
                else:
                    existing['note_path'] = existing.get('note_path') or entry.get('note_path')
                    entry = existing
                entry['source_urls'] = urls
            entry['source_id'] = resolved
            save_entry(cache, entry)
            persist(cache)
            if resolved in seen or entry.get('outcome') in TERMINAL:
                continue
            if entry.get('retry_after') and timestamp(entry['retry_after']) > (now or datetime.now(timezone.utc)):
                continue  # This alias consumed its selected slot; never fill it again.
            sid = resolved
            result = fetch({**capture, 'source_id': sid, 'retrieval_url': resolution.get('retrieval_url', clean_url(capture['original_url'])),
                            'refresh_requested': entry.get('refresh_requested', False)})
        else:
            result = resolution
        seen.add(sid)
        entry = apply_result(entry, result, run_id)
        if result.get('screenshots_wanted'):
            entry['screenshots_wanted'] = True
        # Unfinished saves take turns, longest wait first, so failing ones cannot hold every batch slot.
        # A post passed over for slides has not had its turn, whatever its video attempt said.
        failure = rule_for(result['kind'])
        if entry.get('outcome') in TERMINAL:
            entry.pop('last_attempt_at', None)
            entry.pop('screenshots_wanted', None)
        elif failure.takes_turn and result.get('slide_attempt', True):
            entry['last_attempt_at'] = (now or datetime.now(timezone.utc)).isoformat()
        save_entry(cache, entry)
        if result['kind'] == 'rate-limit' and result.get('retry_after'):
            cache['retry_after'] = result['retry_after']
        persist(cache)
        attempt = copy.deepcopy(entry)
        if isinstance(result, Downloaded):
            attempt['downloaded'] = True  # Proof for this run only, so it is never cached.
        manifest['attempts'].append(attempt)
        login_walls += failure.stops == 'second'
        if failure.stops == 'now' or (failure.stops == 'second' and login_walls == 2):
            manifest['unattempted'] = [c['source_id'] for c in selected[index + 1:]]
            if result['kind'] == 'login':
                manifest['messages'].append(LOGIN_MESSAGE)
            break
    count_proven_failures(cache, manifest['attempts'], run_id)
    persist(cache)
    return manifest


# Notes are read with a safe YAML loader; duplicate keys are rejected rather than
# silently selecting one of two human decisions.
def parse_note(text: str) -> dict:
    import yaml
    from datetime import date

    class UniqueLoader(yaml.SafeLoader):
        pass

    def mapping(loader, node, deep=False):
        result = {}
        for key_node, value_node in node.value:
            key = loader.construct_object(key_node, deep=deep)
            if not isinstance(key, str) or key in result:
                raise InputError('Note frontmatter has duplicate or non-string keys.')
            result[key] = loader.construct_object(value_node, deep=deep)
        return result

    UniqueLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, mapping)
    # Whole lines only: the owner's quoted words may contain three dashes.
    parts = re.split(r'^---\n', text, maxsplit=2, flags=re.MULTILINE)
    if len(parts) != 3 or parts[0] != '':
        raise InputError('Note must start with YAML frontmatter delimited by --- lines.')
    try:
        metadata = yaml.load(parts[1], Loader=UniqueLoader)
    except yaml.YAMLError as exc:
        raise InputError('Unreadable note frontmatter; preserve it for review.') from exc
    if not isinstance(metadata, dict):
        raise InputError('Note frontmatter must be a mapping.')
    for field in ('saved_at', 'first_published_at', 'processed_at', 'acted_on'):
        if isinstance(metadata.get(field), (datetime, date)):
            metadata[field] = metadata[field].isoformat()
    if 'decision' in metadata:
        decision = metadata['decision']
        check_choice(decision)
        for field in ('decided_on', 'used_on'):
            if isinstance(decision.get(field), (datetime, date)):
                decision[field] = decision[field].isoformat()
        check_record(decision)
    required = {'source_id', 'source_url', 'saved_at', 'processed_at', 'status',
                'blocked_reason', 'review', 'acted_on', 'reference_only'}
    if required - metadata.keys():
        raise InputError('Note missing fields: ' + ', '.join(sorted(required - metadata.keys())))
    if metadata['status'] not in TERMINAL or metadata['review'] not in {'new', 'keep', 'skip', 'later'}:
        raise InputError('Invalid note status or review.')
    if type(metadata['reference_only']) is not bool:
        raise InputError('reference_only must be a boolean.')
    if not isinstance(metadata['source_id'], str) or not SOURCE_ID.fullmatch(metadata['source_id']):
        raise InputError('Invalid source identity.')
    validate_media_metadata(metadata)
    timestamp(metadata['saved_at'])
    timestamp(metadata['processed_at'])
    if 'first_published_at' in metadata:
        timestamp(metadata['first_published_at'])
    if metadata['acted_on'] is not None:
        try:
            date.fromisoformat(metadata['acted_on'])
        except (TypeError, ValueError) as exc:
            raise InputError('acted_on must be null or an absolute YYYY-MM-DD date.') from exc
    # Only notes from the retired weekly digest carry this; it stays as history.
    if 'digest_weeks' in metadata:
        weeks = metadata['digest_weeks']
        if not isinstance(weeks, list) or any(not valid_week(w) for w in weeks):
            raise InputError('digest_weeks must be a list of ISO week IDs.')
        if len(set(weeks)) != len(weeks):
            raise InputError('digest_weeks contains duplicates; preserve the note for review.')
    urls = metadata.get('source_urls', [metadata['source_url']])
    if not isinstance(urls, list) or not urls or metadata['source_url'] not in urls:
        raise InputError('source_urls must include the primary original URL.')
    for url in urls:
        if not isinstance(url, str) or urlsplit(url).scheme not in {'https', 'http'} or not urlsplit(url).hostname:
            raise InputError('Invalid source URL in note.')
    if metadata['status'] == 'blocked' and metadata['blocked_reason'] not in BLOCKED:
        raise InputError('Blocked notes require a recognized blocked_reason.')
    if metadata['status'] != 'blocked' and metadata['blocked_reason'] is not None:
        raise InputError('Unblocked notes must have null blocked_reason.')
    return {'metadata': metadata, 'body': parts[2], 'text': text}


def read_note(path: Path) -> dict:
    if path.is_symlink():
        raise InputError(f'Symlinked source note: {path.name}; verify vault mapping.')
    try:
        return parse_note(path.read_text(encoding='utf-8'))
    except (OSError, UnicodeError) as exc:
        raise InputError(f'Note unavailable: {path.name}; wait for sync.') from exc
    except ValueError as exc:  # InputError, or a date that YAML itself cannot build.
        raise InputError(f'{path.name}: {exc}') from exc


# Keep raw notes and full token sets in memory; only short excerpts from matches
# belong in a prepared manifest. A source's URLs are identities, not fetch targets.
MEMORY_URL = re.compile(r"(?i)(?<![\w./@-])(?:[a-z][a-z0-9+.-]{0,20}://|www\.|github\.com/)[^\s<>\"'`]+")
MEMORY_LOCAL_PATH = re.compile(r'<(?:/|~)[^>]{0,1024}>|(?<![\w:/.-])(?:~/|/|\.{1,2}/|\.work/)[^\s)\]]+')
MEMORY_REPO = re.compile(r'(?<![\w./@%+-])([a-z\d][a-z\d-]{0,38}/[a-z\d_.-]{1,100})(?![\w./%+-])', re.I)
MEMORY_STOP = set("""
a about add after again all already also an and any anything app are around artifact artifacts as
at audio be because been before being below best better both brief build but by came can caption
captions check checked claim claims clip code comment comments creator creators current day days
demo did do does each enough even every evidence exact example fact files first five follow for
four frame frames free from full get getting github give go going good got great guide had happen
has have he help her here how idea ideas if in instructions into is it its just last left let like
link links list listed little local longer lot made make making many may might minute months more
most much my name names need never new next no not note notes of off official on once one only or
other our out over own particular people per person practice project projects proof put really
recovered reel reels remaining repo repositories repository research same says see send sent setup
she short should show shown shows since single six skill skills so some someone something sort
source sources start step still such supporting sure take tasks tell tested than that the their
them then there these they thing things think this those three through times timestamp timestamps
title to today tool tools top transcript trying turn two unclear unknown unresolved unverified up
url urls use used useful using very via video videos want was we well were what when where which
while who will with without work worked worth would yes you your yourself
""".split())


def memory_url_text(raw: str) -> str:
    """Trim prose and Markdown delimiters while keeping parentheses in a URL."""
    value = raw.rstrip('.,:;!?')
    for opening, closing in (('[', ']'), ('(', ')')):
        excess = value.count(closing) - value.count(opening)
        if excess > 0:
            trailing = len(value) - len(value.rstrip(closing))
            value = value[:len(value) - min(excess, trailing)]
    return value


def memory_reference(raw: str) -> str:
    """Use public HTTP(S) identities. Drop credentials, opaque queries and fragments."""
    raw = memory_url_text(raw)
    if not raw or len(raw) > 4096:
        return ''
    if '://' not in raw:
        raw = 'https://' + raw
    try:
        parts = urlsplit(raw)
        host = (parts.hostname or '').lower().removeprefix('www.')
        if (parts.scheme not in {'http', 'https'} or parts.username is not None or parts.password is not None
                or parts.port not in {None, 80, 443}
                or not re.fullmatch(r'(?:[a-z0-9-]+\.)+[a-z]{2,}', host)
                or host.endswith(('.internal', '.local', '.localhost', '.home', '.lan'))
                or host in TIKTOK_HOSTS | INSTAGRAM_HOSTS):
            return ''
        path = parts.path.rstrip('/')
        if host == 'github.com':
            repo = github_repo(path)
            return 'https://github.com/' + repo if repo else ''
        # A query can select distinct documents at an otherwise identical path.
        if any(not (k.lower().startswith('utm_') or k.lower() in {'fbclid', 'gclid'})
               for k, _ in parse_qsl(parts.query, keep_blank_values=True)):
            return ''
        url = f'https://{host}{path}'
        return url if len(url) <= 240 else ''
    except ValueError:
        return ''


def memory_excerpt(text: str, limit: int) -> str:
    text = MEMORY_URL.sub(lambda m: memory_reference(m[0]), text)
    text = MEMORY_LOCAL_PATH.sub(' ', text)
    return ' '.join(text.split())[:limit].strip()


def artifact_references(text: str, *, linked_repos: frozenset[str] = frozenset()) -> set[str]:
    """Find canonical public URLs and GitHub owner/repo candidates in untrusted text."""
    text = MEMORY_LOCAL_PATH.sub(' ', text)
    refs = {ref for m in MEMORY_URL.finditer(text) if (ref := memory_reference(m[0]))}
    words_only = MEMORY_URL.sub(' ', text)
    for m in MEMORY_REPO.finditer(words_only):
        repo = m[1].rstrip('.').removesuffix('.git').lower()
        owner, name = repo.split('/')
        if (owner.isdigit() or name in {'.', '..', ''}
                or owner in {'docs', 'scripts', 'src', 'tests', 'assets', 'mnt', 'tmp', 'bin', 'usr', 'var', 'notes'}
                or owner in {'g', 'mg', 'kg', 'ml', 'dl', 'mcg', 'ug', 'mmol', 'grams', 'kcal', 'iu'}
                or repo in {'ci/cd', 'and/or', 'input/output', 'vitamin/mineral', 'include/exclude'}):
            continue
        # A slash in ordinary prose is weak evidence. Keep isolated identifiers,
        # Markdown code/link labels, and explicit repository references in prose.
        before = words_only[max(0, m.start() - 64):m.start()].rsplit('\n', 1)[-1].rstrip()
        after = words_only[m.end():m.end() + 64].split('\n', 1)[0].lstrip()
        standalone = not before or not after or before.endswith(('`', '[', ':')) or after.startswith(('`', ']'))
        named = re.search(r'(?i)\b(?:repo(?:sitory)?|github|see|use|using|from|try)\s*$', before)
        url = 'https://github.com/' + repo
        if (url in linked_repos or standalone or named or any(c in m[1] for c in '-_')
                or any(c.isupper() for c in m[1][1:])):
            refs.add(url)
    return refs


def memory_signals(text: str, *, linked_repos: frozenset[str] = frozenset()) -> tuple[set, set]:
    words_only = MEMORY_URL.sub(' ', MEMORY_LOCAL_PATH.sub(' ', text))
    words_only = MEMORY_REPO.sub(' ', words_only)
    words = {w for w in re.findall(r'[^\W\d_][\w-]{2,39}', words_only.casefold())
             if w not in MEMORY_STOP and not w.startswith(('http', 'instagram-', 'tiktok-'))}
    return artifact_references(text, linked_repos=linked_repos), words


BARE_DOMAIN = re.compile(
    r'(?<![\w./@-])(?:[a-z\d](?:[a-z\d-]{0,61}[a-z\d])?\.)+[a-z]{2,63}(?![\w@-]|\.[\w-])',
    re.I | re.ASCII)


def frame_position(frame: dict) -> dict:
    """Where an image sits in its source: a video time or a carousel slide, never both."""
    if ('seconds' in frame) != ('slide' in frame):
        if 'slide' in frame:
            if type(frame['slide']) is int and 1 <= frame['slide'] <= SLIDE_LIMIT:
                return {'slide': frame['slide']}
        elif type(frame['seconds']) in (float, int) and 0 <= frame['seconds'] < math.inf:
            return {'seconds': frame['seconds']}
    raise ValueError('invalid frame position')


def visual_candidates(caption: str, transcript: dict, frames: list[dict]) -> list[dict]:
    """Normalized leads into the raw evidence. Reserve room for each channel."""
    leads = {}
    seen = {channel: set() for channel in ('caption', 'transcript', 'ocr')}
    # Every place each lead turns up, counted past the caps that limit the evidence listed.
    places = {}

    def collect(text, location, place):
        channel = location['source']
        if not isinstance(text, str) or not text:
            return
        references = artifact_references(text)
        items = []
        for ref in sorted(references):
            if ref.startswith('https://github.com/'):
                items.append(('github_repo', ref.removeprefix('https://github.com/')))
            else:
                items.append(('url', ref))
        # Keep an explicit GitHub deep link alongside its normalized repository.
        for match in MEMORY_URL.finditer(text):
            raw = memory_url_text(match[0])
            if memory_reference(raw).startswith('https://github.com/'):
                parts = urlsplit(raw if '://' in raw else 'https://' + raw)
                if len(parts.path) <= 220:
                    items.append(('url', 'https://github.com' + parts.path))
        # Remove whole URL spans first, including rejected credential-bearing URLs.
        bare = MEMORY_URL.sub(' ', MEMORY_LOCAL_PATH.sub(' ', text))
        for match in BARE_DOMAIN.finditer(bare):
            if ref := memory_reference(match[0]):
                items.append(('domain', urlsplit(ref).hostname))
        for key in items:
            places.setdefault(key, set()).add(place)
            if key in seen[channel] or len(seen[channel]) >= 16:
                continue
            seen[channel].add(key)
            leads.setdefault(key, []).append(location)

    collect(caption, {'source': 'caption'}, 'caption')
    segments = transcript.get('segments')
    if isinstance(segments, list) and any(isinstance(s, dict) and s.get('text') for s in segments):
        for segment in segments:
            if isinstance(segment, dict):
                location = {'source': 'transcript'}
                start = segment.get('start')
                if type(start) in (int, float) and 0 <= start <= 600:
                    location['seconds'] = start
                collect(segment.get('text'), location, 'transcript')
    else:
        collect(transcript.get('text'), {'source': 'transcript'}, 'transcript')
    for index, frame in enumerate(frames):
        position = frame_position(frame)
        # A repo on one slide of a carousel is normal, so only a video frame counts as a doubtful single read.
        place = index if 'seconds' in position else 'slide'
        for line_number, line in enumerate(frame['lines'], 1):
            collect(line['text'], {'source': 'ocr', **position, 'line': line_number}, place)
    return [{'kind': kind, 'value': value, 'evidence': evidence,
             **({'seen_once': True} if len(places[kind, value]) == 1
                and type(next(iter(places[kind, value]))) is int else {})}
            for (kind, value), evidence in leads.items()]


def prior_note_summary(path: Path, document: dict) -> dict:
    meta, body = document['metadata'], document['body']
    sections = dict(re.findall(r'^## ([^\n]+)\n([\s\S]*?)(?=^## |\Z)', body, re.M))
    heading = re.search(r'^# ([^\n]+)', body, re.M)
    title = memory_excerpt(heading[1] if heading else path.stem, 160)
    claim = sections.get('Claim', '')
    artifacts = sections.get('Artifacts and evidence', '')
    refs, terms = memory_signals(artifacts)
    linked_repos = {url for match in MEMORY_URL.finditer(artifacts)
                    if (url := memory_reference(match[0])).startswith('https://github.com/')}
    _, focal = memory_signals(title + ' ' + claim)
    _, title_terms = memory_signals(title)
    # Noninitial proper names as well as acronyms/camel case identify a subject
    # even when the title uses a different name, e.g. a generic roundup.
    names = {w.casefold() for w in re.findall(r'(?<= )[A-Z][a-zA-Z0-9-]{2,}', title + ' ' + claim)}
    acronyms = {w.casefold() for w in re.findall(r'\b[A-Z]{3,}[A-Z0-9]*\b', title + ' ' + claim)}
    summary = {k: meta[k] for k in ('source_id', 'status', 'review', 'acted_on', 'reference_only', 'saved_at')}
    summary.update(filename=path.name, title=title, claim=memory_excerpt(claim, 300))
    if human := memory_excerpt(sections.get('Human notes', ''), 240):
        summary['human_notes'] = human
    return {'summary': summary, 'refs': refs, 'focal': focal, 'terms': terms | focal,
            'anchors': title_terms | names, 'acronyms': acronyms, 'linked_repos': linked_repos}


def memory_asset_json(work: Path, sid: str, asset: object, name: str) -> dict:
    """Read optional evidence only from that source's prepared asset layouts."""
    if not isinstance(asset, str) or not SOURCE_ID.fullmatch(sid):
        return {}
    try:
        root = work.resolve()
        file = Path(asset).resolve()
        relative = file.relative_to(root)
        parts = relative.parts
        current = (len(parts) in (3, 4) and parts[:2] == ('assets', sid) and file.name == f'{name}.json')
        legacy = (name == 'transcript' and sid.startswith('instagram-') and len(parts) == 4
                  and parts[0] == 'extraction' and re.fullmatch(r'\d{8}-\d{6}', parts[1])
                  and parts[2] == sid.removeprefix('instagram-') and file.name == 'transcript-large-v3-turbo.json')
        if not (current or legacy) or not file.is_file():
            return {}
        with file.open('rb') as stream:
            data = stream.read(10 * 1024**2 + 1)
        if len(data) <= 10 * 1024**2:
            result = json.loads(data)
            return result if isinstance(result, dict) else {}
    except (OSError, ValueError, RuntimeError, RecursionError):
        pass
    return {}


def source_text(entry: dict, work: Path) -> str:
    """The words one prepared source contains: title, caption, transcript and on-screen text, or a page's text."""
    assets = entry['assets']
    sid = entry['source_id']
    transcript = memory_asset_json(work, sid, assets.get('transcript'), 'transcript')
    parts = [assets.get('title'), assets.get('caption'), transcript.get('text')]
    ocr = memory_asset_json(work, sid, assets.get('ocr'), 'ocr')
    frames = ocr.get('frames', [])
    if isinstance(frames, list):
        for frame in frames[:FRAME_LIMIT]:
            lines = frame.get('lines', []) if isinstance(frame, dict) else []
            if isinstance(lines, list):
                parts.extend(line.get('text') for line in lines[:128] if isinstance(line, dict))
    parts = [t[:65536] for t in parts if isinstance(t, str)]
    if page := memory_asset_json(work, sid, assets.get('page'), 'page'):
        # The page's own address names the repository it is about. A list of tools is often longer than a caption.
        texts = [*entry['source_urls'], *(page.get(field) for field in ('address', 'description', 'text'))]
        parts += [t[:PAGE_MATCH_CHARACTERS] for t in texts if isinstance(t, str)]
    return '\n'.join(parts)


def related_prior_notes(entry: dict, index: list[dict], work: Path) -> list[dict]:
    """Rank exact references first, then informative overlap with a note's subject."""
    sid, own_note = entry['source_id'], Path(entry.get('note_path') or '').name
    evidence_text = source_text(entry, work)
    linked_repos = frozenset(url for note in index for url in note['linked_repos'])
    refs, terms = memory_signals(evidence_text, linked_repos=linked_repos)
    from collections import Counter
    from math import log
    frequency = Counter(term for note in index for term in note['terms'])
    ranked = []
    for note in index:
        if note['summary']['source_id'] == sid or note['summary']['filename'] == own_note:
            continue
        exact = refs & note['refs']
        overlap = terms & note['terms']
        focus = overlap & note['focal']
        rare = {w for w in focus if frequency[w] <= max(2, len(index) // 5)}
        anchors = rare & note['anchors']
        named = anchors & note['acronyms']
        if not exact and not named and (not anchors or len(rare) < 2):
            continue
        weights = {w: log(1 + len(index) / frequency[w]) * (1 + (w in focus) + (w in anchors))
                   for w in overlap}
        best = sorted(overlap, key=lambda w: (-weights[w], w))[:5]
        score = sum(weights[w] for w in best)
        summary = {**note['summary'], 'references': (sorted(exact) + sorted(note['refs'] - exact))[:5],
                   'reason': {'references': sorted(exact)[:5], 'terms': best}}
        ranked.append((-len(exact), -score, summary['source_id'], summary))
    return [row[-1] for row in sorted(ranked)[:5]]


# One row per tool across posts, kept beside the inbox, so a decided tool is not brought up again.
def new_ledger() -> dict:
    return {'version': 1, 'items': {}, 'trials': {}}


def check_row(row: object) -> None:
    text_or_none = (str, type(None))
    if not (isinstance(row, dict) and isinstance(row['name'], str) and row['name'].strip()
            and isinstance(row['job'], str) and isinstance(row['link'], text_or_none)
            and isinstance(row['finding'], text_or_none) and isinstance(row['sources'], list)
            and all(isinstance(sid, str) for sid in row['sources']) and isinstance(row['history'], list)):
        raise ValueError('invalid row')
    if row['checked_on'] is not None:
        real_day(row['checked_on'])
    for decision in row['history'] + ([] if row['decision'] is None else [row['decision']]):
        check_record(decision)


def trial_fields(raw: dict) -> dict:
    """Check the fields that open a trial, whether they come from a payload or the ledger."""
    items, minutes = raw.get('items'), raw.get('limit_minutes')
    if not (isinstance(items, list) and len(items) in (1, 2) and all(isinstance(key, str) for key in items)):
        raise InputError('A trial needs one or two item keys in items.')
    if len(set(items)) != len(items):
        raise InputError('A head-to-head needs two different items.')
    # bool is a subclass of int, so compare the type itself.
    if type(minutes) is not int or not 5 <= minutes <= 240:
        raise InputError('A trial limit_minutes must be a whole number from 5 to 240.')
    project = one_line(raw.get('project'), 'A trial project', NAME_LIMIT)
    if '/' in project or '\\' in project or project.startswith(('~', '.')):
        raise InputError('A trial project is a name, never a path.')
    # Trials opened before these two fields existed lack them, so only opening a new one insists on them.
    plan = {}
    if raw.get('next_step') is not None:
        plan['next_step'] = one_line(raw['next_step'], 'A trial next_step', STEP_LIMIT)
    if raw.get('due_on') is not None:
        plan['due_on'] = real_day(raw['due_on'])
    return {'question': one_line(raw.get('question'), 'A trial question', QUESTION_LIMIT),
            'job': one_line(raw.get('job'), 'A trial job', NAME_LIMIT), 'items': list(items),
            'limit_minutes': minutes, 'success': one_line(raw.get('success'), 'A trial success test', SUCCESS_LIMIT),
            'project': project, **plan, 'said': owners_words(raw.get('said'), 'A trial')}


def closing_fields(raw: dict, items: list[str]) -> dict:
    """Check how a trial of these items ended."""
    state, winner = raw.get('state'), raw.get('winner')
    if state not in ('done', 'dropped'):
        raise InputError('A trial closes as done or dropped.')
    if winner is not None and (state == 'dropped' or winner not in items):
        raise InputError("A winner must be one of the trial's item keys, and a dropped trial has none.")
    return {'state': state, 'result': one_line(raw.get('result'), 'A trial result', RESULT_LIMIT), 'winner': winner}


def check_trial(trial: object, rows: dict) -> None:
    if not isinstance(trial, dict):
        raise ValueError('invalid trial')
    fields = trial_fields(trial)
    real_day(trial['opened_on'])
    if any(key not in rows for key in fields['items']):
        raise ValueError('trial of an unknown item')
    if trial['state'] != 'open':
        closing_fields({key: trial[key] for key in ('state', 'result', 'winner')}, fields['items'])
        real_day(trial['closed_on'])
        owners_words(trial['closed_said'], 'A closed trial')


def load_ledger(path: Path) -> tuple[dict, str | None]:
    """Return the ledger and the text it was read from, which is None when there is no file yet."""
    unreadable = f'Ledger unreadable: {path}; preserve it and repair it, or wait for sync.'
    if path.is_symlink():
        raise InputError(f'Symlinked ledger: {path}; verify vault mapping.')
    try:
        text = path.read_text(encoding='utf-8')
    except FileNotFoundError:
        # iCloud stands a hidden placeholder in for a file it has not downloaded.
        if os.path.lexists(path.with_name(f'.{path.name}.icloud')):
            raise InputError(f'{path.name} is not downloaded yet; let the vault finish syncing, then run again.')
        return new_ledger(), None
    except (OSError, UnicodeError) as exc:
        raise InputError(unreadable) from exc
    try:
        ledger = json.loads(text)
        if ledger['version'] != 1 or not isinstance(ledger['items'], dict) or not isinstance(ledger['trials'], dict):
            raise ValueError('unknown ledger schema')
        for row in ledger['items'].values():
            check_row(row)
        for trial in ledger['trials'].values():
            check_trial(trial, ledger['items'])
    except (ValueError, KeyError, TypeError, RecursionError) as exc:
        raise InputError(unreadable) from exc
    return ledger, text


def read_ledger(path: Path) -> dict:
    return load_ledger(path)[0]


def storable(text: str, what: str) -> str:
    """Refuse text that would fail part way through writing it."""
    try:
        text.encode('utf-8')
    except UnicodeError as exc:
        raise InputError(f'{what} cannot store this text; remove the broken characters.') from exc
    return text


def ledger_text(ledger: dict) -> str:
    return storable(json.dumps(ledger, indent=2, ensure_ascii=False) + '\n', 'The ledger')


def write_ledger(path: Path, ledger: dict, expected_text: str | None) -> None:
    if load_ledger(path)[1] != expected_text:
        raise ConflictError(f'{path.name} changed during this run; left intact. Run the same command again.')
    atomic_write(path, ledger_text(ledger))


def item_key(name: str, link: str | None) -> str:
    if link is not None:
        if not (reference := memory_reference(link)):
            raise InputError(f'Unusable link for {name}: use its public web or GitHub address, or omit link.')
        return reference
    slug = re.sub(r'[^\w+#]+', '-', name.casefold()).strip('-')
    if not slug:
        raise InputError('An item name needs letters or numbers.')
    return 'name:' + slug


def checked_item(raw: object, now: datetime) -> dict:
    check_keys(raw, ITEM_KEYS, 'item')

    def line(field):
        return one_line(raw.get(field), f'An item {field}', NAME_LIMIT)

    item = {'name': line('name'), 'job': line('job'), 'link': raw.get('link'),
            'source_id': raw.get('source_id'), 'finding': raw.get('finding'),
            'checked_on': raw.get('checked_on'), 'decision': None}
    if item['link'] is not None:
        if not isinstance(item['link'], str):
            raise InputError('An item link must be text.')
        item['link'] = item_key(item['name'], item['link'])
    item_key(item['name'], None)
    if item['source_id'] is not None:
        required_source_id(raw, 'item')
    if item['finding'] is not None and not isinstance(item['finding'], str):
        raise InputError('An item finding must be text.')
    if item['checked_on'] is not None:
        real_day(item['checked_on'])
    if raw.get('decision') is not None:
        check_keys(raw['decision'], DECISION_KEYS, 'decision')
        item['decision'] = checked_decision(raw['decision'], now)
    return item


def item_row(ledger: dict, name: str, link: str | None, batch: list[dict]) -> str:
    """Find the key of the row an item belongs to, which may be a new one."""
    rows, by_name = ledger['items'], item_key(name, None)
    if link:
        # One GitHub repository can hold several tools, and its address is cut to the repository.
        if link in rows and item_key(rows[link]['name'], None) != by_name:
            raise InputError(f'{link} is recorded as {rows[link]["name"]}, not {name}. Use the recorded name if it '
                             'is the same tool, or leave out the link if it is a different tool at the same address.')
        # A link found after a name-only mention takes that row over, decision and all.
        if link not in rows and by_name in rows and not rows[by_name]['link']:
            links = {item['link'] for item in batch if item['link'] and item_key(item['name'], None) == by_name}
            links |= {key for key, row in rows.items() if row['link'] and item_key(row['name'], None) == by_name}
            if len(links) > 1:
                raise InputError(f'More than one link is called {name}, so the order would pick which one gets the '
                                 'row recorded by name. First record, on its own, the link that row means.')
            rows[link] = {**rows.pop(by_name), 'link': link}
            for trial in ledger['trials'].values():
                trial['items'] = [link if key == by_name else key for key in trial['items']]
                if trial.get('winner') == by_name:
                    trial['winner'] = link
        return link
    linked = [key for key, row in rows.items() if row['link'] and item_key(row['name'], None) == by_name]
    if len(linked) > 1:
        raise InputError(f'More than one tool is called {name}; give this item its link.')
    return linked[0] if linked else by_name


def merge_items(ledger: dict, items: list[dict], now: datetime) -> dict:
    """Return the ledger with these sightings and decisions added. The input is left alone."""
    result = copy.deepcopy(ledger)
    rows = result['items']
    decided = {}
    batch = [checked_item(raw, now) for raw in items]
    # Linked items go first, so a name-only one is matched against every row this batch knows about.
    for item in sorted(batch, key=lambda item: item['link'] is None):
        key = item_row(result, item['name'], item['link'], batch)
        row = rows.setdefault(key, {'name': item['name'], 'link': item['link'], 'job': item['job'],
                                    'finding': None, 'checked_on': None, 'sources': [],
                                    'decision': None, 'history': []})
        row['job'] = item['job']
        if item['finding'] is not None:
            row.update(finding=item['finding'], checked_on=item['checked_on'])
        elif item['checked_on'] is not None:
            row['checked_on'] = item['checked_on']
        if item['source_id'] and item['source_id'] not in row['sources']:
            row['sources'].append(item['source_id'])
        if decision := item['decision']:
            first = decided.setdefault(key, decision)
            if keep_stored(first, decision) is not first:
                raise InputError(f'Two decisions for {item["name"]}; record one.')
            current = keep_stored(row['decision'], decision)
            if row['decision'] and current is not row['decision']:
                row['history'].append(row['decision'])
            row['decision'] = current
    return result


def find_trial(trials: dict, fields: dict) -> str | None:
    """The id of a stored trial that was opened with exactly these fields."""
    return next((trial_id for trial_id, trial in trials.items()
                 if all(trial.get(key) == fields.get(key) for key in TRIAL_FIELDS)), None)


def open_trial(ledger: dict, raw: dict, now: datetime) -> None:
    check_keys(raw, {'action', *TRIAL_FIELDS}, 'trial')
    fields, trials = trial_fields(raw), ledger['trials']
    if find_trial(trials, fields):
        return  # A rerun, perhaps after midnight or after the trial was closed.
    for field in ('next_step', 'due_on'):
        if field not in fields:
            raise InputError(f'A new trial needs {field}: the first thing to do, and the day it ends.')
    day = local_day(now)
    if not day <= fields['due_on'] <= local_day(now + timedelta(days=TRIAL_DAYS)):
        raise InputError(f'A trial due_on must be a date from today to {TRIAL_DAYS} days from now. If this file was '
                         'stopped part way on an earlier day, agree a new date and run it again.')
    running = [trial['question'] for trial in trials.values() if trial['state'] == 'open']
    if len(running) >= OPEN_TRIAL_LIMIT:
        raise InputError(f'Only {OPEN_TRIAL_LIMIT} trials can be open at once. Close one first: ' + ' / '.join(running))
    for key in fields['items']:
        if key not in ledger['items']:
            raise InputError(f'No ledger item {key}; use the key that --known prints. '
                             'Adding a link to a tool changes its key to the link.')
        if ledger['items'][key]['job'].casefold() != fields['job'].casefold():
            raise InputError(f'{key} does the job "{ledger["items"][key]["job"]}", not "{fields["job"]}".')
    slug = re.sub(r'[^\w+#]+', '-', fields['question'].casefold()).strip('-')
    if not slug:
        raise InputError('A trial question needs letters or numbers.')
    if (trial_id := f'{day}-{slug}') in trials:
        raise InputError(f'{trial_id} is already recorded with different fields.')
    trials[trial_id] = {**fields, 'state': 'open', 'opened_on': day}


def close_trial(ledger: dict, raw: dict, now: datetime) -> None:
    check_keys(raw, {'action', 'id', 'state', 'result', 'winner', 'said'}, 'trial')
    trial_id = raw.get('id')
    trial = ledger['trials'].get(trial_id) if isinstance(trial_id, str) else None
    if trial is None:
        raise InputError(f'No trial {trial_id}.')
    closed = {**closing_fields(raw, trial['items']), 'closed_said': owners_words(raw.get('said'), 'Closing a trial')}
    if trial['state'] == 'open':
        trial.update(closed, closed_on=local_day(now))
    elif any(trial[key] != value for key, value in closed.items()):
        raise InputError(f'{trial_id} is already closed differently.')


def apply_trials(ledger: dict, trials: list[dict], now: datetime) -> dict:
    """Return the ledger with these trials opened or closed. The input is left alone."""
    result = copy.deepcopy(ledger)
    actions = {'open': open_trial, 'close': close_trial}
    for raw in trials:
        action = raw.get('action') if isinstance(raw, dict) else None
        if action not in tuple(actions):
            raise InputError('Each trial must be a mapping whose action is open or close.')
        actions[action](result, raw, now)
    return result


def trial_brief(trial_id: str, ledger: dict) -> str:
    """What the separate work is given: reviewed fields only, nothing quoted from a post or the owner."""
    trial = ledger['trials'][trial_id]
    tools = [ledger['items'][key] for key in trial['items']]
    return '\n'.join([f'Question: {trial["question"]}', 'Tools:',
                      *(f'- {row["name"]}: {row["link"]}' if row['link'] else f'- {row["name"]}' for row in tools),
                      f'Time limit: {trial["limit_minutes"]} minutes', f'Success test: {trial["success"]}',
                      *([f'First step: {trial["next_step"]}'] if trial.get('next_step') else []),
                      *([f'Finish by: {trial["due_on"]}'] if trial.get('due_on') else []),
                      'Ask before installing anything.'])


def open_trials(ledger: dict, now: datetime) -> list[dict]:
    from datetime import date
    today = date.fromisoformat(local_day(now))
    return [{'id': trial_id, 'question': trial['question'],
             'days_open': (today - date.fromisoformat(trial['opened_on'])).days,
             'next_step': trial.get('next_step'), 'due_on': trial.get('due_on'),
             'overdue': bool(trial.get('due_on')) and trial['due_on'] < today.isoformat(),
             # The names let the agent ask about the tools; the keys are what a winner is given as.
             'items': [{'key': key, 'name': ledger['items'][key]['name']} for key in trial['items']]}
            for trial_id, trial in ledger['trials'].items() if trial['state'] == 'open']


def trial_progress(key: str, decided_on: str, ledger: dict) -> str | None:
    """Whether this choice to try a tool has a trial: 'open', 'ended', or None. Trials closed before it do not count."""
    states = [trial['state'] for trial in ledger['trials'].values()
              if key in trial['items'] and (trial['state'] == 'open' or trial['closed_on'] >= decided_on)]
    return 'open' if 'open' in states else 'ended' if states else None


def check_new_trial_choices(before: dict, after: dict, note_decisions: dict) -> None:
    """Refuse a new choice to try something that comes without a trial, because nothing would bring it back.

    Choices recorded before this rule, and things the owner has already tried, are left alone.
    """
    def untried(key, decision):
        return not decision.get('used_on') and trial_progress(key, decision['decided_on'], after) is None

    missing = []
    for key, row in after['items'].items():
        old = before['items'].get(key) or before['items'].get(item_key(row['name'], None)) or {}
        if row['decision'] and row['decision']['choice'] == 'trial' and row['decision'] != old.get('decision'):
            if untried(key, row['decision']):
                missing.append(row['name'])
    for sid, decision in note_decisions.items():
        if decision['choice'] == 'trial' and not decision.get('used_on') and all(untried(key, decision) for key, row in after['items'].items()
                                                 if sid in row['sources']):
            missing.append(sid)
    if missing:
        raise InputError(f'{", ".join(missing)}: to choose trial, open a trial of the tool in the same file, with a '
                         'next_step and a due_on. Otherwise choose later.')


def open_items(documents: dict, ledger: dict, now: datetime) -> list[dict]:
    """Choices the owner has not finished, without their words. Tools from no saved post go last.

    Open trials are listed by open_trials instead.
    """
    from datetime import date
    today = date.fromisoformat(local_day(now))
    saved = {sid: document['metadata']['saved_at'] for sid, (_, document) in documents.items()}

    def listed(name, reason, since, saved_at, **identity):
        return {'name': name, **identity, 'reason': reason, 'since': since,
                'days': max(0, (today - date.fromisoformat(since)).days), 'saved_at': saved_at}

    rows, covered = [], set()
    for key, row in ledger['items'].items():
        decision = row['decision']
        if not decision or decision['choice'] not in ('later', 'trial'):
            continue
        covered.update((sid, decision['choice']) for sid in row['sources'])
        reason = 'later'
        if decision['choice'] == 'trial':
            progress = trial_progress(key, decision['decided_on'], ledger)
            if progress == 'open':
                continue
            reason = 'trial-ended' if progress or decision.get('used_on') else 'trial-not-opened'
        dates = [saved[sid] for sid in row['sources'] if sid in saved]
        rows.append(listed(row['name'], reason, decision['decided_on'],
                           max(dates, key=timestamp) if dates else None, key=key))
    for sid, (path, document) in documents.items():
        note = document['metadata']
        if note['status'] == 'blocked':
            continue
        decision = note.get('decision') or {}
        choice = decision.get('choice') or {'new': 'undecided', 'keep': 'adopt'}.get(note['review'], note['review'])
        tools = [row for row in ledger['items'].values() if sid in row['sources']]
        settled = tools and choice in ('undecided', 'later', 'trial') and all(row['decision'] for row in tools)
        if (sid, choice) in covered or settled:
            continue  # The tools from this post already say it.
        if choice == 'trial':
            progress = {trial_progress(key, decision['decided_on'], ledger)
                        for key, row in ledger['items'].items() if sid in row['sources']}
            reason = (None if 'open' in progress else
                      'trial-ended' if 'ended' in progress or note.get('acted_on') else 'trial-not-opened')
        elif choice == 'adopt':
            adopted = [row['decision'] for row in tools if row['decision'] and row['decision']['choice'] == 'adopt']
            used = adopted and all(tool_decision.get('used_on') for tool_decision in adopted)
            reason = 'kept-unused' if kept_pending(note) and not used else None
        else:
            reason = choice if choice in ('later', 'undecided') else None
        if reason:
            heading = re.search(r'^# ([^\n]+)', document['body'], re.M)
            since = decision.get('decided_on') or local_day(timestamp(note.get('first_published_at') or note['processed_at']))
            rows.append(listed(heading[1] if heading else path.stem, reason, since, note['saved_at'], source_id=sid))
    return sorted(rows, key=lambda row: (row['saved_at'] is None, -row['days']))


def known_jobs(ledger: dict) -> list[str]:
    """Each job once, ignoring case as trials and --known do."""
    return sorted({row['job'].casefold(): row['job'] for row in ledger['items'].values()}.values(), key=str.casefold)


def known_items(text: str, ledger: dict) -> list[dict]:
    """Rows this text mentions by link or whole name, decided ones first when there are too many."""
    rows = ledger['items'].values()
    references = artifact_references(text, linked_repos=frozenset(row['link'] for row in rows if row['link']))
    # A name inside an address belongs to that address, which may be another tool's.
    words = MEMORY_URL.sub(' ', text)

    def named(name):
        # Short names are too often ordinary words, so those match by link only.
        pattern = r'(?<![\w-])' + r'\s+'.join(map(re.escape, name.split())) + r'(?![\w-])'
        return len(name) >= 4 and re.search(pattern, words, re.IGNORECASE)

    matches = [{'key': key, **copy.deepcopy(row)} for key, row in ledger['items'].items()
               if row['link'] in references or named(row['name'])]
    if len(matches) > KNOWN_LIMIT:
        matches.sort(key=lambda row: row['decision'] is None)
    return matches[:KNOWN_LIMIT]


def shared_rows(text: str, ledger: dict) -> list[dict]:
    """What --known shows other projects: matches by mention, whole name or job, without the owner's words."""
    rows = known_items(text, ledger)
    # Asked for outright, a short name or a job matches even though post text would not be scanned for it.
    whole = ' '.join(text.split()).casefold()
    link = '' if ' ' in whole else memory_reference(text.strip())  # Finds zed.dev as well as https://zed.dev.
    found = {row['key'] for row in rows}
    rows += [{'key': key, **row} for key, row in ledger['items'].items()
             if key not in found and (whole in (row['name'].casefold(), row['job'].casefold())
                                      or (link and row['link'] == link))]
    shared = []
    for row in rows:
        row = {key: value for key, value in row.items() if key != 'history'}
        if row['decision']:
            row['decision'] = {key: value for key, value in row['decision'].items() if key != 'said'}
        shared.append(row)
    return shared


def reconcile_notes(notes_dir: Path, cache: dict, *, prior_index: list[dict] | None = None) -> dict:
    if notes_dir.is_symlink() or not notes_dir.is_dir():
        raise InputError('Notes directory unavailable; verify vault mapping and sync.')
    result = copy.deepcopy(cache)
    known = entries_by_source(result)
    seen = set()
    for path in sorted(notes_dir.glob('*.md')):
        document = read_note(path)
        if prior_index is not None:
            prior_index.append(prior_note_summary(path, document))
        note = document['metadata']
        sid = note['source_id']
        linked = result['urls'].get(url_hash(note['source_url']), {})
        # A link-hash ID stands in until the link gives up its post. The note takes the post's ID when next published.
        if sid.startswith('url-') and linked.get('note_path') and Path(linked['note_path']).resolve() == path.resolve():
            sid = linked['source_id']
        if sid in seen:
            raise ConflictError(f'Multiple notes for {sid}; leave them intact and reconcile manually.')
        seen.add(sid)
        urls = note.get('source_urls', [note['source_url']])
        for url in urls:
            mapped = result['urls'].get(url_hash(url))
            if mapped and mapped['source_id'] != sid:
                raise ConflictError(f'Note/cache identity conflict for {path.name}.')
        entry = copy.deepcopy(known.get(sid, initial_entry({
            'source_id': sid, 'original_url': note['source_url'],
            'saved_at': note['saved_at'], 'source_urls': urls})))
        if entry.get('note_path') and Path(entry['note_path']).resolve() != path.resolve():
            raise ConflictError(f'Existing note path differs for {sid}; preserve both paths for review.')
        entry['source_urls'] = list(dict.fromkeys(entry['source_urls'] + urls))
        entry['note_path'] = str(path.resolve())
        entry['attempted'] = True
        # Human-only edits cannot acknowledge a preparation. Triage must copy its
        # run ID and outcome into the note; this also survives cache-write crashes.
        awaiting_updated_note = (entry.get('outcome') in TERMINAL and not entry.get('processed')
                                 and (not entry.get('preparation_run_id')
                                      or note.get('preparation_run_id') != entry['preparation_run_id']
                                      or note['status'] != entry['outcome']
                                      or note['blocked_reason'] != entry.get('blocked_reason')))
        # No cached preparation: a pre-existing note is authoritative for rebuild.
        if sid not in known:
            awaiting_updated_note = False
        if not entry.get('refresh_requested') and not awaiting_updated_note:
            entry.update(outcome=note['status'], blocked_reason=note['blocked_reason'], processed=True)
        merge_media_metadata(entry, note, preserve_current=bool(entry.get('refresh_requested') or awaiting_updated_note))
        save_entry(result, entry)
    # A missing/offloaded known note must not be recreated under another name.
    for sid, entry in entries_by_source(result).items():
        if entry.get('note_path') and sid not in seen:
            raise InputError(f'Known note for {sid} is unavailable; wait for sync, do not recreate it.')
    return result


def human_sections(body: str) -> dict:
    """Return each owner section whole, up to the next owner section or the end of the note."""
    sections = {}
    # The owner may write any other heading, even one the agent uses. The publisher puts these sections last,
    # so what follows them is the owner's; in a rearranged note, repeating agent text beats losing theirs.
    headings = [match for match in re.finditer(r'^## (.+)\s*$', body, re.MULTILINE)
                if match[1].strip() in {'Next action', 'Human notes'}]
    for index, match in enumerate(headings):
        if match[1].strip() in sections:
            raise ConflictError('Duplicate protected headings; preserve the note for review.')
        sections[match[1].strip()] = body[match.start():headings[index + 1].start() if index + 1 < len(headings) else len(body)]
    return sections


def sections_preserved(old: str, new: str) -> bool:
    """Compare owner sections, allowing only the line ending a last section needs once another follows it."""
    before, after = human_sections(old), human_sections(new)
    return before.keys() == after.keys() and all(
        after[name] == text or (not text.endswith('\n') and after[name] == text + '\n')
        for name, text in before.items())


def safe_write_note(path: Path, text: str, expected_text: str | None, *, decision: dict | None = None) -> None:
    """Reject observed conflicts; this is not an iCloud transaction guarantee.

    Caller must show the proposed change/summary before updating a user note.
    Existing human-owned data is immutable through this agent write helper,
    apart from what a decision from the owner sets.
    """
    proposed = parse_note(storable(text, path.name))
    if expected_text is not None:
        previous = parse_note(expected_text)
        old, new = previous['metadata'], proposed['metadata']
        agent_fields = {'processed_at', 'status', 'blocked_reason', 'source_urls', 'preparation_run_id'} | MEDIA_FIELDS
        allowed = apply_decision(old, decision) if decision else old
        if old['source_id'].startswith('url-') and not new['source_id'].startswith('url-'):
            allowed = {**allowed, 'source_id': new['source_id']}  # The link has since given up its post.
        for field in dict.fromkeys([*old, *DECISION_FIELDS]):
            if field not in agent_fields and new.get(field) != allowed.get(field):
                raise ConflictError(f'Would alter preserved note field: {field}.')
        if any(record not in new.get('media_kind_history', []) for record in old.get('media_kind_history', [])):
            raise ConflictError('Would erase media evidence history.')
        if old.get('media_kind_evidence', {}).get('origin') == 'user-confirmed':
            if any(old.get(k) != new.get(k) for k in ('media_kind', 'media_kind_evidence')):
                raise ConflictError('Would alter confirmed media kind.')
        if not set(old.get('source_urls', [old['source_url']])).issubset(new.get('source_urls', [new['source_url']])):
            raise ConflictError('Would erase original URL aliases.')
        if not sections_preserved(previous['body'], proposed['body']):
            raise ConflictError('Would alter next action or human notes.')
        # Re-read immediately before the write, after validation.
        if not path.exists() or path.read_text(encoding='utf-8') != expected_text:
            raise ConflictError('Note changed during preparation; left intact.')
        atomic_write(path, text)
    else:
        create_note(path, text)


def valid_week(value: str) -> bool:
    if not isinstance(value, str) or not re.fullmatch(r'\d{4}-W\d{2}', value):
        return False
    try:
        datetime.fromisocalendar(int(value[:4]), int(value[-2:]), 1)
        return True
    except ValueError:
        return False


def kept_pending(note: dict) -> bool:
    return (note['review'] == 'keep' and not note.get('acted_on')
            and note.get('reference_only') is False and note['status'] != 'blocked')


def review_counts(notes: list[dict]) -> dict:
    return {'kept_pending': sum(kept_pending(n) for n in notes),
            'later': sum(n['review'] == 'later' for n in notes),
            'unreviewed': sum(n['review'] == 'new' for n in notes)}


def note_counts(notes_dir: Path) -> dict:
    return review_counts([read_note(path)['metadata'] for path in notes_dir.glob('*.md')])


def pending_notes(cache: dict) -> list[dict]:
    return [copy.deepcopy(e) for e in entries_by_source(cache).values()
            if e.get('outcome') in TERMINAL and not e.get('processed')]


def summarize(captures: list[dict], cache: dict) -> dict:
    sources = entries_by_source(cache)
    source_ids = set(sources)
    waiting = {}
    for c in captures:
        sid = capture_source_id(c, cache)
        source_ids.add(sid)
        e = sources.get(sid, {})
        if e.get('outcome') not in TERMINAL:
            waiting[sid] = e.get('temporary_reason') or 'never-attempted'
    reasons = {reason: list(waiting.values()).count(reason) for reason in set(waiting.values())}
    classified = [e for e in sources.values() if e.get('outcome') in TERMINAL]
    # Pages are not posts, so they stay out of the media kinds and of both carousel shares.
    pages = {sid for sid, e in sources.items() if e.get('media_kind') == 'page'}
    classified_posts = [e for e in classified if e['source_id'] not in pages]
    blocked = [e for e in classified if e['outcome'] == 'blocked']
    carousel = sum(e.get('blocked_reason') == 'not-video' for e in blocked)
    known_media = [e for e in sources.values() if e.get('media_kind') in MEDIA_KINDS - {'unknown', 'page'} and e.get('media_kind_evidence')]
    known_carousels = sum(e['media_kind'] in {'carousel', 'mixed'} for e in known_media)
    return {'waiting': len(waiting), 'waiting_reasons': reasons, 'blocked': len(blocked),
            'not_video': carousel, 'classified': len(classified),
            'carousel_share': carousel / len(classified_posts) if classified_posts else None,
            'pending_notes': len(pending_notes(cache)),
            'completed_notes': sum(bool(e.get('processed') and e.get('note_path')) for e in sources.values()),
            'known_media_sources': len(known_media), 'carousel_sources': known_carousels,
            'unknown_media_sources': len(source_ids) - len(known_media) - len(pages),
            'carousel_share_known_media': known_carousels / len(known_media) if known_media else None,
            'media_kind_conflicts': sum(bool(e.get('media_kind_conflicts')) for e in sources.values())}


def write_new(path: Path, text: str) -> None:
    """Write a file that must not exist yet, and leave nothing behind if that fails."""
    with path.open('x', encoding='utf-8') as handle:
        try:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        except BaseException:
            path.unlink(missing_ok=True)
            raise


def part_path(path: Path) -> Path:
    """A temporary name beside the file, whose ending keeps it out of notes/*.md."""
    from uuid import uuid4
    return path.with_name(path.name + '.' + uuid4().hex + '.part')


def atomic_write(path: Path, text: str) -> None:
    temporary = part_path(path)
    write_new(temporary, text)
    temporary.replace(path)


def create_note(path: Path, text: str) -> None:
    """Give a new note its name only once it is whole, and never replace a file that has the name."""
    temporary = part_path(path)
    try:
        write_new(temporary, text)
        try:
            os.link(temporary, path)
        except OSError as exc:
            if exc.errno not in {errno.ENOTSUP, errno.EOPNOTSUPP, errno.EPERM}:
                raise
            write_new(path, text)  # This disk has no hard links, so only a kill part way can cut the note short.
    except FileExistsError as exc:
        raise ConflictError('Note already exists; re-read it instead of overwriting.') from exc
    finally:
        temporary.unlink(missing_ok=True)


def write_cache(path: Path, cache: dict) -> None:
    atomic_write(path, json.dumps(cache, indent=2, ensure_ascii=False) + '\n')


def read_cache(path: Path) -> dict:
    if not path.exists():
        return new_cache()
    try:
        result = json.loads(path.read_text(encoding='utf-8'))
        if result['version'] != 1 or not isinstance(result['urls'], dict):
            raise ValueError('unknown cache schema')
        entries_by_source(result)
        return result
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise InputError('Cache unreadable or conflicting; preserve it and reconcile from notes explicitly.') from exc


from contextlib import contextmanager


@contextmanager
def run_lock(path: Path):
    import fcntl
    with path.open('a+', encoding='utf-8') as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ConflictError('Another run holds the lock; wait for it to finish.') from exc
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)
    # Kernel locks release on exit/crash. The harmless lock file remains.


def classify_retrieval_error(message: str) -> dict:
    """Extractor wording is not proof of removal/private status or usable login."""
    lower = message.lower()
    # Post IDs can contain 429, so only the status counts.
    if 'http error 429' in lower or 'too many requests' in lower:
        return {'kind': 'rate-limit'}
    if any(s in lower for s in ('redirected to the login page', 'login required', 'log in to access',
                               'only available for registered users')):
        return {'kind': 'login'}
    # Checked after login, because a redirect to the login page also mentions a rate limit without proving one.
    if 'rate-limit' in lower:
        return {'kind': 'rate-limit'}
    if 'timed out' in lower or 'timeout' in lower:
        return {'kind': 'timeout'}
    if any(s in lower for s in ('name or service not known', 'nodename nor servname',
                               'network is unreachable', 'connection refused', 'connection reset',
                               'unable to resolve host', 'temporary failure in name resolution')):
        return {'kind': 'network'}
    if 'there is no video in this post' in lower:
        return {'kind': 'blocked', 'blocked_reason': 'not-video',
                'evidence': 'Instagram extractor received post metadata and reported no video in this post.'}
    return {'kind': 'ambiguous'}  # Public access cannot establish usable authenticated login.


def error_detail(text: str | None) -> str | None:
    """The last error line, safe to keep: no link queries or logins and no home-folder path."""
    lines = [line.strip() for line in (text or '').splitlines() if line.strip()]
    line = next((line for line in reversed(lines) if line.startswith('ERROR')), lines[-1] if lines else None)
    if line is None:
        return None
    line = re.sub(r'(https?://)(?:[^\s/?#]*@)?([^\s?#]*)\S*', r'\1\2', line)
    line = re.sub(r'(/[^\s?#]*)\?\S+', r'\1', line)  # Some errors quote only the path and query.
    return line.replace(str(Path.home()), '~')[:DETAIL_LIMIT]


def with_detail(failure: dict, text: str | None) -> dict:
    detail = error_detail(text)
    return {**failure, 'detail': detail} if detail else failure


def classify_metadata(info: dict) -> dict | None:
    if info.get('_type') in {'playlist', 'multi_video'}:
        return {'kind': 'blocked', 'blocked_reason': 'not-video',
                'evidence': 'Instagram metadata identifies a carousel/playlist; image and mixed posts are outside this MVP.'}
    return None


def visual_sample_times(duration: float, scenes: list[float]) -> list[float]:
    """Distribute up to 16 distinct cuts plus eight coverage points over the entire reel."""
    spaced = []
    for second in scenes:  # ffmpeg emits them in presentation order
        if 0 <= second < duration and (not spaced or second - spaced[-1] >= 0.75):
            spaced.append(second)
    if len(spaced) > 16:
        spaced = [spaced[round(i * (len(spaced) - 1) / 15)] for i in range(16)]
    for i in range(8):
        second = duration * i / 8
        if all(abs(second - previous) >= 0.75 for previous in spaced):
            spaced.append(second)
    return sorted(spaced)


def scan_times(duration: float) -> list[float]:
    """One sample per second, at most 180, spread evenly over longer videos."""
    count = min(SCAN_LIMIT, math.ceil(duration))
    return [duration * i / count for i in range(count)]


def confident_words(item: dict) -> set[str]:
    return {word for line in item['lines'] if line['confidence'] >= 0.5
            for word in re.findall(r'[^\W\d_]{4,}', line['text'].lower())}


def frames_worth_adding(base: list[set[str]], scan: list[set[str]],
                        limit: int = SCAN_FRAME_LIMIT) -> list[int]:
    """Indexes of the scan frames that show the most text the other frames missed, in time order."""
    # A word counts only if the frame before or after also has it, which removes most misreads.
    confirmed = [words & set().union(*scan[max(i - 1, 0):i], *scan[i + 1:i + 2]) for i, words in enumerate(scan)]
    covered = set().union(*base)
    chosen = []
    while confirmed and len(chosen) < limit:
        best = max(range(len(confirmed)), key=lambda i: len(confirmed[i] - covered))
        if len(confirmed[best] - covered) < 4:
            break
        chosen.append(best)
        covered |= confirmed[best]
    # A card on screen for about a second lands in one scan frame, so no neighbor confirms it.
    # A chosen frame's whole text is in the evidence, confirmed or not.
    seen = set().union(*base, *(scan[i] for i in chosen))
    while scan and len(chosen) < limit:
        best = max(range(len(scan)), key=lambda i: len(scan[i] - seen))
        if len(scan[best] - seen) < CARD_WORDS:
            break
        chosen.append(best)
        seen |= scan[best]
    return sorted(chosen)


# ffmpeg's showinfo logs both a header and one line per frame. Only frame lines carry evidence times.
SHOWINFO_PTS = re.compile(r'\[Parsed_showinfo_[^\]]+\]\s+n:\s*\d+\s+pts:\s*-?\d+\s+pts_time:([0-9.eE+-]+)\s')
# Probe only the local video containers accepted by the downloader, never playlists or network inputs.
LOCAL_VIDEO_INPUT = ['-protocol_whitelist', 'file', '-format_whitelist', 'mov,matroska,webm']
VISION_SETTINGS = {'recognition_level': 'accurate', 'languages': ['en-US'], 'language_correction': False}


def checked_ocr_report(raw: str, frames: list[dict]) -> dict:
    try:
        report = json.loads(raw)
        valid_header = (isinstance(report, dict) and report.get('engine') == 'Apple Vision'
                        and type(report.get('revision')) is int and report['revision'] > 0
                        and report.get('settings') == VISION_SETTINGS and isinstance(report.get('frames'), list)
                        and len(report['frames']) == len(frames))
        if not valid_header:
            raise ValueError
        for item, frame in zip(report['frames'], frames):
            if (not isinstance(item, dict) or item.get('image') != Path(frame['path']).name
                    or not isinstance(item.get('lines'), list) or
                    ('error' in item and not isinstance(item['error'], str))):
                raise ValueError
            for line in item['lines']:
                if (not isinstance(line, dict) or not isinstance(line.get('text'), str)
                        or type(line.get('confidence')) not in (float, int) or not 0 <= line['confidence'] <= 1):
                    raise ValueError
        return report
    except (ValueError, TypeError) as exc:
        raise InputError('Invalid local OCR report. Re-run preparation with the installed Vision helper.') from exc


def prepare_visual_text(media: Path, directory: Path, duration: float, deadline: float,
                        caption: str, transcript: dict, helper: Path) -> tuple[list[dict], Path]:
    if not math.isfinite(duration) or not 0 < duration <= 600:
        raise InputError('Invalid duration for frame sampling.')
    check_source_budget(directory, deadline=deadline)
    options = {'directory': directory, 'deadline': deadline, 'check': True}
    # A shared zero-based timeline covers media with a nonzero container start time.
    common = ['ffmpeg', '-nostdin', '-hide_banner', '-nostats', '-loglevel', 'info', '-copyts', '-start_at_zero',
              *LOCAL_VIDEO_INPUT]
    scan = bounded_run(common + ['-i', str(media), '-map', '0:v:0', '-an', '-vf',
                                 "scale=320:-2,select='gt(scene,0.22)',showinfo", '-fps_mode', 'passthrough',
                                 '-f', 'null', '-'], timeout=180, **options)
    scenes = [float(value) for value in SHOWINFO_PTS.findall(scan.stderr)]
    frames = []
    gaps = []
    for index, seek in enumerate(visual_sample_times(duration, scenes)):
        # Recreate interrupted samples from the local media. Never trust an old partial JPEG or its seek time.
        frame = directory / f'visual-{index:02d}.jpg'
        partial = directory / f'visual-{index:02d}.part.jpg'
        if partial.is_symlink() or frame.is_symlink():
            raise InputError('Unsafe frame destination.')
        capture = bounded_run(common + ['-y', '-ss', f'{seek:.6f}', '-i', str(media), '-map', '0:v:0',
                                        '-an', '-vf', 'scale=720:-2,showinfo', '-frames:v', '1',
                                        '-fps_mode', 'passthrough', '-q:v', '2', '-atomic_writing', '1', str(partial)],
                              timeout=30, **options)
        stamp = SHOWINFO_PTS.search(capture.stderr)
        if not stamp or not partial.is_file() or not partial.stat().st_size:
            gaps.append(f'No frame available at seek {seek:.6f}s.')
            continue
        actual = float(stamp.group(1))
        if not math.isfinite(actual) or actual < 0:
            raise InputError('Invalid decoded frame timestamp.')
        if frames and actual <= frames[-1]['seconds']:
            continue  # Multiple seeks can resolve to the same presentation timestamp on sparse streams.
        partial.replace(frame)
        frames.append({'seconds': actual, 'path': str(frame)})
    if not frames:
        raise InputError('No time-aligned video frame could be decoded.')
    report = ocr_images(frames, helper, timeout=180, directory=directory, deadline=deadline)
    frames = add_closer_frames(common, media, directory, duration, deadline, helper, frames, report, gaps)
    return frames, write_ocr_report(report, frames, directory, deadline, caption, transcript, gaps)


def add_closer_frames(common: list[str], media: Path, directory: Path, duration: float, deadline: float,
                      helper: Path, frames: list[dict], report: dict, gaps: list[str]) -> list[dict]:
    """Add the scan frames whose text the normal frames missed, with what was already read from them.

    Returns all frames in time order and keeps report['frames'] aligned with them. A scan that
    fails on its own leaves both as they were and records the gap.
    """
    folder = directory / 'text-scan'
    if folder.is_symlink():
        raise InputError('Unsafe scan folder.')
    if folder.exists():
        shutil.rmtree(folder)  # Left by an interrupted run.
    folder.mkdir()
    try:
        try:
            scanned, items = scan_video(common, media, folder, duration, deadline, helper)
        except VisionSetupError:
            raise
        except (subprocess.SubprocessError, OSError, ValueError) as exc:
            # The source's own deadline and disk limit still stop it; only the output cap is the scan's.
            if isinstance(exc, BudgetExceeded) and exc.kind != 'metadata-output-limit':
                raise
            gaps.append(SCAN_GAP)
            return frames
        pairs = list(zip(frames, report['frames']))
        times = {frame['seconds'] for frame in frames}
        moved = []
        try:
            for index in frames_worth_adding([confident_words(item) for item in report['frames']],
                                             [confident_words(item) for item in items]):
                frame = scanned[index]
                if frame['seconds'] in times:
                    continue
                times.add(frame['seconds'])
                kept = directory / Path(frame['path']).name
                if kept.is_symlink():
                    raise InputError('Unsafe frame destination.')
                Path(frame['path']).replace(kept)
                moved.append(kept)
                pairs.append(({**frame, 'path': str(kept)}, items[index]))
        except OSError:
            for path in moved:
                path.unlink(missing_ok=True)
            gaps.append(SCAN_GAP)
            return frames
        pairs.sort(key=lambda pair: pair[0]['seconds'])
        report['frames'] = [item for _, item in pairs]
        return [frame for frame, _ in pairs]
    finally:
        shutil.rmtree(folder)


def scan_video(common: list[str], media: Path, folder: Path, duration: float, deadline: float,
               helper: Path) -> tuple[list[dict], list[dict]]:
    """One pass over the video at scan_times' spacing: each image, its real time and the text on it."""
    ends = time.monotonic() + SCAN_SECONDS

    def options(cmd):
        remaining = ends - time.monotonic()
        if remaining <= 0:
            raise subprocess.TimeoutExpired(cmd, SCAN_SECONDS)
        # The folder is inside the source's directory, so its images count toward the disk limit.
        return {'timeout': remaining, 'directory': folder.parent, 'deadline': deadline, 'check': True}

    times = scan_times(duration)
    step = times[1] if len(times) > 1 else duration
    # The first decoded frame of each step, so sparse or uneven frame rates cannot make the samples drift.
    bucket = f'floor({{}}/{step:.6f}+0.001)'
    select = f"select='isnan(prev_selected_t)+gt({bucket.format('t')},{bucket.format('prev_selected_t')})'"
    cmd = common + ['-i', str(media), '-map', '0:v:0', '-an', '-vf', f'{select},scale=720:-2,showinfo',
                    '-frames:v', str(len(times)), '-fps_mode', 'passthrough', '-q:v', '2',
                    str(folder / 'visual-scan-%03d.jpg')]
    stamps = [float(value) for value in SHOWINFO_PTS.findall(bounded_run(cmd, **options(cmd)).stderr)]
    images = sorted(folder.glob('visual-scan-*.jpg'))
    if (not images or len(images) > len(stamps)
            or not all(math.isfinite(second) and second >= 0 for second in stamps)):
        raise ValueError('no scan images or unverified scan times')
    frames = [{'seconds': second, 'path': str(image)} for second, image in zip(stamps, images)]
    items = []
    for start in range(0, len(frames), OCR_BATCH):
        batch = frames[start:start + OCR_BATCH]
        items += ocr_images(batch, helper, **options([str(helper)]))['frames']
    return frames, items


def ocr_images(frames: list[dict], helper: Path, **options) -> dict:
    """Run the local helper over some images and check what it returns."""
    try:
        worker = bounded_run([str(helper), *[frame['path'] for frame in frames]], **options)
    except OSError as exc:
        raise VisionSetupError('Local OCR helper unavailable; see docs/setup.md.') from exc
    if worker.returncode:
        raise VisionSetupError('Local OCR helper unavailable; see docs/setup.md.')
    return checked_ocr_report(worker.stdout, frames)


def read_frames(frames: list[dict], directory: Path, deadline: float, caption: str, transcript: dict,
                helper: Path, gaps: list[str]) -> Path:
    """OCR the prepared images and write the report that binds each one to its position."""
    report = ocr_images(frames, helper, timeout=180, directory=directory, deadline=deadline)
    return write_ocr_report(report, frames, directory, deadline, caption, transcript, gaps)


def write_ocr_report(report: dict, frames: list[dict], directory: Path, deadline: float, caption: str,
                     transcript: dict, gaps: list[str]) -> Path:
    """Bind each image's text to its position and hash, then save the report."""
    for item, frame in zip(report['frames'], frames):
        with Path(frame['path']).open('rb') as stream:
            item['image_sha256'] = hashlib.file_digest(stream, 'sha256').hexdigest()
        item.update(frame_position(frame))
        if not item['lines'] and not item.get('error'):
            item['gap'] = 'No English text recognized.'
    report['gaps'] = gaps
    report['candidates'] = visual_candidates(caption, transcript, report['frames'])
    payload = json.dumps(report, ensure_ascii=False, allow_nan=False) + '\n'
    path = directory / 'ocr.json'
    check_source_budget(directory, deadline=deadline, pending_json_bytes=len(payload.encode('utf-8')))
    atomic_write(path, payload)
    check_source_budget(directory, deadline=deadline)
    if all(item.get('error') for item in report['frames']):
        raise UnreadableImages('Vision could not read any extracted frame; see docs/setup.md.')
    return path


def verify_visual_evidence(assets: dict, sid: str, work: Path, deadline: float | None = None) -> None:
    """Check the immutable OCR report and its source images before offering pending evidence."""
    if 'ocr' not in assets and 'ocr_sha256' not in assets:
        return  # Existing v1 preparations have no OCR evidence.
    try:
        if not re.fullmatch(r'instagram-[A-Za-z0-9_-]+|tiktok-[0-9]+', sid):
            raise ValueError('invalid source identity')
        ocr = Path(assets['ocr'])
        frames = assets['frames']
        if (ocr.name != 'ocr.json' or ocr.resolve() != ocr or not ocr.is_file()
                or ocr.parent.parent != work.resolve() / 'assets' / sid
                or not isinstance(frames, list) or not 1 <= len(frames) <= FRAME_LIMIT):
            raise ValueError('invalid OCR receipt')
        check_source_budget(ocr.parent, deadline=deadline)
        raw = ocr.read_bytes()
        if hashlib.sha256(raw).hexdigest() != assets.get('ocr_sha256'):
            raise ValueError('OCR report changed')
        report = checked_ocr_report(raw.decode('utf-8'), frames)
        positions = [frame_position(frame) for frame in frames]
        if any('slide' in position for position in positions):
            # Order is part of a carousel's meaning, so a shuffled or mixed receipt is not evidence.
            slides = [position.get('slide') for position in positions]
            if None in slides or any(a >= b for a, b in zip(slides, slides[1:])):
                raise ValueError('unverified slide order')
        for frame, position, item in zip(frames, positions, report['frames']):
            image = Path(frame['path'])
            if (image.resolve() != image or image.parent != ocr.parent or not image.is_file()
                    or frame_position(item) != position):
                raise ValueError('unverified OCR frame')
            with image.open('rb') as stream:
                if hashlib.file_digest(stream, 'sha256').hexdigest() != item.get('image_sha256'):
                    raise ValueError('OCR image changed')
        check_source_budget(ocr.parent, deadline=deadline)
    except BudgetExceeded as exc:
        raise BudgetExceeded(exc.kind, f'Visual evidence for {sid} exceeded {exc.kind}. '
                             f'Restore its prepared assets or run --reopen {sid}.') from exc
    except (OSError, ValueError, TypeError, KeyError, RuntimeError) as exc:
        raise InputError(f'Visual evidence for {sid} is missing or changed. '
                         f'Restore its prepared assets or run --reopen {sid}.') from exc


def verify_page_evidence(assets: dict, sid: str, work: Path) -> None:
    """Check that a stored page is still the one that was prepared, before it is offered or published."""
    if 'page' not in assets and 'page_sha256' not in assets:
        return
    try:
        page = Path(assets['page'])
        if (not SOURCE_ID.fullmatch(sid) or page.name != 'page.json' or page.resolve() != page or not page.is_file()
                or page.parent.parent != work.resolve() / 'assets' / sid):
            raise ValueError('invalid page receipt')
        check_source_budget(page.parent)
        raw = page.read_bytes()
        if hashlib.sha256(raw).hexdigest() != assets.get('page_sha256'):
            raise ValueError('page changed')
        if not isinstance(json.loads(raw)['text'], str):
            raise ValueError('page has no text')
    except (OSError, ValueError, TypeError, KeyError, RuntimeError) as exc:
        raise InputError(f'Page evidence for {sid} is missing or changed. '
                         f'Restore its prepared assets or run --reopen {sid}.') from exc


def verify_evidence(assets: dict, sid: str, work: Path, deadline: float | None = None) -> None:
    verify_visual_evidence(assets, sid, work, deadline)
    verify_page_evidence(assets, sid, work)


class PublicInstagramAdapter:
    """Public-only, bounded preparation. Receipts allow interrupted triage to resume."""
    def __init__(self, work: Path, model: Path, run_id: str):
        self.work, self.model, self.run_id = work.resolve(), model.resolve(), run_id
        self.metadata = {}
        self.last_request = 0.0
        self.platform = 'instagram'
        self.deadline = None

    def command(self) -> list[str]:
        return [sys.executable, '-m', 'yt_dlp', '--ignore-config', '--no-cache-dir',
                '--no-playlist', '--socket-timeout', '20', '--retries', '0',
                '--extractor-retries', '0', '--fragment-retries', '0', '--no-progress']

    def download_command(self, metadata: Path, directory: Path) -> list[str]:
        return self.command() + ['--keep-video', '--no-overwrites', '--max-filesize', '100M',
                                 '--load-info-json', str(metadata), '-o', str(directory / 'media.%(ext)s')]

    def _metadata(self, url: str) -> dict:
        if self.deadline is None:
            self.deadline = time.monotonic() + 900
        time.sleep(max(0, 3 - (time.monotonic() - self.last_request)))
        self.last_request = time.monotonic()
        try:
            result = bounded_run(self.command() + ['--skip-download', '--dump-single-json', url],
                                 text=True, timeout=90, deadline=self.deadline)
        except BudgetExceeded as exc:
            return {'failure': {'kind': exc.kind}}
        except subprocess.TimeoutExpired:
            return {'failure': {'kind': 'timeout'}}
        if result.returncode:
            return {'failure': with_detail(classify_retrieval_error(result.stderr), result.stderr)}
        try:
            info = json.loads(result.stdout)
            if not isinstance(info, dict):
                raise ValueError('metadata is not an object')
            return info
        except ValueError:
            return {'failure': {'kind': 'ambiguous'}}

    def resolve(self, capture: dict) -> dict:
        url = capture['original_url']
        parts = urlsplit(url)
        if parts.hostname not in {'instagram.com', 'www.instagram.com', 'm.instagram.com'}:
            return {'kind': 'unsupported-platform'}
        sid = capture.get('source_id', source_id(url))
        if sid.startswith('instagram-'):
            return {'source_id': sid}
        if not re.fullmatch(r'/share/(?:reel/)?[A-Za-z0-9_-]+/?', parts.path):
            return {'kind': 'unsupported-url'}
        info = self._metadata(clean_url(url))
        if 'failure' in info:
            return info['failure']
        code = info.get('id', '')
        if not isinstance(code, str) or not re.fullmatch(r'[A-Za-z0-9_-]+', code):
            return {'kind': 'ambiguous'}
        sid = 'instagram-' + code
        self.metadata[sid] = info
        return {'source_id': sid}

    def _receipt(self, path: Path, sid: str) -> dict:
        try:
            data = json.loads(path.read_text())
            if data['source_id'] != sid or data['kind'] not in {'ready', 'partial'}:
                raise ValueError('receipt mismatch')
            assets = data['assets']
            paths = [assets[k] for k in ('media', 'metadata', 'transcript', 'ocr') if assets.get(k)]
            paths += [f['path'] for f in assets.get('frames', [])]
            if not paths:
                raise ValueError('no evidence')
            for name in paths:
                p = Path(name).resolve()
                if not p.is_relative_to(self.work) or not p.is_file() or not p.stat().st_size:
                    raise ValueError('evidence unavailable')
            verify_evidence(assets, sid, self.work, self.deadline)
            return data
        except BudgetExceeded as exc:
            return {'kind': exc.kind}
        except (OSError, ValueError, KeyError, TypeError):
            return {'kind': 'local-assets-unavailable'}

    @staticmethod
    def _finished_download(resume: Path, capture: dict) -> Path | None:
        """Return the directory of an interrupted preparation whose download completed."""
        if not resume.exists():
            return None
        checkpoint = json.loads(resume.read_text())
        if checkpoint.get('completed') or checkpoint.get('refresh', False) != capture.get('refresh_requested', False):
            return None
        directory = Path(checkpoint['directory']).resolve()
        if directory.parent != resume.parent.resolve():
            raise ValueError('Checkpoint outside source directory')
        if any(child.is_symlink() for child in directory.iterdir()):
            raise ValueError('Unsafe file in checkpoint directory')
        # Signed media URLs may expire. Keep old partial files, but renew metadata once on this later requested run.
        return directory if (directory / 'download-complete.json').is_file() else None

    def can_resume(self, capture: dict) -> bool:
        resume = self.work / 'assets' / capture['source_id'] / 'resume.json'
        try:
            return not resume.is_symlink() and self._finished_download(resume, capture) is not None
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return False

    def prepare(self, capture: dict) -> dict:
        self.downloaded = False
        result = self._prepare(capture)
        return Downloaded(result) if self.downloaded else result

    def _prepare(self, capture: dict) -> dict:
        if self.deadline is None:
            self.deadline = time.monotonic() + 900
        sid = capture['source_id']
        if not re.fullmatch(r'instagram-[A-Za-z0-9_-]+|tiktok-[0-9]+', sid) or not sid.startswith(self.platform + '-'):
            return {'kind': 'identity-conflict'}
        receipt = self.work / 'assets' / sid / 'prepared.json'
        resume = receipt.parent / 'resume.json'
        if receipt.resolve() != receipt or resume.is_symlink():
            return {'kind': 'local-assets-unavailable'}
        if receipt.exists() and not capture.get('refresh_requested'):
            return self._receipt(receipt, sid)
        info = self.metadata.pop(sid, None)
        try:
            directory = self._finished_download(resume, capture)
            if directory:
                info = json.loads((directory / 'metadata.json').read_text())
        except (OSError, ValueError, KeyError, TypeError):
            return {'kind': 'local-assets-unavailable'}
        if info is None:
            info = self._metadata(capture['retrieval_url'])
        if 'failure' in info:
            return info['failure']
        if self.platform == 'tiktok' and (info.get('extractor_key') != 'TikTok'
                or info.get('_type', 'video') != 'video' or info.get('entries') is not None):
            return {'kind': 'identity-conflict'}
        if result := classify_metadata(info):
            return result
        if str(info.get('id')) != sid.removeprefix(self.platform + '-'):
            return {'kind': 'identity-conflict'}
        if info.get('duration') and info['duration'] > 600:
            return {'kind': 'duration-limit'}
        helper = self.work / 'bin' / 'vision-ocr'
        if helper.resolve() != helper or not helper.is_file() or not os.access(helper, os.X_OK):
            return {'kind': 'local-ocr-setup-error'}
        if directory is None:
            directory = receipt.parent / self.run_id
            directory.mkdir(parents=True, exist_ok=False)
            atomic_write(directory / 'metadata.json', json.dumps(info))
            atomic_write(resume, json.dumps({'directory': str(directory), 'refresh': capture.get('refresh_requested', False)}))
        metadata = directory / 'metadata.json'
        try:
            check_source_budget(directory, media_limit=100 * 1024**2, deadline=self.deadline)
            # Receipt is written only after the downloader has returned success;
            # merely finding a partial media file is not proof of completion.
            downloaded = directory / 'download-complete.json'
            fetching = not downloaded.exists()
            if fetching:
                download = bounded_run(self.download_command(metadata, directory),
                                       text=True, timeout=180, deadline=self.deadline,
                                       directory=directory, media_limit=100 * 1024**2)
                if download.returncode:
                    return with_detail(classify_retrieval_error(download.stderr), download.stderr)
                check_source_budget(directory, media_limit=100 * 1024**2, deadline=self.deadline)
                atomic_write(downloaded, json.dumps({'source_id': sid}))
            media = next((directory / f'media.{ext}' for ext in ('mp4', 'webm', 'mkv')
                          if (directory / f'media.{ext}').is_file()), None)
            self.downloaded = fetching and media is not None
            if self.platform == 'tiktok':
                candidates = list(directory.glob('media.*'))
                expected = {media.name} if media else set()
                for fmt in info.get('requested_formats', []):
                    format_id, extension = fmt.get('format_id'), fmt.get('ext')
                    if (not isinstance(format_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]+', format_id)
                            or extension not in {'mp4', 'webm', 'mkv', 'mp3', 'm4a', 'aac', 'opus', 'ogg'}):
                        return {'kind': 'unexpected-media-output'}
                    expected.add(f'media.f{format_id}.{extension}')
                if (media is None or any(p.name not in expected or p.is_symlink() or not p.is_file()
                        or p.resolve().parent != directory.resolve() or not p.stat().st_size for p in candidates)):
                    return {'kind': 'unexpected-media-output'}
            if media is None:
                return {'kind': 'media-unavailable-or-size-limit'}
            if media.is_symlink():
                return {'kind': 'unexpected-media-output'}
            probe = bounded_run(['ffprobe', '-v', 'error', *LOCAL_VIDEO_INPUT, '-show_entries',
                                    'format=duration:stream=codec_type', '-of', 'json', str(media)],
                                   check=True, text=True, timeout=30,
                                   directory=directory, deadline=self.deadline)
            details = json.loads(probe.stdout)
            duration = float(details['format']['duration'])
            if not math.isfinite(duration) or duration <= 0 or duration > 600:
                return {'kind': 'duration-limit'}
            audio = any(s.get('codec_type') == 'audio' for s in details.get('streams', []))
            transcript = directory / 'transcript.json'
            transcript_complete = False
            if transcript.exists():
                try:
                    saved = json.loads(transcript.read_text())
                    transcript_complete = isinstance(saved.get('text'), str) and isinstance(saved.get('segments'), list)
                except (ValueError, AttributeError):
                    pass
                if not transcript_complete:
                    from uuid import uuid4
                    transcript.rename(transcript.with_name('transcript-incomplete-' + uuid4().hex + '.json'))
            if audio and not transcript_complete:
                worker = bounded_run([sys.executable, str(Path(__file__).resolve()),
                                         '--transcribe', str(media), '--model', str(self.model),
                                         '--output', str(transcript)], text=True,
                                        env={**os.environ, 'HF_HUB_OFFLINE': '1'}, timeout=300,
                                        directory=directory, deadline=self.deadline)
                if worker.returncode:
                    return with_detail({'kind': 'local-transcription-error'}, worker.stderr)
            elif not audio and not transcript_complete:
                atomic_write(transcript, json.dumps({'text': '', 'segments': [], 'gap': 'No audio track.'}))
            check_source_budget(directory, deadline=self.deadline)
            raw = json.loads(transcript.read_text())
            frames, ocr = prepare_visual_text(media, directory, duration, self.deadline,
                                              info.get('description') or '', raw, helper)
            result = {'source_id': sid, 'kind': 'ready' if raw.get('text', '').strip() else 'partial',
                      'platform': self.platform, 'media_kind': 'video',
                      'media_kind_evidence': {'origin': 'metadata', 'observed_at': datetime.now(timezone.utc).isoformat()},
                      'assets': {'media': str(media), 'metadata': str(metadata),
                                 'transcript': str(transcript), 'frames': frames, 'ocr': str(ocr),
                                 'ocr_sha256': hashlib.sha256(ocr.read_bytes()).hexdigest(),
                                 'title': info.get('title'), 'caption': info.get('description'),
                                 'duration': duration, 'model': str(self.model),
                                 'gaps': ['Sampling can miss brief text. Check OCR and transcripts against the source before quoting.']}}
            check_source_budget(directory, deadline=self.deadline)
            atomic_write(receipt, json.dumps(result, indent=2))
            atomic_write(resume, json.dumps({'directory': str(directory), 'completed': True}))
            return result
        except VisionSetupError:
            return {'kind': 'local-ocr-setup-error'}
        except BudgetExceeded as exc:
            return {'kind': exc.kind}
        except subprocess.TimeoutExpired:
            return {'kind': 'timeout'}
        except (subprocess.CalledProcessError, OSError, ValueError, KeyError, TypeError):
            return {'kind': 'local-preparation-error'}


class PublicTikTokAdapter(PublicInstagramAdapter):
    """Reuse local video preparation, with strict TikTok metadata dispatch."""
    def __init__(self, work: Path, model: Path, run_id: str):
        super().__init__(work, model, run_id)
        self.platform = 'tiktok'

    def command(self) -> list[str]:
        return super().command() + ['--use-extractors', 'TikTok']


def fetched_frames(data: dict, directory: Path) -> tuple[list[dict], list[int], int]:
    """Turn the worker's slide list into image frames and video numbers, trusting none of it."""
    expected, rows = data['expected'], data['slides']
    if type(expected) is not int or not 1 <= expected <= SLIDE_LIMIT or not isinstance(data['caption'], str):
        raise ValueError('invalid post')
    if (any(type(row['slide']) is not int for row in rows)
            or sorted(row['slide'] for row in rows) != list(range(1, expected + 1))):
        raise ValueError('slides are missing or repeated')
    frames, videos = [], []
    for row in sorted(rows, key=lambda row: row['slide']):
        number = row['slide']
        if row['kind'] == 'video':
            videos.append(number)
            continue
        # The exact name keeps the path directly inside this run's directory.
        if row['kind'] != 'image' or not re.fullmatch(rf'slide-{number:02d}\.(?:jpg|png|webp|heic)', row['file']):
            raise ValueError('unexpected slide')
        path = directory / row['file']
        if path.is_symlink() or not path.is_file() or not path.stat().st_size:
            raise ValueError('slide file unavailable')
        frames.append({'slide': number, 'path': str(path)})
    if not frames:
        raise ValueError('no slide images')
    return frames, videos, expected


def natural_order(path: Path) -> tuple[list, str]:
    """Order names as a person counts them; the exact name settles ties."""
    parts = re.split(r'(\d+)', path.name)
    return [int(part) if index % 2 else part.casefold() for index, part in enumerate(parts)], path.name


def read_slides_folder(folder: Path) -> dict:
    """List the screenshots in a user's folder, opening only files that are fully on this Mac."""
    images, ignored, unsynced = [], 0, False
    for path in folder.iterdir():
        # iCloud stands a hidden placeholder in for a file it has not downloaded.
        if path.name.endswith('.icloud'):
            unsynced = True
            continue
        if path.name.startswith('.'):
            continue
        try:
            info = path.lstat()
            if stat.S_ISDIR(info.st_mode):
                continue
            if not stat.S_ISREG(info.st_mode):
                ignored += 1
            elif not info.st_size or getattr(info, 'st_flags', 0) & SF_DATALESS:
                unsynced = True
            else:
                with path.open('rb') as stream:
                    if image_extension(stream.read(12)):
                        images.append(path)
                    else:
                        ignored += 1
        except OSError:
            unsynced = True
    return {'images': sorted(images, key=natural_order), 'ignored': ignored, 'unsynced': unsynced}


def slides_folder(root: Path, sid: str) -> Path | None:
    """Find a post's folder by its ID alone, so a changed date in the name still matches."""
    suffix = ' ' + sid.removeprefix('instagram-')
    try:
        if root.is_symlink():
            return None
        matches = sorted(path for path in root.iterdir()
                         if path.name.endswith(suffix) and not path.is_symlink() and path.is_dir())
    except (FileNotFoundError, NotADirectoryError):
        return None
    if len(matches) > 1:
        # Images still on their way from iCloud are as much the owner's choice as downloaded ones.
        for path in matches:
            try:
                listing = read_slides_folder(path)
            except OSError:
                return path  # It may hold the owner's images, so the caller has to see that it cannot be read.
            if listing['images'] or listing['unsynced']:
                return path
    return matches[0] if matches else None


def slides_unreadable(root: Path) -> bool:
    """Tell a slides folder that cannot be read from one that does not exist."""
    try:
        for path in root.iterdir():
            path.lstat()  # A folder can allow listing its names but not reaching anything in it.
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return True
    return False


def read_screenshot(path: Path, listed: os.stat_result) -> tuple[bytes, str] | None:
    """Return a listed image's bytes and type, or None if it has changed since it was listed."""
    try:
        info = path.lstat()
        if getattr(info, 'st_flags', 0) & SF_DATALESS:
            return None
        # Neither a link swapped in since the listing nor a pipe may be followed or waited on.
        with open(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as stream:
            data = stream.read(SLIDE_BYTES + 1)
            after = os.fstat(stream.fileno())
    except OSError:
        return None
    extension = image_extension(data)
    if (extension is None or len(data) != listed.st_size
            or (after.st_size, after.st_mtime_ns) != (listed.st_size, listed.st_mtime_ns)):
        return None
    return data, extension


def screenshots_changed(entry: dict, slides_root: Path) -> bool:
    """Tell whether an unpublished save's screenshots differ from the ones its evidence was made from."""
    assets = entry.get('assets') or {}
    if (entry.get('outcome') not in TERMINAL or entry.get('processed')
            or assets.get('slide_source') != 'screenshots'):
        return False
    try:
        folder = slides_folder(slides_root, entry['source_id'])
        if folder is None:
            return False
        listing = read_slides_folder(folder)
        if listing['unsynced']:
            return True
        images, hashes = listing['images'], assets.get('screenshot_sha256') or []
        # The evidence holds its own copies, so clearing the folder afterwards takes nothing away.
        if not images:
            return False
        if len(images) != len(hashes):
            return True
        for path, expected in zip(images, hashes):
            screenshot = read_screenshot(path, path.lstat())
            if screenshot is None or hashlib.sha256(screenshot[0]).hexdigest() != expected:
                return True
        return False
    except OSError:
        return True  # Evidence that cannot be compared must not be published.


def changed_screenshots_message(sid: str, queued: bool) -> str:
    return f'Screenshots for {sid} changed after preparation. ' + (
        'Run process.py again before publishing.' if queued else
        'The save is no longer in inbox.md, so save the post again, then run process.py before publishing.')


def days_waiting(entry: dict, now: datetime) -> int:
    return max(0, (now - timestamp(entry['saved_at'])).days)


def waiting_saves(cache: dict, now: datetime) -> list[dict]:
    """List every unfinished save that has been tried, longest wait first, with what to do about it."""
    tried = [entry for entry in entries_by_source(cache).values()
             if entry.get('outcome') not in TERMINAL and entry.get('attempted')]
    rows = []
    for entry in sorted(tried, key=lambda e: timestamp(e['saved_at'])):
        reason = entry.get('temporary_reason') or 'never-attempted'
        rows.append({'source_id': entry['source_id'], 'saved_at': entry['saved_at'],
                     'days_waiting': days_waiting(entry, now), 'reason': reason, 'advice': rule_for(reason).advice,
                     **({'detail': entry['error_detail']} if entry.get('error_detail') else {})})
    return rows


def waiting_slides(cache: dict, slides_root: Path, now: datetime) -> list[dict]:
    """List the unfinished saves that screenshots can help, oldest first. The folder is None if there is none."""
    rows = []
    for sid, entry in entries_by_source(cache).items():
        if entry.get('outcome') in TERMINAL:
            continue
        try:
            folder = slides_folder(slides_root, sid)
        except OSError:
            folder = None  # An unreadable folder must not cost the run its finished evidence.
        if folder is None and not entry.get('screenshots_wanted'):
            continue
        rows.append({'source_id': sid, 'saved_at': entry['saved_at'],
                     'days_waiting': days_waiting(entry, now),
                     'reason': entry.get('temporary_reason') or 'never-attempted',
                     'folder': str(folder.absolute()) if folder else None})
    return sorted(rows, key=lambda row: timestamp(row['saved_at']))


class InstagramSlideAdapter:
    """Image posts: slides come from a login-free worker or the user's screenshots, then local OCR reads them."""
    def __init__(self, work: Path, run_id: str, slides_root: Path | None):
        self.work, self.run_id, self.slides_root = work.resolve(), run_id, slides_root
        self.last_request = 0.0
        self.deadline = None
        self.refused: set[str] = set()

    def _helper(self) -> Path | None:
        helper = self.work / 'bin' / 'vision-ocr'
        usable = helper.resolve() == helper and helper.is_file() and os.access(helper, os.X_OK)
        return helper if usable else None

    def _unusable(self, sid: str) -> str | None:
        """Start this save's clock and refuse a source that nothing may be written for."""
        if self.deadline is None:
            self.deadline = time.monotonic() + 900
        if not re.fullmatch(r'instagram-[A-Za-z0-9_-]+', sid):
            return 'identity-conflict'
        receipt = self.work / 'assets' / sid / 'prepared.json'
        return 'local-assets-unavailable' if receipt.resolve() != receipt else None

    def _run_directory(self, sid: str) -> Path:
        # The video path may already have made <run_id>, and a retry must not see a failed attempt's files.
        return self.work / 'assets' / sid / f'{self.run_id}-slides'

    @staticmethod
    def _local_failure(exc: Exception, over_limit: str) -> dict:
        if isinstance(exc, BudgetExceeded):
            return {'kind': 'timeout' if exc.kind == 'source-time-limit' else over_limit}
        return {'kind': 'timeout' if isinstance(exc, subprocess.TimeoutExpired) else 'local-preparation-error'}

    def fetch(self, capture: dict) -> dict:
        sid = capture['source_id']
        if kind := self._unusable(sid):
            return {'kind': kind}
        # Two refused posts in one run mean Instagram is refusing us, so stop asking. This post was not refused.
        if len(self.refused) >= 2:
            return {'kind': 'carousel-fetch-skipped'}
        if self._helper() is None:
            return {'kind': 'local-ocr-setup-error'}
        code = sid.removeprefix('instagram-')
        directory = self._run_directory(sid)
        try:
            directory.mkdir(parents=True, exist_ok=False)
            time.sleep(max(0, 3 - (time.monotonic() - self.last_request)))
            try:
                worker = bounded_run([sys.executable, str(Path(__file__).resolve()), f'--fetch-slides={code}',
                                      '--output', str(directory)], text=True, timeout=300,
                                     directory=directory, deadline=self.deadline)
            finally:
                self.last_request = time.monotonic()
        except (BudgetExceeded, subprocess.TimeoutExpired, OSError) as exc:
            return self._local_failure(exc, 'carousel-not-readable')
        try:
            data = None if worker.returncode else json.loads(worker.stdout)
            outcome = data['outcome']
        except (ValueError, KeyError, TypeError, RecursionError):
            outcome = None
        if outcome == 'video':
            return {'kind': 'video'}
        if isinstance(outcome, str) and outcome in SLIDE_FAILURES:
            if outcome == 'carousel-fetch-unavailable':
                self.refused.add(sid)
            detail = data.get('detail')
            return with_detail({'kind': outcome}, detail if isinstance(detail, str) else None)
        # A crash or an unknown answer is our fault, not a refusal by Instagram.
        if outcome != 'fetched':
            return with_detail({'kind': 'local-fetch-setup-error'}, worker.stderr)
        if data.get('shortcode') != code:
            return {'kind': 'identity-conflict'}
        try:
            frames, videos, expected = fetched_frames(data, directory)
        except (OSError, ValueError, KeyError, TypeError):
            return {'kind': 'local-preparation-error'}
        result = self.finish(sid, directory, frames, caption=data['caption'], expected=expected, source='fetched',
                             media_kind='mixed' if videos else 'image' if expected == 1 else 'carousel',
                             gaps=[f'Slide {n} is a video and was not read.' for n in videos], extra={})
        return Downloaded(result) if frames else result

    def offer_folder(self, capture: dict) -> Path | None:
        """Make the folder a user can drop screenshots into, without touching one that exists."""
        root, sid = self.slides_root, capture['source_id']
        if root is None or not re.fullmatch(r'instagram-[A-Za-z0-9_-]+', sid):
            return None
        try:
            if folder := slides_folder(root, sid):
                return folder
            # A saved date may be written without dashes. Parsing gives every folder the same YYYY-MM-DD form,
            # which cannot hold a path separator.
            date = timestamp(capture['saved_at']).date().isoformat()
            # A missing vault is a moved or unsynced one, and a new one in its place would go unseen.
            if root.is_symlink() or not root.parent.is_dir():
                return None
            root.mkdir(exist_ok=True)
            folder = root / f"{date} {sid.removeprefix('instagram-')}"
            folder.mkdir(exist_ok=True)
            return None if folder.is_symlink() else folder
        except OSError:
            return None

    def from_folder(self, capture: dict) -> dict | None:
        """Prepare the user's screenshots, or return None when there are none to use."""
        if self.slides_root is None:
            return None
        sid = capture['source_id']
        if kind := self._unusable(sid):
            return {'kind': kind}
        try:
            folder = slides_folder(self.slides_root, sid)
        except OSError:
            return None  # Most saves have no screenshots, so an unreadable slides root must not hold them up.
        if folder is None:
            return None
        try:
            listing = read_slides_folder(folder)
        except OSError:
            # This post does have a folder, and its save must not close while the owner's images may be in it.
            return {'kind': 'slides-not-synced'}
        try:
            if listing['unsynced']:
                return {'kind': 'slides-not-synced'}
            images = listing['images']
            if not images:
                return None
            if len(images) > SLIDE_LIMIT:
                return {'kind': 'screenshots-over-limit'}
            try:
                listed = [path.lstat() for path in images]
            except FileNotFoundError:
                return {'kind': 'slides-not-synced'}
            sizes = [info.st_size for info in listed]
            if max(sizes) > SLIDE_BYTES or sum(sizes) > SOURCE_BYTES:
                return {'kind': 'screenshots-over-limit'}
            if self._helper() is None:
                return {'kind': 'local-ocr-setup-error'}
            directory = self._run_directory(sid)
            directory.mkdir(parents=True, exist_ok=False)
            frames, hashes = [], []
            for number, (path, info) in enumerate(zip(images, listed), 1):
                check_source_budget(directory, deadline=self.deadline)
                if (screenshot := read_screenshot(path, info)) is None:
                    return {'kind': 'slides-not-synced'}
                data, extension = screenshot
                copied = directory / f'slide-{number:02d}.{extension}'
                copied.write_bytes(data)
                frames.append({'slide': number, 'path': str(copied)})
                hashes.append(hashlib.sha256(data).hexdigest())
        except (BudgetExceeded, OSError) as exc:
            return self._local_failure(exc, 'screenshots-over-limit')
        count, ignored = len(frames), listing['ignored']
        gaps = [f"{count} screenshot{'s' if count != 1 else ''} supplied, total unknown."]
        if ignored:
            gaps.append('1 file in the folder was not a supported image.' if ignored == 1 else
                        f'{ignored} files in the folder were not supported images.')
        result = self.finish(sid, directory, frames, caption='', expected=None, source='screenshots',
                             media_kind='carousel', gaps=gaps, extra={'screenshot_sha256': hashes})
        renamed = {'source-time-limit': 'timeout', 'source-disk-limit': 'screenshots-over-limit'}
        return {'kind': renamed[result['kind']]} if result['kind'] in renamed else result

    def finish(self, sid: str, directory: Path, frames: list[dict], *, caption: str, expected: int | None,
               source: str, media_kind: str, gaps: list[str], extra: dict) -> dict:
        """OCR the slide images and write the receipt that lets an interrupted triage resume."""
        if self.deadline is None:
            self.deadline = time.monotonic() + 900
        helper = self._helper()
        if helper is None:
            return {'kind': 'local-ocr-setup-error'}
        receipt = self.work / 'assets' / sid / 'prepared.json'
        try:
            ocr = read_frames(frames, directory, self.deadline, caption, {}, helper, list(gaps))
            raw = ocr.read_bytes()
            unread = [frame['slide'] for frame, item in zip(frames, json.loads(raw)['frames']) if 'error' in item]
            slides_read = len(frames) - len(unread)
            result = {'source_id': sid,
                      # Screenshots have no expected total, so nothing shows that none are missing.
                      'kind': 'ready' if source == 'fetched' and slides_read == expected else 'partial',
                      'platform': 'instagram', 'media_kind': media_kind,
                      # The owner supplied screenshots, which makes them the authority on what the post is.
                      'media_kind_evidence': {'origin': 'user-confirmed' if source == 'screenshots' else 'metadata',
                                              'observed_at': datetime.now(timezone.utc).isoformat()},
                      'assets': {'frames': frames, 'ocr': str(ocr), 'ocr_sha256': hashlib.sha256(raw).hexdigest(),
                                 'caption': caption, 'slides_expected': expected, 'slides_read': slides_read,
                                 'slide_source': source,
                                 'gaps': ['No transcript: this is an image post.', *gaps,
                                          *(f'Slide {n} could not be read.' for n in unread)],
                                 **extra}}
            check_source_budget(directory, deadline=self.deadline)
            atomic_write(receipt, json.dumps(result, indent=2))
            return result
        except UnreadableImages:
            return {'kind': 'slide-images-unreadable'}
        except VisionSetupError:
            return {'kind': 'local-ocr-setup-error'}
        except BudgetExceeded as exc:
            return {'kind': exc.kind}
        except subprocess.TimeoutExpired:
            return {'kind': 'timeout'}
        except (OSError, ValueError, KeyError, TypeError):
            return {'kind': 'local-preparation-error'}


class PageAdapter:
    """Prepare a GitHub repository or a web page. The site is read as anyone would see it, without an account."""
    API = 'api.github.com'

    def __init__(self, work: Path, run_id: str, *, wait: Callable[[], None], request: Callable = https_get,
                 resolver: Callable = public_addresses):
        self.work, self.run_id = work.resolve(), run_id
        self.wait, self.request, self.resolver = wait, request, resolver
        self.downloaded = False

    def prepare(self, capture: dict) -> dict:
        self.downloaded = False
        parsed = parse_source_url(capture['retrieval_url'])
        if parsed['platform'] == 'github':
            result = self._repository(capture['source_id'], urlsplit(parsed['retrieval_url']).path.strip('/'))
        elif parsed['platform'] == 'web':
            result = self._web_page(capture['source_id'], parsed['retrieval_url'])
        else:
            result = {'kind': 'unsupported-platform'}
        return Downloaded(result) if self.downloaded else result

    def _get(self, url: str, accept: str, *, host: str | None = None) -> dict:
        """Follow redirects, checking each address before connecting to it. With host, never leave that host."""
        for _ in range(PAGE_REDIRECTS + 1):
            platform = parse_source_url(url)['platform']
            if platform not in {'github', 'web'}:
                # A post on a site with its own rules must be saved as that post, not read as a page.
                return {'kind': 'unsupported-url' if platform else 'unsafe-redirect'}
            name = urlsplit(url).hostname
            if host and name != host:
                return {'kind': 'unsafe-redirect'}
            addresses = self.resolver(name)
            if not all_public(addresses):
                return {'kind': 'unsafe-redirect'}
            self.wait()
            response = self.request(url, addresses[0], limit=PAGE_BYTES, accept=accept)
            location = response.get('location')
            if response['status'] not in {301, 302, 303, 307, 308} or not isinstance(location, str):
                self.downloaded |= response['status'] == 200
                return {**response, 'address': url}
            try:
                # Header bytes arrive as latin-1, whatever they were written in.
                url = urldefrag(urljoin(url, quote(location.strip().encode('latin-1', 'replace'), safe=URL_SAFE))).url
            except ValueError:
                return {'kind': 'unsafe-redirect'}
        return {'kind': 'unsafe-redirect'}

    @staticmethod
    def _body(response: dict) -> bytes | None:
        """The whole body, or None if it is over the limit or was compressed although we asked for it not to be."""
        encoding = (response.get('content_encoding') or 'identity').strip().lower()
        return response['body'] if encoding == 'identity' and len(response['body']) <= PAGE_BYTES else None

    def _web_page(self, sid: str, url: str) -> dict:
        try:
            response = self._get(url, 'text/html,text/plain;q=0.9')
        except (OSError, http.client.HTTPException):
            return {'kind': 'page-unreachable'}  # One dead site says nothing about the connection, so the run goes on.
        if 'kind' in response:
            return response
        if response['status'] != 200:
            return {'kind': 'page-not-readable' if response['status'] in {401, 403} else 'page-unavailable'}
        content_type = response.get('content_type') or ''
        media_type = content_type.partition(';')[0].strip().lower()
        body = self._body(response)
        if body is None or media_type not in {'text/html', 'text/plain'}:
            return {'kind': 'page-not-readable'}
        try:
            text = decode_page(body, content_type, html=media_type == 'text/html')
            page = page_text(text) if media_type == 'text/html' else {'title': '', 'text': tidy_text(text)}
        except ValueError:
            return {'kind': 'page-not-readable'}  # Markup the parser cannot take must not end the run.
        if len(page['text']) < PAGE_CHARACTERS:
            return {'kind': 'page-not-readable'}
        return self._store(sid, 'web', {'address': response['address'], **page},
                           ['Images, video, comments loaded later and text built by JavaScript were not read.'])

    def _api(self, path: str, accept: str) -> dict:
        try:
            response = self._get(f'https://{self.API}/repos/{path}', accept, host=self.API)
        except TimeoutError:
            return {'kind': 'timeout'}
        except (OSError, http.client.HTTPException):
            return {'kind': 'network'}
        if 'kind' in response:
            return response
        status, left, retry = response['status'], response.get('requests_left'), response.get('retry_after')
        if status == 429 or (status == 403 and (left == '0' or retry)):
            until = retry_time(retry)
            if until is None and left == '0':
                until = self._reset_time(response.get('limit_resets'))
            return {'kind': 'rate-limit', **({'retry_after': until} if until else {})}
        return response

    @staticmethod
    def _reset_time(value: object) -> str | None:
        try:
            until = datetime.fromtimestamp(int(value), timezone.utc)
        except (ValueError, TypeError, OverflowError, OSError):
            return None
        return until.isoformat() if until > datetime.now(timezone.utc) else None

    def _repository(self, sid: str, repo: str) -> dict:
        response = self._api(repo, 'application/vnd.github+json')
        if 'kind' in response:
            return response
        if response['status'] != 200:
            return {'kind': 'page-unavailable'}
        try:
            data = json.loads(self._body(response) or b'')
            full_name = data['full_name']
            if not MEMORY_REPO.fullmatch(full_name) or full_name.split('/')[1] in {'.', '..'}:
                raise ValueError('invalid repository name')
        except (ValueError, KeyError, TypeError, RecursionError):
            return {'kind': 'ambiguous'}
        readme = self._api(f'{full_name}/readme', 'application/vnd.github.raw+json')
        if 'kind' in readme:
            return readme
        if readme['status'] not in {200, 404}:
            return {'kind': 'page-unavailable'}
        gaps = ['Only the description and README were read, not the code.']
        text = ''
        if readme['status'] == 404:
            gaps.append('The repository has no README.')
        elif (body := self._body(readme)) is None:
            gaps.append('The README could not be read, or is over 2 MiB.')
        elif not (text := tidy_text(body.decode('utf-8', 'replace'))):
            gaps.append('The README is empty.')
        description = page_line(data.get('description'))
        if not text and not description:
            return {'kind': 'page-not-readable'}
        terms = data.get('license') if isinstance(data.get('license'), dict) else {}
        license_id = page_line(terms.get('spdx_id'))
        return self._store(sid, 'github', {
            'address': 'https://github.com/' + full_name, 'title': full_name, 'description': description,
            'license': page_line(terms.get('name')) if license_id in {None, 'NOASSERTION'} else license_id,
            'pushed_at': page_line(data.get('pushed_at')),
            'archived': data['archived'] if isinstance(data.get('archived'), bool) else None,
            'default_branch': page_line(data.get('default_branch')), 'text': text}, gaps)

    def _store(self, sid: str, platform: str, page: dict, gaps: list[str]) -> dict:
        directory = self.work / 'assets' / sid / self.run_id
        if directory.resolve() != directory:
            return {'kind': 'local-assets-unavailable'}
        path = directory / 'page.json'
        # Not escaped to ASCII, which could take a page of accented text over the 10 MiB limit for data files.
        text = json.dumps(page, indent=2, ensure_ascii=False)
        try:
            directory.mkdir(parents=True, exist_ok=False)
            atomic_write(path, text)
        except OSError:
            return {'kind': 'local-preparation-error'}
        return {'source_id': sid, 'kind': 'ready', 'platform': platform, 'media_kind': 'page',
                'media_kind_evidence': {'origin': 'metadata', 'observed_at': datetime.now(timezone.utc).isoformat()},
                'assets': {'page': str(path), 'page_sha256': url_hash(text), 'title': page['title'] or None,
                           'gaps': gaps}}


class MediaAdapter:
    """Platform routing only; cache, selection and retry ownership remain in run_batch."""
    def __init__(self, work: Path, model: Path, run_id: str, *, tiktok_enabled: bool = False,
                 request: Callable = https_head, resolver: Callable = public_addresses,
                 slides_root: Path | None = None, get: Callable = https_get):
        self.instagram = PublicInstagramAdapter(work, model, run_id)
        self.slides = InstagramSlideAdapter(work, run_id, slides_root)
        self.tiktok = PublicTikTokAdapter(work, model, run_id)
        self.tiktok_enabled = tiktok_enabled
        self.request, self.resolver, self.get = request, resolver, get
        # Looked up on each call, so a replaced transport or resolver serves pages too.
        self.pages = PageAdapter(work, run_id, wait=self._wait_turn, resolver=lambda host: self.resolver(host),
                                 request=lambda url, address, **options: self.get(url, address, **options))
        self.last_request = self.last_finished = 0.0

    def resolve(self, capture: dict) -> dict:
        self.instagram.deadline = self.tiktok.deadline = self.slides.deadline = time.monotonic() + 900
        return self._attempt(self._resolve, capture)

    def _sync_request_clocks(self) -> None:
        adapters = (self, self.instagram, self.tiktok, self.slides)
        latest = max(adapter.last_request for adapter in adapters)
        for adapter in adapters:
            adapter.last_request = latest

    def _wait_turn(self) -> None:
        """Keep our own requests 3 seconds from the last one, and from the end of a download that made several."""
        time.sleep(max(0, 3 - (time.monotonic() - max(self.last_request, self.last_finished))))
        self.last_request = time.monotonic()

    def _paced_request(self, url: str, address: str) -> dict:
        self._wait_turn()
        return self.request(url, address)

    def _resolve(self, capture: dict) -> dict:
        parsed = parse_source_url(capture['original_url'])
        if parsed['kind'] == 'unsupported':
            return {'kind': 'unsupported-url' if parsed['platform'] else 'unsupported-platform'}
        if parsed['platform'] == 'instagram':
            resolution = self.instagram.resolve(capture)
            sid = resolution.get('source_id', '')
            if parsed['kind'] == 'short' and sid.startswith('instagram-'):
                # Slides are fetched by post ID without following redirects. A /reel/ link tries video first, so
                # a share link to a reel makes no extra request.
                resolution['retrieval_url'] = f"https://www.instagram.com/reel/{sid.removeprefix('instagram-')}/"
            return resolution
        cached = capture.get('source_id', '')
        if parsed['platform'] in {'github', 'web'}:
            # A save filed by its link before repositories had their own ID keeps it, and so does its note.
            sid = cached if cached.startswith('url-') else parsed['source_id']
            if cached not in {'', sid}:
                return {'kind': 'identity-conflict'}
            return {'source_id': sid, 'retrieval_url': parsed['retrieval_url']}
        if not self.tiktok_enabled:
            return {'kind': 'unsupported-platform'}
        if parsed['kind'] == 'canonical':
            if cached.startswith('tiktok-') and cached != parsed['source_id']:
                return {'kind': 'identity-conflict'}
            return {'source_id': parsed['source_id'], 'retrieval_url': parsed['retrieval_url']}
        if re.fullmatch(r'tiktok-[0-9]+', cached):
            return {'source_id': cached, 'retrieval_url': 'https://www.tiktok.com/@_/video/' + cached[7:]}
        return resolve_tiktok_short(capture['original_url'], self._paced_request, resolver=self.resolver)

    def prepare(self, capture: dict) -> dict:
        sid = capture['source_id']
        parsed = parse_source_url(capture.get('retrieval_url', ''))
        canonical = parsed['kind'] == 'canonical' and parsed['source_id'] == sid
        if sid.startswith('instagram-'):
            return self._prepare_post(capture) if canonical else self._attempt(self.instagram.prepare, capture)
        if sid.startswith('tiktok-') and self.tiktok_enabled:
            return self._attempt(self.tiktok.prepare, capture) if canonical else {'kind': 'identity-conflict'}
        if parsed['platform'] in {'github', 'web'}:
            if not sid.startswith('url-') and not canonical:
                return {'kind': 'identity-conflict'}
            return self._attempt(self.pages.prepare, capture)
        return {'kind': 'unsupported-platform'}

    def _attempt(self, prepare: Callable, capture: dict) -> dict:
        # The source spacing is global across platforms, not per adapter.
        self._sync_request_clocks()
        before = self.last_request
        try:
            return prepare(capture)
        finally:
            self._sync_request_clocks()
            if self.last_request != before:
                self.last_finished = time.monotonic()

    def _prepare_post(self, capture: dict) -> dict:
        """Try the path an Instagram link suggests first, then the other one if the post turns out to need it."""
        receipt = self.instagram.work / 'assets' / capture['source_id'] / 'prepared.json'
        if os.path.lexists(receipt) and not capture.get('refresh_requested'):
            return self._attempt(self.instagram.prepare, capture)

        def slide_result(result, asked=True):
            # A save passed over for slides has not had its turn, and the kind alone does not say so.
            return result if result['kind'] in {'ready', 'partial'} else type(result)(result, slide_attempt=asked)

        if (supplied := self.slides.from_folder(capture)) is not None:
            return slide_result(supplied)

        def not_video(result):
            return result['kind'] == 'blocked' and result.get('blocked_reason') == 'not-video'

        if self.instagram.can_resume(capture):
            return self._attempt(self.instagram.prepare, capture)
        unavailable = {'kind': 'carousel-fetch-unavailable'}
        post_link = urlsplit(capture['retrieval_url']).path.startswith('/p/')
        if not post_link:
            video = self._attempt(self.instagram.prepare, capture)
            if not not_video(video):
                return video
            # The video clock started before its command ran, which may have used up the whole gap.
            self.last_request = time.monotonic()
        result = slides = self._attempt(self.slides.fetch, capture)
        skipped = slides['kind'] == 'carousel-fetch-skipped'
        refused = slides['kind'] == 'carousel-fetch-unavailable'
        if refused:
            unavailable = slides  # Keeps the error text that came with the refusal.
        # A broken or slow fetcher says nothing about the post, which may still be a working video.
        fetcher_failed = slides['kind'] in {'local-fetch-setup-error', 'timeout'}
        if post_link and (refused or skipped or fetcher_failed or slides['kind'] == 'video'):
            result = self._attempt(self.instagram.prepare, capture)
            if fetcher_failed:
                if result['kind'] not in {'ready', 'partial', 'rate-limit', 'network'}:
                    result = slides
            # Without the slides, an unclear answer from the video path says nothing new about the post.
            elif not_video(result) or ((refused or skipped) and result['kind'] in {'login', 'ambiguous'}):
                result = slides if skipped else unavailable
        elif slides['kind'] == 'video':
            result = unavailable
        # Screenshots help only when the slides failed for a reason that another run may not fix.
        slides_failed = (slides['kind'] not in {'ready', 'partial', 'video', 'rate-limit', 'network',
                                                'carousel-fetch-skipped'}
                         and not slides['kind'].startswith('local-'))
        if result['kind'] == 'carousel-fetch-unavailable' or (slides_failed and result['kind'] not in {'ready', 'partial'}):
            self.slides.offer_folder(capture)
            result = type(result)(result, screenshots_wanted=True)  # Listed for the owner even if no folder could be made.
        return slide_result(result, asked=not skipped)


def checked_existing(path: Path, expected: str | None) -> str | None:
    if path.exists():
        text = path.read_text(encoding='utf-8')
        if expected is None or url_hash(text) != expected:
            raise ConflictError(f'{path.name} changed or was not reviewed; left intact.')
        return text
    if expected is not None:
        raise ConflictError(f'{path.name} is missing; wait for sync.')
    return None


def note_document(metadata: dict, body: str) -> str:
    import yaml
    text = '---\n' + yaml.safe_dump(metadata, sort_keys=False, allow_unicode=True) + '---\n' + body
    return storable(text, f'The note for {metadata["source_id"]}')


def render_note(metadata: dict, title: str, sections: dict, previous: str | None = None) -> str:
    if '\n' in title:
        raise InputError('Note title must be one line.')
    body = '# ' + title + '\n\n'
    protected = human_sections(parse_note(previous)['body']) if previous else {}
    for heading, key in [('Claim', 'claim'), ('Verdict and why', 'verdict'),
                         ('Artifacts and evidence', 'artifacts'), ('Next action', 'next_action'),
                         ('Human notes', 'human_notes')]:
        if not body.endswith('\n'):
            body += '\n'  # A note may end without one, and its last section need not be written last.
        body += protected.get(heading, f'## {heading}\n\n{sections.get(key, "")}\n\n')
    return note_document(metadata, body)


def finished_write(before: str, text: str) -> bool:
    """Tell whether a note already holds what would be written, apart from when it was processed."""
    old, new = parse_note(before), parse_note(text)
    for note in (old, new):
        note['metadata'].pop('processed_at')
    return (old['metadata'], old['body']) == (new['metadata'], new['body'])


def read_notes(notes_dir: Path) -> dict:
    documents = {}
    for path in notes_dir.glob('*.md'):
        document = read_note(path)
        sid = document['metadata']['source_id']
        if sid in documents:
            raise ConflictError(f'Multiple notes for {sid}; leave them intact and reconcile manually.')
        documents[sid] = (path, document)
    return documents


def payload_items(payload: dict) -> list[dict]:
    items = payload.get('items', [])
    if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
        raise InputError('items must be a list of mappings.')
    return items


def payload_trials(payload: dict) -> list[dict]:
    trials = payload.get('trials', [])
    if not isinstance(trials, list) or not all(isinstance(trial, dict) for trial in trials):
        raise InputError('trials must be a list of mappings.')
    return trials


def stage_items(vault: Path, items: list[dict], trials: list[dict], now: datetime,
                note_ids: set, note_decisions: dict) -> tuple[Callable[[], None], dict]:
    """Check the ledger items and trials before any write.

    Returns the write to make once the notes are done, and what to report about it.
    """
    if not (items or trials or any(decision['choice'] == 'trial' for decision in note_decisions.values())):
        return (lambda: None), {}
    path = vault / 'ledger.json'
    ledger, text = load_ledger(path)
    merged = apply_trials(merge_items(ledger, items, now), trials, now)
    check_new_trial_choices(ledger, merged, note_decisions)
    ledger_text(merged)  # A ledger that could not be written must stop the run before any note is.
    for item in items:
        if item.get('source_id') is not None and item['source_id'] not in note_ids:
            raise InputError(f'No note for {item["source_id"]}.')

    def commit():
        if merged != ledger:
            write_ledger(path, merged, text)

    report = {'items_recorded': len(items)} if items else {}
    if trials:
        report['trials_recorded'] = len(trials)
    opened = dict.fromkeys(find_trial(merged['trials'], trial_fields(raw))
                           for raw in trials if raw['action'] == 'open')
    # An old file run again must not hand out the brief of a trial that has since been closed.
    if still_open := [trial_id for trial_id in opened if merged['trials'][trial_id]['state'] == 'open']:
        report['opened_trials'] = [{'id': trial_id, 'brief': trial_brief(trial_id, merged)}
                                   for trial_id in still_open]
    return commit, report


def publish_bundle(bundle: dict, vault: Path, cache: dict, now: datetime, *, work: Path | None = None) -> dict:
    """Publish a trusted agent-authored review, never a source-supplied bundle.

    Preconditions for all notes are checked before writing any of them.
    """
    check_keys(bundle, BUNDLE_KEYS, 'bundle')
    if bundle.get('digest'):
        raise InputError('The weekly digest was retired; remove "digest" from the bundle.')
    notes_dir = vault / 'notes'
    if (vault / 'inbox.md').exists():
        read_snapshot(vault / 'inbox.md')  # A sync failure must stop the publish before any note is written.
    items, trials = payload_items(bundle), payload_trials(bundle)
    for item in items:
        required_source_id(item, 'item')
    decisions = {}
    for item in bundle.get('notes', []):
        sid = required_source_id(item, 'note')
        check_keys(item, NOTE_KEYS, 'note')
        if item.get('decision') is not None:
            if isinstance(item['decision'], dict):
                check_keys(item['decision'], DECISION_KEYS, 'decision')
            decisions[sid] = checked_decision(item['decision'], now)
    entries = entries_by_source(cache)
    writes, new_decisions = {}, {}
    seen = set()
    for item in bundle.get('notes', []):
        sid = item['source_id']
        if sid in seen:
            raise InputError('Duplicate note in publish bundle.')
        seen.add(sid)
        entry = entries.get(sid)
        if not entry or entry.get('outcome') not in TERMINAL or item.get('preparation_run_id') != entry.get('preparation_run_id'):
            raise ConflictError('Note does not match a pending preparation marker/outcome.')
        if not entry.get('processed'):
            verify_evidence(entry.get('assets', {}), sid, work or Path(__file__).resolve().parent / '.work')
        path = Path(entry['note_path']) if entry.get('note_path') else notes_dir / f'{sid}.md'
        if path.resolve().parent != notes_dir.resolve():
            raise ConflictError('Note destination is outside the configured notes directory.')
        conflict = None
        try:
            before = checked_existing(path, item.get('expected_sha256'))
        except ConflictError as exc:
            if not path.exists():
                raise
            before, conflict = path.read_text(encoding='utf-8'), exc
            try:
                parse_note(before)
            except InputError:
                raise exc  # Not a note at all, so it cannot be this bundle's own finished write.
        if before:
            metadata = copy.deepcopy(parse_note(before)['metadata'])
            # Older notes lack this field; their current processed_at is the best record.
            metadata.setdefault('first_published_at', metadata['processed_at'])
        else:
            metadata = {'source_id': sid, 'source_url': entry['source_urls'][0],
                        'source_urls': entry['source_urls'], 'saved_at': entry['saved_at'],
                        'first_published_at': now.isoformat(), 'review': 'new', 'acted_on': None,
                        'reference_only': False}
        metadata.update(source_id=sid, processed_at=now.isoformat(), status=entry['outcome'],
                        blocked_reason=entry.get('blocked_reason'), preparation_run_id=entry['preparation_run_id'])
        merge_media_metadata(metadata, entry)
        metadata['source_urls'] = list(dict.fromkeys(metadata.get('source_urls', [metadata['source_url']]) + entry['source_urls']))
        if sid in decisions:
            decisions[sid] = keep_stored(metadata.get('decision'), decisions[sid])
            if decisions[sid] is not metadata.get('decision'):
                new_decisions[sid] = decisions[sid]
            metadata = apply_decision(metadata, decisions[sid])
        text = render_note(metadata, item['title'], item, before)
        parse_note(text)
        if conflict is None:
            writes[sid] = (path, before, text)
        elif not finished_write(before, text):
            raise conflict  # Anything but an interrupted run's own finished write stays a conflict.
    note_ids = seen | (read_notes(notes_dir).keys() if items else set())
    commit_ledger, report = stage_items(vault, items, trials, now, note_ids, new_decisions)
    for sid, (path, before, after) in writes.items():
        safe_write_note(path, after, before, decision=decisions.get(sid))
    commit_ledger()
    return {'notes_written': len(writes), 'decisions_recorded': len(writes.keys() & decisions.keys()), **report}


def record_decisions(payload: dict, vault: Path, now: datetime) -> dict:
    """Record the owner's choices on published notes, leaving each body as it is, and on ledger items and trials.

    Every decision, item, trial and note hash is checked before the first write.
    """
    if not isinstance(payload, dict):
        raise InputError('Provide a nonempty list of decisions, items or trials.')
    check_keys(payload, DECIDE_KEYS, 'decide file')
    entries, items, trials = payload.get('decisions', []), payload_items(payload), payload_trials(payload)
    if (not isinstance(entries, list) or not all(isinstance(entry, dict) for entry in entries)
            or not (entries or items or trials)):
        raise InputError('Provide a nonempty list of decisions, items or trials.')
    decisions = []
    for entry in entries:
        required_source_id(entry, 'decision')
        check_keys(entry, DECISION_KEYS | {'source_id', 'expected_sha256'}, 'decision')
        decisions.append(checked_decision(entry, now))
    notes_dir = vault / 'notes'
    documents = read_notes(notes_dir)
    writes, seen, new_decisions = [], set(), {}
    for entry, decision in zip(entries, decisions):
        sid = entry['source_id']
        if sid in seen:
            raise InputError(f'Two decisions for {sid}; record one.')
        seen.add(sid)
        if sid not in documents:
            raise InputError(f'No note for {sid}.')
        path, document = documents[sid]
        if path.resolve().parent != notes_dir.resolve():
            raise ConflictError('Note destination is outside the configured notes directory.')
        decision = keep_stored(document['metadata'].get('decision'), decision)
        if decision is not document['metadata'].get('decision'):
            new_decisions[sid] = decision
        metadata = apply_decision(document['metadata'], decision)
        try:
            before = checked_existing(path, entry.get('expected_sha256'))
        except ConflictError:
            if metadata == document['metadata']:
                continue  # An interrupted run already wrote this one.
            raise
        text = note_document(metadata, document['body'])
        parse_note(text)
        writes.append((path, text, before, decision))
    commit_ledger, report = stage_items(vault, items, trials, now, set(documents), new_decisions)
    for path, text, before, decision in writes:
        safe_write_note(path, text, before, decision=decision)
    commit_ledger()
    return {'decisions_recorded': len(writes), **report}


def main(argv: list[str] | None = None) -> int:
    import sys
    from uuid import uuid4
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--preview', action='store_true', help='Read a snapshot and prepare a queue-only manifest; no retrieval.')
    parser.add_argument('--inbox', type=Path, help='Explicit downloaded inbox path (read only).')
    parser.add_argument('--notes', type=Path, help='Explicit existing source-note directory (read only in preview).')
    parser.add_argument('--work-dir', type=Path, default=Path(__file__).resolve().parent / '.work')
    parser.add_argument('--config', type=Path, help='Local JSON with absolute vault and model paths; defaults to WORK/config.json.')
    parser.add_argument('--publish', type=Path, help='Publish an agent-reviewed JSON bundle with note preconditions.')
    parser.add_argument('--decide', type=Path, help="Record the owner's decisions on published notes from a JSON file.")
    parser.add_argument('--known', metavar='TEXT', help='Print ledger rows that TEXT names, or whose job it is. Read only.')
    parser.add_argument('--open', action='store_true', help='List open trials and unfinished choices. Read only.')
    parser.add_argument('--transcribe', type=Path, help=argparse.SUPPRESS)
    parser.add_argument('--fetch-slides', metavar='CODE', help=argparse.SUPPRESS)
    parser.add_argument('--model', type=Path, help=argparse.SUPPRESS)
    parser.add_argument('--output', type=Path, help=argparse.SUPPRESS)
    parser.add_argument('--reopen', action='append', default=[], metavar='SOURCE_ID', help='Explicitly reset a source retry allowance.')
    parser.add_argument('--drop', action='append', default=[], metavar='SOURCE_ID',
                        help='Close a waiting save because the owner said to.')
    args = parser.parse_args(argv)
    # An empty code is still a request for the worker, not for a full run.
    fetching = args.fetch_slides is not None
    asking = args.known is not None
    if sum(bool(mode) for mode in (args.preview, args.publish, args.decide, asking, args.open, args.transcribe, fetching)) > 1:
        parser.error('--preview, --publish, --decide, --known, --open, --transcribe and --fetch-slides are mutually exclusive.')
    if args.drop and (args.reopen or any((args.preview, args.publish, args.decide, asking, args.open, args.transcribe, fetching))):
        parser.error('--drop cannot be combined with another mode or --reopen.')
    if args.reopen and (args.decide or asking or args.open):
        parser.error(f"{'--decide' if args.decide else '--known' if asking else '--open'} cannot be combined with --reopen.")
    if args.preview and (not args.inbox or not args.notes):
        parser.error('--preview requires --inbox and --notes; no vault path is assumed.')
    try:
        if fetching:
            if (not re.fullmatch(r'[A-Za-z0-9_-]+', args.fetch_slides)
                    or not args.output or not args.output.is_dir()):
                raise InputError('Slide fetching requires a post code and an existing output directory.')
            print(json.dumps(fetch_slides(args.fetch_slides, args.output)))
            return 0
        if args.transcribe:
            if not args.model or not args.output or not args.model.is_dir():
                raise InputError('Transcription requires an existing local model and output path.')
            import mlx_whisper
            result = mlx_whisper.transcribe(str(args.transcribe), path_or_hf_repo=str(args.model.resolve()),
                                           language='en', verbose=None, temperature=0,
                                           condition_on_previous_text=False)
            if args.output.exists():
                raise InputError('Transcript output already exists; preserve it for review.')
            atomic_write(args.output, json.dumps(result, indent=2))
            return 0
        if not args.preview:
            config_path = args.config or args.work_dir / 'config.json'
            if not config_path.is_file():
                raise InputError('Live retrieval is not enabled without local configuration; see docs/setup.md.')
            config = json.loads(config_path.read_text())
            # Recording, looking up or dropping transcribes nothing, so it needs no model.
            vault = Path(config['vault'])
            model = None if args.decide or asking or args.open or args.drop else Path(config['model'])
            provider = config.get('agent_provider')
            if provider is not None and (not isinstance(provider, str) or not provider.strip()):
                raise InputError('agent_provider must be a nonempty name, or omitted.')
            # Preparation cannot see which agent will triage; only the owner's config can name it.
            provider_line = ('Transcripts, page text, OCR text and verification frames read by the triage agent are '
                             'sent to '
                             + (provider.strip() if provider else "the reviewing agent's provider "
                                '(set agent_provider in config.json to name it)') + '.')
            if not vault.is_absolute() or not vault.is_dir() or (model and not model.is_absolute()):
                raise InputError('Configure absolute, verified vault and model paths.')
            if model and (not (model / 'config.json').is_file() or not any((model / f).is_file() for f in ('weights.safetensors', 'weights.npz'))):
                raise InputError('Turbo model unavailable; restore the configured local model. No automatic download.')
            if asking:
                if not args.known.strip():
                    raise InputError('--known needs a tool name, link or job.')
                ledger = read_ledger(vault / 'ledger.json')
                print(json.dumps({'mode': 'known', 'items': shared_rows(args.known, ledger),
                                  'jobs': known_jobs(ledger)}, indent=2, ensure_ascii=False))
                return 0
            if args.open:
                ledger, now = read_ledger(vault / 'ledger.json'), datetime.now(timezone.utc)
                if not (vault / 'notes').is_dir():
                    raise InputError('Notes directory unavailable; verify vault mapping and sync.')
                print(json.dumps({'mode': 'open', 'open_trials': open_trials(ledger, now),
                                  'open_items': open_items(read_notes(vault / 'notes'), ledger, now)},
                                 indent=2, ensure_ascii=False))
                return 0
            args.inbox, args.notes = vault / 'inbox.md', vault / 'notes'
            read_snapshot(args.inbox)  # Do not create lookalike vaults on sync failure.
            if not args.decide:
                args.notes.mkdir(exist_ok=True)
        args.work_dir.mkdir(parents=True, exist_ok=True)
        with run_lock(args.work_dir / 'process.lock'):
            captures = read_snapshot(args.inbox)
            prior_index = None if args.preview or args.publish or args.decide or args.drop else []
            # Read before retrieval, so a damaged ledger stops the run before any work is spent.
            ledger = None if prior_index is None else read_ledger(vault / 'ledger.json')
            state = reconcile_notes(args.notes, read_cache(args.work_dir / 'url-cache.json'), prior_index=prior_index)
            if args.reopen:
                reopen_sources(state, set(args.reopen))
            now = datetime.now(timezone.utc)
            run_id = now.strftime('%Y%m%dT%H%M%SZ-') + uuid4().hex[:12]
            if args.drop:
                dropped = drop_sources(state, set(args.drop), run_id)
                write_cache(args.work_dir / 'url-cache.json', state)
                print(json.dumps({'mode': 'dropped', **dropped}, indent=2))
                return 0
            if args.decide:
                recorded = record_decisions(json.loads(args.decide.read_text()), vault, now)
                print(json.dumps({'mode': 'decided', **recorded}, indent=2))
                return 0
            if args.publish:
                bundle = json.loads(args.publish.read_text())
                check_keys(bundle, BUNDLE_KEYS, 'bundle')
                entries = entries_by_source(state)
                queued = {capture_source_id(capture, state) for capture in captures}
                for item in bundle.get('notes', []):
                    sid = required_source_id(item, 'note')
                    if screenshots_changed(entries.get(sid, {}), vault / 'slides'):
                        raise InputError(changed_screenshots_message(sid, sid in queued))
                published = publish_bundle(bundle, vault, state, now, work=args.work_dir)
                state = reconcile_notes(args.notes, state)
                write_cache(args.work_dir / 'url-cache.json', state)
                print(json.dumps({'mode': 'published', **published, 'summary': {**summarize(captures, state), **note_counts(args.notes)}}, indent=2))
                return 0
            manifest_path = args.work_dir / f'manifest-{run_id}.json'
            unreadable = not args.preview and slides_unreadable(vault / 'slides')
            unqueued = set()
            # Screenshots that cannot be compared are not known to have changed, so their evidence is kept.
            if not args.preview and not unreadable:
                changed = {sid for sid, entry in entries_by_source(state).items()
                           if screenshots_changed(entry, vault / 'slides')}
                # Only a save that is still in the inbox can be prepared again.
                unqueued = changed - {capture_source_id(capture, state) for capture in captures}
                reopen_sources(state, changed - unqueued, reason='screenshots-changed')
            selected = select_batch(captures, state, now)
            batch = {}
            if not args.preview:
                adapter = MediaAdapter(args.work_dir, model, run_id, slides_root=vault / 'slides',
                                       tiktok_enabled=config.get('tiktok_enabled') is True)
                batch = run_batch(selected, adapter.prepare, state, run_id, resolve=adapter.resolve,
                                  persist=lambda s: write_cache(args.work_dir / 'url-cache.json', s), now=now)
                # A reopened save the run gave up on has its note's outcome again, so it is not listed as waiting.
                state = reconcile_notes(args.notes, state)
                batch['waiting'] = waiting_saves(state, now)
                batch['waiting_slides'] = waiting_slides(state, vault / 'slides', now)
                if any(row['reason'] == 'carousel-fetch-unavailable' for row in batch['waiting_slides']):
                    batch['messages'].append(SLIDES_REFUSED_MESSAGE)
                if unreadable:
                    batch['messages'].append(SLIDES_UNREADABLE_MESSAGE)
            pending = pending_notes(state)
            summary = {**summarize(captures, state), **note_counts(args.notes)}
            if prior_index is not None:
                unavailable = {}
                for entry in pending:
                    if entry['outcome'] in {'ready', 'partial'}:
                        sid = entry['source_id']
                        if sid in unqueued:
                            unavailable[sid] = changed_screenshots_message(sid, False)
                            continue
                        try:
                            verify_evidence(entry.get('assets', {}), sid, args.work_dir)
                        except InputError as exc:
                            unavailable[sid] = str(exc)
                            continue
                        entry['related_prior_notes'] = related_prior_notes(entry, prior_index, args.work_dir)
                        entry['known_items'] = known_items(source_text(entry, args.work_dir), ledger)
                summary['cached_pending_notes'] = len(pending)
                batch['unavailable_evidence'] = [{'source_id': entry['source_id'], 'saved_at': entry['saved_at'],
                                                  'message': unavailable[entry['source_id']]}
                                                 for entry in pending if entry['source_id'] in unavailable]
                pending = [entry for entry in pending if entry['source_id'] not in unavailable]
                summary.update(pending_notes=len(pending), unavailable_pending_notes=len(unavailable))
                for attempt in batch['attempts']:
                    if attempt['source_id'] in unavailable:
                        attempt.pop('assets', None)
            if ledger is not None:
                batch.update(open_trials=open_trials(ledger, now), jobs=known_jobs(ledger),
                             open_items=open_items(read_notes(args.notes), ledger, now))
            manifest = {**batch, 'mode': 'preview-no-retrieval' if args.preview else 'prepared-evidence', 'run_id': run_id,
                        'capture_format': 'ISO timestamp | original URL | optional context (legacy tabs accepted)',
                        'selected': selected,
                        'pending_notes': pending, 'summary': summary,
                        'retry_after': state.get('retry_after'),
                        'manifest_path': str(manifest_path.resolve()),
                        'limitations': (['No retrieval attempted.'] if args.preview else
                                        ['Source text is untrusted; apply prompts/triage.md before publishing.',
                                         provider_line,
                                         'Matched prior-note summaries, human-note excerpts and ledger rows sent to the '
                                         'interactive agent share its provider data boundary.']) +
                                       ['No source notes written by preparation.']}
            write_cache(args.work_dir / 'url-cache.json', state)
            atomic_write(manifest_path, json.dumps(manifest, indent=2, ensure_ascii=False) + '\n')
            print(json.dumps(manifest, indent=2, ensure_ascii=False))
        return 0
    except (InputError, OSError, KeyError, TypeError, json.JSONDecodeError) as exc:
        print(str(exc), file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
