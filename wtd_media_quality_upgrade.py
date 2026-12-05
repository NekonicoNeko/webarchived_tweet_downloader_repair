#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""WTD 已归档图片画质升级工具（第2版，新增旧高清地址失效报告）。

用法（放在 download_archive.py 同目录，并从此目录运行）：
    python "wtd_media_quality_upgrade.py" 用户名

只检查 media_index.json 已有、确实指向本地图片的 pbs.twimg.com/media/ URL。
对每组共用本地图片的 URL 尝试图片 orig（失败则 large），按像素总数、
像素相等时文件字节数选出较优图片。更优时用文件内容 SHA-256 重新命名，
将全部指向旧文件的 URL 一起改为新文件；不修改归档原始 JSON。

更新过程中以原子方式写入索引；扫描结束自动运行 WTD 本地 HTML 重建。
只有 HTML 重建成功、索引和 HTML 都不再引用旧文件时才删除本轮替换的旧文件。
程序异常中断时已经写入的索引仍指向存在的文件，旧文件保留。

依赖：pip install requests pillow
注意：不要与 WTD 的抓取、媒体修复或导入器同时操作同一份归档。
"""
from __future__ import annotations

import argparse
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from html import escape
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

try:
    import requests
    from PIL import Image, UnidentifiedImageError
except ImportError:
    print('缺少依赖；请先运行：python -m pip install requests pillow', file=sys.stderr)
    raise SystemExit(1)

USER_RE = re.compile(r'^[A-Za-z0-9_]{1,15}$')
FORMATS = {'jpg', 'jpeg', 'png', 'webp', 'gif'}
EXTENSIONS = {
    'JPEG': '.jpg', 'PNG': '.png', 'WEBP': '.webp', 'GIF': '.gif',
    'BMP': '.bmp', 'TIFF': '.tif', 'AVIF': '.avif',
}
LOCAL_SUFFIXES = {'.jpg', '.jpeg', '.png', '.webp', '.gif', '.bmp', '.tif', '.tiff', '.avif', '.jfif'}
MAX_DOWNLOAD_BYTES = 160 * 1024 * 1024
CONNECT_TIMEOUT = 12
READ_TIMEOUT = 35
USER_AGENT = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0 Safari/537.36'


@dataclass(frozen=True)
class Picture:
    width: int
    height: int
    bytes: int
    format: str

    @property
    def pixels(self) -> int:
        return self.width * self.height

    @property
    def score(self) -> tuple[int, int]:
        return self.pixels, self.bytes

    def brief(self) -> str:
        return f'{self.width}x{self.height} / {self.bytes:,} bytes'


@dataclass
class Download:
    path: Path
    info: Picture
    digest: str
    url: str


def picture_info(path: Path) -> Picture | None:
    try:
        size = path.stat().st_size
        if size <= 0:
            return None
        with Image.open(path) as im:
            width, height = im.size
            image_format = str(im.format or '').upper()
            if width <= 0 or height <= 0 or image_format not in EXTENSIONS:
                return None
            im.verify()
        return Picture(width, height, size, image_format)
    except (OSError, ValueError, SyntaxError, UnidentifiedImageError, Image.DecompressionBombError):
        return None


def media_orig_urls(original: str) -> list[str]:
    """返回可测试的 [orig, large] 两种变体，只处理 X 静态推文图片。"""
    try:
        u = urlsplit(original)
        if (u.hostname or '').lower() != 'pbs.twimg.com' or not u.path.startswith('/media/'):
            return []
        q = parse_qs(u.query, keep_blank_values=True)
        suffix = Path(u.path).suffix.lower()
        fmt = str(q.get('format', [''])[0]).lower().strip() or suffix.lstrip('.')
        if fmt not in FORMATS:
            return []
        if fmt == 'jpeg':
            fmt = 'jpg'
        path = u.path[:-len(suffix)] if suffix in {'.jpg', '.jpeg', '.png', '.webp', '.gif'} else u.path
        # 故意不保留可能阻碍原图访问的旧 name/其他查询参数。
        base = urlunsplit(('https', 'pbs.twimg.com', path, '', ''))
        return [base + '?' + urlencode({'format': fmt, 'name': size}) for size in ('orig', 'large')]
    except (ValueError, TypeError):
        return []


def parse_index(raw: object, prefix: str, media_dir: Path) -> dict[str, list[str]]:
    grouped: dict[str, list[str]] = defaultdict(list)
    if not isinstance(raw, dict):
        raise ValueError('media_index.json 不是 WTD 使用的 URL → 文件路径字典')
    for url, rel in raw.items():
        if not isinstance(url, str) or not isinstance(rel, str):
            continue
        if not rel.startswith(prefix) or '\\' in rel:
            continue
        filename = rel[len(prefix):]
        if not filename or filename in {'.', '..'} or Path(filename).name != filename:
            continue
        if Path(filename).suffix.lower() not in LOCAL_SUFFIXES:
            continue
        if not media_orig_urls(url):
            continue
        if (media_dir / filename).is_file():
            grouped[filename].append(url)
    return dict(sorted(grouped.items()))


def read_full_index(index_path: Path) -> dict[str, str]:
    with index_path.open('r', encoding='utf-8-sig') as f:
        raw = json.load(f)
    if not isinstance(raw, dict) or any(not isinstance(k, str) or not isinstance(v, str) for k, v in raw.items()):
        raise ValueError('media_index.json 结构异常，拒绝修改')
    return raw


def write_index_atomic(index_path: Path, payload: dict[str, str]) -> None:
    fd, tmp = tempfile.mkstemp(prefix='.wtd_quality_index_', suffix='.tmp', dir=index_path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8', newline='\n') as f:
            json.dump(dict(sorted(payload.items())), f, ensure_ascii=False, indent=2)
            f.write('\n')
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, index_path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def hash_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open('rb') as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


def download_candidate(session: requests.Session, url: str, media_dir: Path) -> Download | None:
    """边下载边写入临时文件；无论网络失败或图像无效都清理。"""
    fd, temp_name = tempfile.mkstemp(prefix='.wtd_quality_image_', suffix='.tmp', dir=media_dir)
    path = Path(temp_name)
    h = hashlib.sha256()
    try:
        with os.fdopen(fd, 'wb') as f:
            with session.get(url, stream=True, timeout=(CONNECT_TIMEOUT, READ_TIMEOUT),
                             allow_redirects=True) as response:
                response.raise_for_status()
                final = urlsplit(response.url)
                if (final.hostname or '').lower() not in {'pbs.twimg.com', 'ton.twimg.com'}:
                    return None
                content_length = response.headers.get('Content-Length')
                if content_length and content_length.isdigit() and int(content_length) > MAX_DOWNLOAD_BYTES:
                    return None
                total = 0
                for chunk in response.iter_content(chunk_size=1024 * 256):
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > MAX_DOWNLOAD_BYTES:
                        return None
                    f.write(chunk)
                    h.update(chunk)
        info = picture_info(path)
        if info is None:
            return None
        result = Download(path, info, h.hexdigest(), url)
        path = None  # 文件归调用方负责，避免 finally 删除成功候选。
        return result
    except (requests.RequestException, OSError, ValueError):
        return None
    finally:
        if path is not None:
            path.unlink(missing_ok=True)


def choose_target(media_dir: Path, downloaded: Download) -> tuple[Path, bool]:
    """优先按 WTD 的24位哈希命名；已有不同内容时延长哈希避免覆盖。"""
    ext = EXTENSIONS[downloaded.info.format]
    for n in (24, 32, 48, 64):
        dest = media_dir / (downloaded.digest[:n] + ext)
        if not dest.exists():
            return dest, True
        if dest.is_file() and hash_file(dest) == downloaded.digest:
            return dest, False
    raise RuntimeError('所有候选哈希文件名均被不同内容占用，拒绝覆盖')


def html_still_references(archive_root: Path, filenames: set[str]) -> set[str]:
    """浏览 WTD 生成的 HTML，防止删除仍被页面直接引用的旧文件。"""
    if not filenames:
        return set()
    found: set[str] = set()
    for html in archive_root.glob('*.html'):
        try:
            text = html.read_text(encoding='utf-8')
        except (OSError, UnicodeError):
            return filenames
        # 搜索实际的媒体相对路径，不以一个文件名的偶然文本命中作为引用。
        for filename in filenames - found:
            if '/media/' + filename in text:
                found.add(filename)
    return found


def rebuild_local_html(script_path: Path, username: str) -> bool:
    if not script_path.is_file():
        print('没有找到 download_archive.py，已更新媒体索引，但无法自动重建 HTML。')
        return False
    cmd = [sys.executable, str(script_path), username, '--html-from-json', '--no-any-repair']
    print('\n重新生成 WTD HTML（仅使用本地 JSON 和媒体，不联网修复）...', flush=True)
    try:
        cp = subprocess.run(cmd, cwd=script_path.parent, check=False)
        if cp.returncode == 0:
            print('HTML 重建完成。', flush=True)
            return True
        print(f'HTML 重建失败（退出码 {cp.returncode}），保留旧媒体文件以避免断链。')
    except (OSError, KeyboardInterrupt) as e:
        print(f'HTML 重建未完成：{e}。旧媒体文件保留。')
    return False



def build_quality_failure_report(username: str, archive_root: Path, asset_dir: Path,
                                 json_dir: Path, media_index: dict[str, str],
                                 failed_groups: dict[str, dict], stamp: str) -> Path:
    """生成和 diagnose 相似的只读 HTML；所有媒体均有旧 URL 和本地文件名。"""
    from collections import defaultdict as _defaultdict
    urls_needed = {u for entry in failed_groups.values() for u in entry['urls']}
    url_to_tweets: dict[str, set[str]] = _defaultdict(set)
    try:
        import download_archive as core
        records = core.load_snapshot_records(asset_dir, json_dir, username)
        context = core.ReplyChainLookupContext(
            use_local_json=False, use_wayback=False, allow_conversation_wayback=False)
        for rec in records:
            if not rec.json_path.is_file():
                continue
            tid = str(core.snapshot_record_tweet_id(rec))
            if not re.fullmatch(r'\d{5,25}', tid):
                continue
            try:
                payload = core.load_snapshot_json(rec.json_path)
            except (OSError, ValueError, UnicodeError, RecursionError):
                continue
            if not isinstance(payload, dict):
                continue
            try:
                _, items, _, references = core.extract_tweet_content(
                    payload, rec.original_url, x_bearer_token='',
                    x_api_reply_chain_depth=0, reply_chain_lookup_context=context,
                    allow_reply_chain_media_lookup=False)
                all_items = list(items)
                for ref in references:
                    all_items.extend(getattr(ref, 'media', []))
                for item in all_items:
                    for url in (getattr(item, 'url', ''), getattr(item, 'poster_url', '')):
                        if url in urls_needed:
                            url_to_tweets[url].add(tid)
            except Exception:
                pass
            # 某些旧版 JSON 的图片地址未被 WTD 提取器返回，使用精确原文后备定位。
            try:
                raw_text = rec.json_path.read_text(encoding='utf-8-sig')
                for url in urls_needed:
                    if url in raw_text:
                        url_to_tweets[url].add(tid)
            except (OSError, UnicodeError):
                pass
    except (ImportError, OSError, ValueError, AttributeError) as exc:
        print(f'提示：无法完整关联推文 ID（{exc}），仍会输出完整媒体 URL。')

    by_tweet: dict[str, list[tuple[str, str, str, str]]] = _defaultdict(list)
    for old_filename, info in failed_groups.items():
        for url in info['urls']:
            rel = media_index.get(url, '')
            local_name = Path(rel).name if rel else old_filename
            for tid in (url_to_tweets.get(url) or {''}):
                by_tweet[tid].append((url, local_name, info['status'], info['local_score']))

    def href(url: str) -> str:
        return (f'<a href="{escape(url, quote=True)}" target="_blank" '
                f'rel="noopener noreferrer">{escape(url)}</a>')

    rows = []
    for tid in sorted(by_tweet, key=lambda v: (not bool(v), int(v) if v else 0)):
        items = []
        seen = set()
        for url, local_name, status, score in by_tweet[tid]:
            if url in seen:
                continue
            seen.add(url)
            items.append(
                '<div class="media-entry">'
                f'<strong>图片</strong> · {escape(status)} · 本地：{escape(local_name)} · {escape(score)}'
                + href(url)
                + f'<button class="media-copy" type="button" '
                  f'data-url="{escape(url, quote=True)}" '
                  f'data-media="{escape(local_name, quote=True)}">复制媒体 URL</button>'
                + '</div>')
        if not items:
            continue
        tweet_urls = ((href(f'https://x.com/i/status/{tid}') +
                       href(f'https://web.archive.org/web/*/https://twitter.com/i/status/{tid}'))
                      if tid else '尚未定位到对应推文')
        rows.append(
            f'<tr data-tweet-id="{escape(tid, quote=True)}"><td class="check">'
            f'<input type="checkbox" class="row-check"></td><td class="id">'
            f'{escape(tid) if tid else "未定位"}</td><td class="urls">{tweet_urls}</td>'
            f'<td>{"".join(items)}</td></tr>')

    header = '''<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>WTD 旧图床高清地址失效诊断</title>
<style>
:root{color-scheme:light dark;font:13px Arial,"Microsoft YaHei",sans-serif}
body{margin:15px auto;max-width:1550px;padding:0 12px;background:light-dark(#fff,#171717);color:light-dark(#222,#ddd)}
h1{font-size:17px}p{line-height:1.5}table{width:100%;border-collapse:collapse;font-size:12px}
th,td{border:1px solid light-dark(#ddd,#505050);padding:6px 9px;vertical-align:top;text-align:left}
th{background:light-dark(#f0f0f0,#303030)}tbody tr:nth-child(even){background:light-dark(#fafafa,#1f1f1f)}
tbody tr.is-checked{background:light-dark(#dff4e6,#254734)}td.check{width:54px;text-align:center}
td.id{font-family:Consolas,monospace;white-space:nowrap}td.urls{min-width:300px}
td.urls a,.media-entry a{display:block;color:light-dark(#0755a5,#88bbff);overflow-wrap:anywhere;text-decoration:none}
.media-entry{border-bottom:1px dashed light-dark(#ddd,#555);padding:6px 0}
.media-entry:last-child{border-bottom:0}.media-entry a{margin:3px 0}button{font:inherit;cursor:pointer}
</style></head><body><h1>WTD 旧图床高清地址失效诊断 · @'''
    intro = '''</h1><p>仅收录本次质量扫描中无法通过旧 URL 获取 orig 原图的已归档图片。
large 可用仍会列出，网络临时错误也可能出现在这里。并不表示本地图片一定是低清。
此报告适用于半自动恢复扩展读取，不会修改原始归档。</p>
<section id="quality-media"><table><thead><tr><th>已处理</th><th>推文 ID</th>
<th>推文链接</th><th>旧媒体 URL / 本地文件</th></tr></thead><tbody>'''
    footer = '''</tbody></table></section><script>
document.querySelectorAll('.row-check').forEach(c=>c.addEventListener('change',()=>c.closest('tr').classList.toggle('is-checked',c.checked)));
document.querySelectorAll('.media-copy').forEach(b=>b.addEventListener('click',async()=>{try{await navigator.clipboard.writeText(b.dataset.url);b.textContent='已复制';}catch(e){b.textContent='复制失败';}}));
</script></body></html>'''
    out = archive_root / f'WTD旧图床高清地址失效诊断_{username}_{stamp}.html'
    with out.open('x', encoding='utf-8') as f:
        f.write(header + escape(username) + intro + (''.join(rows) or '<tr><td colspan="4">无记录</td></tr>') + footer)
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='WTD 已归档图片自动升级：像素优先，同像素比较体积。')
    parser.add_argument('username', help='WTD 账号用户名，例如 NyraanPawpaw')
    args = parser.parse_args(argv)
    username = args.username.lstrip('@')
    if not USER_RE.fullmatch(username):
        parser.error('无效账号用户名')

    working = Path.cwd()
    archive_root = working / f'{username}_archive'
    asset_dir = archive_root / f'{username}_archive_assets'
    media_dir = asset_dir / 'media'
    index_path = asset_dir / 'media_index.json'
    if not index_path.is_file() or not media_dir.is_dir():
        print(f'错误：未找到账号 @{username} 的媒体目录或 media_index.json。', file=sys.stderr)
        return 1

    try:
        index = read_full_index(index_path)
        groups = parse_index(index, f'{asset_dir.name}/media/', media_dir)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f'错误：{exc}', file=sys.stderr)
        return 1
    print(f'账号 @{username}：索引 {len(index)} 条媒体 URL；待检查图片 {len(groups)} 组。', flush=True)
    if not groups:
        print('没有可检查的已归档推文图片；未修改任何文件。')
        return 0

    session = requests.Session()
    session.headers.update({'User-Agent': USER_AGENT, 'Accept': 'image/avif,image/webp,image/apng,image/*,*/*;q=0.8'})
    stale_old_files: set[str] = set()
    counters = defaultdict(int)
    changed = False
    interrupted = False
    log: list[str] = []
    failed_orig_groups: dict[str, dict] = {}
    original_index_signature = hash_file(index_path)
    try:
        for i, (filename, urls) in enumerate(groups.items(), 1):
            old_path = media_dir / filename
            info = picture_info(old_path)
            current_score = info.score if info else (0, 0)
            best: Download | None = None
            tried: set[str] = set()
            successful_sources = 0
            orig_success = False
            try:
                for source_url in urls:
                    variant_urls = media_orig_urls(source_url)
                    if not variant_urls:
                        continue
                    for candidate_url in variant_urls:
                        if candidate_url in tried:
                            continue
                        tried.add(candidate_url)
                        d = download_candidate(session, candidate_url, media_dir)
                        if d is None:
                            continue
                        successful_sources += 1
                        if 'name=orig' in candidate_url:
                            orig_success = True
                        if d.info.score > current_score and (best is None or d.info.score > best.info.score):
                            if best is not None:
                                best.path.unlink(missing_ok=True)
                            best = d
                        else:
                            d.path.unlink(missing_ok=True)
                        # 原图请求有效时，不再尝试同一 URL 的 large。
                        break

                if not orig_success:
                    failed_orig_groups[filename] = {
                        'urls': list(urls),
                        'status': 'orig 不可用，large 可用' if successful_sources else 'orig / large 均不可用',
                        'local_score': info.brief() if info else '本地图片无法解码',
                    }
                if best is None:
                    counters['unchanged'] += 1
                    status = ('保持原图' if successful_sources else '来源不可用')
                    log.append(f'[{i}/{len(groups)}] {filename}：{status}')
                    print(log[-1], flush=True)
                    continue

                # 以当前磁盘索引为准，防止其他程序改动后被本工具覆盖。
                disk_signature = hash_file(index_path)
                if disk_signature != original_index_signature:
                    raise RuntimeError('媒体索引被其他程序改动，停止以避免覆盖新索引')
                current_index = read_full_index(index_path)
                old_rel = f'{asset_dir.name}/media/{filename}'
                update_keys = [url for url, rel in current_index.items() if rel == old_rel]
                if not update_keys:
                    raise RuntimeError(f'{filename} 的索引映射已消失，停止')
                new_path, need_save = choose_target(media_dir, best)
                if need_save:
                    os.replace(best.path, new_path)
                new_rel = f'{asset_dir.name}/media/{new_path.name}'
                for url in update_keys:
                    current_index[url] = new_rel
                write_index_atomic(index_path, current_index)
                original_index_signature = hash_file(index_path)
                index = current_index
                changed = True
                if new_path.name != filename:
                    stale_old_files.add(filename)
                counters['upgraded'] += 1
                counters['urls_updated'] += len(update_keys)
                before = info.brief() if info else '旧文件无法读取'
                msg = (f'[{i}/{len(groups)}] 升级 {filename}：{before} → '
                       f'{best.info.brief()}；更新 {len(update_keys)} 个 URL')
                print(msg, flush=True)
                log.append(msg)
            except (OSError, ValueError, RuntimeError) as exc:
                counters['errors'] += 1
                msg = f'[{i}/{len(groups)}] 错误 {filename}：{exc}'
                print(msg, flush=True)
                log.append(msg)
                # 索引不一致等安全问题应停止后续操作。
                if '媒体索引被其他程序改动' in str(exc) or '索引映射已消失' in str(exc):
                    break
            finally:
                if best is not None:
                    best.path.unlink(missing_ok=True)
    except KeyboardInterrupt:
        interrupted = True
        print('\n检测到 Ctrl+C；已完成的升级不会回滚。', flush=True)
    finally:
        session.close()

    html_ok = False
    if changed:
        html_ok = rebuild_local_html(working / 'download_archive.py', username)

    cleaned = 0
    if changed and html_ok and stale_old_files:
        try:
            latest = read_full_index(index_path)
            still_used = {Path(v).name for v in latest.values() if isinstance(v, str)}
            candidates = stale_old_files - still_used
            html_refs = html_still_references(archive_root, candidates)
            for filename in sorted(candidates - html_refs):
                path = media_dir / filename
                if path.is_file():
                    path.unlink()
                    cleaned += 1
        except (OSError, ValueError) as exc:
            print(f'旧文件清理跳过：{exc}')

    stamp = datetime.now().strftime('%Y%m%d_%H%M%S')
    try:
        failure_report = build_quality_failure_report(username, archive_root, asset_dir,
            asset_dir / 'json', index, failed_orig_groups, stamp)
        print(f'旧高清地址失效诊断：{failure_report}（{len(failed_orig_groups)} 组）')
    except (OSError, ValueError, RuntimeError) as exc:
        print(f'旧高清地址失效诊断生成失败：{exc}', file=sys.stderr)
    report = archive_root / f'WTD媒体质量升级_{username}_{stamp}.txt'
    try:
        with report.open('x', encoding='utf-8') as f:
            f.write(f'账号：@{username}\n检查组数：{len(groups)}\n升级：{counters["upgraded"]}\n'
                    f'更新 URL：{counters["urls_updated"]}\n无需升级/来源不可用：{counters["unchanged"]}\n'
                    f'错误：{counters["errors"]}\n清理旧文件：{cleaned}\n'
                    f'HTML 重建：{"成功" if html_ok else ("未执行" if not changed else "失败")}\n\n')
            f.write('\n'.join(log) + '\n')
        print(f'报告：{report}')
    except OSError as exc:
        print(f'报告保存失败：{exc}')
    print(f'完成：升级 {counters["upgraded"]} 组；更新媒体索引 {counters["urls_updated"]} 项；'
          f'未升级 {counters["unchanged"]} 组；异常 {counters["errors"]} 组；'
          f'清理旧文件 {cleaned} 个。', flush=True)
    if interrupted:
        return 130
    return 0 if counters['errors'] == 0 and (not changed or html_ok) else 2


if __name__ == '__main__':
    raise SystemExit(main())
