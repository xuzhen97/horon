"""端到端测试：Horon 自建远程服务端（backend/remote_server.py）+ 真实 CLI 远程同步闭环。"""
from __future__ import annotations

import base64
import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _http_call(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body: dict | None = None,
) -> tuple[int, dict[str, str], bytes]:
    data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    req_headers = dict(headers or {})
    if data is not None:
        req_headers.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with _NO_PROXY_OPENER.open(req, timeout=15) as resp:
            return resp.status, dict(resp.headers.items()), resp.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers.items()), e.read()


class _ServerRunner:
    """以真实子进程启动 `python -m uvicorn backend.remote_server:app`，端到端验证完整启动路径。"""

    def __init__(self, extra_env: dict[str, str]):
        self.port = _free_port()
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._env = os.environ.copy()
        self._env.update(extra_env)
        self._env["PYTHONUTF8"] = "1"
        self._proc: subprocess.Popen | None = None

    def __enter__(self) -> "_ServerRunner":
        self._proc = subprocess.Popen(
            [
                sys.executable, "-m", "uvicorn", "backend.remote_server:app",
                "--host", "127.0.0.1", "--port", str(self.port), "--workers", "1",
                "--log-level", "warning",
            ],
            cwd=str(ROOT),
            env=self._env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            if self._proc.poll() is not None:
                out, err = self._proc.communicate(timeout=2)
                raise RuntimeError(f"remote_server exited early ({self._proc.returncode}):\n{out}\n{err}")
            try:
                status, _, _ = _http_call(f"{self.base_url}/healthz")
                if status == 200:
                    return self
            except OSError:
                time.sleep(0.1)
        self._proc.terminate()
        out, err = self._proc.communicate(timeout=5)
        raise RuntimeError(f"remote_server failed to start within 15s:\n{out}\n{err}")

    def __exit__(self, *exc) -> None:
        if self._proc is not None:
            if self._proc.poll() is None:
                self._proc.terminate()
                try:
                    self._proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    self._proc.kill()
                    self._proc.wait(timeout=5)
            if self._proc.stdout is not None:
                self._proc.stdout.close()
            if self._proc.stderr is not None:
                self._proc.stderr.close()


class RemoteServerE2ETest(unittest.TestCase):
    def _run_cli(self, *cli_args: str, remote_url: str, remote_key: str, local_dir: Path) -> subprocess.CompletedProcess:
        env = os.environ.copy()
        env["HORON_REMOTE_URL"] = remote_url
        env["HORON_REMOTE_KEY"] = remote_key
        env["HORON_LOCAL_DIR"] = str(local_dir)
        env["NO_PROXY"] = "127.0.0.1,localhost"
        env["PYTHONUTF8"] = "1"
        return subprocess.run(
            [sys.executable, str(ROOT / "frontend" / "cli.py"), *cli_args],
            cwd=str(ROOT),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )

    def test_auth_and_multi_client_sync_e2e(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_a = tmp_path / "db_a.db"
            db_b = tmp_path / "db_b.db"
            client1_local = tmp_path / "client1_local"
            client2_local = tmp_path / "client2_local"

            with _ServerRunner({
                "HORON_ENV_FILE": str(tmp_path / "nonexistent.env"),
                "HORON_SERVER_KEYS": json.dumps({"key-alpha": str(db_a), "key-beta": str(db_b)}),
            }) as srv:
                # 1. 鉴权失败返回 401
                status, _, _ = _http_call(f"{srv.base_url}/v1/rules")
                self.assertEqual(status, 401)
                status, _, _ = _http_call(
                    f"{srv.base_url}/v1/cli",
                    method="POST",
                    headers={"Authorization": "Bearer wrong-key"},
                    body={"args": ["login"]},
                )
                self.assertEqual(status, 401)

                # 2. 未配 Web 账密时，Web 控制台默认关闭（404）
                status, _, _ = _http_call(f"{srv.base_url}/api/graph")
                self.assertEqual(status, 404)
                status, _, _ = _http_call(f"{srv.base_url}/")
                self.assertEqual(status, 404)

                # 3. 客户端 1 首次 login，验证本地规则库与 .version 自动同步落地
                r_login = self._run_cli("login", remote_url=srv.base_url, remote_key="key-alpha", local_dir=client1_local)
                self.assertEqual(r_login.returncode, 0, msg=r_login.stdout + r_login.stderr)
                rules_dbs = list((client1_local / "remote").glob("rules-*.db"))
                self.assertEqual(len(rules_dbs), 1)
                version_file = rules_dbs[0].with_suffix(".version")
                self.assertTrue(version_file.is_file())
                v1 = version_file.read_text(encoding="ascii").strip()
                self.assertEqual(len(v1), 64)

                # 4. 客户端 1 创建节点 + 挂 boot
                r_create = self._run_cli(
                    "create_concept", "跨机共享测试节点",
                    "--content", "这是来自客户端1的共享记忆",
                    "--when-to-read", "测试多机共享时",
                    remote_url=srv.base_url, remote_key="key-alpha", local_dir=client1_local,
                )
                self.assertEqual(r_create.returncode, 0, msg=r_create.stdout + r_create.stderr)

                r_boot = self._run_cli(
                    "add", "跨机共享测试节点", "tag", "boot",
                    remote_url=srv.base_url, remote_key="key-alpha", local_dir=client1_local,
                )
                self.assertEqual(r_boot.returncode, 0, msg=r_boot.stdout + r_boot.stderr)

                # 5. 客户端 2（不同本地目录，同一 Key）能直接读到该节点
                r_read = self._run_cli(
                    "read_concept", "跨机共享测试节点",
                    remote_url=srv.base_url, remote_key="key-alpha", local_dir=client2_local,
                )
                self.assertEqual(r_read.returncode, 0, msg=r_read.stdout + r_read.stderr)
                self.assertIn("这是来自客户端1的共享记忆", r_read.stdout)

                # 6. 多库隔离：用 key-beta 查不到 key-alpha 的节点
                r_iso = self._run_cli(
                    "list_concepts",
                    remote_url=srv.base_url, remote_key="key-beta", local_dir=tmp_path / "client_beta",
                )
                self.assertEqual(r_iso.returncode, 0, msg=r_iso.stdout + r_iso.stderr)
                self.assertNotIn("跨机共享测试节点", r_iso.stdout)

                # 7. 创建 sensor 节点后，rules_version 变化且本地规则库同步出现该节点
                r_sensor = self._run_cli(
                    "create_concept", "测试远程传感器",
                    "--role", "sensor",
                    "--content", "用于验证规则同步",
                    "--when-to-read", "测试规则同步",
                    remote_url=srv.base_url, remote_key="key-alpha", local_dir=client1_local,
                )
                self.assertEqual(r_sensor.returncode, 0, msg=r_sensor.stdout + r_sensor.stderr)
                v2 = version_file.read_text(encoding="ascii").strip()
                self.assertNotEqual(v1, v2)
                with closing(sqlite3.connect(rules_dbs[0])) as conn:
                    names = [row[0] for row in conn.execute("SELECT name FROM concepts")]
                self.assertIn("测试远程传感器", names)

                # 8. 审计行搭便车：往客户端 1 本地规则库插一条 GUARD_HIT，下一次 CLI 送上服务端并从本地清理
                with closing(sqlite3.connect(rules_dbs[0])) as conn:
                    with conn:
                        conn.execute(
                            "INSERT INTO cli_audit_log (session_id, timestamp, command, concept_id, concept_name, sub_action, success) "
                            "VALUES (?, ?, ?, ?, ?, ?, ?)",
                            ("sess-e2e", "2026-12-14T10:30:00+00:00", "guard_hit", None, "测试门禁", "blocked", 1),
                        )
                r_recent = self._run_cli(
                    "recent", "3",
                    remote_url=srv.base_url, remote_key="key-alpha", local_dir=client1_local,
                )
                self.assertEqual(r_recent.returncode, 0, msg=r_recent.stdout + r_recent.stderr)

                with closing(sqlite3.connect(rules_dbs[0])) as conn:
                    local_left = conn.execute("SELECT COUNT(*) FROM cli_audit_log").fetchone()[0]
                self.assertEqual(local_left, 0)

                with closing(sqlite3.connect(db_a)) as conn:
                    server_hits = conn.execute(
                        "SELECT COUNT(*) FROM cli_audit_log WHERE session_id = ? AND command = ?",
                        ("sess-e2e", "guard_hit"),
                    ).fetchone()[0]
                self.assertEqual(server_hits, 1)

    def test_web_basic_auth_protection(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            fake_dist = tmp_path / "dist"
            fake_dist.mkdir()
            (fake_dist / "index.html").write_text("<html><body>Horon Web</body></html>", encoding="utf-8")

            with _ServerRunner({
                "HORON_ENV_FILE": str(tmp_path / "nonexistent.env"),
                "HORON_DB": str(tmp_path / "web.db"),
                "HORON_SERVER_KEY": "secret-cli-key",
                "HORON_WEB_USER": "admin",
                "HORON_WEB_PASS": "s3cr3t!",
                "HORON_WEB_DIST_DIR": str(fake_dist),
            }) as srv:
                # 未带 Basic Auth → 401 且含 WWW-Authenticate
                status, headers, _ = _http_call(f"{srv.base_url}/api/graph")
                self.assertEqual(status, 401)
                self.assertIn("Basic", headers.get("www-authenticate", headers.get("WWW-Authenticate", "")))

                status, _, _ = _http_call(f"{srv.base_url}/")
                self.assertEqual(status, 401)

                # 带正确 Basic Auth → 200
                token = base64.b64encode(b"admin:s3cr3t!").decode("ascii")
                auth_header = {"Authorization": f"Basic {token}"}
                status, _, body = _http_call(f"{srv.base_url}/api/graph", headers=auth_header)
                self.assertEqual(status, 200)
                self.assertIn(b"nodes", body)

                status, _, html = _http_call(f"{srv.base_url}/", headers=auth_header)
                self.assertEqual(status, 200)
                self.assertIn(b"Horon Web", html)


if __name__ == "__main__":
    unittest.main()
