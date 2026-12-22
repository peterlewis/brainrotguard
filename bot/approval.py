"""Approval mixin: video request notifications, auto-approve, child selector, profile deletion."""

import logging
import re
import time
from io import BytesIO
from urllib.parse import urlparse

import aiohttp
import httpx
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import TimedOut
from telegram.helpers import escape_markdown

from bot.helpers import (
    _md, _answer_bg, _edit_msg, _literal, _unlinked, _channel_link, _description_excerpt, MD2,
)
from i18n import format_full_date
from youtube.extractor import format_duration, THUMB_ALLOWED_HOSTS

logger = logging.getLogger(__name__)


def _reply_timed_out(error: Exception) -> bool:
    """Whether a message went out but was not confirmed in time, so that it may have arrived.

    The library raises the same TimedOut when it could not connect, had no free
    connection or could not finish uploading, and then nothing arrived. Only the
    error underneath tells them apart.
    """
    # One case is on the wrong side: an HTTPS proxy that hangs on its CONNECT step raises the
    # same two errors, though nothing left. Telling it apart would mean working out whether a
    # proxy applies to Telegram's address. It is taken for a late reply instead, because no
    # request is lost by that: cards are still retried, and at most a reminder is missed.
    return isinstance(error, TimedOut) and isinstance(error.__cause__, httpx.ReadTimeout)


# One line of a card, in MarkdownV2 and in plain text. A card is built as a list of these, so
# that its two forms cannot drift apart. The MarkdownV2 is written directly: text from YouTube
# put through a Markdown converter would have its formatting and links carried out.
_CardLine = tuple[str, str]

_EMPTY_LINE: _CardLine = ("", "")


def _escaped(text: str) -> str:
    """The app's own words, for a MarkdownV2 message."""
    return escape_markdown(text, version=2)


def _heading_line(text: str) -> _CardLine:
    # Literal, because it can hold a profile name, and a parent can put any character in one.
    return f"*{_literal(text)}*", _unlinked(text)


def _field_line(label: str, value: str) -> _CardLine:
    return f"*{_escaped(label)}* {_literal(value)}", f"{label} {_unlinked(value)}"


class ApprovalMixin:
    """Approval-related methods extracted from BrainRotGuardBot."""

    async def notify_new_request(self, video: dict, profile_id: str = "default") -> bool:
        """Send parent a notification about a video request, and record that it was sent.

        Returns True once Telegram has confirmed the message. If it went out but was not
        confirmed in time, that is noted in _unconfirmed_cards: it may have arrived.
        """
        if not self._app:
            logger.warning("Bot not started, cannot send notification")
            return False

        video_id = video['video_id']
        key = (profile_id, video_id)
        try:
            message = await self._send_request_card(video, profile_id)
        except Exception as e:
            if _reply_timed_out(e):
                logger.warning(f"Telegram did not confirm the notification about video {video_id} in time; "
                               "it may have arrived")
                self._unconfirmed_cards[key] = time.monotonic()
            else:
                logger.error(f"Failed to notify about video {video_id}: {e}")
            return False

        self._unconfirmed_cards.pop(key, None)
        message_id = getattr(message, "message_id", None)
        try:
            self.video_store.mark_notified(video_id, profile_id, message_id)
        except Exception as e:
            # The parent has the card all the same. Remember it, so that it can be
            # recorded later instead of being sent a second time.
            logger.error(f"Sent the notification about video {video_id} but could not record it: {e}")
            self._unrecorded_cards[key] = message_id
        else:
            self._unrecorded_cards.pop(key, None)
        return True

    def _title_and_channel_lines(self, video: dict) -> list[_CardLine]:
        name = video['channel_name']
        return [
            _field_line(self.tr('Title:'), video['title']),
            (f"*{_escaped(self.tr('Channel:'))}* {_channel_link(name, video.get('channel_id'))}",
             f"{self.tr('Channel:')} {_unlinked(name)}"),
        ]

    def _watch_line(self, url: str) -> _CardLine:
        label = self.tr('Watch on YouTube')
        return f"[{_escaped(label)}]({url})", f"{label}: {url}"

    def _request_card_lines(self, heading: str, video: dict, yt_link: str) -> list[_CardLine]:
        """What the card says about a waiting request, from its stored row alone."""
        live_status = video.get('live_status')
        is_live = live_status == "is_live"
        not_started = live_status == "is_upcoming"

        warnings = []
        if (video.get('age_limit') or 0) >= 18:
            warnings.append(f"🔞 {self.tr('Age-restricted on YouTube')}")
        if is_live:
            warnings.append(f"🔴 {self.tr('Live now')}")
        if not_started:
            warnings.append(f"🕒 {self.tr('Not started yet')}")

        lines = [_heading_line(heading), _EMPTY_LINE]
        if warnings:
            lines += [(_escaped(warning), warning) for warning in warnings]
            lines.append(_EMPTY_LINE)
        lines += self._title_and_channel_lines(video)

        if is_live:
            lines.append(_field_line(self.tr('Duration:'), self.tr('Live')))
        elif video.get('duration') or not not_started:
            lines.append(_field_line(self.tr('Duration:'), format_duration(video.get('duration'))))

        published = format_full_date(video.get('published_on'), self.locale)
        if published and not not_started:
            lines.append(_field_line(self.tr('Published:'), published))

        excerpt = _description_excerpt(video.get('description'))
        if excerpt:
            # A quote that Telegram shows collapsed until it is tapped.
            lines.append((f"**>{_literal(excerpt)}||", _unlinked(excerpt)))

        lines.append(self._watch_line(yt_link))
        return lines

    def _decided_card(self, heading: str, video: dict, duration: str = "") -> str:
        """The short MarkdownV2 card that replaces a request's card once it has been answered."""
        lines = [_heading_line(heading), _EMPTY_LINE, *self._title_and_channel_lines(video)]
        if duration:
            lines.append(_field_line(self.tr('Duration:'), duration))
        lines.append(self._watch_line(f"https://www.youtube.com/watch?v={video['video_id']}"))
        return "\n".join(markdown for markdown, _ in lines)

    async def _send_request_card(self, video: dict, profile_id: str = "default"):
        """Send the card with its Approve/Deny buttons and return the sent message.

        Raises if it cannot be sent in any form, or if a form went out but was not
        confirmed in time: another form would then be a second copy.
        """
        video_id = video['video_id']
        is_short = video.get('is_short')
        if is_short:
            yt_link = f"https://www.youtube.com/shorts/{video_id}"
        else:
            yt_link = f"https://www.youtube.com/watch?v={video_id}"

        # Include child name in notification if multiple profiles exist
        profiles = self._get_profiles()
        child_name = ""
        if len(profiles) > 1:
            p = self.video_store.get_profile(profile_id)
            child_name = p["display_name"] if p else ""

        # Check if already approved for another child
        other = self.video_store.find_video_approved_for_others(video_id, profile_id)
        cross_child_note = ""
        if other and len(profiles) > 1:
            other_profile = self.video_store.get_profile(other["profile_id"])
            other_name = other_profile["display_name"] if other_profile else self.tr("another child")
            cross_child_note = self.tr('Already approved for {name}', name=other_name)

        short_label = f" {self.tr('[SHORT]')}" if is_short else ""
        from_label = self.tr(" from {name}", name=child_name) if child_name else ""
        request_label = self.tr(
            "New Video Request{short_label}{from_label}",
            short_label=short_label,
            from_label=from_label,
        )
        lines = self._request_card_lines(request_label, video, yt_link)
        if cross_child_note:
            lines.append((f"_{_literal(cross_child_note)}_", _unlinked(cross_child_note)))
        caption = "\n".join(markdown for markdown, _ in lines)
        plain_text = "\n".join(plain for _, plain in lines)

        # Use profile_id in callback data — short enough to fit 64-byte limit
        # Format: action:profile_id:video_id (profile_id max ~20 chars)
        pid = profile_id
        buttons = [
            [InlineKeyboardButton(f"▶️ {self.tr('Watch on YouTube')}", url=yt_link)],
        ]
        # If cross-child approved, show auto-approve button
        if other and len(profiles) > 1:
            buttons.append([
                InlineKeyboardButton(f"⚡ {self.tr('Auto-approve')}", callback_data=f"autoapprove:{pid}:{video_id}"),
            ])
        buttons.extend([
            [
                InlineKeyboardButton(f"📚 {self.tr('Approve Edu')}", callback_data=f"approve_edu:{pid}:{video_id}"),
                InlineKeyboardButton(f"🎮 {self.tr('Approve Fun')}", callback_data=f"approve_fun:{pid}:{video_id}"),
            ],
            [
                InlineKeyboardButton(f"🚫 {self.tr('Deny')}", callback_data=f"deny:{pid}:{video_id}"),
            ],
            [
                InlineKeyboardButton(f"📚 {self.tr('Allow Ch Edu')}", callback_data=f"allowchan_edu:{pid}:{video_id}"),
                InlineKeyboardButton(f"🎮 {self.tr('Allow Ch Fun')}", callback_data=f"allowchan_fun:{pid}:{video_id}"),
            ],
            [
                InlineKeyboardButton(f"🔒 {self.tr('Block Channel')}", callback_data=f"blockchan:{pid}:{video_id}"),
            ],
        ])
        keyboard = InlineKeyboardMarkup(buttons)

        try:
            # Try to send with thumbnail (only fetch from known YouTube CDN domains)
            thumbnail_url = video.get('thumbnail_url')
            if thumbnail_url:
                parsed = urlparse(thumbnail_url)
                if not parsed.hostname or parsed.hostname not in THUMB_ALLOWED_HOSTS:
                    thumbnail_url = None
            if thumbnail_url:
                try:
                    timeout = aiohttp.ClientTimeout(total=5)
                    async with aiohttp.ClientSession(timeout=timeout) as session:
                        async with session.get(thumbnail_url) as resp:
                            if resp.status == 200:
                                photo_data = BytesIO(await resp.read())
                                return await self._app.bot.send_photo(
                                    chat_id=self.admin_chat_target,
                                    photo=photo_data,
                                    caption=caption,
                                    reply_markup=keyboard,
                                    parse_mode=MD2,
                                )
                except Exception as e:
                    if _reply_timed_out(e):
                        raise
                    logger.warning(f"Failed to send thumbnail: {e}")

            # Fallback: send text message without photo
            return await self._app.bot.send_message(
                chat_id=self.admin_chat_target,
                text=caption,
                reply_markup=keyboard,
                parse_mode=MD2,
            )
        except Exception as e:
            if _reply_timed_out(e):
                raise
            logger.warning(f"Markdown notification failed for video {video_id}: {e}")
            return await self._app.bot.send_message(
                chat_id=self.admin_chat_target,
                text=plain_text,
                reply_markup=keyboard,
            )

    async def _cb_child_select(self, query, update: Update, context, profile_id: str) -> None:
        """Handle child selector button press."""
        chat_id = update.effective_chat.id
        pending = self._pending_cmd.pop(chat_id, None)
        if not pending:
            await query.answer(self.tr("No pending command."))
            return

        handler_fn = pending["handler"]
        ctx = pending["context"]

        if profile_id == "__all__":
            # Execute for all profiles
            profiles = self._get_profiles()
            for p in profiles:
                cs = self._child_store(p["id"])
                await handler_fn(update, ctx, cs, p)
        else:
            p = self.video_store.get_profile(profile_id)
            if not p:
                await query.answer(self.tr("Profile not found."))
                return
            cs = self._child_store(profile_id)
            await handler_fn(update, ctx, cs, p)

        # Remove the selector message
        try:
            await query.edit_message_text(self.tr("Done."))
        except Exception:
            pass

    async def _cb_auto_approve(self, query, profile_id: str, video_id: str) -> None:
        """Handle auto-approve from cross-child notification."""
        cs = self._child_store(profile_id)
        video = cs.get_video(video_id)
        if not video or video["status"] != "pending":
            await query.answer(self.tr("No longer pending."))
            return
        # Copy category from the other profile's approval
        other = self.video_store.find_video_approved_for_others(video_id, profile_id)
        cat = other.get("category", "fun") if other else "fun"
        cs.update_status(video_id, "approved")
        cs.set_video_category(video_id, cat)

        if self.on_video_change:
            self.on_video_change()

        result_text = self._decided_card(
            self.tr('AUTO-APPROVED ({category})', category=self.cat_label(cat)), video)
        reply_markup = InlineKeyboardMarkup([[
            InlineKeyboardButton(f"↩️ {self.tr('Revoke')}", callback_data=f"revoke:{profile_id}:{video_id}"),
        ]])
        try:
            await query.edit_message_caption(caption=result_text, reply_markup=reply_markup, parse_mode=MD2)
        except Exception:
            await query.edit_message_text(text=result_text, reply_markup=reply_markup, parse_mode=MD2)

    async def _cb_resend(self, query, profile_id: str, video_id: str) -> None:
        """Resend notification for a pending video from /pending list."""
        cs = self._child_store(profile_id)
        video = cs.get_video(video_id)
        if not video or video['status'] != 'pending':
            await query.answer(self.tr("No longer pending."))
            return
        _answer_bg(query, self.tr("Resending..."))
        await self.notify_new_request(video, profile_id=profile_id)

    async def _cb_child_delete_confirm(self, query, profile_id: str) -> None:
        """Handle profile deletion confirmation."""
        p = self.video_store.get_profile(profile_id)
        if not p:
            await query.answer(self.tr("Profile not found."))
            return
        if self.video_store.delete_profile(profile_id):
            if self.on_channel_change:
                self.on_channel_change()
            await _edit_msg(query, _md(self.tr(
                "Deleted profile: **{name}** and all associated data.",
                name=p["display_name"],
            )))
        else:
            await query.answer(self.tr("Failed to delete profile."))

    async def _cb_video_action(self, query, action: str, profile_id: str, video_id: str) -> None:
        """Handle approve/deny/revoke/allowchan/blockchan/setcat actions on a video."""
        if not re.fullmatch(r'[a-zA-Z0-9_-]{11}', video_id):
            await query.answer(self.tr("Invalid callback."))
            return
        cs = self._child_store(profile_id)
        video = cs.get_video(video_id)
        if not video:
            await query.answer(self.tr("Video not found."))
            return

        # Category toggle on approved videos (no status change)
        if action in ("setcat_edu", "setcat_fun") and video["status"] == "approved":
            cat = "edu" if action == "setcat_edu" else "fun"
            cs.set_video_category(video_id, cat)
            cat_label = self.cat_label(cat)
            _answer_bg(query, self.tr("→ {category}", category=cat_label))
            toggle_cat = "edu" if cat == "fun" else "fun"
            toggle_label = f"📚 \u2192 {self.cat_label('edu', short=True)}" if toggle_cat == "edu" else f"🎮 \u2192 {self.cat_label('fun', short=True)}"
            reply_markup = InlineKeyboardMarkup([[
                InlineKeyboardButton(f"↩️ {self.tr('Revoke')}", callback_data=f"revoke:{profile_id}:{video_id}"),
                InlineKeyboardButton(toggle_label, callback_data=f"setcat_{toggle_cat}:{profile_id}:{video_id}"),
            ]])
            try:
                await query.edit_message_reply_markup(reply_markup=reply_markup)
            except Exception:
                pass
            if self.on_video_change:
                self.on_video_change()
            return

        if action == "approve" and video['status'] == 'pending':
            cs.update_status(video_id, "approved")
            cs.set_video_category(video_id, "fun")
            _answer_bg(query, self.tr("Approved!"))
            status_label = self.tr("APPROVED")
        elif action in ("approve_edu", "approve_fun") and video['status'] == 'pending':
            cat = "edu" if action == "approve_edu" else "fun"
            cs.update_status(video_id, "approved")
            cs.set_video_category(video_id, cat)
            cat_label = self.cat_label(cat)
            _answer_bg(query, f"{self.tr('Approved!')} ({cat_label})")
            status_label = f"{self.tr('APPROVED')} ({cat_label})"
        elif action == "deny" and video['status'] == 'pending':
            cs.update_status(video_id, "denied")
            _answer_bg(query, self.tr("Denied."))
            status_label = self.tr("DENIED")
        elif action == "revoke" and video['status'] == 'approved':
            cs.update_status(video_id, "denied")
            _answer_bg(query, self.tr("Revoked!"))
            status_label = self.tr("REVOKED")
        elif action == "allowchan":
            channel = video['channel_name']
            cid = video.get('channel_id')
            cs.add_channel(channel, "allowed", channel_id=cid)
            self._resolve_channel_bg(channel, cid, video_id=video_id, profile_id=profile_id)
            if video['status'] == 'pending':
                cs.update_status(video_id, "approved")
                cs.set_video_category(video_id, "fun")
                status_label = self.tr("{approved} + CHANNEL ALLOWED", approved=self.tr("APPROVED"))
            else:
                status_label = self.tr("CHANNEL ALLOWED (video already {status})", status=self.tr(video["status"]))
            _answer_bg(query, self.tr("Allowlisted: {channel}", channel=channel))
            if self.on_channel_change:
                self.on_channel_change(profile_id)
        elif action in ("allowchan_edu", "allowchan_fun"):
            cat = "edu" if action == "allowchan_edu" else "fun"
            channel = video['channel_name']
            cid = video.get('channel_id')
            cs.add_channel(channel, "allowed", channel_id=cid, category=cat)
            self._resolve_channel_bg(channel, cid, video_id=video_id, profile_id=profile_id)
            cat_label = self.cat_label(cat)
            if video['status'] == 'pending':
                cs.update_status(video_id, "approved")
                cs.set_video_category(video_id, cat)
                status_label = self.tr("{approved} + CHANNEL ALLOWED ({category})",
                                       approved=self.tr("APPROVED"), category=cat_label)
            else:
                status_label = self.tr("CHANNEL ALLOWED ({category}) (video already {status})",
                                       category=cat_label, status=self.tr(video["status"]))
            _answer_bg(query, self.tr("Allowlisted ({category}): {channel}",
                                      category=cat_label, channel=channel))
            if self.on_channel_change:
                self.on_channel_change(profile_id)
        elif action == "blockchan":
            channel = video['channel_name']
            cid = video.get('channel_id')
            cs.add_channel(channel, "blocked", channel_id=cid)
            self._resolve_channel_bg(channel, cid, video_id=video_id, profile_id=profile_id)
            if video['status'] == 'pending':
                cs.update_status(video_id, "denied")
                status_label = self.tr("{denied} + CHANNEL BLOCKED", denied=self.tr("DENIED"))
            else:
                status_label = self.tr("CHANNEL BLOCKED (video already {status})", status=self.tr(video["status"]))
            _answer_bg(query, self.tr("Blocked: {channel}", channel=channel))
            if self.on_channel_change:
                self.on_channel_change(profile_id)
        else:
            _answer_bg(query, self.tr("Already {status} — no change needed.", status=self.tr(video["status"])))
            return

        if self.on_video_change:
            self.on_video_change()

        result_text = self._decided_card(status_label, video, format_duration(video.get('duration')))

        if status_label.startswith(self.tr("APPROVED")):
            video = cs.get_video(video_id)
            cur_cat = video.get("category", "fun") if video else "fun"
            toggle_cat = "edu" if cur_cat == "fun" else "fun"
            toggle_label = f"📚 \u2192 {self.cat_label('edu', short=True)}" if toggle_cat == "edu" else f"🎮 \u2192 {self.cat_label('fun', short=True)}"
            reply_markup = InlineKeyboardMarkup([[
                InlineKeyboardButton(f"↩️ {self.tr('Revoke')}", callback_data=f"revoke:{profile_id}:{video_id}"),
                InlineKeyboardButton(toggle_label, callback_data=f"setcat_{toggle_cat}:{profile_id}:{video_id}"),
            ]])
        else:
            reply_markup = None

        try:
            await query.edit_message_caption(caption=result_text, reply_markup=reply_markup, parse_mode=MD2)
        except Exception:
            await query.edit_message_text(text=result_text, reply_markup=reply_markup, parse_mode=MD2)
