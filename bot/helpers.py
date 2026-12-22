"""Shared bot helpers: markdown formatting, callback utilities, pagination."""

import asyncio
import re
from typing import Optional
from urllib.parse import quote

import telegramify_markdown
from telegram import InlineKeyboardButton
from telegram.helpers import escape_markdown

MD2 = "MarkdownV2"

# What makes Telegram turn plain text into a link by itself: a dot or slash inside an
# address, or the sign before a name, tag or command. Not a sign followed by a space,
# nor the # of a keycap emoji.
_AUTO_LINK_RE = re.compile(r"([.@#/])(?=[^\s\uFE0F\u20E3])")
# An address in a description. Without https:// or www. it needs a slash, and a letter after
# its last dot: "9.5/10" and "$4.99/month" are not addresses.
_URL_RE = re.compile(r"(?:https?://|www\.)\S+|\b[\w-]+(?:\.[\w-]+)*\.[^\W\d_][\w-]+/\S*", re.IGNORECASE)

_GITHUB_REPO = "GHJJ123/brainrotguard"
_UPDATE_CHECK_INTERVAL = 43200  # 12 hours


def _md(text: str) -> str:
    """Convert markdown to Telegram MarkdownV2 format."""
    try:
        return telegramify_markdown.markdownify(text)
    except Exception:
        return text


def _answer_bg(query, text: str = "") -> None:
    """Fire answerCallbackQuery in background so it never blocks the message edit."""
    async def _do():
        try:
            await query.answer(text)
        except Exception:
            pass
    asyncio.create_task(_do())


def _nav_row(page: int, total: int, page_size: int, callback_prefix: str,
             back_label: str = "Back", next_label: str = "Next") -> list | None:
    """Build a pagination nav row with Back/Next buttons (disabled placeholders when at bounds).

    Returns a list of two InlineKeyboardButtons, or None if everything fits on one page.
    callback_prefix should produce valid callback_data when appended with :{page}.
    """
    if total <= page_size:
        return None
    end = min((page + 1) * page_size, total)
    has_next = end < total
    return [
        InlineKeyboardButton(f"\u25c0 {back_label}", callback_data=f"{callback_prefix}:{page - 1}") if page > 0
        else InlineKeyboardButton(" ", callback_data="noop"),
        InlineKeyboardButton(f"{next_label} \u25b6", callback_data=f"{callback_prefix}:{page + 1}") if has_next
        else InlineKeyboardButton(" ", callback_data="noop"),
    ]


async def _edit_msg(query, text: str, markup=None, disable_preview: bool = False) -> None:
    """Edit a callback query message, silently ignoring timeouts/conflicts."""
    try:
        await query.edit_message_text(
            text=text, parse_mode=MD2, reply_markup=markup,
            disable_web_page_preview=disable_preview,
        )
    except Exception:
        pass


def _channel_md_link(name: str, channel_id: Optional[str] = None) -> str:
    """Build a markdown link to a YouTube channel page, falling back to search."""
    if channel_id:
        return f"[{name}](https://www.youtube.com/channel/{channel_id})"
    return f"[{name}](https://www.youtube.com/results?search_query={quote(name)})"


def _unlinked(text: str) -> str:
    """The same visible text, with nothing in it that Telegram makes tappable by itself.

    A zero-width space goes in where an address, @name, #tag or /command would be recognized.
    """
    return _AUTO_LINK_RE.sub("\\1\u200b", text)


def _literal(text: str) -> str:
    """Text for a MarkdownV2 message that shows exactly as written: no links, no formatting."""
    return escape_markdown(_unlinked(text), version=2)


def _channel_link(name: str, channel_id: Optional[str] = None) -> str:
    """MarkdownV2 link to a YouTube channel page, falling back to search, with the name shown literally."""
    if channel_id:
        url = f"https://www.youtube.com/channel/{channel_id}"
    else:
        url = f"https://www.youtube.com/results?search_query={quote(name)}"
    return f"[{_literal(name)}]({escape_markdown(url, version=2, entity_type='text_link')})"


def _description_excerpt(description: Optional[str], limit: int = 300) -> str:
    """The start of a video's description on one line, without links; "" if no words are left.

    limit counts UTF-16 units, as Telegram does, with the zero-width spaces _unlinked will add.
    """
    text = " ".join(_URL_RE.sub(" ", description or "").replace("\u200b", "").split())
    encoded = _unlinked(text).encode("utf-16-le")
    if len(encoded) > limit * 2:
        # One unit is for the ellipsis. "ignore" drops an emoji cut in half.
        start = encoded[:(limit - 1) * 2].decode("utf-16-le", "ignore").replace("\u200b", "")
        if text[len(start)] != " ":
            # Drop the word that was cut, unless that would drop most of the text:
            # some languages hardly use spaces.
            last_space = start.rfind(" ")
            if last_space > len(start) // 2:
                start = start[:last_space]
        # A sign right before the ellipsis would get a zero-width space too.
        text = start.rstrip(" .@#/") + "…"
    return text if any(ch.isalnum() for ch in text) else ""
