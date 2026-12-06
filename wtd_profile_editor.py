#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""WTD / IA / TweetDetail / Wayback 用户资料 TXT 编辑器（独立脚本）。

从单个 JSON 提取指定用户资料到 CMD（输出可直接复制为 TXT）：
  python wtd_profile_editor.py target 123456789 from "20240319191256_123.json"

从 TXT 向单个 JSON 或文件夹内的 JSON 写入指定用户资料：
  python wtd_profile_editor.py target 123456789 depend "profile.txt" edit "20240319191256_123.json"
  python wtd_profile_editor.py target 123456789 depend "profile.txt" edit "G:\\archive\\account_assets\\json"

TXT 示例（只写要修改的字段，未列出的字段保持不变）：
  username = "OldName"
  name = "历史昵称"
  profile_image_url = "https://example.com/avatar.jpg"
  description = "第一行\\n第二行"
  protected = false
  is_blue_verified = false
  public_metrics = {"followers_count": 123}

TXT 使用 UTF-8，支持 # 注释、JSON 字符串及简单不带引号的文字值。
支持 WTD includes.users / IA 旧版 API v1 / X GraphQL 及 Wayback HTML Capture 用户资料。
新版 X GraphQL 的头像、简介、位置、简介实体和蓝标认证按实际字段路径读写；
兼容新版顶层 is_blue_verified、core.created_at、website.url，兼容旧版 GraphQL。
verified 和 is_blue_verified 是不同字段，不能互相代替。
未在网页出现的资料不自动推断，修改只对明确写入 TXT 的字段生效。
编辑操作只对匹配的数字用户 ID 生效；不更改作者 ID、推文 ID、回复关系。
写入前集中确认（--yes 可跳过），不生成 .bak 等备份文件。
"""
from __future__ import annotations

import argparse
from copy import deepcopy
import json
import os
from pathlib import Path
import re
import sys
import tempfile

FIELDS = (
    'username', 'name', 'profile_image_url', 'description', 'location', 'url',
    'created_at', 'protected', 'verified', 'is_blue_verified', 'entities', 'public_metrics',
)
FIELD_SET = set(FIELDS)
LEGACY_KEYS = {
    'username': ('screen_name',),
    'name': ('name',),
    'profile_image_url': ('profile_image_url_https', 'profile_image_url'),
    'description': ('description',),
    'location': ('location',),
    'url': ('url',),
    'created_at': ('created_at',),
    'protected': ('protected',),
    'verified': ('verified',),
    'entities': ('entities',),
}
METRICS_TO_LEGACY = {
    'followers_count': 'followers_count',
    'following_count': 'friends_count',
    'tweet_count': 'statuses_count',
    'listed_count': 'listed_count',
}
LEGACY_METRICS = {v: k for k, v in METRICS_TO_LEGACY.items()}

# Recent X responses may have legacy={"notifications": false} rather than a
# historical user profile. Do not write unsupported profile fields into that
# unrelated legacy placeholder: the importer will not read them.
LEGACY_PROFILE_KEYS = set().union(*LEGACY_KEYS.values(), METRICS_TO_LEGACY.values())


def has_legacy_profile(user: object) -> bool:
    return isinstance(user, dict) and bool(LEGACY_PROFILE_KEYS.intersection(user))


class ProfileEditError(Exception):
    pass


def uid(value) -> str:
    value = str(value).strip() if value is not None else ''
    return value if value.isascii() and value.isdecimal() and int(value) > 0 else ''


def get_uid(obj: dict, *keys: str) -> str:
    for key in keys:
        if key in obj:
            val = uid(obj[key])
            if val:
                return val
    return ''


def read_json(path: Path) -> tuple[bytes, dict]:
    try:
        raw = path.read_bytes()
        data = json.loads(raw.decode('utf-8-sig'))
    except (OSError, UnicodeError, ValueError) as exc:
        raise ProfileEditError(f'{path} 不是可读取的 JSON：{exc}') from exc
    if not isinstance(data, dict):
        raise ProfileEditError(f'{path} 的 JSON 根节点不是对象')
    return raw, data


def source_profiles(root: dict, author_id: str):
    """只提取确实携带相同数字 ID 的用户资料；跳过辅助缓存。"""
    seen: set[int] = set()
    emitted: set[int] = set()

    def emit(kind: str, item: dict):
        if id(item) not in emitted:
            emitted.add(id(item))
            yield kind, item

    def visit(node):
        if isinstance(node, list):
            for value in node:
                yield from visit(value)
            return
        if not isinstance(node, dict) or id(node) in seen:
            return
        seen.add(id(node))

        inc = node.get('includes')
        if isinstance(inc, dict) and isinstance(inc.get('users'), list):
            for profile in inc['users']:
                if isinstance(profile, dict) and get_uid(profile, 'id', 'id_str') == author_id:
                    yield from emit('v2', profile)

        core = node.get('core')
        if isinstance(core, dict):
            users = core.get('user_results')
            result = users.get('result') if isinstance(users, dict) else None
            if isinstance(result, dict) and get_uid(result, 'rest_id', 'id_str') == author_id:
                yield from emit('graphql', result)

        flat = node.get('user')
        if isinstance(flat, dict) and get_uid(flat, 'id_str', 'rest_id', 'id') == author_id:
            yield from emit('legacy', flat)

        users = node.get('users')
        if isinstance(users, list):
            for profile in users:
                if (isinstance(profile, dict)
                        and get_uid(profile, 'id', 'id_str', 'rest_id') == author_id
                        and ('username' in profile or 'screen_name' in profile)):
                    yield from emit(('v2' if 'username' in profile else 'legacy'), profile)

        for key, value in node.items():
            if key != '_pale_fire' and isinstance(value, (dict, list)):
                yield from visit(value)

    yield from visit(root)


def legacy_to_fields(user: dict) -> dict:
    ret = {}
    for field, keys in LEGACY_KEYS.items():
        for key in keys:
            if key in user:
                ret[field] = deepcopy(user[key])
                break
    metrics = {new: deepcopy(user[old]) for old, new in LEGACY_METRICS.items() if old in user}
    if metrics:
        ret['public_metrics'] = metrics
    return ret


def to_fields(kind: str, profile: dict) -> dict:
    if kind == 'v2':
        return {key: deepcopy(profile[key]) for key in FIELDS if key in profile}
    if kind == 'legacy':
        return legacy_to_fields(profile)
    legacy = profile.get('legacy') if has_legacy_profile(profile.get('legacy')) else {}
    result = legacy_to_fields(legacy)
    core = profile.get('core') if isinstance(profile.get('core'), dict) else {}
    for field, key in (('username', 'screen_name'), ('name', 'name'),
                       ('created_at', 'created_at')):
        if key in core:
            result[field] = deepcopy(core[key])
    # Wayback HTML Capture and newer GraphQL user_result nodes do not require
    # a legacy user object. Read only fields that are actually present.
    nested = (
        ('profile_image_url', 'avatar', 'image_url'),
        ('description', 'profile_bio', 'description'),
        ('location', 'location', 'location'),
        ('protected', 'privacy', 'protected'),
        ('verified', 'verification', 'verified'),
    )
    for field, section, key in nested:
        container = profile.get(section)
        if isinstance(container, dict) and key in container:
            result[field] = deepcopy(container[key])
    # The latest TweetDetail puts blue verification at User.is_blue_verified,
    # while older GraphQL variants may place it under verification.
    if 'is_blue_verified' in profile:
        result['is_blue_verified'] = deepcopy(profile['is_blue_verified'])
    else:
        verification = profile.get('verification')
        if isinstance(verification, dict) and 'is_blue_verified' in verification:
            result['is_blue_verified'] = deepcopy(verification['is_blue_verified'])
    website = profile.get('website')
    if isinstance(website, dict) and 'url' in website:
        result['url'] = deepcopy(website['url'])
    bio = profile.get('profile_bio')
    if ('entities' not in result and isinstance(bio, dict)
            and 'entities' in bio):
        result['entities'] = deepcopy(bio['entities'])
    counts = profile.get('relationship_counts')
    tweets = profile.get('tweet_counts')
    modern_metrics = {}
    if isinstance(counts, dict):
        for src, dest in (('followers', 'followers_count'),
                          ('following', 'following_count'),
                          ('listed', 'listed_count')):
            if src in counts:
                modern_metrics[dest] = deepcopy(counts[src])
    if isinstance(tweets, dict) and 'tweets' in tweets:
        modern_metrics['tweet_count'] = deepcopy(tweets['tweets'])
    if modern_metrics:
        # Retain other legacy metrics when a newer structure holds only a subset.
        result['public_metrics'] = {**result.get('public_metrics', {}), **modern_metrics}
    return result


def current_fields(root: dict, author_id: str) -> tuple[dict, int]:
    """合并同一用户的字段；优先首个来源的已有值，不猜测缺失字段。"""
    result: dict = {}
    count = 0
    for kind, profile in source_profiles(root, author_id):
        count += 1
        for key, value in to_fields(kind, profile).items():
            if key not in result:
                result[key] = value
    return result, count


def print_profile(path: Path, author_id: str):
    _, payload = read_json(path)
    fields, count = current_fields(payload, author_id)
    if count == 0:
        raise ProfileEditError(f'{path} 没有找到用户 ID {author_id} 的资料对象')
    # 此输出可以直接复制到 TXT 用于 depend/edit；不打印妨碍复制的表格。
    print(f'# 来源：{path}')
    print(f'# 用户 ID：{author_id}；匹配到 {count} 个资料对象')
    print('# 仅保留需要修改的字段；删除整行表示不修改；可新增下方未显示的字段。')
    for field in FIELDS:
        if field in fields:
            print(f'{field} = {json.dumps(fields[field], ensure_ascii=False)}')
    missing = [field for field in FIELDS if field not in fields]
    if missing:
        print('# 尚无值的字段（需要填写时取消前面的 #）：')
        for field in missing:
            default = '{}' if field in ('entities', 'public_metrics') else ('false' if field in ('protected', 'verified', 'is_blue_verified') else '""')
            print(f'# {field} = {default}')


def parse_txt_value(field: str, raw: str, line: int):
    if raw == 'null':
        return None
    if field in ('entities', 'public_metrics'):
        try:
            value = json.loads(raw)
        except ValueError as exc:
            raise ProfileEditError(f'TXT 第 {line} 行：{field} 必须为单行合法 JSON 对象') from exc
        if not isinstance(value, dict):
            raise ProfileEditError(f'TXT 第 {line} 行：{field} 必须是 JSON 对象')
        return value
    if field in ('protected', 'verified', 'is_blue_verified'):
        low = raw.lower()
        if low in ('true', 'yes', '1'):
            return True
        if low in ('false', 'no', '0'):
            return False
        raise ProfileEditError(f'TXT 第 {line} 行：{field} 必须是 true 或 false')
    if raw.startswith('"'):
        try:
            val = json.loads(raw)
        except ValueError as exc:
            raise ProfileEditError(f'TXT 第 {line} 行：双引号字符串格式错误') from exc
        if not isinstance(val, str):
            raise ProfileEditError(f'TXT 第 {line} 行：{field} 必须是字符串')
        return val
    return raw


def read_fields(txt_path: Path) -> dict:
    try:
        lines = txt_path.read_text(encoding='utf-8-sig').splitlines()
    except (OSError, UnicodeError) as exc:
        raise ProfileEditError(f'无法读取 TXT：{exc}') from exc
    fields: dict = {}
    for line_number, line in enumerate(lines, 1):
        line = line.strip()
        if not line or line.startswith('#'):
            continue
        if '=' not in line:
            raise ProfileEditError(f'TXT 第 {line_number} 行必须采用 字段 = 值 格式')
        name, raw = line.split('=', 1)
        name, raw = name.strip(), raw.strip()
        if name not in FIELD_SET:
            raise ProfileEditError(f'TXT 第 {line_number} 行字段不支持：{name}')
        if name in fields:
            raise ProfileEditError(f'TXT 第 {line_number} 行重复定义：{name}')
        fields[name] = parse_txt_value(name, raw, line_number)
    if not fields:
        raise ProfileEditError('TXT 未包含任何有效字段')
    if 'username' in fields and (not isinstance(fields['username'], str)
                                 or not re.fullmatch(r'[A-Za-z0-9_]{1,15}', fields['username'])):
        raise ProfileEditError('username 必须是 1–15 位英文字母、数字或下划线，不能带 @ 或留空')
    return fields


def edit_legacy(user: dict, fields: dict) -> int:
    if 'is_blue_verified' in fields:
        raise ProfileEditError('旧版 API v1 用户资料没有 is_blue_verified 字段，不能将蓝标认证等同于 verified')
    changes = 0
    for key, value in fields.items():
        if key == 'public_metrics':
            if not isinstance(value, dict):
                continue  # legacy 扁平统计字段无法表示 null，保留原值
            for source, dest in METRICS_TO_LEGACY.items():
                if source in value and user.get(dest) != value[source]:
                    user[dest] = deepcopy(value[source])
                    changes += 1
        else:
            for dest in LEGACY_KEYS.get(key, ()):
                # 保留原工具对头像两种字段的兼容；缺少的非主字段不强制添加。
                if key == 'profile_image_url' and dest == 'profile_image_url' and dest not in user:
                    continue
                if user.get(dest) != value:
                    user[dest] = deepcopy(value)
                    changes += 1
    return changes


def edit_v2(user: dict, fields: dict) -> int:
    changed = 0
    for key, value in fields.items():
        if user.get(key) != value:
            user[key] = deepcopy(value)
            changed += 1
    return changed


def set_graphql_field(user: dict, section: str, key: str, value) -> int:
    """Update a GraphQL profile field without replacing unrelated siblings."""
    container = user.get(section)
    if container is None:
        container = {}
        user[section] = container
    elif not isinstance(container, dict):
        raise ProfileEditError(f'用户资料的 {section} 不是对象，已拒绝覆盖异常结构')
    if key in container and container[key] == value:
        return 0
    container[key] = deepcopy(value)
    return 1


def edit_graphql(user: dict, fields: dict) -> int:
    changes = 0
    legacy = user.get('legacy')
    genuine_legacy = has_legacy_profile(legacy)
    if genuine_legacy:
        # Retain previous legacy compatibility; when a modern nested field also
        # exists, update it too, to prevent diverging user data in one payload.
        # Blue verification is a separate modern field, never legacy. Leave
        # the actual legacy verified value unchanged unless explicitly edited.
        changes += edit_legacy(legacy, {k: v for k, v in fields.items()
                                        if k != 'is_blue_verified'})

    for field, key in (('username', 'screen_name'), ('name', 'name')):
        if field in fields:
            changes += set_graphql_field(user, 'core', key, fields[field])
    # New GraphQL stores registration time in core.created_at; old GraphQL
    # can still have only legacy.created_at. Do not invent a modern core node
    # for otherwise legacy-only objects.
    if 'created_at' in fields and (isinstance(user.get('core'), dict) or not genuine_legacy):
        changes += set_graphql_field(user, 'core', 'created_at', fields['created_at'])

    nested = (
        ('profile_image_url', 'avatar', 'image_url'),
        ('description', 'profile_bio', 'description'),
        ('location', 'location', 'location'),
        ('protected', 'privacy', 'protected'),
        ('verified', 'verification', 'verified'),
    )
    for field, section, key in nested:
        if field in fields:
            changes += set_graphql_field(user, section, key, fields[field])

    # The latest GraphQL uses website.url; keep legacy.url synchronized when
    # it exists, without creating a phantom website on legacy-only objects.
    if 'url' in fields and (isinstance(user.get('website'), dict) or not genuine_legacy):
        changes += set_graphql_field(user, 'website', 'url', fields['url'])

    # Blue verification is separate from verification.verified. Update the
    # actual top-level field in modern TweetDetail, and any existing old-style
    # verification.is_blue_verified without inventing the wrong location.
    if 'is_blue_verified' in fields:
        value = fields['is_blue_verified']
        old_verification = user.get('verification')
        has_old_blue = isinstance(old_verification, dict) and 'is_blue_verified' in old_verification
        if 'is_blue_verified' in user or not has_old_blue:
            if user.get('is_blue_verified') != value:
                user['is_blue_verified'] = deepcopy(value)
                changes += 1
        if has_old_blue:
            changes += set_graphql_field(user, 'verification', 'is_blue_verified', value)

    # Recent X GraphQL keeps bio entities under profile_bio, whereas older
    # GraphQL user results also carry legacy.entities. When both are present,
    # update each representation without modifying unrelated fields.
    if 'entities' in fields:
        changes += set_graphql_field(user, 'profile_bio', 'entities', fields['entities'])

    metrics = fields.get('public_metrics')
    if isinstance(metrics, dict):
        for field, dest in (('followers_count', 'followers'),
                            ('following_count', 'following'),
                            ('listed_count', 'listed')):
            if field in metrics:
                changes += set_graphql_field(user, 'relationship_counts', dest, metrics[field])
        if 'tweet_count' in metrics:
            changes += set_graphql_field(user, 'tweet_counts', 'tweets', metrics['tweet_count'])

    return changes


def apply_fields(root: dict, author_id: str, fields: dict) -> tuple[int, int]:
    matches = list(source_profiles(root, author_id))
    if not matches:
        return 0, 0
    changed = 0
    for kind, profile in matches:
        if kind == 'v2':
            changed += edit_v2(profile, fields)
        elif kind == 'legacy':
            changed += edit_legacy(profile, fields)
        else:
            changed += edit_graphql(profile, fields)
    return len(matches), changed


def atomic_save(path: Path, original: bytes, payload: dict) -> None:
    if path.read_bytes() != original:
        raise ProfileEditError(f'{path} 检查期间被其他程序修改，已取消写入')
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile('w', encoding='utf-8', newline='\n', dir=path.parent,
                                         prefix='.wtd-profile-', suffix='.tmp', delete=False) as fp:
            tmp_path = Path(fp.name)
            json.dump(payload, fp, ensure_ascii=False, indent=2)
            fp.write('\n')
            fp.flush()
            os.fsync(fp.fileno())
        if path.read_bytes() != original:
            raise ProfileEditError(f'{path} 在写入前发生变化，已取消覆盖')
        os.replace(tmp_path, path)
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


def edit_target(author_id: str, txt_path: Path, json_target: Path, dry_run: bool, yes: bool) -> int:
    if not txt_path.is_file():
        raise ProfileEditError(f'TXT 文件不存在：{txt_path}')
    fields = read_fields(txt_path)
    if json_target.is_file():
        if json_target.suffix.lower() != '.json':
            raise ProfileEditError(f'目标文件不是 .json：{json_target}')
        paths = [json_target]
        folder = False
    elif json_target.is_dir():
        # 支持传 WTD json 目录，也支持整个账号目录；仅扫描 .json，不碰备份及媒体。
        paths = sorted(p for p in json_target.rglob('*.json') if p.is_file())
        folder = True
    else:
        raise ProfileEditError(f'目标 JSON 文件或文件夹不存在：{json_target}')
    if not paths:
        raise ProfileEditError('目标目录没有 JSON 文件')

    selected = []
    ignored = []
    unchanged = 0
    matched_files = 0
    for path in paths:
        try:
            original, payload = read_json(path)
        except ProfileEditError as exc:
            if not folder:
                raise
            ignored.append(str(exc))
            continue
        matches, changes = apply_fields(payload, author_id, fields)
        if matches:
            matched_files += 1
            if changes:
                selected.append((path, original, payload, matches))
            else:
                unchanged += 1

    print(f'目标用户 ID：{author_id}')
    print(f'TXT：{txt_path}')
    print('修改字段：' + ', '.join(fields))
    print(f'扫描 JSON：{len(paths)} 份；包含目标用户：{matched_files} 份；需要修改：{len(selected)} 份；无需修改：{unchanged} 份')
    if ignored:
        print(f'无法读取的 JSON：{len(ignored)} 份（已跳过）：')
        for item in ignored[:10]:
            print('  ' + item)
        if len(ignored) > 10:
            print(f'  ……另外 {len(ignored)-10} 份')
    if selected:
        print('准备修改：')
        for path, _, _, matches in selected[:12]:
            print(f'  {path}（匹配资料对象 {matches} 个）')
        if len(selected) > 12:
            print(f'  ……另外 {len(selected)-12} 份')
    elif not matched_files:
        print('没有任何 JSON 含有这个用户 ID 的资料对象，不会创建用户资料。')
    else:
        print('没有字段发生变化，不写入文件。')

    if dry_run:
        print('预览完成：未修改任何文件。')
        return 0
    if not selected:
        return 0
    if not yes:
        response = input(f'确认修改以上 {len(selected)} 份 JSON？输入 YES：').strip()
        if response != 'YES':
            print('已取消，未修改文件。')
            return 0
    written = 0
    for path, original, payload, _ in selected:
        try:
            atomic_save(path, original, payload)
        except (ProfileEditError, OSError) as exc:
            print(f'错误：写入 {path} 失败：{exc}', file=sys.stderr)
            print(f'已成功修改 {written} 份；其他文件未继续处理。', file=sys.stderr)
            return 2
        written += 1
    print(f'完成：修改 {written} 份 JSON；未生成备份文件。')
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description='按 author_id 从 WTD JSON 提取用户资料，或依照 TXT 修改一个/一组 JSON。')
    parser.add_argument('target_word', help='固定写 target')
    parser.add_argument('author_id', help='目标用户的数字 ID')
    parser.add_argument('operation', choices=['from', 'depend'], help='from 提取 / depend 从 TXT 读取')
    parser.add_argument('source', help='from 后跟 JSON；depend 后跟 TXT')
    parser.add_argument('edit_word', nargs='?', help='depend 模式固定写 edit')
    parser.add_argument('destination', nargs='?', help='要修改的 JSON 文件或文件夹')
    parser.add_argument('--dry-run', action='store_true', help='仅检查即将修改的文件，不写入')
    parser.add_argument('--yes', action='store_true', help='直接写入，省略最后的 YES 确认')
    args = parser.parse_args(argv)
    try:
        if args.target_word != 'target':
            raise ProfileEditError('命令必须从 target "author_id" 开始')
        author_id = uid(args.author_id)
        if not author_id:
            raise ProfileEditError('author_id 必须是正整数的数字用户 ID')
        source = Path(args.source).expanduser().resolve()
        if args.operation == 'from':
            if args.edit_word is not None or args.destination is not None:
                raise ProfileEditError('提取命令格式：target "author_id" from "文件.json"')
            if not source.is_file():
                raise ProfileEditError(f'来源 JSON 文件不存在：{source}')
            print_profile(source, author_id)
            return 0
        if args.edit_word != 'edit' or not args.destination:
            raise ProfileEditError('修改命令格式：target "author_id" depend "字段.txt" edit "JSON文件或目录"')
        target = Path(args.destination).expanduser().resolve()
        return edit_target(author_id, source, target, args.dry_run, args.yes)
    except (ProfileEditError, OSError) as exc:
        print(f'错误：{exc}', file=sys.stderr)
        return 2
    except (KeyboardInterrupt, EOFError):
        print('\n用户取消。', file=sys.stderr)
        return 130


if __name__ == '__main__':
    sys.exit(main())
