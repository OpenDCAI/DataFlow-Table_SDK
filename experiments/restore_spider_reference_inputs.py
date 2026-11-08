"""Inspect/extract selected official gold ZIP members without touching old inputs."""

import argparse
import hashlib
import html
import io
import json
from pathlib import Path, PurePosixPath
import re
import time
import zipfile

import requests


GOLD_FILE_ID = '1s0USV_iQLo4oe05QqAMnhGGp5jeejCzp'


class RangeFile(io.RawIOBase):
    """Bounded HTTP range reader; a server ignoring Range never downloads silently."""

    def __init__(self, session, url, size, *, block_size=1024 * 1024):
        self.session, self.url, self.size = session, url, size
        self.block_size, self.position = block_size, 0
        self.cache, self.evidence = {}, []

    def readable(self):
        return True

    def seekable(self):
        return True

    def tell(self):
        return self.position

    def seek(self, offset, whence=io.SEEK_SET):
        position = offset if whence == io.SEEK_SET else (
            self.position + offset if whence == io.SEEK_CUR else self.size + offset)
        if whence not in (io.SEEK_SET, io.SEEK_CUR, io.SEEK_END) or position < 0:
            raise ValueError('Invalid range seek.')
        self.position = position
        return position

    def _block(self, start):
        if start in self.cache:
            return self.cache[start]
        end = min(start + self.block_size, self.size) - 1
        with self.session.get(self.url, headers={'Range': f'bytes={start}-{end}',
                              'Accept-Encoding': 'identity'}, stream=True, timeout=(15, 60)) as reply:
            expected = f'bytes {start}-{end}/{self.size}'
            if reply.status_code != 206 or reply.headers.get('content-range') != expected:
                raise ValueError('Remote response did not honor the exact bounded Range.')
            data = bytearray()
            for chunk in reply.iter_content(65536):
                data.extend(chunk)
                if len(data) > end - start + 1:
                    raise ValueError('Remote range exceeded its declared size.')
        if len(data) != end - start + 1:
            raise ValueError('Incomplete remote byte range.')
        raw = bytes(data)
        self.evidence.append({'start': start, 'end': end, 'sha256': hashlib.sha256(raw).hexdigest()})
        self.cache[start] = raw
        return raw

    def read(self, size=-1):
        count = max(0, self.size - self.position) if size < 0 else min(size, max(0, self.size - self.position))
        result = []
        while count:
            start = self.position // self.block_size * self.block_size
            raw = self._block(start)
            offset = self.position - start
            amount = min(count, len(raw) - offset)
            result.append(raw[offset:offset + amount])
            self.position += amount
            count -= amount
        return b''.join(result)


def open_official_gold(session):
    page = session.get('https://drive.google.com/uc',
                       params={'export': 'download', 'id': GOLD_FILE_ID}, timeout=(15, 30))
    page.raise_for_status()
    action = re.search(r'<form[^>]+action="([^"]+)"', page.text)
    if not action:
        raise ValueError('Expected the public Google Drive download confirmation form.')
    url = html.unescape(action.group(1))
    if url != 'https://drive.usercontent.google.com/download':
        raise ValueError('Unexpected download host; refusing to forward session state.')
    fields = dict(re.findall(r'<input[^>]+name="([^"]+)"[^>]+value="([^"]*)"', page.text))
    if fields.get('id') != GOLD_FILE_ID:
        raise ValueError('Confirmation changed the official file ID.')
    with session.get(url, params=fields, stream=True, timeout=(15, 30)) as reply:
        reply.raise_for_status()
        if 'dbt_gold.zip' not in reply.headers.get('content-disposition', ''):
            raise ValueError('Unexpected official archive name.')
        size = int(reply.headers['content-length'])
        location = reply.url
    return RangeFile(session, location, size)


def selected_members(infos, tasks):
    return [info for info in infos if not info.is_dir()
            and '__MACOSX' not in PurePosixPath(info.filename).parts
            and PurePosixPath(info.filename).suffix == '.duckdb'
            and set(PurePosixPath(info.filename).parts) & set(tasks)]


def run(output, tasks, extract):
    if output.exists():
        raise FileExistsError('Use a fresh evidence directory; never overwrite old reference inputs.')
    started = time.monotonic()
    with requests.Session() as session:
        remote = open_official_gold(session)
        with zipfile.ZipFile(remote) as archive:
            infos = archive.infolist()
            selected = selected_members(infos, tasks)
            plan = {'official_file_id': GOLD_FILE_ID, 'archive_name': 'dbt_gold.zip',
                    'archive_bytes': remote.size, 'model_calls': 0,
                    'requested_tasks': tasks, 'extract_requested': extract,
                    'selected_members': [{'name': info.filename, 'bytes': info.file_size,
                                          'compressed_bytes': info.compress_size, 'crc32': info.CRC}
                                         for info in selected],
                    'all_db_members': [info.filename for info in infos if info.filename.endswith('.duckdb')],
                    'extracted': []}
            output.mkdir(parents=True)
            if extract:
                for info in selected:
                    task = next(task for task in tasks if task in PurePosixPath(info.filename).parts)
                    path = (output / 'gold' / task / PurePosixPath(info.filename).name).resolve()
                    if not path.is_relative_to(output.resolve()) or info.file_size > 512 * 1024**2:
                        raise ValueError('Unsafe member path or oversized selected database.')
                    path.parent.mkdir(parents=True, exist_ok=True)
                    checksum = hashlib.sha256()
                    with archive.open(info) as source, path.open('xb') as target:
                        for chunk in iter(lambda: source.read(1024 * 1024), b''):
                            target.write(chunk)
                            checksum.update(chunk)
                    plan['extracted'].append({'task_id': task, 'relative_file': path.relative_to(output.resolve()).as_posix(),
                                              'sha256': checksum.hexdigest(), 'zip_crc_checked': True})
            plan.update(downloaded_range_bytes=sum(row['end'] - row['start'] + 1 for row in remote.evidence),
                        verified_ranges=remote.evidence, elapsed_seconds=time.monotonic() - started,
                        scope='Official ZIP member recovery only. No old gold file, dataset manifest or score is modified.')
            with (output / 'recovery.json').open('x', encoding='utf-8') as stream:
                json.dump(plan, stream, indent=2)
            print(json.dumps({k: v for k, v in plan.items() if k not in ('all_db_members', 'verified_ranges')}))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--task', action='append', required=True)
    parser.add_argument('--extract', action='store_true')
    args = parser.parse_args()
    run(args.output.resolve(), args.task, args.extract)
