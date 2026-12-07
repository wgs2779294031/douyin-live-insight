"""Check the declared public source without importing application modules."""
from __future__ import annotations

import ast
import hashlib
import json
from pathlib import Path, PurePosixPath
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
MANIFEST_NAME = 'PUBLIC_SOURCE_MANIFEST.json'
FORBIDDEN_PARTS = {'.git', '.venv', 'node_modules', 'browser-profile', 'captures', 'data', 'anchor_profiles'}
FORBIDDEN_SUFFIXES = {'.exe', '.dll', '.pyd', '.whl', '.zip', '.log', '.db', '.sqlite', '.wav', '.mp3', '.aac', '.flv', '.pyc'}


def declared_paths():
    if (ROOT / '.git').exists():
        raw = subprocess.check_output(['git', '-C', str(ROOT), 'ls-files', '-z'])
        return [name for name in raw.decode('utf-8').split('\0') if name]
    return [path.relative_to(ROOT).as_posix() for path in ROOT.rglob('*')
            if path.is_file() or path.is_symlink()]


def manifest_rows():
    manifest = json.loads((ROOT / MANIFEST_NAME).read_text(encoding='utf-8'))
    if (not isinstance(manifest, dict) or type(manifest.get('schema')) is not int
            or manifest['schema'] != 1 or manifest.get('kind') != 'public_source_manifest'
            or manifest.get('excludes_itself') is not True or not isinstance(manifest.get('files'), list)):
        raise ValueError('invalid_source_manifest')
    rows = {}
    for row in manifest['files']:
        if not isinstance(row, dict):
            raise ValueError('invalid_source_manifest')
        name, size, digest = row.get('path'), row.get('bytes'), row.get('sha256')
        if (not isinstance(name, str) or name in rows or name == MANIFEST_NAME
                or type(size) is not int or size < 0 or not isinstance(digest, str)
                or len(digest) != 64 or any(c not in '0123456789abcdef' for c in digest)):
            raise ValueError('invalid_source_manifest')
        rows[name] = row
    return rows


def main():
    failures, counts = [], {'files': 0, 'python': 0, 'json': 0}
    try:
        rows = manifest_rows()
    except (OSError, ValueError):
        print(json.dumps({'ok': False, 'counts': counts, 'failures': [
            {'path': MANIFEST_NAME, 'type': 'invalid_source_manifest'}]}, ensure_ascii=True))
        return 1
    try:
        actual = set(declared_paths())
    except (OSError, subprocess.CalledProcessError, UnicodeDecodeError):
        print(json.dumps({'ok': False, 'counts': counts, 'failures': [
            {'path': '.', 'type': 'source_listing_failed'}]}, ensure_ascii=True))
        return 1
    expected = set(rows) | {MANIFEST_NAME}
    for name in sorted(expected - actual):
        failures.append({'path': name, 'type': 'manifest_missing_source'})
    for name in sorted(actual - expected):
        failures.append({'path': name, 'type': 'source_not_in_manifest'})
    for name in sorted(actual | expected):
        parts = PurePosixPath(name).parts
        path = ROOT / name
        if (not parts or name != PurePosixPath(name).as_posix() or name.startswith('/') or '\\' in name or ':' in name
                or any(part in FORBIDDEN_PARTS or part in ('.', '..') for part in parts)
                or path.suffix.lower() in FORBIDDEN_SUFFIXES
                or name in {'config.json', 'anchors.json', 'products.json', '.env.watch'}):
            failures.append({'path': name, 'type': 'forbidden_public_path'})
            continue
        if (any(ROOT.joinpath(*parts[:i]).is_symlink() for i in range(1, len(parts) + 1))
                or not path.is_file()):
            failures.append({'path': name, 'type': 'missing_or_linked_source'})
            continue
        data = path.read_bytes()
        counts['files'] += 1
        if name in rows:
            if len(data) != rows[name]['bytes']:
                failures.append({'path': name, 'type': 'manifest_size_mismatch'})
            if hashlib.sha256(data).hexdigest() != rows[name]['sha256']:
                failures.append({'path': name, 'type': 'manifest_sha256_mismatch'})
        if b'\0' in data:
            failures.append({'path': name, 'type': 'binary_content'})
            continue
        try:
            text = data.decode('utf-8-sig')
            if path.suffix == '.py':
                ast.parse(text, filename=name)
                counts['python'] += 1
            elif path.suffix == '.json':
                json.loads(text)
                counts['json'] += 1
        except (UnicodeDecodeError, SyntaxError, ValueError):
            failures.append({'path': name, 'type': 'invalid_text_or_syntax'})
    print(json.dumps({'ok': not failures, 'counts': counts, 'failures': failures}, ensure_ascii=True))
    return 1 if failures else 0


if __name__ == '__main__':
    sys.exit(main())
