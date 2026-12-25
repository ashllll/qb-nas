"""
测试配置派生对象
"""

import io
import stat
import sys
import os

import pytest
from dotenv import dotenv_values
from pydantic import ValidationError

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from magnet_harvester.config import ConfigPersistError, CrawlerConfig, Settings, read_secret


@pytest.mark.parametrize("backend", ["sqlite", "memory"])
def test_store_backend_accepts_supported_values(backend):
    assert Settings(STORE_BACKEND=backend).STORE_BACKEND == backend


@pytest.mark.parametrize("backend", ["sqlite3", "SQLite", " sqlite", "sqlite ", ""])
def test_store_backend_rejects_unknown_values(backend):
    with pytest.raises(ValidationError) as excinfo:
        Settings(STORE_BACKEND=backend)

    message = str(excinfo.value)
    assert "STORE_BACKEND" in message
    assert "sqlite" in message and "memory" in message


def test_store_backend_from_env_file_rejects_unknown_value(tmp_path):
    """启动时真正读的是 .env，不是构造参数；非法值必须在这里就 abort。"""
    env_file = tmp_path / ".env"
    env_file.write_text("STORE_BACKEND=postgres\n", encoding="utf-8")

    with pytest.raises(ValidationError) as excinfo:
        Settings(_env_file=env_file)

    assert "STORE_BACKEND" in str(excinfo.value)


def test_crawler_allowed_resolutions_parse_csv():
    cfg = Settings(CRAWLER_ALLOWED_RESOLUTIONS="1080p, 2160p, 4k, uhd")

    assert cfg.crawler.allowed_resolutions == ("1080p", "2160p", "4k", "uhd")


def test_crawler_allowed_resolutions_defaults_to_4k_even_when_empty():
    """默认只收 4K；空值（旧部署）也回落到 4K，不能退回全收。"""
    assert Settings(CRAWLER_ALLOWED_RESOLUTIONS="").crawler.allowed_resolutions == (
        "2160p",
        "4k",
        "uhd",
    )
    assert Settings().crawler.allowed_resolutions == ("2160p", "4k", "uhd")


def test_default_crawler_per_host_concurrency_is_tuned_for_detail_pages():
    cfg = Settings()

    assert cfg.CRAWLER_PER_HOST_CONCURRENCY == 4
    assert cfg.crawler.per_host_concurrency == 4


def test_default_crawler_uses_scrapling_speed_optimizations():
    cfg = Settings()

    assert cfg.CRAWLER_DISABLE_RESOURCES is True
    assert cfg.CRAWLER_HTTP_FIRST is True
    assert cfg.crawler.http_first is True
    assert cfg.crawler.disable_resources is True


def test_default_crawler_detail_link_limit_keeps_large_result_sets():
    cfg = Settings()

    assert cfg.CRAWLER_MAX_DETAIL_LINKS == 200
    assert cfg.crawler.max_detail_links == 200


def test_crawler_config_normalizes_unsafe_boundaries():
    config = CrawlerConfig(
        timeout=0,
        max_depth=0,
        per_host_concurrency=0,
        max_detail_links=-1,
        delay_before_return_html=-1,
        scroll_delay=-1,
        max_scroll_steps=-1,
        max_retries=-1,
        wait_until="typo",
    )

    assert config.timeout == 1
    assert config.max_depth == 1
    assert config.per_host_concurrency == 1
    assert config.per_host_concurrency == 1
    assert config.max_detail_links == 0
    assert config.delay_before_return_html == 0
    assert config.scroll_delay == 0
    assert config.max_scroll_steps == 0
    assert config.max_retries == 0
    assert config.wait_until == "load"


def test_persist_aria2_config_updates_env_without_dropping_other_values(tmp_path):
    env_path = tmp_path / ".env"
    env_path.write_text(
        "# existing config\nARIA2_RPC_URL=http://old.example:6800/jsonrpc\nLOG_LEVEL=DEBUG\n",
        encoding="utf-8",
    )
    cfg = Settings(_env_file=env_path)

    cfg.persist_aria2_config(
        cfg.build_aria2_config(
            rpc_url="http://new.example:6800",
            secret='pa"ss word',
            save_path="/vol3/1000/Download",
        )
    )

    text = env_path.read_text(encoding="utf-8")
    parsed = dotenv_values(env_path, encoding="utf-8", interpolate=False)
    assert "# existing config" in text
    assert parsed["ARIA2_RPC_URL"] == "http://new.example:6800/jsonrpc"
    assert parsed["ARIA2_SECRET"] == 'pa"ss word'
    assert parsed["ARIA2_SAVE_PATH"] == "/vol3/1000/Download"
    assert parsed["LOG_LEVEL"] == "DEBUG"
    assert "old.example" not in text


@pytest.mark.parametrize(
    "secret",
    [
        "pa$ss",
        "pa${HOME}ss",
        "pa$$word",
        "  leading and trailing  ",
        'pa"ss word',
        "back\\slash",
    ],
)
def test_aria2_secret_round_trips_through_env_file(tmp_path, secret):
    """界面保存后重启读回的密钥必须逐字符相等：$ / ${HOME} / 首尾空格都不许被改写。"""
    env_path = tmp_path / ".env"
    env_path.write_text("ARIA2_RPC_URL=http://old.example:6800/jsonrpc\n", encoding="utf-8")
    cfg = Settings(_env_file=env_path)

    cfg.persist_aria2_config(cfg.build_aria2_config(secret=secret))
    reloaded = Settings(_env_file=env_path)

    assert read_secret(reloaded.ARIA2_SECRET) == secret
    assert reloaded.build_aria2_config().secret == secret


def test_build_aria2_config_keeps_secret_verbatim():
    """首尾空格属于密钥本身，不能 .strip()。"""
    built = Settings(_env_file=None).build_aria2_config(
        rpc_url="http://nas:6800", secret="  padded  "
    )

    assert built.secret == "  padded  "


def test_format_env_value_is_read_back_verbatim():
    """写出的值只用 dotenv 认识的转义，不靠 `$` 反斜杠这种不存在的语法。"""
    value = 'pa$ss ${HOME} "q" back\\slash 尾 '

    rendered = Settings._format_env_value(value)

    assert "\\$" not in rendered
    with io.StringIO(f"A={rendered}\n") as stream:
        assert dotenv_values(stream=stream, interpolate=False)["A"] == value


def test_check_disk_space_reports_configured_path(monkeypatch, tmp_path):
    import magnet_harvester.config as config_module

    class FakeDiskUsage:
        total = 100 * 1024**3
        used = 80 * 1024**3
        free = 20 * 1024**3

    calls = []

    def fake_disk_usage(path):
        calls.append(path)
        return FakeDiskUsage()

    monkeypatch.setattr(config_module.shutil, "disk_usage", fake_disk_usage)

    cfg = Settings(FS_BASE_PATH=str(tmp_path), MIN_DISK_SPACE_GB=25.0)

    assert cfg.check_disk_space() == {
        "path": str(tmp_path),
        "total_gb": 100.0,
        "used_gb": 80.0,
        "free_gb": 20.0,
        "min_free_gb": 25.0,
        "low_space": True,
    }
    assert calls == [str(tmp_path)]


def test_allow_fake_ip_config_wires_to_crawler():
    """CRAWLER_ALLOW_FAKE_IP=True 应传播到 CrawlerConfig 和 MagnetCrawler。"""
    from magnet_harvester.crawler import MagnetCrawler

    cfg = Settings(CRAWLER_ALLOW_FAKE_IP=True)
    assert cfg.CRAWLER_ALLOW_FAKE_IP is True
    assert cfg.crawler.allow_fake_ip is True

    crawler = MagnetCrawler(config=cfg.crawler)
    assert crawler._target_admission._allow_fake_ip is True

    # 默认关闭（显式传参，避免被 .env / 环境变量干扰）
    default_cfg = Settings(CRAWLER_ALLOW_FAKE_IP=False)
    assert default_cfg.CRAWLER_ALLOW_FAKE_IP is False
    assert default_cfg.crawler.allow_fake_ip is False


def test_aria2_keys_in_config_file_win_over_process_env(tmp_path, monkeypatch):
    """唯一事实源：文件里的桥接配置压过进程环境。

    容器若用 compose 的 env_file / -e 注入 ARIA2_*，pydantic 默认
    「环境 > 文件」会让界面刚写入的值在重启时被旧值盖回去。这条测试锁住反过来的优先级。
    """
    env_path = tmp_path / ".env"
    env_path.write_text(
        'ARIA2_RPC_URL="http://from-file:8085/jsonrpc"\nARIA2_SECRET="file-secret"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("ARIA2_RPC_URL", "http://from-process-env:8080/jsonrpc")
    monkeypatch.setenv("ARIA2_SECRET", "env-secret")

    cfg = Settings(_env_file=str(env_path))

    assert cfg.ARIA2_RPC_URL == "http://from-file:8085/jsonrpc"
    assert read_secret(cfg.ARIA2_SECRET) == "file-secret"


def test_aria2_keys_fall_back_to_process_env_when_file_has_none(tmp_path, monkeypatch):
    """文件里没有这个键时，环境变量仍然有效（迁移期/首次启动）。"""
    env_path = tmp_path / ".env"
    env_path.write_text("LOG_LEVEL=INFO\n", encoding="utf-8")
    monkeypatch.setenv("ARIA2_RPC_URL", "http://from-process-env:8080/jsonrpc")

    cfg = Settings(_env_file=str(env_path))

    assert cfg.ARIA2_RPC_URL == "http://from-process-env:8080/jsonrpc"


def test_deployment_keys_stay_pinned_by_process_env(tmp_path, monkeypatch):
    """部署键由 compose 钉死：.env 里写错端口不会让端口映射对不上。"""
    env_path = tmp_path / ".env"
    env_path.write_text(
        "SERVICE_HOST=127.0.0.1\nSERVICE_PORT=9999\nSTORE_DB_PATH=/tmp/wrong.db\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("SERVICE_HOST", "0.0.0.0")
    monkeypatch.setenv("SERVICE_PORT", "8899")
    monkeypatch.setenv("STORE_DB_PATH", "/data/magnet_items.db")

    cfg = Settings(_env_file=str(env_path))

    assert cfg.SERVICE_HOST == "0.0.0.0"
    assert cfg.SERVICE_PORT == 8899
    assert cfg.STORE_DB_PATH == "/data/magnet_items.db"


def test_persist_aria2_config_keeps_file_private_and_leaves_no_residue(tmp_path):
    """界面保存后文件仍是 600，临时文件不残留（旧实现 rename 出来是 644）。"""
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    env_path = config_dir / ".env"
    env_path.write_text("API_KEY=secret-key\n", encoding="utf-8")
    env_path.chmod(0o600)
    cfg = Settings(_env_file=str(env_path))

    cfg.persist_aria2_config(
        cfg.build_aria2_config(
            rpc_url="http://nas:6800", secret="rpc-secret", save_path="/vol3/1000/Download"
        )
    )

    if sys.platform != "win32":
        assert stat.S_IMODE(env_path.stat().st_mode) == 0o600
    assert list(config_dir.glob("*.tmp")) == []
    text = env_path.read_text(encoding="utf-8")
    parsed = dotenv_values(env_path, encoding="utf-8", interpolate=False)
    assert "API_KEY=secret-key" in text
    assert parsed["ARIA2_RPC_URL"] == "http://nas:6800/jsonrpc"
    assert parsed["ARIA2_SECRET"] == "rpc-secret"
    assert parsed["ARIA2_SAVE_PATH"] == "/vol3/1000/Download"


@pytest.mark.skipif(
    sys.platform == "win32" or getattr(os, "geteuid", lambda: 1)() == 0,
    reason="root 或 Windows 不受 POSIX 目录权限限制",
)
def test_persist_aria2_config_error_names_path_uid_and_directory_mode(tmp_path):
    """写不进去时，错误里带路径/uid/目录权限——不用再猜 Permission denied 出在哪一层。"""
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    env_path = config_dir / ".env"
    env_path.write_text("ARIA2_RPC_URL=http://old:6800/jsonrpc\n", encoding="utf-8")
    env_path.chmod(0o600)
    cfg = Settings(_env_file=str(env_path))

    config_dir.chmod(0o500)
    try:
        with pytest.raises(ConfigPersistError) as excinfo:
            cfg.persist_aria2_config(cfg.build_aria2_config(secret="rpc-secret"))
    finally:
        config_dir.chmod(0o700)

    message = str(excinfo.value)
    assert str(env_path) in message
    assert f"uid={os.getuid()}" in message
    assert "目录" in message


def test_config_source_report_points_at_file_without_leaking_values(tmp_path):
    """启动自检报告：指出读的是哪个文件、每个键来自哪里，但不含任何密钥值。"""
    env_path = tmp_path / ".env"
    env_path.write_text(
        'ARIA2_RPC_URL="http://file:8085/jsonrpc"\nARIA2_SECRET="sup3r-secret"\n',
        encoding="utf-8",
    )
    cfg = Settings(_env_file=str(env_path))

    report = cfg.describe_config_source()

    assert report["file"] == str(env_path)
    assert report["sources"]["ARIA2_SECRET"] == "file"
    assert report["sources"]["ARIA2_RPC_URL"] == "file"
    assert "sup3r-secret" not in repr(report)


if __name__ == "__main__":
    test_crawler_allowed_resolutions_parse_csv()
    test_crawler_allowed_resolutions_defaults_to_4k_even_when_empty()
    test_default_crawler_per_host_concurrency_is_tuned_for_detail_pages()
    test_default_crawler_detail_link_limit_keeps_large_result_sets()
    print("=== config tests passed! ===")
