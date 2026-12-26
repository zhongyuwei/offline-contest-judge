"""Immutable, content-addressed files belonging to one contest."""
import codecs
import hashlib
import os
import re
import tempfile
from pathlib import Path

MAX_TEST_FILE = 64 * 1024**2
MAX_SOURCE_FILE = 1024**2
EDITOR_LIMIT = 4096
CHUNK = 1024**2


class Assets:
    def __init__(self, root):
        self.root = Path(root)

    def location(self, kind, ref):
        if kind not in ('testdata', 'source', 'checker') or not isinstance(ref, str) or not re.fullmatch(r'[0-9a-f]{64}', ref):
            raise ValueError('文件引用格式错误')
        suffix = '.txt' if kind == 'testdata' else '.cpp'
        return self.root / kind / ref[:2] / (ref + suffix)

    def path(self, kind, ref):
        path = self.location(kind, ref)
        if not path.is_file() or path.is_symlink():
            raise ValueError('文件不存在或已损坏：' + ref)
        return path

    def install(self, staged, ref):
        """Publish a validated test file without copying it a second time."""
        source = staged.path('testdata', ref)
        target = self.location('testdata', ref)
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.link(source, target)
        except FileExistsError:
            if self.path('testdata', ref).stat().st_size != source.stat().st_size:
                raise ValueError('文件内容与引用不一致：' + ref)

    def put_text(self, kind, value):
        if not isinstance(value, str):
            raise ValueError('文件内容必须为文本')
        data = value.encode('utf-8')
        if kind == 'testdata' and len(data) > MAX_TEST_FILE:
            raise ValueError('测试数据单文件不超过 64 MiB')
        ref = hashlib.sha256(data).hexdigest()
        target = self.location(kind, ref)
        if target.is_file() and not target.is_symlink():
            if target.stat().st_size != len(data):
                raise ValueError('文件内容与引用不一致：' + ref)
            return ref
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as temp:
            temp_path = Path(temp.name)
            try:
                temp.write(data)
                temp.flush()
                os.fsync(temp.fileno())
                os.chmod(temp_path, 0o444)
                temp.close()
                os.replace(temp_path, target)
            finally:
                temp_path.unlink(missing_ok=True)
        return ref

    def upload(self, stream, length):
        """Validate and hash one raw UTF-8 upload in bounded chunks."""
        if not 0 <= length <= MAX_TEST_FILE:
            raise ValueError('测试数据单文件不超过 64 MiB')
        pending = self.root / '.uploads'
        pending.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256()
        decoder = codecs.getincrementaldecoder('utf-8')('strict')
        with tempfile.NamedTemporaryFile(dir=pending, delete=False) as temp:
            temp_path = Path(temp.name)
            try:
                remaining = length
                first = True
                while remaining:
                    chunk = stream.read(min(remaining, CHUNK))
                    if not chunk:
                        raise ValueError('文件上传中断，请重新上传')
                    remaining -= len(chunk)
                    # Match TextDecoder's UTF-8 BOM handling in older versions.
                    if first and chunk.startswith(codecs.BOM_UTF8):
                        chunk = chunk[len(codecs.BOM_UTF8):]
                    first = False
                    decoder.decode(chunk)
                    digest.update(chunk)
                    temp.write(chunk)
                decoder.decode(b'', final=True)
                size = temp.tell()
                temp.flush()
                os.fsync(temp.fileno())
                os.chmod(temp_path, 0o444)
                temp.close()
                ref = digest.hexdigest()
                target = self.location('testdata', ref)
                target.parent.mkdir(parents=True, exist_ok=True)
                if target.is_file() and not target.is_symlink():
                    if target.stat().st_size != size:
                        raise ValueError('文件内容与引用不一致：' + ref)
                else:
                    os.replace(temp_path, target)
            except UnicodeDecodeError as exc:
                raise ValueError('测试数据须为有效的 UTF-8 文本') from exc
            finally:
                temp_path.unlink(missing_ok=True)
        return self.describe(ref)

    def data_ref(self, value):
        if isinstance(value, str):
            return self.put_text('testdata', value)
        if isinstance(value, dict):
            ref = value.get('ref')
            if self.path('testdata', ref).stat().st_size > MAX_TEST_FILE:
                raise ValueError('测试数据单文件不超过 64 MiB')
            return ref
        raise ValueError('测试数据必须是 UTF-8 文本或有效文件引用')

    def read_text(self, kind, ref):
        return self.path(kind, ref).read_bytes().decode('utf-8')

    def describe(self, ref):
        path = self.path('testdata', ref)
        size = path.stat().st_size
        # A UTF-8 character occupies at most four bytes. Never read large
        # files into the editor response, even when there are hundreds of tests.
        with path.open('rb') as source:
            prefix = source.read(EDITOR_LIMIT * 4 + 1)
        result = dict(ref=ref, size=size)
        if len(prefix) == size:
            text = prefix.decode('utf-8')
            if len(text) <= EDITOR_LIMIT:
                result['text'] = text
                return result
        result['preview'] = prefix.decode('utf-8', errors='ignore')[:512]
        return result
