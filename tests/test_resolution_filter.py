"""
分辨率过滤：产品默认只收 4K（2160p/4K/UHD），1080p/720p/无标识一律丢弃。
"""

import sys
import os

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from magnet_harvester.crawler import filter_resolution_items
from magnet_harvester.magnet_parser import parse_magnet

ALLOWED = ("2160p", "4k", "uhd")


# ── 测试过滤函数 ──


def test_keep_2160p():
    items = [
        parse_magnet(
            "magnet:?xt=urn:btih:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA&dn=Test+Movie+2160p+BluRay"
        ),
        parse_magnet(
            "magnet:?xt=urn:btih:BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB&dn=Test+Movie+1080p+BluRay"
        ),
    ]
    filtered = filter_resolution_items(items, allowed=ALLOWED)
    assert len(filtered) == 1
    assert "2160p" in filtered[0]["name"]


def test_keep_4k():
    items = [
        parse_magnet(
            "magnet:?xt=urn:btih:CCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCC&dn=Test+Movie+4K+BluRay"
        ),
    ]
    filtered = filter_resolution_items(items, allowed=ALLOWED)
    assert len(filtered) == 1


def test_keep_uhd():
    items = [
        parse_magnet(
            "magnet:?xt=urn:btih:DDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDD&dn=Test+Movie+UHD+BluRay"
        ),
    ]
    filtered = filter_resolution_items(items, allowed=ALLOWED)
    assert len(filtered) == 1


def test_drop_non_preferred_resolutions():
    items = [
        parse_magnet(
            "magnet:?xt=urn:btih:EEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEE&dn=Test+Movie+1080p+BluRay"
        ),
        parse_magnet(
            "magnet:?xt=urn:btih:FFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFF&dn=Test+Movie+720p+WEB"
        ),
    ]
    filtered = filter_resolution_items(items, allowed=ALLOWED)
    assert filtered == []


def test_mixed():
    items = [
        parse_magnet(
            "magnet:?xt=urn:btih:FFFFFFFFFFF11111111111111111111111111111&dn=Example.Movie.2160p.WEB-DL"
        ),
        parse_magnet(
            "magnet:?xt=urn:btih:FFFFFFFFFFF22222222222222222222222222222&dn=Example.Movie.1080p.x264"
        ),
        parse_magnet(
            "magnet:?xt=urn:btih:FFFFFFFFFFF33333333333333333333333333333&dn=Example.Movie.480p.XviD"
        ),
        parse_magnet(
            "magnet:?xt=urn:btih:4444444444444444444444444444444444444444&dn=Some.Movie.4K.UHD"
        ),
        parse_magnet(
            "magnet:?xt=urn:btih:5555555555555555555555555555555555555555&dn=Some.Movie.UHD"
        ),
    ]
    filtered = filter_resolution_items(items, allowed=ALLOWED)
    assert len(filtered) == 3
    hashes = {f["hash"] for f in filtered}
    assert "FFFFFFFFFFF11111111111111111111111111111" in hashes
    assert "4444444444444444444444444444444444444444" in hashes
    assert "5555555555555555555555555555555555555555" in hashes


def test_drop_magnet_without_display_name():
    """没有 dn 就无法确认是 4K，过滤开启时丢弃。"""
    items = [parse_magnet("magnet:?xt=urn:btih:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA")]

    filtered = filter_resolution_items(items, allowed=ALLOWED)

    assert filtered == []


def test_drop_magnet_without_display_name_and_1080p():
    items = [
        parse_magnet("magnet:?xt=urn:btih:BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB"),
        parse_magnet("magnet:?xt=urn:btih:CCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCC&dn=Movie.1080p"),
    ]

    filtered = filter_resolution_items(items, allowed=ALLOWED)

    assert filtered == []


def test_empty_allowed_disables_filtering():
    items = [
        parse_magnet("magnet:?xt=urn:btih:DDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDD"),
        parse_magnet("magnet:?xt=urn:btih:EEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEE&dn=Movie.1080p"),
    ]

    assert filter_resolution_items(items, allowed=()) == items


def test_empty():
    assert filter_resolution_items([]) == []


if __name__ == "__main__":
    test_keep_2160p()
    test_keep_4k()
    test_keep_uhd()
    test_drop_non_preferred_resolutions()
    test_mixed()
    test_drop_magnet_without_display_name()
    test_drop_magnet_without_display_name_and_1080p()
    test_empty_allowed_disables_filtering()
    test_empty()
    print("=== Resolution filter tests passed! ===")
