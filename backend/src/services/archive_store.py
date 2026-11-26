"""档案文件的落盘、断点续跑与完整性校验。

档案目录与清分报表同处共享卷，每个批次一个文件：
- 写入按 JSONL 逐块追加，行内容带逐行 SHA-256，配合数据库游标实现中断续跑；
- 完成后原子改名为正式档案，并写入 manifest（行数与整体指纹）；
- 读取时先验 manifest，再逐笔验哈希，任一不符即判定档案损坏，由上层暂停该批清分。
"""

import hashlib
import json
import os

from src.config.settings import ARCHIVES

_SUFFIX = '.archive.json'
_STAGING = '.staging'
_CHUNK = 200


def _root():
    ARCHIVES.mkdir(parents=True, exist_ok=True)
    return ARCHIVES


def staging_path(archive_id):
    return _root() / f'archive-{archive_id}{_STAGING}'


def final_path(archive_id):
    return _root() / f'archive-{archive_id}{_SUFFIX}'


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def row_hash(row):
    return hashlib.sha256(canonical(row).encode('utf-8')).hexdigest()


def checksum(rows):
    digest = hashlib.sha256()
    for row in rows:
        digest.update(canonical(row).encode('utf-8'))
        digest.update(b'\n')
    return digest.hexdigest()


class ArchiveCorrupt(RuntimeError):
    """档案结构或指纹损坏，需暂停该批清分，等待重传修复。"""


def _load_lines(path):
    try:
        with path.open('r', encoding='utf-8') as handle:
            lines = [line for line in handle.read().splitlines() if line.strip()]
    except (OSError, UnicodeDecodeError) as error:
        raise ArchiveCorrupt(f'档案无法读取：{error}') from None
    if len(lines) < 2:
        raise ArchiveCorrupt('档案缺少清单或明细行')
    try:
        manifest = json.loads(lines[0])
        entries = [json.loads(line) for line in lines[1:]]
    except json.JSONDecodeError:
        raise ArchiveCorrupt('档案内容不是有效的 JSON 结构')
    if not isinstance(manifest, dict) or {'row_count', 'checksum'} - manifest.keys():
        raise ArchiveCorrupt('档案清单缺少行数或整体指纹')
    return manifest, entries


def verify_file(path):
    """返回 (清单, 明细行)；逐笔哈希、行数与整体指纹任一不符即抛 ArchiveCorrupt。"""
    manifest, entries = _load_lines(path)
    rows, seen = [], set()
    for index, entry in enumerate(entries, 1):
        if not isinstance(entry, dict) or {'hash', 'row'} - entry.keys():
            raise ArchiveCorrupt(f'档案第 {index} 笔结构不完整')
        row = entry['row']
        if not isinstance(row, dict):
            raise ArchiveCorrupt(f'档案第 {index} 笔明细不是字段对象')
        actual = row_hash(row)
        if actual != entry['hash']:
            raise ArchiveCorrupt(f'档案第 {index} 笔哈希不符，档案可能被破坏')
        rows.append(row)
    if len(rows) != manifest['row_count']:
        raise ArchiveCorrupt(
            f'档案行数不符：清单 {manifest["row_count"]} 笔，实际 {len(rows)} 笔')
    overall = checksum(rows)
    if overall != manifest['checksum']:
        raise ArchiveCorrupt('档案整体指纹不符，档案可能被破坏')
    return manifest, rows


def load_verified(path):
    """供清分调用：只在完整校验通过后返回行，损坏即抛 ArchiveCorrupt。"""
    return verify_file(path)[1]


def _staging_line_count(path):
    if not path.exists():
        return 0
    try:
        with path.open('r', encoding='utf-8') as handle:
            return sum(1 for line in handle if line.strip())
    except (OSError, UnicodeDecodeError):
        # 中断时写坏的暂存文件整体重建，避免把半行带入正式档案
        path.unlink(missing_ok=True)
        return 0


def append_chunk(archive_id, rows, cursor, max_rows=None):
    """把 rows 从游标处按块追加到暂存档案，单回合最多写 max_rows 行，返回新游标。

    已存在的暂存行若与游标一致则从 rows[cursor:] 续写，保证中断续跑不会重复归档；
    暂存行数与游标冲突（如暂存文件丢失或写坏）时整体重建，保持档案与在线明细严格对齐。
    """
    if max_rows is None:
        max_rows = _CHUNK
    staging = staging_path(archive_id)
    existing = _staging_line_count(staging)
    if existing == cursor:
        start_index, position = cursor, cursor
    else:
        staging.unlink(missing_ok=True)
        start_index, position = 0, 0
    end_index = min(len(rows), start_index + max_rows)
    with staging.open('a', encoding='utf-8') as handle:
        for start in range(start_index, end_index, _CHUNK):
            block = rows[start:start + _CHUNK]
            for row in block:
                handle.write(json.dumps({'hash': row_hash(row), 'row': row},
                                        ensure_ascii=False, separators=(',', ':'), allow_nan=False))
                handle.write('\n')
                position += 1
            handle.flush()
            os.fsync(handle.fileno())
    return position


def finalize(archive_id, rows):
    """校验暂存档案与全部在线行一致后，写入 manifest 并原子改名。"""
    staging = staging_path(archive_id)
    persisted = _staging_line_count(staging)
    if persisted != len(rows):
        raise ArchiveCorrupt(
            f'暂存档案 {persisted} 笔与在线明细 {len(rows)} 笔不一致，无法封档')
    manifest = {'row_count': len(rows), 'checksum': checksum(rows),
                'algorithm': 'sha256', 'format': 'ledger-archive-1'}
    lines = staging.read_text(encoding='utf-8')
    final = final_path(archive_id)
    tmp = final.with_suffix('.tmp')
    with tmp.open('w', encoding='utf-8') as handle:
        handle.write(json.dumps(manifest, ensure_ascii=False, separators=(',', ':')))
        handle.write('\n')
        handle.write(lines)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, final)
    staging.unlink(missing_ok=True)
    verify_file(final)
    return final.name, manifest['checksum']


def remove_files(archive_id):
    staging_path(archive_id).unlink(missing_ok=True)
    final_path(archive_id).unlink(missing_ok=True)
