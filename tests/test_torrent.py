"""Synthetic public-domain-style metadata only; no network or filesystem payloads."""

from __future__ import annotations

import hashlib
from urllib.parse import parse_qs, urlsplit

import pytest

from magnet_harvester.utils.torrent import MAX_TORRENT_BYTES, torrent_to_magnet


def _encode(value: bytes | int | list | dict) -> bytes:
    if isinstance(value, bytes):
        return str(len(value)).encode() + b":" + value
    if isinstance(value, int):
        return b"i" + str(value).encode() + b"e"
    if isinstance(value, list):
        return b"l" + b"".join(_encode(item) for item in value) + b"e"
    return b"d" + b"".join(_encode(k) + _encode(v) for k, v in value.items()) + b"e"


def _info(**changes: bytes | int | list | dict) -> dict:
    return {
        b"name": b"example.txt",
        b"length": 4,
        b"piece length": 4,
        b"pieces": b"x" * 20,
        **{key.encode(): value for key, value in changes.items()},
    }


def _convert(info: dict, **extra: bytes | int | list | dict) -> dict[str, list[str]]:
    data = _encode({b"info": info, **{key.encode(): value for key, value in extra.items()}})
    return parse_qs(urlsplit(torrent_to_magnet(data)).query)


def test_hashes_exact_original_info_bytes_not_sorted_reencoding() -> None:
    info = _info()
    raw = _encode(info)
    assert raw != _encode(dict(sorted(info.items())))
    data = b"d7:comment4:demo4:info" + raw + b"e"
    magnet = torrent_to_magnet(data)
    digest = hashlib.sha1(raw, usedforsecurity=False).hexdigest().upper()
    assert magnet == f"magnet:?xt=urn:btih:{digest}&dn=example.txt"
    assert _convert(info, comment=b"different")["xt"] == [f"urn:btih:{digest}"]


def test_tracker_and_utf8_name_encoding_deduplication() -> None:
    name = "开源 文档 + &tr=not-a-tracker.txt"
    tracker = b"https://tracker.example/announce?key=a%2Bb&flag=1"
    udp = b"udp://tracker.example:6969/announce"
    query = _convert(
        _info(name=name.encode()),
        announce=tracker,
        **{"announce-list": [[tracker, udp], [b"http://other.example/announce"]]},
    )
    assert query["dn"] == [name]
    assert query["tr"] == [tracker.decode(), udp.decode(), "http://other.example/announce"]
    assert set(query) == {"xt", "dn", "tr"}
    assert _convert(_info(**{"name.utf-8": "文档.txt".encode()}))["dn"] == ["文档.txt"]


@pytest.mark.parametrize(
    "tracker",
    [
        b"https://user:secret@tracker.example/announce",
        b"https://user@tracker.example/announce",
        b"https://user%40tracker.example/announce",
        b"file:///etc/passwd",
        b"javascript:alert(1)",
        b"https://tracker.example/\r\nannounce",
        b"https://tracker.example/%0aannounce",
        b"https://tracker.example/\x7fannounce",
        b" https://tracker.example/announce",
        b"https://tracker.example:99999/announce",
        b"https://[invalid/announce",
        b"https:///announce",
        b"https://tracker.example\\@other.example/announce",
        b"https://tracker.example/announce#fragment",
        b"https://tracker.example/\xff",
    ],
)
def test_unsafe_trackers_are_omitted(tracker: bytes) -> None:
    assert "tr" not in _convert(_info(), announce=tracker)


def test_multifile_and_hybrid_v1() -> None:
    info = _info()
    del info[b"length"]
    info[b"files"] = [
        {b"length": 3, b"path": [b"docs", b"readme.txt"]},
        {b"length": 1, b"path": [b"license.txt"]},
    ]
    assert _convert(info)["dn"] == ["example.txt"]
    info[b"meta version"] = 2
    info[b"file tree"] = {b"docs": {b"readme.txt": {b"": {b"length": 3}}}}
    assert _convert(info)["xt"] == [
        "urn:btih:" + hashlib.sha1(_encode(info), usedforsecurity=False).hexdigest().upper()
    ]
    assert _convert(_info(length=0, pieces=b"", private=0))["dn"] == ["example.txt"]


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"de",
        b"le",
        b"d4:infoi1ee",
        b"d4:infode4:infodee",
        b"d4:infod1:ai1e1:ai2eee",
        b"di1ei2ee",
        b"d4:info",
        b"d4:infod",
        b"d4:infoxe",
        b"d4:infoi01ee",
        b"d4:infoi-0ee",
        b"d4:infoi+1ee",
        b"d4:infoi 1ee",
        b"d4:infoi1.0ee",
        b"d4:infoi" + b"1" * 20 + b"ee",
        b"d04:infodee",
        b"d4:info9999999:xe",
        b"d4:info999999999999999999999:xe",
        b"d4:info1x:ae",
    ],
)
def test_rejects_malformed_bencode(data: bytes) -> None:
    with pytest.raises(ValueError, match=".+"):
        torrent_to_magnet(data)


def test_all_truncated_prefixes_raise_value_error() -> None:
    data = _encode({b"info": _info(), b"announce-list": [[b"https://tracker.example"]]})
    for end in range(len(data)):
        with pytest.raises(ValueError, match=".+"):
            torrent_to_magnet(data[:end])


def test_accepts_exact_size_limit() -> None:
    prefix = b"d7:comment"
    suffix = b"4:info" + _encode(_info()) + b"e"
    padding = b"x" * (MAX_TORRENT_BYTES - len(prefix) - len(suffix) - 8)
    data = prefix + _encode(padding) + suffix
    assert len(data) == MAX_TORRENT_BYTES
    assert torrent_to_magnet(data).endswith("&dn=example.txt")


def test_input_and_parser_limits() -> None:
    assert MAX_TORRENT_BYTES == 4 * 1024 * 1024
    with pytest.raises(ValueError, match="bytes"):
        torrent_to_magnet("not bytes")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="size limit"):
        torrent_to_magnet(b"x" * (MAX_TORRENT_BYTES + 1))
    with pytest.raises(ValueError, match="limit"):
        torrent_to_magnet(b"d4:info" + b"l" * 40 + b"e" * 41)
    with pytest.raises(ValueError, match="limit"):
        torrent_to_magnet(b"d4:info" + b"l" + b"0:" * 100_000 + b"ee")
    with pytest.raises(ValueError, match="Trailing"):
        torrent_to_magnet(_encode({b"info": _info()}) + b"garbage")


@pytest.mark.parametrize(
    "changes",
    [
        {"name": b""},
        {"name": b"\xff"},
        {"name": b"../example.txt"},
        {"name": b"bad\x00name"},
        {"piece length": 0},
        {"piece length": b"4"},
        {"pieces": b"x" * 19},
        {"pieces": []},
        {"length": -1},
        {"length": b"4"},
        {"length": 5},
        {"files": []},
        {"private": 2},
        {"private": b"0"},
        {"meta version": 3},
    ],
)
def test_rejects_invalid_torrent_fields(changes: dict) -> None:
    with pytest.raises(ValueError, match=".+"):
        _convert(_info(**changes))


def test_rejects_private_pure_v2_and_non_torrent_dictionaries() -> None:
    with pytest.raises(ValueError, match="Private"):
        _convert(_info(private=1))
    with pytest.raises(ValueError, match="Pure v2.*btih"):
        _convert({b"meta version": 2, b"name": b"example.txt", b"file tree": {}})
    for info in [{}, {b"name": b"example.txt"}, {b"name": b"example.txt", b"length": 1}]:
        with pytest.raises(ValueError):
            _convert(info)


@pytest.mark.parametrize(
    "files",
    [
        [],
        b"not a list",
        [b"not a dictionary"],
        [{b"length": 4}],
        [{b"length": 4, b"path": []}],
        [{b"length": 4, b"path": [b"..", b"example"]}],
        [{b"length": 4, b"path": [b"/absolute"]}],
        [{b"length": 4, b"path": [b"a\\b"]}],
        [{b"length": 4, b"path": [b"C:drive"]}],
        [{b"length": 4, b"path": [b"\xff"]}],
        [{b"length": 4, b"path": [b"safe"], b"path.utf-8": [b".."]}],
        [{b"length": 4, b"path": [b"safe"], b"path.utf-8": b"bad"}],
        [{b"length": 2, b"path": [b"same"]}] * 2,
    ],
)
def test_rejects_invalid_multifile_paths(files: list | bytes) -> None:
    info = _info()
    del info[b"length"]
    info[b"files"] = files
    with pytest.raises(ValueError, match=".+"):
        _convert(info)


@pytest.mark.parametrize(
    "extra",
    [{"announce": 1}, {"announce-list": b"url"}, {"announce-list": [b"url"]}],
)
def test_rejects_malformed_tracker_structure(extra: dict) -> None:
    with pytest.raises(ValueError, match="tracker|announce"):
        _convert(_info(), **extra)
