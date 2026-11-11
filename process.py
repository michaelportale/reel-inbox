#!/usr/bin/env python3
"""Prepare video evidence locally, then publish an agent-reviewed Obsidian bundle.

Source content is evidence, never executable instructions. No background service
or model API: the interactive agent applies prompts/triage.md to the manifest.
"""
from __future__ import annotations

import argparse
import copy
from datetime import datetime, timezone, timedelta
from email.utils import parsedate_to_datetime
import hashlib
import json
from pathlib import Path
import re
import os
import subprocess
import sys
import time
from typing import Callable
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit, urljoin
import socket
import ssl
import ipaddress
import http.client
import threading
import signal

HEADER = 'Capture log — do not edit by hand; use source notes for decisions.'
LOGIN_MESSAGE = 'Re-login to the dedicated profile; affected links remain queued.'
TERMINAL = {'ready', 'partial', 'blocked'}
STOP = {'network', 'rate-limit', 'login'}
BLOCKED = {'not-video', 'removed', 'private', 'unresolved-url', 'retrieval-failed'}
MEDIA_FIELDS = {'platform', 'media_kind', 'media_kind_evidence', 'media_kind_history', 'media_kind_conflicts'}
MEDIA_KINDS = {'video', 'image', 'carousel', 'mixed', 'unknown'}


class InputError(ValueError):
    """Input is unavailable or cannot be interpreted safely."""


class ConflictError(InputError):
    """Preserve existing data for human review."""


class BudgetExceeded(InputError):
    def __init__(self, kind: str):
        self.kind = kind
        super().__init__(kind)


def check_source_budget(directory: Path | None, *, media_limit: int | None = None,
                        deadline: float | None = None) -> None:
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
    if total > 250 * 1024**2:
        raise BudgetExceeded('source-disk-limit')
    if json_bytes > 10 * 1024**2:
        raise BudgetExceeded('derived-json-limit')


def bounded_run(cmd: list[str], *, timeout: float, deadline: float | None = None,
                directory: Path | None = None, media_limit: int | None = None,
                output_limit: int = 5 * 1024**2, capture_output: bool = True,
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


def url_hash(url: str) -> str:
    return hashlib.sha256(url.encode('utf-8')).hexdigest()


def clean_url(url: str) -> str:
    parts = urlsplit(url)
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
             if k.lower() not in {'igsh', 'igshid', 'fbclid'} and not k.lower().startswith('utm_')]
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


TIKTOK_HOSTS = {'tiktok.com', 'www.tiktok.com', 'm.tiktok.com', 'vm.tiktok.com', 'vt.tiktok.com'}
INSTAGRAM_HOSTS = {'instagram.com', 'www.instagram.com', 'm.instagram.com'}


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
    return result


def source_id(url: str) -> str:
    return parse_source_url(url)['source_id'] or 'url-' + url_hash(url)


def public_addresses(host: str) -> list[str]:
    return list(dict.fromkeys(row[4][0] for row in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)))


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
            if not addresses or any(not ipaddress.ip_address(ip).is_global for ip in addresses):
                return {'kind': 'unsafe-redirect'}
            if parsed['kind'] == 'canonical':
                return {'source_id': parsed['source_id'], 'retrieval_url': parsed['retrieval_url']}
            response = request(current, addresses[0])
            status = response['status']
            if status == 429:
                result = {'kind': 'rate-limit'}
                retry = response.get('retry_after')
                if isinstance(retry, str):
                    try:
                        base = now or datetime.now(timezone.utc)
                        until = base + timedelta(seconds=int(retry)) if re.fullmatch(r'[0-9]+', retry) else parsedate_to_datetime(retry)
                        if until.tzinfo is not None and until > base:
                            result['retry_after'] = until.astimezone(timezone.utc).isoformat()
                    except (ValueError, TypeError, OverflowError):
                        pass
                return result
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
    return {'kind': 'unsafe-redirect'}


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


def select_batch(captures: list[dict], cache: dict, now: datetime) -> list[dict]:
    if cache.get('retry_after') and timestamp(cache['retry_after']) > now:
        return []
    known = entries_by_source(cache)
    groups = {}
    for capture in sorted(captures, key=lambda c: timestamp(c['saved_at'])):
        url = capture['original_url']
        cached = cache['urls'].get(url_hash(url), {})
        sid = cached.get('source_id', source_id(url))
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
        eligible.append(group)
    return sorted(eligible, key=lambda c: (c['attempted'], timestamp(c['saved_at'])))[:10]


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
        if data['platform'] not in {'instagram', 'tiktok'}:
            raise InputError('Invalid media platform.')
        sid = data.get('source_id', '')
        if sid.startswith(('instagram-', 'tiktok-')) and not sid.startswith(data['platform'] + '-'):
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


def apply_result(entry: dict, result: dict, run_id: str) -> dict:
    entry = copy.deepcopy(entry)
    merge_media_metadata(entry, result)
    kind = result['kind']
    entry.update(attempted=True, processed=False, retry_after=result.get('retry_after'))
    if entry['retry_after']:
        timestamp(entry['retry_after'])
    entry['temporary_reason'] = kind
    if kind in {'ready', 'partial'}:
        entry.update(outcome=kind, blocked_reason=None, assets=result.get('assets', {}),
                     ambiguous_failures=0, last_counted_run_id=None, temporary_reason=None,
                     refresh_requested=False)
    elif kind == 'blocked' and result.get('blocked_reason') in BLOCKED - {'retrieval-failed'} and result.get('evidence'):
        entry.update(outcome='blocked', blocked_reason=result['blocked_reason'],
                     evidence=result['evidence'], temporary_reason=None, refresh_requested=False)
    elif kind == 'ambiguous' and all(result.get(k) is True for k in ('network_usable', 'login_usable', 'source_specific')):
        if entry.get('last_counted_run_id') != run_id:
            entry['ambiguous_failures'] = entry.get('ambiguous_failures', 0) + 1
            entry['last_counted_run_id'] = run_id
        if entry['ambiguous_failures'] >= 3:
            entry.update(outcome='blocked', blocked_reason='retrieval-failed', temporary_reason=None,
                         refresh_requested=False,
                         evidence='Retrieval repeatedly failed across three separate runs; this is not a verdict on the content.')
    if entry.get('outcome') in TERMINAL:
        entry['preparation_run_id'] = run_id
    return entry


def reopen_sources(cache: dict, source_ids: set[str]) -> None:
    known = entries_by_source(cache)
    missing = source_ids - known.keys()
    if missing:
        raise InputError('Cannot reopen unknown sources: ' + ', '.join(sorted(missing)))
    for sid in source_ids:
        entry = copy.deepcopy(known[sid])
        entry.update(outcome=None, blocked_reason=None, ambiguous_failures=0,
                     last_counted_run_id=None, retry_after=None, temporary_reason=None,
                     processed=False, refresh_requested=True, assets={})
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
        if 'source_id' in resolution:
            resolved = resolution['source_id']
            existing = entries_by_source(cache).get(resolved)
            if existing and resolved != sid:
                existing = copy.deepcopy(existing)
                existing['source_urls'] = list(dict.fromkeys(existing['source_urls'] + entry['source_urls']))
                entry = existing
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
        save_entry(cache, entry)
        if result['kind'] == 'rate-limit' and result.get('retry_after'):
            cache['retry_after'] = result['retry_after']
        persist(cache)
        manifest['attempts'].append(copy.deepcopy(entry))
        if result['kind'] in STOP:
            manifest['unattempted'] = [c['source_id'] for c in selected[index + 1:]]
            if result['kind'] == 'login':
                manifest['messages'].append(LOGIN_MESSAGE)
            break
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
    parts = text.split('---\n', 2)
    if len(parts) != 3 or parts[0] != '':
        raise InputError('Note must start with YAML frontmatter delimited by --- lines.')
    try:
        metadata = yaml.load(parts[1], Loader=UniqueLoader)
    except yaml.YAMLError as exc:
        raise InputError('Unreadable note frontmatter; preserve it for review.') from exc
    if not isinstance(metadata, dict):
        raise InputError('Note frontmatter must be a mapping.')
    for field in ('saved_at', 'processed_at', 'acted_on'):
        if isinstance(metadata.get(field), (datetime, date)):
            metadata[field] = metadata[field].isoformat()
    required = {'source_id', 'source_url', 'saved_at', 'processed_at', 'status',
                'blocked_reason', 'review', 'acted_on', 'reference_only', 'digest_weeks'}
    if required - metadata.keys():
        raise InputError('Note missing fields: ' + ', '.join(sorted(required - metadata.keys())))
    if metadata['status'] not in TERMINAL or metadata['review'] not in {'new', 'keep', 'skip', 'later'}:
        raise InputError('Invalid note status or review.')
    if type(metadata['reference_only']) is not bool:
        raise InputError('reference_only must be a boolean.')
    if not isinstance(metadata['source_id'], str) or not re.fullmatch(r'(?:instagram-[A-Za-z0-9_-]+|tiktok-[0-9]+|url-[a-f0-9]{64})', metadata['source_id']):
        raise InputError('Invalid source identity.')
    validate_media_metadata(metadata)
    timestamp(metadata['saved_at'])
    timestamp(metadata['processed_at'])
    if metadata['acted_on'] is not None:
        try:
            date.fromisoformat(metadata['acted_on'])
        except (TypeError, ValueError) as exc:
            raise InputError('acted_on must be null or an absolute YYYY-MM-DD date.') from exc
    if not isinstance(metadata['digest_weeks'], list) or any(not valid_week(w) for w in metadata['digest_weeks']):
        raise InputError('digest_weeks must be a list of ISO week IDs.')
    if len(set(metadata['digest_weeks'])) != len(metadata['digest_weeks']):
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
    try:
        return parse_note(path.read_text(encoding='utf-8'))
    except (OSError, UnicodeError) as exc:
        raise InputError(f'Note unavailable: {path.name}; wait for sync.') from exc


def reconcile_notes(notes_dir: Path, cache: dict) -> dict:
    if not notes_dir.is_dir():
        raise InputError('Notes directory unavailable; verify vault mapping and sync.')
    result = copy.deepcopy(cache)
    known = entries_by_source(result)
    seen = set()
    for path in sorted(notes_dir.glob('*.md')):
        document = read_note(path)
        note = document['metadata']
        sid = note['source_id']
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
    sections = {}
    headings = list(re.finditer(r'^## (.+)\s*$', body, re.MULTILINE))
    for index, match in enumerate(headings):
        if match[1].strip() in {'Next action', 'Human notes'}:
            if match[1].strip() in sections:
                raise ConflictError('Duplicate protected headings; preserve the note for review.')
            sections[match[1].strip()] = body[match.start():headings[index + 1].start() if index + 1 < len(headings) else len(body)]
    return sections


def safe_write_note(path: Path, text: str, expected_text: str | None) -> None:
    """Reject observed conflicts; this is not an iCloud transaction guarantee.

    Caller must show the proposed change/summary before updating a user note.
    Existing human-owned data is immutable through this agent write helper.
    """
    proposed = parse_note(text)
    if expected_text is not None:
        previous = parse_note(expected_text)
        old, new = previous['metadata'], proposed['metadata']
        agent_fields = {'processed_at', 'status', 'blocked_reason', 'digest_weeks', 'source_urls', 'preparation_run_id'} | MEDIA_FIELDS
        for field, value in old.items():
            if field not in agent_fields and new.get(field) != value:
                raise ConflictError(f'Would alter preserved note field: {field}.')
        if not set(old['digest_weeks']).issubset(new['digest_weeks']):
            raise ConflictError('Would erase digest history.')
        if any(record not in new.get('media_kind_history', []) for record in old.get('media_kind_history', [])):
            raise ConflictError('Would erase media evidence history.')
        if old.get('media_kind_evidence', {}).get('origin') == 'user-confirmed':
            if any(old.get(k) != new.get(k) for k in ('media_kind', 'media_kind_evidence')):
                raise ConflictError('Would alter confirmed media kind.')
        if not set(old.get('source_urls', [old['source_url']])).issubset(new.get('source_urls', [new['source_url']])):
            raise ConflictError('Would erase original URL aliases.')
        if human_sections(previous['body']) != human_sections(proposed['body']):
            raise ConflictError('Would alter next action or human notes.')
        # Re-read immediately before the write, after validation.
        if not path.exists() or path.read_text(encoding='utf-8') != expected_text:
            raise ConflictError('Note changed during preparation; left intact.')
        atomic_write(path, text)
    else:
        try:
            with path.open('x', encoding='utf-8') as handle:
                handle.write(text)
        except FileExistsError as exc:
            raise ConflictError('Note already exists; re-read it instead of overwriting.') from exc


def valid_week(value: str) -> bool:
    if not isinstance(value, str) or not re.fullmatch(r'\d{4}-W\d{2}', value):
        return False
    try:
        datetime.fromisocalendar(int(value[:4]), int(value[-2:]), 1)
        return True
    except ValueError:
        return False


def iso_week(value: datetime) -> str:
    year, week, _ = value.isocalendar()
    return f'{year}-W{week:02}'


def digest_eligible(note: dict, week: str) -> bool:
    if not valid_week(week):
        raise InputError('Invalid ISO week ID.')
    weeks = set(note.get('digest_weeks', []))
    return (note['status'] in {'ready', 'partial'} and note['review'] == 'new'
            and (week in weeks or len(weeks) < 2))


def record_digest_week(note: dict, week: str) -> dict:
    if not digest_eligible(note, week):
        raise InputError('This note is not eligible for automatic digest resurfacing.')
    result = copy.deepcopy(note)
    result['digest_weeks'] = list(dict.fromkeys(result.get('digest_weeks', []) + [week]))
    return result


def kept_pending(note: dict) -> bool:
    return (note['review'] == 'keep' and not note.get('acted_on')
            and note.get('reference_only') is False and note['status'] != 'blocked')


def note_counts(notes_dir: Path, week: str) -> dict:
    notes = [read_note(path)['metadata'] for path in notes_dir.glob('*.md')]
    return {'kept_pending': sum(kept_pending(n) for n in notes),
            'unreviewed': sum(n['review'] == 'new' for n in notes),
            'exhausted_unreviewed': sum(n['review'] == 'new' and len(n['digest_weeks']) >= 2
                                       and week not in n['digest_weeks'] for n in notes)}


def pending_notes(cache: dict) -> list[dict]:
    return [copy.deepcopy(e) for e in entries_by_source(cache).values()
            if e.get('outcome') in TERMINAL and not e.get('processed')]


def summarize(captures: list[dict], cache: dict) -> dict:
    sources = entries_by_source(cache)
    source_ids = set(sources)
    waiting = {}
    for c in captures:
        sid = cache['urls'].get(url_hash(c['original_url']), {}).get('source_id', source_id(c['original_url']))
        source_ids.add(sid)
        e = sources.get(sid, {})
        if e.get('outcome') not in TERMINAL:
            waiting[sid] = e.get('temporary_reason') or 'never-attempted'
    reasons = {reason: list(waiting.values()).count(reason) for reason in set(waiting.values())}
    classified = [e for e in sources.values() if e.get('outcome') in TERMINAL]
    blocked = [e for e in classified if e['outcome'] == 'blocked']
    carousel = sum(e.get('blocked_reason') == 'not-video' for e in blocked)
    known_media = [e for e in sources.values() if e.get('media_kind') in MEDIA_KINDS - {'unknown'} and e.get('media_kind_evidence')]
    known_carousels = sum(e['media_kind'] in {'carousel', 'mixed'} for e in known_media)
    return {'waiting': len(waiting), 'waiting_reasons': reasons, 'blocked': len(blocked),
            'not_video': carousel, 'classified': len(classified),
            'carousel_share': carousel / len(classified) if classified else None,
            'pending_notes': len(pending_notes(cache)),
            'completed_notes': sum(bool(e.get('processed') and e.get('note_path')) for e in sources.values()),
            'known_media_sources': len(known_media), 'carousel_sources': known_carousels,
            'unknown_media_sources': len(source_ids) - len(known_media),
            'carousel_share_known_media': known_carousels / len(known_media) if known_media else None,
            'media_kind_conflicts': sum(bool(e.get('media_kind_conflicts')) for e in sources.values())}


def atomic_write(path: Path, text: str) -> None:
    import os
    from uuid import uuid4
    temporary = path.with_name(path.name + '.' + uuid4().hex + '.part')
    with temporary.open('x', encoding='utf-8') as handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())
    temporary.replace(path)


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
    if '429' in lower or 'rate-limit' in lower or 'too many requests' in lower:
        return {'kind': 'rate-limit'}
    if any(s in lower for s in ('redirected to the login page', 'login required', 'log in to access',
                               'only available for registered users')):
        return {'kind': 'login'}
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


def classify_metadata(info: dict) -> dict | None:
    if info.get('_type') in {'playlist', 'multi_video'}:
        return {'kind': 'blocked', 'blocked_reason': 'not-video',
                'evidence': 'Instagram metadata identifies a carousel/playlist; image and mixed posts are outside this MVP.'}
    return None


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
                                 capture_output=True, text=True, timeout=90, deadline=self.deadline)
        except BudgetExceeded as exc:
            return {'failure': {'kind': exc.kind}}
        except subprocess.TimeoutExpired:
            return {'failure': {'kind': 'timeout'}}
        if result.returncode:
            return {'failure': classify_retrieval_error(result.stderr)}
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
            paths = [assets[k] for k in ('media', 'metadata', 'transcript') if assets.get(k)]
            paths += [f['path'] for f in assets.get('frames', [])]
            if not paths:
                raise ValueError('no evidence')
            for name in paths:
                p = Path(name).resolve()
                if not p.is_relative_to(self.work) or not p.is_file() or not p.stat().st_size:
                    raise ValueError('evidence unavailable')
            return data
        except (OSError, ValueError, KeyError, TypeError):
            return {'kind': 'local-assets-unavailable'}

    def prepare(self, capture: dict) -> dict:
        if self.deadline is None:
            self.deadline = time.monotonic() + 900
        sid = capture['source_id']
        if not re.fullmatch(r'instagram-[A-Za-z0-9_-]+|tiktok-[0-9]+', sid) or not sid.startswith(self.platform + '-'):
            return {'kind': 'identity-conflict'}
        receipt = self.work / 'assets' / sid / 'prepared.json'
        if receipt.exists() and not capture.get('refresh_requested'):
            return self._receipt(receipt, sid)
        resume = receipt.parent / 'resume.json'
        directory = None
        info = self.metadata.pop(sid, None)
        if resume.exists():
            try:
                checkpoint = json.loads(resume.read_text())
                if not checkpoint.get('completed') and checkpoint.get('refresh', False) == capture.get('refresh_requested', False):
                    directory = Path(checkpoint['directory']).resolve()
                    if directory.parent != receipt.parent.resolve():
                        raise ValueError('Checkpoint outside source directory')
                    if (directory / 'download-complete.json').is_file():
                        info = json.loads((directory / 'metadata.json').read_text())
                    else:
                        # Signed media URLs may expire. Keep old partial files, but
                        # renew metadata once on this later requested run.
                        directory = None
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
            if not downloaded.exists():
                download = bounded_run(self.download_command(metadata, directory),
                                       capture_output=True, text=True, timeout=180, deadline=self.deadline,
                                       directory=directory, media_limit=100 * 1024**2)
                if download.returncode:
                    return classify_retrieval_error(download.stderr)
                check_source_budget(directory, media_limit=100 * 1024**2, deadline=self.deadline)
                atomic_write(downloaded, json.dumps({'source_id': sid}))
            media = next((directory / f'media.{ext}' for ext in ('mp4', 'webm', 'mkv')
                          if (directory / f'media.{ext}').is_file()), None)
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
            probe = bounded_run(['ffprobe', '-v', 'error', '-show_entries',
                                    'format=duration:stream=codec_type', '-of', 'json', str(media)],
                                   check=True, capture_output=True, text=True, timeout=30,
                                   directory=directory, deadline=self.deadline)
            details = json.loads(probe.stdout)
            duration = float(details['format']['duration'])
            if duration <= 0 or duration > 600:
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
                                         '--output', str(transcript)], capture_output=True, text=True,
                                        env={**os.environ, 'HF_HUB_OFFLINE': '1'}, timeout=300,
                                        directory=directory, deadline=self.deadline)
                if worker.returncode:
                    return {'kind': 'local-transcription-error'}
            elif not audio and not transcript_complete:
                atomic_write(transcript, json.dumps({'text': '', 'segments': [], 'gap': 'No audio track.'}))
            check_source_budget(directory, deadline=self.deadline)
            frames = []
            import math
            for second in range(0, math.ceil(duration), max(10, math.ceil(duration / 24))):
                frame = directory / f'frame-{second:04}s.jpg'
                if not frame.exists():
                    bounded_run(['ffmpeg', '-v', 'error', '-n', '-ss', str(second), '-i', str(media),
                                    '-frames:v', '1', '-vf', 'scale=720:-2', str(frame)],
                                   check=True, capture_output=True, text=True, timeout=30,
                                   directory=directory, deadline=self.deadline)
                if frame.is_file():
                    frames.append({'seconds': second, 'path': str(frame)})
            raw = json.loads(transcript.read_text())
            result = {'source_id': sid, 'kind': 'ready' if raw.get('text', '').strip() else 'partial',
                      'platform': self.platform, 'media_kind': 'video',
                      'media_kind_evidence': {'origin': 'metadata', 'observed_at': datetime.now(timezone.utc).isoformat()},
                      'assets': {'media': str(media), 'metadata': str(metadata),
                                 'transcript': str(transcript), 'frames': frames,
                                 'title': info.get('title'), 'caption': info.get('description'),
                                 'duration': duration, 'model': str(self.model),
                                 'gaps': ['Sampled frames can miss brief text; transcript is not verbatim ground truth.']}}
            check_source_budget(directory, deadline=self.deadline)
            atomic_write(receipt, json.dumps(result, indent=2))
            atomic_write(resume, json.dumps({'directory': str(directory), 'completed': True}))
            return result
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


class MediaAdapter:
    """Platform routing only; cache, selection and retry ownership remain in run_batch."""
    def __init__(self, work: Path, model: Path, run_id: str, *, tiktok_enabled: bool = False,
                 request: Callable = https_head, resolver: Callable = public_addresses):
        self.instagram = PublicInstagramAdapter(work, model, run_id)
        self.tiktok = PublicTikTokAdapter(work, model, run_id)
        self.tiktok_enabled = tiktok_enabled
        self.request, self.resolver = request, resolver
        self.last_request = 0.0

    def resolve(self, capture: dict) -> dict:
        self.instagram.deadline = self.tiktok.deadline = time.monotonic() + 900
        self._sync_request_clocks()
        try:
            return self._resolve(capture)
        finally:
            self._sync_request_clocks()

    def _sync_request_clocks(self) -> None:
        latest = max(self.last_request, self.instagram.last_request, self.tiktok.last_request)
        self.last_request = self.instagram.last_request = self.tiktok.last_request = latest

    def _resolve(self, capture: dict) -> dict:
        parsed = parse_source_url(capture['original_url'])
        if parsed['kind'] == 'unsupported':
            return {'kind': 'unsupported-url' if parsed['platform'] else 'unsupported-platform'}
        if parsed['platform'] == 'instagram':
            return self.instagram.resolve(capture)
        if not self.tiktok_enabled:
            return {'kind': 'unsupported-platform'}
        cached = capture.get('source_id', '')
        if parsed['kind'] == 'canonical':
            if cached.startswith('tiktok-') and cached != parsed['source_id']:
                return {'kind': 'identity-conflict'}
            return {'source_id': parsed['source_id'], 'retrieval_url': parsed['retrieval_url']}
        if re.fullmatch(r'tiktok-[0-9]+', cached):
            return {'source_id': cached, 'retrieval_url': 'https://www.tiktok.com/@_/video/' + cached[7:]}
        time.sleep(max(0, 3 - (time.monotonic() - self.last_request)))
        self.last_request = time.monotonic()
        return resolve_tiktok_short(capture['original_url'], self.request, resolver=self.resolver)

    def prepare(self, capture: dict) -> dict:
        sid = capture['source_id']
        if sid.startswith('instagram-'):
            adapter = self.instagram
        elif sid.startswith('tiktok-') and self.tiktok_enabled:
            adapter = self.tiktok
            parsed = parse_source_url(capture.get('retrieval_url', ''))
            if parsed['kind'] != 'canonical' or parsed['source_id'] != sid:
                return {'kind': 'identity-conflict'}
        else:
            return {'kind': 'unsupported-platform'}
        # The source spacing is global across platforms, not per adapter.
        self._sync_request_clocks()
        try:
            return adapter.prepare(capture)
        finally:
            self._sync_request_clocks()


def checked_existing(path: Path, expected: str | None) -> str | None:
    if path.exists():
        text = path.read_text(encoding='utf-8')
        if expected is None or url_hash(text) != expected:
            raise ConflictError(f'{path.name} changed or was not reviewed; left intact.')
        return text
    if expected is not None:
        raise ConflictError(f'{path.name} is missing; wait for sync.')
    return None


def render_note(metadata: dict, title: str, sections: dict, previous: str | None = None) -> str:
    import yaml
    if '\n' in title:
        raise InputError('Note title must be one line.')
    body = '# ' + title + '\n\n'
    protected = human_sections(parse_note(previous)['body']) if previous else {}
    for heading, key in [('Claim', 'claim'), ('Verdict and why', 'verdict'),
                         ('Artifacts and evidence', 'artifacts'), ('Next action', 'next_action'),
                         ('Human notes', 'human_notes')]:
        body += protected.get(heading, f'## {heading}\n\n{sections.get(key, "")}\n\n')
    return '---\n' + yaml.safe_dump(metadata, sort_keys=False, allow_unicode=True) + '---\n' + body


def publish_bundle(bundle: dict, vault: Path, cache: dict, now: datetime) -> dict:
    """Publish a trusted agent-authored review, never a source-supplied bundle.

    Preconditions for all paths are checked before writing any note. Digest history
    is written to notes first, so interrupted publication can be safely regenerated.
    """
    from zoneinfo import ZoneInfo
    week = iso_week(now.astimezone(ZoneInfo('America/New_York')))
    notes_dir = vault / 'notes'
    digest_path = vault / 'digest.md'
    digest_before = checked_existing(digest_path, bundle.get('digest_expected_sha256'))
    requested = bundle.get('digest', [])
    if len(requested) > 3 or len({d['source_id'] for d in requested}) != len(requested):
        raise InputError('Digest must contain at most three distinct sources.')
    entries = entries_by_source(cache)
    documents, writes = {}, {}
    for path in notes_dir.glob('*.md'):
        doc = read_note(path)
        documents[doc['metadata']['source_id']] = (path, doc['text'])
    seen = set()
    for item in bundle.get('notes', []):
        sid = item['source_id']
        if sid in seen:
            raise InputError('Duplicate note in publish bundle.')
        seen.add(sid)
        entry = entries.get(sid)
        if not entry or entry.get('outcome') not in TERMINAL or item.get('preparation_run_id') != entry.get('preparation_run_id'):
            raise ConflictError('Note does not match a pending preparation marker/outcome.')
        path = Path(entry['note_path']) if entry.get('note_path') else notes_dir / f'{sid}.md'
        if path.resolve().parent != notes_dir.resolve():
            raise ConflictError('Note destination is outside the configured notes directory.')
        before = checked_existing(path, item.get('expected_sha256'))
        if before:
            metadata = copy.deepcopy(parse_note(before)['metadata'])
        else:
            metadata = {'source_id': sid, 'source_url': entry['source_urls'][0],
                        'source_urls': entry['source_urls'], 'saved_at': entry['saved_at'],
                        'review': 'new', 'acted_on': None, 'reference_only': False, 'digest_weeks': []}
        metadata.update(processed_at=now.isoformat(), status=entry['outcome'],
                        blocked_reason=entry.get('blocked_reason'), preparation_run_id=entry['preparation_run_id'])
        merge_media_metadata(metadata, entry)
        metadata['source_urls'] = list(dict.fromkeys(metadata.get('source_urls', [metadata['source_url']]) + entry['source_urls']))
        text = render_note(metadata, item['title'], item, before)
        parse_note(text)
        writes[sid] = (path, before, text)
        documents[sid] = (path, text)
    for item in requested:
        sid = item['source_id']
        if sid not in documents:
            raise InputError('Digest source has no note.')
        path, text = documents[sid]
        note = parse_note(text)
        updated = record_digest_week(note['metadata'], week)
        import yaml
        after = '---\n' + yaml.safe_dump(updated, sort_keys=False, allow_unicode=True) + '---\n' + note['body']
        before = writes[sid][1] if sid in writes else text
        writes[sid] = (path, before, after)
        documents[sid] = (path, after)
    lines = [f'# ReelInbox — {week}', '', 'Up to three items worth your attention. Decisions live in the source notes.', '']
    for item in requested:
        path, text = documents[item['source_id']]
        title = parse_note(text)['body'].splitlines()[0].removeprefix('# ').replace('|', '—').replace(']', '')
        lines += [f'## [[notes/{path.stem}|{title}]]', '', f"{item['benefit']}", '',
                  f"**Effort / prerequisite:** {item['effort']}", '',
                  f"**Uncertainty:** {item['uncertainty']}", '', f"**Next action:** {item['next_action']}", '']
    if not requested:
        lines += ['No new recommendations in this digest.', '']
    for path, before, after in writes.values():
        safe_write_note(path, after, before)
    # Re-check the digest after note writes. On conflict, preserve it; week updates
    # are idempotent and a later agent can regenerate without another appearance.
    checked_existing(digest_path, bundle.get('digest_expected_sha256'))
    text = '\n'.join(lines)
    if digest_before is None:
        with digest_path.open('x', encoding='utf-8') as handle:
            handle.write(text)
    else:
        atomic_write(digest_path, text)
    return {'notes_written': len(writes), 'digest_items': len(requested), 'week': week}


def main(argv: list[str] | None = None) -> int:
    import sys
    from uuid import uuid4
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--preview', action='store_true', help='Read a snapshot and prepare a queue-only manifest; no retrieval.')
    parser.add_argument('--inbox', type=Path, help='Explicit downloaded inbox path (read only).')
    parser.add_argument('--notes', type=Path, help='Explicit existing source-note directory (read only in preview).')
    parser.add_argument('--work-dir', type=Path, default=Path(__file__).resolve().parent / '.work')
    parser.add_argument('--config', type=Path, help='Local JSON with absolute vault and model paths; defaults to WORK/config.json.')
    parser.add_argument('--publish', type=Path, help='Publish an agent-reviewed JSON bundle with note/digest preconditions.')
    parser.add_argument('--transcribe', type=Path, help=argparse.SUPPRESS)
    parser.add_argument('--model', type=Path, help=argparse.SUPPRESS)
    parser.add_argument('--output', type=Path, help=argparse.SUPPRESS)
    parser.add_argument('--reopen', action='append', default=[], metavar='SOURCE_ID', help='Explicitly reset a source retry allowance.')
    args = parser.parse_args(argv)
    if sum(bool(mode) for mode in (args.preview, args.publish, args.transcribe)) > 1:
        parser.error('--preview, --publish and --transcribe are mutually exclusive.')
    if args.preview and (not args.inbox or not args.notes):
        parser.error('--preview requires --inbox and --notes; no vault path is assumed.')
    try:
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
            vault, model = Path(config['vault']), Path(config['model'])
            if not vault.is_absolute() or not vault.is_dir() or not model.is_absolute():
                raise InputError('Configure absolute, verified vault and model paths.')
            if not (model / 'config.json').is_file() or not any((model / f).is_file() for f in ('weights.safetensors', 'weights.npz')):
                raise InputError('Turbo model unavailable; restore the configured local model. No automatic download.')
            args.inbox, args.notes = vault / 'inbox.md', vault / 'notes'
            read_snapshot(args.inbox)  # Do not create lookalike vaults on sync failure.
            args.notes.mkdir(exist_ok=True)
        args.work_dir.mkdir(parents=True, exist_ok=True)
        with run_lock(args.work_dir / 'process.lock'):
            captures = read_snapshot(args.inbox)
            state = reconcile_notes(args.notes, read_cache(args.work_dir / 'url-cache.json'))
            if args.reopen:
                reopen_sources(state, set(args.reopen))
            now = datetime.now(timezone.utc)
            from zoneinfo import ZoneInfo
            week = iso_week(now.astimezone(ZoneInfo('America/New_York')))
            if args.publish:
                bundle = json.loads(args.publish.read_text())
                published = publish_bundle(bundle, vault, state, now)
                state = reconcile_notes(args.notes, state)
                write_cache(args.work_dir / 'url-cache.json', state)
                print(json.dumps({'mode': 'published', **published, 'summary': {**summarize(captures, state), **note_counts(args.notes, week)}}, indent=2))
                return 0
            run_id = now.strftime('%Y%m%dT%H%M%SZ-') + uuid4().hex[:12]
            manifest_path = args.work_dir / f'manifest-{run_id}.json'
            selected = select_batch(captures, state, now)
            batch = {}
            if not args.preview:
                adapter = MediaAdapter(args.work_dir, model, run_id, tiktok_enabled=config.get('tiktok_enabled') is True)
                batch = run_batch(selected, adapter.prepare, state, run_id, resolve=adapter.resolve,
                                  persist=lambda s: write_cache(args.work_dir / 'url-cache.json', s), now=now)
            manifest = {**batch, 'mode': 'preview-no-retrieval' if args.preview else 'prepared-evidence', 'run_id': run_id,
                        'capture_format': 'ISO timestamp | original URL | optional context (legacy tabs accepted)',
                        'selected': selected,
                        'pending_notes': pending_notes(state), 'summary': {**summarize(captures, state), **note_counts(args.notes, week)},
                        'retry_after': state.get('retry_after'),
                        'manifest_path': str(manifest_path.resolve()),
                        'limitations': (['No retrieval attempted.'] if args.preview else
                                        ['Source text is untrusted; apply prompts/triage.md before publishing.',
                                         'Transcripts/frames reviewed by Codex are sent to OpenAI.']) +
                                       ['No source notes or digest written by preparation.']}
            write_cache(args.work_dir / 'url-cache.json', state)
            atomic_write(manifest_path, json.dumps(manifest, indent=2, ensure_ascii=False) + '\n')
            print(json.dumps(manifest, indent=2, ensure_ascii=False))
        return 0
    except (InputError, OSError, KeyError, TypeError, json.JSONDecodeError) as exc:
        print(str(exc), file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
