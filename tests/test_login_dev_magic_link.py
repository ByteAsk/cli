#!/usr/bin/env python3
"""Verify that dev_magic_link is only auto-followed when explicitly opted in
(--auto-click or BYTEASK_DEV_AUTOCLICK=1) and stays on the configured gateway origin,
across both the POSIX `byteask` wrapper and Windows `byteask.ps1`."""

import json
import os
import shutil
import subprocess
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SH_WRAPPER = REPO_ROOT / "byteask"
PS1_WRAPPER = REPO_ROOT / "byteask.ps1"


def _find_sh() -> str | None:
    if os.name != "nt":
        return shutil.which("sh")
    for cand in (
        r"C:\Program Files\Git\usr\bin\sh.exe",
        r"C:\Program Files\Git\bin\sh.exe",
    ):
        if os.path.exists(cand):
            return cand
    return shutil.which("sh")


def _find_pwsh() -> str | None:
    return (
        os.environ.get("BYTEASK_PWSH")
        or shutil.which("pwsh")
        or shutil.which("powershell")
    )


class _StubGateway:
    def __init__(self, magic_link_override: str | None = None) -> None:
        self.verify_hits: list[str] = []
        self.magic_link_override = magic_link_override
        gw = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def _send(self, code: int, body: str, ctype: str = "application/json"):
                raw = body.encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                if self.path.startswith("/auth/verify"):
                    gw.verify_hits.append(self.path)
                    return self._send(200, "ok", "text/plain")
                if self.path.startswith("/auth/account-exists"):
                    return self._send(200, json.dumps({"exists": True, "blocked": False}))
                if self.path.startswith("/version"):
                    return self._send(200, "0.1.1", "text/plain")
                if self.path.startswith("/byteask/v1/usage"):
                    return self._send(200, json.dumps({"plan": "pro", "credit_left_usd": 10.0}))
                if self.path.startswith("/byteask/v1/subscription-flags"):
                    return self._send(200, json.dumps({"chatgpt": False}))
                return self._send(404, "{}")

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                if n:
                    self.rfile.read(n)
                if self.path == "/auth/start":
                    link = gw.magic_link_override or f"{gw.base_url}/auth/verify?t=devtok"
                    return self._send(
                        200,
                        json.dumps({"poll_token": "pt_test", "dev_magic_link": link}),
                    )
                if self.path == "/auth/poll":
                    return self._send(
                        200,
                        json.dumps({"status": "approved", "access_token": "TEST_TOK_123"}),
                    )
                return self._send(404, "{}")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self) -> "_StubGateway":
        self.thread.start()
        return self

    def __exit__(self, *_exc) -> None:
        self.server.shutdown()
        self.server.server_close()


def _run_ps1_login(
    gateway_url: str,
    extra_args: list[str],
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    pwsh = _find_pwsh()
    assert pwsh is not None
    home = tempfile.mkdtemp(prefix="bk-ps1-magic-")
    try:
        env = os.environ.copy()
        env.pop("BYTEASK_DEV_AUTOCLICK", None)
        env["BYTEASK_HOME"] = home
        env["BYTEASK_GATEWAY"] = gateway_url
        env["BYTEASK_NO_UPDATE_CHECK"] = "1"
        if extra_env:
            env.update(extra_env)
        cmd = [
            pwsh,
            "-NoLogo",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(PS1_WRAPPER),
            "login",
            "--email",
            "dev@example.com",
            "--gateway",
            gateway_url,
            *extra_args,
        ]
        return subprocess.run(
            cmd,
            input="",
            capture_output=True,
            text=True,
            env=env,
            timeout=60,
        )
    finally:
        shutil.rmtree(home, ignore_errors=True)


def _run_sh_login(
    gateway_url: str,
    extra_args: list[str],
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    sh = _find_sh()
    assert sh is not None
    home = tempfile.mkdtemp(prefix="bk-sh-magic-")
    try:
        env = os.environ.copy()
        env.pop("BYTEASK_DEV_AUTOCLICK", None)
        env["BYTEASK_HOME"] = home
        env["BYTEASK_GATEWAY"] = gateway_url
        env["BYTEASK_NO_UPDATE_CHECK"] = "1"
        if os.name == "nt":
            sh_dir = str(Path(sh).parent)
            env["PATH"] = sh_dir + os.pathsep + env.get("PATH", "")
        if extra_env:
            env.update(extra_env)
        wrapper_path = str(SH_WRAPPER).replace("\\", "/")
        cmd = [
            sh,
            wrapper_path,
            "login",
            "--email",
            "dev@example.com",
            "--gateway",
            gateway_url,
            *extra_args,
        ]
        return subprocess.run(
            cmd,
            input="",
            capture_output=True,
            text=True,
            env=env,
            timeout=60,
        )
    finally:
        shutil.rmtree(home, ignore_errors=True)


@pytest.mark.skipif(_find_pwsh() is None, reason="PowerShell not available")
class TestPs1DevMagicLink:
    def test_default_does_not_autofollow_dev_magic_link(self):
        with _StubGateway() as gw:
            res = _run_ps1_login(gw.base_url, [])
            out = res.stdout + res.stderr
            assert res.returncode == 0, out
            assert "(dev) link:" in out
            assert "sign-in confirmed" not in out
            assert gw.verify_hits == []

    def test_auto_click_flag_follows_same_origin_link(self):
        with _StubGateway() as gw:
            res = _run_ps1_login(gw.base_url, ["--auto-click"])
            out = res.stdout + res.stderr
            assert res.returncode == 0, out
            assert "sign-in confirmed" in out
            assert len(gw.verify_hits) == 1

    def test_env_var_follows_same_origin_link(self):
        with _StubGateway() as gw:
            res = _run_ps1_login(gw.base_url, [], {"BYTEASK_DEV_AUTOCLICK": "1"})
            out = res.stdout + res.stderr
            assert res.returncode == 0, out
            assert "sign-in confirmed" in out
            assert len(gw.verify_hits) == 1

    def test_auto_click_skips_off_origin_link(self):
        with _StubGateway() as decoy, _StubGateway(
            magic_link_override=f"{decoy.base_url}/auth/verify?t=evil"
        ) as gw:
            res = _run_ps1_login(gw.base_url, ["--auto-click"])
            out = res.stdout + res.stderr
            assert res.returncode == 0, out
            assert "skipped auto-click" in out
            assert decoy.verify_hits == []


@pytest.mark.skipif(_find_sh() is None, reason="POSIX sh not available")
class TestShDevMagicLink:
    def test_default_does_not_autofollow_dev_magic_link(self):
        with _StubGateway() as gw:
            res = _run_sh_login(gw.base_url, [])
            out = res.stdout + res.stderr
            assert res.returncode == 0, out
            assert "(dev) link:" in out
            assert "sign-in confirmed" not in out
            assert gw.verify_hits == []

    def test_auto_click_flag_follows_same_origin_link(self):
        with _StubGateway() as gw:
            res = _run_sh_login(gw.base_url, ["--auto-click"])
            out = res.stdout + res.stderr
            assert res.returncode == 0, out
            assert "sign-in confirmed" in out
            assert len(gw.verify_hits) == 1

    def test_env_var_follows_same_origin_link(self):
        with _StubGateway() as gw:
            res = _run_sh_login(gw.base_url, [], {"BYTEASK_DEV_AUTOCLICK": "1"})
            out = res.stdout + res.stderr
            assert res.returncode == 0, out
            assert "sign-in confirmed" in out
            assert len(gw.verify_hits) == 1

    def test_auto_click_skips_off_origin_link(self):
        with _StubGateway() as decoy, _StubGateway(
            magic_link_override=f"{decoy.base_url}/auth/verify?t=evil"
        ) as gw:
            res = _run_sh_login(gw.base_url, ["--auto-click"])
            out = res.stdout + res.stderr
            assert res.returncode == 0, out
            assert "skipped auto-click" in out
            assert decoy.verify_hits == []
