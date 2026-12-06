#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""只读 WTD 归档查漏清单：五个分页、紧凑表格、完整 URL。

放在 download_archive.py 同目录，按 WTD 的惯例从该目录运行：
    python wtd_archive_diagnose.py 用户名
    python wtd_archive_diagnose.py 用户名 --output D:\\reports\\检查.html

不访问网络，不修改任何原始归档文件；默认在用户归档目录（USERNAME_archive）生成一份 HTML，也可用 --output 指定位置。
诊断 HTML 顶部可导出/导入离线勾选状态 JSON，同一账号的不同日期及后续版本报告可按「诊断类型 + 推文 ID」恢复。
导入覆盖当前报告勾选；状态文件中暂时不再出现的项目也会保留，供以后报告复用。
"""
from __future__ import annotations

import argparse
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from html import escape
import json
from pathlib import Path
import re
import sys
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

ID = re.compile(r"^\d{5,25}$")
USER = re.compile(r"^[A-Za-z0-9_]{1,15}$")
STAMP = re.compile(r"^\d{14}$")
FILE = re.compile(r"^(\d{14})_(\d{5,25})\.json$", re.I)
MAX_DEPTH = 64


def mapping(x: Any) -> dict:
    return x if isinstance(x, dict) else {}


def listing(x: Any) -> list:
    return x if isinstance(x, list) else []


def string(x: Any) -> str:
    return str(x).strip() if x is not None else ''


def ident(x: Any) -> str:
    s = string(x)
    return s if ID.fullmatch(s) else ''


def read_json(path: Path) -> Any:
    try:
        with path.open('r', encoding='utf-8-sig') as f:
            return json.load(f)
    except (OSError, ValueError, UnicodeError, RecursionError):
        return None


def node_id(node: dict) -> str:
    legacy = mapping(node.get('legacy'))
    return ident(node.get('id') or node.get('rest_id') or node.get('id_str') or legacy.get('id_str'))


def parent_id(node: dict) -> str:
    legacy = mapping(node.get('legacy'))
    for ref in listing(node.get('referenced_tweets')):
        if mapping(ref).get('type') == 'replied_to':
            tid = ident(mapping(ref).get('id'))
            if tid:
                return tid
    return ident(node.get('in_reply_to_status_id_str') or node.get('in_reply_to_status_id')
                 or legacy.get('in_reply_to_status_id_str') or legacy.get('in_reply_to_status_id'))


def conversation_id(node: dict) -> str:
    legacy = mapping(node.get('legacy'))
    return ident(node.get('conversation_id') or node.get('conversation_id_str')
                 or legacy.get('conversation_id_str') or legacy.get('conversation_id'))


def created_at(node: dict) -> str:
    return string(node.get('created_at') or mapping(node.get('legacy')).get('created_at'))


def tweet_text(node: dict) -> str:
    legacy = mapping(node.get('legacy'))
    note = mapping(mapping(mapping(node.get('note_tweet')).get('note_tweet_results')).get('result'))
    return string(note.get('text') or mapping(node.get('note_tweet')).get('text')
                  or node.get('full_text') or node.get('text') or legacy.get('full_text') or legacy.get('text'))


def has_media(node: dict) -> bool:
    legacy = mapping(node.get('legacy'))
    if listing(mapping(node.get('attachments')).get('media_keys')):
        return True
    if listing(mapping(legacy.get('extended_entities')).get('media')):
        return True
    if listing(mapping(legacy.get('entities')).get('media')):
        return True
    if listing(mapping(node.get('extended_entities')).get('media')):
        return True
    if listing(mapping(node.get('entities')).get('media')):
        return True
    return False


def author_evidence(node: dict, payload: dict | None = None) -> bool:
    legacy = mapping(node.get('legacy'))
    core = mapping(mapping(mapping(node.get('core')).get('user_results')).get('result'))
    user = mapping(node.get('user'))
    uid = ident(node.get('author_id') or legacy.get('user_id_str') or core.get('rest_id')
                or user.get('id_str') or user.get('id'))
    if uid:
        return True
    if string(legacy.get('screen_name') or node.get('screen_name') or user.get('screen_name')):
        return True
    return False


def usable(node: dict, expected: str = '', payload: dict | None = None) -> bool:
    if not isinstance(node, dict):
        return False
    tid = node_id(node)
    if not tid or (expected and tid != expected):
        return False
    # 正文或真实媒体必须至少有一种。没有内容的占位、错误响应不算真实推文。
    if not tweet_text(node) and not has_media(node):
        return False
    # ID + 内容不足以排除含假 id 的错误对象；至少要有一项真实推文元数据。
    return bool(author_evidence(node, payload) or created_at(node))


def primary_node(payload: dict, wanted: str, core) -> dict | None:
    # 最常见的 v2 独立 JSON，严格要求 data.id 与文件/清单 ID 一致。
    data = mapping(payload.get('data'))
    if node_id(data) == wanted:
        return data
    # WTD 的 GraphQL / Wayback 旧格式由原工具解析，仍强制 ID 相符。
    try:
        found = core.find_primary_tweet_node(payload, core.reconstruct_original_url('i', wanted))
        if isinstance(found, dict) and node_id(found) == wanted:
            return found
    except (AttributeError, TypeError, ValueError, KeyError):
        pass
    return None


def root_proven(node: dict) -> bool:
    if parent_id(node):
        return False
    tid = node_id(node)
    conv = conversation_id(node)
    # 对有会话 ID 的节点，只有会话 ID = 本推文 ID 才是根。
    if conv:
        return conv == tid
    # 无 conversation_id 的老式真实推文，只有明确给出了无回复标记才可能确认。
    if 'referenced_tweets' in node and listing(node.get('referenced_tweets')):
        return all(mapping(r).get('type') != 'replied_to' for r in listing(node['referenced_tweets']))
    legacy = mapping(node.get('legacy'))
    for container in (node, legacy):
        if ('in_reply_to_status_id_str' in container or 'in_reply_to_status_id' in container):
            return True
    return False


def extracts_embedded(payload: dict) -> tuple[dict[str, dict], dict[str, dict]]:
    """返回当前独立 JSON 内的有效嵌入推文，以及有 ID 但内容无效的嵌入项。

    只遍历 includes.tweets、WTD 缓存的 posts.payload，不递归任意字段，
    防止误把无关 quoted/user 对象当成上级，也避免恶性嵌套扫描。
    """
    good: dict[str, dict] = {}
    bad: dict[str, dict] = {}
    todo: list[tuple[dict, int]] = [(payload, 0)]
    seen: set[int] = set()
    while todo:
        current, depth = todo.pop()
        if depth > 16 or id(current) in seen or len(seen) > 50000:
            continue
        seen.add(id(current))
        inc = mapping(current.get('includes'))
        for raw in listing(inc.get('tweets')):
            node = mapping(raw)
            tid = node_id(node)
            if tid:
                (good if usable(node, tid, current) else bad).setdefault(tid, node)
        pf = mapping(current.get('_pale_fire'))
        chains = mapping(pf.get('x_api_reply_chains'))
        for entry in chains.values():
            for item in listing(mapping(entry).get('posts')):
                item = mapping(item)
                embedded_payload = mapping(item.get('payload'))
                if not embedded_payload:
                    continue
                candidate = mapping(embedded_payload.get('data'))
                cached_id = ident(item.get('id'))
                tid = node_id(candidate)
                if tid and (not cached_id or cached_id == tid):
                    (good if usable(candidate, tid, embedded_payload) else bad).setdefault(tid, candidate)
                todo.append((embedded_payload, depth + 1))
    return good, bad


def cache_errors(payload: dict) -> set[str]:
    errors: set[str] = set()
    for entry in mapping(mapping(payload.get('_pale_fire')).get('x_api_reply_chains')).values():
        err = mapping(mapping(entry).get('terminal_error'))
        if string(err.get('message')) and ident(err.get('id')):
            errors.add(ident(err['id']))
    return errors


@dataclass
class Snapshot:
    timestamp: str
    original_url: str
    filename: str
    tid: str
    path: Path


@dataclass
class Primary:
    tid: str
    path: Path
    node: dict
    embedded: dict[str, dict]
    errors: set[str]
    payload: dict | None = None
    invalid_embedded: set[str] = field(default_factory=set)


@dataclass
class MissingParent:
    children: set[str] = field(default_factory=set)
    categories: set[str] = field(default_factory=set)
    json_files: set[str] = field(default_factory=set)


def quote_reference_ids(node: dict, core) -> list[str]:
    """跟随 WTD 引用修复器的识别规则：v2、旧版 v1、GraphQL 引用卡片。"""
    finder = getattr(core, '_wtdq_quote_ids', None)
    if callable(finder):
        return [tid for value in finder(core, node) if (tid := ident(value))]
    ids: list[str] = []
    def add(value):
        tid = ident(value)
        if tid and tid not in ids:
            ids.append(tid)
    for ref in listing(node.get('referenced_tweets')):
        if mapping(ref).get('type') == 'quoted':
            add(mapping(ref).get('id'))
    legacy = mapping(node.get('legacy'))
    for field in ('quoted_status_id_str', 'quoted_status_id'):
        add(node.get(field))
        add(legacy.get(field))
    for key in ('quoted_tweet_results', 'quoted_status_result'):
        wrap = mapping(node.get(key))
        add(wrap.get('rest_id'))
        add(mapping(wrap.get('result')).get('rest_id'))
    for raw in (node.get('quoted_status_permalink'), legacy.get('quoted_status_permalink')):
        link = mapping(raw)
        found = re.search(r'/status/(\d{5,25})(?:\b|/|$)',
                          string(link.get('expanded') or link.get('expanded_url')))
        if found:
            add(found.group(1))
    return ids


def contains_usable_quote(core, payload: dict, quote_id: str, embedded: dict[str, dict]) -> bool:
    """优先采用 WTD 当前实际渲染/修复使用的引用完整性检查。"""
    checker = getattr(core, '_wtdq_embedded', None)
    if callable(checker):
        return bool(checker(core, payload, quote_id))
    return quote_id in embedded and usable(embedded[quote_id], quote_id, payload)


@dataclass
class MissingQuote:
    referrers: set[str] = field(default_factory=set)
    categories: set[str] = field(default_factory=set)
    json_files: set[str] = field(default_factory=set)



@dataclass
class MissingMedium:
    kind: str
    url: str
    state: str
    json_files: set[str] = field(default_factory=set)
    suggested_filename: str = ''


class DiagnoseError(RuntimeError):
    pass


def resolve_paths(core, username: str) -> tuple[Path, Path, Path]:
    _, asset_dir, _, json_dir, _ = core.build_output_paths(username)
    return asset_dir, json_dir, core.snapshot_manifest_path(asset_dir)


def load_manifest(manifest_path: Path, json_dir: Path, username: str) -> list[Snapshot]:
    if not manifest_path.is_file():
        raise DiagnoseError(f'没有找到 snapshots.json：{manifest_path}')
    manifest = read_json(manifest_path)
    if not isinstance(manifest, dict) or not isinstance(manifest.get('snapshots'), list):
        raise DiagnoseError('snapshots.json 无法解析或结构错误；停止诊断，避免虚假的缺失清单')
    recorded_user = string(manifest.get('user'))
    if recorded_user and recorded_user.casefold() != username.casefold():
        raise DiagnoseError(f'snapshots.json 的账号是 {recorded_user}，不是 @{username}')
    snapshots: list[Snapshot] = []
    for item in manifest['snapshots']:
        obj = mapping(item)
        filename = string(obj.get('json_filename'))
        if not filename or Path(filename).name != filename or ('\\' in filename) or ('/' in filename):
            continue
        parsed = FILE.fullmatch(filename)
        tid = parsed.group(2) if parsed else ''
        url = string(obj.get('original_url'))
        match = re.search(r'/status/(\d{5,25})(?:\D|$)', url, flags=re.I)
        if not tid and match:
            tid = match.group(1)
        if not tid:
            continue
        ts = string(obj.get('timestamp')) or (parsed.group(1) if parsed else '')
        snapshots.append(Snapshot(ts, url, filename, tid, json_dir / filename))
    return snapshots


def original_link(tid: str) -> str:
    return f'https://x.com/i/status/{tid}'


def wayback_link(tid: str, exact: Snapshot | None = None) -> str:
    if exact and STAMP.fullmatch(exact.timestamp) and exact.original_url.startswith(('https://', 'http://')):
        return f'https://web.archive.org/web/{exact.timestamp}/{exact.original_url}'
    return f'https://web.archive.org/web/*/https://twitter.com/i/status/{tid}'


def link_cell(tid: str, exact: Snapshot | None = None) -> str:
    a = original_link(tid)
    b = wayback_link(tid, exact)
    # 完整可点击 URL、竖排，绝不改成“原推文 / Wayback”文字标签。
    return ('<td class="urls">'
            f'<a href="{escape(a, quote=True)}" target="_blank" rel="noopener noreferrer">{escape(a)}</a>'
            f'<a href="{escape(b, quote=True)}" target="_blank" rel="noopener noreferrer">{escape(b)}</a>'
            '</td>')


def find_best_snapshot(snapshots: dict[str, list[Snapshot]], tid: str) -> Snapshot | None:
    rows = snapshots.get(tid, [])
    return next((s for s in rows if STAMP.fullmatch(s.timestamp)), None)



def load_media_index_for_scan(core, asset_dir: Path) -> tuple[dict[str, str], str]:
    """只读完整索引，不使用会静默丢弃坏条目的 load_media_cache。"""
    index_path = core.media_index_path(asset_dir)
    if not index_path.is_file():
        return {}, '没有找到 media_index.json；媒体链接仅能标为索引无记录，不能确认本地是否下载'
    payload = read_json(index_path)
    if (not isinstance(payload, dict)
            or any(not isinstance(key, str) or not isinstance(value, str)
                   for key, value in payload.items())):
        return {}, 'media_index.json 无法读取或结构异常；本次跳过媒体检查以免错误报告大量缺失'
    return payload, ''


def media_filename_from_url(url: str) -> str:
    """索引缺少文件名时，从原始媒体 URL 取最后一段作补录文件名。"""
    parts = urlsplit(url)
    name = unquote(parts.path.rsplit('/', 1)[-1]).strip()
    # 常见旧版 Twitter 图片链接可能带 :large、:orig 等尺寸后缀。
    name = re.sub(r':(?:thumb|small|medium|large|orig|4096x4096)$', '', name, flags=re.I)
    # 新版 pbs.twimg.com/media/ID?format=jpg&name=large：补回文件扩展名。
    if name and not Path(name).suffix:
        fmt = parse_qs(parts.query).get('format', [''])[0].lower()
        if fmt in {'jpg', 'jpeg', 'png', 'webp', 'gif'}:
            name += '.' + fmt
    if not name or name in ('.', '..') or any(c in name for c in '/\\<>:"|?*'):
        return ''
    return name


def media_file_issue(url: str, index: dict[str, str], asset_dir: Path, media_dir: Path) -> str:
    """基于 WTD URL -> 相对路径索引和文件真实性判断；不写任何媒体/索引。"""
    if url not in index:
        return '媒体索引无此 URL（无法确认是否下载）'
    recorded = index[url]
    if not recorded.strip():
        return '媒体索引对应路径为空'
    normalized = recorded.replace('\\', '/')
    prefix = asset_dir.name + '/media/'
    if not normalized.startswith(prefix):
        return '媒体索引路径不符合 WTD 目录结构'
    filename = normalized[len(prefix):]
    if not filename or '/' in filename or filename in ('.', '..'):
        return '媒体索引中的文件名无效'
    media_path = media_dir / filename
    try:
        if not media_path.is_file():
            return '索引有记录，但本地媒体文件不存在'
        if media_path.stat().st_size == 0:
            return '本地媒体文件为空（0 字节）'
    except OSError:
        return '本地媒体文件无法读取'
    return ''


def media_references_from_payload(core, payload: dict, tweet_id: str) -> list[tuple[str, str]]:
    """与 WTD 媒体下载一致：照片、选中的视频码率、视频封面及引用媒体。"""
    context = core.ReplyChainLookupContext(
        use_local_json=False, use_wayback=False, allow_conversation_wayback=False)
    # 不进行 X API/Wayback/本地回复补抓，不把媒体扫描变成归档修复。
    _text, media_items, _reply, referenced = core.extract_tweet_content(
        payload,
        core.reconstruct_original_url('i', tweet_id),
        x_bearer_token='',
        x_api_reply_chain_depth=0,
        reply_chain_lookup_context=context,
        allow_reply_chain_media_lookup=False,
    )
    found: dict[str, str] = {}
    for group, quoted in ((media_items, False),
                          ([m for ref in referenced for m in getattr(ref, 'media', [])], True)):
        for item in group:
            kind = getattr(item, 'kind', '')
            url = getattr(item, 'url', '')
            poster = getattr(item, 'poster_url', '')
            prefix = '引用' if quoted else ''
            if kind in ('image', 'video') and isinstance(url, str) and url:
                if core.is_twitter_media_asset_url(url):
                    found.setdefault(url, prefix + ('视频' if kind == 'video' else '图片'))
            if kind == 'video' and isinstance(poster, str) and poster:
                if core.is_twitter_media_asset_url(poster):
                    found.setdefault(poster, prefix + '视频缩略图')
    return [(kind, url) for url, kind in found.items()]


def scan_missing_media(core, username: str, primaries: list[Primary], asset_dir: Path):
    """同一推文多份快照合并；只检查当前本地有效独立 JSON，不删除/修复媒体。"""
    _html, _assets, media_dir, _json, _assets_name = core.build_output_paths(username)
    index, warning = load_media_index_for_scan(core, asset_dir)
    errors: list[str] = []
    # 索引文件损坏时不把全部 URL 误判为缺失。
    if warning and '跳过媒体检查' in warning:
        return {}, [warning]
    if warning:
        errors.append(warning)
    by_tweet: dict[str, dict[str, MissingMedium]] = defaultdict(dict)
    for post in primaries:
        if not isinstance(post.payload, dict):
            errors.append(f'{post.path.name}：JSON 内容无法读取')
            continue
        try:
            references = media_references_from_payload(core, post.payload, post.tid)
        except Exception as exc:
            # 此次快照无法判断媒体，单独提示；不伪造“无缺失”的结论。
            errors.append(f'{post.path.name}：媒体解析失败（{type(exc).__name__}：{exc}）')
            continue
        for kind, url in references:
            state = media_file_issue(url, index, asset_dir, media_dir)
            if not state:
                continue
            entry = by_tweet[post.tid].get(url)
            if entry is None:
                # 优先使用有效的索引文件名；没有时直接取 URL 末尾的媒体文件名。
                recorded = index.get(url, '').replace('\\', '/')
                prefix = asset_dir.name + '/media/'
                local_name = recorded[len(prefix):] if recorded.startswith(prefix) else ''
                if (not local_name or '/' in local_name or '\\' in local_name
                        or local_name in ('.', '..')):
                    local_name = media_filename_from_url(url)
                entry = MissingMedium(kind, url, state, suggested_filename=local_name)
                by_tweet[post.tid][url] = entry
            entry.json_files.add(post.path.name)
    return {tid: list(items.values()) for tid, items in by_tweet.items()}, errors

def diagnose(core, username: str):
    asset_dir, json_dir, manifest_path = resolve_paths(core, username)
    if not json_dir.is_dir():
        raise DiagnoseError(f'没有找到归档 JSON 目录：{json_dir}')
    snapshots = load_manifest(manifest_path, json_dir, username)
    by_tid: dict[str, list[Snapshot]] = defaultdict(list)
    for snap in snapshots:
        by_tid[snap.tid].append(snap)

    # ① 只判断文件本身是否缺失，不根据其他快照推断这条记录已归档。
    missing_snapshots: list[Snapshot] = []
    keys: set[tuple[str, str, str]] = set()
    for snap in snapshots:
        if snap.path.is_file():
            continue
        k = (snap.timestamp, snap.original_url, snap.filename)
        if k not in keys:
            missing_snapshots.append(snap)
            keys.add(k)

    # 同时检查实际存在的独立 JSON 文件，不限于清单；数据永远只读。
    all_files = sorted(json_dir.glob('*.json'))
    roots_invalid: list[tuple[str, Snapshot | None, Path]] = []
    primaries: list[Primary] = []
    globally_primary: dict[str, dict] = {}
    globally_embedded: dict[str, dict] = {}
    unattributed: list[Path] = []

    for path in all_files:
        match = FILE.fullmatch(path.name)
        if not match:
            continue
        tid = match.group(2)
        obj = read_json(path)
        if isinstance(obj, dict):
            embedded, invalid_embedded = extracts_embedded(obj)
            for eid, node in embedded.items():
                globally_embedded.setdefault(eid, node)
        else:
            embedded = {}
            invalid_embedded = {}
        node = primary_node(obj, tid, core) if isinstance(obj, dict) else None
        if node is not None and usable(node, tid, obj):
            globally_primary.setdefault(tid, node)
            primaries.append(Primary(tid, path, node, embedded, cache_errors(obj), obj, set(invalid_embedded)))
        else:
            # 没有真实内容的主推文无法凭空判断是不是回复。检查现存的部分字段；
            # 若不能确认是根，就不强行塞进②，避免把下级回复错误归类。
            fragment = node or mapping(mapping(obj).get('data'))
            if node_id(fragment) == tid and root_proven(fragment):
                roots_invalid.append((tid, find_best_snapshot(by_tid, tid), path))
            else:
                unattributed.append(path)

    # 即使本文件无效，也可以通过其他历史快照的同 ID 元信息确认其根身份。
    still_unknown: list[Path] = []
    for path in unattributed:
        match = FILE.fullmatch(path.name)
        tid = match.group(2) if match else ''
        known = globally_primary.get(tid) or globally_embedded.get(tid)
        if known and root_proven(known):
            roots_invalid.append((tid, find_best_snapshot(by_tid, tid), path))
        else:
            still_unknown.append(path)

    # ③ 仅处理已有有效主推文中的回复关系，不拿根推文或损坏主推文冒充回复缺链。
    missing_parents: dict[str, MissingParent] = defaultdict(MissingParent)

    def classify(missing: str, record: Primary) -> str:
        if missing in globally_primary:
            return '本地有效内容未正确嵌入，待修复回复链'
        if missing in record.embedded:
            return '当前回复链已包含，但仍有错误缓存'
        if missing in globally_embedded:
            return '本地有效内容未正确嵌入，待修复回复链'
        return '本地未找到有效上级推文'

    for post in primaries:
        child_parent = parent_id(post.node)
        if not child_parent:
            continue
        current = post.node
        seen = {post.tid}
        for _ in range(MAX_DEPTH):
            next_id = parent_id(current)
            if not next_id or next_id in seen:
                break
            seen.add(next_id)
            local_parent = post.embedded.get(next_id)
            if local_parent is not None:
                current = local_parent
                continue
            issue = missing_parents[next_id]
            issue.children.add(post.tid)
            issue.json_files.add(post.path.name)
            issue.categories.add(classify(next_id, post))
            # 从全局可用的真实内容继续追溯，识别更深处的缺失；
            # 但不会把它当作已经嵌入当前 JSON。
            other = globally_primary.get(next_id) or globally_embedded.get(next_id)
            if other is None:
                break
            current = other

        # 缓存错误不能直接判定数据缺失，必须结合真实内容检查。
        for failed_id in post.errors:
            if failed_id in post.embedded:
                continue
            issue = missing_parents[failed_id]
            issue.children.add(post.tid)
            issue.json_files.add(post.path.name)
            issue.categories.add(classify(failed_id, post))
            # 只有本地确实存在有效的上级内容时，旧错误缓存才是独立的
            # 引用异常；真正缺失上级时，旧失败记录不另列为问题。
            if failed_id in globally_primary or failed_id in globally_embedded:
                issue.categories.add('旧错误缓存仍引用此上级')

    # ④ 以有效主推文为起点，沿已嵌入的引用链逐层检查。
    # 同一个引用 ID 只显示一行，并保留所有实际引用它的推文 ID。
    missing_quotes: dict[str, MissingQuote] = defaultdict(MissingQuote)
    for post in primaries:
        payload = mapping(post.payload)
        todo: list[tuple[dict, int]] = [(post.node, 0)]
        seen: set[str] = set()
        while todo:
            current, depth = todo.pop()
            current_id = node_id(current)
            if not current_id or current_id in seen or depth > 16:
                continue
            seen.add(current_id)
            for qid in quote_reference_ids(current, core):
                if qid == current_id:
                    continue
                if contains_usable_quote(core, payload, qid, post.embedded):
                    # 嵌入内容真实可用时继续扫描引用的引用；只是 ID 占位不算。
                    quoted_node = post.embedded.get(qid)
                    if quoted_node is None:
                        finder = getattr(core, 'find_tweet_node_by_id', None)
                        if callable(finder):
                            quoted_node = finder(payload, qid)
                    if isinstance(quoted_node, dict) and usable(quoted_node, qid, payload):
                        todo.append((quoted_node, depth + 1))
                    continue
                issue = missing_quotes[qid]
                issue.referrers.add(current_id)
                issue.json_files.add(post.path.name)
                if qid in globally_primary or qid in globally_embedded:
                    issue.categories.add('本地有有效内容，但当前 JSON 未正确嵌入')
                elif qid in post.invalid_embedded or (
                    callable(getattr(core, 'find_tweet_node_by_id', None))
                    and isinstance(core.find_tweet_node_by_id(payload, qid), dict)
                ):
                    issue.categories.add('当前 JSON 有引用占位，但内容无效')
                else:
                    issue.categories.add('本地未找到有效引用推文')
                # 引用内容虽在 JSON 内，但 WTD 无法通过当前引用边识别时也要报出。
                finder = getattr(core, '_get_referenced_tweet_ids', None)
                if callable(finder) and qid not in finder(current, 'quoted'):
                    issue.categories.add('引用关系未被 WTD 正确识别')

    missing_media, media_errors = scan_missing_media(core, username, primaries, asset_dir)
    return (missing_snapshots, roots_invalid, missing_parents, missing_quotes,
            by_tid, still_unknown, len(all_files), len(snapshots), set(globally_primary),
            missing_media, media_errors)


def group_missing_snapshots(missing: list[Snapshot]) -> dict[str, list[Snapshot]]:
    """仅聚合第一页展示，逐份快照缺失检查仍保持不变。"""
    grouped: dict[str, list[Snapshot]] = defaultdict(list)
    for snap in sorted(missing, key=lambda item: (int(item.tid), item.timestamp, item.filename, item.original_url)):
        grouped[snap.tid].append(snap)
    return grouped


def grouped_snapshot_link_cell(tid: str, snapshots: list[Snapshot]) -> str:
    if len(snapshots) == 1:
        return link_cell(tid, snapshots[0])
    original = original_link(tid)
    first = snapshots[0]
    first_url = wayback_link(tid, first)
    parts = [
        '<td class="urls">',
        f'<a href="{escape(original, quote=True)}" target="_blank" rel="noopener noreferrer">{escape(original)}</a>',
        f'<a href="{escape(first_url, quote=True)}" target="_blank" rel="noopener noreferrer">{escape(first_url)}</a>',
        f'<span class="snapshot-file">JSON：{escape(first.filename)}</span>',
        f'<details class="more-snapshots"><summary>其余 {len(snapshots) - 1} 份缺失快照（展开）</summary>',
    ]
    for snap in snapshots[1:]:
        url = wayback_link(tid, snap)
        parts.extend([
            '<div class="snapshot-entry">',
            f'<a href="{escape(url, quote=True)}" target="_blank" rel="noopener noreferrer">{escape(url)}</a>',
            f'<span class="snapshot-file">JSON：{escape(snap.filename)}</span>',
            '</div>',
        ])
    parts.extend(['</details>', '</td>'])
    return ''.join(parts)


def generate_html(username: str, result) -> str:
    missing, invalid, parents, quotes, by_tid, unknown, _, _, archived_ids, missing_media, media_errors = result
    grouped_missing = group_missing_snapshots(missing)
    pending_groups = {tid: snaps for tid, snaps in grouped_missing.items() if tid not in archived_ids}
    archived_groups = {tid: snaps for tid, snaps in grouped_missing.items() if tid in archived_ids}

    # 勾选状态稳定标识：诊断类型 + 推文 ID；不绑定报告版本、行序或快照文件名。
    # 同一推文的不同诊断问题独立记录；第一页的普通/折叠快照共用一个类型。
    def check_cell(tid: str, category: str) -> str:
        return (f'<td class="check"><input type="checkbox" class="row-check" '
                f'data-check-category="{escape(category, quote=True)}" '
                f'data-check-tid="{escape(tid, quote=True)}" '
                f'autocomplete="off" aria-label="标记推文 {escape(tid, quote=True)} 已处理"></td>')
    def snapshot_rows(groups: dict[str, list[Snapshot]]) -> str:
        parts = []
        for tid, snapshots in groups.items():
            count_label = (f'<span class="snapshot-count">{len(snapshots)} 份缺失快照</span>'
                           if len(snapshots) > 1 else '')
            parts.append(
                f'<tr>{check_cell(tid, 'snapshots')}<td class="id">{escape(tid)}{count_label}</td>'
                f'{grouped_snapshot_link_cell(tid, snapshots)}</tr>')
        return ''.join(parts)
    rows1 = snapshot_rows(pending_groups)
    rows1_archived = snapshot_rows(archived_groups)
    rows2 = ''.join(
        f'<tr>{check_cell(tid, 'invalid-root')}<td class="id">{escape(tid)}</td>{link_cell(tid, snap)}</tr>'
        for tid, snap, path in sorted(invalid, key=lambda x: (int(x[0]), x[2].name)))
    def affected_json_cell(filenames: set[str]) -> str:
        # 列出的是真正扫描到该缺失关系的独立 JSON 文件，而非嵌入推文的 ID。
        # 一个缺失 ID 可能涉及多份历史快照，全部保留，避免难以定位。
        contents = ''.join(
            f'<span class="json-file">{escape(name)}</span>'
            for name in sorted(filenames)
        )
        return f'<td class="json-files">{contents}</td>'

    rows3_parts = []
    for missing_id, issue in sorted(parents.items(), key=lambda kv: int(kv[0])):
        children = ', '.join(sorted(issue.children, key=int))
        categories = issue.categories
        if '本地有效内容未正确嵌入，待修复回复链' in categories:
            reason = '本地有效内容未正确嵌入，待修复回复链'
        elif '本地未找到有效上级推文' in categories:
            reason = '本地未找到有效上级推文'
        elif '旧错误缓存仍引用此上级' in categories:
            reason = '仍有旧错误缓存'
        else:
            reason = '当前回复链已包含，但仍有错误缓存'
        rows3_parts.append(
            f'<tr>{check_cell(missing_id, 'missing-parent')}<td class="id">{escape(missing_id)}</td>'
            f'{link_cell(missing_id, find_best_snapshot(by_tid, missing_id))}'
            f'<td class="state">{escape(reason)}</td>'
            f'<td class="children">{escape(children)}</td></tr>')
    rows3 = ''.join(rows3_parts)

    rows4_parts = []
    for quote_id, issue in sorted(quotes.items(), key=lambda kv: int(kv[0])):
        reasons = issue.categories
        if '引用关系未被 WTD 正确识别' in reasons:
            reason = '引用关系未被 WTD 正确识别'
        elif '本地有有效内容，但当前 JSON 未正确嵌入' in reasons:
            reason = '本地有效内容未正确嵌入，待修复引用'
        elif '当前 JSON 有引用占位，但内容无效' in reasons:
            reason = '当前 JSON 有引用占位，但内容无效'
        else:
            reason = '本地未找到有效引用推文'
        referrers = ', '.join(sorted(issue.referrers, key=int))
        rows4_parts.append(
            f'<tr>{check_cell(quote_id, 'missing-quote')}<td class="id">{escape(quote_id)}</td>'
            f'{link_cell(quote_id, find_best_snapshot(by_tid, quote_id))}'
            f'<td class="state">{escape(reason)}</td>'
            f'<td class="children">{escape(referrers)}</td>'
            f'{affected_json_cell(issue.json_files)}</tr>')
    rows4 = ''.join(rows4_parts)

    def table(rows: str, headers: list[str], empty_text: str = '无缺失记录') -> str:
        th = ''.join(('<th class="check">' if i == 0 else '<th>') + escape(h) + '</th>'
                     for i, h in enumerate(headers))
        return (f'<table><colgroup><col class="check-col"></colgroup><thead><tr>{th}</tr></thead><tbody>'
                + (rows if rows else f'<tr><td colspan="{len(headers)}" class="empty">{escape(empty_text)}</td></tr>')
                + '</tbody></table>')
    panel1 = table(rows1, ['已处理', '推文 ID', '链接'], '没有尚未归档的推文')
    archived_snapshot_count = sum(len(snaps) for snaps in archived_groups.values())
    panel1_archived = (
        '<details class="archived-group"><summary>'
        f'已归档 ID 的其他缺失快照（{len(archived_groups)} 条推文 / '
        f'{archived_snapshot_count} 份快照，点击展开）'
        '</summary><div class="table-wrap">'
        + table(rows1_archived, ['已处理', '推文 ID', '链接'])
        + '</div></details>'
    ) if archived_groups else ''
    panel2 = table(rows2, ['已处理', '推文 ID', '链接'])
    panel3 = table(rows3, ['已处理', '缺失上级 ID', '链接', '问题情况', '受影响下级回复'])
    panel4 = table(rows4, ['已处理', '缺失引用 ID', '链接', '问题情况', '受影响推文ID', '受影响的JSON'])
    # ⑤ 每个推文 ID 一行，逐条列出异常媒体的原始完整 URL 和来源 JSON。
    media_rows = []
    for tid, entries in sorted(missing_media.items(), key=lambda pair: int(pair[0])):
        parts = []
        for entry in sorted(entries, key=lambda item: (item.kind, item.url)):
            link = (f'<a href="{escape(entry.url, quote=True)}" target="_blank" '
                    f'rel="noopener noreferrer">{escape(entry.url)}</a>')
            files = ''.join(f'<span class="json-file">{escape(name)}</span>'
                            for name in sorted(entry.json_files))
            # 索引有文件名则优先使用，否则使用 URL 的最后一段文件名。
            media_name = entry.suggested_filename
            copy_button = (
                '<button type="button" class="media-copy" '
                f'data-media="{escape(media_name, quote=True)}" '
                f'data-url="{escape(entry.url, quote=True)}" '
                'title="复制 media= 和 url=，加入批量补录 TXT">复制补录条目</button>'
            )
            parts.append('<div class="media-entry">'
                         f'<strong>{escape(entry.kind)}</strong> · {escape(entry.state)}'
                         + link + copy_button + files + '</div>')
        media_rows.append(
            f'<tr>{check_cell(tid, 'missing-media')}<td class="id">{escape(tid)}</td>'
            f'{link_cell(tid, find_best_snapshot(by_tid, tid))}'
            f'<td class="media-links">{"".join(parts)}</td></tr>')
    panel5 = table(''.join(media_rows),
                   ['已处理', '推文 ID', '推文链接', '缺失媒体及原始链接'],
                   '未发现媒体缺失或索引异常')
    panel5_hint = ('<p class="media-guide">点击每条媒体旁的「复制补录条目」，将内容追加到同一个 UTF-8 TXT：'
                   '<code>media=文件名</code>、<code>url=原始媒体URL</code>。'
                   '索引中没有文件名时自动提取媒体 URL 末尾的文件名。'
                   '补录器不负责下载媒体。</p>')
    media_warning = ''
    if media_errors:
        detail = ''.join('<li>' + escape(err) + '</li>' for err in media_errors)
        media_warning = (f'<details class="scan-warning"><summary>媒体扫描注意事项（{len(media_errors)}，展开查看）'
                         '</summary><ul>' + detail + '</ul></details>')
    # HTML 完全离线；只增加可携带的勾选状态导入/导出，不改五页诊断规则。
    return '''<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>WTD 归档诊断 - ''' + escape(username) + '''</title>
<style>
:root{color-scheme:light dark;font-family:Arial,"Microsoft YaHei",sans-serif;font-size:13px}
body{margin:14px auto;max-width:1550px;padding:0 12px;color:light-dark(#222,#ddd);background:light-dark(#fff,#171717)}
h1{font-size:16px;font-weight:600;margin:6px 0 12px}
nav{display:flex;gap:4px;border-bottom:1px solid #999;margin-bottom:10px;flex-wrap:wrap}
nav button{appearance:none;border:1px solid #aaa;border-bottom:none;border-radius:5px 5px 0 0;background:transparent;color:inherit;padding:7px 12px;cursor:pointer;font:inherit}
nav button[aria-selected="true"]{background:light-dark(#e9eef5,#353b43);font-weight:bold}
section[hidden]{display:none}
.table-wrap{width:100%;overflow-x:auto}
table{border-collapse:collapse;width:100%;table-layout:auto;font-size:12px}
th,td{text-align:left;padding:5px 9px;border:1px solid light-dark(#ddd,#505050);vertical-align:top;line-height:1.38}
th{background:light-dark(#f0f0f0,#303030);position:sticky;top:0;white-space:nowrap}
tbody tr:nth-child(even){background:light-dark(#fafafa,#1f1f1f)}
/* 已处理项高亮；置于斑马纹规则之后，保证整行统一变色。 */
tbody tr.is-checked,tbody tr.is-checked:nth-child(even){background:light-dark(#dff4e6,#254734)}
col.check-col{width:63px}
th.check,td.check{box-sizing:border-box;width:63px;min-width:63px;max-width:63px;text-align:center;vertical-align:middle;padding:5px 6px;white-space:nowrap}
.row-check{width:16px;height:16px;cursor:pointer;vertical-align:middle;margin:0}
td.id{font-family:Consolas,monospace;white-space:nowrap;width:190px}
td.urls{min-width:410px;max-width:670px;overflow-wrap:anywhere}
td.urls a,td.media-links a{display:block;white-space:normal;color:light-dark(#0755a5,#88bbff);text-decoration:none}
td.urls a:hover,td.media-links a:hover{text-decoration:underline}
.snapshot-count{display:block;margin-top:3px;color:light-dark(#666,#aaa);font:11px Arial,"Microsoft YaHei",sans-serif}
.archived-group{margin-top:18px;border-top:1px solid light-dark(#ccc,#555);padding-top:12px}
.archived-group>summary{font-weight:600;cursor:pointer;padding:7px 9px;color:light-dark(#444,#ccc);background:light-dark(#f2f3f5,#282b30);border-radius:4px;user-select:none}
.archived-group>.table-wrap{margin-top:8px}
.more-snapshots{margin-top:4px}
.more-snapshots summary{cursor:pointer;color:light-dark(#444,#bbb);font-size:11px;user-select:none}
.snapshot-entry{padding:5px 0 3px 12px;border-top:1px dashed light-dark(#ddd,#555)}
.snapshot-entry:first-of-type{margin-top:5px}
.snapshot-file{display:block;color:light-dark(#777,#aaa);font-size:11px;overflow-wrap:anywhere}
td.state{min-width:190px;width:240px}td.children{min-width:210px;font-family:Consolas,monospace;overflow-wrap:anywhere}
td.json-files{min-width:240px;font-family:Consolas,monospace;overflow-wrap:anywhere}
.json-file{display:block;white-space:normal}
td.media-links{min-width:430px;max-width:850px;overflow-wrap:anywhere}
.media-entry{padding:6px 0;border-bottom:1px dotted light-dark(#ccc,#555)}
.media-entry:last-child{border-bottom:0}
.media-entry>a{margin-top:3px}
.media-copy{display:inline-block;font:inherit;font-size:11px;margin-top:5px;padding:3px 8px;border:1px solid light-dark(#aaa,#666);border-radius:4px;background:transparent;color:inherit;cursor:pointer}
.media-copy:hover{background:light-dark(#e9eef5,#343a44)}
.media-copy-hint{display:block;color:light-dark(#865600,#f2c276);font-size:11px;margin-top:3px}
.media-guide{font-size:12px;line-height:1.65;margin:0 0 10px;overflow-wrap:anywhere}
.media-guide code{font-family:Consolas,monospace}
.scan-warning{margin-top:12px;border-top:1px solid light-dark(#ccc,#555);padding:10px 0}
.scan-warning>summary{cursor:pointer;font-weight:600}
.scan-warning li{padding:2px;overflow-wrap:anywhere}
td.empty{text-align:center;color:gray;padding:14px}
.check-tools{display:flex;gap:7px;align-items:center;flex-wrap:wrap;padding:7px 0 9px}
.check-tools button{font:inherit;border:1px solid light-dark(#a9a9a9,#777);border-radius:4px;background:transparent;color:inherit;padding:5px 9px;cursor:pointer}
.check-tools button:hover{background:light-dark(#e9eef5,#353b43)}
.auto-check-label{display:inline-flex;gap:6px;align-items:center;font-size:12px;cursor:pointer;white-space:nowrap}
.auto-check-label input{width:15px;height:15px;cursor:pointer;margin:0}
.check-state-hint{font-size:11px;color:light-dark(#666,#aaa);line-height:1.5}
.check-state-feedback{flex-basis:100%;font-size:12px;overflow-wrap:anywhere}
.check-state-feedback.error{color:light-dark(#a30000,#ff9999)}
</style></head><body data-report-user="''' + escape(username, quote=True) + '''">
<h1>WTD 归档诊断 · @''' + escape(username) + '''</h1>
<div class="check-tools" aria-label="勾选状态导入导出">
<button type="button" id="export-check-state">导出勾选状态</button>
<button type="button" id="import-check-state">导入勾选状态</button>
<label class="auto-check-label" title="开启后点击本报告中的 X 原始推文链接，会同步勾选对应诊断行；不会自动勾选 Wayback 或媒体链接"><input type="checkbox" id="auto-check-x-links" autocomplete="off">点开 X 原始链接自动勾选</label>
<input type="file" id="check-state-file" accept=".json,application/json" hidden>
<span class="check-state-hint" id="check-state-count">当前报告已勾选 0 项</span>
<span class="check-state-feedback" id="check-state-feedback" role="status" aria-live="polite">只保存勾选状态，不修改归档。刷新或关闭前请导出 JSON；新报告再导入。</span>
</div>
<nav role="tablist" aria-label="诊断类型">
<button role="tab" type="button" aria-selected="true" aria-controls="p1" id="t1">① 快照未归档（''' + str(len(pending_groups)) + ''' 条待补 / ''' + str(len(archived_groups)) + ''' 条已归档折叠）</button>
<button role="tab" type="button" aria-selected="false" aria-controls="p2" id="t2">② 本地根推文内容无效（''' + str(len(invalid)) + '''）</button>
<button role="tab" type="button" aria-selected="false" aria-controls="p3" id="t3">③ 上级回复链缺失（''' + str(len(parents)) + '''）</button>
<button role="tab" type="button" aria-selected="false" aria-controls="p4" id="t4">④ 引用推文缺失（''' + str(len(quotes)) + '''）</button>
<button role="tab" type="button" aria-selected="false" aria-controls="p5" id="t5">⑤ 缺失媒体（''' + str(len(missing_media)) + '''）</button>
</nav>
<section role="tabpanel" id="p1" aria-labelledby="t1"><div class="table-wrap">''' + panel1 + '''</div>''' + panel1_archived + '''</section>
<section role="tabpanel" id="p2" aria-labelledby="t2" hidden><div class="table-wrap">''' + panel2 + '''</div></section>
<section role="tabpanel" id="p3" aria-labelledby="t3" hidden><div class="table-wrap">''' + panel3 + '''</div></section>
<section role="tabpanel" id="p4" aria-labelledby="t4" hidden><div class="table-wrap">''' + panel4 + '''</div></section>
<section role="tabpanel" id="p5" aria-labelledby="t5" hidden>''' + panel5_hint + '''<div class="table-wrap">''' + panel5 + '''</div>''' + media_warning + '''</section>
<script>
const tabs=[...document.querySelectorAll('[role="tab"]')];
for(const tab of tabs)tab.addEventListener('click',()=>{for(const other of tabs){const active=other===tab;other.setAttribute('aria-selected',String(active));document.getElementById(other.getAttribute('aria-controls')).hidden=!active;}});
// 离线报告仅复制文本，不接触索引或媒体文件。
async function copyMediaImport(button){
  const text='media='+button.dataset.media+'\\nurl='+button.dataset.url+'\\n\\n';
  let copied=false;
  if(navigator.clipboard && navigator.clipboard.writeText){
    try{await navigator.clipboard.writeText(text);copied=true;}catch(_error){}
  }
  if(!copied){
    const field=document.createElement('textarea');
    field.value=text;field.setAttribute('readonly','');
    field.style.position='fixed';field.style.left='-9999px';
    document.body.appendChild(field);field.select();
    try{copied=document.execCommand('copy');}catch(_error){}
    field.remove();
  }
  if(copied){
    const old=button.textContent;button.textContent='已复制';
    setTimeout(()=>{button.textContent=old;},1600);
  }else{
    alert('浏览器未允许自动复制，请检查浏览器剪贴板权限。');
  }
}
for(const button of document.querySelectorAll('.media-copy')){
  button.addEventListener('click',()=>copyMediaImport(button));
}
// 可携带勾选状态 v1：完全离线，按诊断类型+推文 ID 匹配，独立于报告版本和顺序。
// 不使用 localStorage、cookie 或网络；只通过用户点击下载/选取 JSON 文件传递。
const checkboxes=[...document.querySelectorAll('.row-check[data-check-category][data-check-tid]')];
const reportUser=document.body.dataset.reportUser;
const checkCount=document.getElementById('check-state-count');
const checkFeedback=document.getElementById('check-state-feedback');
const stateInput=document.getElementById('check-state-file');
const statusFormat='wtd-archive-diagnose-checkboxes';
const statusVersion=1;
let checkedKeys=new Set();
const rowKey=(checkbox)=>checkbox.dataset.checkCategory+':'+checkbox.dataset.checkTid;
function syncCheckboxes(){
  for(const box of checkboxes){
    box.checked=checkedKeys.has(rowKey(box));
    box.closest('tr').classList.toggle('is-checked',box.checked);
  }
  updateCheckCount();
}
function updateCheckCount(){
  const visibleKeys=new Set(checkboxes.map(rowKey));
  let shown=0;
  for(const key of visibleKeys)if(checkedKeys.has(key))shown++;
  const retained=checkedKeys.size-shown;
  checkCount.textContent='当前报告已勾选 '+shown+' 项'+(retained>0?'；另保留其他报告的 '+retained+' 项':'');
}
function feedback(message,isError=false){
  checkFeedback.textContent=message;
  checkFeedback.classList.toggle('error',isError);
}
for(const box of checkboxes){
  box.addEventListener('change',()=>{
    const key=rowKey(box);
    if(box.checked)checkedKeys.add(key);else checkedKeys.delete(key);
    syncCheckboxes();
  });
}
// 可选便捷模式：打开 X 原始推文时自动把该诊断行标记为已处理。
// 只匹配报告生成的 https://x.com/i/status/ID 原始链接，不影响 Wayback、媒体 URL、复制按钮。
// 兼容左键/Ctrl+单击/中键打开标签页；当前开关默认关闭、不写入状态导出文件。
const autoCheckX=document.getElementById('auto-check-x-links');
function markOpenedOriginalLink(event){
  if (!autoCheckX.checked) return;
  if (event.type==='auxclick' && event.button!==1) return;
  const anchor=event.target.closest?.('a[href]');
  if (!anchor) return;
  let match;
  try {
    const url=new URL(anchor.href,document.baseURI);
    if (url.protocol!=='https:' || url.hostname!=='x.com') return;
    match=url.pathname.match(new RegExp('^/i/status/([0-9]{5,25})/?$'));
  }catch(_error){return;}
  if (!match) return;
  const row=anchor.closest('tr');
  const box=row?.querySelector('.row-check[data-check-category][data-check-tid]');
  if (!box || box.dataset.checkTid!==match[1]) return;
  checkedKeys.add(rowKey(box));
  syncCheckboxes();
}
document.addEventListener('click',markOpenedOriginalLink,true);
document.addEventListener('auxclick',markOpenedOriginalLink,true);
// 每次打开新报告均以空状态开始，避免浏览器自动恢复勾选而与导出内容不一致。
// 自动勾选开关是本次报告的临时操作偏好，重新打开时默认关闭。
autoCheckX.checked=false;
syncCheckboxes();
document.getElementById('export-check-state').addEventListener('click',()=>{
  const entries=[...checkedKeys].sort().map(key=>{
    const pos=key.lastIndexOf(':');
    return {category:key.slice(0,pos),tweet_id:key.slice(pos+1)};
  });
  const data={format:statusFormat,version:statusVersion,username:reportUser,
    exported_at:new Date().toISOString(),checked:entries};
  const blob=new Blob([JSON.stringify(data,null,2)+'\\n'],{type:'application/json;charset=utf-8'});
  const url=URL.createObjectURL(blob);
  const link=document.createElement('a');
  link.href=url;
  link.download='WTD诊断勾选_'+reportUser+'_'+new Date().toISOString().slice(0,10)+'.json';
  document.body.appendChild(link);
  link.click();
  link.remove();
  setTimeout(()=>URL.revokeObjectURL(url),1500);
  feedback('已导出 '+entries.length+' 项勾选状态（包括当前报告暂未出现的记录）。');
});
document.getElementById('import-check-state').addEventListener('click',()=>{
  stateInput.value='';
  stateInput.click();
});
stateInput.addEventListener('change',async()=>{
  const file=stateInput.files&&stateInput.files[0];
  if(!file)return;
  try{
    if(file.size>10*1024*1024)throw new Error('文件超过 10MB，拒绝导入');
    const payload=JSON.parse(await file.text());
    if(!payload||payload.format!==statusFormat||payload.version!==statusVersion||!Array.isArray(payload.checked)){
      throw new Error('不是受支持的 WTD 勾选状态 JSON（格式版本应为 1）');
    }
    if(typeof payload.username!=='string'||payload.username.toLowerCase()!==reportUser.toLowerCase()){
      throw new Error('目标账号不一致：文件属于 @'+String(payload.username||'未知')+'，当前报告属于 @'+reportUser);
    }
    if(payload.checked.length>100000)throw new Error('勾选状态条目数量超出限制');
    const next=new Set();
    for(const item of payload.checked){
      if(!item||typeof item.category!=='string'||typeof item.tweet_id!=='string'||
         !/^[a-z][a-z0-9-]{0,63}$/.test(item.category)||!/^[0-9]{5,25}$/.test(item.tweet_id)){
        throw new Error('文件包含无效的诊断类型或推文 ID，已拒绝导入');
      }
      next.add(item.category+':'+item.tweet_id);
    }
    // 仅全部校验通过后替换，失败时现有勾选完全不变。
    checkedKeys=next;
    syncCheckboxes();
    const visibleKeys=new Set(checkboxes.map(rowKey));
    let matched=0;
    for(const key of checkedKeys)if(visibleKeys.has(key))matched++;
    feedback('导入成功：共 '+checkedKeys.size+' 项，当前报告匹配 '+matched+' 项；其余 '+
      (checkedKeys.size-matched)+' 项保留供其他版本报告使用。已用导入文件的状态覆盖当前勾选。');
  }catch(error){
    feedback('导入失败：'+(error&&error.message?error.message:String(error))+'；原有勾选未改变。',true);
  }
});
</script></body></html>'''

def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description='只读扫描 WTD 归档，输出五个分页的 HTML 缺失清单')
    parser.add_argument('username', help='WTD 账号用户名（不带 @ 亦可）')
    parser.add_argument('--output', type=Path, help='自定义诊断 HTML 输出路径（默认用户归档目录）')
    args = parser.parse_args(argv)
    name = args.username.lstrip('@')
    if not USER.fullmatch(name):
        parser.error('账号用户名格式无效')
    try:
        import download_archive as core
    except Exception as exc:
        print(f'错误：无法导入同目录的 download_archive.py：{exc}', file=sys.stderr)
        return 1
    try:
        result = diagnose(core, name)
        now = datetime.now().strftime('%Y%m%d_%H%M%S')
        # 报告默认放在该账号的 WTD 归档根目录，与主 HTML 同级。
        # 保留资源文件夹（JSON、媒体及缓存所在位置）不受报告输出影响。
        archive_dir = core.build_output_paths(name)[0].parent.resolve()
        default = archive_dir / f'WTD归档诊断_{name}_{now}.html'
        out = args.output.expanduser().resolve() if args.output else default
        asset_dir, json_dir, _ = resolve_paths(core, name)
        asset_dir, json_dir = asset_dir.resolve(), json_dir.resolve()
        if out == asset_dir or asset_dir in out.parents or out == json_dir or json_dir in out.parents:
            raise DiagnoseError('报告不能保存在 JSON、媒体或缓存资源目录内，请保存到账号归档根目录')
        if out.exists():
            raise DiagnoseError(f'报告文件已存在，拒绝覆盖：{out}')
        if not out.parent.is_dir():
            raise DiagnoseError(f'报告目标目录不存在：{out.parent}')
        out.write_text(generate_html(name, result), encoding='utf-8')
        missing, invalid, parents, quotes, _, unknown, nfiles, nsnaps, archived_ids, media, media_errors = result
        print(f'检查完成：{nsnaps} 条快照清单记录、{nfiles} 份本地 JSON。')
        grouped_missing = group_missing_snapshots(missing)
        archived_count = sum(tid in archived_ids for tid in grouped_missing)
        print(f'① 快照未归档 {len(grouped_missing)} 条推文、{len(missing)} 份快照'
              f'（其中 {archived_count} 条 ID 已有有效本地 JSON，已在 HTML 底部折叠）；'
              f'② 根推文内容无效 {len(invalid)}；③ 缺失上级 {len(parents)}；'
              f'④ 缺失引用 {len(quotes)}；⑤ 媒体异常推文 {len(media)}。')
        if media_errors:
            print(f'注意：媒体扫描有 {len(media_errors)} 项未完成或需要注意，详见 HTML 第⑤页。')
        if unknown:
            print(f'注意：{len(unknown)} 份无效 JSON 不能可靠判定是否为根推文，'
                  '为避免混入②或③，未强行分类。')
            for p in unknown[:8]:
                print('  未分类：' + p.name)
            if len(unknown) > 8:
                print(f'  其余 {len(unknown)-8} 份未分类文件未在终端展开')
        print(f'HTML：{out}')
        return 0
    except (OSError, DiagnoseError) as exc:
        print('错误：' + str(exc), file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())