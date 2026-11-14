"""分类名路径段安全处理回归测试。"""

from magnet_harvester.qbit_client.paths import _safe_fs_segment


def test_safe_fs_segment_for_empty_category():
    assert _safe_fs_segment("") == "uncategorized"
    assert _safe_fs_segment("   ") == "uncategorized"
    assert _safe_fs_segment(".") == "uncategorized"


def test_safe_fs_segment_blocks_path_traversal():
    assert _safe_fs_segment("../etc") == "_etc"
    assert _safe_fs_segment("a/b\\c:d") == "a_b_c_d"
