"""
campaign_manager.py
-------------------
Glues the GroupMe client, Ollama, and SQLite together.

Public API used by the UI / scheduler:

    create_campaign(...)                -> int (campaign_id)
    pace_send(campaign_id)              -> int (number of openers sent)
    check_replies(campaign_id)          -> int (number of replies handled)
    pause(campaign_id)                  -> None
    resume(campaign_id)                 -> None
    finish(campaign_id)                 -> None
    preview_opener(ctx, member_name)    -> str

Pacing rules (from spec):
    * 1-2 openers per pace_send invocation
    * Min 8 minutes between sends (per campaign)
    * Only between send_start_hour and send_end_hour (local time)
    * Daily limit (default 8, configurable per campaign)
    * Never message the same person within 2 hours
    * After 7 days with no reply -> mark 'done'
"""

from __future__ import annotations

import logging
import random
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Optional

import config
import db
from conversation_engine import (
    EventContext,
    OllamaGenerationError,
    OllamaUnavailableError,
    generate_opener,
    generate_reply,
    intent_of,
)
from groupme_client import GroupMeAuthError, GroupMeClient, GroupMeError

log = logging.getLogger(__name__)

# Per-campaign locks so pace_send and check_replies can't race each other.
_campaign_locks: dict[int, threading.Lock] = {}
_locks_guard = threading.Lock()

# Track the last successful send time per campaign in-process (also stored
# in DB via outreach.opener_sent_at, but this avoids a query each tick).
_last_send_at: dict[int, datetime] = {}


def _lock_for(campaign_id: int) -> threading.Lock:
    with _locks_guard:
        lk = _campaign_locks.get(campaign_id)
        if lk is None:
            lk = threading.Lock()
            _campaign_locks[campaign_id] = lk
        return lk


# ===========================================================================
# Campaign creation
# ===========================================================================
def create_campaign_for_group(
    *,
    client: GroupMeClient,
    group_id: str,
    group_name: str,
    event_name: str,
    event_date: str,
    event_location: str,
    event_description: str,
    rsvp_link: str,
    sender_name: str,
    model: str,
    daily_limit: int,
) -> int:
    """Create a campaign and seed pending outreach for every group member
    other than the authenticated user."""
    me = client.me()
    my_id = str(me.get("user_id") or me.get("id") or "")
    members = client.get_members(group_id)
    targets = [m for m in members if m["user_id"] and m["user_id"] != my_id]

    campaign_id = db.create_campaign(
        group_id=group_id,
        group_name=group_name,
        name=event_name,
        date=event_date,
        location=event_location,
        description=event_description,
        rsvp_link=rsvp_link,
        sender_name=sender_name,
        model=model,
        daily_limit=daily_limit,
    )
    inserted = db.add_outreach_targets(campaign_id, targets)
    db.log_activity(
        "campaign",
        f"Created campaign #{campaign_id} '{event_name}' on group "
        f"'{group_name}' with {inserted} target(s).",
    )
    return campaign_id


# ===========================================================================
# Helpers
# ===========================================================================
def _within_send_window(now: Optional[datetime] = None) -> bool:
    settings = config.load_settings()
    now = now or datetime.now()
    return settings.send_start_hour <= now.hour < settings.send_end_hour


def _parse_iso(s: Optional[str]) -> Optional[datetime]:
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _seconds_since(s: Optional[str]) -> Optional[float]:
    dt = _parse_iso(s)
    if dt is None:
        return None
    return (datetime.now(timezone.utc) - dt).total_seconds()


def _ready_to_send(campaign_id: int) -> bool:
    """Check the 8-minute spacing and the daily limit."""
    last = _last_send_at.get(campaign_id)
    if last is not None:
        delta = (datetime.now(timezone.utc) - last).total_seconds()
        if delta < config.MIN_MINUTES_BETWEEN_SENDS * 60:
            return False

    camp = db.get_campaign(campaign_id)
    if camp is None or camp["status"] != "active":
        return False
    sent_today = db.count_sent_today(campaign_id)
    if sent_today >= int(camp["daily_limit"] or config.DEFAULT_DAILY_LIMIT):
        return False
    return True


# ===========================================================================
# pace_send
# ===========================================================================
def pace_send(campaign_id: int) -> int:
    """Send 1-2 openers if pacing rules allow. Returns number sent."""
    lock = _lock_for(campaign_id)
    if not lock.acquire(blocking=False):
        return 0
    try:
        camp = db.get_campaign(campaign_id)
        if camp is None or camp["status"] != "active":
            return 0
        if not _within_send_window():
            return 0
        if not _ready_to_send(campaign_id):
            return 0

        token = config.get_access_token()
        if not token:
            db.log_activity("error", "No GroupMe token; pace_send skipped.")
            return 0

        try:
            client = GroupMeClient(access_token=token)
        except Exception as e:  # noqa: BLE001
            db.log_activity("error", f"GroupMe client init failed: {e}")
            return 0

        n_to_send = random.randint(1, 2)
        candidates = db.pick_pending(campaign_id, n_to_send)
        if not candidates:
            # No more pending — auto-finish.
            counts = db.status_counts(campaign_id)
            if counts.get("pending", 0) == 0:
                db.set_campaign_status(campaign_id, "finished")
                db.log_activity(
                    "campaign",
                    f"Campaign #{campaign_id} finished — no pending targets.",
                )
            return 0

        ctx = EventContext.from_campaign_row(camp)
        sent = 0
        for outreach in candidates:
            # Re-check between sends (8-min rule, daily limit).
            if sent > 0 and not _ready_to_send(campaign_id):
                break

            nickname = outreach["nickname"] or "there"
            try:
                opener = generate_opener(
                    ctx, nickname, model=camp["model"] or None,
                )
            except OllamaUnavailableError as e:
                db.log_activity("error", str(e))
                break
            except OllamaGenerationError as e:
                db.log_activity(
                    "error", f"Opener generation failed for {nickname}: {e}"
                )
                continue

            if not opener:
                continue

            try:
                msg = client.send_dm(outreach["user_id"], opener)
            except GroupMeAuthError as e:
                db.log_activity("error", str(e))
                break
            except GroupMeError as e:
                db.log_activity(
                    "error",
                    f"send_dm failed for {nickname}: {e}",
                )
                db.update_outreach(outreach["id"], status="error")
                continue

            now_iso = db.now_iso()
            db.update_outreach(
                outreach["id"],
                status="sent",
                opener_message=opener,
                opener_sent_at=now_iso,
                last_contact=now_iso,
                last_message_id=str(msg.get("id") or ""),
            )
            db.add_message(
                outreach["id"], "sent", opener,
                external_id=str(msg.get("id") or ""),
                timestamp=now_iso,
            )
            db.log_activity(
                "send",
                f"Sent opener to {nickname}: {opener[:120]}",
            )
            _last_send_at[campaign_id] = datetime.now(timezone.utc)
            sent += 1

            # Tiny jitter so two sends in one tick don't fire back-to-back.
            time.sleep(random.uniform(2.0, 6.0))

        return sent
    finally:
        lock.release()


# ===========================================================================
# check_replies
# ===========================================================================
def check_replies(campaign_id: int) -> int:
    """Poll DM threads for any outreach that has been engaged with.
    Returns number of incoming messages handled."""
    lock = _lock_for(campaign_id)
    if not lock.acquire(blocking=False):
        return 0
    try:
        camp = db.get_campaign(campaign_id)
        if camp is None or camp["status"] != "active":
            return 0

        token = config.get_access_token()
        if not token:
            return 0
        client = GroupMeClient(access_token=token)
        ctx = EventContext.from_campaign_row(camp)

        rows = db.list_outreach(
            campaign_id, statuses=("sent", "replied", "interested"),
        )
        handled = 0

        for outreach in rows:
            # 7-day timeout check
            sent_at = _seconds_since(outreach["opener_sent_at"])
            if (sent_at is not None
                    and sent_at > config.NO_REPLY_TIMEOUT_DAYS * 86400
                    and outreach["status"] == "sent"):
                db.update_outreach(outreach["id"], status="done")
                db.log_activity(
                    "timeout",
                    f"No reply from {outreach['nickname']} in 7 days — done.",
                )
                continue

            try:
                new_msgs = client.get_dm_replies(
                    outreach["user_id"],
                    since_id=outreach["last_message_id"] or None,
                )
            except GroupMeAuthError as e:
                db.log_activity("error", str(e))
                break
            except GroupMeError as e:
                db.log_activity(
                    "error",
                    f"get_dm_replies failed for "
                    f"{outreach['nickname']}: {e}",
                )
                continue

            if not new_msgs:
                continue

            # Filter to only THEIR messages (sender_id == their user_id).
            their_msgs = [
                m for m in new_msgs
                if str(m.get("sender_id") or m.get("user_id") or "")
                == str(outreach["user_id"])
            ]

            # Always advance last_message_id with the latest seen message,
            # whether ours or theirs, so we don't keep re-reading our own
            # outgoing messages.
            latest_id = str(new_msgs[-1].get("id") or "")
            if latest_id:
                db.update_outreach(outreach["id"], last_message_id=latest_id)

            if not their_msgs:
                continue

            # Persist their messages.
            for m in their_msgs:
                db.add_message(
                    outreach["id"], "received",
                    m.get("text") or "",
                    external_id=str(m.get("id") or ""),
                )

            # Build conversation history for the LLM (chronological).
            history_rows = db.get_messages(outreach["id"])
            history: list[dict] = []
            for r in history_rows:
                role = "assistant" if r["role"] == "sent" else "user"
                history.append({"role": role, "content": r["content"]})
            # The LATEST incoming becomes the "incoming_message"; remove it
            # from history to avoid duplication.
            last_incoming = their_msgs[-1].get("text") or ""
            if history and history[-1]["role"] == "user" \
                    and history[-1]["content"] == last_incoming:
                history = history[:-1]

            intent = intent_of(last_incoming)
            handled += 1
            db.log_activity(
                "reply",
                f"Reply from {outreach['nickname']} ({intent}): "
                f"{last_incoming[:120]}",
            )

            # If they clearly said no, don't keep messaging — log and close.
            if intent == "no":
                db.update_outreach(
                    outreach["id"], status="done",
                    last_contact=db.now_iso(),
                )
                # Optional: send one warm goodbye line.
                try:
                    farewell = generate_reply(
                        ctx, history, last_incoming,
                        model=camp["model"] or None,
                    )
                    if farewell:
                        _send_and_record(
                            client, outreach, farewell, camp,
                            label="closing reply",
                        )
                except (OllamaUnavailableError, OllamaGenerationError) as e:
                    db.log_activity("error", f"closing-reply failed: {e}")
                continue

            # Generate and send response.
            try:
                response = generate_reply(
                    ctx, history, last_incoming,
                    model=camp["model"] or None,
                )
            except OllamaUnavailableError as e:
                db.log_activity("error", str(e))
                break
            except OllamaGenerationError as e:
                db.log_activity("error", f"reply-gen failed: {e}")
                continue

            if not response:
                continue

            ok = _send_and_record(client, outreach, response, camp,
                                  label="reply")
            if not ok:
                continue

            # Status update.
            new_status = "interested" if intent in ("yes", "question") \
                else "replied"
            db.update_outreach(
                outreach["id"], status=new_status, last_contact=db.now_iso(),
            )

        return handled
    finally:
        lock.release()


def _send_and_record(client, outreach, text: str, camp, label: str) -> bool:
    try:
        msg = client.send_dm(outreach["user_id"], text)
    except GroupMeAuthError as e:
        db.log_activity("error", str(e))
        return False
    except GroupMeError as e:
        db.log_activity("error", f"{label} send failed: {e}")
        return False

    db.add_message(
        outreach["id"], "sent", text,
        external_id=str(msg.get("id") or ""),
    )
    if msg.get("id"):
        db.update_outreach(outreach["id"],
                           last_message_id=str(msg.get("id")))
    db.log_activity(
        "send",
        f"Sent {label} to {outreach['nickname']}: {text[:120]}",
    )
    return True


# ===========================================================================
# Pause / Resume / Finish
# ===========================================================================
def pause(campaign_id: int) -> None:
    db.set_campaign_status(campaign_id, "paused")
    db.log_activity("campaign", f"Paused campaign #{campaign_id}.")


def resume(campaign_id: int) -> None:
    db.set_campaign_status(campaign_id, "active")
    db.log_activity("campaign", f"Resumed campaign #{campaign_id}.")


def finish(campaign_id: int) -> None:
    db.set_campaign_status(campaign_id, "finished")
    db.log_activity("campaign", f"Finished campaign #{campaign_id}.")


# ===========================================================================
# Preview (used by UI button)
# ===========================================================================
def preview_opener(
    sender_name: str, event_name: str, event_date: str,
    event_location: str, event_description: str, rsvp_link: str,
    sample_member_name: str = "Alex", model: Optional[str] = None,
) -> str:
    ctx = EventContext(
        sender_name=sender_name, event_name=event_name,
        event_date=event_date, event_location=event_location,
        event_description=event_description, rsvp_link=rsvp_link,
    )
    return generate_opener(ctx, sample_member_name, model=model)
