"""Minimal Parquet writer (flat schema, PLAIN encoding, one row group). pyarrow has no Android build."""
import io
import struct

try:
    import zstandard
except Exception:
    zstandard = None

_I64, _BYTES = 2, 6


def _varint(n):
    out = bytearray()
    while True:
        b, n = n & 0x7F, n >> 7
        out.append(b | (0x80 if n else 0))
        if not n:
            return bytes(out)


def _zz(n):
    return _varint((n << 1) ^ (n >> 63))


class _Struct:
    """Thrift compact protocol struct builder."""

    def __init__(self):
        self.b, self.last = bytearray(), 0

    def _head(self, fid, typ):
        delta = fid - self.last
        if 0 < delta <= 15:
            self.b.append((delta << 4) | typ)
        else:
            self.b.append(typ)
            self.b += _zz(fid)
        self.last = fid

    def i32(self, fid, v):
        self._head(fid, 5)
        self.b += _zz(v)

    def i64(self, fid, v):
        self._head(fid, 6)
        self.b += _zz(v)

    def text(self, fid, s):
        raw = s.encode('utf-8')
        self._head(fid, 8)
        self.b += _varint(len(raw)) + raw

    def struct(self, fid, s):
        self._head(fid, 12)
        self.b += s.done()

    def lst(self, fid, elem_type, items):
        self._head(fid, 9)
        n = len(items)
        if n < 15:
            self.b.append((n << 4) | elem_type)
        else:
            self.b.append(0xF0 | elem_type)
            self.b += _varint(n)
        for it in items:
            self.b += it

    def done(self):
        return bytes(self.b) + b'\x00'


def write(columns, num_rows):
    """columns: list of (name, 'int' | 'str', values). Returns the file as bytes."""
    codec = 6 if zstandard else 0
    out = io.BytesIO()
    out.write(b'PAR1')
    chunks, schema = [], []
    root = _Struct()
    root.text(4, 'schema')
    root.i32(5, len(columns))
    schema.append(root.done())
    total = 0
    for name, kind, values in columns:
        ptype = _I64 if kind == 'int' else _BYTES
        leaf = _Struct()
        leaf.i32(1, ptype)
        leaf.i32(3, 0)  # REQUIRED
        leaf.text(4, name)
        if kind == 'str':
            leaf.i32(6, 0)  # UTF8
        schema.append(leaf.done())
        if kind == 'int':
            raw = struct.pack(f'<{len(values)}q', *[int(v or 0) for v in values])
        else:
            buf = bytearray()
            for v in values:
                data = ('' if v is None else str(v)).encode('utf-8', 'replace')
                buf += struct.pack('<I', len(data)) + data
            raw = bytes(buf)
        packed = zstandard.ZstdCompressor(level=3).compress(raw) if zstandard else raw
        dph = _Struct()
        dph.i32(1, len(values))
        dph.i32(2, 0)  # PLAIN
        dph.i32(3, 3)  # RLE
        dph.i32(4, 3)
        page = _Struct()
        page.i32(1, 0)  # DATA_PAGE
        page.i32(2, len(raw))
        page.i32(3, len(packed))
        page.struct(5, dph)
        header = page.done()
        offset = out.tell()
        out.write(header)
        out.write(packed)
        size_un, size_c = len(header) + len(raw), len(header) + len(packed)
        total += size_un
        meta = _Struct()
        meta.i32(1, ptype)
        meta.lst(2, 5, [_zz(0), _zz(3)])
        meta.lst(3, 8, [_varint(len(name.encode())) + name.encode()])
        meta.i32(4, codec)
        meta.i64(5, len(values))
        meta.i64(6, size_un)
        meta.i64(7, size_c)
        meta.i64(9, offset)
        cc = _Struct()
        cc.i64(2, offset)
        cc.struct(3, meta)
        chunks.append(cc.done())
    group = _Struct()
    group.lst(1, 12, chunks)
    group.i64(2, total)
    group.i64(3, num_rows)
    fmd = _Struct()
    fmd.i32(1, 1)
    fmd.lst(2, 12, schema)
    fmd.i64(3, num_rows)
    fmd.lst(4, 12, [group.done()])
    fmd.text(6, 'Web Scrap parquet_lite')
    footer = fmd.done()
    out.write(footer)
    out.write(struct.pack('<I', len(footer)))
    out.write(b'PAR1')
    return out.getvalue()


def from_rows(rows, int_keys=()):
    names = list(rows[0].keys())
    return write([(n, 'int' if n in int_keys else 'str', [r.get(n) for r in rows]) for n in names], len(rows))
