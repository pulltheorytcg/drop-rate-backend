"""Read a .safetensors file into numpy arrays without running any code from it.

The format is an 8-byte little-endian header length, a JSON header naming each tensor's dtype,
shape and byte range, then raw little-endian bytes. Nothing in it can execute (unlike pickle
checkpoints, .pt/.pth/.bin, which this project never loads). Every range is checked against the
file size and against the other ranges before any bytes are read.
"""
from __future__ import annotations

import json
import struct
from pathlib import Path

import numpy as np

DTYPES = {"F32": np.float32, "F16": np.float16, "F64": np.float64, "I64": np.int64, "I32": np.int32,
          "I16": np.int16, "I8": np.int8, "U8": np.uint8, "BOOL": np.bool_}
MAX_HEADER = 50 * 1024 * 1024


def load(path: Path) -> dict[str, np.ndarray]:
    data = Path(path).read_bytes()
    if len(data) < 8:
        raise ValueError("not a safetensors file: too short")
    (n,) = struct.unpack("<Q", data[:8])
    if n > MAX_HEADER or 8 + n > len(data):
        raise ValueError("not a safetensors file: bad header length")
    header = json.loads(data[8:8 + n].decode("utf-8"))
    header.pop("__metadata__", None)
    body = memoryview(data)[8 + n:]
    out, spans = {}, []
    for name, info in header.items():
        dt = DTYPES.get(info.get("dtype"))
        if dt is None:
            raise ValueError(f"{name}: unsupported dtype {info.get('dtype')!r}")
        shape = [int(s) for s in info["shape"]]
        a, b = (int(v) for v in info["data_offsets"])
        if not (0 <= a <= b <= len(body)):
            raise ValueError(f"{name}: byte range outside the file")
        if (b - a) != int(np.prod(shape, dtype=np.int64)) * np.dtype(dt).itemsize:
            raise ValueError(f"{name}: byte range does not match its shape")
        spans.append((a, b, name))
        out[name] = np.frombuffer(body[a:b], dtype=np.dtype(dt).newbyteorder("<")).reshape(shape).copy()
    spans.sort()
    for (a0, b0, n0), (a1, _, n1) in zip(spans, spans[1:]):
        if a1 < b0:
            raise ValueError(f"{n0} and {n1} overlap")
    return out
