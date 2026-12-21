"""
Telegram Notification Module with Automatic Credential Redaction for Public CI Safety.
"""

import os
import urllib.parse
from typing import Optional

import requests

from config import TELEGRAM_API_BASE_URL


class TelegramNotifier:
    """Telegram notifier that masks tokens and chat IDs in all error/diagnostic output."""

    def __init__(self, bot_token: Optional[str] = None, chat_id: Optional[str] = None):
        raw_token = bot_token or os.getenv("TELEGRAM_BOT_TOKEN", "")
        raw_chat_id = chat_id or os.getenv("TELEGRAM_CHAT_ID", "")
        self.bot_token = str(raw_token).strip().strip('"').strip("'") if raw_token else ""
        self.chat_id = str(raw_chat_id).strip().strip('"').strip("'") if raw_chat_id else ""
        base = os.getenv("TELEGRAM_API_BASE_URL", TELEGRAM_API_BASE_URL).rstrip("/")
        self.base_url = f"{base}/bot{self.bot_token}"

    def _redact(self, text: object) -> str:
        """Strip bot_token and chat_id (raw or URL-encoded) from any logged text."""
        msg = str(text or "")
        for secret in (self.bot_token, self.chat_id):
            if secret and len(secret) >= 4:
                msg = msg.replace(secret, "***")
                encoded = urllib.parse.quote(secret, safe="")
                if encoded and encoded != secret:
                    msg = msg.replace(encoded, "***")
        return msg

    def send(self, message: str, parse_mode: Optional[str] = "HTML") -> bool:
        """Send a text message to Telegram without leaking credentials on HTTP/network errors."""
        if not self.bot_token or not self.chat_id:
            print("⚠️ Telegram 未配置 (缺少 BOT_TOKEN 或 CHAT_ID)")
            return False

        url = f"{self.base_url}/sendMessage"
        payload = {
            "chat_id": self.chat_id,
            "text": message,
            "disable_web_page_preview": True,
        }
        if parse_mode:
            payload["parse_mode"] = parse_mode

        try:
            resp = requests.post(url, json=payload, timeout=10)
            if resp.status_code == 200:
                return True
            print(f"⚠️ Telegram 发送失败: HTTP {resp.status_code} - {self._redact(resp.text)}")
            return False
        except Exception as exc:
            print(f"⚠️ Telegram 发送异常: {self._redact(exc)}")
            return False

    def send_signal(self, signal_message: str) -> bool:
        """Send plain-text trading signal notification."""
        return self.send(signal_message, parse_mode=None)

    def send_document(
        self,
        file_path: str,
        caption: Optional[str] = None,
        parse_mode: Optional[str] = "HTML",
    ) -> bool:
        """Send a document/file attachment to Telegram safely."""
        if not self.bot_token or not self.chat_id:
            print("⚠️ Telegram 未配置 (缺少 BOT_TOKEN 或 CHAT_ID)")
            return False

        url = f"{self.base_url}/sendDocument"
        try:
            with open(file_path, "rb") as f:
                files = {"document": f}
                payload = {"chat_id": self.chat_id}
                if caption:
                    payload["caption"] = caption
                if parse_mode:
                    payload["parse_mode"] = parse_mode
                resp = requests.post(url, data=payload, files=files, timeout=20)
                if resp.status_code == 200:
                    return True
                safe_err = self._redact(resp.text)
                print(f"⚠️ Telegram 发送文档失败: HTTP {resp.status_code} - {safe_err}")
                if "chat not found" in safe_err.lower():
                    print("ℹ️ [排查建议] 请确认已在 Telegram 激活 Bot (/start) 且 GitHub Secrets 中 TELEGRAM_CHAT_ID 配置正确。")
                elif "bot was kicked" in safe_err.lower():
                    print("ℹ️ [排查建议] Bot 已被移出群组/频道，请重新添加。")
                return False
        except Exception as exc:
            print(f"⚠️ Telegram 发送文档异常: {self._redact(exc)}")
            return False


def send_telegram_message(message: str) -> bool:
    """Convenience wrapper using environment credentials."""
    notifier = TelegramNotifier()
    return notifier.send_signal(message)


def send_telegram_document(
    file_path: str,
    caption: Optional[str] = None,
    parse_mode: Optional[str] = "HTML",
) -> bool:
    """Convenience wrapper for sending file attachments."""
    notifier = TelegramNotifier()
    return notifier.send_document(file_path, caption, parse_mode)
