"""Telegram Bot API notifications and authorized administrator command handling."""

from __future__ import annotations

import logging
from typing import Any, Optional

import httpx

from app.core.config import Settings
from app.core.logging import sanitize_text

logger = logging.getLogger(__name__)


class TelegramNotifier:
    """Sends sanitized operational notifications and validates authorized admin commands.

    Never transmits Instagram passwords, access tokens, API tokens, or session files.
    """

    def __init__(
        self,
        settings: Settings,
        client: Optional[httpx.Client] = None,
    ) -> None:
        self.settings = settings
        self._external_client = client

    @property
    def is_configured(self) -> bool:
        return bool(self.settings.telegram_bot_token and self.settings.telegram_chat_id)

    def _sanitize(self, text: str) -> str:
        return sanitize_text(text, self.settings.sensitive_values())

    def send_message(self, text: str, *, chat_id: Optional[str] = None) -> bool:
        """Send a plain-text Telegram message. Returns True on delivery, False if unconfigured/failed."""
        target_chat = chat_id or self.settings.telegram_chat_id
        if not self.settings.telegram_bot_token or not target_chat:
            logger.debug("Telegram not configured; skipping notification.")
            return False

        safe_text = self._sanitize(text)[:4096]
        url = f"https://api.telegram.org/bot{self.settings.telegram_bot_token}/sendMessage"
        payload = {
            "chat_id": target_chat,
            "text": safe_text,
            "disable_web_page_preview": True,
        }

        client = self._external_client or httpx.Client(timeout=15.0)
        close_after = self._external_client is None
        try:
            resp = client.post(url, json=payload)
            if resp.status_code != 200:
                logger.warning("Telegram sendMessage failed with HTTP %s", resp.status_code)
                return False
            return True
        except httpx.HTTPError as exc:
            logger.warning("Telegram sendMessage network error: %s", self._sanitize(str(exc)))
            return False
        finally:
            if close_after:
                client.close()

    # --- Structured Notification Templates (Section 11) ---

    def notify_published(
        self,
        *,
        source_shortcode: str,
        destination_url: Optional[str],
        published_count: int,
        total_count: int,
        remaining_count: int,
    ) -> bool:
        dest_display = destination_url or "(confirmed without permalink)"
        msg = (
            "Instagram Migration\n\n"
            "Status: Published\n"
            f"Source: {source_shortcode}\n"
            f"Destination: {dest_display}\n"
            f"Progress: {published_count} / {total_count}\n"
            f"Remaining: {remaining_count}"
        )
        return self.send_message(msg)

    def notify_failed(
        self,
        *,
        source_shortcode: str,
        error_code: str,
        error_message: str,
        attempts: int,
    ) -> bool:
        msg = (
            "Instagram Migration — Publication Failed\n\n"
            f"Source: {source_shortcode}\n"
            f"Error Code: {error_code}\n"
            f"Attempts: {attempts}\n"
            f"Detail: {self._sanitize(error_message)[:500]}\n\n"
            "Inspect the migration dashboard to retry or skip this video."
        )
        return self.send_message(msg)

    def notify_awaiting_approval(
        self,
        *,
        migration_id: int,
        source_shortcode: str,
        caption_preview: str,
        dashboard_url: str = "",
    ) -> bool:
        link_line = f"\nDashboard: {dashboard_url}" if dashboard_url else ""
        snippet = self._sanitize(caption_preview).strip()[:240] or "(no caption)"
        msg = (
            "Instagram Migration — Ready for Manual Approval\n\n"
            f"Record: #{migration_id} ({source_shortcode})\n"
            f"Caption: {snippet}\n\n"
            "Preview the prepared video in the dashboard, publish it on Instagram, "
            f"and click Approve to confirm.{link_line}"
        )
        return self.send_message(msg)

    def notify_intervention_required(
        self,
        *,
        category: str,
        reason: str,
        source_shortcode: Optional[str] = None,
    ) -> bool:
        source_line = f"Affected video: {source_shortcode}\n" if source_shortcode else ""
        msg = (
            "Instagram Migration — Action Required\n\n"
            "Publishing has been paused because Instagram requires account verification "
            "or administrator attention.\n\n"
            f"Category: {category}\n"
            f"{source_line}"
            f"Reason: {self._sanitize(reason)[:500]}\n\n"
            "Open Instagram and resolve the issue manually. Then access the migration "
            "dashboard to resume.\n\n"
            "No additional publication attempts will be made while the system is paused."
        )
        return self.send_message(msg)

    def notify_paused(self, *, reason: str, automatic: bool = False) -> bool:
        title = (
            "Instagram Migration — Automatically Paused"
            if automatic
            else "Instagram Migration — Paused"
        )
        msg = (
            f"{title}\n\n"
            f"Reason: {self._sanitize(reason)[:500]}\n\n"
            "No additional publication attempts will be made until resumed."
        )
        return self.send_message(msg)

    def notify_resumed(self, *, actor: str = "administrator") -> bool:
        msg = (
            "Instagram Migration — Resumed\n\n"
            f"Migration scheduling has been resumed by {actor}."
        )
        return self.send_message(msg)

    def notify_low_disk_space(self, *, free_mb: float, threshold_mb: int) -> bool:
        msg = (
            "Instagram Migration — Low VPS Disk Space\n\n"
            f"Available Space: {free_mb:.1f} MB\n"
            f"Configured Threshold: {threshold_mb} MB\n\n"
            "Downloading and importing have been suspended until disk space is freed."
        )
        return self.send_message(msg)

    def notify_worker_unavailable(self, *, detail: str) -> bool:
        msg = (
            "Instagram Migration — Worker Unavailable\n\n"
            f"Detail: {self._sanitize(detail)[:500]}"
        )
        return self.send_message(msg)

    def notify_migration_completed(self, *, published_count: int, total_count: int) -> bool:
        msg = (
            "Instagram Migration — Completed\n\n"
            f"Published: {published_count} / {total_count}\n"
            "All eligible videos in the migration queue have been processed."
        )
        return self.send_message(msg)

    def notify_daily_summary(
        self,
        *,
        total: int,
        published: int,
        remaining: int,
        failed: int,
        needs_review: int,
        completion_pct: float,
        free_disk_mb: float,
        is_paused: bool,
        last_error: Optional[str] = None,
    ) -> bool:
        state_str = "PAUSED" if is_paused else "ACTIVE"
        err_line = f"\nLast Error: {self._sanitize(last_error)[:200]}" if last_error else ""
        msg = (
            "Instagram Migration — Daily Summary\n\n"
            f"State: {state_str}\n"
            f"Progress: {published} / {total} ({completion_pct:.1f}%)\n"
            f"Remaining: {remaining}\n"
            f"Failed: {failed}\n"
            f"Needs Review: {needs_review}\n"
            f"Free Disk Space: {free_disk_mb:.1f} MB"
            f"{err_line}"
        )
        return self.send_message(msg)

    # --- Authorized Admin Command Access Control ---

    def is_authorized_admin(self, user_id: Optional[int]) -> bool:
        """Strictly verify Telegram sender ID against explicitly authorized admin IDs."""
        if user_id is None:
            return False
        allowed = self.settings.authorized_telegram_admin_ids
        return bool(allowed) and int(user_id) in allowed

    def parse_webhook_command(self, update: dict[str, Any]) -> tuple[Optional[int], Optional[str], Optional[str]]:
        """Extract (user_id, chat_id, normalized_command) from a Telegram Update JSON payload."""
        message = update.get("message") or update.get("edited_message")
        if not isinstance(message, dict):
            return None, None, None
        sender = message.get("from") or {}
        chat = message.get("chat") or {}
        text = str(message.get("text") or "").strip()
        if not text.startswith("/"):
            return sender.get("id"), str(chat.get("id") or ""), None
        cmd = text.split()[0].split("@")[0].lower()
        user_id = sender.get("id")
        chat_id = str(chat.get("id")) if chat.get("id") is not None else None
        return (int(user_id) if user_id is not None else None), chat_id, cmd
