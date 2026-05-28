"""
scheduler.py
------------
Two recurring jobs PER active campaign:

    * pace_send-<id>     IntervalTrigger 15-30 min (randomised on each run)
    * check_replies-<id> IntervalTrigger 5 min

We use APScheduler's BackgroundScheduler. Jobs run on the scheduler's
internal thread pool — every job entry-point catches its own exceptions
so an LLM/network hiccup never kills the schedule.

Public:
    scheduler = CampaignScheduler()
    scheduler.start()
    scheduler.add_campaign(campaign_id)
    scheduler.remove_campaign(campaign_id)
    scheduler.resume_active_campaigns()   # called on app start
    scheduler.shutdown()
"""

from __future__ import annotations

import logging
import random
from typing import Optional

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.interval import IntervalTrigger

import campaign_manager
import db

log = logging.getLogger(__name__)


class CampaignScheduler:
    def __init__(self) -> None:
        self._sched = BackgroundScheduler(
            job_defaults={
                "coalesce": True,
                "max_instances": 1,
                "misfire_grace_time": 60,
            }
        )
        self._known_campaigns: set[int] = set()

    # ------------------------------------------------------------------ jobs
    def _job_pace_send(self, campaign_id: int) -> None:
        try:
            sent = campaign_manager.pace_send(campaign_id)
            if sent:
                log.info("[campaign %d] pace_send sent %d", campaign_id, sent)
            # Re-schedule with a fresh random interval (15-30 min).
            self._reschedule_pace(campaign_id)
        except Exception as e:  # noqa: BLE001
            log.exception("pace_send failed for %d: %s", campaign_id, e)
            db.log_activity("error", f"pace_send error: {e}")

    def _job_check_replies(self, campaign_id: int) -> None:
        try:
            n = campaign_manager.check_replies(campaign_id)
            if n:
                log.info("[campaign %d] handled %d reply/replies",
                         campaign_id, n)
        except Exception as e:  # noqa: BLE001
            log.exception("check_replies failed for %d: %s", campaign_id, e)
            db.log_activity("error", f"check_replies error: {e}")

    def _reschedule_pace(self, campaign_id: int) -> None:
        job_id = f"pace_send-{campaign_id}"
        minutes = random.randint(15, 30)
        try:
            self._sched.reschedule_job(
                job_id,
                trigger=IntervalTrigger(minutes=minutes),
            )
        except Exception:
            # Job might not exist yet (first add); ignore.
            pass

    # ----------------------------------------------------------------- public
    def start(self) -> None:
        if not self._sched.running:
            self._sched.start()
            log.info("Scheduler started.")

    def shutdown(self) -> None:
        if self._sched.running:
            self._sched.shutdown(wait=False)
            log.info("Scheduler stopped.")

    def add_campaign(self, campaign_id: int) -> None:
        if campaign_id in self._known_campaigns:
            return
        self._known_campaigns.add(campaign_id)

        pace_minutes = random.randint(15, 30)
        self._sched.add_job(
            self._job_pace_send,
            trigger=IntervalTrigger(minutes=pace_minutes),
            args=[campaign_id],
            id=f"pace_send-{campaign_id}",
            replace_existing=True,
        )
        self._sched.add_job(
            self._job_check_replies,
            trigger=IntervalTrigger(minutes=5),
            args=[campaign_id],
            id=f"check_replies-{campaign_id}",
            replace_existing=True,
        )
        log.info("Scheduled campaign %d (pace=%d min, replies=5 min)",
                 campaign_id, pace_minutes)

    def remove_campaign(self, campaign_id: int) -> None:
        self._known_campaigns.discard(campaign_id)
        for jid in (f"pace_send-{campaign_id}",
                    f"check_replies-{campaign_id}"):
            try:
                self._sched.remove_job(jid)
            except Exception:
                pass

    def resume_active_campaigns(self) -> None:
        """On startup, re-attach jobs for any campaigns that were
        active or paused when the app last quit."""
        rows = db.list_campaigns(active_only=True)
        for r in rows:
            if r["status"] == "active":
                self.add_campaign(int(r["id"]))
        if rows:
            log.info("Resumed %d campaign(s).", len(rows))

    def kick_now(self, campaign_id: int) -> None:
        """Force an immediate pace_send + reply check (UI 'send now' button
        or similar). Runs in scheduler thread pool."""
        self._sched.add_job(
            self._job_pace_send, args=[campaign_id],
            id=f"kick-pace-{campaign_id}-{random.randint(0, 1<<30)}",
        )
        self._sched.add_job(
            self._job_check_replies, args=[campaign_id],
            id=f"kick-reply-{campaign_id}-{random.randint(0, 1<<30)}",
        )


# Global instance used by ui.py / main.py
_singleton: Optional[CampaignScheduler] = None


def get_scheduler() -> CampaignScheduler:
    global _singleton
    if _singleton is None:
        _singleton = CampaignScheduler()
    return _singleton
