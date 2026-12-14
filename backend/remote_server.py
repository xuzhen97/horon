"""
Horon 自建远程服务端入口：给多台客户端机器提供共享记忆库（/v1/cli、/v1/rules），
并可选挂载带 HTTP Basic Auth 保护的可视化 Web 控制台（/、/api/*）。

启动示例（务必单 worker，避免 SQLite 多进程写锁竞争）：
    python -m uvicorn backend.remote_server:app --host 127.0.0.1 --port 8710 --workers 1

服务端环境变量（可写入 .env）：
    HORON_DB              主记忆库路径（相对仓库根目录或绝对路径，默认 horon.db）
    HORON_SERVER_KEY      单库模式 Bearer 鉴权秘钥（必填，除非配置了 HORON_SERVER_KEYS）
    HORON_SERVER_KEYS     可选，多库模式 JSON 映射，如 '{"keyA":"/var/lib/horon/a.db","keyB":"/var/lib/horon/b.db"}'
    HORON_WEB_USER        可选，公网 Web 控制台 Basic Auth 用户名（与 HORON_WEB_PASS 同时设置才启用 Web 控制台）
    HORON_WEB_PASS        可选，公网 Web 控制台 Basic Auth 密码
    HORON_WEB_DB          可选，Web 控制台展示的库路径（默认取主库或第一个配置的库）
"""
from __future__ import annotations

import base64
import hmac
import json
import mimetypes
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import anyio
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response

from .db import create_database, database_exists
from .env_file import load_env
from .remote_cli import REMOTE_SESSION_ID, import_audit_rows, run_remote_cli
from .rule_sync import export_rules, rules_version
from .web_api import make_router

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
MAX_CLI_BODY_BYTES = 1_048_576  # 1 MB，与 backend/remote_client.py 约定对齐


def _resolve_db_path(raw: str, base_dir: Path) -> Path:
    p = Path(raw.strip())
    return p.resolve() if p.is_absolute() else (base_dir / p).resolve()


def _load_key_map(base_dir: Path, env: dict[str, str]) -> dict[str, Path]:
    """解析 Bearer Key → SQLite 路径映射。优先合并 HORON_SERVER_KEYS（JSON）与 HORON_SERVER_KEY。"""
    key_map: dict[str, Path] = {}

    raw_multi = env.get("HORON_SERVER_KEYS", "").strip()
    if raw_multi:
        try:
            parsed = json.loads(raw_multi)
        except json.JSONDecodeError as e:
            raise RuntimeError(f"HORON_SERVER_KEYS 必须是合法的 JSON 对象: {e}") from e
        if not isinstance(parsed, dict):
            raise RuntimeError("HORON_SERVER_KEYS 必须是 JSON 对象（{\"key\": \"db_path\"}）")
        for k, v in parsed.items():
            key_str = str(k).strip()
            val_str = str(v).strip()
            if key_str and val_str:
                key_map[key_str] = _resolve_db_path(val_str, base_dir)

    single_key = env.get("HORON_SERVER_KEY", "").strip()
    if single_key:
        db_raw = env.get("HORON_DB", "").strip() or "horon.db"
        key_map[single_key] = _resolve_db_path(db_raw, base_dir)

    if not key_map:
        raise RuntimeError(
            "未配置服务端鉴权秘钥：请在 .env 或环境变量中设置 HORON_SERVER_KEY（或 HORON_SERVER_KEYS）。"
        )
    return key_map


def _match_bearer(auth_header: str | None, key_map: dict[str, Path]) -> Path | None:
    if not auth_header:
        return None
    scheme, _, token = auth_header.partition(" ")
    if scheme.lower() != "bearer" or not token:
        return None
    matched: Path | None = None
    for configured_key, db_path in key_map.items():
        if hmac.compare_digest(token, configured_key):
            matched = db_path
    return matched


def _check_basic_auth(auth_header: str | None, expected_user: str, expected_pass: str) -> bool:
    if not auth_header:
        return False
    scheme, _, encoded = auth_header.partition(" ")
    if scheme.lower() != "basic" or not encoded:
        return False
    try:
        decoded = base64.b64decode(encoded.strip()).decode("utf-8")
    except Exception:
        return False
    user, sep, password = decoded.partition(":")
    if not sep:
        return False
    return hmac.compare_digest(user, expected_user) and hmac.compare_digest(password, expected_pass)


def _unauthorized_basic() -> HTTPException:
    return HTTPException(
        status_code=401,
        detail="Unauthorized",
        headers={"WWW-Authenticate": 'Basic realm="Horon"'},
    )


def create_app(
    *,
    env_override: dict[str, str] | None = None,
    base_dir: Path | None = None,
    web_dist_dir: Path | None = None,
) -> FastAPI:
    """构建远程服务端 FastAPI 实例。测试可传入 env_override / base_dir 实现完全隔离。"""
    root = (base_dir or _PROJECT_ROOT).resolve()
    dist_dir = (web_dist_dir or (root / "web" / "dist")).resolve()

    state: dict[str, Any] = {
        "key_map": {},
        "web_user": "",
        "web_pass": "",
        "web_db_path": None,
    }

    def _init_config() -> None:
        if env_override is None:
            env_file_raw = os.environ.get("HORON_ENV_FILE", "").strip()
            env_file = Path(env_file_raw) if env_file_raw else (root / ".env")
            if env_file.is_file():
                load_env(env_file)
            env = dict(os.environ)
        else:
            env = dict(env_override)

        web_dist_raw = env.get("HORON_WEB_DIST_DIR", "").strip()
        state["dist_dir"] = _resolve_db_path(web_dist_raw, root) if web_dist_raw else dist_dir

        key_map = _load_key_map(root, env)
        for db_path in set(key_map.values()):
            if not database_exists(db_path):
                create_database(db_path)

        state["key_map"] = key_map
        state["web_user"] = env.get("HORON_WEB_USER", "").strip()
        state["web_pass"] = env.get("HORON_WEB_PASS", "").strip()

        web_db_raw = env.get("HORON_WEB_DB", "").strip()
        if web_db_raw:
            web_db_path = _resolve_db_path(web_db_raw, root)
            if not database_exists(web_db_path):
                create_database(web_db_path)
            state["web_db_path"] = web_db_path
        else:
            state["web_db_path"] = next(iter(key_map.values()))

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        _init_config()
        yield

    app = FastAPI(title="Horon Remote Server", lifespan=lifespan)

    @app.get("/healthz")
    async def healthz():
        return {"ok": True}

    @app.post("/v1/cli")
    async def post_cli(request: Request):
        db_path = _match_bearer(request.headers.get("authorization"), state["key_map"])
        if db_path is None:
            return JSONResponse({"ok": False, "output": "", "error": "Unauthorized"}, status_code=401)

        raw_body = await request.body()
        if len(raw_body) > MAX_CLI_BODY_BYTES:
            return JSONResponse(
                {"ok": False, "output": "", "error": f"Request body exceeds {MAX_CLI_BODY_BYTES} bytes."},
                status_code=413,
            )

        try:
            body = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as e:
            return JSONResponse({"ok": False, "output": "", "error": f"Invalid JSON: {e}"}, status_code=422)

        if not isinstance(body, dict):
            return JSONResponse({"ok": False, "output": "", "error": "Request body must be a JSON object."}, status_code=422)

        args = body.get("args")
        if not isinstance(args, list) or not all(isinstance(a, str) for a in args):
            return JSONResponse({"ok": False, "output": "", "error": "args must be a list of strings."}, status_code=422)

        batch_text = body.get("batch_text")
        if batch_text is not None and not isinstance(batch_text, str):
            return JSONResponse({"ok": False, "output": "", "error": "batch_text must be a string."}, status_code=422)

        session_id = body.get("session_id") or REMOTE_SESSION_ID
        if not isinstance(session_id, str) or not session_id.strip():
            session_id = REMOTE_SESSION_ID

        audit_rows = body.get("audit_rows")
        if audit_rows is not None and not isinstance(audit_rows, list):
            return JSONResponse({"ok": False, "output": "", "error": "audit_rows must be a list."}, status_code=422)

        include_rules_version = bool(body.get("include_rules_version", False))

        def _execute() -> tuple[int, dict[str, Any]]:
            saved: int | None = None
            if audit_rows:
                saved = import_audit_rows(db_path, audit_rows)

            result = run_remote_cli(db_path, args, batch_text=batch_text, session_id=session_id)
            payload = result.payload()
            if saved is not None:
                payload["audit_rows_saved"] = saved
            if include_rules_version:
                try:
                    payload["rules_version"] = rules_version(export_rules(db_path))
                except Exception:
                    payload["rules_version"] = None
            return result.status, payload

        status_code, payload = await anyio.to_thread.run_sync(_execute)
        return JSONResponse(payload, status_code=status_code)

    @app.get("/v1/rules")
    async def get_rules(request: Request):
        db_path = _match_bearer(request.headers.get("authorization"), state["key_map"])
        if db_path is None:
            return JSONResponse({"error": "Unauthorized"}, status_code=401)

        def _export() -> dict[str, Any]:
            rules = export_rules(db_path)
            return {"version": rules_version(rules), "rules": rules}

        return await anyio.to_thread.run_sync(_export)

    # ── 可选：受 HTTP Basic Auth 保护的 Web 控制台与 /api/* ───────────────────
    def _web_db_path_for(request: Request) -> Path:
        if not state["web_user"] or not state["web_pass"]:
            raise HTTPException(status_code=404, detail="Web console is disabled.")
        if not _check_basic_auth(request.headers.get("authorization"), state["web_user"], state["web_pass"]):
            raise _unauthorized_basic()
        return state["web_db_path"]

    app.include_router(make_router(_web_db_path_for, remote=True), prefix="/api")

    @app.get("/{full_path:path}")
    async def serve_web(full_path: str, request: Request):
        if not state["web_user"] or not state["web_pass"]:
            raise HTTPException(status_code=404, detail="Not found")
        if not _check_basic_auth(request.headers.get("authorization"), state["web_user"], state["web_pass"]):
            raise _unauthorized_basic()

        active_dist = state.get("dist_dir") or dist_dir
        index_file = active_dist / "index.html"
        if not index_file.is_file():
            raise HTTPException(status_code=404, detail="Web bundle not built (run `cd web && npm run build`).")

        rel = full_path.lstrip("/")
        if rel:
            candidate = (active_dist / rel).resolve()
            if active_dist in candidate.parents and candidate.is_file():
                media_type, _ = mimetypes.guess_type(str(candidate))
                return FileResponse(candidate, media_type=media_type)
        return FileResponse(index_file, media_type="text/html")

    return app


app = create_app()
