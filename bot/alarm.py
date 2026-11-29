"""Make failures visible: every problem that needs a human opens (or updates) a
GitHub issue that mentions the repository owner. Outside GitHub Actions the alarm is
only logged.

Alarms carry no forecast content, only what went wrong.
"""

from __future__ import annotations

import logging
import os
from datetime import timedelta
from typing import Any

import requests

from .state import State, iso, parse_iso, utcnow

logger = logging.getLogger(__name__)

LABEL = "bot-alarm"
REMIND_AFTER = timedelta(hours=12)
API = "https://api.github.com"


class Alarms:
    def __init__(self, state: State):
        self.state = state
        self.repo = os.getenv("GITHUB_REPOSITORY")
        self.token = os.getenv("GITHUB_TOKEN")
        self.owner = os.getenv("GITHUB_REPOSITORY_OWNER")
        self.run_url = None
        if self.repo and os.getenv("GITHUB_RUN_ID"):
            self.run_url = f"https://github.com/{self.repo}/actions/runs/{os.getenv('GITHUB_RUN_ID')}"
        self._book: dict[str, Any] = state.load_json("alarms.json", {})
        self.raised_now: list[str] = []

    @property
    def enabled(self) -> bool:
        return bool(self.repo and self.token)

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }

    def _save(self) -> None:
        self.state.save_json("alarms.json", self._book)

    def active(self) -> dict[str, Any]:
        return {k: v for k, v in self._book.items() if v.get("open")}

    def raise_alarm(self, key: str, title: str, body: str) -> None:
        """Open an issue for `key`, or add a reminder comment if one is already open."""
        now = utcnow()
        self.raised_now.append(key)
        logger.error("ALARM %s: %s", key, title)
        entry = self._book.get(key, {})
        entry.update({"title": title, "last_seen": iso(now), "count": int(entry.get("count", 0)) + 1})
        entry.setdefault("first_seen", iso(now))
        mention = f"@{self.owner} " if self.owner else ""
        text = f"{mention}{body}"
        if self.run_url:
            text += f"\n\nRun: {self.run_url}"
        if self.enabled:
            try:
                if entry.get("open") and entry.get("issue"):
                    last = parse_iso(entry.get("last_comment"))
                    if last is None or now - last >= REMIND_AFTER:
                        self._post(f"/repos/{self.repo}/issues/{entry['issue']}/comments", {"body": f"Still happening.\n\n{text}"})
                        entry["last_comment"] = iso(now)
                else:
                    self._ensure_label()
                    issue = self._post(
                        f"/repos/{self.repo}/issues",
                        {"title": f"Bot alarm: {title}", "body": text, "labels": [LABEL]},
                    )
                    entry.update({"issue": issue.get("number"), "open": True, "last_comment": iso(now)})
            except Exception as exc:  # noqa: BLE001 - alerting must not break the run
                logger.warning("could not write GitHub issue: %s", type(exc).__name__)
                entry.setdefault("open", True)
        else:
            entry["open"] = True
        self._book[key] = entry
        self._save()

    def clear(self, key: str, note: str = "Resolved: the problem did not occur in the latest run.") -> None:
        entry = self._book.get(key)
        if not entry or not entry.get("open"):
            return
        entry["open"] = False
        entry["cleared"] = iso(utcnow())
        if self.enabled and entry.get("issue"):
            try:
                self._post(f"/repos/{self.repo}/issues/{entry['issue']}/comments", {"body": note})
                requests.patch(
                    f"{API}/repos/{self.repo}/issues/{entry['issue']}",
                    headers=self._headers(),
                    json={"state": "closed"},
                    timeout=30,
                ).raise_for_status()
            except Exception as exc:  # noqa: BLE001
                logger.warning("could not close GitHub issue: %s", type(exc).__name__)
        self._book[key] = entry
        self._save()

    def _ensure_label(self) -> None:
        try:
            requests.post(
                f"{API}/repos/{self.repo}/labels",
                headers=self._headers(),
                json={"name": LABEL, "color": "B60205", "description": "Raised by the bot"},
                timeout=30,
            )  # 422 = exists already; any other problem shows up when the issue is created
        except requests.RequestException:
            pass

    def _post(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        response = requests.post(f"{API}{path}", headers=self._headers(), json=payload, timeout=30)
        response.raise_for_status()
        return response.json()
