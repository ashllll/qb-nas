"""有界、无网络的 v1/hybrid torrent 转换；私有种子绝不降级为 magnet。"""

from __future__ import annotations

import hashlib
import re
from urllib.parse import quote, unquote, urlencode, urlsplit

from magnet_harvester.utils.url_validator import URLValidationError, _validate_hostname

MAX_TORRENT_BYTES = 4 * 1024 * 1024
_MAX_DEPTH = 32
_MAX_ITEMS = 100_000
_BValue = bytes | int | list["_BValue"] | dict[bytes, "_BValue"]


def _decode(data: bytes) -> tuple[dict[bytes, _BValue], bytes]:
    position = 0
    items = 0
    info_bytes = b""

    def parse(depth: int = 0) -> _BValue:
        nonlocal position, items, info_bytes
        items += 1
        if depth > _MAX_DEPTH or items > _MAX_ITEMS:
            raise ValueError("Torrent nesting or item limit exceeded")
        if position >= len(data):
            raise ValueError("Truncated bencode value")
        token = data[position : position + 1]
        if token == b"i":
            end = data.find(b"e", position + 1, position + 22)
            raw = data[position + 1 : end] if end != -1 else b""
            if not re.fullmatch(rb"(?:0|-?[1-9][0-9]{0,18})", raw):
                raise ValueError("Invalid bencode integer (maximum 19 digits)")
            position = end + 1
            return int(raw)
        if b"0" <= token <= b"9":
            end = data.find(b":", position, position + 9)
            raw = data[position:end] if end != -1 else b""
            if not re.fullmatch(rb"(?:0|[1-9][0-9]{0,6})", raw):
                raise ValueError("Invalid bencode byte-string length")
            start = end + 1
            position = start + int(raw)
            if position > len(data):
                raise ValueError("Truncated bencode byte string")
            return data[start:position]
        if token not in (b"d", b"l"):
            raise ValueError("Invalid bencode token")
        position += 1
        mapping: dict[bytes, _BValue] = {}
        sequence: list[_BValue] = []
        while position < len(data) and data[position : position + 1] != b"e":
            if token == b"l":
                sequence.append(parse(depth + 1))
                continue
            key = parse(depth + 1)
            if not isinstance(key, bytes):
                raise ValueError("Bencode dictionary keys must be byte strings")
            if key in mapping:
                raise ValueError("Duplicate bencode dictionary key")
            start = position
            mapping[key] = parse(depth + 1)
            if depth == 0 and key == b"info":
                # 不重新编码：键顺序也属于原始 infohash 的一部分。
                info_bytes = data[start:position]
        if position >= len(data):
            raise ValueError("Unterminated bencode container")
        position += 1
        return mapping if token == b"d" else sequence

    root = parse()
    if position != len(data):
        raise ValueError("Trailing data after torrent dictionary")
    if not isinstance(root, dict) or not isinstance(root.get(b"info"), dict):
        raise ValueError("Torrent must contain an info dictionary")
    return root, info_bytes


def _validate_component(value: _BValue | None, *, forbid_colon: bool) -> str:
    if not isinstance(value, bytes) or not value:
        raise ValueError("Torrent name/path must be a nonempty UTF-8 byte string")
    try:
        text = value.decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError("Torrent name/path is not valid UTF-8") from None
    forbidden = "/\\:" if forbid_colon else "/\\"
    if text in (".", "..") or any(
        c in forbidden or ord(c) < 32 or 127 <= ord(c) < 160 for c in text
    ):
        raise ValueError("Unsafe torrent name/path component")
    return text


def _display_name(value: _BValue | None) -> str:
    return _validate_component(value, forbid_colon=False)


def _path_component(value: _BValue | None) -> str:
    return _validate_component(value, forbid_colon=True)


def _length(value: _BValue | None) -> int:
    if not isinstance(value, int) or value < 0:
        raise ValueError("Torrent file length must be a nonnegative integer")
    return value


def _validate_info(info: dict[bytes, _BValue]) -> str:
    if b"private" in info:
        if info[b"private"] == 1:
            raise ValueError("Private torrents cannot be converted safely to magnet links")
        if info[b"private"] != 0:
            raise ValueError("Invalid torrent private flag")
    # ponytail: hybrid 仅校验 v1 字段；支持 btmh 时再校验 v2 文件树。
    if b"meta version" in info and info[b"meta version"] != 2:
        raise ValueError("Unsupported torrent meta version")
    if info.get(b"meta version") == 2 and b"pieces" not in info:
        raise ValueError("Pure v2 torrents have no v1 btih; only v1/hybrid torrents are supported")
    if b"name.utf-8" in info:
        name = _display_name(info[b"name.utf-8"])
        if b"name" in info and (not isinstance(info[b"name"], bytes) or not info[b"name"]):
            raise ValueError("Torrent name must be a nonempty byte string")
    else:
        name = _display_name(info.get(b"name"))
    piece_length = info.get(b"piece length")
    pieces = info.get(b"pieces")
    if not isinstance(piece_length, int) or piece_length <= 0:
        raise ValueError("Torrent piece length must be a positive integer")
    if not isinstance(pieces, bytes) or len(pieces) % 20:
        raise ValueError("Torrent pieces must contain 20-byte SHA-1 hashes")
    if (b"length" in info) == (b"files" in info):
        raise ValueError("Torrent must contain exactly one of length or files")
    if b"length" in info:
        total = _length(info[b"length"])
    else:
        files = info[b"files"]
        if not isinstance(files, list) or not files:
            raise ValueError("Torrent files must be a nonempty list")
        total = 0
        paths: set[tuple[str, ...]] = set()
        for entry in files:
            if not isinstance(entry, dict):
                raise ValueError("Torrent file entry must be a dictionary")
            total += _length(entry.get(b"length"))
            if b"path.utf-8" in entry:
                alternate = entry[b"path.utf-8"]
                if not isinstance(alternate, list) or not alternate:
                    raise ValueError("Torrent UTF-8 file path must be a nonempty list")
                components = tuple(_path_component(part) for part in alternate)
                if b"path" in entry:
                    legacy_path = entry[b"path"]
                    if (
                        not isinstance(legacy_path, list)
                        or not legacy_path
                        or not all(isinstance(part, bytes) and part for part in legacy_path)
                    ):
                        raise ValueError("Torrent file path must be a nonempty list")
            else:
                path = entry.get(b"path")
                if not isinstance(path, list) or not path:
                    raise ValueError("Torrent file path must be a nonempty list")
                components = tuple(_path_component(part) for part in path)
            attr = entry.get(b"attr")
            is_padding = isinstance(attr, bytes) and b"p" in attr
            if not is_padding:
                if components in paths:
                    raise ValueError("Duplicate torrent file path")
                paths.add(components)
    expected = (total + piece_length - 1) // piece_length
    if len(pieces) // 20 != expected:
        raise ValueError("Torrent piece count does not match its file lengths")
    return name


def _tracker(value: _BValue) -> str | None:
    if not isinstance(value, bytes):
        raise ValueError("Torrent tracker must be a byte string")
    try:
        text = value.decode("utf-8")
        decoded = unquote(text)
        if any(c.isspace() or ord(c) < 32 or 127 <= ord(c) < 160 for c in decoded):
            return None
        url = urlsplit(text)
        scheme = (url.scheme or "").lower()
        if (
            scheme not in {"http", "https", "udp"}
            or not url.hostname
            or url.username is not None
            or url.password is not None
            or "%" in url.netloc
            or "\\" in decoded
            or url.fragment
        ):
            return None
        port = url.port  # 校验端口范围；不解析 DNS、不连接 tracker。
        if port is not None and port == 0:
            return None
        if scheme == "udp" and port is None:
            return None
        _validate_hostname(url.hostname, allow_fake_ip=False)
        return text
    except (UnicodeDecodeError, ValueError, URLValidationError):
        return None


def torrent_to_magnet(data: bytes) -> str:
    """Convert public v1/hybrid metadata to magnet, or raise human-readable ValueError.

    No I/O or logging. Maximum 4 MiB, nesting 32, 100,000 bencode items and
    19-digit integers. Unsafe tracker URLs are omitted; invalid UTF-8 names
    are rejected. Hybrid validation covers its v1 fields, not the v2 file tree.
    """
    if not isinstance(data, bytes) or not data:
        raise ValueError("Torrent data must be nonempty bytes")
    if len(data) > MAX_TORRENT_BYTES:
        raise ValueError("Torrent exceeds the 4 MiB size limit")
    root, raw_info = _decode(data)
    info = root[b"info"]
    assert isinstance(info, dict)
    name = _validate_info(info)
    candidates: list[_BValue] = []
    if b"announce" in root:
        candidates.append(root[b"announce"])
    if b"announce-list" in root:
        tiers = root[b"announce-list"]
        if not isinstance(tiers, list):
            raise ValueError("Torrent announce-list must be a list of tracker tiers")
        for tier in tiers:
            if not isinstance(tier, list):
                raise ValueError("Torrent tracker tier must be a list")
            candidates.extend(tier)
    trackers = dict.fromkeys(tracker for value in candidates if (tracker := _tracker(value)))
    digest = hashlib.sha1(raw_info, usedforsecurity=False).hexdigest().upper()
    params = [("dn", name), *(("tr", tracker) for tracker in trackers)]
    return f"magnet:?xt=urn:btih:{digest}&{urlencode(params, quote_via=lambda s, *_: quote(s, safe=''))}"
