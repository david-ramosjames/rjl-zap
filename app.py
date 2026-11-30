import logging
import os
import re
import time
import threading

from dotenv import load_dotenv
from slack_bolt import App
from slack_bolt.adapter.socket_mode import SocketModeHandler

import auto_join
import recent_contact
import reminders
import storage
import unanswered
import web
import email_reports
from config import (
    WORKFLOW_BUCKETS, WORKFLOW_LABELS, WORKFLOW_DONE_WORD,
    ATTORNEY_INTRO, CALL_BACK, CASE_SETUP, CHECK_PICKUP, PARALEGAL_INTRO,
    CALENDAR_SOL_DELAY_SECONDS,
    CASE_SETUP_DELAY_SECONDS, DOC_VERIFICATION_DELAY_SECONDS,
    NEW_CASE_DELAY_SECONDS,
    CHECK_PICKUP_AUTO_PHRASE, REVIEW_REQUEST_AUTO_PHRASE,
    CLIENT_INTAKE, CLIENT_INTAKE_DELAY_SECONDS,
    COMPLETION_EMOJI, COMPLETION_EMOJIS, COMPLETION_REPLY,
    DISBURSEMENT, DISBURSEMENT_MASTER_CHECKLIST, DISB_STEP_CLOSE_HINT,
    DISB_STEP_TRIGGERS,
    DOC_VERIFICATION,
    FollowUpConfig,
    MEDIATION, MEDIATION_ANA_DEFAULT, NEW_CASE, NEW_CASE_ON_FIRST_MESSAGE,
    REVIEW_REQUEST,
    SimplePostConfig,
    TRIGGERS, TriggerConfig,
    is_docketflow_mediation_event, mediation_roles_from_topic,
)

load_dotenv()
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("calendar-bot")

app = App(token=os.environ["SLACK_BOT_TOKEN"])

HELP_PHRASES = ("help", "faq", "commands", "how do i use", "what can you do", "what do you do")
FAQ_URL = os.getenv("FAQ_URL", "https://rjl-zap.up.railway.app/")


# channel_id → name, resolved once per process (names rarely change and a
# wrong cached name only affects display on the Open Items page).
_CHANNEL_NAME_CACHE: dict[str, str] = {}


def _channel_name_cached(client, channel_id: str) -> str:
    if not channel_id:
        return ""
    hit = _CHANNEL_NAME_CACHE.get(channel_id)
    if hit is not None:
        return hit
    try:
        name = (client.conversations_info(channel=channel_id).get("channel") or {}).get("name", "") or ""
    except Exception:
        log.debug("could not resolve channel name for %s", channel_id, exc_info=True)
        return ""
    if name:
        _CHANNEL_NAME_CACHE[channel_id] = name
    return name


_NAME_RESOLUTION_WARNED = False


def _resolve_and_cache_name(client, uid: str) -> bool:
    """Look up one user's display name and store it. Returns True on success.
    The FIRST failure per process is logged loudly (with the Slack error) so a
    missing 'users:read' scope is obvious from the logs; later failures are
    debug-level to avoid noise."""
    global _NAME_RESOLUTION_WARNED
    try:
        u = (client.users_info(user=uid).get("user")) or {}
        prof = u.get("profile") or {}
        name = (prof.get("real_name") or u.get("real_name")
                or prof.get("display_name") or u.get("name") or uid)
        storage.upsert_user_name(uid, name)
        return True
    except Exception as e:
        err = str(e)
        if not _NAME_RESOLUTION_WARNED:
            _NAME_RESOLUTION_WARNED = True
            if "missing_scope" in err:
                log.warning(
                    "Cannot resolve Slack display names — the bot is missing the "
                    "'users:read' scope. Add it under OAuth & Permissions and "
                    "reinstall the app. Until then the Open Items page shows user "
                    "IDs instead of names. (%s)", err)
            else:
                log.warning("first display-name lookup for %s failed: %s", uid, err)
        else:
            log.debug("could not resolve display name for %s: %s", uid, err)
        return False


def _cache_people_async(client, user_ids) -> None:
    """Resolve Slack display names for any unseen user IDs and store them, so
    the Open Items page can show and filter by person without live API calls.
    Fire-and-forget — never blocks posting a workflow."""
    wanted = {u for u in (user_ids or []) if u}
    if not wanted:
        return

    def _work():
        try:
            known = storage.known_user_ids()
        except Exception:
            log.debug("could not read cached user names", exc_info=True)
            return
        for uid in wanted - known:
            _resolve_and_cache_name(client, uid)

    threading.Thread(target=_work, daemon=True).start()


def _ids_from_config(key: str) -> list[str]:
    raw = storage.get_config(key)
    return [uid.strip() for uid in raw.split(",") if uid.strip()]


def _complete_workflow(
    client,
    wf: dict,
    channel: str,
    thread_ts: str,
    author: str = "",
    via: str = "reply",
    ack_if_already: bool = False,
) -> bool:
    """Mark a workflow complete, cancel pending reminders, and confirm in-thread.

    Returns True if this call newly closed it. When `ack_if_already` is True
    (used for explicit "done" replies), still posts a confirmation so the
    user isn't left wondering whether the bot heard them.
    """
    already = bool(wf.get("completed_at"))
    cancelled = storage.cancel_pending_scheduled_for_thread(channel, thread_ts)
    if already:
        log.info("workflow %s (id=%s) already complete; %s in channel=%s "
                 "(cancelled %d pending)",
                 wf["trigger_name"], wf["id"], via, channel, cancelled)
        if not ack_if_already:
            return False
    else:
        storage.force_complete_workflow(wf["id"])
        log.info("workflow %s (id=%s) closed via %s in channel=%s "
                 "(cancelled %d pending)",
                 wf["trigger_name"], wf["id"], via, channel, cancelled)

    label = WORKFLOW_LABELS.get(wf["trigger_name"], wf["trigger_name"])
    done_word = WORKFLOW_DONE_WORD.get(wf["trigger_name"], "done")
    who = f"<@{author}> — " if author else ""
    if already and wf.get("dismissed_at"):
        text = (f":no_entry_sign: {who}*{label}* was already closed as no longer "
                f"needed. No more reminders for this one.")
    elif already:
        text = (f":white_check_mark: {who}*{label}* was already marked complete. "
                f"No more reminders for this one.")
    else:
        text = (f":white_check_mark: {who}*{label}* is marked complete — thanks! "
                f"No more reminders for this one. _(Reply `{done_word}` or react "
                f":white_check_mark: to close.)_")
    try:
        client.chat_postMessage(channel=channel, thread_ts=thread_ts, text=text)
    except Exception:
        log.exception("could not post completion confirmation")
    return not already


# Replies that close a task as no longer needed rather than completed.
# "case"-level phrases also switch off the channel's upcoming automatic tasks.
_DISMISS_CASE_RE = re.compile(
    r"\b(?:"
    r"case\s+(?:is\s+|was\s+|has\s+been\s+)?(?:closed|withdrawn|dropped|dismissed|declined)"
    r"|closed\s+case"
    r"|no\s+longer\s+(?:a\s+|an\s+|our\s+|the\s+|my\s+)?(?:active\s+)?(?:case|client)"
    r"|not\s+(?:a\s+|our\s+|my\s+)(?:case|client)"
    r")\b",
    re.IGNORECASE,
)
_DISMISS_TASK_RE = re.compile(
    r"\b(?:"
    r"no\s+longer\s+(?:needed|necessary|required|applicable|relevant)"
    r"|not\s+(?:needed|necessary|required|applicable|relevant)"
    r")\b"
    r"|^\s*(?:n/?a|dismiss(?:ed)?)\W*$",
    re.IGNORECASE,
)


def _dismiss_reply_kind(text: str) -> str | None:
    """'case' / 'task' when a short reply says the task is no longer needed."""
    cleaned = _LEADING_MENTION_RE.sub("", text or "").strip()
    if not cleaned or len(re.findall(r"[a-z0-9'/]+", cleaned.lower())) > 12:
        return None
    if _DISMISS_CASE_RE.search(cleaned):
        return "case"
    if _DISMISS_TASK_RE.search(cleaned):
        return "task"
    return None


def _dismiss_workflow(client, wf: dict, channel: str, thread_ts: str,
                      kind: str, author: str = "", via: str = "reply") -> None:
    """Close a workflow as no longer needed. It stops reminders like a
    completion but isn't counted as created or completed in reports."""
    label = WORKFLOW_LABELS.get(wf["trigger_name"], wf["trigger_name"])
    who = f"<@{author}> — " if author else ""
    cancelled = storage.cancel_pending_scheduled_for_thread(channel, thread_ts)
    if wf.get("dismissed_at"):
        text = (f":no_entry_sign: {who}*{label}* was already closed as no longer "
                f"needed.")
    else:
        reason = "case closed" if kind == "case" else "no longer needed"
        storage.dismiss_workflow(wf["id"], reason)
        suppressed = storage.suppress_channel_automations(channel) if kind == "case" else 0
        log.info("workflow %s (id=%s) dismissed (%s) via %s in channel=%s "
                 "(cancelled %d pending, suppressed %d automations)",
                 wf["trigger_name"], wf["id"], reason, via, channel,
                 cancelled, suppressed)
        text = (f":no_entry_sign: {who}*{label}* closed as *{reason}*. It won't "
                f"count as completed, and there'll be no more reminders.")
        if kind == "case":
            text += " Upcoming automatic tasks for this channel are turned off too."
    try:
        client.chat_postMessage(channel=channel, thread_ts=thread_ts, text=text)
    except Exception:
        log.exception("could not post dismissal confirmation")


_CONTACT_ICONS = {
    "email":     ":email:",
    "text":      ":speech_balloon:",
    "voicemail": ":studio_microphone:",
    "call":      ":telephone_receiver:",
    "whatsapp":  ":iphone:",
    "message":   ":speech_balloon:",
    "letter":    ":envelope:",
    "mail":      ":mailbox:",
    "fax":       ":fax:",
    "visit":     ":handshake:",
    "other":     ":pencil:",
}

# Phone calls / texts / voicemails are tracked automatically by the firm's
# phone system and feed into the Client Contact Status sheet directly, so
# they don't need to be logged here. Recent Contact covers the contact
# methods that aren't auto-tracked.
_AUTO_TRACKED_CONTACT_TYPES = {"call", "text", "voicemail"}

_RECENT_CONTACT_USAGE = (
    ":information_source: *Recent Contact* — log a client interaction to the tracker.\n"
    "Format: `@RJL-zap recent contact <type> - <details>`\n"
    "(`client contact` works too, and you can say `via <type>`.)\n"
    "Types: `email`, `whatsapp`, `message`, `letter`, `mail`, `fax`, `visit`, `other`\n"
    "_Phone calls, texts, and voicemails are tracked automatically — no need to log them here._\n\n"
    "Examples:\n"
    "• `@RJL-zap recent contact email - Re: discovery responses sent`\n"
    "• `@RJL-zap client contact via WhatsApp - sent client a case update`\n"
    "• `@RJL-zap recent contact visit - client came in to sign release`\n"
    "• `@RJL-zap client contact fax - records request faxed to provider`"
)


def _log_recent_contact(client, event: dict) -> None:
    channel = event["channel"]
    parent_ts = event["ts"]
    text = event.get("text") or ""

    contact_type, details = recent_contact.parse(text)
    if not contact_type:
        client.chat_postMessage(channel=channel, thread_ts=parent_ts, text=_RECENT_CONTACT_USAGE)
        return

    # Phone calls, texts, and voicemails are auto-tracked by the firm's
    # phone system and flow directly into the Client Contact Status sheet,
    # so logging them here would be redundant. Gently redirect.
    if contact_type in _AUTO_TRACKED_CONTACT_TYPES:
        client.chat_postMessage(
            channel=channel, thread_ts=parent_ts,
            text=(
                f":telephone_receiver: *{contact_type.title()}* contacts are tracked "
                f"automatically — no need to log them via `recent contact`. "
                f"Use this command for email, in-person, mail, fax, or other contact "
                f"types that aren't picked up by the phone system."
            ),
        )
        return

    if not storage.get_config("recent_contact_spreadsheet_id").strip():
        client.chat_postMessage(
            channel=channel,
            thread_ts=parent_ts,
            text=(
                f":warning: Got a *{contact_type}* to log, but the Recent Contact "
                f"spreadsheet isn't configured yet. Ask an admin to set it on the help page."
            ),
        )
        return

    icon = _CONTACT_ICONS.get(contact_type, ":pencil:")
    summary = f" — _{details}_" if details else ""

    def _write_and_reply():
        try:
            ok = recent_contact.log_contact(client, event, contact_type, details)
        except Exception:
            log.exception("recent contact write crashed")
            ok = False
        if ok:
            reply = f"{icon} Logged *{contact_type}*{summary}"
        else:
            reply = (
                f":warning: Couldn't write the *{contact_type}* entry to the Recent Contact sheet. "
                f"Usually a Google config issue — ask an admin to check the Railway logs and that the "
                f"Sheets API is enabled for the service account's GCP project."
            )
        try:
            client.chat_postMessage(channel=channel, thread_ts=parent_ts, text=reply)
        except Exception:
            log.exception("could not post recent contact reply")

    threading.Thread(target=_write_and_reply, daemon=True).start()


def _post_help(client, channel: str, parent_ts: str) -> None:
    client.chat_postMessage(
        channel=channel,
        thread_ts=parent_ts,
        text=(
            f":book: *RJL-zap — Quick Help*\n"
            f"Full command reference, examples, and FAQ are on the help page:\n"
            f"<{FAQ_URL}|{FAQ_URL}>\n\n"
            f"*Common commands:*\n"
            f"• `@RJL-zap answer filed` — calendar checklist for an answer\n"
            f"• `@RJL-zap mediation checklist` — mediation prep + Day 1/3/14 follow-ups "
            f"(also auto-fires when DocketFlow calendars a mediation)\n"
            f"• `@RJL-zap attorney intro @attorney` — 72-hour client contact reminder\n"
            f"• `@RJL-zap case setup @person` — intake document checklist\n"
            f"• `@RJL-zap new case` — notify the case assignee\n"
            f"• `@RJL-zap recent contact <type> - <details>` (or `client contact`) — log a client interaction\n"
            f"   types: email, text, call, voicemail, letter, mail, fax, visit, other\n"
        ),
    )


def _find_trigger(text: str) -> TriggerConfig | None:
    lowered = text.lower()
    for t in TRIGGERS.values():
        if t.phrase in lowered:
            return t
    return None


@app.event("app_mention")
def handle_app_mention(event, client):
    text = event.get("text") or ""
    parent_ts = event.get("thread_ts")
    is_top_level = not parent_ts or parent_ts == event.get("ts")

    if is_top_level:
        lowered = text.lower()
        # Strip the bot's own @-mention so phrases like "help" don't collide with user names
        stripped = re.sub(r"<@[A-Z0-9]+>", "", lowered).strip()
        if stripped in HELP_PHRASES or any(stripped.startswith(p) for p in HELP_PHRASES):
            _post_help(client, event["channel"], event["ts"])
            return

        if recent_contact.is_recent_contact(lowered):
            _log_recent_contact(client, event)
            return

        if MEDIATION.phrase in lowered:
            _start_mediation(
                client, event["channel"], event["ts"], text, source="mention")
            return
        # "@RJL-zap request a call back" → open a Call Back Required task for
        # the attorney + paralegal from this channel's topic. Checked before
        # the followup list so "call back" isn't shadowed by other matches.
        if CALL_BACK.phrase in lowered:
            _start_call_back(client, event["channel"])
            return
        # Note: Disbursement no longer responds to @-mentions — it is
        # triggered by an authorized user posting "start disbursement"
        # as a plain channel message. See handle_message.
        # Order matters: 'paralegal intro' and 'attorney intro' share the suffix "intro",
        # and 'check pickup' must be matched before any potential collisions.
        followup_matches = [
            (PARALEGAL_INTRO, "paralegal_intro_escalation_user_ids", "paralegal_intro"),
            (ATTORNEY_INTRO, "attorney_intro_escalation_user_ids", "attorney_intro"),
            (CHECK_PICKUP, "check_pickup_backup_user_ids", "check_pickup"),
            (CASE_SETUP, "case_setup_escalation_user_ids", "case_setup"),
            (DOC_VERIFICATION, "doc_verification_escalation_user_ids", "doc_verification"),
            (CLIENT_INTAKE, "client_intake_escalation_user_ids", "client_intake"),
        ]
        for cfg, setting_key, name in followup_matches:
            if cfg.phrase in lowered:
                _start_followup_workflow(
                    client, event["channel"], event["ts"], text,
                    cfg, _ids_from_config(setting_key), name,
                )
                return

        for simple in (NEW_CASE, REVIEW_REQUEST):
            if simple.phrase in lowered:
                # Review requests become a closeable "5-Star Review Decision"
                # task (Attorney bucket); a new-case notice is one-shot.
                wf_as = "review_request" if simple is REVIEW_REQUEST else None
                _do_simple_post(client, event["channel"], event["ts"], text, simple,
                                create_workflow_as=wf_as)
                return

        trigger = _find_trigger(text)
        if trigger:
            _start_workflow(client, event["channel"], event["ts"], trigger)
            return

        all_phrases = (
            [
                f"`{MEDIATION.phrase}`",
                f"`{ATTORNEY_INTRO.phrase}`",
                f"`{PARALEGAL_INTRO.phrase}`",
                f"`{CASE_SETUP.phrase}`",
                f"`{CLIENT_INTAKE.phrase}`",
                f"`{CHECK_PICKUP.phrase}`",
                f"`{CALL_BACK.phrase}`",
                f"`{NEW_CASE.phrase}`",
                f"`{REVIEW_REQUEST.phrase}`",
            ]
            + [f"`{t.phrase}`" for t in TRIGGERS.values()]
        )
        client.chat_postMessage(
            channel=event["channel"],
            thread_ts=event["ts"],
            text=(
                "I didn't recognize a trigger in that message. "
                "Try mentioning me with one of: " + ", ".join(all_phrases) +
                f"\n\nOr type `@RJL-zap help` — full reference at <{FAQ_URL}|{FAQ_URL}>"
            ),
        )
        return

    # Thread @-mention that closes the workflow. Same rules as handle_message
    # so "@RJL-zap done" / "@RJL-zap already done" behave identically.
    if parent_ts:
        wf = storage.workflow_by_thread(event["channel"], parent_ts)
        if wf:
            done_word = WORKFLOW_DONE_WORD.get(wf["trigger_name"], "done")
            dismiss_kind = _dismiss_reply_kind(text)
            if dismiss_kind:
                _dismiss_workflow(
                    client, wf, event["channel"], parent_ts, dismiss_kind,
                    author=event.get("user", ""), via="app_mention",
                )
            elif _is_close_reply(text, done_word):
                _complete_workflow(
                    client, wf, event["channel"], parent_ts,
                    author=event.get("user", ""), via="app_mention",
                    ack_if_already=True,
                )


def _mediation_ana_id() -> str:
    """Ana (or whoever receives the mediation invoice). Admin setting first."""
    configured = storage.get_config("disbursement_ana_user_id", default="").strip()
    return configured or MEDIATION_ANA_DEFAULT


def _mediation_roles(client, channel: str, raw_text: str = "") -> dict:
    try:
        bot_id = client.auth_test()["user_id"]
    except Exception:
        bot_id = None

    topic = ""
    try:
        info = client.conversations_info(channel=channel)
        topic = (info.get("channel") or {}).get("topic", {}).get("value") or ""
    except Exception:
        log.debug("mediation: could not fetch channel topic", exc_info=True)

    return mediation_roles_from_topic(
        topic, raw_text, bot_id=bot_id, ana_id=_mediation_ana_id())


def _mediation_mention(uid: str | None, fallback: str) -> str:
    return f"<@{uid}>" if uid else fallback


def _render_mediation(template: str, roles: dict, checklist: str = "") -> str:
    return template.format(
        paralegal=_mediation_mention(roles.get("paralegal"), "@paralegal"),
        attorney=_mediation_mention(roles.get("attorney"), "@attorney"),
        ana=_mediation_mention(roles.get("ana"), "@ana"),
        checklist=checklist,
    )


def _start_mediation(client, channel: str, parent_ts: str, raw_text: str,
                     *, source: str = "phrase") -> None:
    """Post the mediation checklist and schedule Day 1 / 3 / 14 follow-ups.

    Roles come from the channel topic (paralegal = owner, attorney = visibility),
    matching the legacy Zapier Mediation Tasks zap.
    """
    if storage.workflow_by_thread(channel, parent_ts):
        return

    roles = _mediation_roles(client, channel, raw_text)
    checklist = "\n".join(
        _render_mediation(item, roles) for item in MEDIATION.checklist
    )
    initial = _render_mediation(MEDIATION.initial, roles, checklist=checklist)
    client.chat_postMessage(
        channel=channel,
        thread_ts=parent_ts,
        text=initial,
    )

    now = time.time()
    for delay, template in MEDIATION.followups:
        storage.schedule_message(
            channel_id=channel,
            thread_ts=parent_ts,
            send_after=now + delay,
            text=_render_mediation(template, roles),
        )

    participants = [
        uid for uid in (roles.get("paralegal"), roles.get("attorney"), roles.get("ana"))
        if uid
    ]
    # Preserve unique order.
    seen = set()
    ordered = []
    for uid in participants:
        if uid not in seen:
            seen.add(uid)
            ordered.append(uid)

    storage.create_workflow(channel, parent_ts, "mediation_checklist", [],
                            participants=ordered,
                            channel_name=_channel_name_cached(client, channel))
    _cache_people_async(client, ordered)
    log.info(
        "started mediation workflow channel=%s parent_ts=%s source=%s "
        "paralegal=%s attorney=%s ana=%s",
        channel, parent_ts, source,
        roles.get("paralegal"), roles.get("attorney"), roles.get("ana"),
    )


def _start_disbursement(client, channel: str, user_id: str) -> None:
    """Auto-fire the 30-day disbursement sequence as a brand-new top-level
    thread. Triggered by a configured user posting `start disbursement`
    in any channel — no @-mention needed."""
    authorized = _ids_from_config("disbursement_authorized_user_ids")
    if not authorized:
        log.warning(
            "disbursement phrase posted by user=%s but "
            "disbursement_authorized_user_ids is empty — trigger disabled",
            user_id,
        )
        return
    if user_id not in authorized:
        log.warning(
            "unauthorized disbursement attempt by user=%s (authorized=%s)",
            user_id, authorized,
        )
        return
    log.info("auto-firing disbursement triggered by user=%s in channel=%s", user_id, channel)

    try:
        info = client.conversations_info(channel=channel)
        topic = info["channel"]["topic"]["value"] or ""
    except Exception:
        topic = ""
        log.debug("could not fetch channel topic", exc_info=True)

    bot_id = client.auth_test()["user_id"]
    mentioned = re.findall(r"<@([A-Z0-9]+)>", topic)
    participants = [uid for uid in mentioned if uid != bot_id][:3]
    mention_str = " ".join(f"<@{uid}>" for uid in participants) if participants else "team"

    # Specific mentions for the per-step templates and the master overview:
    # {paralegal} and {attorney} — pulled from the channel topic via the same
    # regexes used by the intro auto-triggers. Fall back to plain "@paralegal"
    # / "@attorney" labels if the topic doesn't name one.
    paralegal_id = _first_match(_TOPIC_PARALEGAL_RE, topic, exclude=bot_id)
    attorney_id  = _first_match(_TOPIC_ATTORNEY_RE,  topic, exclude=bot_id)
    la_id        = _first_match(_TOPIC_LA_RE,        topic, exclude=bot_id)
    paralegal_mention = f"<@{paralegal_id}>" if paralegal_id else "@paralegal"
    attorney_mention  = f"<@{attorney_id}>"  if attorney_id  else "@attorney"
    # {la} — the case's Legal Assistant from the topic ("LA @Name"). Used on
    # the overview + case-settlement step. Falls back to the @legalassistants
    # subteam only if the topic doesn't name an LA.
    # {ana}, {jon}, {laura} — fixed firm contacts configured in admin settings.
    # Stored as single user IDs (not lists). Fall back to literal labels
    # so the overview still reads sensibly if an admin hasn't filled them in.
    ana_id = storage.get_config("disbursement_ana_user_id").strip()
    jon_id = storage.get_config("disbursement_jon_user_id").strip()
    laura_id = storage.get_config("disbursement_laura_user_id").strip()
    ana_mention = f"<@{ana_id}>" if ana_id else "@ana"
    jon_mention = f"<@{jon_id}>" if jon_id else "@jon"
    laura_mention = f"<@{laura_id}>" if laura_id else "@laura"
    group_id = storage.get_config("notify_group_id")
    group_name = storage.get_config("notify_group_name", default="legalassistants")
    legalassistants_mention = (
        f"<!subteam^{group_id}|{group_name}>" if group_id else "@legalassistants"
    )
    la_mention = f"<@{la_id}>" if la_id else legalassistants_mention

    def _render(template: str) -> str:
        return template.format(
            mentions=mention_str,
            paralegal=paralegal_mention,
            attorney=attorney_mention,
            la=la_mention,
            ana=ana_mention,
            jon=jon_mention,
            laura=laura_mention,
            # Kept so older custom/scheduled templates with {legalassistants}
            # still render; new templates use {la}.
            legalassistants=la_mention,
        )

    resp = client.chat_postMessage(
        channel=channel,
        text=_render(DISBURSEMENT_MASTER_CHECKLIST),
    )
    parent_ts = resp["ts"]
    if storage.workflow_by_thread(channel, parent_ts):
        return

    # Register the workflow FIRST so the deadline messages' skip-if-complete
    # lookup (keyed on parent_ts) resolves to a real workflow row.
    storage.create_workflow(channel, parent_ts, "disbursement", [],
                            participants=participants,
                            channel_name=_channel_name_cached(client, channel))
    _cache_people_async(client, participants)

    # Each step posts as its OWN top-level message and (when tagged with a
    # trigger name) opens its own closeable workflow so it shows in the
    # scoreboard / emails in its bucket and can be closed with done/✅.
    now = time.time()
    for delay, template, trig in DISBURSEMENT.sequence:
        text = _render(template)
        if trig:
            text += DISB_STEP_CLOSE_HINT
        storage.schedule_message(
            channel_id=channel,
            thread_ts="",
            send_after=now + delay,
            text=text,
            create_workflow_as=trig,
        )

    # Deadline steps also post top-level + open a workflow, but self-cancel if
    # the master overview workflow has been completed before they fire.
    for delay, template, trig in DISBURSEMENT.deadline_sequence:
        text = _render(template)
        if trig:
            text += DISB_STEP_CLOSE_HINT
        storage.schedule_message(
            channel_id=channel,
            thread_ts="",
            send_after=now + delay,
            text=text,
            skip_if_complete_parent_ts=parent_ts,
            create_workflow_as=trig,
        )

    log.info("started disbursement workflow channel=%s parent_ts=%s triggered_by=%s "
             "participants=%s paralegal=%s steps=%d deadline_steps=%d",
             channel, parent_ts, user_id, participants, paralegal_id,
             len(DISBURSEMENT.sequence), len(DISBURSEMENT.deadline_sequence))


def _start_followup_workflow(
    client,
    channel: str,
    parent_ts: str,
    raw_text: str,
    cfg: FollowUpConfig,
    escalation_ids: list[str],
    trigger_name: str,
) -> None:
    if storage.workflow_by_thread(channel, parent_ts):
        return

    bot_id = client.auth_test()["user_id"]
    mentioned = re.findall(r"<@([A-Z0-9]+)>", raw_text)
    participants = [uid for uid in mentioned if uid != bot_id]
    mention_str = " ".join(f"<@{uid}>" for uid in participants) if participants else "team"
    escalation_str = " ".join(f"<@{uid}>" for uid in escalation_ids)

    def render(template: str) -> str:
        return (
            template
            .replace("{{mentions}}", mention_str)
            .replace("{{escalation}}", f"{escalation_str} " if escalation_str else "")
        )

    now = time.time()

    if cfg.initial_delay_seconds > 0:
        storage.schedule_message(
            channel_id=channel,
            thread_ts=parent_ts,
            send_after=now + cfg.initial_delay_seconds,
            text=render(cfg.initial_message),
        )
    else:
        client.chat_postMessage(
            channel=channel, thread_ts=parent_ts, text=render(cfg.initial_message)
        )

    storage.create_workflow(channel, parent_ts, trigger_name, [],
                            participants=participants,
                            channel_name=_channel_name_cached(client, channel))
    storage.schedule_message(
        channel_id=channel,
        thread_ts=parent_ts,
        send_after=now + cfg.check_delay_seconds,
        text=render(cfg.escalation_message),
        check_replies_first=True,
        done_keyword=cfg.done_keyword,
        skip_if_complete_parent_ts=parent_ts,
    )
    _cache_people_async(client, participants)
    log.info("started %s workflow channel=%s parent_ts=%s participants=%s",
             trigger_name, channel, parent_ts, participants)


def _do_simple_post(client, channel: str, parent_ts: str, raw_text: str,
                    cfg: SimplePostConfig, create_workflow_as: str | None = None) -> None:
    bot_id = client.auth_test()["user_id"]
    mentioned = re.findall(r"<@([A-Z0-9]+)>", raw_text)
    participants = [uid for uid in mentioned if uid != bot_id]
    mention_str = " ".join(f"<@{uid}>" for uid in participants) if participants else ""
    extras = " ".join(f"<@{uid}>" for uid in _ids_from_config(cfg.extras_setting_key))

    text = cfg.message.replace("{mentions}", mention_str).replace("{extras}", extras).strip()
    resp = client.chat_postMessage(channel=channel, text=text)
    # When tracked (review request), open a closeable workflow at the posted
    # message so it appears in the scoreboard/emails and can be closed.
    if create_workflow_as and resp and resp.get("ts"):
        try:
            storage.create_workflow(channel, resp["ts"], create_workflow_as, [],
                                    channel_name=_channel_name_cached(client, channel))
        except Exception:
            log.exception("could not open %s workflow in channel=%s",
                          create_workflow_as, channel)
    log.info("posted simple workflow phrase=%s channel=%s workflow=%s",
             cfg.phrase, channel, create_workflow_as)


def _do_simple_post_top_level(client, channel: str, cfg: SimplePostConfig) -> None:
    """Post a SimplePost as a brand-new channel message (no thread, no @-mentioned participants)."""
    extras = " ".join(f"<@{uid}>" for uid in _ids_from_config(cfg.extras_setting_key))
    text = cfg.message.replace("{mentions}", "").replace("{extras}", extras).strip()
    text = re.sub(r"\s+\n", "\n", text)
    client.chat_postMessage(channel=channel, text=text)
    log.info("auto-posted simple workflow phrase=%s channel=%s", cfg.phrase, channel)


def _auto_start_followup(
    client,
    channel: str,
    cfg: FollowUpConfig,
    escalation_setting_key: str,
    trigger_name: str,
    participants: list[str] | None = None,
) -> None:
    """Like _start_followup_workflow but starts a brand-new top-level thread.

    If `participants` is None we fall back to the
    'case_setup_participant_user_ids' setting. Auto lifecycle fires normally
    pass the channel creator (or that fallback) explicitly.
    """
    if participants is None:
        participants = _ids_from_config("case_setup_participant_user_ids")
    mention_str = " ".join(f"<@{uid}>" for uid in participants) if participants else "team"
    escalation_str = " ".join(f"<@{uid}>" for uid in _ids_from_config(escalation_setting_key))

    def render(template: str) -> str:
        return (
            template
            .replace("{{mentions}}", mention_str)
            .replace("{{escalation}}", f"{escalation_str} " if escalation_str else "")
        )

    resp = client.chat_postMessage(channel=channel, text=render(cfg.initial_message))
    parent_ts = resp["ts"]

    if storage.workflow_by_thread(channel, parent_ts):
        return

    storage.create_workflow(channel, parent_ts, trigger_name, [],
                            participants=participants,
                            channel_name=_channel_name_cached(client, channel))
    storage.schedule_message(
        channel_id=channel,
        thread_ts=parent_ts,
        send_after=time.time() + cfg.check_delay_seconds,
        text=render(cfg.escalation_message),
        check_replies_first=True,
        done_keyword=cfg.done_keyword,
        skip_if_complete_parent_ts=parent_ts,
    )
    _cache_people_async(client, participants)
    log.info("auto-started %s workflow channel=%s parent_ts=%s", trigger_name, channel, parent_ts)


def _start_call_back(client, channel: str) -> None:
    """Open a Call Back Required task tagging the attorney + paralegal from
    this channel's topic (Attorney bucket, closeable via done/✅)."""
    try:
        info = client.conversations_info(channel=channel)
        topic = ((info.get("channel") or {}).get("topic") or {}).get("value", "") or ""
    except Exception:
        topic = ""
        log.debug("call back: could not fetch topic for %s", channel, exc_info=True)
    try:
        bot_id = client.auth_test()["user_id"]
    except Exception:
        bot_id = None
    attorney_id  = _first_match(_TOPIC_ATTORNEY_RE,  topic, exclude=bot_id)
    paralegal_id = _first_match(_TOPIC_PARALEGAL_RE, topic, exclude=bot_id)
    participants = [u for u in (attorney_id, paralegal_id) if u]
    log.info("starting call_back in #%s (attorney=%s paralegal=%s)",
             channel, attorney_id, paralegal_id)
    try:
        # Pass the (possibly empty) list, NOT None — None would fall back to
        # the case-setup participants setting, which is wrong here.
        _auto_start_followup(
            client, channel, CALL_BACK,
            "call_back_escalation_user_ids", "call_back",
            participants=participants,
        )
    except Exception:
        log.exception("call_back failed for channel=%s", channel)


# A deferred action that keeps failing (Slack outage, rate limit, revoked
# scope) is retried on each tick up to this many times before we give up.
_DEFERRED_ACTION_MAX_ATTEMPTS = 8


def fire_due_deferred_actions(client) -> None:
    """Drain the deferred_actions queue. Currently only attorney_intro is
    deferred (1 hour after the paralegal is pinged), but the same path will
    handle any future kind by dispatching on `row['kind']`.

    A failed action is NOT marked delivered — it stays queued and retries on
    the next tick, so one transient Slack error can't silently lose an intro.
    """
    now = time.time()
    for row in storage.due_deferred_actions(now):
        kind = row["kind"]
        channel_id = row["channel_id"]
        target = row["target_user_id"]
        log.info("firing deferred action kind=%s channel=%s target=%s attempts=%s",
                 kind, channel_id, target, row.get("attempts", 0))

        if kind != "attorney_intro":
            log.warning("unknown deferred action kind=%s id=%s — discarding",
                        kind, row["id"])
            storage.mark_deferred_action_fired(row["id"])
            continue

        try:
            _auto_start_followup(
                client, channel_id, ATTORNEY_INTRO,
                "attorney_intro_escalation_user_ids", "attorney_intro",
                participants=[target] if target else None,
            )
        except Exception:
            attempts = storage.bump_deferred_action_attempt(row["id"])
            if attempts >= _DEFERRED_ACTION_MAX_ATTEMPTS:
                # Give up, but un-mark the intro so re-setting the channel
                # topic can re-arm it rather than it being lost forever.
                log.exception(
                    "deferred %s failed %d times for channel=%s — giving up; "
                    "clearing the intro marker so re-setting the channel topic "
                    "will re-arm it",
                    kind, attempts, channel_id,
                )
                storage.mark_deferred_action_fired(row["id"])
                try:
                    storage.clear_intro_fired_for(channel_id, "attorney")
                except Exception:
                    log.exception("could not clear attorney intro marker for %s", channel_id)
            else:
                log.exception(
                    "deferred %s failed for channel=%s (attempt %d/%d) — will retry",
                    kind, channel_id, attempts, _DEFERRED_ACTION_MAX_ATTEMPTS,
                )
            continue

        storage.mark_deferred_action_fired(row["id"])
        log.info("deferred %s delivered for channel=%s target=%s", kind, channel_id, target)


# ── Weekly status report ──────────────────────────────────────────────
_WEEKLY_REPORT_LAST_SENT_KEY = "weekly_report_last_sent_at"
# If the bot was down at the scheduled minute it still posts when it comes
# back — but only within this grace window. Past that the slot is consumed
# silently, so a bot that was offline for weeks posts one fresh report on
# the next real schedule instead of a stale one the moment it boots.
_WEEKLY_REPORT_MAX_LATENESS_SECONDS = 48 * 3600

# Shared trigger label / close-word maps (single source of truth in config).
_WORKFLOW_LABELS = WORKFLOW_LABELS
# Non-default reply keyword that closes a workflow (everything else: "done")
_WORKFLOW_DONE_WORD = WORKFLOW_DONE_WORD

_DAY_NAMES = {
    "monday": 0, "mon": 0, "tuesday": 1, "tue": 1, "tues": 1,
    "wednesday": 2, "wed": 2, "thursday": 3, "thu": 3, "thurs": 3,
    "friday": 4, "fri": 4, "saturday": 5, "sat": 5, "sunday": 6, "sun": 6,
}


def _parse_report_day(raw: str, default: int = 4) -> int:
    """'friday' / 'Fri' / '4' → 4 (Mon=0 … Sun=6). Default Friday."""
    s = (raw or "").strip().lower()
    if not s:
        return default
    if s in _DAY_NAMES:
        return _DAY_NAMES[s]
    try:
        n = int(s)
        if 0 <= n <= 6:
            return n
    except ValueError:
        pass
    log.warning("weekly report: could not parse day %r — defaulting to Friday", raw)
    return default


def _parse_report_time(raw: str, default: tuple[int, int] = (17, 30)) -> tuple[int, int]:
    """'17:30' / '5:30 PM' / '1730' → (17, 30). Default 5:30 PM."""
    s = (raw or "").strip().lower().replace(".", "")
    if not s:
        return default
    m = re.match(r"^(\d{1,2})\s*:?\s*(\d{2})?\s*(am|pm)?$", s)
    if not m:
        log.warning("weekly report: could not parse time %r — defaulting to 17:30", raw)
        return default
    hour = int(m.group(1))
    minute = int(m.group(2) or 0)
    meridiem = m.group(3)
    if meridiem == "pm" and hour < 12:
        hour += 12
    elif meridiem == "am" and hour == 12:
        hour = 0
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        log.warning("weekly report: time %r out of range — defaulting to 17:30", raw)
        return default
    return hour, minute


def _last_scheduled_occurrence(now_local, target_day: int, hour: int, minute: int):
    """The most recent <target_day> at <hour>:<minute> that is <= now_local.

    Walking backwards (rather than computing 'this week's' slot) means a bot
    that was down at the scheduled minute still posts the report when it comes
    back, and a bot that was down for weeks posts exactly once — not one
    report per missed week.
    """
    from datetime import datetime as _dt, time as _t, timedelta as _td
    for back in range(0, 8):
        d = (now_local - _td(days=back)).date()
        if d.weekday() != target_day:
            continue
        cand = _dt.combine(d, _t(hour, minute), tzinfo=now_local.tzinfo)
        if cand <= now_local:
            return cand
    return None


def _resolve_report_channel(client, raw: str) -> str | None:
    """Accept a channel ID (C…) or a name ('#daily-pulse' / 'daily-pulse')
    and return the channel ID, or None if it can't be found."""
    s = (raw or "").strip().lstrip("#")
    if not s:
        return None
    # Already an ID
    if re.fullmatch(r"[CGD][A-Z0-9]{6,}", s):
        return s
    cursor = None
    while True:
        try:
            resp = client.conversations_list(
                types="public_channel,private_channel",
                exclude_archived=True, limit=1000, cursor=cursor,
            )
        except Exception:
            log.exception("weekly report: conversations.list failed resolving %r", raw)
            return None
        for ch in resp.get("channels", []):
            if (ch.get("name") or "").lower() == s.lower():
                return ch["id"]
        cursor = (resp.get("response_metadata") or {}).get("next_cursor")
        if not cursor:
            log.warning("weekly report: no channel named %r found", raw)
            return None


def fire_weekly_status_report(client) -> None:
    """Post a weekly digest of still-open workflow items to the configured
    channel. Fires once per week at the configured local day/time (default
    Friday 5:30 PM Central), catching up on the next tick if the bot was
    down at the scheduled minute."""
    channel_raw = storage.get_config("weekly_report_channel", default="").strip()
    if not channel_raw:
        return  # not configured — feature off

    if _CLIENT_CONTACT_TZ is None:
        return  # no tz support; don't guess at "Friday 5:30 local"

    from datetime import datetime as _dt
    now_local = _dt.now(_CLIENT_CONTACT_TZ)

    target_day = _parse_report_day(storage.get_config("weekly_report_day", default=""))
    hour, minute = _parse_report_time(storage.get_config("weekly_report_time", default=""))

    occurrence = _last_scheduled_occurrence(now_local, target_day, hour, minute)
    if occurrence is None:
        return
    try:
        last_sent = float(storage.get_config(_WEEKLY_REPORT_LAST_SENT_KEY, default="0") or 0)
    except ValueError:
        last_sent = 0.0
    if last_sent >= occurrence.timestamp():
        return  # already reported for this occurrence

    lateness = now_local.timestamp() - occurrence.timestamp()
    if lateness > _WEEKLY_REPORT_MAX_LATENESS_SECONDS:
        # Consume the slot without posting — see the constant's comment.
        storage.set_config(_WEEKLY_REPORT_LAST_SENT_KEY, str(occurrence.timestamp()))
        log.info("weekly report: slot %s missed by %.1fh (grace %.0fh) — skipping "
                 "that week rather than posting late",
                 occurrence.strftime("%a %Y-%m-%d %H:%M"), lateness / 3600,
                 _WEEKLY_REPORT_MAX_LATENESS_SECONDS / 3600)
        return

    channel_id = _resolve_report_channel(client, channel_raw)
    if not channel_id:
        # Don't burn the slot — retry next tick so a fixed setting takes effect.
        log.warning("weekly report: channel %r unresolved; will retry", channel_raw)
        return

    try:
        lookback_days = float(storage.get_config("weekly_report_lookback_days", default="7") or 7)
    except ValueError:
        lookback_days = 7.0
    cutoff = time.time() - lookback_days * 86400

    rows = storage.open_workflows_since(cutoff)
    completed = storage.completed_workflow_count_since(cutoff)
    text = _format_weekly_report(rows, completed, lookback_days, now_local)

    try:
        client.chat_postMessage(channel=channel_id, text=text)
    except Exception:
        log.exception("weekly report: post failed to channel=%s; will retry", channel_id)
        return

    storage.set_config(_WEEKLY_REPORT_LAST_SENT_KEY, str(time.time()))
    log.info("weekly report posted to %s — %d open, %d completed (lookback %.0fd)",
             channel_id, len(rows), completed, lookback_days)


def _format_weekly_report(rows: list[dict], completed: int,
                          lookback_days: float, now_local) -> str:
    """Render the digest: escalated items first, then still-waiting items."""
    header = (
        f":bar_chart: *Weekly Status Report* — {now_local.strftime('%a %b %-d')}\n"
        f"_Open items from the last {lookback_days:.0f} days that haven't been "
        f"marked done._\n"
    )
    if not rows:
        return (
            header + "\n:white_check_mark: *Nothing open* — every workflow "
            f"started in this window has been completed. ({completed} closed.)"
        )

    now_ts = time.time()

    def line(r: dict) -> str:
        label = _WORKFLOW_LABELS.get(r["trigger_name"], r["trigger_name"])
        age_days = max(0, int((now_ts - r["created_at"]) // 86400))
        age = "today" if age_days == 0 else f"{age_days}d ago"
        bits = [f"<#{r['channel_id']}>", f"*{label}*", f"opened {age}"]
        if r.get("open_items"):
            bits.append(f"{r['open_items']} item(s) unchecked")
        else:
            word = _WORKFLOW_DONE_WORD.get(r["trigger_name"], "done")
            bits.append(f"reply `{word}`")
        return "• " + " · ".join(bits)

    escalated = [r for r in rows if r.get("escalations_sent")]
    waiting = [r for r in rows if not r.get("escalations_sent")]
    # Oldest first within each bucket — the most overdue reads at the top.
    escalated.sort(key=lambda r: r["created_at"])
    waiting.sort(key=lambda r: r["created_at"])

    parts = [header]
    if escalated:
        parts.append(
            f"\n:red_circle: *Escalated — no reply after the reminder ({len(escalated)})*\n"
            + "\n".join(line(r) for r in escalated)
        )
    if waiting:
        parts.append(
            f"\n:large_yellow_circle: *Open — not yet escalated ({len(waiting)})*\n"
            + "\n".join(line(r) for r in waiting)
        )
    parts.append(
        f"\n_{len(rows)} open · {completed} completed in the last "
        f"{lookback_days:.0f} days._"
    )
    return "\n".join(parts)


# ── Per-bucket status emails ──────────────────────────────────────────
_EMAIL_MAX_LATENESS_SECONDS = 48 * 3600
_EMAIL_ADDR_RE = re.compile(r"[^\s,;]+@[^\s,;]+")


def _emails_from_config(key: str) -> list[str]:
    raw = storage.get_config(key, default="") or ""
    return _EMAIL_ADDR_RE.findall(raw)


def _bucket_email_rows(bucket_key: str, trigger_names: list[str]) -> tuple[list, dict]:
    """Open items in the bucket over the email lookback window, plus a summary
    dict (created / open / escalated). Sorted by attorney → escalated-first
    → oldest. Hidden scoreboard people (e.g. Laura) are excluded from the
    attorney email but kept in paralegal / LA / other emails."""
    from datetime import datetime
    from config import EMAIL_EXCLUDED_TRIGGERS
    try:
        lookback = float(storage.get_config("email_lookback_days", default="60") or 60)
    except ValueError:
        lookback = 60.0
    now = time.time()
    start = now - lookback * 86400
    allrows = storage.workflows_in_window(start, now + 1, status="all")
    names = storage.get_user_names()
    roles = storage.get_channel_roles()
    workspace = storage.get_config("slack_workspace_url", default="").rstrip("/")
    trigset = set(trigger_names) - EMAIL_EXCLUDED_TRIGGERS

    # People hidden from the scoreboard (e.g. Laura) — exclude their rows
    # only from the attorney bucket, not paralegal/LA.
    hidden = set()
    if bucket_key == "attorney":
        raw = storage.get_config("scoreboard_hidden_user_ids", default="") or ""
        hidden = {uid.strip() for uid in raw.split(",") if uid.strip()}

    summary = {"created": 0, "open": 0, "escalated": 0}
    view = []
    for r in allrows:
        if r["trigger_name"] not in trigset:
            continue
        summary["created"] += 1
        if r.get("completed_at"):
            continue
        summary["open"] += 1
        escalated = bool(r.get("escalations_sent"))
        if escalated:
            summary["escalated"] += 1
        cr = roles.get(r["channel_id"]) or {}

        # Attorney bucket: skip rows whose attorney is hidden.
        if hidden and cr.get("attorney_id") in hidden:
            summary["open"] -= 1
            summary["created"] -= 1
            if escalated:
                summary["escalated"] -= 1
            continue

        def nm(uid):
            return names.get(uid, uid) if uid else ""
        cname = r.get("channel_name") or cr.get("channel_name") or r["channel_id"]
        view.append({
            "channel_name": cname,
            "type_label": web.WORKFLOW_LABELS.get(r["trigger_name"], r["trigger_name"]),
            "attorney": nm(cr.get("attorney_id")),
            "paralegal": nm(cr.get("paralegal_id")),
            "la": nm(cr.get("la_id")),
            "opened": datetime.fromtimestamp(r["created_at"]).strftime("%b %d, %Y"),
            "opened_ts": r["created_at"],
            "age": ("today" if (now - r["created_at"]) < 86400
                    else f"{int((now - r['created_at'])//86400)}d"),
            "waiting": (f"{r['open_items']} item(s) unchecked" if r.get("open_items")
                        else "reply " + web.WORKFLOW_DONE_WORD.get(r["trigger_name"], "done")),
            "escalated": escalated,
            "link": email_reports.permalink(workspace, r["channel_id"], r["parent_ts"]),
        })
    # Sort: attorney name → escalated first → oldest
    view.sort(key=lambda v: (
        (v.get("attorney") or "~").lower(),
        not v["escalated"],
        v["opened_ts"],
    ))
    return view, summary


def fire_bucket_emails(client) -> None:
    """Send each bucket's status email on its configured weekly schedule. Each
    bucket is independent (own recipients / day / time / last-sent marker)."""
    sender = storage.get_config("email_sender_address", env_fallback="GMAIL_SENDER").strip()
    if not email_reports.configured(sender):
        return
    if _CLIENT_CONTACT_TZ is None:
        return
    from datetime import datetime as _dt
    now_local = _dt.now(_CLIENT_CONTACT_TZ)

    for key, label, trigs, _role in WORKFLOW_BUCKETS:
        recipients = _emails_from_config(f"email_{key}_recipients")
        if not recipients:
            continue
        day = _parse_report_day(storage.get_config(f"email_{key}_day", default=""), default=0)
        hour, minute = _parse_report_time(
            storage.get_config(f"email_{key}_time", default=""), default=(8, 0))
        occ = _last_scheduled_occurrence(now_local, day, hour, minute)
        if occ is None:
            continue
        last_key = f"email_{key}_last_sent_at"
        try:
            last = float(storage.get_config(last_key, default="0") or 0)
        except ValueError:
            last = 0.0
        if last >= occ.timestamp():
            continue
        if now_local.timestamp() - occ.timestamp() > _EMAIL_MAX_LATENESS_SECONDS:
            storage.set_config(last_key, str(occ.timestamp()))
            log.info("bucket email '%s': slot missed by >48h — skipping", key)
            continue

        rows, summary = _bucket_email_rows(key, trigs)
        try:
            lookback = int(float(storage.get_config("email_lookback_days", default="60") or 60))
        except ValueError:
            lookback = 60
        window_desc = (f"Open {label} items — last {lookback} days · "
                       f"{now_local.strftime('%A %b %d, %Y')}")
        subject = f"[RJL-zap] {label} — {summary['open']} open, {summary['escalated']} escalated"
        html = email_reports.build_bucket_email_html(label, window_desc, summary, rows)
        if email_reports.send_email(recipients, subject, html, sender=sender):
            storage.set_config(last_key, str(time.time()))
            log.info("bucket email '%s' sent to %d — %d open / %d escalated",
                     key, len(recipients), summary["open"], summary["escalated"])
        else:
            log.warning("bucket email '%s' send failed — will retry next tick", key)


# How often the Client Contact Status sweep runs. Case Tracker only needs to
# be polled occasionally — 24 h is plenty for "30-day no-contact" alerts.
_CLIENT_CONTACT_SWEEP_INTERVAL_SECONDS = 24 * 60 * 60
_CLIENT_CONTACT_LAST_SWEPT_KEY = "client_contact_last_swept_at"
_CLIENT_CONTACT_TRACKER_URL = "https://rjl-case-tracker.vercel.app/client-contact"

# Client Contact alerts only fire during firm-local business hours so the
# team doesn't get pinged at midnight or on weekends. Mon-Fri, inclusive
# start, exclusive end (so 17 means "through 4:59 PM").
_CLIENT_CONTACT_BUSINESS_HOUR_START = 9   # 9 AM Central
_CLIENT_CONTACT_BUSINESS_HOUR_END   = 17  # 5 PM Central
try:
    from zoneinfo import ZoneInfo
    _CLIENT_CONTACT_TZ: object | None = ZoneInfo("America/Chicago")
except Exception:
    _CLIENT_CONTACT_TZ = None


def _within_business_hours() -> bool:
    """True iff firm-local time is a weekday between 9 AM and 5 PM Central.
    Falls back to True (no gating) if zoneinfo isn't available, so the
    sweep still functions in a degraded environment."""
    if _CLIENT_CONTACT_TZ is None:
        return True
    from datetime import datetime
    now = datetime.now(_CLIENT_CONTACT_TZ)
    if now.weekday() >= 5:  # 5 = Sat, 6 = Sun
        return False
    return _CLIENT_CONTACT_BUSINESS_HOUR_START <= now.hour < _CLIENT_CONTACT_BUSINESS_HOUR_END


def _channel_id_by_case_number(client) -> dict[str, str]:
    """Walk every public channel and build a {case_no: channel_id} map by
    parsing the trailing -<digits> from each channel name (firm convention).
    One call to conversations.list per page (~1000 channels each) — fine
    even at the firm's 1465+ channels."""
    result: dict[str, str] = {}
    cursor: str | None = None
    while True:
        try:
            resp = client.conversations_list(
                types="public_channel",
                exclude_archived=True,
                limit=1000,
                cursor=cursor,
            )
        except Exception:
            log.exception("conversations.list failed in case-number lookup")
            return result
        for ch in resp.get("channels", []):
            name = ch.get("name", "") or ""
            m = _CASE_NUMBER_RE.search(name)
            if m:
                # Match was r"-\d+$" — strip the leading dash.
                case_no = name[m.start() + 1 :]
                result.setdefault(case_no, ch["id"])
        cursor = (resp.get("response_metadata") or {}).get("next_cursor")
        if not cursor:
            return result


def fire_client_contact_alerts(client) -> None:
    """Once-daily sweep over Case Tracker client-contact data. Posts a
    30-day no-contact warning to each active case channel that's lapsed,
    and higher-threshold reminders as the lapse continues. Tags users
    named in the channel topic. Deduped per (case, threshold, alert_key)
    so a fresh qualifying contact (or status change) re-arms the alert."""
    import client_contact_status as ccs

    # Bail before touching the gate if Case Tracker Supabase isn't configured.
    if not ccs.is_configured():
        return

    # Only fire alerts during firm-local business hours (Mon-Fri, 9 AM - 5 PM
    # Central). The 24 h gate doesn't get touched outside that window, so the
    # next eligible business-hours tick runs the sweep cleanly.
    if not _within_business_hours():
        return

    last_swept_raw = storage.get_config(_CLIENT_CONTACT_LAST_SWEPT_KEY, default="0")
    try:
        last_swept = float(last_swept_raw)
    except ValueError:
        last_swept = 0.0
    now = time.time()
    if now - last_swept < _CLIENT_CONTACT_SWEEP_INTERVAL_SECONDS:
        return

    log.info("client contact status sweep starting (Case Tracker)")

    rows = list(ccs.iter_rows())
    if not rows:
        # Configured but unreadable (bad key, network, empty). Do NOT update
        # the gate — fix the env and the next tick should pick it up.
        log.warning(
            "client contact sweep: 0 readable rows — Case Tracker Supabase "
            "misconfigured or empty. Will retry next tick."
        )
        return

    # Configured AND read successfully — commit the gate so we wait 24 h
    # before the next sweep, regardless of whether anything was overdue.
    storage.set_config(_CLIENT_CONTACT_LAST_SWEPT_KEY, str(now))

    # Case Tracker is the source of truth for what's "active". Cases that
    # left the open set (settled/disbursed, disengaged, referred) stop
    # getting alerts automatically.
    active_case_nos = {r.case_no for r in rows}
    previously_alerted = storage.alerted_case_numbers()
    deactivated = previously_alerted - active_case_nos
    if deactivated:
        log.info(
            "client contact: %d case(s) previously alerted on are no longer "
            "active in Case Tracker — no further alerts will fire",
            len(deactivated),
        )

    # Skip cases that Case Tracker still counts as recently contacted.
    overdue = [
        r for r in rows
        if r.contact_status != "contacted"
        and r.days_since_contact >= _CLIENT_CONTACT_THRESHOLDS[0]
    ]
    if not overdue:
        log.info("client contact sweep: %d active case(s), none overdue", len(rows))
        return

    by_case = _channel_id_by_case_number(client)
    log.info(
        "client contact sweep: %d active case(s) in Case Tracker, %d overdue, "
        "%d case channels indexed from Slack",
        len(active_case_nos), len(overdue), len(by_case),
    )

    posted: dict[int, int] = {t: 0 for t in _CLIENT_CONTACT_THRESHOLDS}

    for row in overdue:
        channel_id = row.slack_channel_id or by_case.get(row.case_no)
        if not channel_id:
            log.info("client contact: no channel for case %s (%s)",
                     row.case_no, row.client_name)
            continue

        # The HIGHEST threshold the case has crossed is the one that fires.
        # Lower crossed thresholds are back-recorded so they can't back-fire
        # later for this same alert_key.
        crossed = [t for t in _CLIENT_CONTACT_THRESHOLDS if row.days_since_contact >= t]
        if not crossed:
            continue
        current = crossed[-1]

        if not storage.should_send_client_contact_alert(
            row.case_no, current, row.alert_key
        ):
            continue

        text = _format_client_contact_text(client, channel_id, row, threshold=current)
        try:
            client.chat_postMessage(channel=channel_id, text=text)
            for t in crossed:
                storage.record_client_contact_alert(row.case_no, t, row.alert_key)
            posted[current] += 1
            log.info(
                "client contact %dd alert posted case=%s channel=%s days=%d status=%s",
                current, row.case_no, channel_id, row.days_since_contact,
                row.contact_status,
            )
        except Exception:
            log.exception("client contact %dd post failed case=%s channel=%s",
                          current, row.case_no, channel_id)

    summary = " ".join(f"{t}d={posted[t]}" for t in _CLIENT_CONTACT_THRESHOLDS)
    log.info("client contact sweep done: %s", summary)


# Ascending list of "no-contact" day thresholds. A case fires the alert for
# the HIGHEST threshold it has crossed; lower crossed thresholds are silently
# back-recorded so they can never back-fire later. Tweak this list to add
# / drop thresholds — _format_client_contact_text falls back to a generic
# template for any threshold without dedicated copy.
_CLIENT_CONTACT_THRESHOLDS = [25, 30, 45, 60, 75]


def _format_client_contact_text(client, channel_id: str, row, threshold: int) -> str:
    """Render the alert body, tagging every user mentioned in the channel
    topic. Includes Case Tracker contact status (Attempted — No Response /
    Not Attempted Recently). Severity language escalates with the threshold."""
    topic_users = _topic_user_ids(client, channel_id)
    mention = " ".join(f"<@{uid}>" for uid in topic_users) if topic_users else "team"
    client_label = f"*{row.client_name}*" if row.client_name else "the client"
    last_clause = f" since {row.last_interaction}" if row.last_interaction else ""
    days = row.days_since_contact

    status_label = getattr(row, "contact_status_label", "") or ""
    status_help = getattr(row, "contact_status_help", "") or ""
    last_attempt = getattr(row, "last_attempt", "") or ""
    details = getattr(row, "last_other_details", "") or ""

    status_lines = []
    if status_label:
        help_bit = f" — {status_help}" if status_help else ""
        status_lines.append(f"*Case Tracker status:* {status_label}{help_bit}")
    if last_attempt and status_label == "Attempted — No Response":
        status_lines.append(f"*Last attempt:* {last_attempt}")
    if details:
        status_lines.append(f"*Last logged note:* {details}")
    status_lines.append(f"<{_CLIENT_CONTACT_TRACKER_URL}|Open Client Contact>")
    status_block = "\n".join(status_lines)

    if threshold == 25:
        lead = (
            f":hourglass_flowing_sand: *Heads up: {days} days without contact* — {mention}\n\n"
            f"{client_label} hasn't had qualifying contact{last_clause}. Please reach out before the "
            f"30-day mark to keep the case on track."
        )
    elif threshold == 30:
        lead = (
            f":warning: *Client not contacted in {days} days* — {mention}\n\n"
            f"{client_label} has not had qualifying contact{last_clause}."
        )
    elif threshold == 45:
        lead = (
            f":rotating_light: *REMINDER: Client not contacted in {days} days* "
            f":rotating_light: — {mention}\n\n"
            f"{client_label} still has not had qualifying contact{last_clause}. "
            f"Please reach out today."
        )
    elif threshold == 60:
        lead = (
            f":no_entry: *URGENT: {days} days without contact* — {mention}\n\n"
            f"{client_label} has now gone {days} days without qualifying contact{last_clause}. "
            f"This case needs immediate attention."
        )
    elif threshold == 75:
        lead = (
            f":bangbang: *CRITICAL: {days} days without contact* :bangbang: — {mention}\n\n"
            f"{client_label} has gone {days}+ days without qualifying contact{last_clause}. "
            f"Escalate to the supervising attorney and document why this case has lapsed."
        )
    else:
        lead = (
            f":warning: *Client not contacted in {days} days* — {mention}\n\n"
            f"{client_label} has not had qualifying contact{last_clause}."
        )

    return (
        f"{lead}\n\n{status_block}\n\n"
        f"Log non-phone outreach with `@RJL-zap recent contact <type> - <details>` "
        f"(calls/texts sync from Quo automatically)."
    )


def _lifecycle_intake_participants(row: dict, fallback_setting_key: str) -> list[str]:
    """Who to @-mention on auto intake zaps (Case Setup / Client Intake /
    Doc Verification). Prefer the Slack user who created the channel; fall
    back to the admin setting list when the creator wasn't recorded."""
    creator = (row.get("creator_user_id") or "").strip()
    if creator:
        return [creator]
    return _ids_from_config(fallback_setting_key)


def fire_due_lifecycle_triggers(client) -> None:
    """Called from the reminder loop. Fires new_case (T+180s),
    case_setup (T+15min), calendar_sol (T+15min), client_intake (T+1h),
    and doc_verification (T+48h) for any channel that's past its delay
    but hasn't fired yet."""
    now = time.time()

    # All automatic lifecycle alerts are hard-gated to channels created within
    # _STALE_CHANNEL_SECONDS (5 days). A channel older than that never fires,
    # even if a lifecycle row somehow has an unfired column.
    age = _STALE_CHANNEL_SECONDS
    new_case_due   = storage.lifecycle_due(now, "new_case", NEW_CASE_DELAY_SECONDS, max_age_seconds=age)
    case_setup_due = storage.lifecycle_due(now, "case_setup", CASE_SETUP_DELAY_SECONDS, max_age_seconds=age)
    doc_ver_due    = storage.lifecycle_due(now, "doc_verification", DOC_VERIFICATION_DELAY_SECONDS, max_age_seconds=age)
    intake_due     = storage.lifecycle_due(now, "client_intake", CLIENT_INTAKE_DELAY_SECONDS, max_age_seconds=age)
    sol_due        = storage.lifecycle_due(now, "calendar_sol", CALENDAR_SOL_DELAY_SECONDS, max_age_seconds=age)

    if new_case_due or case_setup_due or doc_ver_due or intake_due or sol_due:
        log.info(
            "lifecycle sweep — new_case=%d case_setup=%d doc_verification=%d "
            "client_intake=%d calendar_sol=%d",
            len(new_case_due),
            len(case_setup_due), len(doc_ver_due),
            len(intake_due),
            len(sol_due),
        )

    if NEW_CASE_ON_FIRST_MESSAGE:
        for row in new_case_due:
            if storage.mark_lifecycle_fired(row["channel_id"], "new_case"):
                log.info("auto-firing new_case for #%s (%ds after creation)",
                         row["channel_id"], NEW_CASE_DELAY_SECONDS)
                try:
                    _do_simple_post_top_level(client, row["channel_id"], NEW_CASE)
                except Exception:
                    log.exception("auto new_case failed for channel=%s", row["channel_id"])

    for row in case_setup_due:
        participants = _lifecycle_intake_participants(
            row, "case_setup_participant_user_ids",
        )
        if storage.mark_lifecycle_fired(row["channel_id"], "case_setup"):
            try:
                log.info(
                    "auto-firing case_setup for #%s — assignee=%s",
                    row["channel_id"],
                    participants[0] if participants else "(none/team)",
                )
                _auto_start_followup(
                    client, row["channel_id"], CASE_SETUP,
                    "case_setup_escalation_user_ids", "case_setup",
                    participants=participants if participants else None,
                )
            except Exception:
                log.exception("auto case_setup failed for channel=%s", row["channel_id"])

    for row in doc_ver_due:
        participants = _lifecycle_intake_participants(
            row, "case_setup_participant_user_ids",
        )
        if storage.mark_lifecycle_fired(row["channel_id"], "doc_verification"):
            try:
                log.info(
                    "auto-firing doc_verification for #%s — assignee=%s",
                    row["channel_id"],
                    participants[0] if participants else "(none/team)",
                )
                _auto_start_followup(
                    client, row["channel_id"], DOC_VERIFICATION,
                    "doc_verification_escalation_user_ids", "doc_verification",
                    participants=participants if participants else None,
                )
            except Exception:
                log.exception("auto doc_verification failed for channel=%s", row["channel_id"])

    intake_skipped = 0
    for row in intake_due:
        participants = _lifecycle_intake_participants(
            row, "client_intake_assignee_user_ids",
        )
        if not participants:
            intake_skipped += 1
            continue
        if storage.mark_lifecycle_fired(row["channel_id"], "client_intake"):
            try:
                log.info(
                    "auto-firing client_intake for #%s — assignee=%s",
                    row["channel_id"], participants[0],
                )
                _auto_start_followup(
                    client, row["channel_id"], CLIENT_INTAKE,
                    "client_intake_escalation_user_ids", "client_intake",
                    participants=participants,
                )
            except Exception:
                log.exception("auto client_intake failed for channel=%s", row["channel_id"])
    if intake_skipped:
        log.warning(
            "%d channel(s) past the 1-hour Client Intake delay with no "
            "channel creator recorded and no "
            "'client_intake_assignee_user_ids' fallback — left pending.",
            intake_skipped,
        )

    sol_trigger = TRIGGERS.get("calendar_sol")
    if sol_trigger is not None:
        for row in sol_due:
            if storage.mark_lifecycle_fired(row["channel_id"], "calendar_sol"):
                try:
                    _auto_start_trigger_workflow(client, row["channel_id"], sol_trigger)
                except Exception:
                    log.exception("auto calendar_sol failed for channel=%s", row["channel_id"])


def _render_trigger_announcement(trigger: TriggerConfig) -> str:
    """Substitute `{mentions}` in a trigger's announcement with the user IDs
    configured under `trigger.mentions_setting_key`. Falls back to an empty
    string if no setting key is set (so non-mention triggers pass through
    unchanged)."""
    if not trigger.mentions_setting_key:
        return trigger.announcement
    ids = _ids_from_config(trigger.mentions_setting_key)
    mention_str = " ".join(f"<@{uid}>" for uid in ids)
    return trigger.announcement.replace("{mentions}", mention_str).replace("  ", " ").strip()


def _auto_start_trigger_workflow(client, channel: str, trigger: TriggerConfig) -> None:
    """Auto-start a TriggerConfig workflow at the top level of a channel
    (no @-mention required). Posts the announcement as a new parent
    message, then runs the same item/reaction flow as _start_workflow."""
    resp = client.chat_postMessage(channel=channel, text=_render_trigger_announcement(trigger))
    parent_ts = resp["ts"]
    if storage.workflow_by_thread(channel, parent_ts):
        return

    item_records: list[tuple[str, str]] = []
    for item in trigger.items:
        ir = client.chat_postMessage(channel=channel, thread_ts=parent_ts, text=item)
        item_records.append((item, ir["ts"]))
        try:
            client.reactions_add(channel=channel, name="hourglass_flowing_sand", timestamp=ir["ts"])
        except Exception:
            log.debug("could not add hourglass reaction", exc_info=True)

    client.chat_postMessage(
        channel=channel,
        thread_ts=parent_ts,
        text=(
            f"React :{COMPLETION_EMOJI}: on each item above when done, "
            f"or reply *done* / *complete* in this thread to close the checklist."
        ),
    )
    _trigger_people = _ids_from_config(trigger.mentions_setting_key) if trigger.mentions_setting_key else []
    storage.create_workflow(channel, parent_ts, trigger.name, item_records,
                            participants=_trigger_people,
                            channel_name=_channel_name_cached(client, channel))
    _cache_people_async(client, _trigger_people)
    log.info("auto-started %s workflow channel=%s parent_ts=%s items=%d",
             trigger.name, channel, parent_ts, len(item_records))


def _start_workflow(client, channel: str, parent_ts: str, trigger: TriggerConfig) -> None:
    if storage.workflow_by_thread(channel, parent_ts):
        return

    client.chat_postMessage(channel=channel, thread_ts=parent_ts, text=_render_trigger_announcement(trigger))

    item_records: list[tuple[str, str]] = []
    for item in trigger.items:
        resp = client.chat_postMessage(channel=channel, thread_ts=parent_ts, text=item)
        item_records.append((item, resp["ts"]))
        try:
            client.reactions_add(
                channel=channel, name="hourglass_flowing_sand", timestamp=resp["ts"]
            )
        except Exception:
            log.debug("could not add hourglass reaction", exc_info=True)

    client.chat_postMessage(
        channel=channel,
        thread_ts=parent_ts,
        text=(
            f"React :{COMPLETION_EMOJI}: on each item above when done, "
            f"or reply *done* / *complete* in this thread to close the checklist."
        ),
    )

    _trigger_people = _ids_from_config(trigger.mentions_setting_key) if trigger.mentions_setting_key else []
    storage.create_workflow(channel, parent_ts, trigger.name, item_records,
                            participants=_trigger_people,
                            channel_name=_channel_name_cached(client, channel))
    _cache_people_async(client, _trigger_people)
    log.info("started workflow channel=%s parent_ts=%s trigger=%s items=%d",
             channel, parent_ts, trigger.name, len(item_records))


def _fetch_message(client, channel: str, ts: str) -> dict | None:
    """Fetch one message, including replies that live only inside a thread.

    Escalation reminders are posted with thread_ts and never appear in
    channel history, so conversations.history misses them. reactions.get
    returns those messages (and their thread_ts) because a reaction is
    what brought us here.
    """
    try:
        resp = client.reactions_get(channel=channel, timestamp=ts, full=False)
        msg = resp.get("message")
        if msg:
            return msg
    except Exception:
        log.debug("reactions.get failed channel=%s ts=%s", channel, ts, exc_info=True)
    try:
        resp = client.conversations_history(
            channel=channel, latest=ts, oldest=ts, inclusive=True, limit=1,
        )
        return (resp.get("messages") or [None])[0]
    except Exception:
        log.debug("conversations.history failed channel=%s ts=%s",
                  channel, ts, exc_info=True)
    return None


def _workflow_for_message(client, channel: str, ts: str, item_user: str = ""):
    """Find the workflow a ✅ reaction should close.

    A ✅ on the task's own message closes it. A ✅ on a reply in the thread
    only counts when that reply is the bot's (e.g. the 48h escalation
    reminder) — people use ✅ on each other's messages to mean "seen".
    Returns (workflow, parent_ts) or (None, ts).
    """
    wf = storage.workflow_by_thread(channel, ts)
    if wf:
        return wf, ts

    msg = _fetch_message(client, channel, ts)
    if not msg:
        return None, ts

    bot_id = _bot_user_id(client)
    msg_user = msg.get("user") or ""
    # Bot posts usually have user=<bot> and/or bot_id set; item_user from the
    # reaction event is a backup when the fetch is sparse.
    is_bot_msg = bool(
        msg.get("bot_id")
        or (bot_id and msg_user == bot_id)
        or (bot_id and item_user == bot_id)
    )
    if not is_bot_msg:
        return None, ts

    parent = msg.get("thread_ts")
    if parent and parent != ts:
        wf = storage.workflow_by_thread(channel, parent)
        if wf:
            return wf, parent
    return None, ts


@app.event("reaction_added")
def handle_reaction_added(event, client):
    if event.get("reaction") not in COMPLETION_EMOJIS:
        return
    item = event.get("item") or {}
    if item.get("type") != "message":
        return
    ts = item.get("ts")
    channel = item.get("channel")

    # 1) ✅ on a checklist ITEM (reaction-tracked TriggerConfig workflows).
    workflow_id = storage.mark_item_complete(ts)
    if workflow_id is not None:
        _maybe_finalize(client, workflow_id)
        return

    # 2) ✅ on a workflow's PARENT message (or on the bot's own reminder in
    # that thread) → complete the whole workflow. Covers FollowUp tasks
    # (intros, case setup, client intake, doc verification, check pickup,
    # call back) that have no per-item reactions, so a ✅ closes them the
    # same as replying done / complete / <keyword>.
    if not (channel and ts):
        return
    wf, parent_ts = _workflow_for_message(
        client, channel, ts, item_user=event.get("item_user", ""))
    if not wf:
        log.info("✅ reaction on ts=%s channel=%s by user=%s (item_user=%s) "
                 "matched no workflow", ts, channel, event.get("user", ""),
                 event.get("item_user", ""))
        return
    log.info("✅ reaction by user=%s on ts=%s (parent=%s) closes workflow %s",
             event.get("user", ""), ts, parent_ts, wf["trigger_name"])
    _complete_workflow(
        client, wf, channel, parent_ts,
        author=event.get("user", ""), via="reaction",
        ack_if_already=False,
    )


@app.event("member_joined_channel")
def handle_member_joined(event, client):
    """When the bot itself joins a channel (manually or via auto-join), record
    lifecycle (so we don't miss new_case if channel_created was missed) and
    peek at the existing topic/purpose so we don't miss intros that were set
    before the bot was present."""
    try:
        bot_id = client.auth_test()["user_id"]
    except Exception:
        return
    if event.get("user") != bot_id:
        return
    channel_id = event.get("channel")
    if not channel_id:
        return
    try:
        info = client.conversations_info(channel=channel_id)
        ch = info.get("channel") or {}
        name = ch.get("name", "") or ""
        topic   = (ch.get("topic")   or {}).get("value", "") or ""
        purpose = (ch.get("purpose") or {}).get("value", "") or ""
        created_at = float(ch.get("created") or time.time())
        creator = ch.get("creator") or ""
    except Exception:
        log.debug("conversations.info failed for %s", channel_id, exc_info=True)
        return

    _ensure_channel_lifecycle(
        channel_id, created_at, channel_name=name, creator_user_id=creator,
    )

    if topic:
        _maybe_fire_intros_from_topic(client, channel_id, topic, channel_name=name)
    if purpose:
        _maybe_fire_intros_from_topic(client, channel_id, purpose, channel_name=name)


# A channel only qualifies for automatic alerts (lifecycle schedule + topic
# intros) if it was created within this window. Channels older than this are
# treated as "settled / pre-existing" — the bot still joins them and manual
# @-mention commands still work, but no automation fires. All lifecycle delays
# (max 48h) are well inside this window, so on-time fires are never blocked.
_STALE_CHANNEL_SECONDS = 5 * 24 * 60 * 60  # 5 days


def _ensure_channel_lifecycle(
    channel_id: str,
    created_at: float,
    channel_name: str = "",
    creator_user_id: str = "",
) -> dict | None:
    """Idempotently record lifecycle for the channel. Pre-marks every
    lifecycle trigger as already fired in two cases:

      1. The channel is older than _STALE_CHANNEL_SECONDS (so joining via
         the startup auto-join sweep doesn't fire stale automations).
      2. The channel name doesn't end in -<digits> (firm convention for
         case channels — e.g. lacayoarauzjose-1559). Channels without a
         case number still get the bot, but lifecycle automations stay
         silent until someone runs a manual command.

    `creator_user_id` (when known) is who intake zaps get assigned to.
    """
    storage.record_channel_created(
        channel_id, created_at, creator_user_id=creator_user_id,
    )

    is_stale = time.time() - created_at > _STALE_CHANNEL_SECONDS
    # Only suppress on case-number rule when we actually know the name.
    # An empty name (e.g. from a fallback path that couldn't look it up)
    # falls through to the normal flow rather than silently suppressing.
    no_case_number = bool(channel_name) and not _has_case_number(channel_name)

    if is_stale or no_case_number:
        lc = storage.channel_lifecycle(channel_id) or {}
        if not lc.get("new_case_fired_at"):
            storage.mark_new_case_fired(channel_id)
        for kind in ("case_setup", "doc_verification", "calendar_sol", "client_intake"):
            if not lc.get(f"{kind}_fired_at"):
                storage.mark_lifecycle_fired(channel_id, kind)
        if no_case_number and not is_stale:
            log.info("lifecycle pre-suppressed — channel '%s' (%s) has no case number; "
                     "auto-triggers will stay silent",
                     channel_name, channel_id)

    return storage.channel_lifecycle(channel_id)


@app.event("channel_created")
def handle_channel_created(event, client):
    auto_join.handle_channel_created(event, client)
    ch = event.get("channel") or {}
    channel_id = ch.get("id")
    if channel_id:
        # Slack gives `created` as epoch seconds; fall back to now if missing.
        created_at = float(ch.get("created") or time.time())
        name = ch.get("name", "") or ""
        creator = ch.get("creator") or ""
        _ensure_channel_lifecycle(
            channel_id, created_at, channel_name=name, creator_user_id=creator,
        )
        log.info(
            "recorded channel lifecycle for #%s (%s) — creator=%s, "
            "case_number=%s, new_case will fire in %ds "
            "(suppressed if no case number)",
            name or "?", channel_id, creator or "?",
            _has_case_number(name), NEW_CASE_DELAY_SECONDS,
        )


# Slack renders user mentions as either `<@U123>` or `<@U123|displayName>` —
# match both forms.
_TOPIC_ATTORNEY_RE  = re.compile(r"attorney[^A-Za-z<]*<@([A-Z0-9]+)(?:\|[^>]*)?>", re.IGNORECASE)
_TOPIC_PARALEGAL_RE = re.compile(r"paralegal[^A-Za-z<]*<@([A-Z0-9]+)(?:\|[^>]*)?>", re.IGNORECASE)
# LA (legal assistant) — "LA @Valeria". \bLA\b so it doesn't match inside
# other words; the char class allows the space / "@" between label and mention.
_TOPIC_LA_RE        = re.compile(r"\bLA\b[^A-Za-z<]*<@([A-Z0-9]+)(?:\|[^>]*)?>", re.IGNORECASE)
# Case channels end in -<digits>, e.g. "lacayoarauzjose-1559". Auto-triggers
# only fire for matching channels; everything else still gets the bot but
# stays silent until someone runs a manual @-mention command.
_CASE_NUMBER_RE     = re.compile(r"-\d+$")
# Close-reply matching. Leading @-mentions are stripped first so
# "@RJL-zap done" / "@RJL-zap already done" work.
_LEADING_MENTION_RE = re.compile(r"^\s*(?:<@[A-Z0-9]+(?:\|[^>]*)?>\s*)+")
# A check mark typed as a thread reply (Slack sends ":white_check_mark:" or
# the raw character) counts as the word "done".
_CHECK_EMOJI_RE = re.compile(
    r":(?:white_check_mark|heavy_check_mark|ballot_box_with_check)"
    r"(?:::skin-tone-\d)?:|[\u2705\u2714\u2611]\ufe0f?"
)
# Words that mean "not actually finished" when they appear before a close word.
_CLOSE_NEGATORS = frozenset({
    "not", "no", "never", "almost", "nearly", "halfway", "half",
    "partially", "partly", "mostly", "barely", "hardly",
    "aint", "ain't",
})
# Future / obligation phrasing — "will be done", "need to complete", etc.
_CLOSE_FUTURE = frozenset({
    "will", "gonna", "going", "wanna", "want", "wants",
    "need", "needs", "should", "must", "shall", "be",
})
_CLOSE_QUESTION_STARTS = frozenset({
    "is", "are", "was", "were", "has", "have", "had", "did", "does", "do",
    "can", "could", "would", "when", "what", "why", "how", "who", "where",
    "any", "anyone",
})
# Generic close words accepted for every workflow, plus the workflow's own
# keyword (e.g. scheduled / confirmed) when provided.
_GENERIC_CLOSE_WORDS = frozenset({"done", "complete", "completed"})


def _is_close_reply(text: str, done_word: str = "done") -> bool:
    """True for short affirmations that the task is finished.

    Accepts: "done", "Done.", "already done", "all done", "it's completed",
    "this is done", "done already", "scheduled already", etc. For the 5-star
    review decision (`done_word="yes/no"`), bare "yes" / "no" also count.
    Rejects: "not done", "almost complete", "halfway done", "will be done
    tomorrow", and longer status chatter.
    """
    cleaned = _LEADING_MENTION_RE.sub("", text or "").strip()
    cleaned = _CHECK_EMOJI_RE.sub(" done ", cleaned)
    if not cleaned or "?" in cleaned:
        return False
    words = re.findall(r"[a-z0-9']+", cleaned.lower())
    if not words:
        return False
    # Keep this to short confirmations — longer messages are status chatter.
    if len(words) > 8:
        return False
    # "Is this done", "Did you complete it" — a question without the "?".
    if words[0] in _CLOSE_QUESTION_STARTS:
        return False

    close_words = set(_GENERIC_CLOSE_WORDS)
    # "yes/no" (5-star review) → both words count; plain "done" stays one word.
    if done_word:
        close_words.update(
            p for p in re.split(r"[/\s]+", done_word.lower()) if p
        )

    for i, w in enumerate(words):
        if w not in close_words:
            continue
        prev = words[i - 1] if i else ""
        prev2 = words[i - 2] if i >= 2 else ""
        # "not done", "almost done", "not yet done", "haven't done"
        # Skip when the close word itself is also a negator (e.g. bare "no"
        # for the 5-star review decision) — only leading context negates.
        if w not in _CLOSE_NEGATORS:
            if prev in _CLOSE_NEGATORS or prev2 in _CLOSE_NEGATORS:
                continue
            if prev.endswith("n't") or prev2.endswith("n't"):
                continue
            # "will be done", "need to complete", "should be done"
            if prev in _CLOSE_FUTURE or prev2 in _CLOSE_FUTURE:
                continue
        return True
    return False


def _maybe_fire_intros_from_topic(client, channel_id: str, topic_text: str,
                                  channel_name: str | None = None) -> None:
    """Parse the channel topic/purpose for `Attorney @X` / `Paralegal @Y`
    mentions and auto-fire the respective intro workflows for those people.

    Two gates:
      1. Case-number convention — channel name must end in -<digits>.
      2. Freshness — the channel must have been created recently (within
         _STALE_CHANNEL_SECONDS). Intros are meant to fire when a *new* case
         channel first gets its attorney/paralegal assigned. Editing the
         topic of an existing/settled channel (e.g. appending "(settled)")
         must NOT fire intros or kick off any lifecycle automation.
    """
    if not channel_id or not topic_text:
        return

    name, created_at = _lookup_channel_meta(client, channel_id)
    if not name and channel_name:
        name = channel_name

    if not _has_case_number(name):
        log.info(
            "intros skipped — channel '%s' (%s) has no case number; "
            "manual @-mention still works",
            name, channel_id,
        )
        return

    # Capture Attorney / Paralegal / LA for the Open Items page. This runs for
    # ANY case channel regardless of age — a settled channel's topic still
    # tells us the case team — so it happens before the freshness gate below.
    _capture_channel_roles(client, channel_id, topic_text, name)

    if created_at and (time.time() - created_at > _STALE_CHANNEL_SECONDS):
        age_h = (time.time() - created_at) / 3600
        log.info(
            "intros skipped — channel '%s' (%s) was created %.0fh ago, not a "
            "new case channel (topic edit, not initial assignment); "
            "manual @-mention still works",
            name, channel_id, age_h,
        )
        return

    # Make sure the lifecycle row reflects the channel's REAL creation time so
    # this topic event doesn't (re-)arm the time-based schedule. For a genuine
    # new case channel the row already exists from handle_channel_created and
    # this is a no-op; for anything else _ensure_channel_lifecycle suppresses.
    if created_at:
        _ensure_channel_lifecycle(channel_id, created_at, channel_name=name)

    bot_id = client.auth_test()["user_id"]
    attorney_id  = _first_match(_TOPIC_ATTORNEY_RE,  topic_text, exclude=bot_id)
    paralegal_id = _first_match(_TOPIC_PARALEGAL_RE, topic_text, exclude=bot_id)
    log.info(
        "topic/purpose parse for #%s — attorney=%s paralegal=%s text=%r",
        channel_id, attorney_id, paralegal_id, topic_text[:300],
    )

    # Paralegal intro fires immediately so the paralegal starts client contact
    # right away. Attorney intro is deferred by ATTORNEY_INTRO.initial_delay_seconds
    # (1 hour) so the attorney isn't pinged at the same instant — gives the
    # paralegal time to make first contact before the attorney is paged.
    if paralegal_id and storage.set_intro_fired_for(channel_id, "paralegal", paralegal_id):
        log.info("auto-firing paralegal_intro for %s in #%s", paralegal_id, channel_id)
        try:
            _auto_start_followup(
                client, channel_id, PARALEGAL_INTRO,
                "paralegal_intro_escalation_user_ids", "paralegal_intro",
                participants=[paralegal_id],
            )
        except Exception:
            log.exception("auto paralegal_intro failed for channel=%s", channel_id)

    if attorney_id and storage.set_intro_fired_for(channel_id, "attorney", attorney_id):
        delay = max(0.0, float(ATTORNEY_INTRO.initial_delay_seconds))
        if delay <= 0:
            log.info("auto-firing attorney_intro for %s in #%s", attorney_id, channel_id)
            try:
                _auto_start_followup(
                    client, channel_id, ATTORNEY_INTRO,
                    "attorney_intro_escalation_user_ids", "attorney_intro",
                    participants=[attorney_id],
                )
            except Exception:
                log.exception("auto attorney_intro failed for channel=%s", channel_id)
        else:
            log.info("deferring attorney_intro for %s in #%s by %.0fs",
                     attorney_id, channel_id, delay)
            storage.schedule_deferred_action(
                channel_id, "attorney_intro", attorney_id, time.time() + delay,
            )


def _lookup_channel_name(client, channel_id: str) -> str:
    return _lookup_channel_meta(client, channel_id)[0]


def _capture_channel_roles(client, channel_id: str, topic_text: str,
                           channel_name: str) -> None:
    """Parse Attorney / Paralegal / LA from a channel topic and store them,
    plus cache their display names, so the Open Items page can show and sort
    by role. Only writes roles it actually finds (COALESCE upsert), so a
    partial topic never clears a previously-known role."""
    if not channel_id or not topic_text:
        return
    try:
        bot_id = client.auth_test()["user_id"]
    except Exception:
        bot_id = None
    attorney = _first_match(_TOPIC_ATTORNEY_RE, topic_text, exclude=bot_id)
    paralegal = _first_match(_TOPIC_PARALEGAL_RE, topic_text, exclude=bot_id)
    la = _first_match(_TOPIC_LA_RE, topic_text, exclude=bot_id)
    if not (attorney or paralegal or la):
        return
    try:
        storage.upsert_channel_roles(channel_id, channel_name, attorney, paralegal, la)
    except Exception:
        log.exception("could not store channel roles for %s", channel_id)
        return
    _cache_people_async(client, [attorney, paralegal, la])


def backfill_channel_roles(client) -> None:
    """One pass over every public channel, reading each channel's name + topic
    straight from conversations.list (no per-channel API call) and recording
    the Attorney / Paralegal / LA it names. Runs at startup and daily so the
    Open Items page has roles for existing/old channels, not just ones whose
    topic changed while the bot was running."""
    try:
        bot_id = client.auth_test()["user_id"]
    except Exception:
        bot_id = None

    cursor = None
    scanned = matched = 0
    people: set[str] = set()
    while True:
        try:
            resp = client.conversations_list(
                types="public_channel", exclude_archived=True,
                limit=1000, cursor=cursor,
            )
        except Exception:
            log.exception("backfill_channel_roles: conversations.list failed")
            return
        for ch in resp.get("channels", []):
            scanned += 1
            name = ch.get("name", "") or ""
            if not _has_case_number(name):
                continue
            topic = (ch.get("topic") or {}).get("value", "") or ""
            if not topic:
                continue
            attorney = _first_match(_TOPIC_ATTORNEY_RE, topic, exclude=bot_id)
            paralegal = _first_match(_TOPIC_PARALEGAL_RE, topic, exclude=bot_id)
            la = _first_match(_TOPIC_LA_RE, topic, exclude=bot_id)
            if not (attorney or paralegal or la):
                continue
            try:
                storage.upsert_channel_roles(ch["id"], name, attorney, paralegal, la)
                matched += 1
                for u in (attorney, paralegal, la):
                    if u:
                        people.add(u)
            except Exception:
                log.exception("backfill: upsert failed for %s", ch.get("id"))
        cursor = (resp.get("response_metadata") or {}).get("next_cursor")
        if not cursor:
            break

    _cache_people_async(client, people)
    log.info("channel-roles backfill: scanned %d channels, stored roles for %d",
             scanned, matched)


def backfill_channel_roles_async(client) -> None:
    threading.Thread(target=backfill_channel_roles, args=(client,), daemon=True).start()


_ROLES_BACKFILL_INTERVAL_SECONDS = 24 * 60 * 60
_ROLES_BACKFILL_LAST_KEY = "channel_roles_backfill_at"


def fire_channel_roles_backfill(client) -> None:
    """Daily refresh of channel roles, gated like the other daily sweeps so a
    fast reminder tick doesn't re-scan every few minutes."""
    try:
        last = float(storage.get_config(_ROLES_BACKFILL_LAST_KEY, default="0") or 0)
    except ValueError:
        last = 0.0
    if time.time() - last < _ROLES_BACKFILL_INTERVAL_SECONDS:
        return
    storage.set_config(_ROLES_BACKFILL_LAST_KEY, str(time.time()))
    backfill_channel_roles(client)


def _attorney_from_channel_topic(client, channel_id: str) -> str | None:
    """Pull the attorney user ID from the channel topic, e.g.
    "Attorney @Jesus | Paralegal @Lyliana" → U_JESUS. None on miss or
    lookup failure."""
    try:
        info = client.conversations_info(channel=channel_id)
        topic = ((info.get("channel") or {}).get("topic") or {}).get("value", "") or ""
    except Exception:
        log.debug("topic lookup failed for %s", channel_id, exc_info=True)
        return None
    if not topic:
        return None
    try:
        bot_id = client.auth_test()["user_id"]
    except Exception:
        bot_id = None
    return _first_match(_TOPIC_ATTORNEY_RE, topic, exclude=bot_id)


def _lookup_channel_meta(client, channel_id: str) -> tuple[str, float]:
    """Return (name, created_at_epoch) for a channel. created_at is 0.0 if
    the lookup fails or Slack omits it."""
    try:
        info = client.conversations_info(channel=channel_id)
        ch = info.get("channel") or {}
        return (ch.get("name", "") or "", float(ch.get("created") or 0))
    except Exception:
        log.debug("could not fetch channel meta for %s", channel_id, exc_info=True)
        return ("", 0.0)


def _has_case_number(channel_name: str) -> bool:
    return bool(_CASE_NUMBER_RE.search(channel_name or ""))


def _topic_user_ids(client, channel_id: str) -> list[str]:
    """Return the @-mentioned user IDs from the channel TOPIC only,
    de-duplicated, with the bot itself filtered out. The channel
    description/purpose is intentionally ignored — the firm uses the
    topic as the single source of truth for who works the case, and
    stale or different mentions in the description must never cause
    the wrong people to be pinged."""
    try:
        info = client.conversations_info(channel=channel_id)
        ch = info.get("channel") or {}
        topic = (ch.get("topic") or {}).get("value", "") or ""
    except Exception:
        log.debug("conversations.info failed for %s", channel_id, exc_info=True)
        return []
    try:
        bot_id = client.auth_test()["user_id"]
    except Exception:
        bot_id = None
    seen: list[str] = []
    for uid in re.findall(r"<@([A-Z0-9]+)(?:\|[^>]*)?>", topic):
        if uid != bot_id and uid not in seen:
            seen.append(uid)
    return seen


def _first_match(pattern, text: str, exclude: str | None = None) -> str | None:
    for m in pattern.finditer(text):
        uid = m.group(1)
        if uid != exclude:
            return uid
    return None


# Belt-and-suspenders subtype-specific routes. The general @app.event("message")
# handler below also catches these, but in some Bolt deployments the subtype
# router fires while the generic handler doesn't (or vice-versa). Both running
# is safe because _maybe_fire_intros_from_topic / set_intro_fired_for are
# idempotent — the second call is a no-op.
@app.event({"type": "message", "subtype": "channel_topic"})
def handle_channel_topic_event(event, client):
    channel_id = event.get("channel")
    if not channel_id:
        return
    log.info("explicit channel_topic event channel=%s topic=%r text=%r",
             channel_id, (event.get("topic") or "")[:200], (event.get("text") or "")[:200])
    combined = f"{event.get('text') or ''}\n{event.get('topic') or ''}"
    _maybe_fire_intros_from_topic(client, channel_id, combined)


@app.event({"type": "message", "subtype": "channel_purpose"})
def handle_channel_purpose_event(event, client):
    channel_id = event.get("channel")
    if not channel_id:
        return
    log.info("explicit channel_purpose event channel=%s purpose=%r text=%r",
             channel_id, (event.get("purpose") or "")[:200], (event.get("text") or "")[:200])
    combined = f"{event.get('text') or ''}\n{event.get('purpose') or ''}"
    _maybe_fire_intros_from_topic(client, channel_id, combined)


@app.event("message")
def handle_message(event, client):
    """Handles channel topic/purpose updates and the keyword-driven
    Mediation Checklist / Check Pickup / Review Request triggers."""
    subtype = event.get("subtype")
    channel_id = event.get("channel")
    if not channel_id:
        return

    # Case-channel asks for the 4pm unanswered report. Recorded off the
    # handler thread. Bot posts and join/topic noise are ignored.
    if (not event.get("bot_id")
            and subtype in (None, "file_share", "thread_broadcast", "me_message")
            and unanswered.may_be_ask(event.get("text") or "")):
        try:
            unanswered.note_live_message_async(
                client, event, _channel_name_cached(client, channel_id))
        except Exception:
            log.exception("unanswered ask note failed channel=%s", channel_id)

    # Diagnostic: log every subtype event the bot receives. Normal user
    # messages (no subtype) are NOT logged here to avoid spam — they'll
    # surface via the trigger-phrase-detected line further down if
    # applicable.
    if subtype:
        log.info("subtype message event — subtype=%s channel=%s", subtype, channel_id)

    # Channel description / topic was set or changed → parse for intros.
    # Slack populates the `text` field with @-mention substitutions (`<@USERID>`)
    # but the bare `topic`/`purpose` field is the literal stored value, which
    # may or may not have substitutions depending on how it was set. Pass both
    # so the regex has the best chance of matching.
    if subtype == "channel_topic":
        log.info("handling channel_topic in channel=%s topic=%r text=%r",
                 channel_id, (event.get("topic") or "")[:200], (event.get("text") or "")[:200])
        combined = f"{event.get('text') or ''}\n{event.get('topic') or ''}"
        _maybe_fire_intros_from_topic(client, channel_id, combined)
        return
    if subtype == "channel_purpose":
        log.info("handling channel_purpose in channel=%s purpose=%r text=%r",
                 channel_id, (event.get("purpose") or "")[:200], (event.get("text") or "")[:200])
        combined = f"{event.get('text') or ''}\n{event.get('purpose') or ''}"
        _maybe_fire_intros_from_topic(client, channel_id, combined)
        return

    text = event.get("text") or ""

    # DocketFlow posts as an app user (bot_id set). When it calendars a
    # mediation, start the Zapier Mediation Tasks sequence on that message.
    if event.get("bot_id") or event.get("app_id"):
        if is_docketflow_mediation_event(text):
            log.info(
                "docketflow mediation calendared channel=%s ts=%s text=%r",
                channel_id, event.get("ts"), text[:200],
            )
            try:
                _start_mediation(
                    client, channel_id, event["ts"], text, source="docketflow")
            except Exception:
                log.exception(
                    "docketflow mediation checklist failed channel=%s", channel_id)
        return

    # Skip other message subtypes (channel_join, file_share, etc.).
    # NOTE: we deliberately do NOT skip thread replies here — phrase triggers
    # (start disbursement / law firm can be paid / RJL has been paid /
    # mediation checklist) should fire even when posted inside a thread.
    if subtype:
        return

    lowered = text.lower()

    # Thread reply that completes the workflow for this thread. Accepts short
    # affirmations with the generic close words (done / complete / completed)
    # OR the workflow's own keyword (e.g. `scheduled` for Check Pickup,
    # `confirmed` for Document Verification) — including "already done",
    # "all done", "done already", etc. Leading @-mentions are stripped so
    # "@RJL-zap done" works. On a match: mark complete, cancel any pending
    # escalation, and reply to confirm. If the task was already closed,
    # still ack so the user isn't left wondering whether the bot heard them.
    thread_ts = event.get("thread_ts")
    if thread_ts and not _bot_is_mentioned(client, text):
        wf = storage.workflow_by_thread(channel_id, thread_ts)
        if wf:
            done_word = _WORKFLOW_DONE_WORD.get(wf["trigger_name"], "done")
            dismiss_kind = _dismiss_reply_kind(text)
            if dismiss_kind:
                _dismiss_workflow(
                    client, wf, channel_id, thread_ts, dismiss_kind,
                    author=event.get("user", ""), via="reply",
                )
                return
            if _is_close_reply(text, done_word):
                _complete_workflow(
                    client, wf, channel_id, thread_ts,
                    author=event.get("user", ""), via="reply",
                    ack_if_already=True,
                )
                return

    # Diagnostic: log whenever any auto-trigger phrase appears in a user
    # message, so a future "trigger didn't fire" report can be debugged
    # from Railway logs (author, thread context, raw text).
    if (MEDIATION.phrase in lowered
            or DISBURSEMENT.phrase in lowered
            or CHECK_PICKUP_AUTO_PHRASE in lowered
            or REVIEW_REQUEST_AUTO_PHRASE.lower() in lowered):
        log.info(
            "trigger phrase detected channel=%s author=%s in_thread=%s text=%r",
            channel_id, event.get("user", ""),
            bool(event.get("thread_ts")), text[:200],
        )

    # Auto-fire Mediation Checklist on any message containing the phrase
    # (matches the legacy Zapier "search for 'Mediation Checklist'" trigger).
    # Skip if the bot is @-mentioned in this message — app_mention is
    # already handling it.
    if MEDIATION.phrase in lowered and not _bot_is_mentioned(client, text):
        _start_mediation(
            client, channel_id, event["ts"], text, source="phrase")
        return

    # Auto-fire 30-Day Disbursement when an authorized user posts "start disbursement"
    # No @-mention required — the message itself is the trigger.
    if DISBURSEMENT.phrase in lowered:
        author = event.get("user", "")
        if author and not _bot_is_mentioned(client, text):
            try:
                _start_disbursement(client, channel_id, author)
            except Exception:
                log.exception("auto disbursement failed for channel=%s", channel_id)
            return

    # Auto-fire Check Pickup when a configured user posts the trigger phrase
    # (legacy Zapier "law firm can be paid" from:@paralegal trigger).
    if CHECK_PICKUP_AUTO_PHRASE in lowered:
        trigger_users = _ids_from_config("check_pickup_trigger_user_ids")
        author = event.get("user", "")
        if trigger_users and author in trigger_users and not _bot_is_mentioned(client, text):
            # Tag the triggering user AND the attorney from the channel topic
            # (if one is named), so the supervising attorney is in the loop
            # from the moment the pickup is needed — not only when the 5-day
            # backup escalation fires.
            attorney_id = _attorney_from_channel_topic(client, channel_id)
            participants = [author]
            if attorney_id and attorney_id != author:
                participants.append(attorney_id)
            log.info("auto-firing check_pickup from user=%s in #%s (attorney=%s)",
                     author, channel_id, attorney_id)
            try:
                _auto_start_followup(
                    client, channel_id, CHECK_PICKUP,
                    "check_pickup_backup_user_ids", "check_pickup",
                    participants=participants,
                )
            except Exception:
                log.exception("auto check_pickup failed for channel=%s", channel_id)
            return

    # New Case Assignment fires on channel creation (see handle_channel_created /
    # handle_member_joined) — no first-message hook here.

    # Auto-fire 5-star review prompt when a configured user posts "RJL has been paid"
    # (3-minute delay so the message lands after the case is settled in Slack)
    if REVIEW_REQUEST_AUTO_PHRASE.lower() in lowered:
        trigger_users = _ids_from_config("review_request_trigger_user_ids")
        author = event.get("user", "")
        if trigger_users and author in trigger_users and not _bot_is_mentioned(client, text):
            log.info("auto-firing review_request from user=%s in #%s", author, channel_id)
            try:
                topic_ids = _topic_user_ids(client, channel_id)
                mention_str = " ".join(f"<@{uid}>" for uid in topic_ids)
                extras = " ".join(f"<@{uid}>" for uid in _ids_from_config(REVIEW_REQUEST.extras_setting_key))
                msg_text = (
                    REVIEW_REQUEST.message
                    .replace("{mentions}", mention_str)
                    .replace("{extras}", extras)
                    .strip()
                )
                storage.schedule_message(
                    channel_id=channel_id,
                    thread_ts="",
                    send_after=time.time() + 3 * 60,
                    text=msg_text,
                    create_workflow_as="review_request",
                )
            except Exception:
                log.exception("auto review_request scheduling failed for channel=%s", channel_id)
            return



_BOT_ID_CACHE: str | None = None


def _bot_user_id(client) -> str | None:
    global _BOT_ID_CACHE
    if _BOT_ID_CACHE is None:
        try:
            _BOT_ID_CACHE = client.auth_test()["user_id"]
        except Exception:
            return None
    return _BOT_ID_CACHE


def _bot_is_mentioned(client, text: str) -> bool:
    bot_id = _bot_user_id(client)
    return bool(bot_id) and f"<@{bot_id}>" in text


@app.event("reaction_removed")
def handle_reaction_removed(event, client):
    if event.get("reaction") not in COMPLETION_EMOJIS:
        return
    item = event.get("item") or {}
    if item.get("type") != "message":
        return
    storage.mark_item_incomplete(item.get("ts"))


def _maybe_finalize(client, workflow_id: int) -> None:
    if storage.workflow_open_items(workflow_id):
        return
    wf = storage.workflow_by_id(workflow_id)
    if not wf or wf.get("completed_at"):
        return
    storage.mark_workflow_complete(workflow_id)
    client.chat_postMessage(
        channel=wf["channel_id"],
        thread_ts=wf["parent_ts"],
        text=":tada: All items complete. Nice work!",
    )


def main() -> None:
    storage.init_db()
    _migrate_client_contact_gate()
    _reopen_false_completed_disb_steps()
    _capture_workspace_url()
    _log_startup_config()
    reminders.start_reminder_loop(app.client)
    threading.Thread(target=web.start, daemon=True).start()
    if os.getenv("AUTO_JOIN_CHANNELS", "1") not in ("0", "false", "False", ""):
        auto_join.join_all_public_channels_async(app.client)
    # Populate Attorney/Paralegal/LA for existing channels so the Open Items
    # page has roles immediately, not only after a topic changes.
    backfill_channel_roles_async(app.client)
    log.info("Starting bot in Socket Mode")
    SocketModeHandler(app, os.environ["SLACK_APP_TOKEN"]).start()


def _reopen_false_completed_disb_steps() -> None:
    """One-shot: disbursement steps have no checklist items, so an older
    reminder path auto-marked them complete ~24h after posting. Reopen any
    that were closed that way so they stay on the scoreboard until someone
    replies done or reacts ✅."""
    marker = "disb_steps_reopen_v1"
    if storage.get_config(marker):
        return
    n = storage.reopen_itemless_completed(DISB_STEP_TRIGGERS)
    storage.set_config(marker, str(time.time()))
    log.info("reopened %d auto-closed disbursement step(s) (one-shot %s)", n, marker)


def _migrate_client_contact_gate() -> None:
    """One-shot: the first deploy of the Client Contact sweep had a bug
    where the gate timestamp got recorded even when the spreadsheet ID
    wasn't yet configured — so the first tick locked the sweep out for
    24 hrs. This clears the stale timestamp once on the first boot after
    the fix lands, so the next tick can run the sweep cleanly."""
    marker = "client_contact_gate_v2_migrated"
    if storage.get_config(marker):
        return
    storage.set_config(_CLIENT_CONTACT_LAST_SWEPT_KEY, "0")
    storage.set_config(marker, str(time.time()))
    log.info("client contact gate timestamp reset (one-shot v2 migration)")


def _capture_workspace_url() -> None:
    """Store the workspace URL so the Open Items page can build Slack deep
    links (https://<workspace>.slack.com/archives/<channel>/p<ts>)."""
    try:
        url = (app.client.auth_test().get("url") or "").rstrip("/")
    except Exception:
        log.debug("auth_test failed while capturing workspace URL", exc_info=True)
        return
    if url:
        storage.set_config("slack_workspace_url", url)
        log.info("workspace URL for deep links: %s", url)


def _log_startup_config() -> None:
    """One-line snapshot of which auto-triggers will actually fire, so
    misconfigured settings are visible on every deploy."""
    keys = [
        ("client_intake_assignee_user_ids",  "Client Intake fallback (creator preferred)"),
        ("disbursement_authorized_user_ids", "Disbursement phrase trigger"),
        ("check_pickup_trigger_user_ids",    "Check Pickup phrase trigger"),
        ("review_request_trigger_user_ids",  "Review Request phrase trigger"),
        ("case_setup_participant_user_ids",  "Case Setup / Doc Verification fallback (creator preferred)"),
    ]
    for key, label in keys:
        ids = _ids_from_config(key)
        if "fallback" in label.lower():
            status = (
                f"{len(ids)} fallback user(s)" if ids
                else "no fallback (channel creator only)"
            )
        else:
            status = (
                f"{len(ids)} user(s) configured" if ids
                else "DISABLED (empty)"
            )
        log.info("config check — %s: %s (key=%s)", label, status, key)

    import client_contact_status as ccs
    log.info(
        "config check — Client Contact (Case Tracker): %s",
        "configured" if ccs.is_configured() else "DISABLED (set CASE_TRACKER_SUPABASE_URL + SECRET_KEY)",
    )


if __name__ == "__main__":
    main()
