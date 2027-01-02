from __future__ import annotations

import logging
import os
import ipaddress
import re
import shutil
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Literal, Optional
from urllib.parse import urlsplit, urlunsplit

from dotenv import dotenv_values
from pydantic import SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings
from pydantic_settings.sources import DotEnvSettingsSource

from magnet_harvester.utils.atomic_io import atomic_update_env_file

log = logging.getLogger(__name__)


def read_secret(value: str | SecretStr | None) -> str:
    """统一读取 SecretStr 或明文 str（兼容测试 monkeypatch），严禁对 SecretStr 调 str()。"""
    if value is None:
        return ""
    if isinstance(value, SecretStr):
        return value.get_secret_value()
    return str(value)


# ── 配置事实源与优先级 ──────────────────────────────────────────────────────
# 部署形态只有一份配置文件：容器内的 ENV_FILE（compose 把 config/ 目录挂到
# /config，指针是 /config/.env）。界面「保存并测试」写它，install.sh 写它，
# 容器启动读它——同一个文件。
#
# 优先级（唯一的约定，行为由 tests/test_config.py 锁住）：
#   · FILE_AUTHORITATIVE_KEYS：文件 > 进程环境 > 内置默认。
#     这几个键界面可写；pydantic 默认是「环境 > 文件」，只要 compose 用
#     env_file / -e 注入同名变量，界面刚写进文件的值就会在重启时被旧值盖回
#     （「界面改了没用、重启回滚」的机制）。文件优先把这条路堵死。
#   · DEPLOYMENT_PINNED_KEYS：进程环境 > 文件 > 默认。容器监听地址、端口、
#     数据库路径由 compose 钉死，避免 .env 与端口映射对不上。
#   · 其余键：文件 > 环境 > 默认（文件名就是事实源，方便手改）。
FILE_AUTHORITATIVE_KEYS: frozenset[str] = frozenset(
    {
        "ARIA2_RPC_URL",
        "ARIA2_SECRET",
        "ARIA2_SAVE_PATH",
    }
)
DEPLOYMENT_PINNED_KEYS: frozenset[str] = frozenset(
    {"SERVICE_HOST", "SERVICE_PORT", "STORE_DB_PATH"}
)

# 容器内运行身份（部署约定）：compose 以 1000:1001 跑，/vol3 上的 config/ 与
# data/ 也归这个用户。对不上时界面保存会 Permission denied，启动日志会点名。
EXPECTED_UID = 1000
EXPECTED_GID = 1001

_IN_CONTAINER = Path("/.dockerenv").exists()


class ConfigPersistError(OSError):
    """配置文件写不进去，带上定位信息（路径、errno、uid/gid、目录权限）。

    routes.py 捕获后回 500，并把 str(exc) 记进日志；带这些字段，
    用户/运维不必再猜「Permission denied」是哪一层、哪个用户造成的。
    """


# ── 子配置 ──────────────────────────────


@dataclass
class CrawlerConfig:
    timeout: int = 30
    max_depth: int = 2
    max_detail_links: int = 200
    headless: bool = True
    http_first: bool = True
    disable_resources: bool = True
    # 4K-only：只收标题带这些标识的条目；显式传空元组可关闭过滤（仅代码级）。
    allowed_resolutions: tuple[str, ...] = ("2160p", "4k", "uhd")
    wait_until: str = "load"
    delay_before_return_html: float = 1.0
    scan_full_page: bool = True
    scroll_delay: float = 0.2
    max_scroll_steps: int = 8
    process_iframes: bool = True
    flatten_shadow_dom: bool = True
    remove_overlay_elements: bool = True
    remove_consent_popups: bool = True
    # — v0.9.0 新增 —
    max_retries: int = 1
    # — HTTP 优先取页（v3.1） —
    browser_fallback: bool = True
    http_impersonate: str = "chrome"
    retry_backoff: float = 0.4
    per_host_min_interval: float = 0.15
    per_host_concurrency: int = 4
    browser_max_pages: int = 2
    # mihomo/Clash fake-IP (198.18.0.0/15) 放行开关，开启后 SSRF 检查豁免该网段
    allow_fake_ip: bool = False
    # 可选受控 SSRF 出口代理（如 Stripe smokescreen：http://smokescreen:4750）
    egress_proxy: str = ""

    def __post_init__(self) -> None:
        self.timeout = max(1, int(self.timeout))
        self.max_depth = max(1, int(self.max_depth))
        self.max_detail_links = max(0, int(self.max_detail_links))
        self.delay_before_return_html = max(0.0, float(self.delay_before_return_html))
        self.scroll_delay = max(0.0, float(self.scroll_delay))
        self.max_scroll_steps = max(0, int(self.max_scroll_steps))
        self.max_retries = max(0, int(self.max_retries))
        self.retry_backoff = max(0.0, float(self.retry_backoff))
        self.per_host_min_interval = max(0.0, float(self.per_host_min_interval))
        self.per_host_concurrency = max(1, int(self.per_host_concurrency))
        self.browser_max_pages = max(1, int(self.browser_max_pages))
        if self.wait_until not in {"load", "networkidle"}:
            self.wait_until = "load"


@dataclass
class Aria2Config:
    rpc_url: str = ""
    secret: str = field(default="", repr=False)
    save_path: str = ""
    state_db_path: str = "data/magnet_items.db"

    def validate(self) -> None:
        """只接受带密钥的桥接端点；报错不回显可能含凭据的输入。"""
        try:
            url = urlsplit(self.rpc_url.strip())
            port = url.port
            invalid = (
                url.scheme not in {"http", "https"}
                or not url.hostname
                or url.username is not None
                or url.password is not None
                or url.query
                or url.fragment
                or port == 0
                or any(char.isspace() or ord(char) < 32 for char in self.rpc_url.strip())
            )
        except ValueError:
            invalid = True
        if invalid:
            raise ValueError(
                "RPC 地址必须是有效的 http(s)://主机:端口/jsonrpc，不能包含账号、查询或片段"
            )
        if not self.secret.strip() or any(ord(char) < 32 for char in self.secret):
            raise ValueError("RPC 密钥不能为空或包含控制字符")
        path = self.save_path.strip()
        if path and (
            not re.match(r"^/vol[1-9]\d*/", path)
            or any(part in {".", ".."} for part in path.split("/"))
            or "\\" in path
            or any(ord(char) < 32 for char in path)
        ):
            raise ValueError("保存目录必须是 NAS 的 /volN/ 绝对路径，不能包含路径跳转")
        host = url.hostname.lower()
        authority = f"[{host}]" if ":" in host else host
        if port is not None and port != {"http": 80, "https": 443}[url.scheme]:
            authority += f":{port}"
        self.rpc_url = urlunsplit(
            (url.scheme, authority, url.path.rstrip("/") or "/jsonrpc", "", "")
        )
        self.save_path = path


# ── 主配置 ──────────────────────────────


StoreBackend = Literal["sqlite", "memory"]


class _LiteralEnvFileSource(DotEnvSettingsSource):
    """读 .env 时关闭 `${VAR}` 展开：配置值（尤其密码）必须逐字符原样读回。

    dotenv 没有关掉 interpolation 的「转义写法」，写 `$` 只能靠读侧别展开。
    """

    def _read_env_file(self, file_path: Path) -> dict[str, str | None]:
        values = dotenv_values(
            file_path, encoding=self.env_file_encoding or "utf8", interpolate=False
        )
        if self.env_ignore_empty:
            values = {key: value for key, value in values.items() if value != ""}
        if not self.case_sensitive:
            values = {key.lower(): value for key, value in values.items()}
        return values


class Settings(BaseSettings):
    ARIA2_RPC_URL: str = ""
    ARIA2_SECRET: SecretStr = SecretStr("")
    ARIA2_SAVE_PATH: str = ""
    ARIA2_SYNC_INTERVAL: float = 2.0
    TRACKER_AUTO_UPDATE: bool = True

    SERVICE_HOST: str = "127.0.0.1"
    SERVICE_PORT: int = 8899

    CRAWLER_TIMEOUT: int = 30
    CRAWLER_MAX_DEPTH: int = 2
    CRAWLER_MAX_DETAIL_LINKS: int = 200
    CRAWLER_HEADLESS: bool = True
    CRAWLER_HTTP_FIRST: bool = True
    CRAWLER_DISABLE_RESOURCES: bool = True
    # 4K-only；空值也回落到 2160p,4k,uhd（兼容旧部署留下的空行）
    CRAWLER_ALLOWED_RESOLUTIONS: str = "2160p,4k,uhd"
    CRAWLER_WAIT_UNTIL: str = "load"
    CRAWLER_DELAY_BEFORE_HTML: float = 1.0
    CRAWLER_SCAN_FULL_PAGE: bool = True
    CRAWLER_SCROLL_DELAY: float = 0.2
    CRAWLER_MAX_SCROLL_STEPS: int = 8
    CRAWLER_PROCESS_IFRAMES: bool = True
    CRAWLER_FLATTEN_SHADOW_DOM: bool = True
    CRAWLER_REMOVE_OVERLAYS: bool = True
    CRAWLER_REMOVE_CONSENT_POPUPS: bool = True
    CRAWLER_MAX_RETRIES: int = 1
    CRAWLER_RETRY_BACKOFF: float = 0.4
    CRAWLER_BROWSER_FALLBACK: bool = True
    CRAWLER_HTTP_IMPERSONATE: str = "chrome"
    CRAWLER_PER_HOST_MIN_INTERVAL: float = 0.15
    CRAWLER_PER_HOST_CONCURRENCY: int = 4
    CRAWLER_BROWSER_MAX_PAGES: int = 2
    CRAWLER_ALLOW_FAKE_IP: bool = False  # mihomo/Clash fake-IP(198.18.0.0/15) SSRF 豁免
    CRAWLER_EGRESS_PROXY: str = ""  # 可选 SSRF 出口代理（如 Stripe smokescreen）

    FS_BASE_PATH: str = ""  # 脚本可创建目录的真实路径（如 Z:\downloads），为空则跳过 mkdir

    MIN_DISK_SPACE_GB: float = 10.0

    # ── 日志 ──
    LOG_LEVEL: str = "INFO"
    LOG_FILE: str = ""  # 留空仅控制台输出；填写路径则同时输出到滚动文件

    # ── 存储 ──
    # 采集中心默认持久化：重启后资源库、抓取任务、上报幂等记录都还在
    STORE_BACKEND: StoreBackend = "sqlite"  # 只接受 "sqlite" 或 "memory"
    STORE_DB_PATH: str = "data/magnet_items.db"

    # 采集任务：同时最多跑几个网址、被打断后最多自动重试几次
    INGEST_JOB_CONCURRENCY: int = 2
    INGEST_JOB_MAX_ATTEMPTS: int = 2

    API_KEY: SecretStr = SecretStr("")  # 程序通道（Mac 代理等）的 X-API-Key；浏览器永远不保存它
    ALLOW_INSECURE_WRITE_API: bool = False
    # 授权模型（N23）：trusted = 局域网内页面直接读写（默认，升级即用）；
    # strict = 写接口必须带正确 X-API-Key（给未来暴露到局域网之外的部署）。
    # 两种模式都校验 Host / Origin / Sec-Fetch-Site，见 utils/auth.py。
    AUTH_MODE: str = "trusted"
    # 额外允许的 Host（逗号分隔，例如 nas.example.com）。IP、localhost、
    # 单标签主机名与 *.local 默认已允许；反向代理/域名访问时把域名填在这里。
    TRUSTED_HOSTS: str = ""
    # 反向代理信任内网 IP/网段（逗号分隔，例如 127.0.0.1,172.17.0.1,172.16.0.0/12；禁止 * 或公网地址）；
    # 留空则禁用代理头解析，防止直连暴露时 X-Forwarded-Proto/For 被伪造。
    TRUSTED_PROXY_IPS: str = ""
    CORS_ALLOWED_ORIGINS: str = ""  # 为空则禁用 CORS（只允许同域），逗号分隔多个域名

    SITE_COOKIES: SecretStr = SecretStr("{}")  # JSON: {"domain": "cookie1=val1; cookie2=val2"}

    # 配置文件的指针（不是配置值本身）：容器内由 compose 指定 ENV_FILE=/config/.env，
    # 本地开发默认仓库根的 .env。除这一个指针外，compose 不再向进程环境注入任何配置键。
    model_config = {
        "env_file": os.environ.get("ENV_FILE")
        or str(Path(__file__).resolve().parent.parent / ".env"),
        "env_file_encoding": "utf-8",
        "extra": "ignore",
    }

    @model_validator(mode="before")
    @classmethod
    def _warn_unknown_keys(cls, data: object) -> object:
        """忽略未知配置键但只告警键名（绝不打印值），防止拼写错误静默失效。"""
        if isinstance(data, dict):
            known = {name.lower() for name in cls.model_fields}
            unknown = sorted(str(k) for k in data if str(k).lower() not in known)
            if unknown:
                log.warning("配置中存在未识别的键（已忽略）：%s", ", ".join(unknown))
        return data

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls,
        init_settings,
        env_settings,
        dotenv_settings,
        file_secret_settings,
    ):
        """合并进程环境与配置文件，落实上面那套优先级。

        pydantic-settings 默认把环境排在文件前面；这里把「界面可写键」翻过来，
        并让部署键继续由环境（compose）钉死。合并后的来源仍排在 init 参数之后，
        所以显式传参（测试、CLI）依旧最高优先级。
        """

        def merged_source() -> dict[str, object]:
            env_values = dict(env_settings() or {})
            file_values = dict(file_settings() or {})
            merged: dict[str, object] = dict(env_values)
            for raw_key, value in file_values.items():
                key = raw_key.upper()
                if key in DEPLOYMENT_PINNED_KEYS:
                    merged.setdefault(key, value)  # 环境优先，文件只补缺
                else:
                    merged[key] = value  # 文件优先（含界面可写键）
            return merged

        # 只换读法（不展开 ${VAR}），file/encoding 沿用 pydantic 已解析的 _env_file
        file_settings = _LiteralEnvFileSource(
            settings_cls,
            env_file=dotenv_settings.env_file,
            env_file_encoding=dotenv_settings.env_file_encoding,
        )

        return (init_settings, merged_source, file_secret_settings)

    def __init__(self, **kwargs):
        # 记住显式传入的 _env_file（测试/CLI 用），写盘时也要写回同一份文件
        env_file_override = kwargs.get("_env_file")
        super().__init__(**kwargs)
        self._env_file_override = str(env_file_override) if env_file_override else None
        self._crawler_config: Optional[CrawlerConfig] = None

    # ── 配置事实源自检（启动日志 + 证据） ──────────────────────────────

    @property
    def config_file(self) -> Path:
        """当前生效的配置文件（容器内 /config/.env）。"""
        configured = (
            getattr(self, "_env_file_override", None) or self.model_config.get("env_file") or ".env"
        )
        return Path(str(configured)).expanduser()

    def describe_config_source(self) -> dict[str, object]:
        """配置事实源的可核对快照——不含任何密钥值，可以安全写进日志/报告。"""
        path = self.config_file
        app_root = Path(__file__).resolve().parent.parent
        file_values = self._read_env_file(path)
        uid = os.getuid() if hasattr(os, "getuid") else -1
        gid = os.getgid() if hasattr(os, "getgid") else -1
        sources = {}
        for key in sorted(FILE_AUTHORITATIVE_KEYS):
            if key in file_values:
                sources[key] = "file"
            elif key in os.environ:
                sources[key] = "env"
            else:
                sources[key] = "default"
        try:
            # tmp+rename 需要目录可写；文件不存在时看目录
            writable = os.access(path if path.exists() else path.parent, os.W_OK)
        except OSError:
            writable = False
        try:
            in_code_layer = path.resolve().is_relative_to(app_root)
        except OSError:
            in_code_layer = False
        try:
            offset = datetime.now().astimezone().utcoffset()
            tz_offset = int(offset.total_seconds()) if offset else 0
        except Exception:  # 诊断不能反过来把启动弄挂
            tz_offset = 0
        return {
            "file": str(path),
            "exists": path.exists(),
            "writable": writable,
            "uid": uid,
            "gid": gid,
            "in_code_layer": in_code_layer,
            "sources": sources,
            "tz_offset_seconds": tz_offset,
        }

    def log_config_source(self) -> dict[str, object]:
        """把「这份进程到底在读哪个文件、哪个键来自哪里」打进启动日志。

        这一行是 ②③ 的现场证据：重建/重启后看一眼 docker logs 就知道配置
        是不是还落在同一份挂载文件上，以及有没有进程环境在抢优先级。
        """
        info = self.describe_config_source()
        log.info(
            "配置事实源 %s（存在=%s 可写=%s uid=%s gid=%s 来源=%s）",
            info["file"],
            "是" if info["exists"] else "否",
            "是" if info["writable"] else "否",
            info["uid"],
            info["gid"],
            ",".join(f"{k}={v}" for k, v in info["sources"].items()),
        )
        if info["in_code_layer"]:
            log.warning(
                "配置文件在代码目录（镜像层）里：重建镜像即丢。请把 ENV_FILE 指到挂载卷（/config/.env）。"
            )
        if not info["writable"]:
            log.warning(
                "配置文件不可写：界面「保存并测试」会失败。%s 要归容器运行用户 uid=%s gid=%s（目录 700）。",
                info["file"],
                EXPECTED_UID,
                EXPECTED_GID,
            )
        if _IN_CONTAINER and info["uid"] != EXPECTED_UID:
            log.warning(
                "容器内运行身份 uid=%s 与部署约定 uid=%s 不一致：/config、/data 上写盘会 Permission denied。",
                info["uid"],
                EXPECTED_UID,
            )
        from_env = [key for key, source in info["sources"].items() if source == "env"]
        if from_env:
            log.info(
                "%s 目前由进程环境提供（配置文件里没有）。界面保存后会写进文件，此后文件永远优先。",
                ",".join(from_env),
            )
        if info["tz_offset_seconds"] != 0:
            log.warning(
                "容器 TZ 偏移 %+d 秒：数据时间戳必须是 UTC-aware（约定 §1）。"
                "naive-local 时间会随 TZ 漂移，部署默认把 TZ 钉成 UTC。",
                info["tz_offset_seconds"],
            )
        return info

    @classmethod
    def _read_env_file(cls, path: Path) -> dict[str, str]:
        """用 python-dotenv 逐字解析 .env（关闭 ${VAR} 展开），确保与写盘语义 100% 一致。"""
        if not path.exists():
            return {}
        try:
            raw = dotenv_values(path, encoding="utf-8", interpolate=False)
        except (OSError, UnicodeDecodeError):
            return {}
        return {k: v for k, v in raw.items() if v is not None}

    @property
    def aria2(self) -> Aria2Config:
        return Aria2Config(
            rpc_url=self.ARIA2_RPC_URL,
            secret=read_secret(self.ARIA2_SECRET),
            save_path=self.ARIA2_SAVE_PATH,
            state_db_path=self.STORE_DB_PATH,
        )

    def build_aria2_config(
        self,
        rpc_url: str | None = None,
        secret: str | None = None,
        save_path: str | None = None,
    ) -> Aria2Config:
        candidate = Aria2Config(
            rpc_url=self.ARIA2_RPC_URL if rpc_url is None else rpc_url,
            secret=read_secret(self.ARIA2_SECRET) if secret is None else secret,
            save_path=self.ARIA2_SAVE_PATH if save_path is None else save_path,
            state_db_path=self.STORE_DB_PATH,
        )
        candidate.validate()
        return candidate

    def commit_aria2_config(self, config: Aria2Config) -> None:
        self.ARIA2_RPC_URL = config.rpc_url
        self.ARIA2_SECRET = SecretStr(config.secret)
        self.ARIA2_SAVE_PATH = config.save_path

    def persist_aria2_config(self, config: Aria2Config) -> None:
        self._write_env_values(
            self.config_file,
            {
                "ARIA2_RPC_URL": config.rpc_url,
                "ARIA2_SECRET": config.secret,
                "ARIA2_SAVE_PATH": config.save_path,
            },
        )
        log.info("下载中心桥接配置已落盘：%s", self.config_file)

    @property
    def crawler(self) -> CrawlerConfig:
        if self._crawler_config is None:
            self._crawler_config = CrawlerConfig(
                timeout=self.CRAWLER_TIMEOUT,
                max_depth=self.CRAWLER_MAX_DEPTH,
                max_detail_links=self.CRAWLER_MAX_DETAIL_LINKS,
                headless=self.CRAWLER_HEADLESS,
                http_first=self.CRAWLER_HTTP_FIRST,
                disable_resources=self.CRAWLER_DISABLE_RESOURCES,
                allowed_resolutions=self._parse_csv_tuple(
                    self.CRAWLER_ALLOWED_RESOLUTIONS,
                    default=("2160p", "4k", "uhd"),
                ),
                wait_until=self.CRAWLER_WAIT_UNTIL,
                delay_before_return_html=self.CRAWLER_DELAY_BEFORE_HTML,
                scan_full_page=self.CRAWLER_SCAN_FULL_PAGE,
                scroll_delay=self.CRAWLER_SCROLL_DELAY,
                max_scroll_steps=self.CRAWLER_MAX_SCROLL_STEPS,
                process_iframes=self.CRAWLER_PROCESS_IFRAMES,
                flatten_shadow_dom=self.CRAWLER_FLATTEN_SHADOW_DOM,
                remove_overlay_elements=self.CRAWLER_REMOVE_OVERLAYS,
                remove_consent_popups=self.CRAWLER_REMOVE_CONSENT_POPUPS,
                max_retries=self.CRAWLER_MAX_RETRIES,
                retry_backoff=self.CRAWLER_RETRY_BACKOFF,
                browser_fallback=self.CRAWLER_BROWSER_FALLBACK,
                http_impersonate=self.CRAWLER_HTTP_IMPERSONATE,
                per_host_min_interval=self.CRAWLER_PER_HOST_MIN_INTERVAL,
                per_host_concurrency=self.CRAWLER_PER_HOST_CONCURRENCY,
                browser_max_pages=self.CRAWLER_BROWSER_MAX_PAGES,
                allow_fake_ip=self.CRAWLER_ALLOW_FAKE_IP,
                egress_proxy=self.CRAWLER_EGRESS_PROXY.strip(),
            )
        return self._crawler_config

    @field_validator("AUTH_MODE")
    @classmethod
    def _normalize_auth_mode(cls, value: object) -> str:
        """只认 trusted / strict（去空白、转小写）；拼错就启动失败，不悄悄退回信任模式。"""
        normalized = str(value or "").strip().lower()
        if normalized not in {"trusted", "strict"}:
            raise ValueError("AUTH_MODE 只能是 trusted 或 strict")
        return normalized

    @field_validator("TRUSTED_PROXY_IPS")
    @classmethod
    def _validate_trusted_proxy_ips(cls, value: object) -> str:
        """只允许留空或明确的内网/环回反代 IP 与内网 CIDR，硬性拒绝 * / 0.0.0.0/0 / ::/0 / ::ffff:0:0/96 及公网或过渡网段。"""
        raw = str(value or "").strip()
        if not raw:
            return ""
        internal_v4 = (
            ipaddress.ip_network("127.0.0.0/8"),
            ipaddress.ip_network("10.0.0.0/8"),
            ipaddress.ip_network("172.16.0.0/12"),
            ipaddress.ip_network("192.168.0.0/16"),
            ipaddress.ip_network("169.254.0.0/16"),
            ipaddress.ip_network("100.64.0.0/10"),
        )
        internal_v6 = (
            ipaddress.ip_network("::1/128"),
            ipaddress.ip_network("fc00::/7"),
            ipaddress.ip_network("fe80::/10"),
        )
        v4_mapped_v6 = ipaddress.ip_network("::ffff:0:0/96")
        normalized_items: list[str] = []
        for part in raw.split(","):
            token = part.strip()
            if not token:
                continue
            if token == "*":
                raise ValueError(
                    "TRUSTED_PROXY_IPS 禁止使用通配符 '*'（会导致 X-Forwarded-For 最左端伪造）；"
                    "请配置反代的实际内网/环回 IP 或网段（如 127.0.0.1,172.16.0.0/12）"
                )
            has_prefix = "/" in token
            try:
                net = ipaddress.ip_network(token, strict=False)
            except ValueError as exc:
                raise ValueError(f"TRUSTED_PROXY_IPS 包含非法 IP 或网段: {token!r}") from exc
            if net.prefixlen == 0 or net.is_unspecified or net.is_multicast:
                raise ValueError(f"TRUSTED_PROXY_IPS 禁止全网段或未指定/组播网段: {token!r}")
            if isinstance(net, ipaddress.IPv4Network):
                is_internal = any(net.subnet_of(allowed) for allowed in internal_v4)
            elif net.subnet_of(v4_mapped_v6):
                if net.prefixlen <= 96:
                    is_internal = False
                else:
                    mapped_v4_net = ipaddress.IPv4Network(
                        (int(net.network_address) & 0xFFFFFFFF, net.prefixlen - 96),
                        strict=False,
                    )
                    is_internal = any(mapped_v4_net.subnet_of(allowed) for allowed in internal_v4)
            else:
                is_internal = any(net.subnet_of(allowed) for allowed in internal_v6)
            if not is_internal:
                raise ValueError(
                    f"TRUSTED_PROXY_IPS 仅允许环回或内网反代地址/网段，拒绝公网或过渡网段: {token!r}"
                )
            normalized_items.append(str(net) if has_prefix else str(net.network_address))
        return ",".join(normalized_items)

    def validate_security_posture(self) -> None:
        """启动自检：先报配置事实源，再拒绝无鉴权的对外写接口。

        N23 起默认是 trusted（局域网内写接口直接放行）：这是用户定下的部署口径，
        不再因「有非 loopback 监听 + 无 API_KEY」拒绝启动；但必须把信任边界喊清楚，
        让部署的人知道写接口是靠 Host/Origin 防护 + 端口绑定圈住的。
        strict 模式保持原来的保守逻辑：非 loopback 且没有 API_KEY 时拒绝启动。
        """
        self.log_config_source()
        host = self.SERVICE_HOST.strip().lower()
        loopback = host == "localhost"
        if not loopback:
            try:
                loopback = ipaddress.ip_address(host).is_loopback
            except ValueError:
                loopback = False

        api_key_plain = read_secret(self.API_KEY).strip()
        if self.AUTH_MODE == "trusted":
            if not loopback and not api_key_plain:
                log.warning(
                    "AUTH_MODE=trusted：写接口在局域网内直接放行（无 API_KEY）。"
                    "信任边界是端口绑定范围 + Host/Origin/Sec-Fetch-Site 校验；"
                    "要暴露到局域网之外，请设 AUTH_MODE=strict 并配置 API_KEY 与 TRUSTED_HOSTS。"
                )
            return

        if not api_key_plain and not self.ALLOW_INSECURE_WRITE_API:
            log.warning(
                "AUTH_MODE=strict 且未配置 API_KEY：所有写接口返回 401（fail-closed）。"
                "请在 config/.env 配置 API_KEY；仅本地开发可临时设 ALLOW_INSECURE_WRITE_API=true。"
            )
        if loopback or api_key_plain or self.ALLOW_INSECURE_WRITE_API:
            return
        raise RuntimeError(
            "Refusing to expose unauthenticated write endpoints on a non-loopback address. "
            "Configure API_KEY or set ALLOW_INSECURE_WRITE_API=true for deliberate development use."
        )

    def check_disk_space(self) -> dict[str, object]:
        """Return disk usage for the configured download filesystem path."""
        path = self.FS_BASE_PATH.strip() or "."
        try:
            usage = shutil.disk_usage(path)
        except OSError as exc:
            log.warning("磁盘空间检查失败: %s", exc)
            return {
                "path": path,
                "error": str(exc),
                "min_free_gb": self.MIN_DISK_SPACE_GB,
                "low_space": False,
            }

        free_gb = self._bytes_to_gb(usage.free)
        return {
            "path": path,
            "total_gb": self._bytes_to_gb(usage.total),
            "used_gb": self._bytes_to_gb(usage.used),
            "free_gb": free_gb,
            "min_free_gb": self.MIN_DISK_SPACE_GB,
            "low_space": free_gb < self.MIN_DISK_SPACE_GB,
        }

    @staticmethod
    def _parse_csv_tuple(
        value: str, *, default: tuple[str, ...] = ("2160p", "4k", "uhd")
    ) -> tuple[str, ...]:
        values = tuple(item.strip() for item in value.split(",") if item.strip())
        return values or default

    @staticmethod
    def _bytes_to_gb(value: int) -> float:
        return round(value / 1024**3, 2)

    @classmethod
    def _write_env_values(cls, path: Path, updates: dict[str, str]) -> None:
        try:
            atomic_update_env_file(path, updates, mode=0o600)
        except OSError as exc:
            raise ConfigPersistError(
                cls._persist_hint(path, exc.strerror or "写入失败", exc)
            ) from exc

    @staticmethod
    def _persist_hint(path: Path, reason: str, exc: OSError | None = None) -> str:
        uid = os.getuid() if hasattr(os, "getuid") else "?"
        gid = os.getgid() if hasattr(os, "getgid") else "?"
        parent = path.parent
        try:
            mode = oct(parent.stat().st_mode & 0o7777)
        except OSError:
            mode = "目录不存在"
        errno_text = f"，errno={exc.errno}" if exc is not None and exc.errno else ""
        return (
            f"{reason}：{path}{errno_text}。当前进程 uid={uid} gid={gid}，"
            f"目录 {parent} 权限 {mode}。部署要求：该目录对容器内 uid={EXPECTED_UID} "
            f"gid={EXPECTED_GID} 可写（compose 把 config/ 目录挂到 /config，权限 700）。"
        )

    @staticmethod
    def _format_env_value(value: str) -> str:
        # 只用 python-dotenv 双引号转义表认识的序列（\\ \" \n \r \t）；
        # `$` 原样写出，读侧由 _LiteralEnvFileSource 关掉 ${VAR} 展开。
        escaped = (
            value.replace("\\", "\\\\")
            .replace("\n", "\\n")
            .replace("\r", "\\r")
            .replace("\t", "\\t")
            .replace('"', '\\"')
        )
        return f'"{escaped}"'


settings = Settings()
