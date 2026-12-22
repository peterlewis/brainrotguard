"""Delivery mixin: sends every video request to the parent, and keeps trying until it is sent.

It also reminds the parent once about a request that has gone unanswered for a while.

The web app only saves a request and wakes the loop here, so a child's tap never waits
on Telegram. What still has to be sent is read from the database on every pass, so a
request survives a failed send, an outage and a restart.
"""

import asyncio
import logging
import time

from telegram.error import BadRequest

from bot.approval import _reply_timed_out

logger = logging.getLogger(__name__)

DELIVERY_INTERVAL = 30  # seconds between passes
DELIVERY_SLOW_AFTER = 10  # failed passes in a row before slowing down
DELIVERY_SLOW_INTERVAL = 300  # seconds between passes once slowed down, and between tries of an unconfirmed card
DEFAULT_REMINDER_MINUTES = 10  # for a bot built without a config


def _pass_delay(failed_passes: int) -> float:
    """Seconds to wait before the next pass, after this many failed ones in a row."""
    return DELIVERY_SLOW_INTERVAL if failed_passes >= DELIVERY_SLOW_AFTER else DELIVERY_INTERVAL


class DeliveryMixin:
    """The background loop that delivers requests, mixed into BrainRotGuardBot."""

    def request_delivery(self, video: dict, profile_id: str = "default") -> None:
        """Have a request sent to the parent. Returns at once; called by the web app."""
        if self._delivery_wake is None:
            # Not connected. The first pass after connecting finds a request that the parent
            # has not been told about; one the parent already has gets no fresh card.
            return
        if video.get("notified_at"):
            # The child asked again for a request the parent already has: send a fresh card.
            task = asyncio.create_task(self.notify_new_request(video, profile_id=profile_id))
            self._delivery_tasks.add(task)
            task.add_done_callback(self._delivery_tasks.discard)
        else:
            self._delivery_wake.set()

    def _start_delivery(self) -> None:
        """Start the loop. Needs a running event loop."""
        self._delivery_wake = asyncio.Event()
        self._delivery_task = asyncio.create_task(self._delivery_loop())

    async def _stop_delivery(self) -> None:
        """Stop the loop, and any fresh card still being sent."""
        task, self._delivery_task = self._delivery_task, None
        self._delivery_wake = None  # before the cancel: the loop checks it
        for sending in list(self._delivery_tasks):
            sending.cancel()
        if task:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    async def _delivery_loop(self) -> None:
        """Run a pass at once, then whenever woken and at least every _next_wait() seconds."""
        wake = self._delivery_wake
        failed_passes = 0  # in a row
        # Being cancelled is not enough to end this loop: on Python 3.11 wait_for() returns
        # normally when a cancellation lands just as the event it is waiting on is set.
        while self._delivery_wake is wake:
            # Cleared before the pass, not after: a request that arrives during the pass
            # leaves the event set, and gets a pass of its own straight away.
            wake.clear()
            try:
                ok = await self._delivery_pass()
            except Exception as e:
                logger.error(f"Request delivery pass failed: {e}")
                ok = False

            if ok:
                if failed_passes:
                    logger.info(f"Request delivery is working again after {failed_passes} failed passes")
                failed_passes = 0
            else:
                if not failed_passes:
                    logger.info("Could not deliver every request; will keep trying")
                failed_passes += 1

            try:
                await asyncio.wait_for(wake.wait(), timeout=self._next_wait(failed_passes))
            except asyncio.TimeoutError:
                pass

    def _hold_left(self, key: tuple[str, str]) -> float:
        """Seconds before a card that went out unconfirmed may be sent again. 0 if it may go now.

        The parent may well have that card, so it is repeated far less often than one
        that never left.
        """
        sent = self._unconfirmed_cards.get(key)
        if sent is None:
            return 0
        return max(0, sent + DELIVERY_SLOW_INTERVAL - time.monotonic())

    def _next_wait(self, failed_passes: int) -> float:
        """Seconds to wait before the next pass: _pass_delay(), or less if a held card is due sooner."""
        holds = [self._hold_left(key) for key in self._unconfirmed_cards]
        return min([_pass_delay(failed_passes), *(left for left in holds if left > 0)])

    async def _delivery_pass(self) -> bool:
        """Send whatever is due. Returns True unless something could not be sent or recorded."""
        cards_ok = await self._deliver_cards()
        reminders_ok = await self._deliver_reminders()  # a card that failed does not hold these back
        return cards_ok and reminders_ok

    async def _deliver_cards(self) -> bool:
        """Send a card for every request no parent has been told about.

        Stops at the first card that cannot be sent, so that an outage costs one failed
        card per pass however many requests are waiting.
        """
        rows = self.video_store.get_undelivered_requests()

        # Forget what is noted about requests that are no longer waiting. Done before
        # anything is sent: a note made while this pass is sending is about a request
        # that is not in the list yet, and it has to be there for the next pass.
        waiting = {(row["profile_id"], row["video_id"]) for row in rows}
        for notes in (self._delivery_failures, self._unrecorded_cards, self._unconfirmed_cards):
            for key in notes.keys() - waiting:
                del notes[key]

        # Fewest failed tries first, then oldest first, so that a card which can never
        # be sent does not hold back the others.
        rows.sort(key=lambda row: self._delivery_failures.get((row["profile_id"], row["video_id"]), 0))

        ok = True
        for row in rows:
            video_id, profile_id = row["video_id"], row["profile_id"]
            key = (profile_id, video_id)
            # Answered, or sent by the Resend button, since the list was made?
            video = self.video_store.get_video(video_id, profile_id=profile_id)
            if not video or video["status"] != "pending" or video["notified_at"]:
                continue

            if key in self._unrecorded_cards:
                # The parent has this card; only the record of it is missing.
                try:
                    self.video_store.mark_notified(video_id, profile_id, self._unrecorded_cards[key])
                except Exception as e:
                    logger.error(f"Still could not record the notification about video {video_id}: {e}")
                    ok = False
                else:
                    del self._unrecorded_cards[key]
                continue

            if self._hold_left(key) > 0:
                ok = False  # not known to have arrived, so not delivered yet
                continue

            if await self.notify_new_request(video, profile_id=profile_id):
                self._delivery_failures.pop(key, None)
            else:
                self._delivery_failures[key] = self._delivery_failures.get(key, 0) + 1
                ok = False
                break
        return ok

    def _reminder_minutes(self) -> int:
        """Minutes a request may go unanswered before its reminder. 0 means no reminders."""
        telegram_config = getattr(self.config, "telegram", None)
        return telegram_config.reminder_minutes if telegram_config else DEFAULT_REMINDER_MINUTES

    async def _deliver_reminders(self) -> bool:
        """Send every reminder that is due. Stops at the first one that cannot be sent."""
        minutes = self._reminder_minutes()
        if minutes <= 0:
            return True
        due = self.video_store.get_reminders_due(minutes)
        self._unrecorded_reminders &= {(row["profile_id"], row["video_id"]) for row in due}

        ok = True
        for row in due:
            video_id, profile_id = row["video_id"], row["profile_id"]
            key = (profile_id, video_id)
            # Answered since the list was made?
            video = self.video_store.get_video(video_id, profile_id=profile_id)
            if not video or video["status"] != "pending" or video["reminded_at"]:
                continue

            if key in self._unrecorded_reminders:
                # The parent has this reminder; only the record of it is missing.
                try:
                    self.video_store.mark_reminded(video_id, profile_id)
                except Exception as e:
                    logger.error(f"Still could not record the reminder about video {video_id}: {e}")
                    ok = False
                else:
                    self._unrecorded_reminders.discard(key)
                continue

            if not await self._send_reminder(video):
                ok = False
                break
        return ok

    def _reminder_text(self, video: dict) -> str:
        """The reminder's text, naming the child if there is more than one."""
        profile = None
        if len(self._get_profiles()) > 1:
            profile = self.video_store.get_profile(video["profile_id"])
        if profile:
            text = self.tr("{name} is still waiting for an answer: {title}",
                           name=profile["display_name"], title=video["title"])
        else:
            text = self.tr("Still waiting for an answer: {title}", title=video["title"])
        return f"⏰ {text}"

    async def _send_reminder(self, video: dict) -> bool:
        """Remind the parent about one request, and record it. Returns True once it has gone.

        The reminder is a reply to the card, so that its buttons are one tap away. If
        the card is gone, a fresh card is the reminder. One that is not confirmed in time
        counts as sent: it may have arrived, and there is only ever one.
        """
        video_id, profile_id = video["video_id"], video["profile_id"]
        card_id = video.get("notify_message_id")
        if card_id:
            try:
                await self._app.bot.send_message(
                    chat_id=self.admin_chat_target,
                    text=self._reminder_text(video),
                    reply_to_message_id=card_id,
                )
            except BadRequest as e:  # before anything broader: it is a subclass of NetworkError
                logger.info(f"Could not reply to the notification about video {video_id} ({e}); sending a new one")
                card_id = None
            except Exception as e:
                if not _reply_timed_out(e):
                    logger.warning(f"Failed to send the reminder about video {video_id}: {e}")
                    return False
                logger.warning(f"Telegram did not confirm the reminder about video {video_id} in time; "
                               "it may have arrived, so it counts as sent")
        if not card_id:
            key = (profile_id, video_id)
            unconfirmed_before = self._unconfirmed_cards.get(key)
            if (not await self.notify_new_request(video, profile_id=profile_id)
                    and self._unconfirmed_cards.get(key) == unconfirmed_before):
                return False  # it never left

        try:
            self.video_store.mark_reminded(video_id, profile_id)
        except Exception as e:
            # The parent has the reminder all the same. Remember that, so that it can
            # be recorded later instead of being sent a second time.
            logger.error(f"Sent the reminder about video {video_id} but could not record it: {e}")
            self._unrecorded_reminders.add((profile_id, video_id))
        return True
