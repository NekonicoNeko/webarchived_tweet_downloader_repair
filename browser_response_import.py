#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Import already-captured X GraphQL Response JSON into a WTD archive.

Placed next to the *repaired* download_archive.py; run from its directory.
No X Developer API requests are made by default. Opt in with
--post-repair-use-x-api to allow optional X API lookups for both quotes and replies.
Stages ③ and ⑥ use supplied Response/local content; ⑦ and ⑧ use Wayback
and optional X API for new snapshots only, never look up local JSON.
Media and HTML generation delegate to WTD's existing implementation.

    python "browser_response_import.py" USER response.txt
    python "browser_response_import.py" USER responses/
    python "browser_response_import.py" USER media_import "media_import.txt"
    python "browser_response_import.py" scan USER response.txt
    python "browser_response_import.py" USER a.txt b.json --json-only
    python "browser_response_import.py" USER response.txt --restore-historical-profile
    python "browser_response_import.py" USER response.json --exclude-ids 1234567890123456789 2345678901234567890
    python "browser_response_import.py" USER response.json --exclude-ids "excluded_ids.txt"
    python "browser_response_import.py" USER TweetDetail_1234567890123456789_2026-12-05.json --tweetdetail-target-only

Default is FULL IMPORT: write missing snapshots, fetch original media URLs,
automatically repair quote/reply JSON context, then download media and rebuild
the WTD HTML bundle (five archive views + index).
Explicit `scan` or `--scan` is read-only. `--json-only` intentionally skips
media download and HTML generation, and skip the new online quote/reply repair.

Save the target account's captured posts as independent WTD snapshots.
Independently archive ALL captured descendant replies in a verified target
conversation, at any depth, unless that specific reply has received a verified
reply from the target. Such answered replies stay as reply-chain context.
Preserve actual authors, parent IDs and all other descendant branches.
Where a verified target-authored root is captured, also include replies with the
same conversation_id even if an intermediate parent was not loaded in the input.
When no target-authored tweet was captured, verified local target-authored
roots OR replies may anchor their actual descendants: the local primary tweet
ID, numeric author identity and conversation ID must match the Response edge.
No other archive is read; local content is not modified by anchor verification.
Unrelated conversations and embedded quote cards are never bulk-imported.
This script cannot discover replies absent from the supplied network Responses.
Original response files are neither changed nor removed.
--tweetdetail-target-only (opt-in): accept only the explicitly captured focal
TweetDetail tweet per input file (verified against TweetDetail_ID filename),
never independently archive side-loaded ancestors, siblings or other replies.
Genuine captured ancestors may still be used as context IN that focal tweet;
only focal bodies may repair other existing local reply/quote JSONs. Unknown
or inconsistent filename IDs are refused, not guessed from timeline order.
2026 x-web TweetDetail/Relay fields are normalized on copies before legacy
integrity checks. A malformed/inconsistent media or reply record is rejected;
no existing WTD snapshot is overwritten. Historical profile restoration remains
opt-in and is restricted to the verified numeric target author ID.
Response profile data is preserved by default. A matching numeric target
ID with a different Response username requires explicit interactive second
confirmation before importing (scan only reports the warning).
--restore-historical-profile explicitly enables historical target-account profile restoration using
existing local WTD JSON, regardless of whether each valid snapshot came
from Wayback or browser Response import; also restore target-ID @mention display
names by each tweet publication time. Identity checks use numeric IDs.
Console diagnostics are concise Chinese summaries grouped by missing ancestor
or unverifiable root. Missing ancestors are checked against real, valid local
WTD primary JSON before any warning is issued. Only affected source response FILENAMES are displayed,
without full Windows paths or per-tweet field dumps. All relationships and
source paths remain preserved internally. Local parent JSON may enrich new imports.
Before saving new snapshots, prepare verified existing JSON reply/quote repairs
from this Response; commit those repairs during the JSON save phase, not online.
--exclude-ids excludes those IDs from ALL new data processing: no standalone
snapshots, no newly embedded reply/quote content, no post-import recovery of
those IDs. Previously saved files are never deleted by this option.
A captured tweet matching a pre-existing local reply/quote reference is
accepted as context in normal import, without creating a standalone snapshot.
Full import auto-runs Wayback/optional X API quote + reply repairs on newly added
snapshots only, before media and HTML. --no-post-repair disables the online
stages; scan/--json-only never trigger them.
Requires the integrated quote-repair patch inside download_archive.py; no extra module.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict, deque
from bisect import bisect_right
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sys
import tempfile
from typing import Any

USER_RE = re.compile(r"^[A-Za-z0-9_]{1,15}$")
ID_RE = re.compile(r"^\d{5,25}$")  # Tweet / conversation / media IDs only.
USER_ID_RE = re.compile(r"^\d{1,25}$")  # Early Twitter accounts may have 1-4 digit IDs.
FILE_SUFFIXES = {'.json', '.txt'}


class ImportErrorSafe(RuntimeError):
    pass


def string(value: Any) -> str:
    return value if isinstance(value, str) else str(value) if value is not None else ''


def obj(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def sequence(value: Any) -> list:
    return value if isinstance(value, list) else []


def valid_id(value: Any) -> str:
    value = string(value).strip()
    return value if ID_RE.fullmatch(value) else ''


def valid_user_id(value: Any) -> str:
    """Validate numeric user IDs independently of modern tweet Snowflake IDs."""
    value = string(value).strip()
    return value if USER_ID_RE.fullmatch(value) and int(value) > 0 else ''


def parse_excluded_ids(groups: list[list[str]] | None) -> set[str]:
    """Parse --exclude-ids values: direct IDs, comma lists, and UTF-8 TXT paths.

    TXT lines may contain one or more IDs separated by spaces or commas;
    blank lines and # comments are ignored. Read everything before import.
    """
    excluded: set[str] = set()

    def add_tokens(text: str, source: str) -> None:
        for token in re.split(r'[\s,]+', text.strip()):
            if not token:
                continue
            if not ID_RE.fullmatch(token):
                raise ValueError(f'--exclude-ids 中存在无效推文 ID：{token!r}（{source}）')
            excluded.add(token)

    for group in groups or []:
        for item in group:
            # Detect TXT *before* splitting comma-separated direct IDs so
            # paths can include spaces or commas when quoted by the shell.
            if Path(item).suffix.lower() == '.txt':
                path = Path(item).expanduser()
                try:
                    content = path.read_text(encoding='utf-8-sig')
                except (OSError, UnicodeError) as exc:
                    raise ValueError(f'无法读取 --exclude-ids TXT 文件 {str(path)!r}：{exc}') from exc
                for line_number, line in enumerate(content.splitlines(), 1):
                    content_line = line.split('#', 1)[0]
                    add_tokens(content_line, f'{path} 第 {line_number} 行')
            else:
                add_tokens(item, '命令行')
    return excluded


def iso_date(text: Any) -> str:
    value = string(text).strip()
    if not value:
        return ''
    try:
        if re.match(r'^\d{4}-\d{2}-\d{2}T', value):
            parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
        else:
            parsed = datetime.strptime(value, '%a %b %d %H:%M:%S %z %Y')
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')
    except ValueError:
        return ''


def user_result(tweet: dict) -> dict:
    return obj(obj(obj(tweet.get('core')).get('user_results')).get('result'))


def user_id(tweet: dict) -> str:
    legacy = obj(tweet.get('legacy'))
    profile = user_result(tweet)
    return valid_user_id(legacy.get('user_id_str') or profile.get('rest_id'))


def user_name(tweet: dict) -> str:
    return string(obj(user_result(tweet).get('core')).get('screen_name')).strip()


def tweet_id(tweet: dict) -> str:
    return valid_id(tweet.get('rest_id') or obj(tweet.get('legacy')).get('id_str'))


def author_integrity_issue(tweet: dict) -> str:
    """Reject conflicting author and tweet identities instead of trusting one field."""
    if obj(tweet).get('_xweb_import_errors'):
        return 'x-web fields conflict: ' + '; '.join(tweet['_xweb_import_errors'])
    legacy = obj(tweet.get('legacy'))
    profile = user_result(tweet)
    legacy_user = valid_user_id(legacy.get('user_id_str'))
    profile_user = valid_user_id(profile.get('rest_id'))
    raw_user = string(legacy.get('user_id_str')).strip()
    raw_profile = string(profile.get('rest_id')).strip()
    raw_tweet_id = string(legacy.get('id_str')).strip()
    outer_tweet_id = string(tweet.get('rest_id')).strip()
    if raw_user and not legacy_user:
        return 'malformed legacy.user_id_str'
    if raw_profile and not profile_user:
        return 'malformed core.user_results.result.rest_id'
    if legacy_user and profile_user and legacy_user != profile_user:
        return f'author ID mismatch (legacy={legacy_user}, profile={profile_user})'
    if raw_tweet_id and outer_tweet_id and raw_tweet_id != outer_tweet_id:
        return 'tweet ID mismatch between rest_id and legacy.id_str'
    if not user_id(tweet) or not user_name(tweet):
        return 'missing author ID or username'
    return ''


def tweet_signature(tweet: dict) -> tuple:
    """Duplicate tweet IDs must agree on relationships, not merely their text."""
    legacy = obj(tweet.get('legacy'))
    media = sequence(obj(legacy.get('extended_entities')).get('media')) or sequence(obj(legacy.get('entities')).get('media'))
    note = obj(obj(obj(tweet.get('note_tweet')).get('note_tweet_results')).get('result'))
    # A screen name/profile can change between captures of the SAME tweet.
    # The numeric author ID and reply graph, not the screen name, define identity.
    return (user_id(tweet),
            string(legacy.get('created_at')), string(legacy.get('full_text')),
            string(note.get('text')),
            string(legacy.get('conversation_id_str')),
            string(legacy.get('in_reply_to_status_id_str')),
            string(legacy.get('in_reply_to_user_id_str')),
            string(legacy.get('quoted_status_id_str')),
            tuple(string(obj(m).get('media_key')) for m in media))


def _signature_conflict_details(old: dict, new: dict) -> str:
    """Explain differing fields without dumping potentially private tweet text.

    This is diagnostics only; do not weaken duplicate identity validation.
    """
    labels = ('作者 ID', '发布时间', '正文', '长文正文', '会话 ID',
              '上级推文 ID', '上级作者 ID', '引用推文 ID', '媒体 ID 列表')
    old_sig, new_sig = tweet_signature(old), tweet_signature(new)
    parts = []
    for label, left, right in zip(labels, old_sig, new_sig):
        if left == right:
            continue
        if label in ('正文', '长文正文'):
            parts.append(f'{label}不同（文本长度 {len(left)} / {len(right)}）')
        else:
            parts.append(f'{label}不同（先前={left!r}；当前={right!r}）')
    return '；'.join(parts) if parts else '签名不同，但未能确定字段'


def reply_integrity_issue(tweet: dict, all_posts: dict[str, dict]) -> str:
    """Check known graph edges; missing parents are handled as incomplete, not invented."""
    tid = tweet_id(tweet)
    legacy = obj(tweet.get('legacy'))
    parent_raw = string(legacy.get('in_reply_to_status_id_str')).strip()
    parent_id = valid_id(parent_raw)
    conv_raw = string(legacy.get('conversation_id_str')).strip()
    conv_id = valid_id(conv_raw)
    if parent_raw and not parent_id:
        return 'malformed in_reply_to_status_id_str'
    if conv_raw and not conv_id:
        return 'malformed conversation_id_str'
    if parent_id and not conv_id:
        return 'reply has no valid conversation_id_str'
    if not parent_id and conv_id and conv_id != tid:
        return 'non-root conversation_id but missing parent ID'
    if parent_id == tid:
        return 'self-referential reply parent'
    if parent_id and conv_id == tid:
        return 'reply points to itself as conversation root'
    parent_author_raw = string(legacy.get('in_reply_to_user_id_str')).strip()
    parent_author_id = valid_user_id(parent_author_raw)
    if parent_author_raw and not parent_author_id:
        return 'malformed in_reply_to_user_id_str'
    seen = {tid}
    current = tweet
    for _ in range(256):
        l = obj(current.get('legacy'))
        parent_id = valid_id(l.get('in_reply_to_status_id_str'))
        if not parent_id:
            return ''
        if parent_id in seen:
            return 'cycle in captured reply ancestry'
        seen.add(parent_id)
        parent = all_posts.get(parent_id)
        if parent is None:
            return ''  # Uncaptured ancestor is not proof of a bad relationship.
        parent_legacy = obj(parent.get('legacy'))
        expected_author = valid_user_id(l.get('in_reply_to_user_id_str'))
        if expected_author and expected_author != user_id(parent):
            return f'parent author ID mismatch for {parent_id}'
        child_conv = valid_id(l.get('conversation_id_str'))
        parent_conv = valid_id(parent_legacy.get('conversation_id_str'))
        if child_conv and parent_conv and child_conv != parent_conv:
            return f'conversation ID mismatch with parent {parent_id}'
        current = parent
    return 'reply ancestry exceeds safe depth (256)'


def available_reply_ancestors(tweet: dict, all_posts: dict[str, dict]) -> tuple[int, str]:
    """Return number of captured ancestor records and first uncaptured parent ID."""
    found = 0
    current = tweet
    seen = {tweet_id(tweet)}
    for _ in range(256):
        parent_id = valid_id(obj(current.get('legacy')).get('in_reply_to_status_id_str'))
        if not parent_id or parent_id in seen:
            return found, ''
        parent = all_posts.get(parent_id)
        if not parent:
            return found, parent_id
        found += 1
        seen.add(parent_id)
        current = parent
    return found, ''


# >>> XWEB_TWEETDETAIL_COMPAT_V2 >>>
# Normalize X's 2026 x-web/Relay Tweet objects into the legacy GraphQL field
# layout expected by the existing, otherwise unchanged WTD Response importer.
# Source JSON files and original Tweet objects are never mutated.
import html as _xweb_html


def _xweb_valid_offset(raw_text: str, value):
    """Translate x-web Unicode positions into *decoded* legacy UTF-16 offsets.

    New x-web entity positions in the supplied samples count Python/Unicode
    code points, while the older GraphQL entities use UTF-16 code units.
    Decode HTML entities BEFORE computing the resulting offsets: for example
    '&amp;' becomes '&', and a preceding emoji consumes two UTF-16 units.
    """
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        return None
    if value > len(raw_text):
        return None
    prefix = _xweb_html.unescape(raw_text[:value])
    return len(prefix.encode('utf-16-le')) // 2


def _xweb_entity_with_legacy_offsets(source, raw_text: str):
    entry = deepcopy(source)
    indices = entry.get('indices')
    if isinstance(indices, list) and len(indices) == 2:
        begin = _xweb_valid_offset(raw_text, indices[0])
        end = _xweb_valid_offset(raw_text, indices[1])
        if begin is None or end is None or end < begin:
            # Invalid entity offsets cannot be silently 'fixed'. Retain text
            # but drop only the suspect entity metadata.
            return None
        entry['indices'] = [begin, end]
    return entry


def _xweb_id_field(value):
    return valid_id(value)


def normalize_xweb_tweet(tweet: dict, _depth: int = 0) -> dict:
    """Copy and normalize a new X Relay Tweet; keep old GraphQL Tweet intact.

    Leaves all old import/selection/archiving functions untouched by filling
    only the missing legacy fields from newer fields. Explicit contradictions
    are marked for the importer's author/relationship integrity validation.
    """
    if not isinstance(tweet, dict):
        return tweet
    details = obj(tweet.get('details'))
    media2 = sequence(tweet.get('media_entities2'))
    has_new_fields = ('created_at_ms' in details or 'full_text' in details or
                      bool(media2) or bool(tweet.get('reply_to_results')) or
                      bool(tweet.get('quoted_tweet_results')))
    if not has_new_fields:
        return tweet
    result = deepcopy(tweet)
    legacy = obj(result.get('legacy'))
    if not isinstance(result.get('legacy'), dict):
        legacy = {}
        result['legacy'] = legacy
    errors = []
    tid = tweet_id(result)

    created_ms = details.get('created_at_ms')
    if created_ms is not None:
        try:
            if isinstance(created_ms, bool) or not isinstance(created_ms, (int, str)):
                raise ValueError('invalid millisecond timestamp type')
            stamp = int(created_ms)
            if stamp < 1_000_000_000_000 or stamp >= 10_000_000_000_000:
                raise ValueError('timestamp outside expected millisecond range')
            modern_time = datetime.fromtimestamp(stamp / 1000, timezone.utc)
            if legacy.get('created_at'):
                old_time = iso_date(legacy['created_at'])
                if not old_time or old_time != modern_time.isoformat(timespec='seconds').replace('+00:00', 'Z'):
                    errors.append('legacy and details created_at disagree')
            else:
                legacy['created_at'] = modern_time.isoformat(timespec='seconds')
        except (ValueError, OverflowError, TypeError, OSError):
            errors.append('created_at_ms is invalid')

    raw_text = string(details.get('full_text')) if 'full_text' in details else string(legacy.get('full_text'))
    if 'full_text' in details and not legacy.get('full_text'):
        legacy['full_text'] = _xweb_html.unescape(raw_text)
    elif 'full_text' in details and string(legacy.get('full_text')) == raw_text:
        legacy['full_text'] = _xweb_html.unescape(raw_text)
    elif 'full_text' in details and _xweb_html.unescape(raw_text) != string(legacy.get('full_text')):
        errors.append('legacy and details full_text disagree')

    # New Relay profiles expose is_blue_verified rather than verified.
    # Only fill the legacy boolean when an explicit existing value is absent.
    profile = user_result(result)
    verification = obj(profile.get('verification'))
    if ('verified' not in verification and
            isinstance(verification.get('is_blue_verified'), bool)):
        verification['verified'] = verification['is_blue_verified']

    counts = obj(result.get('counts'))
    for modern, old in (('retweet_count', 'retweet_count'),
                        ('reply_count', 'reply_count'),
                        ('favorite_count', 'favorite_count'),
                        ('quote_count', 'quote_count'),
                        ('bookmark_count', 'bookmark_count')):
        if old not in legacy and modern in counts:
            legacy[old] = counts[modern]

    raw_parent = obj(result.get('reply_to_results')).get('rest_id')
    parent_id = _xweb_id_field(raw_parent)
    if raw_parent is not None and not parent_id:
        errors.append('reply_to_results.rest_id is invalid')
    old_parent = _xweb_id_field(legacy.get('in_reply_to_status_id_str'))
    if parent_id:
        if old_parent and old_parent != parent_id:
            errors.append('reply parent ID conflict')
        elif not old_parent:
            legacy['in_reply_to_status_id_str'] = parent_id
    raw_parent_author = obj(result.get('reply_to_user_results')).get('rest_id')
    parent_author = valid_user_id(raw_parent_author)
    if raw_parent_author is not None and not parent_author:
        errors.append('reply_to_user_results.rest_id is invalid')
    old_parent_author = valid_user_id(legacy.get('in_reply_to_user_id_str'))
    if parent_author:
        if old_parent_author and old_parent_author != parent_author:
            errors.append('reply parent author ID conflict')
        elif not old_parent_author:
            legacy['in_reply_to_user_id_str'] = parent_author
    if not legacy.get('conversation_id_str') and not parent_id and tid:
        # Only a tweet WITHOUT a known parent can serve as its own root.
        legacy['conversation_id_str'] = tid

    quote = obj(result.get('quoted_tweet_results'))
    quote_id = _xweb_id_field(quote.get('rest_id'))
    if quote.get('rest_id') is not None and not quote_id:
        errors.append('quoted_tweet_results.rest_id is invalid')
    quote_obj = obj(quote.get('result'))
    if quote_obj and _depth < 8:
        quote_obj = normalize_xweb_tweet(quote_obj, _depth + 1)
        if tweet_id(quote_obj):
            if quote_id and quote_id != tweet_id(quote_obj):
                errors.append('quoted_tweet_results wrapper and result IDs differ')
            elif quote_obj.get('_xweb_import_errors'):
                errors.append('quoted tweet metadata invalid')
            else:
                result['quoted_status_result'] = {'result': quote_obj}
                quote_id = quote_id or tweet_id(quote_obj)
    if not quote_id:
        permalink = obj(legacy.get('quoted_status_permalink'))
        match = re.search(r'/status/(\d{5,25})(?:\b|/|$)',
                          string(permalink.get('expanded')))
        if match:
            quote_id = match.group(1)
    old_quote = _xweb_id_field(legacy.get('quoted_status_id_str'))
    if quote_id:
        if old_quote and old_quote != quote_id:
            errors.append('quoted ID conflict')
        elif not old_quote:
            legacy['quoted_status_id_str'] = quote_id

    legacy_entities = obj(legacy.get('entities'))
    if not legacy_entities:
        legacy_entities = {}
        legacy['entities'] = legacy_entities
    if 'full_text' in details:
        # New indices are Unicode code-point offsets; the legacy importer
        # converts UTF-16 offsets back to Unicode positions later.
        sources = (
            ('urls', sequence(result.get('url_entities'))),
            ('user_mentions', sequence(result.get('mention_entities'))),
            ('hashtags', sequence(details.get('hashtag_entities'))),
            ('symbols', sequence(details.get('cashtag_entities'))),
        )
        for field, items in sources:
            if items and not sequence(legacy_entities.get(field)):
                mapped = []
                for e in items:
                    if isinstance(e, dict):
                        converted = _xweb_entity_with_legacy_offsets(e, raw_text)
                        if converted is not None:
                            mapped.append(converted)
                if mapped:
                    legacy_entities[field] = mapped

    if media2:
        converted_media = []
        kinds = {'photo': '3', 'video': '7', 'animated_gif': '13'}
        for m in media2:
            if not isinstance(m, dict) or m.get('type') not in kinds:
                errors.append('x-web media has unsupported type')
                continue
            kind = m['type']
            mid = _xweb_id_field(m.get('id_str'))
            key = string(m.get('media_key')).strip()
            if not key and mid:
                key = kinds[kind] + '_' + mid
            if not key:
                errors.append('media lacks a stable media key/id')
                continue
            if key.split('_', 1)[0] not in (('3',) if kind == 'photo' else ('7', '13', '16')):
                errors.append('media key has unknown type prefix')
                continue
            media = deepcopy(m)
            media['media_key'] = key
            if not string(media.get('media_url_https') or media.get('media_url')):
                errors.append('x-web media has no image/thumbnail URL')
            if kind in ('video', 'animated_gif'):
                variants = sequence(obj(media.get('video_info')).get('variants'))
                if not any(obj(v).get('content_type') == 'video/mp4' and obj(v).get('url') for v in variants):
                    errors.append('x-web video/GIF has no downloadable MP4 variant')
            if isinstance(media.get('indices'), list):
                off = _xweb_entity_with_legacy_offsets(media, raw_text)
                if off is not None:
                    media = off
            converted_media.append(media)
        if converted_media:
            old_media = sequence(obj(legacy.get('extended_entities')).get('media'))
            if old_media and all(obj(m).get('media_key') for m in old_media):
                if {string(obj(m).get('media_key')) for m in old_media} != {m['media_key'] for m in converted_media}:
                    errors.append('legacy and media_entities2 media keys disagree')
            else:
                legacy['extended_entities'] = {'media': converted_media}
            # Modern legacy.entities.media contains only expanded_url, not
            # the full media record. Extended entities remain authoritative.
            if not sequence(legacy_entities.get('media')):
                legacy_entities['media'] = deepcopy(converted_media)
        elif any(obj(m).get('type') in kinds for m in media2):
            errors.append('unusable x-web media_entities2')

    if errors:
        result['_xweb_import_errors'] = errors
    return result
# <<< XWEB_TWEETDETAIL_COMPAT_V2 <<<

def iter_timeline_results(node: Any):
    """Traverse TimelineTimelineItem and TimelineTimelineModule items, not quoted objects."""
    if isinstance(node, list):
        for sub in node:
            yield from iter_timeline_results(sub)
    elif isinstance(node, dict):
        tweet_results = obj(node.get('tweet_results'))
        if tweet_results:
            candidate = obj(tweet_results.get('result'))
            # Some TweetDetail timeline entries wrap the real Tweet in
            # TweetWithVisibilityResults.tweet (e.g. restricted reply settings).
            # Unwrap only this known wrapper; embedded quotes stay context-only.
            if candidate.get('__typename') == 'TweetWithVisibilityResults':
                candidate = obj(candidate.get('tweet'))
            if tweet_id(candidate) and (obj(candidate.get('legacy')) or obj(candidate.get('details'))):
                yield normalize_xweb_tweet(candidate)
            # Tweet wrapper is a leaf: quoted_status_result is context only.
            return
        for value in node.values():
            if isinstance(value, (dict, list)):
                yield from iter_timeline_results(value)


def choose_conversation_posts(
    mains: dict[str, dict], target: str, confirmed_user_id: str,
    local_roots: dict[str, str] | None = None,
    local_reply_anchors: dict[str, str] | None = None,
) -> tuple[dict[str, dict], dict[str, str], Counter]:
    """Mirror precision mode 2's independent descendant snapshots, offline.

    Starting points are target-authored posts in captured timeline entries.
    Follow *actual* reply-parent IDs to reach every loaded descendant, including
    replies by other authors. In a conversation whose target-authored root is
    present, a missing intermediate parent does not hide later replies: accept
    the tweet's explicit conversation root while retaining its missing parent ID.

    A validated local target-authored root or ordinary reply may be a starting
    point even when the target's tweet is absent from the Responses. A local
    reply anchor carries its validated conversation ID; only captured tweets
    explicitly replying to that anchor in the SAME conversation can follow it.
    A reference or @mention of the target elsewhere is never sufficient.
    Quoted status cards are not independent conversation entries.
    """
    seeds = {
        tid for tid, tweet in mains.items()
        if user_id(tweet) == confirmed_user_id
    }
    roots = {
        tid for tid in seeds
        if not valid_id(obj(mains[tid].get('legacy')).get('in_reply_to_status_id_str'))
        and valid_id(obj(mains[tid].get('legacy')).get('conversation_id_str')) == tid
    }
    # Only roots with a verified local primary snapshot are trusted. These are
    # *not* fabricated response tweets and remain untouched on disk.
    roots.update(local_roots or {})
    children: dict[str, list[str]] = defaultdict(list)
    for tid, tweet in mains.items():
        parent_id = valid_id(obj(tweet.get('legacy')).get('in_reply_to_status_id_str'))
        if parent_id:
            children[parent_id].append(tid)

    selected: dict[str, dict] = {tid: mains[tid] for tid in seeds}
    roles: dict[str, str] = {tid: 'target_author' for tid in seeds}
    # Verified local roots and replies can be absent from the Responses.
    # Root IDs are their own conversation ID, while a local *reply* can be
    # anchored only with its independently verified conversation ID.
    local_reply_anchors = local_reply_anchors or {}
    local_start_ids = set(local_roots or {}) | set(local_reply_anchors)
    todo = deque(sorted(seeds | local_start_ids, key=int))
    while todo:
        parent_id = todo.popleft()
        parent = mains.get(parent_id)
        parent_conversation = (valid_id(obj(parent.get('legacy')).get('conversation_id_str'))
                               if parent is not None else
                               parent_id if parent_id in (local_roots or {}) else
                               local_reply_anchors.get(parent_id, ''))
        for tid in children.get(parent_id, []):
            if tid in selected:
                continue
            child = mains[tid]
            child_conversation = valid_id(obj(child.get('legacy')).get('conversation_id_str'))
            # Do not select across contradictory or unknown conversation roots.
            if not parent_conversation or child_conversation != parent_conversation:
                continue
            # A local target-authored parent is evidence only when the child's
            # explicit parent-author ID does not contradict the verified local
            # author's numeric identity. Mentions/usernames are never evidence.
            if parent_id in local_reply_anchors:
                claimed_author = valid_user_id(obj(child.get('legacy')).get('in_reply_to_user_id_str'))
                if claimed_author and claimed_author != confirmed_user_id:
                    continue
            selected[tid] = child
            roles[tid] = 'descendant_reply'
            todo.append(tid)

    # A cursor/pagination gap may omit intermediate replies. For known roots,
    # conversation_id ties the child to a target-authored conversation, even if
    # the direct parent was not present. Never invent that missing parent.
    for tid, tweet in mains.items():
        if tid in selected:
            continue
        legacy = obj(tweet.get('legacy'))
        parent_id = valid_id(legacy.get('in_reply_to_status_id_str'))
        conversation_id = valid_id(legacy.get('conversation_id_str'))
        if parent_id and conversation_id in roots:
            selected[tid] = tweet
            roles[tid] = ('local_root_reply' if conversation_id in (local_roots or {})
                          else 'confirmed_root_reply')

    counts = Counter(roles.values())
    counts['unrelated_timeline_posts'] = len(mains) - len(selected)
    return selected, roles, counts


def classify_context_only_foreign_replies(core, selected: dict[str, dict],
                                          target_author_id: str,
                                          existing: dict[str, Path],
                                          candidates: list,
                                          pending_updates: dict
                                          ) -> tuple[set[str], dict[str, str]]:
    """Suppress foreign descendants ALREADY EMBEDDED in target reply ancestry.

    A target reply to C covers C AND all consecutive actual ancestors (B, ...)
    present in that target-authored independent JSON. Do not infer coverage
    from the mere existence of a reply edge or a conversation ID. D, a child
    of C not on the target's ancestry path, remains independently eligible.

    Examine both ③'s validated new target snapshots and ⑥'s prepared existing
    target JSON. Never suppress a foreign candidate on the strength of a
    target snapshot that failed conversion or an unverified/missing ancestor.
    """
    embedded_in_target: set[str] = set()
    for tid, payload, _ts, url, _dest, *_ in candidates:
        if valid_user_id(obj(payload.get('data')).get('author_id')) != target_author_id:
            continue
        if valid_id(obj(payload.get('data')).get('id')) != tid:
            continue
        embedded_in_target.update(_reply_stage_real_ancestor_ids(core, payload, url))

    for path in sorted(set(existing.values())):
        payload = (pending_updates[path][1] if path in pending_updates
                   else core.load_snapshot_json(path))
        identity = (_primary_reply_identity(core, payload, path)
                    if isinstance(payload, dict) else None)
        if not identity:
            continue
        tid, _parent_id, _timestamp, url = identity
        primary = core.find_primary_tweet_node(payload, url)
        if not isinstance(primary, dict):
            continue
        if valid_user_id(core._extract_metadata_from_node(primary).get('author_id')) != target_author_id:
            continue
        embedded_in_target.update(_reply_stage_real_ancestor_ids(core, payload, url))

    # Only NEW foreign independent candidates are suppressed. Existing
    # standalone JSON remain untouched; removing them is never implicit.
    ids = {tid for tid, *_ in candidates
           if tid in embedded_in_target and tid in selected
           and user_id(selected[tid]) != target_author_id}
    return ids, {tid: '已完整嵌入目标账号回复链' for tid in ids}


# --- Read-only archive accounting: locally saved body vs planned new embedding ---
def _report_embedded_body_ids(core, payload: dict, original_url: str,
                              relevant_ids: set[str]) -> set[str]:
    """Real embedded tweet content (includes + verified reply-chain cache).

    A referenced_tweets ID, conversation_id, tombstone or user mention does NOT
    demonstrate that a complete embedded body exists.
    """
    found: set[str] = set()
    for item in sequence(obj(payload.get('includes')).get('tweets')):
        node = obj(item)
        tid = valid_id(node.get('id'))
        if tid not in relevant_ids or not valid_user_id(node.get('author_id')):
            continue
        if not string(node.get('created_at')).strip():
            continue
        has_text = isinstance(node.get('text'), str) and bool(node['text'].strip())
        has_media = bool(sequence(obj(node.get('attachments')).get('media_keys')))
        if has_text or has_media:
            found.add(tid)
    # The reply-chain cache may contain a real grandparent that is absent from
    # includes.tweets. Only count bodies on this primary's verified ancestry.
    found.update(_reply_stage_real_ancestor_ids(core, payload, original_url) & relevant_ids)
    return found


def _report_add_conversation_node(core, node: dict,
                                   edges: dict[str, set[str]],
                                   target_seeds: set[str], target_author_id: str,
                                   *, response: bool = False) -> None:
    """Build undirected reply/conversation membership; not an import selector.

    Edges represent explicit reply IDs or a shared conversation root, NEVER
    usernames, mentions, quoted cards or local filename coincidences.
    """
    if not isinstance(node, dict):
        return
    if response:
        legacy = obj(node.get('legacy'))
        tid = tweet_id(node)
        author = user_id(node)
        parent = valid_id(legacy.get('in_reply_to_status_id_str'))
        root = valid_id(legacy.get('conversation_id_str'))
    else:
        try:
            meta = obj(core._extract_metadata_from_node(node))
        except Exception:
            return
        tid = valid_id(meta.get('tweet_id') or node.get('id'))
        author = valid_user_id(meta.get('author_id') or node.get('author_id'))
        parent = valid_id(meta.get('in_reply_to_status_id') or node.get('in_reply_to_status_id'))
        if not parent:
            try:
                parents = core._get_referenced_tweet_ids(node, 'replied_to')
            except Exception:
                parents = []
            parent = valid_id(parents[0]) if parents else ''
        root = valid_id(meta.get('conversation_id') or node.get('conversation_id'))
    if not tid:
        return
    edges.setdefault(tid, set())
    if author == target_author_id:
        target_seeds.add(tid)
    for relation in (parent, root):
        if relation and relation != tid:
            edges[tid].add(relation)
            edges.setdefault(relation, set()).add(tid)


def _report_conversation_membership(edges: dict[str, set[str]],
                                     target_seeds: set[str]) -> set[str]:
    """All nodes in conversation components with any proven target author."""
    seen = set(target_seeds)
    pending = deque(target_seeds)
    while pending:
        node = pending.popleft()
        for other in edges.get(node, ()):
            if other not in seen:
                seen.add(other)
                pending.append(other)
    return seen


def _report_local_archive_state(core, existing: dict[str, Path],
                                 timeline_ids: set[str],
                                 edges: dict[str, set[str]],
                                 target_seeds: set[str], target_author_id: str,
                                 ) -> set[str]:
    """Inspect the real local JSON contents, not only primary filenames.

    Embedded-only tweets count as locally present even when there has NEVER
    been a standalone JSON for them. Any content already in a local reply cache
    counts as local content as well. Never write files here.
    """
    local_embedded: set[str] = set()
    # 'existing' already comes from primary JSON content, not a stale manifest.
    # Use its proven primary ID rather than requiring a filename pattern here;
    # valid WTD primary JSON can be indexed even with a nonstandard filename.
    for primary_id, path in sorted(existing.items()):
        payload = core.load_snapshot_json(path)
        if not isinstance(payload, dict):
            continue
        url = core.reconstruct_original_url('i', primary_id)
        primary = core.find_primary_tweet_node(payload, url)
        if not isinstance(primary, dict):
            continue
        metadata = obj(core._extract_metadata_from_node(primary))
        if valid_id(metadata.get('tweet_id')) != primary_id:
            continue
        local_embedded.update(_report_embedded_body_ids(core, payload, url, timeline_ids))
        nodes = [primary] + [obj(n) for n in sequence(obj(payload.get('includes')).get('tweets'))]
        for node in nodes:
            _report_add_conversation_node(core, node, edges, target_seeds, target_author_id)
        # Cached ancestry can carry nodes not duplicated in includes.tweets.
        caches = obj(obj(payload.get('_pale_fire')).get('x_api_reply_chains'))
        for cache in caches.values():
            for post in sequence(obj(cache).get('posts')):
                item = obj(post)
                tid = valid_id(item.get('id'))
                source = obj(item.get('payload'))
                if tid and source:
                    cached = core.find_tweet_node_by_id(source, tid)
                    if isinstance(cached, dict):
                        _report_add_conversation_node(
                            core, cached, edges, target_seeds, target_author_id)
    return local_embedded


def _report_new_embedded_ids(core, candidates: list,
                             pending_old_updates: dict,
                             timeline_ids: set[str]) -> set[str]:
    """Bodies actually prepared for NEW placement, not already saved bodies."""
    prepared: set[str] = set()
    for _tid, payload, _ts, url, *_ in candidates:
        prepared.update(_report_embedded_body_ids(core, payload, url, timeline_ids))
    for path, (_before_bytes, revised) in pending_old_updates.items():
        identity = _primary_reply_identity(core, revised, path)
        if not identity:
            continue
        original = core.load_snapshot_json(path)
        if not isinstance(original, dict):
            continue
        url = identity[3]
        old = _report_embedded_body_ids(core, original, url, timeline_ids)
        new = _report_embedded_body_ids(core, revised, url, timeline_ids)
        prepared.update(new - old)
    return prepared


def _report_timeline_roles(discovered_ids: set[str], *,
                           excluded: set[str], prepared_independent: set[str],
                           local_independent: set[str], new_embedded: set[str],
                           local_embedded: set[str], failed: set[str],
                           target_conversation_ids: set[str],
                           referenced_locally: set[str], selected: set[str]
                           ) -> dict[str, set[str]]:
    """Mutually exclusive outcomes based on saved content / planned writes.

    New independent > already independent > NEW embedding > already embedded.
    A locally embedded-only body is 'existing' when there is no new placement.
    If target participates anywhere in a reconstructed conversation component,
    an otherwise unsaved node is NEVER marked 'unrelated': report it as an
    exceptional unarchived related tweet instead of inventing saved content.
    """
    pending = set(discovered_ids)
    result: dict[str, set[str]] = {}

    def assign(key: str, ids: set[str]) -> None:
        result[key] = pending & ids
        pending.difference_update(result[key])

    assign('excluded', excluded)
    assign('new', prepared_independent)
    assign('existing', local_independent)
    assign('context', new_embedded)
    assign('existing_embedded', local_embedded)
    # A malformed *incoming* Response cannot erase a body already archived.
    # Report it as failed only if no valid local or prepared body exists.
    assign('failed', failed)
    # Kept separate internally, but shown under the same 本地已有 counter.
    result['existing'] |= result.pop('existing_embedded')
    # A reference alone is not a saved body, yet is relevant to the current
    # archive when one of its local primary tweets uses it.
    assign('other', target_conversation_ids | referenced_locally | selected)
    assign('unrelated', pending)
    return result


def find_local_context_source_ids(core, json_dir: Path, graph_posts: dict[str, dict],
                                  existing: dict[str, Path]) -> set[str]:
    """Detect exact locally referenced response IDs, not mentions or coincidences.

    Only verified primary local JSON participate; embedded tweets can add
    valid edges without turning them into standalone archived snapshots.
    """
    source_ids = set(graph_posts)
    if not source_ids or not existing:
        return set()
    referenced: set[str] = set()
    for path in sorted(set(existing.values())):
        payload = core.load_snapshot_json(path)
        identity = (_primary_reply_identity(core, payload, path)
                    if isinstance(payload, dict) else None)
        if not identity:
            continue
        primary = core.find_primary_tweet_node(payload, identity[3])
        if not isinstance(primary, dict):
            continue
        nodes = [primary] + [obj(node) for node in sequence(obj(payload.get('includes')).get('tweets'))]
        for node in nodes:
            if not node:
                continue
            refs = set(core._get_referenced_tweet_ids(node, 'quoted'))
            refs.update(core._get_referenced_tweet_ids(node, 'replied_to'))
            referenced.update(refs & source_ids)
        for _, pid in _embedded_reply_parent_ids(core, payload):
            if pid in source_ids:
                referenced.add(pid)
    return referenced


def collect_response_files(paths: list[str]) -> list[Path]:
    found = []
    seen = set()
    for arg in paths:
        candidate = Path(arg).expanduser()
        if candidate.is_dir():
            files = sorted(p for p in candidate.rglob('*') if p.is_file() and p.suffix.lower() in FILE_SUFFIXES)
        elif candidate.is_file():
            files = [candidate]
        else:
            raise ImportErrorSafe(f'Input not found: {candidate}')
        for p in files:
            resolved = p.resolve()
            if resolved not in seen:
                found.append(resolved)
                seen.add(resolved)
    if not found:
        raise ImportErrorSafe('No .txt / .json response files found.')
    return found


# The capture extension stores the requested /status/ID in the file name.
# TweetDetail data itself does NOT reliably indicate the requested focal tweet:
# its timeline can start with ancestors and continue with unrelated replies.
TWEETDETAIL_FILE_RE = re.compile(r'^TweetDetail_(\d{5,25})(?:_|\.|$)', re.IGNORECASE)


def filter_tweetdetail_target_files(files: list[Path]) -> tuple[list[Path], set[str]]:
    """Keep only captures with a verifiable per-file requested TweetDetail ID.

    Validation happens BEFORE read_responses merges input, since a skipped
    capture must not contribute incidental replies, quote cards, conflicts,
    username observations, or other updates to the archive.
    """
    accepted: list[Path] = []
    focal_ids: set[str] = set()
    skipped: list[tuple[str, str]] = []
    for path in files:
        match = TWEETDETAIL_FILE_RE.match(path.name)
        if not match or not valid_id(match.group(1)):
            skipped.append((path.name, '文件名不是 TweetDetail_推文ID_时间.json/txt 格式'))
            continue
        focal = match.group(1)
        try:
            data = json.loads(path.read_text(encoding='utf-8-sig'))
            if not isinstance(data, dict):
                raise ValueError('JSON 根结构不是对象')
            valid_focal = any(
                tweet_id(t) == focal and not author_integrity_issue(t)
                for t in iter_timeline_results(data)
            )
        except (OSError, UnicodeError, ValueError, TypeError) as exc:
            skipped.append((path.name, '无法读取或解析有效 Response：' + str(exc)))
            continue
        if not valid_focal:
            skipped.append((path.name, '文件名中的目标推文 ' + focal + ' 没有对应的有效正文'))
            continue
        accepted.append(path)
        focal_ids.add(focal)
    if skipped:
        print(f'仅目标推文模式：跳过无法识别目标的文件 {len(skipped)} 份，'
              f'其内容不参与导入、上下文补全或统计：', flush=True)
        for name, reason in skipped:
            print(f'  - {name}：{reason}', flush=True)
    return accepted, focal_ids


def choose_tweetdetail_focals(files: list[Path], mains: dict[str, dict],
                              sources: dict[str, set[str]]) -> set[str]:
    """Use a per-file, *verified* focal ID; never infer it from timeline order.

    Even when many files are combined and the focal appears in other files,
    the named file must itself have supplied that tweet. This prevents a
    wrong/renamed response from silently selecting someone else's reply.
    """
    focal_ids: set[str] = set()
    for path in files:
        match = TWEETDETAIL_FILE_RE.match(path.name)
        if not match:
            raise ImportErrorSafe(
                '仅目标推文模式要求由扩展保存的 TweetDetail_推文ID_时间.json/txt 文件名：'
                + path.name + '；未修改归档。')
        tid = valid_id(match.group(1))
        if not tid or tid not in mains or str(path) not in sources.get(tid, set()):
            raise ImportErrorSafe(
                'TweetDetail 文件名的目标推文 ' + (tid or match.group(1))
                + ' 未在此文件中找到有效的对应正文：' + path.name
                + '；不能猜测目标，已取消导入。')
        focal_ids.add(tid)
    return focal_ids


def only_focal_and_ancestors(mains: dict[str, dict], quotes: dict[str, dict],
                             focals: set[str], excluded_ids: set[str]
                             ) -> tuple[dict[str, dict], dict[str, dict], dict[str, dict]]:
    """Make a *strict* import scope for selected TweetDetail focal tweets.

    First dict: permitted independent candidates (focals ONLY).
    Second dict: focal tweets + their explicit captured ancestors, used solely
    to construct genuine focal reply ancestry/quotes, never as independent
    candidates. Third dict: EXACT focal posts that may repair old snapshots.
    Side-loaded siblings and descendants, even in the same conversation,
    cannot be imported or used to mutate unrelated existing JSONs.
    """
    allowed = set(focals) - excluded_ids
    frontier = list(sorted(allowed, key=int))
    while frontier:
        tid = frontier.pop()
        tweet = mains.get(tid)
        if not tweet:
            continue
        parent_id = valid_id(obj(tweet.get('legacy')).get('in_reply_to_status_id_str'))
        if parent_id and parent_id in mains and parent_id not in excluded_ids and parent_id not in allowed:
            # A real parent edge is necessary: merely sharing a root/username
            # must never admit an unrelated timeline sibling.
            allowed.add(parent_id)
            frontier.append(parent_id)
    # Only quote cards genuinely referenced by allowed focal/ancestry posts
    # are retained. These cards are NOT independently imported.
    used_quotes: set[str] = set()
    pending_quotes: list[str] = []
    for tid in allowed:
        tweet = mains[tid]
        raw = obj(tweet.get('legacy'))
        qid = valid_id(raw.get('quoted_status_id_str'))
        nested = tweet_id(obj(obj(tweet.get('quoted_status_result')).get('result')))
        for ref in (qid, nested):
            if ref and ref in quotes and ref not in excluded_ids and ref not in used_quotes:
                used_quotes.add(ref)
                pending_quotes.append(ref)
    while pending_quotes:
        q = quotes[pending_quotes.pop()]
        qid = valid_id(obj(q.get('legacy')).get('quoted_status_id_str'))
        nested = tweet_id(obj(obj(q.get('quoted_status_result')).get('result')))
        for ref in (qid, nested):
            if ref and ref in quotes and ref not in excluded_ids and ref not in used_quotes:
                used_quotes.add(ref)
                pending_quotes.append(ref)
    selected = {tid: mains[tid] for tid in sorted(allowed & focals, key=int)}
    scope = {tid: mains[tid] for tid in sorted(allowed, key=int)}
    context = {tid: quotes[tid] for tid in used_quotes}
    context.update(scope)
    return selected, context, {tid: mains[tid] for tid in selected}


def read_responses(paths: list[Path], *,
                   username_observations: list[tuple[str, str, str, str]] | None = None
                   ) -> tuple[dict, dict, dict, list[str], list[str], Counter]:
    """Return timeline tweets, quotes, source paths, warnings, errors, stats.

    Optional observations retain ALL valid source usernames, including ones
    that would disappear when multiple Responses with the same ID are merged.
    """
    primary: dict[str, dict] = {}
    quotes: dict[str, dict] = {}
    conflicted: set[str] = set()
    warnings: list[str] = []
    errors: list[str] = []
    sources: dict[str, set[str]] = defaultdict(set)
    stats: Counter = Counter()
    for path in paths:
        try:
            data = json.loads(path.read_text(encoding='utf-8-sig'))
        except (UnicodeError, ValueError) as exc:
            errors.append({'kind': 'input', 'sources': [str(path)], 'reason': '不是有效 JSON，已跳过'})
            continue
        if not isinstance(data, dict):
            errors.append({'kind': 'input', 'sources': [str(path)], 'reason': 'JSON 根结构异常，已跳过'})
            continue
        # Accept captured Twitter/X timeline responses. No arbitrary API records.
        roots = [obj(data.get('data'))]
        if not any('threaded_conversation_with_injections' in k or k.startswith('user_result') or k.startswith('user_tweets') for k in roots[0]):
            warnings.append({'kind': 'input', 'sources': [str(path)], 'reason': '响应格式不常见，已尝试识别推文'})
        count_here = 0
        for tweet in iter_timeline_results(data):
            tid = tweet_id(tweet)
            issue = author_integrity_issue(tweet)
            if not tid or issue:
                stats['invalid_author'] += 1
                errors.append({'kind': 'input', 'sources': [str(path)], 'reason': '推文 ' + (tid or '未知ID') + ' 校验失败：' + (issue or '缺少有效推文 ID') + '；已跳过'})
                continue
            count_here += 1
            if username_observations is not None:
                username_observations.append((user_id(tweet), user_name(tweet), tid, path.name))
            sources[tid].add(str(path))
            if tid in conflicted:
                continue
            old = primary.get(tid)
            if old is not None:
                if tweet_signature(old) != tweet_signature(tweet):
                    errors.append({'kind': 'input', 'sources': sorted(sources.get(tid, [])), 'reason': '推文 ' + tid + ' 在多份响应中内容/关系不一致：' + _signature_conflict_details(old, tweet) + '；未导入'})
                    conflicted.add(tid)
                    del primary[tid]
                continue
            primary[tid] = tweet
        stats['timeline_items'] += count_here
        stats['files_parsed'] += 1
    # Quoted nested posts may be absent from the timeline and must not be main items.
    def get_quote(tweet: dict, depth: int = 0):
        if depth > 8:
            return
        result = obj(obj(tweet.get('quoted_status_result')).get('result'))
        tid = tweet_id(result)
        if tid and obj(result.get('legacy')) and not author_integrity_issue(result):
            if username_observations is not None:
                username_observations.append((user_id(result), user_name(result), tid, '引用推文内容'))
            quotes.setdefault(tid, result)
            get_quote(result, depth + 1)
    for main in primary.values():
        get_quote(main)
    stats['unique_timeline_tweets'] = len(primary)
    stats['quoted_context'] = len(quotes)
    return primary, quotes, sources, warnings, errors, stats


def utf16_offset_to_index(text: str, offset: int) -> int:
    """GraphQL legacy indices count UTF-16 units; X API v2 uses Unicode positions."""
    used = 0
    for pos, ch in enumerate(text):
        if used >= offset:
            return pos
        used += 2 if ord(ch) > 0xFFFF else 1
    return len(text)


def entity_list(legacy: dict) -> dict:
    result: dict = {}
    source = obj(legacy.get('entities'))
    mapping = {'urls': 'urls', 'user_mentions': 'mentions', 'hashtags': 'hashtags', 'symbols': 'cashtags'}
    for old_key, new_key in mapping.items():
        converted = []
        for item in sequence(source.get(old_key)):
            item = obj(item)
            if not item:
                continue
            dest = {k: v for k, v in item.items() if k not in ('indices', 'id_str', 'screen_name')}
            indices = sequence(item.get('indices'))
            if len(indices) == 2 and all(isinstance(n, int) for n in indices):
                dest['start'], dest['end'] = (utf16_offset_to_index(string(legacy.get('full_text')), indices[0]),
                                             utf16_offset_to_index(string(legacy.get('full_text')), indices[1]))
            if old_key == 'user_mentions':
                dest['id'] = string(item.get('id_str'))
                dest['username'] = string(item.get('screen_name'))
            converted.append(dest)
        if converted:
            result[new_key] = converted
    return result


def xweb_user_verified(user: dict) -> bool:
    """Map old and x-web badge fields to WTD's single `verified` boolean.

    New X can return verification.verified=False for an account with a visible
    blue/gold/gray check. A positive blue flag or a recognized verified_type
    therefore wins over an explicit negative legacy boolean. Do not treat
    non-empty unknown strings (or string "false") as verified.

    This only affects freshly converted Response users: historical profile
    restoration still has the final say when explicitly requested.
    """
    verification = obj(user.get('verification'))
    legacy = obj(user.get('legacy'))
    for flag in (
        verification.get('verified'),
        verification.get('is_blue_verified'),
        user.get('is_blue_verified'),
        user.get('verified'),
        legacy.get('verified'),
        legacy.get('is_blue_verified'),
    ):
        if flag is True:
            return True
    # Values observed in X's verified_type fields across old/new responses.
    verified_types = {'blue', 'premium', 'business', 'government', 'legacy'}
    for field in (
        verification.get('verified_type'),
        user.get('verified_type'),
        legacy.get('verified_type'),
    ):
        if isinstance(field, str) and field.strip().casefold() in verified_types:
            return True
    return False


def convert_user(t: dict) -> dict:
    u = user_result(t)
    core = obj(u.get('core'))
    counts = obj(u.get('relationship_counts'))
    bio = obj(u.get('profile_bio'))
    loc = obj(u.get('location'))
    profile = {
        'id': user_id(t),
        'username': string(core.get('screen_name')),
        'name': string(core.get('name')),
        'description': string(bio.get('description')),
        'profile_image_url': string(obj(u.get('avatar')).get('image_url')),
        'protected': bool(obj(u.get('privacy')).get('protected', False)),
        'verified': xweb_user_verified(u),
        'public_metrics': {
            'followers_count': counts.get('followers', 0),
            'following_count': counts.get('following', 0),
            'tweet_count': obj(u.get('tweet_counts')).get('tweets', 0),
        },
    }
    location = string(loc.get('location')).strip()
    if location:
        profile['location'] = location
    return profile


def convert_media(m: dict) -> dict | None:
    key = string(m.get('media_key')).strip()
    kind = string(m.get('type')).strip()
    if not key or kind not in ('photo', 'video', 'animated_gif'):
        return None
    result: dict = {'media_key': key, 'type': kind}
    url = string(m.get('media_url_https') or m.get('media_url'))
    if kind == 'photo':
        if url:
            result['url'] = url
    elif url:
        result['preview_image_url'] = url
    orig = obj(m.get('original_info'))
    if isinstance(orig.get('width'), int):
        result['width'] = orig['width']
    if isinstance(orig.get('height'), int):
        result['height'] = orig['height']
    vinfo = obj(m.get('video_info'))
    variants = []
    for v in sequence(vinfo.get('variants')):
        v = obj(v)
        target = {'url': string(v.get('url')), 'content_type': string(v.get('content_type'))}
        if not target['url'] or not target['content_type']:
            continue
        bitrate = v.get('bit_rate', v.get('bitrate'))
        if isinstance(bitrate, int):
            target['bit_rate'] = bitrate  # WTD selects MP4 by bit_rate, NOT bitrate.
        variants.append(target)
    if variants:
        result['variants'] = variants
    if isinstance(vinfo.get('duration_millis'), int):
        result['duration_ms'] = vinfo['duration_millis']
    return result


def convert_tweet(tweet: dict) -> tuple[dict, list[dict]]:
    legacy = obj(tweet.get('legacy'))
    tid = tweet_id(tweet)
    created = iso_date(legacy.get('created_at'))
    if not (tid and user_id(tweet) and created):
        raise ImportErrorSafe(f'Incomplete id/author/date for tweet {tid or "unknown"}')
    note = obj(obj(obj(tweet.get('note_tweet')).get('note_tweet_results')).get('result'))
    note_text = string(note.get('text'))
    text = note_text or string(legacy.get('full_text'))
    out = {
        'id': tid,
        'text': text,
        'created_at': created,
        'author_id': user_id(tweet),
        'conversation_id': valid_id(legacy.get('conversation_id_str')) or tid,
        'lang': string(legacy.get('lang')),
        'public_metrics': {
            'retweet_count': legacy.get('retweet_count', 0),
            'reply_count': legacy.get('reply_count', 0),
            'like_count': legacy.get('favorite_count', 0),
            'quote_count': legacy.get('quote_count', 0),
            'bookmark_count': legacy.get('bookmark_count', 0),
        },
    }
    if 'possibly_sensitive' in legacy:
        out['possibly_sensitive'] = bool(legacy['possibly_sensitive'])
    if note_text:
        out['note_tweet'] = {'text': note_text}
    entities = entity_list(legacy)
    if entities:
        out['entities'] = entities
    parent = valid_id(legacy.get('in_reply_to_status_id_str'))
    quoted = valid_id(legacy.get('quoted_status_id_str'))
    refs = []
    if parent:
        refs.append({'type': 'replied_to', 'id': parent})
        parent_author = valid_user_id(legacy.get('in_reply_to_user_id_str'))
        if parent_author:
            out['in_reply_to_user_id'] = parent_author
    if quoted:
        refs.append({'type': 'quoted', 'id': quoted})
    if refs:
        out['referenced_tweets'] = refs
    edits = obj(tweet.get('edit_control'))
    if edits:
        out['edit_controls'] = deepcopy(edits)
    media = []
    keys = []
    seen = set()
    source = sequence(obj(legacy.get('extended_entities')).get('media')) or sequence(obj(legacy.get('entities')).get('media'))
    for raw in source:
        entry = convert_media(obj(raw))
        if entry and entry['media_key'] not in seen:
            media.append(entry)
            keys.append(entry['media_key'])
            seen.add(entry['media_key'])
    if keys:
        out['attachments'] = {'media_keys': keys}
    return out, media


def build_payload(main: dict, all_posts: dict[str, dict], core=None, archive_user: str = '',
                  excluded_ids: set[str] | None = None) -> dict:
    main_id = tweet_id(main)
    excluded_ids = excluded_ids or set()
    related: dict[str, dict] = {main_id: main}
    # Only quote cards and direct reply ancestry; not unrelated timeline siblings.
    def add_quotes(t: dict, depth=0):
        if depth > 8:
            return
        q = obj(obj(t.get('quoted_status_result')).get('result'))
        qid = tweet_id(q)
        if qid and qid not in related and qid not in excluded_ids:
            related[qid] = q
            add_quotes(q, depth+1)
    add_quotes(main)
    ancestor_ids = []
    seen = {main_id}
    current = main
    while True:
        parent_id = valid_id(obj(current.get('legacy')).get('in_reply_to_status_id_str'))
        if not parent_id or parent_id in excluded_ids or parent_id in seen or len(ancestor_ids) >= 32:
            break
        seen.add(parent_id)
        parent = all_posts.get(parent_id)
        if not parent:
            break
        related[parent_id] = parent
        ancestor_ids.append(parent_id)
        add_quotes(parent)
        current = parent
    converted: dict[str, dict] = {}
    media_by_key: dict[str, dict] = {}
    users_by_id: dict[str, dict] = {}
    for tid, t in related.items():
        try:
            converted[tid], media = convert_tweet(t)
        except ImportErrorSafe:
            if tid == main_id:
                raise
            continue
        # Main tweet is inserted first; embedded quote/ancestor users may be
        # sparse, so never overwrite a more complete main-author profile.
        users_by_id.setdefault(user_id(t), convert_user(t))
        for m in media:
            media_by_key.setdefault(m['media_key'], m)
    # Also preserve profiles for mentioned users when supplied in the response.
    payload = {
        'data': converted[main_id],
        'includes': {
            'users': list(users_by_id.values()),
            'tweets': [t for tid, t in converted.items() if tid != main_id],
            'media': list(media_by_key.values()),
        },
    }
    # Retain clearly labeled provenance on archived files for manually
    # reconstructed deleted replies, without changing their exact saved text.
    # Ordinary captured Responses have no such marker and remain unchanged.
    manual_marker = obj(main.get('_manual_reconstruction'))
    if manual_marker:
        if manual_marker.get('schema') not in (
                'wtd_manual_deleted_reply_v1', 'wtd_manual_tweet_v2'):
            raise ImportErrorSafe('未知手工恢复标记版本，拒绝导入')
        if valid_id(manual_marker.get('tweet_id')) != main_id:
            raise ImportErrorSafe('手工恢复标记中的推文 ID 与正文不一致')
        expected_parent = valid_id(obj(main.get('legacy')).get('in_reply_to_status_id_str'))
        if valid_id(manual_marker.get('parent_tweet_id')) != expected_parent:
            raise ImportErrorSafe('手工恢复标记中的上级 ID 与回复关系不一致')
        if manual_marker.get('synthetic_id') is True:
            precision = manual_marker.get('timestamp_precision')
            if precision not in ('minute', 'second'):
                raise ImportErrorSafe('合成推文缺少准确的时间精度标记')
            method = string(manual_marker.get('synthetic_id_method'))
            if method.startswith('ceil(earliest observed Snowflake ID / 10^'):
                # Decimal-zero IDs produced by Manual-tweet-maker(4).
                # Validate the exact generation rule and reported time. Do not
                # weaken the original low-22-bits-zero rule for older records.
                match = re.fullmatch(
                    r'ceil\(earliest observed Snowflake ID / 10\^(9|10)\) '
                    r'\* 10\^\1; last \1 DECIMAL digits zero; original ID unknown', method)
                if not match:
                    raise ImportErrorSafe('无法识别的十进制合成 ID 生成规则')
                zeros = int(match.group(1))
                if zeros != (10 if precision == 'minute' else 9):
                    raise ImportErrorSafe('合成 ID 的十进制零位数与时间精度不一致')
                observed = string(manual_marker.get('observed_time_utc'))
                if not observed.endswith('Z'):
                    raise ImportErrorSafe('十进制合成 ID 缺少 UTC 原始记录时间')
                try:
                    from datetime import datetime as _datetime
                    utc = _datetime.fromisoformat(observed.replace('Z', '+00:00'))
                    if precision == 'minute':
                        utc = utc.replace(second=0, microsecond=0)
                    else:
                        utc = utc.replace(microsecond=0)
                    millis = round(utc.timestamp() * 1000)
                    raw_id = (millis - 1288834974657) << 22
                    step = 10 ** zeros
                    expected_id = ((raw_id + step - 1) // step) * step
                except (ValueError, OverflowError, TypeError) as exc:
                    raise ImportErrorSafe('十进制合成 ID 的时间元数据无效') from exc
                if raw_id < 0 or int(main_id) != expected_id:
                    raise ImportErrorSafe('十进制合成 ID 与记录的发布时间不一致')
            elif int(main_id) & ((1 << 22) - 1):
                raise ImportErrorSafe('原有合成 Snowflake ID 的低22位不为0，拒绝导入')
        if manual_marker.get('schema') == 'wtd_manual_tweet_v2':
            mode = manual_marker.get('reconstruction_mode')
            if mode not in ('independent', 'reply'):
                raise ImportErrorSafe('手工推文模式必须为 independent 或 reply')
            if (mode == 'independent' and expected_parent) or (mode == 'reply' and not expected_parent):
                raise ImportErrorSafe('手工推文模式与真实回复关系不一致')
        # The manual input may carry a complete, single-source API-v2 profile.
        # Keep it WHOLE rather than converting only a handful of GraphQL fields.
        manual_user = main.get('_manual_author_profile')
        if manual_user is not None:
            if (not isinstance(manual_user, dict)
                    or valid_user_id(manual_user.get('id')) != user_id(main)
                    or not string(manual_user.get('username')).strip()):
                raise ImportErrorSafe('手工推文提供的作者资料与已验证作者 ID 不符')
            author_id = user_id(main)
            replaced = False
            for index, existing_user in enumerate(payload['includes']['users']):
                if valid_user_id(obj(existing_user).get('id')) == author_id:
                    payload['includes']['users'][index] = deepcopy(manual_user)
                    replaced = True
                    break
            if not replaced:
                raise ImportErrorSafe('手工推文作者没有出现在转换后的用户清单中')
        manual_extras = main.get('_manual_tweet_extra')
        if manual_extras is not None:
            if not isinstance(manual_extras, dict):
                raise ImportErrorSafe('手工推文扩展字段不是 JSON 对象')
            reserved = {'id', 'author_id', 'created_at', 'text', 'conversation_id',
                        'referenced_tweets', 'public_metrics', 'attachments',
                        '_manual_reconstruction', 'includes'}
            if set(manual_extras) & reserved:
                raise ImportErrorSafe('手工推文扩展字段试图修改核心身份或回复结构')
            for key, val in manual_extras.items():
                if key != 'view_count':
                    payload['data'][key] = deepcopy(val)
            if 'view_count' in main.get('_manual_tweet_extra', {}):
                val = main['_manual_tweet_extra']['view_count']
                if not isinstance(val, int) or isinstance(val, bool) or val < 0:
                    raise ImportErrorSafe('手工推文 view_count 必须为非负整数')
                payload['data']['public_metrics']['impression_count'] = val
        payload['_manual_reconstruction'] = deepcopy(manual_marker)
        payload['data']['_manual_reconstruction'] = deepcopy(manual_marker)
    if core is not None:
        cache = core._get_x_api_json_cache(payload, create=True)
        cache.update({'source': 'browser_graphql_response', 'archive_user': archive_user or user_name(main),
                      'fetched_at': core._utc_now_iso()})
        # Parent beyond direct parent: use WTD's existing reply-chain cache format.
        if len(ancestor_ids) >= 2:
            grandparent = ancestor_ids[1]
            upstream = []
            for tid in ancestor_ids[1:]:
                if tid in converted:
                    post = {'data': converted[tid], 'includes': {
                        'users': list(users_by_id.values()),
                        'media': list(media_by_key.values()),
                    }}
                    upstream.append((tid, post, 'browser_response'))
            if upstream:
                core._store_x_api_reply_chain(payload, grandparent, len(upstream), upstream)
    return payload



def _reply_parent_id(node: dict) -> str:
    for ref in sequence(node.get('referenced_tweets')):
        if obj(ref).get('type') == 'replied_to':
            return valid_id(obj(ref).get('id'))
    return valid_id(obj(node.get('legacy')).get('in_reply_to_status_id_str'))


def _v2_context_from_payload(payload: dict, required_id: str) -> tuple[dict, list, list] | None:
    """Extract an exact-ID v2 post and its genuine author/media context."""
    data = obj(payload.get('data'))
    candidates = ([data] if data else []) + sequence(obj(payload.get('includes')).get('tweets'))
    for item in candidates:
        node = obj(item)
        if valid_id(node.get('id')) != required_id:
            continue
        uid = valid_user_id(node.get('author_id'))
        if not uid or not string(node.get('created_at')).strip():
            continue
        if not string(node.get('text') or obj(node.get('note_tweet')).get('text')).strip() and not sequence(obj(node.get('attachments')).get('media_keys')):
            continue
        users = [obj(u) for u in sequence(obj(payload.get('includes')).get('users'))
                 if valid_user_id(obj(u).get('id')) == uid and string(obj(u).get('username')).strip()]
        if not users:
            continue
        keys = set(string(k) for k in sequence(obj(node.get('attachments')).get('media_keys')))
        media = [obj(m) for m in sequence(obj(payload.get('includes')).get('media'))
                 if string(obj(m).get('media_key')) in keys]
        return deepcopy(node), deepcopy(users), deepcopy(media)
    return None


def _context_from_payload(core, payload: dict, tid: str, embedded: bool = True):
    """Accept matching v2 tweets; also support native GraphQL tweet nodes."""
    found = _v2_context_from_payload(payload, tid)
    if found:
        # Primary-only lookups must not resolve unrelated nested references.
        if embedded or valid_id(obj(payload.get('data')).get('id')) == tid:
            return found
    if not embedded:
        node = obj(payload.get('data'))
        if tweet_id(node) != tid:
            return None
    else:
        node = {}
        for candidate in core._iter_candidate_tweet_nodes(payload):
            if tweet_id(obj(candidate)) == tid:
                node = obj(candidate)
                break
    if tweet_id(node) == tid and obj(node.get('legacy')) and not author_integrity_issue(node):
        try:
            converted, media = convert_tweet(node)
            return converted, [convert_user(node)], media
        except (ImportErrorSafe, TypeError, ValueError):
            return None
    return None


class LocalContextResolver:
    """Read local context by exact tweet ID, never guessing from a filename.

    Existing primary JSON is preferred. As a last resort, scan nested includes.tweets
    (e.g. a root preserved inside a reply payload without a standalone snapshot).
    No source JSON is ever modified by this resolver.
    """
    def __init__(self, core, json_dir: Path, existing: dict[str, Path],
                 *, blocked_ids: set[str] | None = None):
        self.core, self.json_dir, self.existing = core, json_dir, existing
        self.blocked_ids = blocked_ids or set()
        self.by_id: dict[str, tuple | None] = {}
        self.embedded_paths: dict[str, Path] = {}
        self.embedded_cache_paths: dict[str, tuple[Path, str, int]] = {}
        self.embedded_scanned = False

    def _load(self, path: Path, tid: str, embedded: bool):
        if not path.is_file():
            return None
        data = self.core.load_snapshot_json(path)
        if not isinstance(data, dict):
            return None
        return _context_from_payload(self.core, data, tid, embedded=embedded)

    def _scan_embedded(self):
        if self.embedded_scanned:
            return
        self.embedded_scanned = True
        for path in sorted(self.json_dir.glob('*.json')):
            data = self.core.load_snapshot_json(path)
            if not isinstance(data, dict):
                continue
            for node in sequence(obj(data.get('includes')).get('tweets')):
                nid = valid_id(obj(node).get('id'))
                if nid and nid not in self.embedded_paths:
                    self.embedded_paths[nid] = path
            chains = obj(obj(data.get('_pale_fire')).get('x_api_reply_chains'))
            for key, entry in chains.items():
                for index, post in enumerate(sequence(obj(entry).get('posts'))):
                    tid = valid_id(obj(post).get('id'))
                    if tid and tid not in self.embedded_cache_paths:
                        self.embedded_cache_paths[tid] = (path, key, index)

    def get(self, tid: str):
        if not tid or tid in self.blocked_ids:
            return None
        if tid in self.by_id:
            return self.by_id[tid]
        paths = []
        path = self.existing.get(tid)
        if path:
            paths.append(path)
        paths.extend(sorted(self.json_dir.glob(f'*_{tid}.json')))
        for path in dict.fromkeys(paths):
            result = self._load(path, tid, embedded=False)
            if result:
                self.by_id[tid] = result
                return result
        self._scan_embedded()
        path = self.embedded_paths.get(tid)
        if path:
            result = self._load(path, tid, embedded=True)
            if result:
                self.by_id[tid] = result
                return result
        cache_location = self.embedded_cache_paths.get(tid)
        if cache_location:
            path, key, index = cache_location
            container = self.core.load_snapshot_json(path)
            chains = obj(obj(obj(container).get('_pale_fire')).get('x_api_reply_chains'))
            posts = sequence(obj(chains.get(key)).get('posts'))
            if index < len(posts) and valid_id(obj(posts[index]).get('id')) == tid:
                result = _context_from_payload(
                    self.core, obj(obj(posts[index]).get('payload')), tid, embedded=True)
                if result:
                    self.by_id[tid] = result
                    return result
        self.by_id[tid] = None
        return None


def enrich_reply_context(payload: dict, graph_posts: dict[str, dict],
                         resolver: LocalContextResolver, core,
                         *, source_report: dict[str, set[str]] | None = None) -> tuple[int, str]:
    """Embed the verifiable, consecutive direct-parent-to-root ancestry.

    Only includes and the importer's own chain cache are enriched; primary data
    (text, author, media, IDs) is never modified. No fabricated ancestors.
    """
    primary = obj(payload.get('data'))
    main_id = valid_id(primary.get('id'))
    if not main_id:
        return 0, ''
    includes = payload.setdefault('includes', {})
    if not isinstance(includes, dict):
        return 0, ''
    tweets = includes.setdefault('tweets', [])
    users = includes.setdefault('users', [])
    media = includes.setdefault('media', [])
    if not all(isinstance(x, list) for x in (tweets, users, media)):
        return 0, ''
    included = {valid_id(obj(n).get('id')): n for n in tweets if valid_id(obj(n).get('id'))}
    user_ids = {valid_user_id(obj(u).get('id')) for u in users}
    media_keys = {string(obj(m).get('media_key')) for m in media}
    chain: list[dict] = []
    current = primary
    seen = {main_id}
    newly_added = 0
    gap = ''
    for _ in range(32):
        parent_id = _reply_parent_id(current)
        if not parent_id:
            break
        if parent_id in resolver.blocked_ids:
            gap = parent_id
            break
        if parent_id in seen:
            gap = parent_id
            break
        seen.add(parent_id)
        parent = included.get(parent_id)
        people = []
        attachments = []
        ancestor_source = ''
        if parent is None:
            captured = graph_posts.get(parent_id)
            if captured and not author_integrity_issue(captured):
                try:
                    parent, attachments = convert_tweet(captured)
                    people = [convert_user(captured)]
                    ancestor_source = 'response'
                except (ImportErrorSafe, TypeError, ValueError):
                    parent = None
            if parent is None:
                local = resolver.get(parent_id)
                if local:
                    parent, people, attachments = local
                    ancestor_source = 'local'
            if parent is None:
                gap = parent_id
                break
        if valid_id(parent.get('id')) != parent_id:
            gap = parent_id
            break
        expected_user = valid_user_id(current.get('in_reply_to_user_id'))
        actual_user = valid_user_id(parent.get('author_id'))
        if expected_user and expected_user != actual_user:
            gap = parent_id
            break
        current_conv = valid_id(current.get('conversation_id'))
        parent_conv = valid_id(parent.get('conversation_id'))
        if current_conv and parent_conv and current_conv != parent_conv:
            gap = parent_id
            break
        if parent_id not in included:
            tweets.append(deepcopy(parent))
            included[parent_id] = parent
            newly_added += 1
            if source_report is not None and ancestor_source:
                source_report.setdefault(ancestor_source, set()).add(parent_id)
        for u in people:
            uid = valid_user_id(obj(u).get('id'))
            if uid and uid not in user_ids:
                users.append(deepcopy(u))
                user_ids.add(uid)
        for m in attachments:
            mid = string(obj(m).get('media_key'))
            if mid and mid not in media_keys:
                media.append(deepcopy(m))
                media_keys.add(mid)
        chain.append(parent)
        current = parent
    # WTD reads the direct parent from includes.tweets. To render deeper
    # ancestry at depth=0 it reads the cached chain keyed by grandparent.
    if len(chain) >= 2:
        grandparent_id = valid_id(chain[1].get('id'))
        cache = obj(obj(payload.get('_pale_fire')).get('x_api_reply_chains'))
        existing = obj(cache.get(grandparent_id))
        known = {string(obj(x).get('id')) for x in sequence(existing.get('posts'))}
        desired = [valid_id(p.get('id')) for p in chain[1:]]
        cached_error_id = valid_id(obj(existing.get('terminal_error')).get('id'))
        if (not existing or not set(desired).issubset(known)
                or cached_error_id in set(desired)):
            upstream = [(valid_id(p.get('id')),
                         {'data': deepcopy(p), 'includes': {'users': deepcopy(users), 'media': deepcopy(media)}},
                         'browser_response_or_local') for p in chain[1:]]
            core._store_x_api_reply_chain(payload, grandparent_id, len(upstream), upstream)
            newly_added += 1  # cache extension counts as a context change
    return newly_added, gap


def _graph_quote_components(core, graph_posts: dict[str, dict], qid: str):
    """Convert a real exact-ID quote card supplied by this Response."""
    captured = obj(graph_posts.get(qid))
    if not captured or tweet_id(captured) != qid or author_integrity_issue(captured):
        return None
    try:
        node, media = convert_tweet(captured)
        author = convert_user(captured)
        if valid_id(node.get('id')) != qid or not valid_user_id(node.get('author_id')):
            return None
        payload = {'data': node, 'includes': {'users': [author], 'media': media}}
        return core._wtdq_source_components(core, payload, qid)
    except (ImportErrorSafe, ValueError, TypeError):
        return None


def _quote_source_from_resolver(core, resolver: LocalContextResolver, qid: str):
    found = resolver.get(qid)
    if not found:
        return None
    node, people, media = found
    if valid_id(obj(node).get('id')) != qid:
        return None
    payload = {'data': node, 'includes': {'users': people, 'media': media}}
    return core._wtdq_source_components(core, payload, qid)


def enrich_quote_context(payload: dict, graph_posts: dict[str, dict],
                         resolver: LocalContextResolver, core,
                         *, max_depth: int = 8,
                         source_report: dict[str, set[str]] | None = None) -> tuple[int, set[str]]:
    """③ Restore missing quotes from THIS Response, then verified existing JSON.

    Keep current primary data and all existing context unchanged. Referenced
    tweet IDs alone are not proof that the quote's contents are present.
    """
    primary = obj(payload.get('data'))
    if not primary:
        return 0, set()
    queue = deque([(primary, 1)])
    for node in sequence(obj(payload.get('includes')).get('tweets')):
        if isinstance(node, dict):
            queue.append((node, 1))  # also inspect quotes embedded in reply parents
    seen = set()
    recovered: set[str] = set()
    missing: set[str] = set()
    while queue:
        node, level = queue.popleft()
        tid = valid_id(core._extract_metadata_from_node(node).get('tweet_id'))
        if not tid or (tid, level) in seen or level > max_depth:
            continue
        seen.add((tid, level))
        supported = set(core._get_referenced_tweet_ids(node, 'quoted'))
        for qid in core._wtdq_quote_ids(core, node):
            if qid in resolver.blocked_ids or qid not in supported or qid == tid:
                continue
            if core._wtdq_embedded(core, payload, qid):
                qnode = core.find_tweet_node_by_id(payload, qid)
                if level < max_depth and isinstance(qnode, dict):
                    queue.append((qnode, level + 1))
                continue
            # WTD quote patch refuses to replace an incomplete exact-ID node.
            if core.find_tweet_node_by_id(payload, qid) is not None:
                missing.add(qid)
                continue
            item = _graph_quote_components(core, graph_posts, qid)
            source = 'response' if item else ''
            if not item:
                item = _quote_source_from_resolver(core, resolver, qid)
                source = 'local' if item else ''
            if not item:
                missing.add(qid)
                continue
            core._wtdq_merge_context(core, payload, deepcopy(item), qid)
            recovered.add(qid)
            if source_report is not None:
                source_report.setdefault(source, set()).add(qid)
            if level < max_depth:
                qnode = core.find_tweet_node_by_id(payload, qid)
                if isinstance(qnode, dict):
                    queue.append((qnode, level + 1))
    return len(recovered), missing




# --- v16: automatically refresh previously archived child replies after a new parent import ---

def _primary_reply_identity(core, payload: dict, path: Path) -> tuple[str, str, str, str] | None:
    """Identify a real on-disk PRIMARY tweet (not a tweet merely embedded in its file).

    Return (id, parent_id, snapshot_timestamp, original_url). Ignore malformed and
    ambiguous files instead of altering unrelated historic snapshots.
    """
    parsed = core.parse_snapshot_filename(path.name)
    if not parsed:
        return None
    ts, expected_id = parsed
    if not valid_id(expected_id):
        return None
    url = core.reconstruct_original_url('i', expected_id)
    node = core.find_primary_tweet_node(payload, url)
    if not isinstance(node, dict):
        return None
    meta = core._extract_metadata_from_node(node)
    tid = valid_id(meta.get('tweet_id'))
    if tid != expected_id:
        return None
    parent_id = valid_id(meta.get('in_reply_to_status_id'))
    if not parent_id:
        # Different WTD snapshot formats have different metadata extractors.
        for ref in sequence(node.get('referenced_tweets')):
            if obj(ref).get('type') == 'replied_to':
                parent_id = valid_id(obj(ref).get('id'))
                break
        if not parent_id:
            parent_id = valid_id(obj(node.get('legacy')).get('in_reply_to_status_id_str'))
    return tid, parent_id, ts, url


def _embedded_reply_parent_ids(core, payload: dict):
    """Yield verified (tweet_id, parent_id) edges from includes and cached posts.

    Cache entries are only inspected as context. They are never counted as
    independent snapshots, and are never themselves written or regenerated.
    """
    includes = obj(payload.get('includes'))
    for raw in sequence(includes.get('tweets')):
        node = obj(raw)
        tid = valid_id(node.get('id')) or tweet_id(node)
        parent = _reply_parent_id(node)
        if tid and parent and tid != parent:
            yield tid, parent
    caches = obj(obj(payload.get('_pale_fire')).get('x_api_reply_chains'))
    for entry in caches.values():
        for post in sequence(obj(entry).get('posts')):
            item = obj(post)
            tid = valid_id(item.get('id'))
            post_payload = obj(item.get('payload'))
            if not tid or not post_payload:
                continue
            # Never infer an edge from a cache key alone; require matching real data.
            primary = core.find_primary_tweet_node(
                post_payload, core.reconstruct_original_url('i', tid))
            if not isinstance(primary, dict):
                continue
            meta = core._extract_metadata_from_node(primary)
            if valid_id(meta.get('tweet_id')) != tid:
                continue
            parent = valid_id(meta.get('in_reply_to_status_id')) or _reply_parent_id(primary)
            if parent and parent != tid:
                yield tid, parent






def _clear_resolved_cached_errors(payload: dict, verified_ids: set[str]) -> int:
    """Remove ONLY obsolete terminal errors whose missing tweet has just been verified.

    Never erase an error for an ancestor still absent from the real local data.
    """
    if not verified_ids:
        return 0
    pf = obj(payload.get('_pale_fire'))
    chains = obj(pf.get('x_api_reply_chains'))
    removed = 0
    for chain_id, entry in list(chains.items()):
        if not isinstance(entry, dict):
            continue
        error = obj(entry.get('terminal_error'))
        error_id = valid_id(error.get('id'))
        if not error_id or error_id not in verified_ids:
            continue
        # An empty failed lookup can be dropped; a populated chain retains posts.
        if not sequence(entry.get('posts')):
            del chains[chain_id]
        else:
            entry.pop('terminal_error', None)
            recovery = obj(entry.get('recovery'))
            if valid_id(recovery.get('missing_id')) == error_id:
                entry.pop('recovery', None)
        removed += 1
    return removed


def _strip_nested_cache_from_new_chain_posts(before: dict, after: dict) -> None:
    """Prevent WTD's local-only repair from recursively copying _pale_fire caches.

    Keep all pre-existing cache entries intact; strip _pale_fire ONLY from
    newly generated/replaced embedded payloads. The tweet data and includes
    remain present, so offline reply-chain rendering still works.
    """
    old_chains = obj(obj(before.get('_pale_fire')).get('x_api_reply_chains'))
    new_chains = obj(obj(after.get('_pale_fire')).get('x_api_reply_chains'))
    for key, entry in new_chains.items():
        if not isinstance(entry, dict) or entry == old_chains.get(key):
            continue
        for post in sequence(entry.get('posts')):
            embedded = obj(obj(post).get('payload'))
            embedded.pop('_pale_fire', None)




def _descendant_cached_errors(payload: dict) -> set[tuple[str, str]]:
    """Return (cache-entry key, actual failed tweet ID) for saved failures."""
    entries = obj(obj(payload.get('_pale_fire')).get('x_api_reply_chains'))
    errors: set[tuple[str, str]] = set()
    for key, entry in entries.items():
        err = obj(obj(entry).get('terminal_error'))
        if string(err.get('message')).strip():
            failed = valid_id(err.get('id')) or valid_id(key)
            if failed:
                errors.add((string(key), failed))
    return errors


def _strip_cache_times_for_report(value: dict) -> dict:
    """Ignore ONLY fetched_at while distinguishing content/status rewrites."""
    result = deepcopy(value)
    entries = obj(obj(result.get('_pale_fire')).get('x_api_reply_chains'))
    for entry in entries.values():
        if isinstance(entry, dict):
            entry.pop('fetched_at', None)
    return result




def _read_pending_or_local(core, path: Path, pending: dict) -> tuple[dict, bytes]:
    """Return latest prepared JSON and immutable original bytes for a local file."""
    path = Path(path)
    if path in pending:
        before, candidate = pending[path]
        if path.read_bytes() != before:
            raise ImportErrorSafe('修复准备期间原 JSON 发生变化，拒绝覆盖')
        return deepcopy(candidate), before
    before = path.read_bytes()
    value = core.load_snapshot_json(path)
    if not isinstance(value, dict) or json.loads(before.decode('utf-8-sig')) != value:
        raise ImportErrorSafe('旧 JSON 格式异常或检查期间发生变化')
    return value, before


def _queue_existing_change(core, path: Path, before: bytes, current: dict,
                           revised: dict, pending: dict) -> None:
    if current == revised:
        return
    if current.get('data') != revised.get('data'):
        raise ImportErrorSafe('修复修改了原有主推文，拒绝保存')
    if path.read_bytes() != before:
        raise ImportErrorSafe('准备修复时旧 JSON 已变化，拒绝覆盖')
    pending[path] = (before, deepcopy(revised))


def _append_verified_reply_sources(core, payload: dict, url: str,
                                   source_components: dict[str, tuple]) -> None:
    """Append only exact, directly linked supplied reply ancestors.

    Support both WTD v2 and older v1/GraphQL primary records. Never guess an
    ancestor, overwrite existing embedded content, or look up unrelated posts.
    The final caller verifies all additions with _verified_reply_update().
    """
    main = core.find_primary_tweet_node(payload, url)
    if not isinstance(main, dict):
        return
    by_id: dict[str, dict] = {}
    for raw in sequence(obj(payload.get('includes')).get('tweets')):
        node = obj(raw)
        tid = valid_id(core._extract_metadata_from_node(node).get('tweet_id'))
        if tid:
            by_id[tid] = node
    chain: list[dict] = []
    seen = set()
    current = main
    for _ in range(32):
        meta = core._extract_metadata_from_node(current)
        refs = core._get_referenced_tweet_ids(current, 'replied_to')
        pid = valid_id(meta.get('in_reply_to_status_id')) or (valid_id(refs[0]) if refs else '')
        if not pid or pid in seen:
            break
        seen.add(pid)
        parent = by_id.get(pid)
        if parent is None:
            components = source_components.get(pid)
            if components is None:
                break
            candidate, _, _ = components
            parent = deepcopy(candidate)
            if valid_id(core._extract_metadata_from_node(parent).get('tweet_id')) != pid:
                break
            pmeta = core._extract_metadata_from_node(parent)
            expected_author = valid_user_id(meta.get('in_reply_to_user_id'))
            actual_author = valid_user_id(pmeta.get('author_id'))
            convo = valid_id(meta.get('conversation_id'))
            parent_convo = valid_id(pmeta.get('conversation_id'))
            if ((expected_author and actual_author != expected_author) or
                    (convo and parent_convo and convo != parent_convo)):
                break
            core._wtdq_merge_context(core, payload, deepcopy(components), pid)
            by_id[pid] = parent
        else:
            pmeta = core._extract_metadata_from_node(parent)
            expected_author = valid_user_id(meta.get('in_reply_to_user_id'))
            actual_author = valid_user_id(pmeta.get('author_id'))
            convo = valid_id(meta.get('conversation_id'))
            parent_convo = valid_id(pmeta.get('conversation_id'))
            if ((expected_author and actual_author != expected_author) or
                    (convo and parent_convo and convo != parent_convo)):
                break
        chain.append(parent)
        current = parent
    # WTD's offline reader can use a cached chain for ancestors above the
    # direct parent. Store only supplied/verified content, not error/timestamps.
    if len(chain) >= 2:
        grandparent_id = valid_id(core._extract_metadata_from_node(chain[1]).get('tweet_id'))
        if grandparent_id:
            existing_chains = obj(obj(payload.get('_pale_fire')).get('x_api_reply_chains'))
            previous = obj(existing_chains.get(grandparent_id))
            previous_ids = {valid_id(obj(x).get('id')) for x in sequence(previous.get('posts'))}
            candidate_items = []
            for node in chain[1:]:
                tid = valid_id(core._extract_metadata_from_node(node).get('tweet_id'))
                if tid in previous_ids:
                    continue
                inc = obj(payload.get('includes'))
                candidate_items.append((tid, {'data': deepcopy(node),
                                              'includes': {'users': deepcopy(sequence(inc.get('users'))),
                                                           'media': deepcopy(sequence(inc.get('media')))}},
                                        'browser_response_context'))
            if candidate_items and not previous:
                core._store_x_api_reply_chain(payload, grandparent_id,
                                              len(chain)-1, candidate_items)
            elif candidate_items and previous:
                # Existing cache posts are never replaced. The verified merge
                # routine will only consider genuine missing ancestor posts.
                updated_entry = deepcopy(previous)
                posts = updated_entry.setdefault('posts', [])
                for tid, post, source in candidate_items:
                    posts.append({'id': tid, 'source': source, 'payload': post})
                payload.setdefault('_pale_fire', {}).setdefault('x_api_reply_chains', {})[grandparent_id] = updated_entry


class _NoLocalQuoteResolver:
    blocked_ids: set[str] = set()
    def get(self, tid: str):
        return None


def collect_existing(core, asset_dir: Path, json_dir: Path, target: str):
    existing: dict[str, Path] = {}
    occupied: set[str] = set()
    manifest_path = core.snapshot_manifest_path(asset_dir)
    if manifest_path.exists():
        try:
            manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
        except (UnicodeError, ValueError) as exc:
            raise ImportErrorSafe(f'Existing snapshots.json is unreadable: {exc}') from exc
        if not isinstance(manifest, dict) or not isinstance(manifest.get('snapshots'), list):
            raise ImportErrorSafe('Existing snapshots.json structure invalid; refusing changes')
        if manifest.get('user') and string(manifest['user']).lower() != target.lower():
            raise ImportErrorSafe(f'Archive username mismatch: manifest={manifest["user"]} target={target}')
    else:
        manifest = {'user': target, 'snapshots': []}
    # Parse every actual file, not only manifest: avoids accidental overwrites.
    for path in sorted(json_dir.glob('*.json')):
        parsed = core.parse_snapshot_filename(path.name)
        if parsed:
            occupied.add(parsed[1])
        payload = core.load_snapshot_json(path)
        if not isinstance(payload, dict):
            continue
        metadata = core.extract_tweet_metadata(payload, 'https://twitter.com/i/status/' + (parsed[1] if parsed else '0'))
        tid = valid_id(metadata.get('tweet_id'))
        if tid:
            existing.setdefault(tid, path)
            occupied.add(tid)
    for entry in manifest['snapshots']:
        if not isinstance(entry, dict):
            continue
        filename = string(entry.get('json_filename'))
        if not filename:
            continue
        # A stale manifest entry alone is NOT evidence that the tweet is saved.
        # If the referenced JSON has disappeared, allow restoring it from the
        # supplied Response. Existing on-disk files remain protected, including
        # files that cannot be parsed (those need manual inspection).
        if not (json_dir / filename).is_file():
            continue
        match = re.search(r'/status/(\d+)', string(entry.get('original_url')))
        if match:
            occupied.add(match.group(1))
        parsed = core.parse_snapshot_filename(filename)
        if parsed:
            occupied.add(parsed[1])
    return manifest, existing, occupied




# The source of historical names and profile data is the user's own local WTD
# primary snapshots.  Browser Responses may describe an old tweet with today's
# screen name, avatar and profile; those values must not silently overwrite history.
# Restore the chosen historical user object AS A WHOLE; never merge fields
# from different dates or retain Response-only fields absent in that object.


def _local_primary_author(core, payload: dict, tweet_node: dict) -> tuple[str, dict]:
    """Identify the *primary* author's profile by numeric ID; ignore mentions."""
    legacy = obj(tweet_node.get('legacy'))
    user_result_node = obj(obj(obj(tweet_node.get('core')).get('user_results')).get('result'))
    uid = valid_user_id(tweet_node.get('author_id') or tweet_node.get('user_id_str')
                   or legacy.get('user_id_str') or user_result_node.get('rest_id')
                   or obj(tweet_node.get('user')).get('id_str'))
    if not uid:
        return '', {}
    for candidate in sequence(obj(payload.get('includes')).get('users')):
        candidate = obj(candidate)
        if valid_user_id(candidate.get('id') or candidate.get('id_str')) == uid:
            name = string(candidate.get('username') or candidate.get('screen_name')).strip()
            if name:
                p = deepcopy(candidate)
                p['id'] = uid
                p['username'] = name
                return uid, p
    old = obj(user_result_node.get('legacy')) or obj(tweet_node.get('user'))
    core_user = obj(user_result_node.get('core'))
    name = string(core_user.get('screen_name') or old.get('screen_name')
                  or tweet_node.get('screen_name') or legacy.get('screen_name')).strip()
    if not name:
        return uid, {}
    p = {'id': uid, 'username': name}
    if core_user.get('name') or old.get('name'):
        p['name'] = string(core_user.get('name') or old.get('name'))
    for field, dest in (
        ('description', 'description'), ('location', 'location'),
        ('url', 'url'), ('profile_image_url_https', 'profile_image_url'),
        ('profile_image_url', 'profile_image_url'), ('created_at', 'created_at'),
        ('protected', 'protected'), ('verified', 'verified'),
        ('entities', 'entities'),
    ):
        if field in old:
            p[dest] = deepcopy(old[field])
    if any(k in old for k in ('followers_count', 'friends_count', 'statuses_count')):
        p['public_metrics'] = {
            'followers_count': old.get('followers_count', 0),
            'following_count': old.get('friends_count', 0),
            'tweet_count': old.get('statuses_count', 0),
            'listed_count': old.get('listed_count', 0),
        }
    return uid, p


class LocalHistoricalProfiles:
    """Historical target-account profiles only; never changes existing JSON."""
    def __init__(self, core, json_dir: Path, archive_username: str):
        self.by_id: dict[str, list[tuple[datetime, dict]]] = defaultdict(list)
        anchored_ids: set[str] = set()
        for path in sorted(json_dir.glob('*.json')):
            parsed = core.parse_snapshot_filename(path.name)
            if not parsed:
                continue
            _timestamp, tid = parsed
            payload = core.load_snapshot_json(path)
            if not isinstance(payload, dict):
                continue
            node = core.find_primary_tweet_node(payload, core.reconstruct_original_url('i', tid))
            if not isinstance(node, dict):
                continue
            # The local file must actually represent this tweet as its primary.
            if valid_id(core._extract_metadata_from_node(node).get('tweet_id')) != tid:
                continue
            uid, profile = _local_primary_author(core, payload, node)
            if not uid or not profile.get('username'):
                continue
            if profile['username'].casefold() == archive_username.casefold():
                anchored_ids.add(uid)
            # Any valid local primary JSON may serve as a historical profile
            # sample, including browser Response imports and manually edited
            # files. No source allowlist, exclusion or verification marker.
            created = core._parse_tweet_created_at(core._tweet_node_created_at(node))
            if created is None:
                continue
            if created.tzinfo is None:
                created = created.replace(tzinfo=timezone.utc)
            self.by_id[uid].append((created.astimezone(timezone.utc), profile))
        if len(anchored_ids) > 1:
            raise ImportErrorSafe('本地历史 JSON 中归档用户名对应多个不同的作者 ID，拒绝猜测账号身份。')
        self.target_id = next(iter(anchored_ids), '')
        for entries in self.by_id.values():
            entries.sort(key=lambda item: item[0])

    def historical(self, author_id: str, created: datetime) -> dict | None:
        entries = self.by_id.get(author_id, [])
        if not entries:
            return None
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        created = created.astimezone(timezone.utc)
        # One nearest historical snapshot: prefer the latest not after the
        # tweet; otherwise use the earliest later snapshot.  All local JSON
        # sources follow the same rule, with no per-field verification filter.
        dates = [date for date, _ in entries]
        index = bisect_right(dates, created)
        return deepcopy(entries[index - 1 if index else 0][1])


def restore_target_profiles(payload: dict, target_id: str,
                            history: LocalHistoricalProfiles,
                            *, mention_stats: Counter | None = None) -> tuple[dict, int]:
    """Restore the target author's complete profile and verified-ID mention names.

    Each nested payload uses its own primary publish time where available;
    each included tweet uses its own publish time when choosing the historical
    display name of a mention. Only ``entities.mentions[].name`` is corrected
    for mentions whose numeric ID is exactly the verified target account ID.
    Preserve mention usernames, positions, tweet text, authors, relationships
    and media. Never substitute another user's profile or guess a missing name.
    """
    if not target_id:
        return payload, 0
    if not history.by_id.get(target_id) and mention_stats is None:
        return payload, 0
    changed = 0
    visited: set[int] = set()

    def tweet_published(tweet: dict, fallback_time: datetime | None) -> datetime | None:
        # WTD v2 nodes use ISO timestamps. Older embedded tweet nodes may use
        # Twitter's legacy created_at; iso_date supports both without guesses.
        created = tweet.get('created_at') or obj(tweet.get('legacy')).get('created_at')
        normalized = iso_date(created)
        if normalized:
            try:
                return datetime.fromisoformat(normalized.replace('Z', '+00:00'))
            except ValueError:
                pass
        return fallback_time

    def restore_mentions(tweet: dict, fallback_time: datetime | None) -> None:
        nonlocal changed
        mentions = sequence(obj(tweet.get('entities')).get('mentions'))
        if not mentions:
            return
        # Ignore the displayed @handle when establishing identity: an old
        # handle may have been acquired by a completely different account.
        matched = [mention for mention in mentions
                   if isinstance(mention, dict)
                   and valid_user_id(mention.get('id')) == target_id]
        if not matched:
            return
        published = tweet_published(tweet, fallback_time)
        sample = history.historical(target_id, published) if published else None
        historical_name = obj(sample).get('name')
        if not isinstance(historical_name, str) or not historical_name.strip():
            if mention_stats is not None:
                mention_stats['missing'] += len(matched)
            return  # No historical nickname: retain existing values.
        for mention in matched:
            if mention.get('name') != historical_name:
                mention['name'] = historical_name
                changed += 1
                if mention_stats is not None:
                    mention_stats['updated'] += 1
            elif mention_stats is not None:
                mention_stats['unchanged'] += 1

    def visit(node, fallback_time: datetime | None = None):
        nonlocal changed
        if isinstance(node, list):
            for child in node:
                visit(child, fallback_time)
            return
        if not isinstance(node, dict) or id(node) in visited:
            return
        visited.add(id(node))
        main = obj(node.get('data'))
        published = tweet_published(main, fallback_time)
        inc = obj(node.get('includes'))
        if published:
            old = history.historical(target_id, published)
            if old:
                for user in sequence(inc.get('users')):
                    if not isinstance(user, dict) or valid_user_id(user.get('id')) != target_id:
                        continue
                    # Replace the ENTIRE profile from one historical sample.
                    # Removing Response-only keys is essential: field-by-field
                    # updates would silently mix profile data from two dates.
                    replacement = deepcopy(old)
                    replacement['id'] = target_id  # keep the verified numeric identity
                    before = deepcopy(user)
                    if before != replacement:
                        changed += sum(
                            (key not in before or key not in replacement or
                             before[key] != replacement[key])
                            for key in before.keys() | replacement.keys()
                        )
                        user.clear()
                        user.update(replacement)
        # Mention names live on tweet entities, not in includes.users. Use the
        # actual publishing time of each included tweet rather than the root
        # tweet's date, which may differ in long reply or quote chains.
        if main:
            restore_mentions(main, published)
        for tweet in sequence(inc.get('tweets')):
            if isinstance(tweet, dict):
                restore_mentions(tweet, published)
        for child in node.values():
            if isinstance(child, (dict, list)):
                visit(child, published)
    visit(payload)
    return payload, changed


def print_historical_mention_report(per_tweet: dict[str, Counter],
                                    tweet_ids: list[str], *, scan: bool = False) -> None:
    totals = Counter()
    for tid in tweet_ids:
        totals.update(per_tweet.get(tid, Counter()))
    if not sum(totals.values()):
        return
    phase = '（扫描预览）' if scan else ''
    print(f'历史 @提及昵称恢复{phase}：修正 {totals["updated"]} 处；'
          f'原本正确 {totals["unchanged"]} 处；'
          f'缺少历史昵称 {totals["missing"]} 处（保持原值）。')


def print_historical_profile_report(field_changes: list[int], *, scan: bool = False) -> None:
    """Report real field replacements, not merely that restoration was requested.

    One count per newly imported primary snapshot; nested target-account user
    profiles inside that snapshot may also be restored and count as fields.
    """
    checked = len(field_changes)
    changed_json = sum(count > 0 for count in field_changes)
    unchanged_json = checked - changed_json
    if scan:
        print(f'历史资料恢复（扫描预览）：检查 {checked} 份待新增 JSON，'
              f'预计恢复资料 {changed_json} 份，未修改 {unchanged_json} 份；未写入文件。')
    else:
        print(f'历史资料恢复：检查 {checked} 份新增 JSON，'
              f'恢复资料 {changed_json} 份，未修改 {unchanged_json} 份。')


def payload_primary_username(snapshot: dict, fallback: str) -> str:
    primary = obj(snapshot.get('data'))
    author_id = valid_user_id(primary.get('author_id'))
    for u in sequence(obj(snapshot.get('includes')).get('users')):
        if valid_user_id(obj(u).get('id')) == author_id:
            name = string(obj(u).get('username')).strip()
            if name:
                return name
    return fallback or 'i'


def _local_root_author(core, path: Path, root_id: str, *,
                       accept_reply: bool = False) -> tuple[str, str, str]:
    """Independently verify a local WTD primary snapshot's ID and author identity.

    A manifest entry or original URL is not enough to authorize importing other
    people's replies. Require a real JSON file with an extractable primary post
    and a matching author user profile. Fail closed on incomplete records.
    """
    payload = core.load_snapshot_json(path)
    if not isinstance(payload, dict):
        return '', '', 'unreadable local JSON'
    url = core.reconstruct_original_url('i', root_id)
    node = core.find_primary_tweet_node(payload, url)
    if not isinstance(node, dict):
        return '', '', 'cannot locate primary tweet'
    metadata = core._extract_metadata_from_node(node)
    if valid_id(metadata.get('tweet_id')) != root_id:
        return '', '', 'primary tweet ID does not match filename'
    parent_id = valid_id(metadata.get('in_reply_to_status_id'))
    conv_raw = string(metadata.get('conversation_id')).strip()
    if accept_reply:
        if not parent_id:
            return '', '', 'local snapshot is not an ordinary reply'
        if not valid_id(conv_raw) or conv_raw == root_id:
            return '', '', 'local reply has no valid distinct conversation_id'
    else:
        if parent_id:
            return '', '', 'local snapshot is itself a reply, not a root'
        if conv_raw and conv_raw != root_id:
            return '', '', 'local root has a different conversation_id'
    if metadata.get('is_repost') == 'true':
        return '', '', 'local snapshot represents a repost'

    legacy = obj(node.get('legacy'))
    profile = obj(obj(obj(node.get('core')).get('user_results')).get('result'))
    primary_id = valid_user_id(node.get('author_id') or legacy.get('user_id_str')
                          or profile.get('rest_id') or obj(node.get('user')).get('id_str'))
    if not primary_id:
        return '', '', 'local root has no reliable author ID'
    # Prefer an exact author-id match in v2 includes.users. Do not trust the
    # filename, URL or unrelated users (including mentioned / quoted authors).
    usernames = set()
    for user in sequence(obj(payload.get('includes')).get('users')):
        user = obj(user)
        if valid_user_id(user.get('id') or user.get('id_str')) == primary_id:
            name = string(user.get('username') or user.get('screen_name')).strip()
            if name:
                usernames.add(name.casefold())
    # Legacy/GraphQL root author: only accept a user embedded in this *root*
    # node, and cross-check its numeric identity where supplied.
    if profile:
        p_id = valid_user_id(profile.get('rest_id'))
        if p_id and p_id != primary_id:
            return '', '', 'embedded root profile author ID mismatch'
        name = string(obj(profile.get('core')).get('screen_name') or
                      obj(profile.get('legacy')).get('screen_name')).strip()
        if name:
            usernames.add(name.casefold())
    embedded_user = obj(node.get('user'))
    if embedded_user:
        u_id = valid_user_id(embedded_user.get('id_str') or embedded_user.get('rest_id'))
        if u_id and u_id != primary_id:
            return '', '', 'embedded root author ID mismatch'
        name = string(embedded_user.get('screen_name')).strip()
        if name:
            usernames.add(name.casefold())
    direct_name = string(node.get('screen_name') or legacy.get('screen_name')).strip()
    if direct_name:
        usernames.add(direct_name.casefold())
    # A historical tweet may carry an old or changed screen name; only the
    # validated numeric author ID is authoritative for archive ownership.
    return (sorted(usernames)[0] if usernames else ''), primary_id, ''


def verify_local_roots(core, mains: dict[str, dict], existing: dict[str, Path],
                       target: str, target_author_id: str) -> tuple[dict[str, str], dict[str, str]]:
    """Verify on-disk local root content; return verified roots and failures.

    Failure messages are joined to EVERY captured reply in the caller so an
    error is never reported with just an unhelpful root tweet ID.
    """
    root_ids = sorted({
        valid_id(obj(tweet.get('legacy')).get('conversation_id_str'))
        for tweet in mains.values()
        if valid_id(obj(tweet.get('legacy')).get('in_reply_to_status_id_str'))
        and valid_id(obj(tweet.get('legacy')).get('conversation_id_str'))
        and valid_id(obj(tweet.get('legacy')).get('conversation_id_str')) != tweet_id(tweet)
    }, key=int)
    verified: dict[str, str] = {}
    failed: dict[str, str] = {}
    for root_id in root_ids:
        path = existing.get(root_id)
        if not path or not path.is_file():
            failed[root_id] = 'no local WTD root snapshot; cannot verify conversation ownership'
            continue
        author, author_id, issue = _local_root_author(core, path, root_id)
        if issue:
            failed[root_id] = f'local root not usable ({issue})'
            continue
        if author_id != target_author_id:
            failed[root_id] = 'local root author ID differs from verified target author ID'
            continue
        captured = mains.get(root_id)
        if captured and user_id(captured) != author_id:
            failed[root_id] = 'local and captured root author IDs disagree'
            continue
        verified[root_id] = author_id
    if len(set(verified.values())) > 1:
        raise ImportErrorSafe('Verified local roots claim different author IDs for '
                              f'@{target}; refusing ambiguous archive identity')
    return verified, failed


def verify_local_reply_anchors(core, mains: dict[str, dict],
                               existing: dict[str, Path], target_author_id: str,
                               excluded_ids: set[str] | None = None) -> dict[str, str]:
    """Verify locally saved TARGET replies referenced as parents by Responses.

    Only a real, indexed independent WTD primary JSON can authorize admitting
    other authors' descendants. Check the exact primary tweet ID, numeric
    author and author profile, ordinary-reply status and conversation ID.
    Never let a mention, quoted card, shared conversation ID, stale manifest,
    foreign local reply, or excluded tweet act as an anchor. Read-only.
    """
    excluded = excluded_ids or set()
    needed = {
        valid_id(obj(tweet.get('legacy')).get('in_reply_to_status_id_str'))
        for tweet in mains.values()
    } - set(mains) - excluded
    anchors: dict[str, str] = {}
    for parent_id in sorted(needed - {''}, key=int):
        path = existing.get(parent_id)
        if path is None or not path.is_file():
            continue
        try:
            _name, author_id, issue = _local_root_author(
                core, path, parent_id, accept_reply=True)
            if issue or author_id != target_author_id:
                continue
            payload = core.load_snapshot_json(path)
            # WTD v2 has a direct data primary. Do not accidentally promote an
            # includes.tweets entry found by the generic finder into a local
            # standalone reply anchor when the real primary has another ID.
            direct_primary = obj(obj(payload).get('data'))
            direct_id = valid_id(core._extract_metadata_from_node(direct_primary).get('tweet_id'))
            if direct_id and direct_id != parent_id:
                continue
            node = core.find_primary_tweet_node(
                payload, core.reconstruct_original_url('i', parent_id))
            meta = obj(core._extract_metadata_from_node(node))
            conversation_id = valid_id(meta.get('conversation_id'))
            if conversation_id and conversation_id != parent_id:
                anchors[parent_id] = conversation_id
        except (OSError, ValueError, KeyError, TypeError):
            # Invalid local files are never silently treated as a valid anchor.
            continue
    return anchors


def unverified_reply_errors(mains: dict[str, dict], failed_roots: dict[str, str],
                            sources: dict[str, set[str]]) -> tuple[list[dict], int]:
    """Keep precise failed tweet IDs internally, print concise Chinese by root."""
    errors: list[dict] = []
    blocked_count = 0
    for root_id, reason in sorted(failed_roots.items(), key=lambda pair: int(pair[0])):
        affected = sorted(
            ((tid, tweet) for tid, tweet in mains.items()
             if valid_id(obj(tweet.get('legacy')).get('conversation_id_str')) == root_id
             and valid_id(obj(tweet.get('legacy')).get('in_reply_to_status_id_str'))),
            key=lambda pair: int(pair[0]),
        )
        if not affected:
            errors.append({'kind': 'root_missing', 'root': root_id,
                           'reason': reason, 'tweet': '', 'sources': []})
            continue
        for tid, tweet in affected:
            errors.append({'kind': 'root_missing', 'root': root_id, 'reason': reason,
                           'tweet': tid, 'sources': sorted(sources.get(tid, []))})
            blocked_count += 1
    return errors, blocked_count


def verify_local_ancestor(core, json_dir: Path, existing: dict[str, Path],
                          missing_id: str) -> tuple[bool, bool]:
    """Check a missing Response ancestor against a REAL WTD primary JSON.

    `existing` indexes recognized on-disk tweets, but a filename can exist
    without having been indexed; inspect exact-ID snapshot filenames as well.
    Do not confuse a stale manifest entry or an unrelated nested tweet with
    a valid independent local snapshot. No file is written or altered.

    Returns (valid_local_post, matching_filename_exists).
    """
    paths: list[Path] = []
    indexed_path = existing.get(missing_id)
    if indexed_path is not None:
        paths.append(indexed_path)
    paths.extend(sorted(json_dir.glob(f'*_{missing_id}.json')))
    seen: set[Path] = set()
    found_file = False
    for path in paths:
        if path in seen:
            continue
        seen.add(path)
        if not path.is_file():
            continue
        found_file = True
        try:
            payload = core.load_snapshot_json(path)
            if not isinstance(payload, dict):
                continue
            # Core's finder may fall back to a different tweet in malformed
            # input. Explicitly require the primary to have the wanted ID.
            url = core.reconstruct_original_url('i', missing_id)
            node = core.find_primary_tweet_node(payload, url)
            if not isinstance(node, dict):
                continue
            meta = core._extract_metadata_from_node(node)
            if valid_id(meta.get('tweet_id')) == missing_id:
                return True, True
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return False, found_file


def missing_ancestor_warning(tid: str, tweet: dict, missing_ancestor_id: str,
                             sources: dict[str, set[str]], local_invalid: bool = False) -> dict:
    """Retain affected reply and source for grouped diagnostic output."""
    return {'kind': 'ancestor_missing', 'tweet': tid,
            'missing': missing_ancestor_id, 'local_invalid': local_invalid,
            'sources': sorted(sources.get(tid, []))}


def _short_source_labels(paths: set[str] | list[str]) -> list[str]:
    """Show only filenames; disambiguate equal basenames from different folders."""
    paths = sorted({str(p) for p in paths if p})
    by_name: dict[str, list[Path]] = defaultdict(list)
    for value in paths:
        p = Path(value)
        # Windows paths don't have native separators on Linux during tests.
        name = value.replace('\\', '/').rsplit('/', 1)[-1]
        by_name[name.casefold()].append(p)
    labels = []
    for name, items in sorted(by_name.items()):
        if len(items) == 1:
            labels.append(str(items[0]).replace('\\', '/').rsplit('/', 1)[-1])
        else:
            # Very rare duplicate names: show the final containing folder too.
            for p in items:
                value = str(p).replace('\\', '/')
                parts = value.split('/')
                labels.append('/'.join(parts[-2:]) if len(parts) >= 2 else value)
    return labels


def _root_error_in_chinese(reason: str) -> str:
    if reason.startswith('no local WTD root snapshot'):
        return '本地没有可验证的根推文'
    if 'differs from target' in reason:
        return '本地根推文作者与目标账号不符'
    if 'authors disagree' in reason:
        return '根推文的作者信息互相矛盾'
    if reason.startswith('local root not usable'):
        return '本地根推文数据无法通过校验'
    return '根推文验证失败'


def show_tweet_category_details(categories: list[tuple[str, set[str]]],
                                tweets: dict[str, dict]) -> None:
    """Print each nonempty summary category as concrete tweet IDs and URLs.

    This reports existing decisions only; it does not modify selection,
    validation, source Responses or any archived files.
    """
    for label, ids in categories:
        if not ids:
            continue
        print(f'{label}明细（{len(ids)} 条）：')
        for tid in sorted(ids, key=int):
            author = user_name(obj(tweets.get(tid)))
            # Only ASCII identifiers and URLs are added, so a Windows console
            # does not fail when a captured tweet contains unencodable emoji.
            author_label = f' @{author}' if author else ''
            url = (f'https://x.com/{author}/status/{tid}' if author and USER_RE.fullmatch(author)
                   else f'https://x.com/i/web/status/{tid}')
            print(f'  - {tid}{author_label}  {url}')


def show_diagnostics(info: list, warnings: list, errors: list,
                     verified_roots: int = 0, normal_context: int = 0,
                     local_ancestor_count: int = 0,
                     local_ancestor_replies: int = 0) -> None:
    """Short console diagnostics grouped by root/ancestor and source filename.

    Ordinary local-root confirmations are one count, not a warning per reply.
    The source files themselves are never changed.
    """
    # Routine successes are already accounted for by the import/context summary.
    # Keep specific warnings/errors, never duplicate the success statistics.
    # Keep genuinely useful informational messages; no repeated success spam.
    if info:
        for item in info:
            print(f'提示：{item}')

    missing_groups: dict[str, dict] = {}
    other_warnings = []
    for item in warnings:
        if isinstance(item, dict) and item.get('kind') == 'ancestor_missing':
            g = missing_groups.setdefault(item['missing'], {'tweets': set(), 'sources': set(), 'local_invalid': False})
            g['tweets'].add(item['tweet'])
            g['sources'].update(item.get('sources', []))
            g['local_invalid'] = g['local_invalid'] or bool(item.get('local_invalid'))
        else:
            other_warnings.append(item)
    if missing_groups or other_warnings:
        affected = sum(len(g['tweets']) for g in missing_groups.values()) + len(other_warnings)
        print(f'\n警告：{affected} 条提示（不妨碍其余推文导入）')
        for missing, group in sorted(missing_groups.items(), key=lambda kv: int(kv[0])):
            status = ('本地有同 ID 的 JSON，但内容无法验证' if group['local_invalid']
                      else '当前 Response 和本地归档均未找到上级正文')
            print(f'  上级推文 {missing}：{status}；影响 {len(group["tweets"])} 条回复，ID 已保留')
            for filename in _short_source_labels(group['sources']):
                print(f'    - {filename}')
        for item in other_warnings:
            if isinstance(item, dict):
                print(f'  {item.get("reason", "需检查的输入文件")}:')
                for filename in _short_source_labels(item.get('sources', [])):
                    print(f'    - {filename}')
            else:
                print(f'  {item}')

    failed_roots: dict[str, dict] = {}
    other_errors = []
    for item in errors:
        if isinstance(item, dict) and item.get('kind') == 'root_missing':
            g = failed_roots.setdefault(item['root'],
                    {'tweets': set(), 'sources': set(), 'reason': item.get('reason', '')})
            if item.get('tweet'):
                g['tweets'].add(item['tweet'])
            g['sources'].update(item.get('sources', []))
        else:
            other_errors.append(item)
    if failed_roots or other_errors:
        affected = sum(len(g['tweets']) for g in failed_roots.values()) + len(other_errors)
        print(f'\n错误：{affected} 条推文/文件未正常导入')
        for root, group in sorted(failed_roots.items(), key=lambda kv: int(kv[0])):
            print(f'  根推文 {root}：{_root_error_in_chinese(group["reason"])}，'
                  f'{len(group["tweets"])} 条回复未导入')
            for filename in _short_source_labels(group['sources']):
                print(f'    - {filename}')
        for item in other_errors:
            if isinstance(item, dict):
                print(f'  {item.get("reason", "输入或转换失败")}:')
                for filename in _short_source_labels(item.get('sources', [])):
                    print(f'    - {filename}')
            else:
                print(f'  {item}')


def update_manifest(core, manifest: dict, asset_dir: Path, json_dir: Path, target: str,
                    newly_added: list, *, change_report: dict | None = None):
    """Preserve existing entries, add unlisted files, and repair *missing* pointers.

    Identity is the tweet ID, not JSON filename. A record listed in an old
    manifest but absent from disk can be re-imported without creating a second
    manifest entry for that same tweet.
    """
    saved = deepcopy(manifest)
    by_id: dict[str, int] = {}
    registered_names = set()
    for index, item in enumerate(saved['snapshots']):
        if not isinstance(item, dict):
            continue
        filename = string(item.get('json_filename'))
        if filename:
            registered_names.add(filename)
        url_match = re.search(r'/status/(\d+)', string(item.get('original_url')))
        parsed = core.parse_snapshot_filename(filename)
        tid = (url_match.group(1) if url_match else '') or (parsed[1] if parsed else '')
        if tid:
            by_id.setdefault(tid, index)

    # Enumerate actual valid snapshot files, not just files added this run.
    # This brings previously-unlisted local JSON into WTD's manifest as well.
    for path in sorted(json_dir.glob('*.json')):
        parsed = core.parse_snapshot_filename(path.name)
        if not parsed:
            continue
        ts, tid = parsed
        payload = core.load_snapshot_json(path)
        if not isinstance(payload, dict):
            continue
        meta = core.extract_tweet_metadata(payload, core.reconstruct_original_url('i', tid))
        if string(meta.get('tweet_id')) != tid:
            continue
        author = ''
        data = obj(payload.get('data'))
        aid = string(data.get('author_id'))
        for profile in sequence(obj(payload.get('includes')).get('users')):
            if string(obj(profile).get('id')) == aid:
                author = string(obj(profile).get('username'))
                break
        origin = core.reconstruct_original_url(author or 'i', tid)
        if tid in by_id:
            entry = saved['snapshots'][by_id[tid]]
            listed = string(entry.get('json_filename'))
            # Repair only a missing source file; never replace an existing
            # manifest pointer that may be an intentional historical version.
            if not listed or not (json_dir / listed).is_file():
                entry.update({'timestamp': ts, 'original_url': origin,
                              'json_filename': path.name})
                registered_names.add(path.name)
            continue
        if path.name in registered_names:
            continue
        saved['snapshots'].append({'timestamp': ts, 'original_url': origin,
                                   'json_filename': path.name})
        by_id[tid] = len(saved['snapshots']) - 1
        registered_names.add(path.name)

    # Update the manifest atomically. Do not create .bak backup files.
    # A no-op import does not rewrite an already-current manifest.
    if change_report is not None:
        change_report['updated'] = saved != manifest
    if saved == manifest:
        return len(saved['snapshots'])
    manifest_path = core.snapshot_manifest_path(asset_dir)
    asset_dir.mkdir(parents=True, exist_ok=True)
    tmp = None
    try:
        with tempfile.NamedTemporaryFile('w', dir=asset_dir, encoding='utf-8',
                                         prefix='.browser-manifest-', suffix='.tmp',
                                         delete=False) as fh:
            tmp = Path(fh.name)
            json.dump(saved, fh, ensure_ascii=False, indent=2)
            fh.write('\n')
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, manifest_path)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)
    return len(saved['snapshots'])



# --- v23: run quote + reply-chain JSON recovery between import and media/HTML ---

def _atomic_repair_json_without_backup(path: Path, before: bytes, data: dict) -> None:
    """Verify unchanged input, then atomically replace JSON; never create .bak files.

    Both post-import repair stages keep their existing identity/context checks;
    this writer only changes how their verified result is committed to disk.
    """
    path = Path(path)
    content = (json.dumps(data, ensure_ascii=False, indent=2) + '\n').encode('utf-8')
    if json.loads(content) != data:
        raise ImportErrorSafe('修复结果序列化校验失败')
    if path.read_bytes() != before:
        raise ImportErrorSafe('JSON 在修复期间发生变化，拒绝覆盖')
    temp = None
    try:
        with tempfile.NamedTemporaryFile('wb', dir=path.parent,
                                         prefix='.import-repair-', suffix='.tmp',
                                         delete=False) as handle:
            temp = Path(handle.name)
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        if path.read_bytes() != before:
            raise ImportErrorSafe('写回前 JSON 已发生变化，拒绝覆盖')
        os.replace(temp, path)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def _repair_quotes_online(core, chosen: list, json_dir: Path, depth: int,
                          auths, access_index,
                          *, excluded_ids: set[str] | None = None) -> Counter:
    """⑦ On newly imported JSON ONLY, try Wayback, then optional X API.

    WTD's stock quote CLI always searches local files first. Use its validated
    source/merge helpers, not its all-sources driver, to avoid that overlap.
    """
    counts = Counter()
    positive_lookups: dict[str, tuple] = {}
    for record in chosen:
        path = Path(record.json_path)
        if not path.is_file():
            continue
        counts['checked'] += 1
        current_counts = Counter()
        try:
            if path.is_symlink() or path.resolve().parent != json_dir.resolve():
                raise ImportErrorSafe('JSON 路径超出当前归档，或是符号链接')
            before = path.read_bytes()
            original = json.loads(before.decode('utf-8-sig'))
            parsed = core.parse_snapshot_filename(path.name)
            main = core.find_primary_tweet_node(original, record.original_url)
            if not (parsed and isinstance(main, dict) and
                    valid_id(core._extract_metadata_from_node(main).get('tweet_id')) == parsed[1]):
                raise ImportErrorSafe('引用修复主推文身份验证失败')
            working = deepcopy(original)
            main = core.find_primary_tweet_node(working, record.original_url)
            pending = deque([(main, 1)])
            visited = set()
            changed = False
            while pending:
                node, level = pending.popleft()
                nid = valid_id(core._extract_metadata_from_node(node).get('tweet_id'))
                if level > depth or nid in visited:
                    continue
                visited.add(nid)
                supported = set(core._get_referenced_tweet_ids(node, 'quoted'))
                for qid in core._wtdq_quote_ids(core, node):
                    if excluded_ids and qid in excluded_ids:
                        current_counts['excluded'] += 1
                        continue
                    if qid not in supported:
                        current_counts['unsupported_edge'] += 1
                        continue
                    if qid == nid:
                        current_counts['invalid'] += 1
                        continue
                    if core._wtdq_embedded(core, working, qid):
                        current_counts['already'] += 1
                    else:
                        if core.find_tweet_node_by_id(working, qid) is not None:
                            current_counts['incomplete_existing'] += 1
                            continue
                        found, source = positive_lookups.get(qid, (None, ''))
                        if not found:
                            current_counts['wayback_queries'] += 1
                            author = core._resolve_referenced_tweet_author_info(
                                working, node, 'quoted', qid)[0]
                            wb, _, _ = core.fetch_wayback_tweet_payload(qid, author, record.timestamp)
                            found = core._wtdq_source_components(core, wb, qid) if wb else None
                            source = 'wayback' if found else ''
                            if not found and auths:
                                response, _, _ = core.fetch_x_api_tweet_payload_with_auths(
                                    auths, qid, access_index=access_index, author_hint=author)
                                found = core._wtdq_source_components(core, response, qid) if response else None
                                source = 'x_api' if found else ''
                            if found:
                                positive_lookups[qid] = (found, source)
                        if not found:
                            current_counts['missing'] += 1
                            continue
                        core._wtdq_merge_context(core, working, deepcopy(found), qid)
                        current_counts['recovered_' + source] += 1
                        changed = True
                    if level < depth:
                        qnode = core.find_tweet_node_by_id(working, qid)
                        if isinstance(qnode, dict):
                            pending.append((qnode, level + 1))
            if changed:
                if working.get('data') != original.get('data'):
                    raise ImportErrorSafe('引用补全修改了主推文，拒绝写回')
                _atomic_repair_json_without_backup(path, before, working)
                current_counts['updated'] += 1
            counts.update(current_counts)
        except Exception as exc:
            counts['errors'] += 1
            print(f'警告：{path.name} 引用补全失败：{type(exc).__name__}: {exc}', flush=True)
    return counts



def check_local_quote_support(core) -> None:
    """Check WTD's quote conversion/validation helpers before any import."""
    required = ('_wtdq_source_components', '_wtdq_embedded', '_wtdq_merge_context',
                '_wtdq_quote_ids')
    missing = [name for name in required if not callable(getattr(core, name, None))]
    if missing:
        raise ImportErrorSafe('当前 download_archive.py 缺少引用补全所需函数：'
                              + ', '.join(missing) + '。请确认 WTD 已包含引用修复功能。')


def check_post_repair_support(core) -> None:
    """Reject an incomplete installation before changing any archive JSON."""
    check_local_quote_support(core)
    required = ('repair_reply_chain_for_snapshot_record', 'find_primary_tweet_node',
                'find_tweet_node_by_id', '_find_referenced_tweet_nodes',
                '_get_referenced_tweet_ids', '_extract_metadata_from_node',
                'parse_snapshot_filename', 'load_snapshot_records',
                'build_local_tweet_snapshot_index', 'iter_local_snapshot_payloads_for_tweet',
                'fetch_wayback_tweet_payload', 'snapshot_has_reply_chain_seed',
                'extract_tweet_content', 'ReplyChainLookupContext',
                'fetch_x_api_tweet_payload_with_auths')
    absent = [name for name in required if not callable(getattr(core, name, None))]
    if absent:
        raise ImportErrorSafe('WTD 版本缺少自动补全所需函数：' + ', '.join(absent))


# --- v31: report actual reply-content recovery separately from cache-only rewrites ---

# _WTD_NESTED_REPLY_CACHE_V2_BEGIN
_WTD_NESTED_REPLY_CACHE_V2 = True


def _wtd_nested_reply_content_index(core, root: dict) -> dict:
    """Index real tweet bodies in includes and recursively embedded reply caches.

    Unlike the old one-level scanner, this sees C in A -> B -> C when C is
    preserved inside B's cached payload. Parent-edge validation happens in the
    caller; a bare referenced ID is never accepted as a recovered body.
    """
    if not isinstance(root, dict):
        return {}
    index = {}
    seen_nodes = set()
    seen_payloads = set()
    stack = [(root, 0)]
    inspected = 0

    def add_node(node, expected_id=''):
        if not isinstance(node, dict):
            return
        meta = core._extract_metadata_from_node(node)
        tid = str(meta.get('tweet_id') or '').strip()
        if not (tid.isascii() and tid.isdigit() and 5 <= len(tid) <= 25):
            return
        if expected_id and tid != expected_id:
            return
        text = core._extract_tweet_text_from_node(node)
        attachments = node.get('attachments')
        attachments = attachments if isinstance(attachments, dict) else {}
        keys = attachments.get('media_keys')
        has_media = isinstance(keys, list) and bool(keys)
        legacy = node.get('legacy')
        legacy = legacy if isinstance(legacy, dict) else {}
        for container in (node, legacy):
            for field in ('entities', 'extended_entities'):
                info = container.get(field)
                if isinstance(info, dict) and isinstance(info.get('media'), list) and info['media']:
                    has_media = True
        if not ((isinstance(text, str) and text.strip()) or has_media):
            return
        identity = id(node)
        if identity not in seen_nodes:
            index.setdefault(tid, []).append(node)
            seen_nodes.add(identity)

    while stack:
        payload, level = stack.pop()
        if not isinstance(payload, dict) or id(payload) in seen_payloads:
            continue
        if level > 32:
            raise RuntimeError('回复链缓存嵌套层数超过安全上限，拒绝覆盖旧 JSON')
        inspected += 1
        if inspected > 20000:
            raise RuntimeError('回复链缓存节点超过安全上限，拒绝覆盖旧 JSON')
        seen_payloads.add(id(payload))
        inc = payload.get('includes')
        inc = inc if isinstance(inc, dict) else {}
        for node in inc.get('tweets', []) if isinstance(inc.get('tweets'), list) else []:
            add_node(node)
        pale = payload.get('_pale_fire')
        pale = pale if isinstance(pale, dict) else {}
        chains = pale.get('x_api_reply_chains')
        chains = chains if isinstance(chains, dict) else {}
        for entry in chains.values():
            if not isinstance(entry, dict):
                continue
            posts = entry.get('posts')
            if not isinstance(posts, list):
                continue
            for post in posts:
                if not isinstance(post, dict):
                    continue
                pid = str(post.get('id') or '').strip()
                source = post.get('payload')
                if not (pid.isascii() and pid.isdigit() and 5 <= len(pid) <= 25 and
                        isinstance(source, dict)):
                    continue
                node = core.find_tweet_node_by_id(source, pid)
                add_node(node, pid)
                stack.append((source, level + 1))
    return index


def _wtd_nested_reply_find_ancestors(core, payload, original_url, *,
                                    limit=32, first_missing=False):
    """Walk verified parent edges; choose matching content when IDs repeat.

    The old version silently missed ancestors inside a cached ancestor's own
    _pale_fire block. Comparing real reachable bodies fixes false updates.
    """
    primary = core.find_primary_tweet_node(payload, original_url)
    if not isinstance(primary, dict):
        return '' if first_missing else set()
    index = _wtd_nested_reply_content_index(core, payload)
    found = set()
    seen = set()
    current = primary
    for _ in range(min(max(int(limit), 0), 32)):
        meta = core._extract_metadata_from_node(current)
        parents = core._get_referenced_tweet_ids(current, 'replied_to')
        candidate = str(meta.get('in_reply_to_status_id') or '').strip()
        if not candidate and parents:
            candidate = str(parents[0] or '').strip()
        if not (candidate.isascii() and candidate.isdigit() and 5 <= len(candidate) <= 25):
            break
        if candidate in seen:
            break
        seen.add(candidate)
        expected_author = str(meta.get('in_reply_to_user_id') or '').strip()
        expected_conversation = str(meta.get('conversation_id') or '').strip()
        match = None
        for node in index.get(candidate, ()):
            parent_meta = core._extract_metadata_from_node(node)
            actual_author = str(parent_meta.get('author_id') or '').strip()
            actual_conversation = str(parent_meta.get('conversation_id') or '').strip()
            if expected_author and actual_author and expected_author != actual_author:
                continue
            if (expected_conversation and actual_conversation and
                    expected_conversation != actual_conversation):
                continue
            match = node
            break
        if match is None:
            return candidate if first_missing else found
        found.add(candidate)
        current = match
    return '' if first_missing else found
# _WTD_NESTED_REPLY_CACHE_V2_END


def _reply_stage_real_ancestor_ids(core, payload: dict, original_url: str) -> set[str]:
    """Verified ancestors; nested caches already recovered count as present."""
    return _wtd_nested_reply_find_ancestors(core, payload, original_url)



def _reply_stage_change_summary(core, before: dict, after: dict,
                                original_url: str, tweet_id: str) -> dict:
    """Return mutually exclusive report category for one successfully written JSON."""
    previous = _reply_stage_real_ancestor_ids(core, before, original_url)
    present = _reply_stage_real_ancestor_ids(core, after, original_url)
    added = sorted(present - previous, key=int)
    removed = sorted(previous - present, key=int)
    old_chains = obj(obj(before.get('_pale_fire')).get('x_api_reply_chains'))
    new_chains = obj(obj(after.get('_pale_fire')).get('x_api_reply_chains'))
    cache_changed = old_chains != new_chains
    only_timestamp = (cache_changed and
                      _strip_cache_times_for_report(before) ==
                      _strip_cache_times_for_report(after))
    if added:
        category = 'recovered'
    elif cache_changed and _without_reply_stage_cache(before) == _without_reply_stage_cache(after):
        category = 'cache_only'
    else:
        category = 'other'
    return {'tweet_id': tweet_id, 'category': category, 'added': added,
            'removed': removed, 'cache_changed': cache_changed,
            'only_timestamp': bool(only_timestamp)}


def _without_reply_stage_cache(payload: dict) -> dict:
    data = deepcopy(payload)
    pf = data.get('_pale_fire')
    if isinstance(pf, dict):
        pf.pop('x_api_reply_chains', None)
        if not pf:
            data.pop('_pale_fire', None)
    return data


def _reply_recovery_source(proposed: dict, tweet_id: str) -> str:
    """Use source labels recorded on WTD's actual fetched reply-chain posts."""
    chains = obj(obj(proposed.get('_pale_fire')).get('x_api_reply_chains'))
    for entry in chains.values():
        for raw_post in sequence(obj(entry).get('posts')):
            post = obj(raw_post)
            if valid_id(post.get('id')) != tweet_id:
                continue
            source = string(post.get('source')).casefold()
            if 'local_json' in source or source in ('local', 'browser_response_or_local'):
                return 'local'
            if 'wayback' in source:
                return 'wayback'
            if 'x_api' in source or source.startswith('conversation_recovery:x'):
                return 'x_api'
    return 'other'


def _missing_reply_ancestor_id(core, payload: dict, url: str, depth: int = 8) -> str:
    """First truly absent ancestor (embedded reply-cache bodies count as present)."""
    return _wtd_nested_reply_find_ancestors(
        core, payload, url, limit=depth, first_missing=True)



def print_reply_stage_repair_report(details: list[dict], updated: int,
                                    missing: int, failed: int,
                                    *, use_x_api: bool = False,
                                    missing_unknown: int = 0) -> None:
    recovered = Counter()
    for item in details:
        recovered.update(item.get('sources', {}))
    cleared = sum(item.get('cleared_error_records', len(item.get('cleared', [])))
                  for item in details)
    line = f'上级回复补全：Wayback 恢复 {recovered["wayback"]} 条，'
    if use_x_api or recovered['x_api']:
        line += f'X API 恢复 {recovered["x_api"]} 条，'
    if recovered['other']:
        line += f'其他来源恢复 {recovered["other"]} 条，'
    missing_note = (f'至少 {missing} 条（另有 {missing_unknown} 份无法确认）'
                    if missing_unknown else f'{missing} 条')
    line += (f'清理过期记录 {cleared} 条，仍缺 {missing_note}，'
             f'更新 JSON {updated} 份，跳过/失败 {failed} 项。')
    print(line)




def _verified_reply_update(core, old: dict, proposed: dict, url: str) -> tuple[dict, list[str], list[str]]:
    """Only merge newly verified ancestors and resolved stale errors.

    Ignore cache timestamps, failed lookups and cache-only re-fetches entirely.
    Never replace existing includes, cache posts, or unrelated metadata.
    """
    old_ids = _reply_stage_real_ancestor_ids(core, old, url)
    candidate_ids = _reply_stage_real_ancestor_ids(core, proposed, url)
    candidates = candidate_ids - old_ids
    result = deepcopy(old)

    if candidates:
        original_includes = old.get('includes')
        source_includes = obj(proposed.get('includes'))
        if original_includes is None:
            result['includes'] = {}
        elif not isinstance(original_includes, dict):
            raise ImportErrorSafe('includes 结构异常，拒绝修改')
        out_inc = result['includes']
        source_tweets = sequence(source_includes.get('tweets'))
        old_tweets = sequence(obj(old.get('includes')).get('tweets'))
        existing_tweet_ids = {valid_id(core._extract_metadata_from_node(t).get('tweet_id'))
                              for t in old_tweets if isinstance(t, dict)}
        inserted = []
        for raw in source_tweets:
            if not isinstance(raw, dict):
                continue
            tid = valid_id(core._extract_metadata_from_node(raw).get('tweet_id'))
            if tid not in candidates or tid in existing_tweet_ids:
                continue
            out_inc.setdefault('tweets', []).append(deepcopy(raw))
            existing_tweet_ids.add(tid)
            inserted.append(raw)
        # Preserve all old included users/media. Add only dependencies of new tweets.
        needed_users = {valid_user_id(core._extract_metadata_from_node(t).get('author_id'))
                        for t in inserted}
        needed_media = set()
        for tweet in inserted:
            attachments = obj(tweet.get('attachments'))
            needed_media.update(string(x) for x in sequence(attachments.get('media_keys')))
        for field, id_field, wanted in (('users', 'id', needed_users),
                                        ('media', 'media_key', needed_media)):
            old_items = obj(old.get('includes')).get(field)
            if old_items is not None and not isinstance(old_items, list):
                raise ImportErrorSafe(f'includes.{field} 结构异常，拒绝修改')
            prior = {string(obj(v).get(id_field)) for v in sequence(old_items)}
            for item in sequence(source_includes.get(field)):
                identifier = string(obj(item).get(id_field))
                if identifier and identifier in wanted and identifier not in prior:
                    out_inc.setdefault(field, []).append(deepcopy(item))
                    prior.add(identifier)

        # A newly discovered ancestor may exist only inside WTD's reply-chain
        # cache. Merge its posts without overwriting a single existing post.
        fresh = obj(obj(proposed.get('_pale_fire')).get('x_api_reply_chains'))
        for chain_id, entry in fresh.items():
            if not isinstance(entry, dict) or not isinstance(entry.get('posts'), list):
                continue
            eligible = []
            for raw in entry['posts']:
                post = obj(raw)
                pid = valid_id(post.get('id'))
                payload = obj(post.get('payload'))
                if pid not in candidate_ids or not payload:
                    continue
                node = core.find_tweet_node_by_id(payload, pid)
                if not isinstance(node, dict) or valid_id(core._extract_metadata_from_node(node).get('tweet_id')) != pid:
                    continue
                safe = deepcopy(raw)
                # Avoid recursive copies of unrelated historical caches.
                if isinstance(safe.get('payload'), dict):
                    safe['payload'].pop('_pale_fire', None)
                eligible.append(safe)
            if not eligible or not any(valid_id(p.get('id')) in candidates for p in eligible):
                continue
            pale = result.setdefault('_pale_fire', {})
            if not isinstance(pale, dict):
                raise ImportErrorSafe('_pale_fire 结构异常，拒绝修改')
            chains = pale.setdefault('x_api_reply_chains', {})
            if not isinstance(chains, dict):
                raise ImportErrorSafe('回复链缓存结构异常，拒绝修改')
            if chain_id not in chains:
                # Don't preserve newly invented error statuses or timestamp churn.
                new_entry = {'version': entry.get('version', 1),
                             'max_depth': max(len(eligible), int(entry.get('max_depth', len(eligible)))),
                             'posts': eligible}
                chains[chain_id] = new_entry
            else:
                old_entry = chains[chain_id]
                if not isinstance(old_entry, dict):
                    raise ImportErrorSafe('原有回复链条目结构异常，拒绝修改')
                old_posts = old_entry.get('posts', [])
                if not isinstance(old_posts, list):
                    raise ImportErrorSafe('原有缓存 posts 结构异常，拒绝修改')
                seen = {valid_id(obj(post).get('id')) for post in old_posts}
                for post in eligible:
                    pid = valid_id(post.get('id'))
                    if pid and pid not in seen:
                        old_posts.append(post)
                        seen.add(pid)
                old_entry['max_depth'] = max(int(old_entry.get('max_depth', 0)), len(old_posts))

    # Clear a failure only when its alleged missing ancestor is now PRESENT
    # and linked in the actual response chain, not merely looked up again.
    actual_ids = _reply_stage_real_ancestor_ids(core, result, url)
    gained = sorted(actual_ids-old_ids, key=int)
    if old_ids-actual_ids:
        raise ImportErrorSafe('修复结果丢失已有上级内容，拒绝写回')
    # If a candidate failed verification after the safe merge, discard it.
    if candidates and set(gained) != candidates:
        raise ImportErrorSafe('新增上级内容未能通过合并后验证，拒绝写回')
    old_errors = _descendant_cached_errors(old)
    if actual_ids:
        _clear_resolved_cached_errors(result, actual_ids)
    new_errors = _descendant_cached_errors(result)
    cleared = sorted({tid for _, tid in old_errors-new_errors if tid in actual_ids}, key=int)
    if not gained and not cleared:
        return old, [], []
    if result.get('data') != old.get('data'):
        raise ImportErrorSafe('主推文内容发生变化，拒绝写回')
    # Cache-only changes never qualify. Every write must make real progress.
    return result, gained, cleared

def _safe_reply_repair_one(core, record, auths, access_index, depth: int, json_dir: Path,
                           *, detail: dict | None = None,
                           excluded_ids: set[str] | None = None) -> tuple[bool, bool]:
    """⑧ WTD online reply engine on an in-memory copy, without local lookups.

    Commit only validated newly recovered context; cache-only changes discarded.
    """
    path = Path(record.json_path)
    if path.is_symlink() or path.resolve().parent != json_dir.resolve():
        raise ImportErrorSafe('待修复 JSON 不在本归档目录内，或是符号链接')
    before = path.read_bytes()
    original = json.loads(before.decode('utf-8-sig'))
    if not isinstance(original, dict):
        raise ImportErrorSafe('现有 JSON 不是对象')
    nameinfo = core.parse_snapshot_filename(path.name)
    expected = valid_id(nameinfo[1]) if nameinfo else ''
    primary = core.find_primary_tweet_node(original, record.original_url)
    if not (expected and isinstance(primary, dict) and
            valid_id(core._extract_metadata_from_node(primary).get('tweet_id')) == expected):
        raise ImportErrorSafe('JSON 主推文 ID 无法验证')
    if excluded_ids:
        nodes = [primary] + [obj(n) for n in sequence(obj(original.get('includes')).get('tweets'))]
        if any(set(core._get_referenced_tweet_ids(node, 'replied_to')) & excluded_ids
               for node in nodes if node):
            return False, False
    after = deepcopy(original)
    candidate = bool(core.snapshot_has_reply_chain_seed(after, record.original_url, depth))
    change_flags: list[bool] = []
    core.extract_tweet_content(
        after, record.original_url,
        x_bearer_token=auths,
        x_api_reply_chain_depth=depth,
        x_api_enrichment_changed=change_flags,
        x_api_use_json_cache=False,
        x_api_retry_cached_errors=True,
        reply_chain_lookup_context=core.ReplyChainLookupContext(
            json_dir=None, snapshot_timestamp=record.timestamp,
            use_local_json=False, use_wayback=True,
            allow_conversation_wayback=True),
        allow_reply_chain_media_lookup=False,
        x_api_access_index=access_index)
    if not isinstance(after, dict):
        raise ImportErrorSafe('回复修复结果不是 JSON 对象')
    if original.get('data') != after.get('data'):
        raise ImportErrorSafe('修复意外修改了原推文主体，已拒绝写回')
    # WTD's repair may add reference context/caches, never change original
    # settings, source metadata, or unrelated top-level fields.
    for key in set(original) | set(after):
        if key not in ('_pale_fire', 'includes') and original.get(key) != after.get(key):
            raise ImportErrorSafe('回复修复意外修改了其他字段：' + key)
    if original == after:
        return bool(candidate), False
    test_primary = core.find_primary_tweet_node(after, record.original_url)
    if not (isinstance(test_primary, dict) and
            valid_id(core._extract_metadata_from_node(test_primary).get('tweet_id')) == expected):
        raise ImportErrorSafe('修复后主推文 ID 校验失败')
    # No removal or replacement of already stored author/media records.
    old_inc, new_inc = obj(original.get('includes')), obj(after.get('includes'))
    for field in ('users', 'media', 'tweets'):
        before_items = sequence(old_inc.get(field))
        after_items = sequence(new_inc.get(field))
        if after_items[:len(before_items)] != before_items:
            raise ImportErrorSafe('修复意外修改了已有 includes.' + field)
    # ⑧: commit only a verified missing ancestor or an actually resolved
    # stale failure. Keep existing embedded data/cache intact otherwise.
    after, added, cleared = _verified_reply_update(
        core, original, after, record.original_url)
    if excluded_ids and set(added) & excluded_ids:
        # Online recovery can discover deeper ancestors not present in the
        # starting JSON; never write an explicitly excluded ID.
        return bool(candidate), False
    if after is original or after == original:
        return bool(candidate), False
    _atomic_repair_json_without_backup(path, before, after)
    sources = Counter(_reply_recovery_source(after, tid) for tid in added)
    cleared_records = len(_descendant_cached_errors(original) -
                          _descendant_cached_errors(after))
    report = {'tweet_id': expected, 'added': added, 'cleared': cleared,
              'cleared_error_records': cleared_records,
              'sources': dict(sources)}
    if detail is not None and report is not None:
        detail.update(report)
    return bool(candidate), True


def run_post_import_repairs(core, target: str, asset_dir: Path, json_dir: Path,
                            imported_records: list, *, quote_depth: int,
                            reply_depth: int, use_x_api: bool = False,
                            excluded_ids: set[str] | None = None) -> tuple[int, int]:
    """⑦⑧ Only newly imported snapshots; online Wayback and optional X API."""
    imported_paths = {Path(rec.json_path).resolve() for rec in imported_records}
    all_records = [r for r in core.load_snapshot_records(asset_dir, json_dir, target)
                   if Path(r.json_path).is_file()]
    chosen = [r for r in all_records if Path(r.json_path).resolve() in imported_paths]
    chosen = list({Path(r.json_path).resolve(): r for r in chosen}.values())

    auths = ''
    if chosen and use_x_api:
        env_file = Path(__file__).resolve().parent / '.env'
        if callable(getattr(core, 'get_x_api_auths_from_env_files', None)):
            auths = core.get_x_api_auths_from_env_files([str(env_file)])
        if not auths and callable(getattr(core, 'get_x_api_auth', None)):
            auths = core.get_x_api_auth()
        if callable(getattr(core, 'parse_float_env', None)) and callable(getattr(core, 'set_x_api_min_interval', None)):
            core.set_x_api_min_interval(core.parse_float_env(
                'X_API_MIN_INTERVAL_SECONDS',
                getattr(core, 'DEFAULT_X_API_MIN_INTERVAL_SECONDS', 1.2)))

    api_note = ' + X API（已启用）' if auths else '（不调用 X API）'
    print(f'自动补全流程：来源 Wayback{api_note}；'
          f'检查 {len(chosen)} 条 JSON（本次新增）；'
          f'引用深度 {quote_depth}，上级回复深度 {reply_depth}。', flush=True)
    if not chosen:
        print('引用补全：Wayback 恢复 0 条，仍缺 0 条，更新 JSON 0 份，跳过/失败 0 项。')
        print_reply_stage_repair_report([], 0, 0, 0, use_x_api=bool(auths))
        return 0, 0

    access = (core.load_x_api_access_index(asset_dir)
              if auths and callable(getattr(core, 'load_x_api_access_index', None)) else None)
    previous_access = deepcopy(access)
    quote = _repair_quotes_online(core, chosen, json_dir, quote_depth, auths, access,
                                  excluded_ids=excluded_ids)
    quote_missing = quote['missing'] + quote['incomplete_existing']
    quote_skipped = (quote['errors'] + quote['unsupported_edge'] +
                     quote['invalid'] + quote['excluded'])
    line = f'引用补全：Wayback 恢复 {quote["recovered_wayback"]} 条，'
    if auths:
        line += f'X API 恢复 {quote["recovered_x_api"]} 条，'
    print(line + f'仍缺 {quote_missing} 条，更新 JSON {quote["updated"]} 份，'
          f'跳过/失败 {quote_skipped} 项。', flush=True)

    updated = failed = 0
    details: list[dict] = []
    missing_ids: set[str] = set()
    missing_unknown = 0
    for record in chosen:
        try:
            change: dict = {}
            _, wrote = _safe_reply_repair_one(core, record, auths, access, reply_depth,
                                                json_dir, detail=change,
                                                excluded_ids=excluded_ids)
            updated += bool(wrote)
            if wrote:
                details.append(change)
        except Exception as exc:
            failed += 1
            print(f'警告：推文文件 {Path(record.json_path).name} 的上级内容未能修复：'
                  f'{type(exc).__name__}: {exc}', flush=True)
        try:
            final = core.load_snapshot_json(record.json_path)
            if not isinstance(final, dict):
                missing_unknown += 1
                continue
            missing_id = _missing_reply_ancestor_id(core, final, record.original_url, reply_depth)
            if missing_id:
                missing_ids.add(missing_id)
        except Exception as exc:
            missing_unknown += 1
            print(f'警告：{Path(record.json_path).name} 的剩余上级统计无法确认：'
                  f'{type(exc).__name__}: {exc}', flush=True)
    if (access is not None and access != previous_access and
            callable(getattr(core, 'write_x_api_access_index', None))):
        core.write_x_api_access_index(asset_dir, access)
    print_reply_stage_repair_report(details, updated, len(missing_ids), failed,
                                    use_x_api=bool(auths), missing_unknown=missing_unknown)
    return quote['errors'], failed



def parse_media_import_txt(path: Path) -> list[tuple[int, str, str, bool]]:
    """TXT 条目：media= / url=，质量替换再追加 upgrade=true。"""
    try:
        content = path.read_text(encoding='utf-8-sig')
    except (OSError, UnicodeError) as exc:
        raise ImportErrorSafe(f'无法读取补录 TXT：{path}（{exc}）') from exc
    entries: list[tuple[int, str, str, bool]] = []
    block: dict[str, str] = {}
    start_line = 0
    def flush() -> None:
        nonlocal block, start_line
        if not block:
            return
        if not block.get('media') or not block.get('url'):
            raise ImportErrorSafe(f'TXT 第 {start_line} 行的记录缺少 media= 或 url=。')
        upgrade_raw = block.get('upgrade', 'false').lower()
        if upgrade_raw not in ('true', 'false'):
            raise ImportErrorSafe(f'TXT 第 {start_line} 行的 upgrade= 只能填写 true 或 false。')
        entries.append((start_line, block['media'], block['url'], upgrade_raw == 'true'))
        block = {}
        start_line = 0
    for line_no, raw_line in enumerate(content.splitlines(), 1):
        line = raw_line.strip()
        if not line:
            continue
        field, sep, value = line.partition('=')
        if not sep or field not in ('media', 'url', 'upgrade'):
            raise ImportErrorSafe(f'TXT 第 {line_no} 行格式错误：只接受 media=、url=、upgrade=true。')
        value = value.strip()
        if field == 'media' and block:
            flush()
        if not block:
            start_line = line_no
        if field in block:
            raise ImportErrorSafe(f'TXT 第 {line_no} 行重复出现 {field}=。')
        if not value:
            raise ImportErrorSafe(f'TXT 第 {line_no} 行 {field}= 不能为空。')
        block[field] = value
    flush()
    if not entries:
        raise ImportErrorSafe('TXT 中没有 media= / url= 补录记录。')
    return entries



def manual_media_import(argv: list[str]) -> int:
    """Batch-register local files into WTD's media index, then rebuild HTML once.

    Command: USER media_import FILE.txt
    Original tweet JSON remains unchanged. upgrade=true explicitly authorizes
    an index replacement already selected by the browser extension. The importer
    does not compare image quality: it only applies the TXT instructions.
    """
    from urllib.parse import urlsplit

    usage = ('用法：python "browser_response_import.py" USER media_import "补录列表.txt"'
             '\nTXT 记录：media=文件名\nurl=原始媒体URL\n升级项再加 upgrade=true')
    if len(argv) != 3 or argv[1] != 'media_import':
        print('错误：参数不完整或顺序有误。\n' + usage, file=sys.stderr)
        return 1

    target = argv[0].strip().lstrip('@')
    if not USER_RE.fullmatch(target):
        print('错误：无效的目标账号名。', file=sys.stderr)
        return 1
    try:
        entries = parse_media_import_txt(Path(argv[2]).expanduser())
    except ImportErrorSafe as exc:
        print('错误：' + str(exc), file=sys.stderr)
        return 1

    try:
        import download_archive as core
    except ImportError as exc:
        print('错误：导入器必须与 download_archive.py 放在同一目录：' + str(exc), file=sys.stderr)
        return 1

    try:
        output_path, asset_dir, media_dir, json_dir, asset_name = core.build_output_paths(target)
        index_path = core.media_index_path(asset_dir)
        negative_path = core.media_negative_index_path(asset_dir)
        if index_path.exists():
            try:
                media_index = json.loads(index_path.read_text(encoding='utf-8'))
            except (OSError, ValueError) as exc:
                raise ImportErrorSafe('media_index.json 读取失败，未修改：' + str(exc)) from exc
            if not isinstance(media_index, dict) or not all(
                isinstance(k, str) and isinstance(v, str) for k, v in media_index.items()
            ):
                raise ImportErrorSafe('media_index.json 结构无效，未修改。')
        else:
            media_index = {}

        negative_payload = None
        if negative_path.exists():
            try:
                negative_payload = json.loads(negative_path.read_text(encoding='utf-8'))
            except (OSError, ValueError) as exc:
                raise ImportErrorSafe('media_negative_index.json 读取失败，未修改：' + str(exc)) from exc
            if (not isinstance(negative_payload, dict)
                or negative_payload.get('version') != core.MEDIA_NEGATIVE_CACHE_VERSION
                or not isinstance(negative_payload.get('entries'), dict)):
                raise ImportErrorSafe('media_negative_index.json 结构或版本不支持，未修改。')

        records = core.load_snapshot_records(asset_dir, json_dir, target)
        available = [rec for rec in records if rec.json_path.is_file()]
        if not available:
            raise ImportErrorSafe('归档中没有可供检查和重建的推文 JSON。')

        # One pass through snapshots, irrespective of the batch size.  Only
        # media actually selected by WTD's offline renderer may be registered.
        requested_urls = {url for _, _, url, _ in entries}
        known_urls: dict[str, str] = {}
        context = core.ReplyChainLookupContext(
            use_local_json=False, use_wayback=False,
            allow_conversation_wayback=False)
        for rec in available:
            if requested_urls.issubset(known_urls):
                break
            payload = core.load_snapshot_json(rec.json_path)
            if not isinstance(payload, dict):
                continue
            try:
                _, media_items, _, references = core.extract_tweet_content(
                    payload, rec.original_url,
                    x_bearer_token='', x_api_reply_chain_depth=0,
                    reply_chain_lookup_context=context,
                    allow_reply_chain_media_lookup=False,
                )
            except Exception as exc:
                print(f'警告：跳过无法读取媒体引用的 JSON {rec.json_path.name}：{exc}',
                      file=sys.stderr)
                continue
            all_items = list(media_items)
            for ref in references:
                all_items.extend(getattr(ref, 'media', []))
            for item in all_items:
                if item.url in requested_urls:
                    known_urls[item.url] = item.kind
                if item.poster_url in requested_urls:
                    known_urls[item.poster_url] = 'image'

        image_suffixes = {'.jpg', '.jpeg', '.png', '.gif', '.webp', '.avif', '.svg'}
        video_suffixes = {'.mp4', '.m4v', '.mov', '.webm'}
        media_root = media_dir.resolve()
        prefix = f'{asset_name}/media/'
        accepted: dict[str, tuple[str, bool]] = {}
        upgrade_from: dict[str, str] = {}  # 原相对路径 -> 新相对路径；共用媒体统一替换。
        old_paths_to_cleanup: set[str] = set()
        failed: list[str] = []
        duplicates = 0
        for line_no, name, url, upgrade in entries:
            pending_upgrade = None
            label = f'第 {line_no} 行 {name}：'
            reason = ''
            if not name or name in {'.', '..'} or '/' in name or '\\' in name or ':' in name:
                reason = 'media 必须是 media 文件夹下的纯文件名，不允许路径。'
            elif not url or any(ch.isspace() for ch in url):
                reason = '原始媒体 URL 不能包含空白字符。'
            else:
                try:
                    parsed = urlsplit(url)
                    is_supported = (parsed.scheme in ('http', 'https') and bool(parsed.hostname)
                                    and not parsed.username and not parsed.password
                                    and core.is_twitter_media_asset_url(url))
                except (ValueError, TypeError):
                    is_supported = False
                if not is_supported:
                    reason = 'url 不是 WTD 支持的原始 Twitter 媒体 URL（不能填写 Wayback URL）。'
            if not reason and url not in known_urls:
                reason = ('这个 URL 不在归档 JSON 中 WTD 实际选用的媒体引用里；'
                          '请确认与 JSON 完全一致，视频是否使用正确清晰度。')
            if not reason:
                media_kind = known_urls[url]
                suffix = Path(name).suffix.lower()
                if media_kind == 'image' and suffix not in image_suffixes:
                    reason = 'JSON 中是图片/缩略图 URL，但本地文件扩展名不是图片格式。'
                elif media_kind == 'video' and suffix not in video_suffixes:
                    reason = 'JSON 中是视频 URL，但本地文件扩展名不是视频格式。'
                elif media_kind not in ('image', 'video'):
                    reason = '无法识别媒体类型。'
            if not reason:
                file_path = (media_dir / name).resolve()
                if file_path.parent != media_root or not file_path.is_file():
                    reason = '找不到指定的本地媒体文件。'
                elif file_path.stat().st_size == 0:
                    reason = '本地媒体文件为空（0 字节）。'
            if not reason:
                relative = prefix + name
                previous = media_index.get(url)
                if previous and previous != relative:
                    old_name = previous[len(prefix):] if previous.startswith(prefix) else ''
                    old_is_safe = (bool(old_name) and '/' not in old_name and '\\' not in old_name
                                   and Path(old_name).name == old_name)
                    old_path = media_dir / old_name if old_is_safe else None
                    if old_path is not None and old_path.is_file() and old_path.stat().st_size:
                        if not upgrade:
                            reason = '原始 URL 已映射到另一个仍存在的媒体文件：' + previous
                        elif known_urls[url] != 'image':
                            reason = 'upgrade=true 只允许替换已归档的静态图片。'
                        elif previous in upgrade_from and upgrade_from[previous] != relative:
                            reason = '同一个旧文件对应多个不同的升级目标，拒绝产生歧义。'
                        else:
                            # 浏览器扩展在落盘和写 TXT 前已经比较了新旧图片。
                            # 导入器只执行 upgrade=true 指定的索引映射替换，不再复检图片质量。
                            pending_upgrade = (previous, relative, old_name)
                    elif upgrade:
                        reason = '升级项原索引没有有效的本地图片；应按普通缺失补录，不加 upgrade=true。'
                elif upgrade and not previous:
                    reason = 'upgrade=true 只能升级已有映射；缺失媒体请使用普通补录。'
                if url in accepted:
                    if accepted[url] == (relative, upgrade):
                        duplicates += 1
                        continue
                    reason = 'TXT 中同一 URL 对应多个不同记录；保留先出现的有效条目。'
            if reason:
                failed.append(label + reason)
            else:
                accepted[url] = (relative, upgrade)
                if pending_upgrade:
                    previous_rel, new_rel, old_name = pending_upgrade
                    upgrade_from[previous_rel] = new_rel
                    old_paths_to_cleanup.add(old_name)

        if not accepted:
            for detail in failed:
                print('跳过：' + detail, file=sys.stderr)
            raise ImportErrorSafe('所有补录记录均未通过校验，未修改索引，也未重建 HTML。')

        added = 0
        unchanged = 0
        upgraded = 0
        cleaned = 0
        # 对同一旧文件的所有媒体 URL 执行同一替换，不只是 TXT 中那条 URL。
        for url, (relative, is_upgrade) in accepted.items():
            previous = media_index.get(url)
            if previous == relative:
                unchanged += 1
            elif previous and is_upgrade:
                pass  # 后面批量按旧文件反向索引一次更新。
            else:
                media_index[url] = relative
                added += 1
            if negative_payload and url in negative_payload['entries']:
                del negative_payload['entries'][url]
                cleaned += 1
        for url, previous in list(media_index.items()):
            replacement = upgrade_from.get(previous)
            if replacement and previous != replacement:
                media_index[url] = replacement
                upgraded += 1

        def write_json_atomic(path: Path, payload: dict) -> None:
            fd, temp_name = tempfile.mkstemp(prefix=path.name + '.', suffix='.tmp', dir=path.parent)
            try:
                with os.fdopen(fd, 'w', encoding='utf-8', newline='\n') as stream:
                    json.dump(payload, stream, ensure_ascii=False, indent=2)
                    stream.write('\n')
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temp_name, path)
            finally:
                Path(temp_name).unlink(missing_ok=True)

        if added or upgraded:
            write_json_atomic(index_path, media_index)
        if cleaned:
            write_json_atomic(negative_path, negative_payload)

        print(f'媒体批量补录：TXT 共 {len(entries)} 项；有效 {len(accepted)}；'
              f'新增映射 {added}；质量升级映射 {upgraded}；已有映射 {unchanged}；重复 {duplicates}；'
              f'跳过 {len(failed)}；清理失败记录 {cleaned}。')
        for detail in failed:
            print('跳过：' + detail)
        print('正在运行 WTD：使用本地媒体重建 HTML 和索引（仅执行一次）……', flush=True)
        # Offline render may refresh reply-media caches. Prevent any such
        # unrelated mutation to original tweet JSON during index repair.
        original_json_writer = core.write_snapshot_json_payload
        try:
            core.write_snapshot_json_payload = lambda *_a, **_kw: None
            written_paths = core.build_archives_from_snapshot_records(
                available, target, output_path, asset_dir, workers=8,
                resume=True, download_missing_media=False,
                x_bearer_token='', x_api_reply_chain_depth=0,
                x_api_reply_chain_use_wayback=False,
                media_fetch_policy=core.MEDIA_FETCH_NONE,
            )
        finally:
            core.write_snapshot_json_payload = original_json_writer
        expected = [job[2] for job in core.get_archive_output_jobs(output_path)]
        expected.append(output_path.with_name('index.html'))
        if any(not path.is_file() for path in expected):
            raise ImportErrorSafe('WTD 未生成全部 HTML/索引输出；媒体映射已保存，可重新运行此命令。')
        # 只有完成全部本地 HTML 重建，且索引与任何现有 HTML 均不引用旧文件时才清理。
        removed_old = 0
        if upgraded and old_paths_to_cleanup:
            still_indexed = set(media_index.values())
            for old_name in sorted(old_paths_to_cleanup):
                old_rel = prefix + old_name
                if old_rel in still_indexed:
                    continue
                if any(('/media/' + old_name) in h.read_text(encoding='utf-8', errors='replace')
                       for h in output_path.parent.glob('*.html')):
                    continue
                old_path = media_dir / old_name
                if old_path.is_file():
                    try:
                        old_path.unlink()
                        removed_old += 1
                    except OSError as exc:
                        print(f'提示：旧图片未删除（索引已更新，安全保留）：{old_name}：{exc}')
        print(f'WTD 处理完成：{len(available)} 条本地推文，{len(written_paths)} 个 HTML/索引输出；'
              f'清理无引用的旧图 {removed_old} 个。')
        print('媒体批量补录完成。' if not failed else '媒体批量补录部分完成：跳过条目见上方。')
        return 0 if not failed else 2
    except (OSError, ImportErrorSafe) as exc:
        print('错误：' + str(exc), file=sys.stderr)
        return 1
    except Exception as exc:
        print(f'错误：媒体批量补录或 HTML 重建失败：{type(exc).__name__}: {exc}', file=sys.stderr)
        return 2



def prepare_stage6_existing_updates(core, json_dir: Path, existing: dict[str, Path],
                                    candidates: list, graph_posts: dict[str, dict],
                                    excluded_ids: set[str],
                                    *, trigger_source_ids: set[str] | None = None
                                    ) -> tuple[dict, dict]:
    """⑥ One local-only repair pass for all current-Response reply/quote sources.

    Discover affected existing primary snapshots once, and prepare AT MOST ONE
    validated update per old JSON. The earlier imported-snapshot and context-only
    passes overlapped; all sources now come from the same supplied Response.
    A new snapshot does not need to be written (or independently eligible) to
    serve as context. No network, manifest changes, or old-primary overwrites.
    """
    pending: dict[Path, tuple[bytes, dict]] = {}
    report = {'checked': 0, 'affected': 0, 'reply_checked': 0,
              'quote_checked': 0, 'reply_added': 0, 'quote_added': 0,
              'cleared': 0, 'updated': 0, 'failed': 0,
              'per_file': {}}
    source_components: dict[str, tuple] = {}
    for tid, source in graph_posts.items():
        if (tid in excluded_ids or not valid_id(tid)
                or tweet_id(source) != tid or author_integrity_issue(source)):
            continue
        component = _graph_quote_components(core, graph_posts, tid)
        if component is not None:
            source_components[tid] = component
    if not source_components or not json_dir.is_dir():
        return pending, report
    source_ids = set(source_components)
    # In focal-only mode, captured ancestors and nested quotes are available as
    # *content*, but only explicitly named focal tweets may cause a local JSON
    # to be selected for repair. This prevents unrelated sibling updates.
    trigger_ids = (source_ids if trigger_source_ids is None
                   else source_ids & set(trigger_source_ids))
    if not trigger_ids:
        return pending, report

    # Build an evidence-based reply graph from old primary / embedded records.
    # Reachability handles A->C->B even when C only exists in a separate old
    # JSON, and never treats a quote or conversation ID as a reply edge.
    records: list[tuple[Path, str, str, set[str]]] = []
    parent_claims: dict[str, set[str]] = defaultdict(set)
    for path in sorted(json_dir.glob('*.json')):
        if path.is_symlink() or path.resolve().parent != json_dir.resolve():
            continue
        payload = core.load_snapshot_json(path)
        if not isinstance(payload, dict):
            continue
        identity = _primary_reply_identity(core, payload, path)
        if not identity:
            continue
        host_id, parent_id, _timestamp, url = identity
        primary = core.find_primary_tweet_node(payload, url)
        if not isinstance(primary, dict):
            continue
        if parent_id and parent_id != host_id:
            parent_claims[host_id].add(parent_id)
        for child_id, ancestor_id in _embedded_reply_parent_ids(core, payload):
            if child_id != ancestor_id:
                parent_claims[child_id].add(ancestor_id)
        quote_edges: set[str] = set()
        for node in [primary] + sequence(obj(payload.get('includes')).get('tweets')):
            if not isinstance(node, dict):
                continue
            # Match real quoted references, not text mentions or quote URLs.
            supported = set(core._get_referenced_tweet_ids(node, 'quoted'))
            if supported:
                quote_edges.update((supported & set(core._wtdq_quote_ids(core, node)))
                                   & trigger_ids)
        records.append((path, host_id, url, quote_edges))

    children: dict[str, set[str]] = defaultdict(set)
    for child, parents in parent_claims.items():
        if len(parents) == 1:
            children[next(iter(parents))].add(child)
    queue = deque(sorted(trigger_ids, key=int))
    traversed = set(trigger_ids)
    reply_affected_ids: set[str] = set()
    while queue:
        ancestor = queue.popleft()
        for child in sorted(children.get(ancestor, ()), key=int):
            reply_affected_ids.add(child)
            if child not in traversed:
                traversed.add(child)
                queue.append(child)

    resolver = LocalContextResolver(core, json_dir, existing, blocked_ids=excluded_ids)
    quote_resolver = _NoLocalQuoteResolver()
    quote_resolver.blocked_ids = set(excluded_ids)
    for path, host_id, url, quote_edges in records:
        reply_hit = host_id in reply_affected_ids
        quote_hit = bool(quote_edges)
        if not reply_hit and not quote_hit:
            continue
        report['checked'] += 1
        report['affected'] += 1
        report['reply_checked'] += int(reply_hit)
        report['quote_checked'] += int(quote_hit)
        try:
            original, before_bytes = _read_pending_or_local(core, path, pending)
            working = deepcopy(original)
            added_reply_ids: set[str] = set()
            cleared_error_ids: set[str] = set()
            if reply_hit:
                primary = core.find_primary_tweet_node(working, url)
                is_v2 = (isinstance(primary, dict)
                         and valid_id(obj(working.get('data')).get('id')) == host_id
                         and valid_user_id(obj(working.get('data')).get('author_id')))
                proposed = deepcopy(working)
                if is_v2:
                    enrich_reply_context(proposed, graph_posts, resolver, core)
                else:
                    # Old API-v1 / Twitter HTML JSON: graft supplied exact-ID
                    # parents and preserve WTD's existing local-only recovery.
                    _append_verified_reply_sources(core, proposed, url, source_components)
                    changed = []
                    core.extract_tweet_content(
                        proposed, url, x_bearer_token='', x_api_reply_chain_depth=8,
                        x_api_enrichment_changed=changed, x_api_use_json_cache=False,
                        x_api_retry_cached_errors=True,
                        reply_chain_lookup_context=core.ReplyChainLookupContext(
                            json_dir=json_dir, use_local_json=True,
                            use_wayback=False, allow_conversation_wayback=False),
                        allow_reply_chain_media_lookup=False)
                    _strip_nested_cache_from_new_chain_posts(working, proposed)
                merged, gained, cleared = _verified_reply_update(
                    core, working, proposed, url)
                # A local-only addition unrelated to THIS Response is not a
                # reason to edit the archive in this import.
                if (set(gained) | set(cleared)) & source_ids:
                    if set(gained) & excluded_ids:
                        raise ImportErrorSafe('待嵌入上级含已排除 ID，已拒绝写回')
                    working = merged
                    added_reply_ids.update(gained)
                    cleared_error_ids.update(cleared)

            added_quote_ids: set[str] = set()
            # Both import modes must repair quotes carried by newly VERIFIED
            # reply ancestors. Previously this ran for a new parent only in
            # --tweetdetail-target-only mode, leaving normal imports with the
            # parent body embedded but its quoted tweet(s) absent. Do not use
            # reply_hit alone in normal mode: only an accepted, real ancestor
            # addition (or a pre-existing direct quote hit) triggers this pass.
            if (quote_hit or added_reply_ids
                    or (trigger_source_ids is not None and reply_hit)):
                # The same Response supplies the quoted nodes; nested quotes
                # are followed by enrich_quote_context. Do not fetch external
                # posts or change the archived primary tweet.
                proposed = deepcopy(working)
                quote_sources: dict[str, set[str]] = {}
                enrich_quote_context(proposed, graph_posts, quote_resolver, core,
                                     source_report=quote_sources)
                added_quote_ids = set(quote_sources.get('response', set())) & source_ids
                if added_quote_ids:
                    working = proposed

            if working == original:
                continue
            if working.get('data') != original.get('data'):
                raise ImportErrorSafe('旧 JSON 主推文发生变化，拒绝写回')
            _queue_existing_change(core, path, before_bytes, original,
                                   working, pending)
            report['reply_added'] += len(added_reply_ids)
            report['quote_added'] += len(added_quote_ids)
            report['cleared'] += len(_descendant_cached_errors(original)
                                     - _descendant_cached_errors(working))
            report['updated'] += 1
            report['per_file'][path] = {
                'reply_added': len(added_reply_ids),
                'quote_added': len(added_quote_ids),
                'cleared': len(_descendant_cached_errors(original)
                               - _descendant_cached_errors(working)),
            }
        except Exception as exc:
            report['failed'] += 1
            print(f'警告：旧 JSON {host_id} 上下文修复失败：'
                  f'{type(exc).__name__}: {exc}', flush=True)
    return pending, report


def confirm_response_username_difference(
    target: str,
    confirmed_author_id: str,
    observations: list[tuple[str, str, str, str]],
    *,
    scan: bool,
    restore_historical_profile: bool,
    prompt=input,
) -> bool:
    """Require explicit confirmation before any import writes on target name drift.

    Compare the verified NUMERIC author ID, never the author name alone, and
    inspect all original Response occurrences rather than just de-duplicated
    tweets. Other users in reply/quote trees are irrelevant to this safeguard.
    """
    differing: dict[str, set[tuple[str, str]]] = defaultdict(set)
    for uid, name, tid, source in observations:
        if (uid == confirmed_author_id and name
                and name.casefold() != target.casefold()):
            differing[name].add((tid, source))
    if not differing:
        return True

    unique_ids = {tid for rows in differing.values() for tid, _ in rows}
    print('\n' + '=' * 72, flush=True)
    print('警告：检测到目标作者 ID 的 Response 用户名与归档目标用户名不一致！', flush=True)
    print(f'归档目标：@{target}；已验证作者 ID：{confirmed_author_id}', flush=True)
    print(f'涉及 {len(unique_ids)} 条推文、{len(differing)} 种其他用户名：', flush=True)
    for name, records in sorted(differing.items(), key=lambda pair: pair[0].casefold()):
        print(f'  Response：@{name}（{len({tid for tid, _ in records})} 条）', flush=True)
        for tid, source in sorted(records, key=lambda pair: (int(pair[0]), pair[1]))[:5]:
            print(f'    推文 {tid}；来源 {source}', flush=True)
        if len(records) > 5:
            print(f'    其余 {len(records) - 5} 条来源记录未展开', flush=True)
    if restore_historical_profile:
        print('当前已开启 --restore-historical-profile；仍需确认原始 Response 用户名差异。', flush=True)
    else:
        print('当前【未开启】--restore-historical-profile：继续导入会保留 Response 的用户名及资料！', flush=True)
        print('如果需要恢复历史用户资料，请取消本次导入并加上 --restore-historical-profile。', flush=True)
    if scan:
        print('当前是只读扫描：仅显示警告，不要求确认，也不会写入归档。', flush=True)
        print('=' * 72, flush=True)
        return True

    print('为防止误导入，只有手动输入「确认导入」才能继续；直接回车或其他输入将取消。', flush=True)
    try:
        response = prompt('二次确认 > ').strip()
    except (EOFError, KeyboardInterrupt):
        print('没有收到确认，已取消导入；归档未因本次操作写入。', flush=True)
        return False
    if response != '确认导入':
        print('未确认，已取消导入；归档未因本次操作写入。', flush=True)
        return False
    print('已确认用户名差异，继续导入。', flush=True)
    print('=' * 72, flush=True)
    return True


def main(argv=None) -> int:
    raw_args = list(argv) if argv is not None else sys.argv[1:]
    # `scan USER response.txt` is a readable command; `--scan` is an alias.
    # Neither requires an --apply flag: the normal/default action is import.
    if len(raw_args) >= 2 and raw_args[1] == 'media_import':
        return manual_media_import(raw_args)
    scan_command = bool(raw_args and raw_args[0] == 'scan')
    if scan_command:
        raw_args.pop(0)
    parser = argparse.ArgumentParser(
        description='Import captured X GraphQL Responses into complete WTD archives '
                    '(JSON, media, HTML, sorted views and index). Default: import.',
        epilog=('媒体补录/质量替换：python "browser_response_import.py" USER media_import "media_import.txt"'))
    parser.add_argument('twitter_username', help='Target account archived by WTD')
    parser.add_argument('responses', nargs='+', metavar='RESPONSE', help='Response JSON/TXT file(s), or folders')
    parser.add_argument('--scan', action='store_true', help='Read-only preview; write/download/render nothing (alias: scan USER RESPONSE)')
    parser.add_argument('--json-only', action='store_true', help='Only import JSON; intentionally skip all media and HTML steps')
    parser.add_argument('--restore-historical-profile', action='store_true',
                        help='Restore the target account complete historical profile and matching-ID @mention display names from local JSON; default preserves Response data')
    parser.add_argument('--no-auto-repair-existing', action='store_true',
                        help='Disable stage ⑥ local repairs of existing reply/quote JSON from this Response')
    parser.add_argument('--no-post-repair', action='store_true',
                        help='Skip automatic quote/reply repairs before media/HTML rendering')
    parser.add_argument('--post-quote-depth', type=int, default=8, metavar='N',
                        help='Quote repair recursion depth (1..16, default: 8)')
    parser.add_argument('--post-reply-depth', type=int, default=8, metavar='N',
                        help='Reply-chain repair depth (1..32, default: 8)')
    parser.add_argument('--post-repair-use-x-api', action='store_true',
                        help='Opt in to X Developer API fallback for missing quotes AND reply parents')
    parser.add_argument('--workers', type=int, default=8, metavar='N', help='WTD media/render workers (default: 8)')
    parser.add_argument('--tweetdetail-target-only', action='store_true',
                        help='Only each valid TweetDetail_ID filename focal tweet; skip invalid filenames. Keep genuine parent/quote ancestry as embedded context, no incidental replies; foreign focal only repairs verified local context')
    parser.add_argument('--exclude-ids', nargs='+', action='append', metavar='ID_OR_TXT',
                        help='Exclude IDs from current import (including embedded reply/quote '
                             'content and online recovery). Accept direct IDs, comma-separated '
                             'IDs or UTF-8 TXT files; can mix/repeat. Use after RESPONSE paths.')
    args = parser.parse_args(raw_args)
    args.scan = args.scan or scan_command
    if not 1 <= args.workers <= 64:
        parser.error('--workers must be between 1 and 64')
    if not 1 <= args.post_quote_depth <= 16:
        parser.error('--post-quote-depth must be between 1 and 16')
    if not 1 <= args.post_reply_depth <= 32:
        parser.error('--post-reply-depth must be between 1 and 32')
    target = args.twitter_username.strip().lstrip('@')
    if not USER_RE.fullmatch(target):
        parser.error('Invalid X username')
    try:
        excluded_ids = parse_excluded_ids(args.exclude_ids)
    except ValueError as exc:
        parser.error(str(exc))
    try:
        files = collect_response_files(args.responses)
        if args.tweetdetail_target_only:
            files, _ = filter_tweetdetail_target_files(files)
            if not files:
                print('仅目标推文模式：没有可识别的目标文件，本次未导入，归档未修改。')
                return 0
        username_observations: list[tuple[str, str, str, str]] = []
        mains, quoted, sources, warnings, errors, stats = read_responses(
            files, username_observations=username_observations)
        info: list[str] = []
        # Import core only at runtime, from the same folder as this helper.
        try:
            import download_archive as core
        except ImportError as exc:
            raise ImportErrorSafe('Put this script next to the patched download_archive.py; import failed: ' + str(exc)) from exc
        # Both offline local stages and online stages depend on WTD's validated
        # quote components; validate before any snapshot is created.
        check_local_quote_support(core)
        if (not args.scan and not args.json_only and not args.no_post_repair):
            check_post_repair_support(core)
        output_path, asset_dir, media_dir, json_dir, asset_name = core.build_output_paths(target)
        manifest, existing, occupied = collect_existing(core, asset_dir, json_dir, target)
        # Default keeps the original full-response import behavior unchanged.
        # Opt-in target-only mode scopes the Response BEFORE any conversion,
        # context repair or unrelated-conversation detection.
        stage6_sources = None
        if args.tweetdetail_target_only:
            focal_ids = choose_tweetdetail_focals(files, mains, sources)
            focal_posts, scoped_posts, stage6_sources = only_focal_and_ancestors(
                mains, quoted, focal_ids, excluded_ids)
            original_count = len(mains)
            mains = {tid: t for tid, t in mains.items() if tid in scoped_posts}
            quoted = {tid: t for tid, t in quoted.items() if tid in scoped_posts}
            # In this mode independent eligibility is limited to requested IDs;
            # captured ancestors are *only* contextual sources, and other
            # timeline entries are never eligible for independent import.
            selected_mains = focal_posts
            all_posts = scoped_posts
            # Invalid/unrelated replies in a large TweetDetail timeline must
            # not cause a focal-only import to fail its final exit status or
            # ask for historical-username confirmation. Keep relevant bad
            # ancestor errors, if their ID is explicitly on the focal chain.
            relevant_for_errors = set(scoped_posts)
            for _node in scoped_posts.values():
                _pid = valid_id(obj(_node.get('legacy')).get('in_reply_to_status_id_str'))
                if _pid:
                    relevant_for_errors.add(_pid)
            _filtered_errors = []
            for _error in errors:
                _text = string(obj(_error).get('reason'))
                _match = re.search(r'推文 (\d{5,25})', _text)
                if (obj(_error).get('kind') == 'input' and _match
                        and _match.group(1) not in relevant_for_errors):
                    continue
                _filtered_errors.append(_error)
            errors = _filtered_errors
            username_observations = [row for row in username_observations
                                     if row[2] in scoped_posts]
            print('仅 TweetDetail 目标推文模式：目标 {0} 条；上级上下文 {1} 条；'
                  '忽略顺带回复 {2} 条。'.format(
                      len(focal_ids), len(set(mains) - set(focal_posts)),
                      original_count - len(mains)))
            if excluded_ids & focal_ids:
                print('提示：目标推文中有 {0} 条被 --exclude-ids 排除。'.format(
                    len(excluded_ids & focal_ids)))
        else:
            # Remove excluded IDs from both main timeline sources and nested quotes.
            # Keep the original mains only for accurate exclusion diagnostics.
            selected_mains = {tid: t for tid, t in mains.items() if tid not in excluded_ids}
            all_posts = {tid: t for tid, t in {**quoted, **selected_mains}.items()
                         if tid not in excluded_ids}
        context_resolver = LocalContextResolver(core, json_dir, existing,
                                                blocked_ids=excluded_ids)
        local_added_context = 0
        response_added_context = 0
        unresolved_context = 0
        context_quote_response: set[str] = set()
        context_quote_local: set[str] = set()
        context_quote_missing: set[str] = set()
        history = LocalHistoricalProfiles(core, json_dir, target)
        verified_local_roots: dict[str, str] = {}
        failed_local_roots: dict[str, str] = {}
        blocked_replies = 0
        # Prefer a numeric author ID proven by this archive's historical
        # primary JSON.  A currently renamed Response may have no @target at all.
        confirmed_author_id = history.target_id
        if not confirmed_author_id:
            # Bootstrap for a new/empty archive: exact username is usable only
            # to obtain an initial account ID, never to override an existing ID.
            matching = {user_id(t) for t in mains.values()
                        if user_name(t).casefold() == target.casefold()}
            if len(matching) > 1:
                raise ImportErrorSafe('响应中的归档用户名对应多个作者 ID，拒绝猜测身份。')
            confirmed_author_id = next(iter(matching), '')
        if not confirmed_author_id:
            raise ImportErrorSafe('无法从本地历史 JSON 或响应确定目标账号的作者 ID；未导入。')
        # Require a second confirmation BEFORE any archive write or local
        # context-repair operation, even when the differing tweet is a duplicate.
        if not confirm_response_username_difference(
            target, confirmed_author_id, username_observations,
            scan=args.scan,
            restore_historical_profile=args.restore_historical_profile,
        ):
            return 2
        # A user can rename the account; name differences are never identity
        # mismatches once its author ID has been verified.
        target_posts = {tid: tweet for tid, tweet in selected_mains.items()
                        if user_id(tweet) == confirmed_author_id}
        # A Response can contain target-authored REPLIES but omit the target's
        # original ROOT. Even then, verify the root from existing local JSON so
        # other direct replies to it can be independently archived correctly.
        response_roots = {tid for tid, tweet in target_posts.items()
                          if not valid_id(obj(tweet.get('legacy')).get('in_reply_to_status_id_str'))
                          and valid_id(obj(tweet.get('legacy')).get('conversation_id_str')) == tid}
        check_roots_from = {
            tid: tweet for tid, tweet in selected_mains.items()
            if valid_id(obj(tweet.get('legacy')).get('conversation_id_str')) not in response_roots
        }
        verified_local_roots, failed_local_roots = verify_local_roots(
            core, check_roots_from, existing, target, confirmed_author_id)
        verified_local_replies = verify_local_reply_anchors(
            core, selected_mains, existing, confirmed_author_id, excluded_ids)
        # Independently captured Wayback posts can be valid context even
        # without a target-authored tweet in this particular Response.
        local_context_ids = find_local_context_source_ids(
            core, json_dir, all_posts, existing)
        # In target-only mode, target-authored ancestors from the Response may
        # prove that the *focal* is their descendant, even though those
        # ancestors must never be saved as independent snapshots merely for
        # appearing on the focal's reply chain. Select using the verified
        # contextual ancestry, then strictly intersect with focal IDs.
        selection_basis = (mains if args.tweetdetail_target_only
                           else selected_mains)
        selected, roles, scope_stats = choose_conversation_posts(
            selection_basis, target, confirmed_author_id,
            verified_local_roots, verified_local_replies)
        if args.tweetdetail_target_only:
            selected = {tid: t for tid, t in selected.items()
                        if tid in selected_mains}
            roles = {tid: role for tid, role in roles.items()
                     if tid in selected}
            scope_stats = Counter(roles.values())
            scope_stats['unrelated_timeline_posts'] = len(mains) - len(selected)
        if not target_posts and not args.tweetdetail_target_only:
            # In focal-only mode a foreign tweet is *allowed* as a context
            # source even when its conversation root belongs to someone else.
            # An unverified target-owned root must not create spurious errors
            # or prevent stage-6 exact-ID repairs of locally saved target JSON.
            # Once a verified local target REPLY anchors a captured descendant,
            # the foreign conversation root is not required to be target-owned.
            # Do not report a spurious missing-root failure for that descendant.
            failed_errors, _ = unverified_reply_errors(
                selected_mains, failed_local_roots, sources)
            failed_errors = [entry for entry in failed_errors
                             if string(entry.get('tweet')) not in selected
                             and string(entry.get('tweet')) not in local_context_ids]
            blocked_replies = sum(bool(entry.get('tweet')) for entry in failed_errors)
            failed_root_ids = {string(e.get('root')) for e in failed_errors}
            failed_local_roots = {rid: reason for rid, reason in failed_local_roots.items()
                                  if rid in failed_root_ids}
            errors.extend(failed_errors)
        print(f'已验证目标账号作者 ID：{confirmed_author_id}')
        context_only_ids: set[str] = set()
        context_only_reasons: dict[str, str] = {}
        # An otherwise unrelated post referenced by an existing local JSON is
        # valid context, NEVER an independent foreign snapshot.
        matched_context_ids = local_context_ids & (set(mains) - set(selected))
        context_only_ids.update(matched_context_ids)
        context_only_reasons.update({tid: '本地已有回复/引用指向此推文'
                                     for tid in matched_context_ids})
        stats.update(scope_stats)
        stats['unverified_roots'] = len(failed_local_roots)
        stats['unverified_replies'] = blocked_replies
        # Exclusions were removed from Response/context sources before
        # selecting and validating snapshots; they cannot be re-embedded.
        actual_exclusions = excluded_ids.intersection(mains)
        unknown_exclusions = excluded_ids - set(mains) - set(quoted)
        out_of_scope_exclusions = set()
        for tid in sorted(unknown_exclusions, key=int):
            warnings.append({'kind': 'excluded_unknown', 'reason': '排除 ID ' + tid + ' 不在本次响应中', 'sources': []})
        # An ID is excluded regardless of whether it would have been selected.
        # It must never be reused as an embedded source during this import.
        candidates = []
        historical_profile_fields_by_id: dict[str, int] = {}
        historical_mention_stats_by_id: dict[str, Counter] = {}
        # Keep the exact IDs behind the four summary counters for diagnostics.
        existing_tweet_ids: set[str] = set()
        excluded_tweet_ids: set[str] = set()
        rejected_tweet_ids: set[str] = set()
        local_ancestor_cache: dict[str, tuple[bool, bool]] = {}
        local_ancestor_ids: set[str] = set()
        for tid, tweet in sorted(selected.items(), key=lambda item: int(item[0])):
            if tid in context_only_ids:
                continue
            # Descendants retain their own authors and IDs. A tweet with the
            # target screen_name but a conflicting account ID is never allowed.
            if (user_name(tweet).casefold() == target.casefold()
                    and user_id(tweet) != confirmed_author_id):
                rejected_tweet_ids.add(tid)
                stats['author_id_mismatch'] += 1
                errors.append({'kind': 'invalid', 'sources': sorted(sources.get(tid, [])), 'reason': '推文 ' + tid + ' 的作者 ID 与目标账号不一致，未导入'})
                continue
            if verified_local_roots:
                legacy = obj(tweet.get('legacy'))
                parent_id = valid_id(legacy.get('in_reply_to_status_id_str'))
                stated_parent_author = valid_user_id(legacy.get('in_reply_to_user_id_str'))
                if (parent_id in verified_local_roots and stated_parent_author
                        and stated_parent_author != verified_local_roots[parent_id]):
                    rejected_tweet_ids.add(tid)
                    stats['invalid_reply_links'] += 1
                    errors.append({'kind': 'invalid', 'sources': sorted(sources.get(tid, [])), 'reason': '推文 ' + tid + ' 的上级作者 ID 矛盾，未导入'})
                    continue
            relation_issue = reply_integrity_issue(tweet, all_posts)
            if relation_issue:
                rejected_tweet_ids.add(tid)
                stats['invalid_reply_links'] += 1
                errors.append({'kind': 'invalid', 'sources': sorted(sources.get(tid, [])), 'reason': '推文 ' + tid + ' 的回复关系有冲突：' + relation_issue + '；未导入'})
                continue
            parents_captured, missing_parent = available_reply_ancestors(tweet, all_posts)
            if missing_parent and missing_parent not in excluded_ids:
                if missing_parent in verified_local_roots:
                    stats['local_root_context'] += 1
                    # Expected: the existing root is verified and remains unchanged.
                    # Count once, never flood the console with per-reply info.
                else:
                    # The Response did not include this intermediate ancestor.
                    # Before warning, check real local WTD JSON: only roots
                    # were checked here in older versions, creating false alarms.
                    if missing_parent not in local_ancestor_cache:
                        local_ancestor_cache[missing_parent] = verify_local_ancestor(
                            core, json_dir, existing, missing_parent)
                    is_local, filename_exists = local_ancestor_cache[missing_parent]
                    if is_local:
                        local_ancestor_ids.add(missing_parent)
                        stats['local_ancestor_replies'] += 1
                    else:
                        stats['missing_ancestor_context'] += 1
                        warnings.append(missing_ancestor_warning(
                            tid, tweet, missing_parent, sources,
                            local_invalid=filename_exists))
            if 'retweeted_status_result' in tweet or 'retweeted_status' in obj(tweet.get('legacy')):
                stats['reposts_ignored'] += 1
                continue
            if tid in occupied:
                existing_tweet_ids.add(tid)
                stats['existing'] += 1
                continue
            try:
                snapshot = build_payload(tweet, all_posts, core, archive_user=target,
                                         excluded_ids=excluded_ids)
                embedded_before = {valid_id(obj(item).get('id'))
                                   for item in sequence(obj(snapshot.get('includes')).get('tweets'))
                                   if valid_id(obj(item).get('id'))}
                newly_embedded_by_source: dict[str, set[str]] = {}
                changes, unresolved = enrich_reply_context(
                    snapshot, all_posts, context_resolver, core,
                    source_report=newly_embedded_by_source)
                quoted_by_source: dict[str, set[str]] = {}
                _, unresolved_quotes = enrich_quote_context(
                    snapshot, all_posts, context_resolver, core,
                    source_report=quoted_by_source)
                embedded_after = {valid_id(obj(item).get('id'))
                                  for item in sequence(obj(snapshot.get('includes')).get('tweets'))
                                  if valid_id(obj(item).get('id'))}
                added_missing_parent = embedded_after - embedded_before
                if unresolved and unresolved not in excluded_ids:
                    if not any(isinstance(w, dict) and w.get('kind') == 'ancestor_missing'
                               and w.get('tweet') == tid and w.get('missing') == unresolved
                               for w in warnings):
                        warnings.append(missing_ancestor_warning(
                            tid, tweet, unresolved, sources))
                # Historical profile restoration is explicit opt-in.  Without
                # the flag, keep the Response's own profile information.
                # Author verification by numeric ID remains unconditional.
                profile_fields_changed = 0
                restored_mentions = Counter()
                if args.restore_historical_profile:
                    snapshot, profile_fields_changed = restore_target_profiles(
                        snapshot, confirmed_author_id, history,
                        mention_stats=restored_mentions)
                # Manifest URL follows the primary profile used in this
                # snapshot (Response by default, restored when opted in).
                # Media URLs and tweet IDs are unchanged.
                timestamp = core.parse_x_api_created_at_timestamp(snapshot['data']['created_at'])
                original_url = core.reconstruct_original_url(
                    payload_primary_username(snapshot, user_name(tweet)), tid)
                dest = core.build_json_output_path(json_dir, timestamp, original_url, {'tweet_id': tid})
                if dest.exists():
                    stats['occupied_paths'] += 1
                    continue
                # Validate through WTD's own metadata/content extraction before writing.
                meta = core.extract_tweet_metadata(snapshot, original_url)
                text, media, _, _ = core.extract_tweet_content(
                    snapshot, original_url,
                    x_api_use_json_cache=True,
                    x_api_reply_chain_depth=0,
                    allow_reply_chain_media_lookup=False,
                    reply_chain_lookup_context=core.ReplyChainLookupContext(
                        use_local_json=False, use_wayback=False, allow_conversation_wayback=False))
                if string(meta.get('tweet_id')) != tid or (not text and not media):
                    raise ImportErrorSafe('WTD did not recognize the converted primary tweet')
                candidates.append((tid, snapshot, timestamp, original_url, dest, parents_captured, missing_parent, roles[tid]))
                context_quote_response.update(quoted_by_source.get('response', set()))
                context_quote_local.update(quoted_by_source.get('local', set()))
                context_quote_missing.update(unresolved_quotes)
                if args.restore_historical_profile:
                    historical_profile_fields_by_id[tid] = profile_fields_changed
                    historical_mention_stats_by_id[tid] = restored_mentions
                local_added_context += len(added_missing_parent & newly_embedded_by_source.get('local', set()))
                response_added_context += len(added_missing_parent & newly_embedded_by_source.get('response', set()))
                unresolved_context += int(bool(unresolved and unresolved not in excluded_ids))
            except Exception as exc:
                errors.append({'kind': 'conversion', 'sources': sorted(sources.get(tid, [])), 'reason': '推文 ' + tid + ' 转换失败（' + str(exc) + '），未导入'})
                stats['conversion_errors'] += 1
        # ⑥ follows ③: prepare all old-JSON context repairs before ④.
        # Do this before deciding which foreign candidates need a standalone
        # file: an old target reply may acquire its missing B/C ancestors now.
        pending_old_updates: dict = {}
        stage6_report: dict = {}
        if not args.no_auto_repair_existing:
            pending_old_updates, stage6_report = prepare_stage6_existing_updates(
                core, json_dir, existing, candidates, all_posts, excluded_ids,
                trigger_source_ids=(set(stage6_sources)
                                    if stage6_sources is not None else None))
        covered_ids, covered_reasons = classify_context_only_foreign_replies(
            core, selected, confirmed_author_id, existing,
            candidates, pending_old_updates)
        context_only_ids.update(covered_ids)
        context_only_reasons.update(covered_reasons)
        if covered_ids:
            candidates = [c for c in candidates if c[0] not in covered_ids]
        # Read-only statistics. Determine the ENTIRE conversation membership
        # from this Response + verified local WTD JSONs (including embedded
        # ancestors), not solely from the subset selected for independent JSON.
        # This never alters the original eligibility/import/repair procedures.
        timeline_ids = set(mains)
        excluded_tweet_ids = excluded_ids & timeline_ids
        excluded_nested_ids = (excluded_ids & set(quoted)) - excluded_tweet_ids
        stats['excluded_independent'] = len(excluded_tweet_ids)
        stats['excluded_already_existing'] = len(excluded_tweet_ids & occupied)
        report_edges: dict[str, set[str]] = defaultdict(set)
        target_seeds: set[str] = set()
        for source_tweet in {**quoted, **selected_mains}.values():
            _report_add_conversation_node(
                core, source_tweet, report_edges, target_seeds,
                confirmed_author_id, response=True)
        local_embedded_ids = _report_local_archive_state(
            core, existing, timeline_ids, report_edges, target_seeds,
            confirmed_author_id)
        target_conversation_ids = _report_conversation_membership(
            report_edges, target_seeds) & timeline_ids
        new_embedded_ids = _report_new_embedded_ids(
            core, candidates, pending_old_updates, timeline_ids)
        failed_root_ids = {
            string(e.get('tweet')) for e in errors
            if isinstance(e, dict) and e.get('kind') == 'root_missing'
            and string(e.get('tweet')) in timeline_ids
        }
        # '本地已有' includes *saved embedded-only* tweets for which no fresh
        # embedding is being prepared; '仅作上下文' means a NEW placement.
        # For saved independent JSON, '本地已有' takes precedence regardless
        # of whether another newly imported reply also embeds it.
        roles_report = _report_timeline_roles(
            timeline_ids, excluded=excluded_tweet_ids,
            prepared_independent={item[0] for item in candidates},
            local_independent=set(existing) & timeline_ids,
            new_embedded=new_embedded_ids,
            local_embedded=local_embedded_ids,
            failed=failed_root_ids | rejected_tweet_ids,
            target_conversation_ids=target_conversation_ids,
            referenced_locally=local_context_ids,
            selected=set(selected),
        )
        existing_tweet_ids = roles_report['existing']
        context_only_ids = roles_report['context']
        verification_failed_ids = roles_report['failed']
        unrelated_ids = roles_report['unrelated']
        other_unimported_ids = roles_report['other']
        stats['existing'] = len(existing_tweet_ids)
        verification_failed = len(verification_failed_ids)
        print(f'\n账号：@{target}')
        print(f'响应文件：{stats["files_parsed"]}/{len(files)} 份有效；'
              f'发现 {len(mains)} 条不同的推文（按推文 ID 去重）')
        repeated = stats['timeline_items'] - len(sources)
        if repeated:
            print(f'响应内重复出现：{repeated} 次（已按推文 ID 合并，不计入上述发现数）')
        print(f'准备新增：{len(candidates)} 条；本地已有：{stats["existing"]} 条；'
              f'仅作上下文：{len(context_only_ids)} 条；'
              f'主动排除：{stats["excluded_independent"] + len(excluded_nested_ids)} 条；'
              f'校验失败：{verification_failed} 条；无关对话：{len(unrelated_ids)} 条')
        show_tweet_category_details([
            ('本地已有', existing_tweet_ids),
            ('仅作上下文', context_only_ids),
            ('主动排除', excluded_tweet_ids | excluded_nested_ids),
            ('校验失败', verification_failed_ids),
            ('无关对话', unrelated_ids),
        ], mains)
        # These nodes belong to a target-involving conversation or a real
        # local reference, but NO independent/embedded body is saved/planned.
        # Do not claim they're unrelated or falsely count them as context.
        if other_unimported_ids:
            print(f'其他未归档：{len(other_unimported_ids)} 条（有关联，但没有新增或已保存的正文；或转换失败，详见错误提示）')
            show_tweet_category_details([('其他未归档', other_unimported_ids)], mains)
        if excluded_ids:
            print(f'筛选：指定排除 {len(excluded_ids)} 个 ID，'
                  f'本次实际排除 {stats["excluded_independent"] + len(excluded_nested_ids)} 条')
            if stats['excluded_already_existing']:
                print(f'  其中 {stats["excluded_already_existing"]} 条已有本地文件，未删除。')
        show_diagnostics(info, warnings, errors,
                         verified_roots=len(verified_local_roots),
                         normal_context=stats['local_root_context'],
                         local_ancestor_count=len(local_ancestor_ids),
                         local_ancestor_replies=stats['local_ancestor_replies'])
        if args.scan:
            if not args.no_auto_repair_existing:
                print('旧 JSON 预览：预计更新 {0} 份；仅扫描，不写回。'.format(
                    len(pending_old_updates)))
                preview_failures = stage6_report.get('failed', 0)
                if preview_failures:
                    errors.append({'kind': 'scan_stage6', 'sources': [],
                                   'reason': f'旧 JSON 预览检查失败 {preview_failures} 份'})
            if args.restore_historical_profile:
                print_historical_profile_report(
                    [historical_profile_fields_by_id.get(candidate[0], 0)
                     for candidate in candidates], scan=True)
                print_historical_mention_report(
                    historical_mention_stats_by_id,
                    [candidate[0] for candidate in candidates], scan=True)
            print('扫描完成：没有修改归档文件。')
            if blocked_replies:
                print(f'扫描结果：{blocked_replies} 条回复因根推文无法验证而未纳入。')
            return 3 if errors else 0

        # When no eligible primary posts remain and no WTD snapshots
        # exist yet, there is nothing to import or render. Do not initialize
        # an empty archive that would subsequently fail HTML rendering.
        if not candidates and not any(json_dir.glob('*.json')):
            if args.restore_historical_profile:
                print_historical_profile_report([])
            print('没有可新增的推文，本地也没有归档文件。')
            return 0

        extra_from_response = (f'；从响应补全 {response_added_context} 条'
                               if response_added_context else '')
        print(f'补充上级：从本地补全 {local_added_context} 条{extra_from_response}；'
              f'仍缺上级 {unresolved_context} 条（保留原引用 ID）。')
        print(f'补充引用：从本次 Response 补全 {len(context_quote_response)} 条，'
              f'从本地补全 {len(context_quote_local)} 条；'
              f'仍缺引用 {len(context_quote_missing)} 条。')

        # ④: persist new independent JSON and verified prepared old changes.
        # Stage 1: save *only* new JSON files. Existing valid JSON is never
        # replaced; the existing manifest is merged atomically without .bak files.
        json_dir.mkdir(parents=True, exist_ok=True)
        written = []
        written_historical_profile_fields: list[int] = []
        written_historical_tweet_ids: list[str] = []
        for tid, snapshot, ts, original_url, dest, _, _, _ in candidates:
            try:
                fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
            except FileExistsError:
                errors.append({'kind': 'write', 'sources': sorted(sources.get(tid, [])), 'reason': '推文 ' + tid + ' 的目标文件已存在，未覆盖'})
                print(f'错误：推文 {tid} 的目标文件已存在，已跳过（没有覆盖）。')
                continue
            try:
                with os.fdopen(fd, 'w', encoding='utf-8', newline='\n') as fh:
                    json.dump(snapshot, fh, ensure_ascii=False, indent=2)
                    fh.write('\n')
                    fh.flush()
                    os.fsync(fh.fileno())
            except Exception:
                dest.unlink(missing_ok=True)
                raise
            written.append(core.SnapshotRecord(timestamp=ts, original_url=original_url, json_path=dest))
            if args.restore_historical_profile:
                written_historical_profile_fields.append(historical_profile_fields_by_id.get(tid, 0))
                written_historical_tweet_ids.append(tid)

        manifest_changed: dict = {}
        # A context-only import MUST NOT touch snapshots.json. This applies
        # even when the old manifest predates a manually archived local file.
        if written:
            total = update_manifest(core, manifest, asset_dir, json_dir, target, written,
                                    change_report=manifest_changed)
        else:
            total = len(sequence(manifest.get('snapshots')))
        manifest_note = ('snapshots.json已更新。' if manifest_changed.get('updated')
                         else 'snapshots.json无需更新。')
        # Do not label already-embedded-only tweets as independent JSON files.
        existing_primary_count = len(existing_tweet_ids & set(existing))
        existing_embedded_only_count = len(existing_tweet_ids - set(existing))
        embedded_note = (f'；另有 {existing_embedded_only_count} 条仅在旧 JSON 中已有嵌入正文'
                         if existing_embedded_only_count else '')
        print(f'JSON 导入：新增独立 JSON {len(written)} 份，'
              f'本地已有独立 JSON {existing_primary_count} 份{embedded_note}；'
              f'归档清单共 {total} 条。{manifest_note}')
        if args.restore_historical_profile:
            print_historical_profile_report(written_historical_profile_fields)
            print_historical_mention_report(
                historical_mention_stats_by_id,
                written_historical_tweet_ids)
        if args.no_auto_repair_existing:
            print('本地旧推文修复：已跳过（--no-auto-repair-existing）。')
        else:
            # Never commit old-context changes if any required new snapshot
            # failed to save. The old JSON is protected in that case.
            all_new_saved = len(written) == len(candidates)
            saved_old = 0
            old_failed = 0
            committed_old_paths: set[Path] = set()
            if not all_new_saved and pending_old_updates:
                print('警告：本次新增 JSON 未全部保存，已取消旧 JSON 的预备修复，避免部分写入。')
                errors.append({'kind': 'stage6', 'sources': [],
                               'reason': '新增 JSON 部分写入失败；已取消旧 JSON 修复'})
            elif all_new_saved:
                for path, (before, revised) in sorted(pending_old_updates.items()):
                    try:
                        _atomic_repair_json_without_backup(path, before, revised)
                        saved_old += 1
                        committed_old_paths.add(path)
                    except Exception as exc:
                        old_failed += 1
                        print(f'警告：本地旧 JSON {path.name} 写回失败：{type(exc).__name__}: {exc}')
            problems = stage6_report.get('failed', 0) + old_failed
            actual = Counter()
            for path in committed_old_paths:
                actual.update(stage6_report.get('per_file', {}).get(path, {}))
            print('旧 JSON 上下文修复：检查受影响 JSON {checked} 份；'
                  '补全缺失上级 {reply_added} 条，补全缺失引用 {quote_added} 条；'
                  '清理过期记录 {cleared} 条；实际更新 {saved} 份，失败 {failed} 份。'.format(
                      checked=stage6_report.get('checked', 0),
                      reply_added=actual['reply_added'], quote_added=actual['quote_added'],
                      cleared=actual['cleared'], saved=saved_old, failed=problems))
            if problems:
                errors.append({'kind': 'stage6', 'sources': [],
                               'reason': f'{problems} 份旧 JSON 修复或写回失败'})
        if args.json_only:
            print('归档流程完成：仅处理 JSON 和 snapshots.json；未处理媒体、HTML 和索引。')
            if errors:
                print(f'部分成功：新增 {len(written)} 条；待检查问题 {len(errors)} 项；'
                      f'根推文验证失败跳过 {blocked_replies} 条。')
            return 3 if errors else 0

        # Stage 1.5: Optional automatic JSON quote/reply restoration BEFORE media.
        # scan and --json-only have already returned, preserving their behavior.
        if not args.no_post_repair:
            quote_failures, reply_failures = run_post_import_repairs(
                core, target, asset_dir, json_dir, written,
                quote_depth=args.post_quote_depth,
                reply_depth=args.post_reply_depth,
                use_x_api=args.post_repair_use_x_api, excluded_ids=excluded_ids)
            if quote_failures or reply_failures:
                errors.append({'kind': 'post_repair', 'sources': [],
                               'reason': f'自动引用/回复修复有 {quote_failures + reply_failures} 项失败，请查看日志'})
        else:
            print('自动补全流程：已跳过引用推文与上级回复补全（--no-post-repair）。')

        # Stage 2: WTD's native HTML pipeline consumes ALL existing + newly
        # imported records, not merely written records. This updates old roots'
        # HTML to include new downstream replies, and regenerates all WTD views.
        # Use WTD's native full media policy, including Wayback media fallback
        # and closest-capture CDX lookup. X API remains disabled below.
        print('正在运行 WTD：处理媒体、重建 HTML 和索引……', flush=True)
        try:
            records = core.load_snapshot_records(asset_dir, json_dir, target)
            available = [record for record in records if record.json_path.is_file()]
            if not available:
                raise ImportErrorSafe('No valid local JSON snapshots are available for HTML generation')
            policy = core.MEDIA_FETCH_FULL
            written_paths = core.build_archives_from_snapshot_records(
                available, target, output_path, asset_dir, args.workers,
                resume=True,
                download_missing_media=True,
                x_bearer_token='',
                x_api_reply_chain_depth=0,
                x_api_reply_chain_use_wayback=False,
                media_fetch_policy=policy,
            )
            expected = core.get_archive_output_jobs(output_path)
            expected_html = [job[2] for job in expected] + [output_path.with_name('index.html')]
            missing_html = [str(path) for path in expected_html if not path.is_file()]
            if missing_html:
                raise ImportErrorSafe('WTD reported HTML generation, but outputs are absent: '
                                      + ', '.join(missing_html))
            print(f'WTD 处理完成：{len(available)} 条本地推文，'
                  f'{len(written_paths)} 个 HTML/索引输出。')
        except Exception as exc:
            print(f'错误：WTD 媒体或网页处理未完成：{type(exc).__name__}: {exc}', file=sys.stderr)
            print('已写入的 JSON 和清单仍保留；可以重运行相同命令补做。', file=sys.stderr)
            return 2
        print('归档流程完成：JSON、媒体、HTML 和索引已处理；旧 JSON 仅进行验证后的回复/引用补全。')
        if errors:
            print(f'部分成功：新增 {len(written)} 条；待检查问题 {len(errors)} 项；'
                  f'根推文验证失败跳过 {blocked_replies} 条。')
        return 3 if errors else 0
    except (OSError, ImportErrorSafe) as exc:
        print('错误：', exc, file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
