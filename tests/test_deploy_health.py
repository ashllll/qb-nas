"""Exercise the install/verification health decisions without Docker or a network."""

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

import pytest

DEPLOY = Path(__file__).resolve().parents[1] / "deploy"
GOOD = {"healthy": True, "classifier": True, "qbittorrent": True}


@pytest.mark.parametrize(
    "body,code,ready",
    [
        (json.dumps(GOOD), 200, True),
        (json.dumps(GOOD), 302, False),
        (json.dumps({**GOOD, "classifier": False}), 200, False),
        (json.dumps({**GOOD, "healthy": "false"}), 200, False),
        (json.dumps({**GOOD, "qbittorrent": 1}), 200, False),
        ('{"ok":true}', 200, False),
        ('{"healthy":false}', 200, False),
        ("<html>login</html>", 200, False),
        ("", 503, False),
    ],
)
def test_health_status_and_body(body, code, ready):
    p = subprocess.run(
        [sys.executable, str(DEPLOY / "lib_env.py"), "check-health"],
        input=f"{body}\n{code}",
        text=True,
        capture_output=True,
        check=False,
    )
    assert p.returncode == (0 if ready else 1)
    assert not p.stdout
    assert not body or body not in p.stderr


@pytest.mark.skipif(os.name == "nt" or not shutil.which("bash"), reason="POSIX shell test")
@pytest.mark.parametrize("ready", [True, False])
def test_upgrade_cleanup_requires_readiness(ready):
    src = (DEPLOY / "install.sh").read_text()
    start = src.index('  if [ "$ok" != "1" ]; then', src.index('step "6/8'))
    stop = src.index("  HC=", start)
    script = (
        """
set -euo pipefail
ok=1
HEALTH_URL="http://example.invalid/api/health"
info() { true; }
warn() { printf 'warn\\n'; }
clear_upgrade_backups() { printf 'clear\\n'; }
sleep() { :; }
curl() { printf '%s\\n200' "$BODY"; }
"""
        + src[src.index("wait_for_business() {") : src.index("rollback_upgrade() {")]
        + src[start:stop]
    )
    result = subprocess.run(
        ["bash", "-c", script],
        capture_output=True,
        check=True,
        text=True,
        env={**os.environ, "SELF_DIR": str(DEPLOY), "BODY": json.dumps({**GOOD, "healthy": ready})},
    )
    assert result.stdout.strip() == ("clear" if ready else "warn")


@pytest.mark.skipif(os.name == "nt" or not shutil.which("bash"), reason="POSIX shell test")
@pytest.mark.parametrize("returncode,ready", [(0, True), (1, False), (28, False)])
def test_verify_respects_transport_status(tmp_path, returncode, ready):
    src = (DEPLOY / "verify.sh").read_text()
    block = src[src.index("check_ready() {") : src.index("\ncheck_ready 6")]
    test = """
set -uo pipefail
BASE_URL="http://example.invalid"
curl() { printf '%s\\n200' "$BODY"; return "$CODE"; }
"""
    p = subprocess.run(
        ["bash", "-c", test + block + "\ncheck_ready 2"],
        env={
            **os.environ,
            "BODY": json.dumps(GOOD),
            "CODE": str(returncode),
            "PREFIX": str(DEPLOY.parent),
            "SELF_DIR": str(tmp_path),
        },
        check=False,
    )
    assert (p.returncode == 0) is ready


SHELL = """
set -Eeuo pipefail
umask 077
APP=$PREFIX/app
ENV_FILE=$PREFIX/config/.env
COMPOSE=$PREFIX/compose.yaml
DATA=$PREFIX/data
CONFIG_DIR=$PREFIX/config
LOGS=$PREFIX/logs
RUN=$PREFIX/run
info(){ :; }
warn(){ :; }
die(){ exit 77; }
"""
MANAGED = {
    "app": "app/main.txt",
    "deploy": "deploy/original",
    "env": "config/.env",
    "key": "api-key.txt",
    "compose": "compose.yaml",
    "nobuild": "compose.nobuild.yaml",
    "verify": "verify.sh",
    "uninstall": "uninstall.sh",
    "marker": ".qb-nas-managed",
}


def _exercise(root, code, **env):
    src = (DEPLOY / "install.sh").read_text()
    block = src[src.index('STAGE=""') : src.index('if [ -z "$BIND_IP" ]; then BIND_IP=')]
    return subprocess.run(
        ["bash", "-c", SHELL + block + code],
        capture_output=True,
        text=True,
        cwd=root,
        env={**os.environ, "PREFIX": str(root), **env},
        timeout=10,
    )


@pytest.mark.skipif(os.name == "nt" or not shutil.which("bash"), reason="POSIX shell test")
@pytest.mark.parametrize(
    "item",
    [
        *MANAGED,
        "logs",
        "data",
        "run",
        "config",
        "venv",
        "backup",
        "data/.env",
        ".env",
        "部署信息.txt",
    ],
)
def test_link_rejected_before_any_writes(tmp_path, item):
    prefix = tmp_path / "prefix"
    target = prefix / (item if item in ("app", "deploy") else MANAGED.get(item, item))
    target.parent.mkdir(parents=True)
    other = tmp_path / "untouched"
    target.symlink_to(other)
    assert _exercise(prefix, 'touch "$PREFIX/started"').returncode == 77
    assert target.is_symlink() and not other.exists() and not (prefix / "started").exists()


@pytest.mark.skipif(os.name == "nt" or not shutil.which("bash"), reason="POSIX shell test")
@pytest.mark.parametrize(
    "case",
    [
        "snapshot_failure",
        "prepare_failure",
        "switch_first",
        "switch_last",
        "missing_backup",
        "missing_directory",
        "early_error",
        "success",
        "built",
        "unready",
    ],
)
def test_whole_upgrade_state(tmp_path, case):
    for name, path in MANAGED.items():
        f = tmp_path / path
        f.parent.mkdir(exist_ok=True)
        if name != "verify":
            f.write_text("old")
    script = r"""
mkdir "$RUN"
STAGE="$RUN/staging"
mkdir "$STAGE"
cp() {
    case "$CASE:$*" in
      snapshot_failure:*"/compose.nobuild.yaml "*|prepare_failure:*"/marker "*)
        touch fired;return 1;;
    esac
    command cp "$@"
}
mv() {
    if [ ! -e fired ]; then
        case "$CASE:$*" in
          switch_first:*"/app"|switch_last:*"/.qb-nas-managed") touch fired;return 1;;
        esac
    fi
    command mv "$@"
}
snapshot_files
echo new > "$APP/main.txt"
echo new > "$PREFIX/deploy/original"
for item in "${LIVE[@]:2}"; do printf new > "$item";done
case "$CASE" in
   early_error) RESTORE_ON_ERROR=1;exit 9;;
   missing_backup) rm "$PRE_UPGRADE_ROOT/compose";;
   missing_directory) mv "$PRE_UPGRADE_ROOT/deploy" "$PRE_UPGRADE_ROOT/bad";;
   built) clear_upgrade_backups;exit 0;;
   unready) exit 4;;
esac
restore_files || exit 7
"""
    src = (DEPLOY / "install.sh").read_text()
    clear = src[src.index("clear_upgrade_backups() {") : src.index("compose_health_base() {")]
    result = _exercise(tmp_path, clear + script, CASE=case)
    if case in ("snapshot_failure", "prepare_failure", "switch_first", "switch_last"):
        assert (tmp_path / "fired").exists(), result.stderr
    expected = {
        "early_error": 9,
        "snapshot_failure": 77,
        "success": 0,
        "unready": 4,
        "built": 0,
    }.get(case, 7)
    assert result.returncode == expected, result.stderr
    assert not (tmp_path / "run/staging").exists()
    if case not in ("switch_first", "switch_last"):
        assert not list(tmp_path.glob(".restore.*"))
    old = case in ("early_error", "snapshot_failure", "success")
    for name, path in MANAGED.items():
        f = tmp_path / path
        if old and name == "verify":
            assert not f.exists()
        else:
            assert f.read_text().strip() == ("old" if old else "new")
    saved = list((tmp_path / "run").glob("pre-upgrade.*"))
    assert len(saved) == (0 if case == "built" else 1)
    if saved:
        assert saved[0].stat().st_mode & 0o077 == 0
        assert (saved[0] / "app/main.txt").read_text() == "old"


@pytest.mark.skipif(os.name == "nt" or not shutil.which("bash"), reason="POSIX shell test")
@pytest.mark.parametrize("suffix", ["", "/", "//", "////", "/./"])
def test_refuse_root_link(tmp_path, suffix):
    linked = tmp_path / "linked"
    actual = tmp_path / "target"
    actual.mkdir()
    linked.symlink_to(actual, target_is_directory=True)
    result = subprocess.run(
        ["bash", str(DEPLOY / "install.sh"), "--allow-any-disk", "--prefix", str(linked) + suffix],
        env={"PATH": os.environ["PATH"]},
        capture_output=True,
        text=True,
        timeout=8,
    )
    assert result.returncode == 1 and "安装目录不能是链接" in result.stderr
    assert not list(actual.iterdir())


@pytest.mark.skipif(os.name == "nt" or not shutil.which("bash"), reason="POSIX shell test")
@pytest.mark.parametrize("warmup", [1, 3, 99])
def test_delayed_readiness(tmp_path, warmup):
    src = (DEPLOY / "install.sh").read_text()
    start = src.index('  if [ "$ok" != "1" ]; then', src.index('step "6/8'))
    functions = src[src.index("clear_upgrade_backups() {") : src.index("# ── 5.")]
    script = (
        "set -euo pipefail\n"
        + functions
        + r"""
ok=1
HEALTH_URL="http://example.invalid/api/health"
info() { :; }
warn() { echo pending; }
sleep() { :; }
clear_upgrade_backups() { echo ready; }
curl() {
  echo tick >>calls
  if [ "$(wc -l <calls)" -le "$WARMUP" ]; then
    printf '%s\n200' '{"healthy":false}'
  else
    printf '%s\n200' "$BODY"
  fi
}
"""
        + src[start : src.index("  HC=", start)]
    )
    run = subprocess.run(
        ["bash", "-c", script],
        cwd=tmp_path,
        check=True,
        timeout=12,
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "SELF_DIR": str(DEPLOY),
            "BODY": json.dumps(GOOD),
            "WARMUP": str(warmup),
        },
    )
    assert run.stdout.strip() == ("ready" if warmup < 15 else "pending")
    assert (tmp_path / "calls").read_text().count("tick") == min(warmup + 1, 15)


@pytest.mark.skipif(os.name == "nt" or not shutil.which("bash"), reason="POSIX shell test")
@pytest.mark.parametrize("launcher", sorted(DEPLOY.glob("*.command")), ids=lambda p: p.name)
def test_remote_args_preserve_empty_and_quoted_values(launcher):
    values = {
        "COMMIT": "",
        "UPLOAD": "sample dir/O'Brien/.upload",
        "DISK": "",
        "PREFIX": "sample dir/O'Brien",
        "PORT": "42",
        "PROJECT": "project name",
        "CONTAINER": "sample service",
        "IMAGE": "sample:v1",
    }
    # SSH joins the arguments with spaces. Reproduce that operation with local shells only.
    command = next(
        line.strip().split("<<", 1)[0].removeprefix('"${SSH[@]}" ')
        for line in launcher.read_text().splitlines()
        if "<<" in line
        and ("bash -s --" in line or "remote_bash" in line)
        and ("$COMMIT" in line or launcher.name != "安装.command")
    )
    fields = re.findall(r'"\$([A-Z]+)"', command)
    assert fields
    script = (
        "set -eu\nif [ -f ./remote_args.sh ]; then . ./remote_args.sh;fi\n"
        'join_args(){ printf "%s" "$*"; }\njoin_args ' + command
    )
    serialized = subprocess.check_output(
        ["bash", "-c", script], cwd=DEPLOY, env={**os.environ, **values}, text=True
    )
    passed = subprocess.check_output(["sh", "-c", serialized], input=b"printf '%s\\0' \"$@\"\n")
    assert passed.split(b"\x00") == [values[k].encode() for k in fields] + [b""]


@pytest.mark.skipif(os.name == "nt", reason="POSIX launcher")
@pytest.mark.parametrize("result", [0, 4, 1, "transfer"])
def test_install_uses_its_own_upload(tmp_path: Path, result: int | str) -> None:
    client = tmp_path / "client"
    client.mkdir()
    deploy = client / "deploy"
    deploy.mkdir()
    old = tmp_path / "qb-nas-bootstrap"
    old.mkdir()
    marker = old / "existing"
    marker.write_text("keep")
    script = (DEPLOY / "安装.command").read_text()
    assert "qb-nas-bootstrap" not in script
    launcher = deploy / "安装.command"
    launcher.write_text(script)
    shutil.copy(DEPLOY / "remote_args.sh", deploy)
    (client / "magnet_harvester").mkdir()
    (client / "magnet_harvester" / "main.py").touch()
    (client / "api-key.txt").touch()
    (client / ".env.local").touch()
    (deploy / ".env").touch()
    (deploy / "install.sh").write_text(
        "set -eu\n"
        'test -f "$2/magnet_harvester/main.py" || exit 7\n'
        'test ! -e "$2/deploy/.env" && test ! -e "$2/api-key.txt" && test ! -e "$2/.env.local" || exit 9\n'
        'test "${7:-}" = "$DISK_ARGUMENT" || exit 6\n'
        'test "$4" = "$QB_NAS_PREFIX" || exit 8\n'
        'printf "%s" "$2" > "$RECORD"\n'
        'exit "$INSTALL_RESULT"\n'
    )
    # Run the remote shell in this fixture without contacting a host.
    ssh = tmp_path / "ssh"
    ssh.write_text(
        "#!/bin/sh\nset -eu\n"
        'while [ "$#" -gt 0 ]; do case "$1" in example.invalid|*@example.invalid) '
        'shift; exec sh -c "$*";; esac; shift; done\nexit 97\n'
    )
    ssh.chmod(0o700)
    docker = tmp_path / "docker"
    docker.write_text('#!/bin/sh\ntest "$1" = info\n')
    docker.chmod(0o700)
    parent = tmp_path / "O'Brien storage"
    parent.mkdir()
    record = tmp_path / "record"
    if result == "transfer":
        tar = tmp_path / "tar"
        tar.write_text("#!/bin/sh\nexit 2\n")
        tar.chmod(0o700)
    args = ["--allow-any-disk"] if result == 4 else []
    env = {
        "DISK_ARGUMENT": "".join(args),
        "PATH": str(tmp_path) + os.pathsep + os.environ["PATH"],
        "HOME": str(tmp_path),
        "INSTALL_RESULT": str(result),
        "RECORD": str(record),
        "QB_NAS_PREFIX": str(parent / "center"),
        "QB_NAS_SRC": str(client),
        "QB_NAS_USER": "tester",
        "QB_NAS_HOST": "example.invalid",
    }
    run = subprocess.run(
        ["bash", str(launcher), *args],
        env=env,
        capture_output=True,
        stdin=subprocess.DEVNULL,
        timeout=20,
    )
    assert marker.read_text() == "keep"
    assert not list(parent.iterdir())
    if result == "transfer":
        assert run.returncode and not record.exists()
    else:
        assert run.returncode == result, run.stderr.decode()
        uploaded = Path(record.read_text())
        assert uploaded.is_relative_to(parent) and not uploaded.exists()


@pytest.mark.skipif(os.name == "nt", reason="NAS shell test")
@pytest.mark.parametrize("name", ["install.sh", "verify.sh"])
def test_test_profile_selects_separate_location(tmp_path: Path, name: str) -> None:
    script = DEPLOY / name
    src = script.read_text()
    limit = "# ── 0." if name == "install.sh" else "LAN_IP=$("
    head = src[: src.index(limit)]
    live = tmp_path / "production"
    live.mkdir()
    env = {**os.environ, "QB_NAS_PREFIX": str(live) + "/"}
    probe = '\nprintf "%s\\n" "$PREFIX" "$CONTAINER"\n'
    sample = tmp_path / name
    sample.write_text(head + probe)
    shutil.copy(DEPLOY / "lib_env.py", tmp_path)
    args = ["--bind-ip", "192.0.2.1"] if name == "install.sh" else []
    run = subprocess.run(
        ["bash", str(sample), "--test", *args],
        env=env,
        text=True,
        capture_output=True,
        timeout=6,
        check=True,
    )
    assert run.stdout.splitlines()[-2:] == [str(live) + "-test", "qb-nas-center-test"]
    assert not list(live.iterdir())


@pytest.mark.skipif(os.name == "nt", reason="NAS shell test")
def test_failed_checks_block_crash_probe(tmp_path: Path) -> None:
    src = (DEPLOY / "verify.sh").read_text()
    block = src[src.index("# 13.") :]
    setup = """
set -uo pipefail
PASS=0 FAIL=1 CRASH=1 CONTAINER=fixture ENV_FILE=missing
docker() { touch invoked; exit 1; }
sleep(){ :; }
note(){ :; }
bad(){ FAIL=$((FAIL+1)); }
"""
    result = subprocess.run(
        ["bash", "-c", setup + block], cwd=tmp_path, capture_output=True, timeout=6
    )
    assert result.returncode != 0
    assert not (tmp_path / "invoked").exists()


@pytest.mark.skipif(os.name == "nt", reason="NAS shell test")
@pytest.mark.parametrize(
    "opt_in,extra,ok", [(True, False, True), (False, False, False), (True, True, False)]
)
def test_storage_policy_still_requires_expected_mounts(
    tmp_path: Path, opt_in: bool, extra: bool, ok: bool
) -> None:
    src = (DEPLOY / "verify.sh").read_text()
    block = src[src.index("# 6.") : src.index('db="$PREFIX/data/')]
    mock = """
set -uo pipefail
FAIL=0 CONTAINER=fixture CONFIG_DIR="$PREFIX/config"
ok(){ :; }
bad(){ FAIL=$((FAIL+1)); }
docker(){
    if [ "$1" = info ]; then echo "$PREFIX/engine"; return; fi
    for target in config data logs; do echo "$PREFIX/$target -> /$target"; done
    if [ "$EXTRA" = 1 ]; then echo "$PREFIX-other/db -> /extra"; fi
}
"""
    run = subprocess.run(
        ["bash", "-c", mock + block + '\ntest "$FAIL" -eq 0'],
        env={
            **os.environ,
            "PREFIX": str(tmp_path),
            "EXTRA": str(int(extra)),
            "ALLOW_ANY_DISK": str(int(opt_in)),
        },
        capture_output=True,
        timeout=5,
    )
    assert (run.returncode == 0) is ok
