"""Reference recovery is bounded, read-only to old inputs, and task-specific."""

import io
from pathlib import Path
import sys
import zipfile

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[4] / 'experiments'))
from restore_spider_reference_inputs import RangeFile, selected_members


class Reply:
    def __init__(self, data, start, end, *, ignore_range=False):
        self.data, self.start, self.end = data, start, end
        self.status_code = 200 if ignore_range else 206
        self.headers = {'content-range': f'bytes {start}-{end}/{len(data)}'}

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def iter_content(self, size):
        yield self.data[self.start:self.end + 1]


class Session:
    def __init__(self, data, ignore_range=False):
        self.data, self.ignore_range, self.calls = data, ignore_range, 0

    def get(self, url, *, headers, **kwargs):
        self.calls += 1
        start, end = map(int, headers['Range'].removeprefix('bytes=').split('-'))
        return Reply(self.data, start, end, ignore_range=self.ignore_range)


def test_zip_metadata_and_member_crc_work_through_bounded_ranges():
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr('task001/test.duckdb', b'public fixture')
    session = Session(buffer.getvalue())
    remote = RangeFile(session, 'https://fixture.invalid/', len(session.data), block_size=32)
    with zipfile.ZipFile(remote) as archive:
        assert archive.read('task001/test.duckdb') == b'public fixture'
    assert all(row['end'] - row['start'] < 32 for row in remote.evidence)


def test_ignored_range_never_falls_back_to_full_download():
    session = Session(b'123456', ignore_range=True)
    with pytest.raises(ValueError, match='exact bounded Range'):
        RangeFile(session, 'https://fixture.invalid/', 6, block_size=2).read(1)


def test_seek_and_cached_blocks_do_not_redownload():
    session = Session(b'abcdefgh')
    remote = RangeFile(session, 'https://fixture.invalid/', 8, block_size=4)
    assert remote.read(3) == b'abc'
    remote.seek(1)
    assert remote.read(4) == b'bcde' and session.calls == 2
    remote.seek(-2, io.SEEK_END)
    assert remote.read() == b'gh' and session.calls == 2


def test_only_requested_database_members_not_macos_resource_forks():
    infos = [zipfile.ZipInfo(name) for name in ('x/a.duckdb', 'y/b.duckdb',
                                               '__MACOSX/x/._a.duckdb', 'x/README.txt')]
    assert [i.filename for i in selected_members(infos, ['x'])] == ['x/a.duckdb']
