"""
Telegram Notification Module with Automatic Credential Redaction,
UTF-16 Caption Overflow Splitting, and Plain-Text Entity Fallback for Public CI Safety.
"""

import html
import os
import re
import urllib.parse
from typing import List, Optional

import requests

from config import TELEGRAM_API_BASE_URL

# Telegram Bot API enforces limits in UTF-16 code units:
# - sendMessage text: 4096 UTF-16 code units
# - sendDocument caption: 1024 UTF-16 code units
TELEGRAM_MAX_MESSAGE_UTF16 = 3900
TELEGRAM_MAX_CAPTION_UTF16 = 960
DEFAULT_SHORT_DOC_CAPTION = (
    "📎 完整交互式 HTML 战报附件（点击在浏览器打开查看净值曲线与逐笔审计明细）"
)

_HTML_TAG_RE = re.compile(r"<[^>]+>")


def utf16_len(text: Optional[str]) -> int:
    """Return length of string in UTF-16 code units (matching Telegram Bot API counting)."""
    if not text:
        return 0
    return len(text.encode("utf-16-le")) // 2


def strip_html_tags(text: Optional[str]) -> str:
    """Convert Telegram HTML message to clean plain text for entity-parse fallback."""
    if not text:
        return ""
    without_tags = _HTML_TAG_RE.sub("", text)
    return html.unescape(without_tags)


def split_message_chunks(message: str, max_utf16: int = TELEGRAM_MAX_MESSAGE_UTF16) -> List[str]:
    """Split a long message along line boundaries so every chunk fits within max_utf16."""
    if utf16_len(message) <= max_utf16:
        return [message]

    chunks: List[str] = []
    current_lines: List[str] = []
    current_len = 0

    for line in message.split("\n"):
        line_len = utf16_len(line)
        sep_len = 1 if current_lines else 0
        if current_lines and (current_len + sep_len + line_len > max_utf16):
            chunks.append("\n".join(current_lines))
            current_lines = []
            current_len = 0

        if line_len <= max_utf16:
            current_lines.append(line)
            current_len += (1 if len(current_lines) > 1 else 0) + line_len
        else:
            # Hard-split an abnormally long single line
            buf = []
            buf_len = 0
            for ch in line:
                ch_len = utf16_len(ch)
                if buf and buf_len + ch_len > max_utf16:
                    chunks.append("".join(buf))
                    buf = [ch]
                    buf_len = ch_len
                else:
                    buf.append(ch)
                    buf_len += ch_len
            if buf:
                current_lines = ["".join(buf)]
                current_len = buf_len

    if current_lines:
        chunks.append("\n".join(current_lines))

    return chunks or [message]


class TelegramNotifier:
    """Telegram notifier that masks tokens and chat IDs in all error/diagnostic output."""

    def __init__(self, bot_token: Optional[str] = None, chat_id: Optional[str] = None):
        raw_token = bot_token if bot_token is not None else os.getenv("TELEGRAM_BOT_TOKEN", "")
        raw_chat_id = chat_id if chat_id is not None else os.getenv("TELEGRAM_CHAT_ID", "")
        self.bot_token = str(raw_token).strip().strip('"').strip("'") if raw_token else ""
        self.chat_id = str(raw_chat_id).strip().strip('"').strip("'") if raw_chat_id else ""
        base = os.getenv("TELEGRAM_API_BASE_URL", TELEGRAM_API_BASE_URL).rstrip("/")
        self.base_url = f"{base}/bot{self.bot_token}"

    @property
    def is_configured(self) -> bool:
        """Return True when both bot_token and chat_id are non-empty."""
        return bool(self.bot_token and self.chat_id)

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

    def _post_single_message(self, chunk: str, parse_mode: Optional[str]) -> bool:
        """Post one <=4096 UTF-16 message chunk with automatic plain-text fallback on entity parse error."""
        url = f"{self.base_url}/sendMessage"
        payload = {
            "chat_id": self.chat_id,
            "text": chunk,
            "disable_web_page_preview": True,
        }
        if parse_mode:
            payload["parse_mode"] = parse_mode

        try:
            resp = requests.post(url, json=payload, timeout=10)
            if resp.status_code == 200:
                return True

            safe_err = self._redact(resp.text)
            if resp.status_code == 400 and parse_mode and "can't parse entities" in safe_err.lower():
                print("⚠️ Telegram HTML 标签解析失败，自动降级为纯文本重发...")
                fallback_payload = {
                    "chat_id": self.chat_id,
                    "text": strip_html_tags(chunk),
                    "disable_web_page_preview": True,
                }
                retry_resp = requests.post(url, json=fallback_payload, timeout=10)
                if retry_resp.status_code == 200:
                    return True
                safe_err = self._redact(retry_resp.text)
                print(f"⚠️ Telegram 纯文本重发失败: HTTP {retry_resp.status_code} - {safe_err}")
                return False

            print(f"⚠️ Telegram 发送失败: HTTP {resp.status_code} - {safe_err}")
            return False
        except Exception as exc:
            print(f"⚠️ Telegram 发送异常: {self._redact(exc)}")
            return False

    def send(self, message: str, parse_mode: Optional[str] = "HTML") -> bool:
        """Send a text message (auto-chunking if >4096 UTF-16 units) without leaking credentials."""
        if not self.is_configured:
            print("⚠️ Telegram 未配置 (缺少 BOT_TOKEN 或 CHAT_ID)")
            return False

        chunks = split_message_chunks(message, TELEGRAM_MAX_MESSAGE_UTF16)
        all_ok = True
        for chunk in chunks:
            if not self._post_single_message(chunk, parse_mode=parse_mode):
                all_ok = False
        return all_ok

    def send_signal(self, signal_message: str) -> bool:
        """Send plain-text trading signal notification."""
        return self.send(signal_message, parse_mode=None)

    def _post_raw_document(
        self,
        file_path: str,
        caption: Optional[str],
        parse_mode: Optional[str],
    ) -> requests.Response:
        """Execute a single multipart sendDocument HTTP POST."""
        url = f"{self.base_url}/sendDocument"
        with open(file_path, "rb") as f:
            files = {"document": f}
            payload = {"chat_id": self.chat_id}
            if caption:
                payload["caption"] = caption
            if parse_mode and caption:
                payload["parse_mode"] = parse_mode
            return requests.post(url, data=payload, files=files, timeout=25)

    def send_document(
        self,
        file_path: str,
        caption: Optional[str] = None,
        parse_mode: Optional[str] = "HTML",
        short_caption: Optional[str] = None,
    ) -> bool:
        """
        Send a document attachment to Telegram safely.
        If caption exceeds Telegram's 1,024 UTF-16 caption limit (e.g. 5-asset portfolio report),
        automatically delivers the full rich summary via sendMessage first, followed by the file attachment.
        """
        if not self.is_configured:
            print("⚠️ Telegram 未配置 (缺少 BOT_TOKEN 或 CHAT_ID)")
            return False

        attachment_caption = short_caption or DEFAULT_SHORT_DOC_CAPTION

        # Proactive split when caption exceeds safe UTF-16 threshold for sendDocument
        if caption and utf16_len(caption) > TELEGRAM_MAX_CAPTION_UTF16:
            print(
                f"ℹ️ 战报摘要长度 ({utf16_len(caption)} UTF-16 字符) 超过 Telegram 附件上限 (1024)，"
                "自动切换为「完整文字战报 + HTML 附件」双消息推送..."
            )
            text_ok = self.send(caption, parse_mode=parse_mode)
            try:
                doc_resp = self._post_raw_document(file_path, caption=attachment_caption, parse_mode=None)
                if doc_resp.status_code == 200:
                    return text_ok
                safe_err = self._redact(doc_resp.text)
                print(f"⚠️ Telegram 发送文档附件失败: HTTP {doc_resp.status_code} - {safe_err}")
                return False
            except Exception as exc:
                print(f"⚠️ Telegram 发送文档异常: {self._redact(exc)}")
                return False

        try:
            resp = self._post_raw_document(file_path, caption=caption, parse_mode=parse_mode)
            if resp.status_code == 200:
                return True

            safe_err = self._redact(resp.text)
            err_lower = safe_err.lower()

            # Reactive fallback 1: Telegram rejected caption length
            if resp.status_code == 400 and caption and (
                "caption is too long" in err_lower or "media_caption_too_long" in err_lower
            ):
                print("ℹ️ Telegram 提示附件 Caption 超长，自动降级为「文字消息 + HTML 附件」分步发送...")
                text_ok = self.send(caption, parse_mode=parse_mode)
                retry_doc = self._post_raw_document(file_path, caption=attachment_caption, parse_mode=None)
                return bool(text_ok and retry_doc.status_code == 200)

            # Reactive fallback 2: HTML entity parse error in caption
            if resp.status_code == 400 and caption and parse_mode and "can't parse entities" in err_lower:
                print("⚠️ Telegram 附件 Caption HTML 解析失败，自动去除标签重试...")
                retry_doc = self._post_raw_document(
                    file_path,
                    caption=strip_html_tags(caption),
                    parse_mode=None,
                )
                if retry_doc.status_code == 200:
                    return True
                safe_err = self._redact(retry_doc.text)
                err_lower = safe_err.lower()

            print(f"⚠️ Telegram 发送文档失败: HTTP {resp.status_code} - {safe_err}")
            if "chat not found" in err_lower:
                print("ℹ️ [排查建议] 请确认已在 Telegram 激活 Bot (/start) 且 GitHub Secrets 中 TELEGRAM_CHAT_ID 配置正确。")
            elif "bot was kicked" in err_lower:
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
