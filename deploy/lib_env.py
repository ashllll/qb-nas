#!/usr/bin/env python3
"""部署脚本纯标准库辅助（无第三方依赖，兼容 fnOS/Debian/macOS 宿主机 Python 3）。

提供三项安全能力：
1. ``render_template``：单遍正则白名单替换 ``@@KEY@@``，彻底免疫 sed/envsubst 的
   ``|`` / ``&`` / ``\\`` / ``$`` / 递归占位符注入。
2. ``parse_dotenv``：与 ``python-dotenv 1.2.3 (interpolate=False)`` 语义对齐的
   轻量解码器（不使用 shlex，正确处理单引号 ``\\'`` 与双引号转义）。
3. ``validate_no_ctrl``：拒绝换行/回车/空字节等控制字符，防止 ``.env`` 换行注入。
"""

from __future__ import annotations

import ipaddress
import json
import re
import sys
from pathlib import Path

_PLACEHOLDER_RE = re.compile(r"@@([A-Z0-9_]+)@@")
_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")

_DOUBLE_ESCAPES = {
    "n": "\n",
    "r": "\r",
    "t": "\t",
    '"': '"',
    "'": "'",
    "\\": "\\",
    "a": "\a",
    "b": "\b",
    "f": "\f",
    "v": "\v",
}


def validate_no_ctrl(value: str, label: str = "value") -> str:
    """拒绝控制字符（含 \\n / \\r / NUL），阻断 .env 与 compose 换行注入。"""
    if _CTRL_RE.search(value):
        raise ValueError(f"{label} 包含非法控制字符或换行符")
    return value


def render_template(
    template_text: str, mapping: dict[str, str], *, escape_dollars: bool = False
) -> str:
    """单遍安全替换白名单 ``@@KEY@@`` 占位符；替换值不会二次展开。

    ``escape_dollars=True`` 供 Compose YAML 使用：仅转义替换值中的 ``$`` → ``$$``，
    避免路径或参数含 ``$`` 被 docker compose 插值误解析，同时不触碰模板原有 ``$$``。
    """
    for key, val in mapping.items():
        validate_no_ctrl(val, key)

    def _replace(match: re.Match[str]) -> str:
        name = match.group(1)
        if name not in mapping:
            return match.group(0)
        val = mapping[name]
        return val.replace("$", "$$") if escape_dollars else val

    return _PLACEHOLDER_RE.sub(_replace, template_text)


_SINGLE_QUOTED_VALUE = re.compile(r"^'((?:\\.|[^'\\])*)'(?:\s*#.*)?$", re.DOTALL)
_DOUBLE_QUOTED_VALUE = re.compile(r'^"((?:\\.|[^"\\])*)"(?:\s*#.*)?$', re.DOTALL)
_SINGLE_QUOTE_ESCAPES = re.compile(r"\\([\\'])")
_DOUBLE_QUOTE_ESCAPES = re.compile(r"\\([\\'\"abfnrtv])")


def decode_dotenv_value(raw: str) -> str:
    """解码单行 .env 等号右侧的值（与 python-dotenv 1.2.x interpolate=False 严格等价）。"""
    s = raw.strip()
    if not s:
        return ""
    if s[0] == "'":
        m = _SINGLE_QUOTED_VALUE.match(s)
        if m:
            return _SINGLE_QUOTE_ESCAPES.sub(lambda mm: mm.group(1), m.group(1))
    elif s[0] == '"':
        m = _DOUBLE_QUOTED_VALUE.match(s)
        if m:
            return _DOUBLE_QUOTE_ESCAPES.sub(lambda mm: _DOUBLE_ESCAPES[mm.group(1)], m.group(1))
    # 未加引号：遇到「空白 + #」视为行尾注释
    comment = re.search(r"\s+#", s)
    if comment:
        s = s[: comment.start()].rstrip()
    return s


def parse_dotenv(text: str) -> dict[str, str]:
    """解析 .env 文本为键值字典（后出现覆盖先出现，与 python-dotenv 一致）。"""
    result: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export ") or line.startswith("export\t"):
            line = line[6:].lstrip()
        if "=" not in line:
            continue
        key, raw_val = line.split("=", 1)
        key = key.strip()
        if not _KEY_RE.match(key):
            continue
        result[key] = decode_dotenv_value(raw_val)
    return result


def list_dotenv_keys(text: str) -> list[str]:
    """按首次出现顺序提取 .env 键名列表（支持 export 前缀，自动去重）。"""
    keys: list[str] = []
    seen: set[str] = set()
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export ") or line.startswith("export\t"):
            line = line[6:].lstrip()
        if "=" not in line:
            continue
        key, _ = line.split("=", 1)
        key = key.strip()
        if not _KEY_RE.match(key) or key in seen:
            continue
        seen.add(key)
        keys.append(key)
    return keys


def sanitize_trusted_proxy_ips(raw: str) -> tuple[str, list[str]]:
    """按服务端 Settings 口径逐项清洗 TRUSTED_PROXY_IPS。

    仅保留明确的内网/环回 IP 或网段，拦截 `*`、`/0`、未指定/组播、公网与过渡网段；
    返回 `(合法条目 CSV, 被剔除的非法/不安全条目列表)`。
    """
    text = str(raw or "").strip()
    if not text:
        return "", []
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
    valid: list[str] = []
    rejected: list[str] = []
    for part in text.split(","):
        token = part.strip()
        if not token:
            continue
        if token == "*":
            rejected.append(token)
            continue
        has_prefix = "/" in token
        try:
            net = ipaddress.ip_network(token, strict=False)
        except ValueError:
            rejected.append(token)
            continue
        if net.prefixlen == 0 or net.is_unspecified or net.is_multicast:
            rejected.append(token)
            continue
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
        if is_internal:
            valid.append(str(net) if has_prefix else str(net.network_address))
        else:
            rejected.append(token)
    return ",".join(valid), rejected


def sanitize_dns_servers(raw: str) -> tuple[list[str], list[str]]:
    """校验并去重容器自定义 DNS 地址列表（逗号或空白分隔）。

    仅接受单播 IPv4/IPv6 字面量，拦截空串、域名、CIDR、未指定地址、组播、链路本地与
    环回地址（Docker 会剔除容器内 127.0.0.0/8 / ::1 并静默回退公网 DNS）。
    """
    validate_no_ctrl(str(raw or ""), "CONTAINER_DNS")
    text = str(raw or "").strip()
    if not text:
        return [], []
    valid: list[str] = []
    rejected: list[str] = []
    seen: set[str] = set()
    for token in re.split(r"[\s,]+", text):
        if not token:
            continue
        if "/" in token or "%" in token:
            rejected.append(token)
            continue
        try:
            addr = ipaddress.ip_address(token)
        except ValueError:
            rejected.append(token)
            continue
        check_addr: ipaddress.IPv4Address | ipaddress.IPv6Address = addr
        if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
            check_addr = addr.ipv4_mapped
        if (
            check_addr.is_unspecified
            or check_addr.is_loopback
            or check_addr.is_multicast
            or check_addr.is_link_local
        ):
            rejected.append(token)
            continue
        norm = str(addr)
        if norm not in seen:
            seen.add(norm)
            valid.append(norm)
    return valid, rejected


def inject_compose_dns(rendered_yaml: str, dns_servers: list[str]) -> str:
    """在已渲染的 Compose YAML ``services.center`` 段按需注入合法的 ``dns:`` 列表。"""
    if not dns_servers:
        return rendered_yaml
    valid, rejected = sanitize_dns_servers(",".join(dns_servers))
    if rejected or not valid:
        bad = ", ".join(rejected) if rejected else "empty"
        raise ValueError(f"CONTAINER_DNS 包含非法或不可用 DNS 地址: {bad}")
    anchor = "\n    ports:\n"
    if anchor not in rendered_yaml:
        raise ValueError("Compose 模板缺少 services.center.ports 锚点，无法注入 dns")
    dns_lines = "\n    dns:\n" + "".join(f'      - "{ip}"\n' for ip in valid)
    return rendered_yaml.replace(anchor, dns_lines + "    ports:\n", 1)


def extract_compose_dns(compose_text: str) -> list[str]:
    """从已有 compose.yaml 提取合法的 ``dns:`` 地址列表（供幂等重装保留）。"""
    lines = compose_text.splitlines()
    collected: list[str] = []
    in_dns = False
    dns_indent = 0
    for raw_line in lines:
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw_line) - len(raw_line.lstrip(" "))
        if not in_dns:
            if stripped == "dns:":
                in_dns = True
                dns_indent = indent
            continue
        if indent <= dns_indent:
            break
        if stripped.startswith("-"):
            item = stripped[1:].strip().strip("'\"")
            if item:
                collected.append(item)
    valid, _ = sanitize_dns_servers(",".join(collected))
    return valid


def format_dotenv_value(value: str) -> str:
    """将值安全格式化为单行单引号/双引号字面量（与 python-dotenv 兼容）。"""
    validate_no_ctrl(value, "env_value")
    if value == "":
        return ""
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def isolated_test_prefix(value: str) -> Path:
    """Derive a sibling of the production directory. Never adopt ambiguous data."""
    base = Path(validate_no_ctrl(value, "prefix"))
    if not base.is_absolute() or len(base.parts) < 3 or ".." in base.parts or base.is_symlink():
        raise ValueError("Expected an absolute, non-symlink installation path")
    base = base.resolve()
    target = base.with_name(base.name + "-test")
    if target.is_symlink() or (target.exists() and base.exists() and target.samefile(base)):
        raise ValueError("Test installation must have its own directory")
    if not target.exists() or (target.is_dir() and not any(target.iterdir())):
        return target
    marker = target / ".qb-nas-managed"
    if marker.is_file() and not marker.is_symlink():
        lines = marker.read_text(encoding="utf-8").splitlines()
        if "managed-by=qb-nas-install" in lines:
            profiles = [line for line in lines if line.startswith("profile=")]
            if profiles == ["profile=test"]:
                return target
            # Older installers named the project and container only in Compose.
            compose = target / "compose.yaml"
            if not profiles and compose.is_file() and not compose.is_symlink():
                spec = compose.read_text(encoding="utf-8").splitlines()
                if "name: qb-nas-test" in spec and "    container_name: qb-nas-center-test" in spec:
                    return target
    raise ValueError("Unrecognized test installation; leaving existing files untouched")


def _cli(argv: list[str]) -> int:
    if len(argv) < 2:
        print(
            "usage: lib_env.py <render|render-compose|get|get-first-nonempty|list-keys|sanitize-trusted-proxies|sanitize-dns|extract-compose-dns|format|validate|dump-json|test-prefix|check-health>",
            file=sys.stderr,
        )
        return 2
    cmd = argv[1]
    if cmd == "test-prefix":
        if len(argv) != 3:
            return 2
        print(isolated_test_prefix(argv[2]))
        return 0
    if cmd == "check-health":
        # curl appends the final HTTP status on a separate line.
        raw = sys.stdin.buffer.read(65537)
        body, _, status = raw.rpartition(b"\n")
        if len(raw) > 65536 or status != b"200":
            return 1
        try:
            data = json.loads(body)
        except (ValueError, RecursionError):
            return 1
        fields = ("healthy", "qbittorrent", "classifier")
        return 0 if isinstance(data, dict) and all(data.get(k) is True for k in fields) else 1
    if cmd in {"render", "render-compose"}:
        if len(argv) < 4:
            print(f"usage: lib_env.py {cmd} <template> <output> [KEY=VAL ...]", file=sys.stderr)
            return 2
        tpl_path = Path(argv[2])
        out_path = Path(argv[3])
        mapping: dict[str, str] = {}
        for pair in argv[4:]:
            if "=" not in pair:
                print(f"invalid mapping: {pair}", file=sys.stderr)
                return 2
            k, v = pair.split("=", 1)
            mapping[k] = v
        raw_dns_arg = mapping.pop("CONTAINER_DNS", "") if cmd == "render-compose" else ""
        validate_no_ctrl(raw_dns_arg, "CONTAINER_DNS")
        raw_dns = raw_dns_arg.strip()
        rendered = render_template(
            tpl_path.read_text(encoding="utf-8"),
            mapping,
            escape_dollars=(cmd == "render-compose"),
        )
        if raw_dns:
            valid_dns, rejected_dns = sanitize_dns_servers(raw_dns)
            if rejected_dns or not valid_dns:
                bad = ", ".join(rejected_dns) if rejected_dns else raw_dns
                raise ValueError(f"CONTAINER_DNS 包含非法或不可用 DNS 地址: {bad}")
            rendered = inject_compose_dns(rendered, valid_dns)
        out_path.write_text(rendered, encoding="utf-8")
        return 0

    if cmd == "get":
        if len(argv) != 4:
            return 2
        env_path = Path(argv[2])
        key = argv[3]
        if not env_path.exists():
            return 0
        values = parse_dotenv(env_path.read_text(encoding="utf-8", errors="replace"))
        sys.stdout.write(values.get(key, ""))
        return 0

    if cmd == "get-first-nonempty":
        if len(argv) < 4:
            return 2
        key = argv[2]
        for file_arg in argv[3:]:
            p = Path(file_arg)
            if not p.exists():
                continue
            values = parse_dotenv(p.read_text(encoding="utf-8", errors="replace"))
            val = values.get(key, "")
            if val:
                sys.stdout.write(val)
                return 0
        return 0

    if cmd == "format":
        if len(argv) != 4:
            return 2
        key, val = argv[2], argv[3]
        if not _KEY_RE.match(key):
            print(f"invalid key: {key}", file=sys.stderr)
            return 2
        sys.stdout.write(f"{key}={format_dotenv_value(val)}\n")
        return 0

    if cmd == "validate":
        if len(argv) != 4:
            return 2
        validate_no_ctrl(argv[3], argv[2])
        return 0

    if cmd == "list-keys":
        if len(argv) != 3:
            return 2
        env_path = Path(argv[2])
        if not env_path.exists():
            return 0
        for key in list_dotenv_keys(env_path.read_text(encoding="utf-8", errors="replace")):
            sys.stdout.write(f"{key}\n")
        return 0

    if cmd == "sanitize-trusted-proxies":
        if len(argv) != 3:
            return 2
        cleaned, rejected = sanitize_trusted_proxy_ips(argv[2])
        sys.stdout.write(cleaned)
        return 1 if rejected else 0

    if cmd == "sanitize-dns":
        if len(argv) != 3:
            return 2
        valid_dns, rejected_dns = sanitize_dns_servers(argv[2])
        sys.stdout.write(",".join(valid_dns))
        return 1 if rejected_dns else 0

    if cmd == "extract-compose-dns":
        if len(argv) != 3:
            return 2
        cp = Path(argv[2])
        if not cp.exists():
            return 0
        sys.stdout.write(
            ",".join(extract_compose_dns(cp.read_text(encoding="utf-8", errors="replace")))
        )
        return 0

    if cmd == "dump-json":
        if len(argv) != 3:
            return 2
        env_path = Path(argv[2])
        values = (
            parse_dotenv(env_path.read_text(encoding="utf-8", errors="replace"))
            if env_path.exists()
            else {}
        )
        print(json.dumps(values, ensure_ascii=False))
        return 0

    print(f"unknown command: {cmd}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    try:
        raise SystemExit(_cli(sys.argv))
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1)
