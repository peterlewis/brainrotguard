"""Delivery mixin: sends every video request to the parent, and keeps trying until it is sent.

The web app only saves a request and wakes the loop here, so a child's tap never waits
on Telegram. What still has to be sent is read from the database on every pass, so a
request survives a failed send, an outage and a restart.
"""

import asyncio
import logging

logger = logging.getLogger(__name__)

DELIVERY_INTERVAL = 30  # seconds between passes
DELIVERY_SLOW_AFTER = 10  # failed passes in a row before slowing down
DELIVERY_SLOW_INTERVAL = 300  # seconds between passes once slowed down


def _pass_delay(failed_passes: int) -> float:
    """Seconds to wait before the next pass, after this many failed ones in a row."""
    return DELIVERY_SLOW_INTERVAL if failed_passes >= DELIVERY_SLOW_AFTER else DELIVERY_INTERVAL


class DeliveryMixin:
    """The background loop that delivers requests, mixed into BrainRotGuardBot."""

    def request_delivery(self, video: dict, profile_id: str = "default") -> None:
        """Have a request sent to the parent. Returns at once; called by the web app."""
        if self._delivery_wake is None:
            return  # not connected yet: the first pass after that finds the request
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
        """Run a pass at once, then whenever woken and at least every _pass_delay() seconds."""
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
                await asyncio.wait_for(wake.wait(), timeout=_pass_delay(failed_passes))
            except asyncio.TimeoutError:
                pass

    async def _delivery_pass(self) -> bool:
        """Send whatever is due. Returns True unless something could not be sent or recorded."""
        return await self._deliver_cards()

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
        for notes in (self._delivery_failures, self._unrecorded_cards):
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

            if await self.notify_new_request(video, profile_id=profile_id):
                self._delivery_failures.pop(key, None)
            else:
                self._delivery_failures[key] = self._delivery_failures.get(key, 0) + 1
                ok = False
                break
        return ok
