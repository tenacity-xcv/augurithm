"""Persistent state of the bot: spend ledger, one record per question, sealed details.

The state lives in a directory that the GitHub workflow checks out from the `state`
branch and pushes back after every question, so nothing is lost if a run is cut off.

Privacy rule: while a question is still open, nothing about our forecast (values,
reasoning, research) may appear in the public repository or in the public logs. Such
details are written encrypted ("sealed") and only decrypted after the question closed.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from cryptography.fernet import Fernet, InvalidToken

logger = logging.getLogger(__name__)

UTC = timezone.utc


def utcnow() -> datetime:
    return datetime.now(UTC)


def iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).isoformat(timespec="seconds")


def parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _seal_key(secret: str) -> bytes:
    digest = hashlib.sha256(b"forecast-bot-seal-v1:" + secret.encode("utf-8")).digest()
    return base64.urlsafe_b64encode(digest)


class State:
    def __init__(self, root: str | os.PathLike[str], seal_secret: str | None = None):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / "spend").mkdir(exist_ok=True)
        (self.root / "questions").mkdir(exist_ok=True)
        (self.root / "sealed").mkdir(exist_ok=True)
        self._fernet = Fernet(_seal_key(seal_secret)) if seal_secret else None
        self._git_enabled = os.getenv("BOT_STATE_PUSH", "0") == "1"

    # ------------------------------------------------------------------ spend ledger
    def record_spend(self, entry: dict[str, Any]) -> None:
        entry = dict(entry)
        entry.setdefault("ts", iso(utcnow()))
        month = entry["ts"][:7]
        path = self.root / "spend" / f"{month}.jsonl"
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, separators=(",", ":"), sort_keys=True) + "\n")

    def spend_entries(self, start: datetime | None = None, end: datetime | None = None) -> Iterator[dict[str, Any]]:
        for path in sorted((self.root / "spend").glob("*.jsonl")):
            month = path.stem  # YYYY-MM
            if start is not None and month < iso(start)[:7]:
                continue
            if end is not None and month > iso(end)[:7]:
                continue
            with open(path, encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        entry = json.loads(line)
                    except json.JSONDecodeError:
                        logger.warning("skipping corrupt ledger line in %s", path.name)
                        continue
                    ts = parse_iso(entry.get("ts"))
                    if ts is None:
                        continue
                    if start is not None and ts < start:
                        continue
                    if end is not None and ts >= end:
                        continue
                    yield entry

    def spent_between(self, start: datetime, end: datetime) -> float:
        return float(sum(e.get("usd", 0.0) for e in self.spend_entries(start, end)))

    # ------------------------------------------------------------- question records
    def _question_path(self, question_id: int) -> Path:
        return self.root / "questions" / f"{int(question_id)}.json"

    def load_question(self, question_id: int) -> dict[str, Any] | None:
        path = self._question_path(question_id)
        if not path.exists():
            return None
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            logger.warning("corrupt question record %s", path.name)
            return None

    def save_question(self, record: dict[str, Any]) -> None:
        path = self._question_path(record["question_id"])
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(record, indent=1, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")
        tmp.replace(path)

    def all_questions(self) -> list[dict[str, Any]]:
        records = []
        for path in sorted((self.root / "questions").glob("*.json")):
            try:
                records.append(json.loads(path.read_text(encoding="utf-8")))
            except json.JSONDecodeError:
                logger.warning("corrupt question record %s", path.name)
        return records

    # ---------------------------------------------------------------- sealed details
    @property
    def can_seal(self) -> bool:
        return self._fernet is not None

    def _sealed_path(self, question_id: int) -> Path:
        return self.root / "sealed" / f"{int(question_id)}.bin"

    def write_sealed(self, question_id: int, detail: dict[str, Any]) -> bool:
        if self._fernet is None:
            return False
        blob = self._fernet.encrypt(json.dumps(detail, ensure_ascii=False).encode("utf-8"))
        self._sealed_path(question_id).write_bytes(blob)
        return True

    def read_sealed(self, question_id: int) -> dict[str, Any] | None:
        path = self._sealed_path(question_id)
        if self._fernet is None or not path.exists():
            return None
        try:
            return json.loads(self._fernet.decrypt(path.read_bytes()).decode("utf-8"))
        except (InvalidToken, json.JSONDecodeError):
            logger.warning("cannot open sealed detail for question %s", question_id)
            return None

    def has_sealed(self, question_id: int) -> bool:
        return self._sealed_path(question_id).exists()

    def drop_sealed(self, question_id: int) -> None:
        path = self._sealed_path(question_id)
        if path.exists():
            # Truncate instead of unlink: works on every filesystem and is removed by git add -A.
            path.unlink()

    # ------------------------------------------------------------------ generic json
    def load_json(self, name: str, default: Any) -> Any:
        path = self.root / name
        if not path.exists():
            return default
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return default

    def save_json(self, name: str, obj: Any) -> None:
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(obj, indent=1, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")
        tmp.replace(path)

    def save_text(self, name: str, text: str) -> None:
        (self.root / name).write_text(text, encoding="utf-8")

    # ---------------------------------------------------------------------- git sync
    def sync(self, message: str) -> bool:
        """Commit and push the state directory. Never raises; returns success."""
        if not self._git_enabled:
            return False
        try:
            def git(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
                return subprocess.run(
                    ["git", *args], cwd=self.root, check=check, capture_output=True, text=True, timeout=120
                )

            git("add", "-A")
            if git("diff", "--cached", "--quiet", check=False).returncode == 0:
                return True
            git("commit", "-q", "-m", message)
            for attempt in range(3):
                push = git("push", "-q", check=False)
                if push.returncode == 0:
                    return True
                git("pull", "-q", "--rebase", check=False)
            logger.warning("state push failed: %s", push.stderr.strip()[:300])
            return False
        except Exception as exc:  # noqa: BLE001 - state sync must never break forecasting
            logger.warning("state sync failed: %s", type(exc).__name__)
            return False


def trace_without_message(exc: BaseException) -> str:
    """Where an exception happened, without its message. Logs of a public repository
    are public, and an exception message can contain text derived from a forecast."""
    import os
    import traceback

    frames = traceback.extract_tb(exc.__traceback__)[-6:]
    where = " <- ".join(f"{os.path.basename(f.filename)}:{f.lineno} {f.name}" for f in reversed(frames))
    return f"{type(exc).__name__} at {where or 'unknown location'}"
