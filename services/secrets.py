"""会话级加密密钥库与临时密钥文件管理。"""

from __future__ import annotations

import atexit
import base64
import hashlib
import os
import re
import shutil
import sqlite3
import threading
import time
import urllib.parse
from pathlib import Path

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,32}$")
PLACEHOLDER_RE = re.compile(r"\{\{\s*secret:([A-Za-z0-9_.-]{1,32})\s*\}\}")
MAX_VALUE_BYTES = 8192
MAX_SECRETS_PER_SCOPE = 50
SECRET_TMP_PREFIX = ".cxbot-secret-"


class SecretError(RuntimeError):
    """密钥库操作失败。"""


class SecretStore:
    def __init__(
        self,
        db_path: Path | str,
        master_key: str | None,
        workspace_base: Path | str | None = None,
    ) -> None:
        self._db_path = Path(db_path)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._master = (master_key or "").strip()
        self._enabled = bool(self._master)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self._db_path), check_same_thread=False)
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS secrets ("
            "scope TEXT NOT NULL, name TEXT NOT NULL, data BLOB NOT NULL, "
            "created REAL NOT NULL, updated REAL NOT NULL, uses INTEGER NOT NULL DEFAULT 0, "
            "PRIMARY KEY (scope, name))"
        )
        self._conn.commit()
        self._key = hashlib.sha256(self._master.encode("utf-8")).digest() if self._enabled else b""
        self._workspace_base = Path(workspace_base) if workspace_base else None
        self.cleanup_runtime()
        atexit.register(self.cleanup_runtime)

    @property
    def enabled(self) -> bool:
        return self._enabled

    def close(self) -> None:
        try:
            self._conn.close()
        except Exception:
            pass

    def cleanup_runtime(self) -> int:
        """清理所有残留的临时密钥目录，启动时和退出前调用。"""
        removed = 0
        base = self._workspace_base
        if not base or not base.is_dir():
            return removed
        try:
            roots = list(base.iterdir())
        except OSError:
            return removed
        for root in roots:
            tmp = root / ".tmp"
            if not tmp.is_dir() or tmp.is_symlink():
                continue
            try:
                for item in tmp.iterdir():
                    if item.name.startswith(SECRET_TMP_PREFIX) and item.is_dir():
                        shutil.rmtree(item, ignore_errors=True)
                        removed += 1
            except OSError:
                continue
        return removed

    def validate_name(self, name: str) -> str:
        text = str(name or "").strip()
        if not NAME_RE.match(text):
            raise SecretError("密钥名称只能包含字母、数字和 . _ -，长度 1 到 32")
        return text

    def _require_enabled(self) -> None:
        if not self._enabled:
            raise SecretError("密码管理器未启用，缺少 SECRET_MASTER_KEY")

    def _aad(self, scope: str, name: str) -> bytes:
        return ("%s\0%s" % (scope, name)).encode("utf-8")

    def _encrypt(self, scope: str, name: str, value: str) -> bytes:
        nonce = os.urandom(12)
        cipher = AESGCM(self._key).encrypt(
            nonce, value.encode("utf-8"), self._aad(scope, name)
        )
        return nonce + cipher

    def _decrypt(self, scope: str, name: str, blob: bytes) -> str:
        if len(blob) < 13:
            raise SecretError("密钥数据损坏")
        try:
            plain = AESGCM(self._key).decrypt(
                blob[:12], blob[12:], self._aad(scope, name)
            )
        except Exception as exc:
            raise SecretError("密钥解密失败") from exc
        return plain.decode("utf-8")

    def set(self, scope: str, name: str, value: str) -> None:
        self._require_enabled()
        name = self.validate_name(name)
        text = str(value)
        if not text:
            raise SecretError("密钥内容不能为空")
        if len(text.encode("utf-8")) > MAX_VALUE_BYTES:
            raise SecretError("密钥内容不能超过 8KB")
        now = time.time()
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) FROM secrets WHERE scope = ?", (scope,)
            ).fetchone()
            exists = self._conn.execute(
                "SELECT 1 FROM secrets WHERE scope = ? AND name = ?", (scope, name)
            ).fetchone()
            if row and int(row[0]) >= MAX_SECRETS_PER_SCOPE and not exists:
                raise SecretError("当前会话密钥数量已达上限")
            blob = self._encrypt(scope, name, text)
            self._conn.execute(
                "INSERT INTO secrets(scope, name, data, created, updated, uses) "
                "VALUES(?, ?, ?, ?, ?, 0) "
                "ON CONFLICT(scope, name) DO UPDATE SET data=excluded.data, updated=excluded.updated",
                (scope, name, blob, now, now),
            )
            self._conn.commit()

    def list(self, scope: str) -> list[dict]:
        self._require_enabled()
        with self._lock:
            rows = self._conn.execute(
                "SELECT name, updated, uses FROM secrets WHERE scope = ? ORDER BY name",
                (scope,),
            ).fetchall()
        return [
            {"name": row[0], "updated": row[1], "uses": int(row[2] or 0)}
            for row in rows
        ]

    def delete(self, scope: str, name: str) -> bool:
        self._require_enabled()
        name = self.validate_name(name)
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM secrets WHERE scope = ? AND name = ?", (scope, name)
            )
            self._conn.commit()
            return cur.rowcount > 0

    def rename(self, scope: str, old: str, new: str) -> bool:
        self._require_enabled()
        old = self.validate_name(old)
        new = self.validate_name(new)
        with self._lock:
            row = self._conn.execute(
                "SELECT data, created, updated, uses FROM secrets WHERE scope = ? AND name = ?",
                (scope, old),
            ).fetchone()
            if not row:
                return False
            if old == new:
                return True
            clash = self._conn.execute(
                "SELECT 1 FROM secrets WHERE scope = ? AND name = ?", (scope, new)
            ).fetchone()
            if clash:
                raise SecretError("目标名称已存在")
            value = self._decrypt(scope, old, row[0])
            blob = self._encrypt(scope, new, value)
            self._conn.execute(
                "INSERT INTO secrets(scope, name, data, created, updated, uses) VALUES(?, ?, ?, ?, ?, ?)",
                (scope, new, blob, row[1], time.time(), int(row[3] or 0)),
            )
            self._conn.execute(
                "DELETE FROM secrets WHERE scope = ? AND name = ?", (scope, old)
            )
            self._conn.commit()
            return True

    def get(self, scope: str, name: str) -> str:
        self._require_enabled()
        name = self.validate_name(name)
        with self._lock:
            row = self._conn.execute(
                "SELECT data FROM secrets WHERE scope = ? AND name = ?", (scope, name)
            ).fetchone()
            if not row:
                raise SecretError("密钥不存在：%s" % name)
            value = self._decrypt(scope, name, row[0])
            self._conn.execute(
                "UPDATE secrets SET uses = uses + 1 WHERE scope = ? AND name = ?",
                (scope, name),
            )
            self._conn.commit()
            return value

    def _values(self, scope: str) -> list[tuple[str, str]]:
        if not self._enabled:
            return []
        with self._lock:
            rows = self._conn.execute(
                "SELECT name, data FROM secrets WHERE scope = ?", (scope,)
            ).fetchall()
        result = []
        for name, blob in rows:
            try:
                result.append((name, self._decrypt(scope, name, blob)))
            except SecretError:
                continue
        return result

    def redact(self, scope: str, text: str) -> str:
        if not text or not self._enabled:
            return text
        out = str(text)
        for name, value in self._values(scope):
            if not value:
                continue
            variants = {
                value,
                urllib.parse.quote(value, safe=""),
                base64.b64encode(value.encode("utf-8")).decode("ascii"),
                base64.urlsafe_b64encode(value.encode("utf-8")).decode("ascii"),
            }
            for variant in variants:
                if variant:
                    out = out.replace(variant, "[secret:%s]" % name)
        return out

    def materialize(self, scope: str, names: list[str], workspace_root: Path) -> tuple[dict[str, str], Path | None]:
        """把指定密钥写成会话工作空间 .tmp 下的临时文件，返回名称到路径映射。"""
        self._require_enabled()
        unique = []
        for name in names:
            if name not in unique:
                unique.append(name)
        if not unique:
            return {}, None
        tmp = Path(workspace_root) / ".tmp"
        tmp.mkdir(parents=True, exist_ok=True)
        secret_dir = tmp / (SECRET_TMP_PREFIX + os.urandom(8).hex())
        secret_dir.mkdir(mode=0o700, parents=False, exist_ok=False)
        try:
            mapping: dict[str, str] = {}
            for name in unique:
                value = self.get(scope, name)
                if "-----BEGIN " in value and not value.endswith("\n"):
                    value += "\n"
                path = secret_dir / ("k" + os.urandom(8).hex())
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write(value)
                mapping[name] = str(path)
            return mapping, secret_dir
        except Exception:
            shutil.rmtree(secret_dir, ignore_errors=True)
            raise

    def prepare_command(
        self, scope: str, command: str, workspace_root: Path
    ) -> tuple[str, Path | None]:
        """把命令里的 {{secret:名称}} 替换成临时密钥文件路径。"""
        text = str(command or "")
        names = PLACEHOLDER_RE.findall(text)
        if not names:
            return text, None
        mapping, secret_dir = self.materialize(scope, names, workspace_root)
        resolved = PLACEHOLDER_RE.sub(lambda m: mapping[m.group(1)], text)
        return resolved, secret_dir

    @staticmethod
    def cleanup_dir(path: Path | None) -> None:
        if path is not None:
            shutil.rmtree(path, ignore_errors=True)
