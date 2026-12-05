#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Create a transparently labeled manual TweetDetail Response from a UTF-8 TXT template.

Works with browser_response_import(49).py (manual profile/full provenance support).
No network, no WTD archive modification, and never overwrites an existing output.

Usage:
  python Manual-tweet-maker.py manual_tweet_template.txt
  python Manual-tweet-maker.py manual_tweet_template.txt --parent-json parent.json
  python Manual-tweet-maker.py manual_tweet_template.txt --author-profile-from source.json
  python Manual-tweet-maker.py manual_tweet_template.txt --parent-json parent.json --author-profile-from source.json
"""
from __future__ import annotations

import argparse
from copy import deepcopy
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import sys
from typing import Any

EPOCH = 1288834974657
ID_RE = re.compile(r'\d{5,25}\Z')
SCALAR_SECTIONS = {'tweet', 'author', 'record'}
BLOCK_SECTIONS = {'text', 'entities_json', 'media_json', 'tweet_extra_json'}
TWEET_KEYS = {
    'id', 'created_at', 'author_id', 'lang', 'source', 'possibly_sensitive',
    'reply_settings', 'conversation_control_policy', 'retweet_count',
    'reply_count', 'favorite_count', 'quote_count', 'bookmark_count',
    'view_count', 'favorited', 'retweeted', 'bookmarked', 'truncated',
}
AUTHOR_KEYS = {
    'username', 'name', 'description', 'location', 'url', 'profile_image_url',
    'profile_banner_url', 'created_at', 'protected', 'verified',
    'followers_count', 'following_count', 'tweet_count', 'listed_count',
    'like_count', 'media_count',
}
RECORD_KEYS = {'text_source', 'notes'}
COUNTS = {'retweet_count', 'reply_count', 'favorite_count', 'quote_count', 'bookmark_count', 'view_count'}
AUTHOR_COUNTS = {'followers_count', 'following_count', 'tweet_count', 'listed_count', 'like_count', 'media_count'}
BOOLEANS = {'possibly_sensitive', 'favorited', 'retweeted', 'bookmarked', 'truncated', 'protected', 'verified'}


def obj(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def valid_id(value: Any) -> str:
    text = str(value).strip() if isinstance(value, (str, int)) and not isinstance(value, bool) else ''
    return text if ID_RE.fullmatch(text) else ''


def parse_datetime(value: str) -> tuple[datetime, str]:
    raw = value.strip()
    if not raw:
        raise ValueError('必须在 [tweet] 的 created_at 填写发布时间（带时区）')
    try:
        parsed = datetime.fromisoformat(raw.replace('Z', '+00:00').replace(' ', 'T', 1))
    except ValueError as exc:
        raise ValueError('created_at 格式错误；示例 2026-12-04T23:45+08:00') from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError('created_at 必须包含明确时区，例如 +08:00 或 +09:00')
    if parsed.microsecond:
        raise ValueError('created_at 请填写到分钟或整秒；已有真实 ID 可由 Snowflake 还原毫秒')
    precision = 'second' if re.search(r'T\d\d:\d\d:\d\d', raw) else 'minute'
    if precision == 'minute' and (parsed.second or parsed.microsecond):
        raise ValueError('分钟精度的时间不应包含秒数')
    return parsed.astimezone(timezone.utc), precision


def make_decimal_synthetic_id(observed: datetime, precision: str) -> tuple[str, int]:
    """Make a conspicuously decimal-zero-suffixed placeholder in the observed time.

    A Snowflake ID stores time in high *binary* bits. Round UP to a decimal
    multiple instead, so the written decimal ID visibly ends in zeros.
    Minute precision: 10 trailing zeros, less than 2.385 seconds into that minute.
    Second precision: 9 trailing zeros, less than 0.239 seconds into that second.
    This is a synthetic ID, not an attempt to recover the real tweet ID.
    """
    if precision not in ('minute', 'second'):
        raise ValueError('合成 ID 的时间精度必须为分钟或秒')
    start = observed.replace(microsecond=0)
    if precision == 'minute':
        start = start.replace(second=0)
    timestamp_ms = round(start.timestamp() * 1000)
    start_id = (timestamp_ms - EPOCH) << 22
    if start_id < 0:
        raise ValueError('时间早于 Twitter Snowflake 的纪元')
    zeros = 10 if precision == 'minute' else 9
    step = 10 ** zeros
    synthetic_id = ((start_id + step - 1) // step) * step
    decoded = snowflake_time(str(synthetic_id))
    if precision == 'minute':
        in_interval = decoded.replace(second=0, microsecond=0) == start
    else:
        in_interval = decoded.replace(microsecond=0) == start
    if not in_interval:
        raise ValueError('十进制合成 ID 不在填写的时间范围内，拒绝生成')
    return str(synthetic_id), zeros


def parse_optional_time(value: str) -> str:
    if not value:
        return ''
    dt, _ = parse_datetime(value)
    return dt.strftime('%a %b %d %H:%M:%S +0000 %Y')


def snowflake_time(identifier: str) -> datetime:
    try:
        dt = datetime.fromtimestamp(((int(identifier) >> 22) + EPOCH) / 1000, timezone.utc)
    except (OverflowError, ValueError, OSError) as exc:
        raise ValueError('推文 ID 中的时间部分无法解码') from exc
    if not 2010 <= dt.year <= 2100:
        raise ValueError('推文 ID 对应的日期不在合理范围内')
    return dt


def parse_template(path: Path) -> tuple[dict, dict]:
    content = path.read_text(encoding='utf-8-sig').replace('\r\n', '\n').replace('\r', '\n')
    lines = content.split('\n')
    scalars = {sec: {} for sec in SCALAR_SECTIONS}
    blocks = {}
    section = None
    buffer = []
    for lineno, line in enumerate(lines, 1):
        header = re.fullmatch(r'\[(/?)([a-z_]+)\]\s*', line.strip())
        if section in BLOCK_SECTIONS:
            if header and header.group(1) == '/' and header.group(2) == section:
                blocks[section] = '\n'.join(buffer)
                buffer = []
                section = None
            else:
                buffer.append(line)
            continue
        if header:
            closing, name = header.groups()
            if closing or name not in SCALAR_SECTIONS | BLOCK_SECTIONS:
                raise ValueError(f'模板第 {lineno} 行：无效区块 {line.strip()}')
            if name in blocks or (name in SCALAR_SECTIONS and scalars[name]):
                raise ValueError(f'模板第 {lineno} 行：重复区块 [{name}]')
            section = name
            continue
        if not line.strip() or line.lstrip().startswith('#'):
            continue
        if section not in SCALAR_SECTIONS:
            raise ValueError(f'模板第 {lineno} 行：请先写 [tweet] / [author] 等区块')
        if '=' not in line:
            raise ValueError(f'模板第 {lineno} 行：应为 字段 = 内容')
        key, value = line.split('=', 1)
        key = key.strip()
        if key not in {'tweet': TWEET_KEYS, 'author': AUTHOR_KEYS, 'record': RECORD_KEYS}[section]:
            raise ValueError(f'模板第 {lineno} 行：[{section}] 不支持字段 {key}')
        if key in scalars[section]:
            raise ValueError(f'模板第 {lineno} 行：字段 {key} 重复')
        scalars[section][key] = value.strip()
    if section in BLOCK_SECTIONS:
        raise ValueError(f'[{section}] 缺少结束标签 [/{section}]')
    text = blocks.get('text', '').strip('\n')
    blocks['text'] = text
    for name, expected_type, empty_value in (
        ('entities_json', dict, {}), ('media_json', list, []),
        ('tweet_extra_json', dict, {}),
    ):
        raw = blocks.get(name, '').strip()
        if not raw or all(not ln.strip() or ln.lstrip().startswith('#') for ln in raw.split('\n')):
            blocks[name] = empty_value
        else:
            try:
                result = json.loads(raw)
            except json.JSONDecodeError as exc:
                raise ValueError(f'[{name}] 不是合法 JSON：{exc}') from exc
            if not isinstance(result, expected_type):
                raise ValueError(f'[{name}] 必须是 {expected_type.__name__}')
            blocks[name] = result
    if not blocks['text'].strip() and not blocks['media_json']:
        raise ValueError('推文正文与媒体不能同时为空；图片/视频推文可以不填正文')
    return scalars, blocks


def typed_scalars(values: dict, section: str) -> dict:
    result = {}
    for key, value in values.items():
        if value == '':
            continue
        if key in COUNTS | AUTHOR_COUNTS:
            if not re.fullmatch(r'\d+', value):
                raise ValueError(f'[{section}] {key} 必须为非负整数')
            result[key] = int(value)
        elif key in BOOLEANS:
            if value.casefold() not in ('true', 'false'):
                raise ValueError(f'[{section}] {key} 必须填写 true 或 false')
            result[key] = value.casefold() == 'true'
        else:
            result[key] = value
    return result


def profile_from_v2(user: dict) -> dict:
    aid = valid_id(user.get('id'))
    uname = str(user.get('username') or '').strip()
    if not aid or not uname:
        raise ValueError('API v2 用户资料必须有 id、username')
    # One source object, copied whole. No cross-record/field merges.
    return deepcopy(user)


def profile_from_legacy_user(user: dict) -> dict:
    aid = valid_id(user.get('id_str') or user.get('id'))
    uname = str(user.get('screen_name') or '').strip()
    if not aid or not uname:
        raise ValueError('API v1 用户资料必须有 id、screen_name')
    p = {'id': aid, 'username': uname}
    conversions = {
        'name': 'name', 'description': 'description', 'location': 'location',
        'url': 'url', 'profile_image_url_https': 'profile_image_url',
        'profile_banner_url': 'profile_banner_url', 'created_at': 'created_at',
        'protected': 'protected', 'verified': 'verified',
    }
    for src, dst in conversions.items():
        if src in user:
            p[dst] = deepcopy(user[src])
    if 'profile_image_url' not in p and 'profile_image_url' in user:
        p['profile_image_url'] = deepcopy(user['profile_image_url'])
    metrics = {}
    for src, dst in (
        ('followers_count', 'followers_count'), ('friends_count', 'following_count'),
        ('statuses_count', 'tweet_count'), ('listed_count', 'listed_count'),
        ('favourites_count', 'like_count'),
    ):
        if src in user:
            metrics[dst] = deepcopy(user[src])
    if metrics:
        p['public_metrics'] = metrics
    return p


def profile_from_graph(user: dict) -> dict:
    aid = valid_id(user.get('rest_id') or obj(user.get('legacy')).get('id_str'))
    core = obj(user.get('core'))
    legacy = obj(user.get('legacy'))
    uname = str(core.get('screen_name') or legacy.get('screen_name') or '').strip()
    if not aid or not uname:
        raise ValueError('GraphQL 用户资料必须有 rest_id、core.screen_name')
    p = {'id': aid, 'username': uname}
    verification = obj(user.get('verification'))
    verified_known = (any(isinstance(value, bool) for value in (
        verification.get('verified'), verification.get('is_blue_verified'),
        user.get('is_blue_verified')))
    )
    field_map = {
        'name': core.get('name'),
        'created_at': core.get('created_at'),
        'description': obj(user.get('profile_bio')).get('description'),
        'location': obj(user.get('location')).get('location'),
        'url': obj(user.get('website')).get('url'),
        'profile_image_url': obj(user.get('avatar')).get('image_url'),
        'profile_banner_url': obj(user.get('banner')).get('image_url'),
        'protected': obj(user.get('privacy')).get('protected'),
        'verified': (any(value is True for value in (
            verification.get('verified'), verification.get('is_blue_verified'),
            user.get('is_blue_verified'))) if verified_known else None),
    }
    for key, value in field_map.items():
        if value is not None:
            p[key] = deepcopy(value)
    counts = obj(user.get('relationship_counts'))
    totals = obj(user.get('tweet_counts'))
    actions = obj(user.get('action_counts'))
    metrics = {}
    for field, value in {
        'followers_count': counts.get('followers'),
        'following_count': counts.get('following'),
        'tweet_count': totals.get('tweets'),
        'media_count': totals.get('media_tweets'),
        'like_count': actions.get('favorites_count'),
    }.items():
        if value is not None:
            metrics[field] = deepcopy(value)
    if metrics:
        p['public_metrics'] = metrics
    return p


def profile_candidates(data: Any, aid: str) -> list[dict]:
    """Exact author ID only; preserve each original source profile as a unit."""
    found = []
    def visit(node: Any, depth=0):
        if depth > 80:
            return
        if isinstance(node, list):
            for item in node:
                visit(item, depth + 1)
            return
        if not isinstance(node, dict):
            return
        # Prefer the WTD/API-v2 'includes.users' representation when available.
        inc = obj(node.get('includes'))
        for u in inc.get('users', []) if isinstance(inc.get('users'), list) else []:
            if valid_id(obj(u).get('id')) == aid and obj(u).get('username'):
                try:
                    found.append(('v2', profile_from_v2(u)))
                except ValueError:
                    pass
        graph_u = obj(obj(obj(node.get('core')).get('user_results')).get('result'))
        if valid_id(graph_u.get('rest_id')) == aid:
            try:
                found.append(('graph', profile_from_graph(graph_u)))
            except ValueError:
                pass
        # Also support Wayback user_result and API v1 user structures.
        if valid_id(node.get('rest_id')) == aid and obj(node.get('core')).get('screen_name'):
            try:
                found.append(('graph', profile_from_graph(node)))
            except ValueError:
                pass
        v1_user = obj(node.get('user'))
        if valid_id(v1_user.get('id_str') or v1_user.get('id')) == aid:
            try:
                found.append(('v1', profile_from_legacy_user(v1_user)))
            except ValueError:
                pass
        # Only descend plausible structures; never use unrelated profile IDs.
        for key, value in node.items():
            if key == 'users' and node is inc:
                continue
            if isinstance(value, (list, dict)):
                visit(value, depth + 1)
    visit(data)
    return found


def select_profile(data: Any, aid: str) -> dict:
    candidates = profile_candidates(data, aid)
    if not candidates:
        raise ValueError(f'--author-profile-from 的 JSON 中找不到作者 {aid} 的完整用户资料')
    # Prefer the single original API-v2 profile. If multiple distinct records
    # of the same priority exist, do not synthesize a mixed record.
    priority = {'v2': 0, 'graph': 1, 'v1': 2}
    best_priority = min(priority[kind] for kind, _ in candidates)
    options = [profile for kind, profile in candidates if priority[kind] == best_priority]
    unique = {json.dumps(p, sort_keys=True, ensure_ascii=False): p for p in options}
    if len(unique) > 1:
        raise ValueError(f'来源 JSON 内作者 {aid} 有多份不同的同类型用户资料；为避免混搭，请使用仅包含目标资料的一份 JSON')
    return deepcopy(next(iter(unique.values())))


def make_manual_author(aid: str, entered: dict) -> dict:
    if not str(entered.get('username') or '').strip():
        raise ValueError('没有 --author-profile-from 时，必须在 [author] 填写 username')
    p = {'id': aid, 'username': entered['username']}
    for key in AUTHOR_KEYS - AUTHOR_COUNTS:
        if key in entered:
            p[key] = deepcopy(entered[key])
    counts = {key: entered[key] for key in AUTHOR_COUNTS if key in entered}
    if counts:
        p['public_metrics'] = counts
    return p


def to_graph_user(p: dict) -> dict:
    aid = valid_id(p.get('id'))
    uname = str(p.get('username') or '').strip()
    if not aid or not uname:
        raise ValueError('作者资料缺少 ID 或 username')
    core = {'screen_name': uname, 'name': str(p.get('name') or uname)}
    if p.get('created_at'):
        core['created_at'] = p['created_at']
    result = {'__typename': 'User', 'rest_id': aid, 'core': core,
              'profile_bio': {'description': str(p.get('description') or '')},
              'avatar': {'image_url': str(p.get('profile_image_url') or '')},
              'privacy': {'protected': bool(p.get('protected', False))},
              'verification': {'verified': bool(p.get('verified', False))},
              'relationship_counts': {}, 'tweet_counts': {}}
    for field, key, dest in (
        ('followers_count', 'followers', 'relationship_counts'),
        ('following_count', 'following', 'relationship_counts'),
        ('tweet_count', 'tweets', 'tweet_counts'),
        ('media_count', 'media_tweets', 'tweet_counts'),
    ):
        value = obj(p.get('public_metrics')).get(field)
        if value is not None:
            result[dest][key] = value
    if 'location' in p:
        result['location'] = {'location': str(p['location'] or '')}
    if 'url' in p:
        result['website'] = {'url': str(p['url'] or '')}
    if 'profile_banner_url' in p:
        result['banner'] = {'image_url': str(p['profile_banner_url'] or '')}
    return result


def tweet_candidates(data: Any) -> list[dict]:
    found = []
    visited = set()
    def visit(value: Any, depth=0):
        if depth > 100 or id(value) in visited:
            return
        if not isinstance(value, (dict, list)):
            return
        visited.add(id(value))
        if isinstance(value, list):
            for child in value:
                visit(child, depth + 1)
            return
        data_obj = value
        if data_obj.get('__typename') == 'TweetWithVisibilityResults' and isinstance(data_obj.get('tweet'), dict):
            visit(data_obj['tweet'], depth + 1)
            return
        tid = valid_id(data_obj.get('rest_id') or obj(data_obj.get('legacy')).get('id_str') or data_obj.get('id_str') or data_obj.get('id'))
        if tid and (isinstance(data_obj.get('legacy'), dict) or
                    (data_obj.get('author_id') and data_obj.get('created_at')) or
                    (data_obj.get('user') and data_obj.get('created_at'))):
            found.append(data_obj)
        for key, child in data_obj.items():
            if key == 'quoted_status_result':
                continue
            if isinstance(child, (dict, list)):
                visit(child, depth + 1)
    visit(data)
    unique = {}
    for item in found:
        tid = valid_id(item.get('rest_id') or obj(item.get('legacy')).get('id_str') or item.get('id_str') or item.get('id'))
        unique.setdefault(tid, item)
    return list(unique.values())


def get_primary_parent(data: dict, filename: str) -> dict:
    if isinstance(data.get('data'), dict) and valid_id(obj(data['data']).get('id')):
        return data['data']
    if valid_id(data.get('id_str') or data.get('id')) and ('user' in data or 'created_at' in data):
        return data
    candidates = tweet_candidates(data)
    if not candidates:
        raise ValueError('--parent-json 中没有能够识别的主推文')
    hint = valid_id(obj(data.get('_wayback_html_capture')).get('primary_tweet_id'))
    if not hint:
        # TweetDetail_<id>... or timestamp_<id>.json
        hints = [tid for tid in (valid_id(t.get('rest_id') or obj(t.get('legacy')).get('id_str') or t.get('id_str') or t.get('id')) for t in candidates)
                 if re.search(r'(?<!\d)' + re.escape(tid) + r'(?!\d)', filename)]
        if len(hints) == 1:
            hint = hints[0]
    if hint:
        matches = [p for p in candidates if valid_id(p.get('rest_id') or obj(p.get('legacy')).get('id_str') or p.get('id_str') or p.get('id')) == hint]
        if len(matches) == 1:
            return matches[0]
    if len(candidates) == 1:
        return candidates[0]
    raise ValueError('--parent-json 同时包含多条推文，无法唯一确定上级；请改用仅含主推文的 JSON 或名称带主推文 ID 的文件')


def parent_identity(data: dict, path: Path) -> tuple[str, str, str, datetime | None]:
    p = get_primary_parent(data, path.name)
    legacy = obj(p.get('legacy'))
    tid = valid_id(p.get('rest_id') or legacy.get('id_str') or p.get('id_str') or p.get('id'))
    aid = valid_id(p.get('author_id') or legacy.get('user_id_str') or
                   obj(obj(obj(p.get('core')).get('user_results')).get('result')).get('rest_id') or
                   obj(p.get('user')).get('id_str') or obj(p.get('user')).get('id'))
    conv = valid_id(p.get('conversation_id') or legacy.get('conversation_id_str')) or tid
    if not tid or not aid or not conv:
        raise ValueError('--parent-json 需要包含主推文 ID、作者 ID 和会话 ID')
    created_raw = str(p.get('created_at') or legacy.get('created_at') or '')
    when = None
    if created_raw:
        try:
            if re.search(r'^\d{4}-', created_raw):
                when, _ = parse_datetime(created_raw)
            else:
                when = datetime.strptime(created_raw, '%a %b %d %H:%M:%S %z %Y').astimezone(timezone.utc)
        except ValueError:
            pass
    if when is None:
        when = snowflake_time(tid)
    return tid, aid, conv, when


def validate_entities(data: dict, text: str) -> dict:
    allowed = {'hashtags', 'urls', 'user_mentions', 'symbols', 'media'}
    for key, value in data.items():
        if key not in allowed or not isinstance(value, list):
            raise ValueError(f'[entities_json] {key} 不是受支持的列表字段')
        for item in value:
            if not isinstance(item, dict):
                raise ValueError(f'[entities_json] {key} 的每一项必须为 JSON 对象')
            indices = item.get('indices')
            if indices is not None and (not isinstance(indices, list) or len(indices) != 2
                                        or not all(isinstance(i, int) and i >= 0 for i in indices)
                                        or indices[1] < indices[0]):
                raise ValueError(f'[entities_json] {key} 的 indices 无效')
    return deepcopy(data)


def validate_media(items: list) -> list:
    ids = set()
    for index, item in enumerate(items, 1):
        if not isinstance(item, dict):
            raise ValueError(f'[media_json] 第 {index} 项必须是 JSON 对象')
        key = str(item.get('media_key') or '').strip()
        if not key or key in ids:
            raise ValueError(f'[media_json] 第 {index} 项缺少唯一 media_key')
        ids.add(key)
        kind = item.get('type')
        if kind not in ('photo', 'video', 'animated_gif'):
            raise ValueError(f'[media_json] 第 {index} 项的 type 只能是 photo/video/animated_gif')
        if not (item.get('media_url_https') or item.get('media_url')):
            raise ValueError(f'[media_json] 第 {index} 项缺少原始图片/缩略图 URL')
        if kind in ('video', 'animated_gif'):
            variants = obj(item.get('video_info')).get('variants')
            if not isinstance(variants, list) or not any(
                obj(v).get('content_type') == 'video/mp4' and obj(v).get('url') for v in variants):
                raise ValueError(f'[media_json] 第 {index} 项的视频缺少有效 MP4 下载地址')
    return deepcopy(items)


def create_response(template: Path, parent_path: Path | None, author_source: Path | None) -> tuple[dict, str, bool, str]:
    sections, blocks = parse_template(template)
    tw = typed_scalars(sections['tweet'], 'tweet')
    author_values = typed_scalars(sections['author'], 'author')
    record = sections['record']
    aid = valid_id(tw.get('author_id'))
    if not aid:
        raise ValueError('[tweet] author_id 必须是作者真实的数字用户 ID')
    if author_source:
        if author_values:
            raise ValueError('使用 --author-profile-from 时 [author] 所有字段应留空，只在 [tweet] 填 author_id')
        source = json.loads(author_source.read_text(encoding='utf-8-sig'))
        profile = select_profile(source, aid)
        profile_source = author_source.name
    else:
        profile = make_manual_author(aid, author_values)
        profile_source = 'manual TXT fields'
    original_id = valid_id(tw.get('id'))
    if tw.get('id') and not original_id:
        raise ValueError('[tweet] id 不是合法的数字推文 ID；不知道原始 ID 时留空')
    declared_time = None
    declared_precision = ''
    if tw.get('created_at'):
        declared_time, declared_precision = parse_datetime(tw['created_at'])
    if not original_id and declared_time is None:
        raise ValueError('不知道真实 id 时，[tweet] created_at 必须填带时区的分钟级发布时间')
    synthetic = not original_id
    if synthetic:
        when = declared_time  # Preserve the user's actual observed second when supplied.
        precision = declared_precision
        tid, decimal_zeros = make_decimal_synthetic_id(when, precision)
        if not valid_id(tid):
            raise ValueError('生成的合成 ID 无效')
    else:
        tid = original_id
        when = snowflake_time(tid)
        precision = 'millisecond_from_real_snowflake_id'
        if declared_time:
            if declared_precision == 'minute':
                valid_time = when.replace(second=0, microsecond=0) == declared_time
            else:
                valid_time = when.replace(microsecond=0) == declared_time.replace(microsecond=0)
            if not valid_time:
                raise ValueError('填写的 id 与 created_at 不对应，请检查真实 ID、日期或时区')
    parent_id = parent_author_id = ''
    conversation_id = tid
    mode = 'independent'
    if parent_path:
        parent_data = json.loads(parent_path.read_text(encoding='utf-8-sig'))
        parent_id, parent_author_id, conversation_id, parent_when = parent_identity(parent_data, parent_path)
        if tid == parent_id:
            raise ValueError('新推文不能回复自己：推文 ID 与上级 ID 相同')
        if when <= parent_when:
            raise ValueError('回复的时间不能早于或等于上级推文的发布时间')
        mode = 'reply'
    entities = validate_entities(blocks['entities_json'], blocks['text'])
    media = validate_media(blocks['media_json'])
    if media:
        entities['media'] = deepcopy(media)
    marker = {
        'schema': 'wtd_manual_tweet_v2',
        'reconstruction_mode': mode,
        'is_original_twitter_response': False,
        'original_tweet_id_known': not synthetic,
        'synthetic_id': synthetic,
        'tweet_id': tid,
        'parent_tweet_id': parent_id,
        'original_text_source': record.get('text_source') or 'user-entered TXT',
        'author_profile_source': profile_source,
        'timestamp_precision': precision,
        'observed_minute_utc': (declared_time.isoformat(timespec='minutes').replace('+00:00', 'Z')
                                if declared_time else None),
        'observed_time_utc': (declared_time.isoformat(timespec='seconds').replace('+00:00', 'Z')
                              if declared_time else None),
        'seconds_are_assumed_not_original': synthetic and declared_precision == 'minute',
        'synthetic_id_method': (f'ceil(earliest observed Snowflake ID / 10^{decimal_zeros}) * 10^{decimal_zeros}; '
                                f'last {decimal_zeros} DECIMAL digits zero; original ID unknown'
                                if synthetic else None),
        'notes': record.get('notes', ''),
        'limitations': 'Manually reconstructed; fields not supplied in TXT are unknown (WTD may render unknown counts as zero).',
    }
    legacy = {
        'id_str': tid, 'user_id_str': aid,
        'created_at': when.strftime('%a %b %d %H:%M:%S +0000 %Y'),
        'full_text': blocks['text'], 'conversation_id_str': conversation_id,
        'is_quote_status': False, 'lang': str(tw.get('lang') or 'und'),
        'entities': entities,
    }
    if mode == 'reply':
        legacy['in_reply_to_status_id_str'] = parent_id
        legacy['in_reply_to_user_id_str'] = parent_author_id
    for key in ('retweet_count', 'reply_count', 'favorite_count', 'quote_count', 'bookmark_count',
                'possibly_sensitive', 'favorited', 'retweeted', 'bookmarked', 'truncated'):
        if key in tw:
            legacy[key] = tw[key]
    if media:
        legacy['extended_entities'] = {'media': deepcopy(media)}
    extra = blocks['tweet_extra_json']
    forbidden = {'id', 'author_id', 'created_at', 'text', 'conversation_id',
                 'referenced_tweets', 'public_metrics', 'attachments',
                 '_manual_reconstruction', 'includes', 'source', 'reply_settings',
                 'conversation_control_policy', 'view_count'}
    if any(key.startswith('_') for key in extra):
        raise ValueError('[tweet_extra_json] 不能伪造内部保留字段')
    if set(extra) & forbidden:
        raise ValueError('[tweet_extra_json] 不能覆盖身份、回复关系、正文、统计或已有字段：' +
                         ', '.join(sorted(set(extra) & forbidden)))
    tweet = {
        '__typename': 'Tweet', 'rest_id': tid,
        '_manual_reconstruction': deepcopy(marker),
        '_manual_author_profile': deepcopy(profile),
        '_manual_tweet_extra': {**deepcopy(extra), **{key: tw[key] for key in (
            'source', 'reply_settings', 'conversation_control_policy', 'view_count',
        ) if key in tw}},
        'core': {'user_results': {'result': to_graph_user(profile)}},
        'legacy': legacy,
    }
    response = {
        '_manual_reconstruction': deepcopy(marker),
        'data': {'threaded_conversation_with_injections_v2': {'instructions': [
            {'type': 'TimelineAddEntries', 'entries': [{
                'entryId': 'tweet-' + tid, 'entryType': 'TimelineTimelineItem',
                'content': {'entryType': 'TimelineTimelineItem', '__typename': 'TimelineTimelineItem',
                            'itemContent': {'__typename': 'TimelineTweet', 'itemType': 'TimelineTweet',
                                            'tweet_results': {'result': tweet}}},
            }]},
        ]}},
    }
    return response, tid, synthetic, mode


def main() -> int:
    parser = argparse.ArgumentParser(
        description='用 TXT 模板生成支持独立推文和回复的手工重建 Response；不修改本地归档')
    parser.add_argument('template', type=Path, help='填写好的 UTF-8 TXT 模板')
    parser.add_argument('--parent-json', type=Path, help='选填：上级推文 JSON；开启回复模式，否则为独立模式')
    parser.add_argument('--author-profile-from', type=Path,
                        help='选填：从这个 JSON 中按 [tweet] author_id 找到同一作者的完整资料')
    args = parser.parse_args()
    response, tid, synthetic, mode = create_response(
        args.template, args.parent_json, args.author_profile_from)
    output_name = ('ManualRecoveredReply_' if mode == 'reply' else 'ManualRecoveredTweet_') + tid + '.json'
    output = args.template.parent / output_name
    # Never overwrite pre-existing manual reconstruction; reject same-minute collision.
    with output.open('x', encoding='utf-8', newline='\n') as handle:
        json.dump(response, handle, ensure_ascii=False, indent=2)
        handle.write('\n')
    print('已生成：' + str(output.resolve()))
    print('模式：' + ('回复' if mode == 'reply' else '独立推文'))
    # 生成响应时已计算合成 ID；输出阶段直接读取十进制末尾零的真实数量。
    decimal_zeros = len(tid) - len(tid.rstrip('0')) if synthetic else 0
    print('推文 ID：' + tid + (f'（十进制末尾 {decimal_zeros} 个零的合成 ID，原始 ID 未知）'
                           if synthetic else '（真实 ID）'))
    if mode == 'reply':
        print('上级推文 ID：' + response['_manual_reconstruction']['parent_tweet_id'])
    print('手工标记：_manual_reconstruction（第49版导入器可完整保留作者资料）')
    print('原始 TXT、来源 JSON 均未修改；没有写入任何 WTD 归档。')
    return 0


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except FileExistsError as exc:
        print('错误：输出文件已存在，不会覆盖：' + str(exc.filename), file=sys.stderr)
        raise SystemExit(1)
    except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
        print('错误：' + str(exc), file=sys.stderr)
        raise SystemExit(1)
