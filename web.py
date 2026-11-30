import os
import threading
from functools import wraps

from flask import Flask, redirect, render_template, request, Response, send_from_directory, url_for

import storage
import unanswered
from config import (
    WORKFLOW_BUCKETS,
    WORKFLOW_BUCKET_OF,
    WORKFLOW_DONE_WORD,
    WORKFLOW_LABELS,
)

# Intake zaps are tagged to the channel creator, so the Open Items page
# filters those rows by the stored participant rather than a topic role.
_INTAKE_TRIGGERS = frozenset(
    t for key, _label, trigs, _role in WORKFLOW_BUCKETS if key == "intake" for t in trigs
)


def _hidden_scoreboard_ids() -> set[str]:
    raw = storage.get_config("scoreboard_hidden_user_ids", default="") or ""
    return {uid.strip() for uid in raw.split(",") if uid.strip()}


def _scoreboard_people_by_role() -> dict[str, list[dict]]:
    """Unique Attorney / Paralegal / LA people from channel topics, for the
    admin show/hide toggles."""
    roles = storage.get_channel_roles()
    names = storage.get_user_names()
    hidden = _hidden_scoreboard_ids()
    buckets = {
        "attorney": {},
        "paralegal": {},
        "la": {},
    }
    key_of = {"attorney_id": "attorney", "paralegal_id": "paralegal", "la_id": "la"}
    for cr in roles.values():
        for col, bucket in key_of.items():
            uid = cr.get(col)
            if uid:
                buckets[bucket][uid] = names.get(uid, uid)
    out = {}
    for bucket, people in buckets.items():
        out[bucket] = sorted(
            ({"uid": uid, "name": name, "hidden": uid in hidden}
             for uid, name in people.items()),
            key=lambda p: p["name"].lower(),
        )
    return out


def _seed_hidden_scoreboard_people() -> None:
    """First run: hide Laura Ramos James (managing attorney) from the
    per-person breakdown so the scoreboard lists practicing attorneys.
    Admins can toggle anyone back on from settings."""
    if storage.get_config("scoreboard_hidden_seeded"):
        return
    names = storage.get_user_names()
    found: list[str] = []
    for uid, name in (names or {}).items():
        if (name or "").strip().lower() == "laura ramos james":
            found.append(uid)
    laura_id = (storage.get_config("disbursement_laura_user_id", default="") or "").strip()
    if laura_id and laura_id not in found:
        found.append(laura_id)
    if not found:
        return
    existing = _hidden_scoreboard_ids()
    existing.update(found)
    storage.set_config("scoreboard_hidden_user_ids", ",".join(sorted(existing)))
    storage.set_config("scoreboard_hidden_seeded", "1")


def build_scoreboard(start_ts: float, end_ts: float) -> list:
    """Per-bucket counts for the window (created / open / escalated /
    completed, where created == open + completed and escalated ⊆ open).
    Loads the full window (all statuses) so it's independent of the table's
    status filter. Attorney & Paralegal buckets also get a per-person
    breakdown (by the channel-topic role) under `people`."""
    _seed_hidden_scoreboard_people()
    rows = storage.workflows_in_window(start_ts, end_ts, status="all")
    roles = storage.get_channel_roles()
    names = storage.get_user_names()
    hidden = _hidden_scoreboard_ids()

    tally = {key: {"created": 0, "open": 0, "escalated": 0, "completed": 0}
             for key, _l, _t, _r in WORKFLOW_BUCKETS}
    role_of = {key: role for key, _l, _t, role in WORKFLOW_BUCKETS}
    # per-bucket: uid -> {open, escalated}
    people = {key: {} for key, _l, _t, role in WORKFLOW_BUCKETS if role}
    # per-bucket open counts by trigger (used on cards with no people breakdown)
    open_types = {key: {} for key, _l, _t, _r in WORKFLOW_BUCKETS}

    for r in rows:
        bkey = WORKFLOW_BUCKET_OF.get(r["trigger_name"])
        if not bkey:
            continue
        t = tally[bkey]
        t["created"] += 1
        is_open = not r.get("completed_at")
        if is_open:
            t["open"] += 1
            if r.get("escalations_sent"):
                t["escalated"] += 1
            ot = open_types[bkey].setdefault(
                r["trigger_name"], {"open": 0, "escalated": 0},
            )
            ot["open"] += 1
            if r.get("escalations_sent"):
                ot["escalated"] += 1
        else:
            t["completed"] += 1

        role_key = role_of.get(bkey)
        if role_key and is_open:
            uid = (roles.get(r["channel_id"]) or {}).get(role_key)
            if uid and uid not in hidden:
                p = people[bkey].setdefault(uid, {"open": 0, "escalated": 0})
                p["open"] += 1
                if r.get("escalations_sent"):
                    p["escalated"] += 1

    out = []
    for key, label, trigs, role in WORKFLOW_BUCKETS:
        card = {"key": key, "label": label, **tally[key], "people": [], "open_types": []}
        if role and people.get(key):
            card["people"] = sorted(
                ({"uid": uid, "name": names.get(uid, uid), **counts}
                 for uid, counts in people[key].items()),
                key=lambda p: (-p["open"], p["name"].lower()),
            )
        # Buckets without a people breakdown (Intake) list open types instead
        # so the card isn't empty and types can be multi-selected to filter.
        if not role:
            by_trig = open_types.get(key) or {}
            card["open_types"] = sorted(
                ({"key": tn,
                  "label": WORKFLOW_LABELS.get(tn, tn),
                  "open": by_trig.get(tn, {}).get("open", 0),
                  "escalated": by_trig.get(tn, {}).get("escalated", 0)}
                 for tn in trigs
                 if by_trig.get(tn, {}).get("open", 0)),
                key=lambda t: (-t["open"], t["label"].lower()),
            )
        out.append(card)
    return out

flask_app = Flask(__name__)


@flask_app.route("/favicon.ico")
def favicon():
    return send_from_directory(
        flask_app.static_folder, "favicon.svg", mimetype="image/svg+xml",
    )

SETTINGS = [
    {
        "key": "disbursement_authorized_user_ids",
        "label": "Disbursement — Auto-Trigger Users",
        "help": "Slack user IDs whose messages auto-start the 30-day "
                "disbursement workflow when they include the phrase "
                "\"start disbursement\". Comma-separated. Leave empty "
                "to disable the auto-trigger entirely (no manual fallback).",
    },
    {
        "key": "disbursement_ana_user_id",
        "label": "Disbursement — Ana's Slack ID",
        "help": "Single Slack user ID tagged as 'Ana' in the disbursement "
                "overview and on mediation invoice / payment follow-ups. "
                "If empty, mediation uses the legacy Zapier ID; disbursement "
                "falls back to the literal text '@ana'.",
    },
    {
        "key": "disbursement_jon_user_id",
        "label": "Disbursement — Jon's Slack ID",
        "help": "Single Slack user ID tagged as 'Jon' in the disbursement "
                "overview (Confirm check received and deposited, Verify "
                "RJL expenses). Falls back to the literal text '@jon' if empty.",
    },
    {
        "key": "disbursement_laura_user_id",
        "label": "Disbursement — Laura's Slack ID",
        "help": "Single Slack user ID tagged as 'Laura' on the 7-day and "
                "30-day disbursement deadline warnings. Falls back to the "
                "literal text '@laura' if empty.",
    },
    {
        "key": "attorney_intro_escalation_user_ids",
        "label": "Attorney Intro — Escalation Contacts",
        "help": "Tagged in the 48-hour reminder if no 'done' reply. Comma-separated.",
    },
    {
        "key": "case_setup_escalation_user_ids",
        "label": "Case Setup — Escalation Contacts",
        "help": "Tagged in the 24-hour reminder if no 'done' reply. Comma-separated.",
    },
    {
        "key": "doc_verification_escalation_user_ids",
        "label": "Document Verification — Escalation Contacts",
        "help": "Tagged in the 24-hour reminder if no 'verified' reply. Comma-separated.",
    },
    {
        "key": "calendar_sol_user_ids",
        "label": "Calendar SOL — Assigned User(s)",
        "help": "Tagged in the SOL announcement when the Calendar Statute "
                "of Limitations checklist auto-fires (48 hrs after channel "
                "creation) or is triggered manually. Comma-separated. "
                "Leave empty to omit the tag.",
    },
    {
        "key": "case_setup_participant_user_ids",
        "label": "Case Setup / Doc Verification — Fallback Assignees",
        "help": "Used only when the channel creator wasn't recorded. "
                "Normally Case Setup and Document Verification auto-tag "
                "whoever created the Slack channel. Comma-separated user IDs.",
    },
    {
        "key": "paralegal_intro_escalation_user_ids",
        "label": "Paralegal Intro — Escalation Contacts",
        "help": "Tagged in the 24-hour reminder if no 'done' reply. Comma-separated.",
    },
    {
        "key": "check_pickup_backup_user_ids",
        "label": "Check Pickup — Backup Contacts",
        "help": "Tagged in the 5-day reminder if no 'scheduled' reply. Comma-separated.",
    },
    {
        "key": "call_back_escalation_user_ids",
        "label": "Call Back — Escalation Contacts",
        "help": "Tagged in the 24-hour reminder if a requested call back hasn't "
                "been confirmed done. Comma-separated. The attorney + paralegal "
                "from the channel topic are always tagged on the initial request.",
    },
    {
        "key": "check_pickup_trigger_user_ids",
        "label": "Check Pickup — Auto-Trigger Users",
        "help": "Slack user IDs whose messages auto-trigger Check Pickup "
                "when they include the phrase \"law firm can be paid\". "
                "The user who posted the message gets tagged in the "
                "scheduling reminder. Comma-separated. Leave empty to "
                "disable the auto-trigger.",
    },
    {
        "key": "client_intake_assignee_user_ids",
        "label": "Client Intake — Fallback Collector(s)",
        "help": "Used only when the channel creator wasn't recorded. "
                "Normally Client Intake auto-tags whoever created the Slack "
                "channel. Comma-separated user IDs. If both creator and this "
                "list are empty, the auto-trigger stays pending.",
    },
    {
        "key": "client_intake_escalation_user_ids",
        "label": "Client Intake — Escalation Contacts",
        "help": "Tagged in the 24-hour reminder if no 'done' reply. Comma-separated.",
    },
    {
        "key": "review_request_trigger_user_ids",
        "label": "Review Request — Auto-Trigger Users",
        "help": "Slack user IDs whose messages auto-trigger the 5-star review "
                "prompt (3-minute delay) when they include \"RJL has been paid\". "
                "Comma-separated. Leave empty to disable the auto-trigger.",
    },
    {
        "key": "new_case_assignee_user_ids",
        "label": "New Case — Default Assignee(s)",
        "help": "Always tagged when @Jamie new case fires (e.g. Laura: UA63X86AJ). Comma-separated.",
    },
    {
        "key": "review_request_user_ids",
        "label": "Review Request — Additional Contacts",
        "help": "Extra people tagged in the 5-star review prompt. Comma-separated.",
    },
    {
        "key": "notify_group_id",
        "label": "@legalassistants — Group ID",
        "help": "Slack user group ID for checklist reminders (e.g. S12345678). "
                "Find it: right-click the group name in Slack → Copy link.",
    },
    {
        "key": "notify_group_name",
        "label": "@legalassistants — Group Name",
        "help": "Display name shown in the @-mention (default: legalassistants).",
    },
    {
        "key": "reminder_interval_hours",
        "label": "Checklist Reminder Interval (hours)",
        "help": "How often to nudge on open checklist items. Default: 24.",
    },
    {
        "key": "recent_contact_spreadsheet_id",
        "label": "Recent Contact — Google Sheet ID",
        "help": "Spreadsheet ID for logging client contacts (emails, calls, visits, etc). "
                "Found in the sheet URL between /d/ and /edit. Requires the "
                "GOOGLE_SERVICE_ACCOUNT_JSON env var and the sheet shared with "
                "the service account email.",
    },
    {
        "key": "recent_contact_sheet_name",
        "label": "Recent Contact — Tab Name",
        "help": "Worksheet tab name within the spreadsheet. Default: Recent Contact "
                "(auto-created with headers if it doesn't exist).",
    },
    {
        "key": "weekly_report_channel",
        "label": "Weekly Status Report — Channel",
        "help": "Where the weekly open-items digest is posted, e.g. "
                "daily-pulse (the # is optional; a channel ID also works). "
                "Leave empty to turn the weekly report off. The bot must be "
                "a member of the channel.",
    },
    {
        "key": "weekly_report_day",
        "label": "Weekly Status Report — Day",
        "help": "Day of week to post, e.g. friday / fri / 4 "
                "(Monday=0 … Sunday=6). Default: friday.",
    },
    {
        "key": "weekly_report_time",
        "label": "Weekly Status Report — Time (Central)",
        "help": "Local time to post, 24-hour or with AM/PM — e.g. 17:30 or "
                "5:30 PM. Central Time. Default: 17:30. Posts on the first "
                "check after this time (checks run every ~4 minutes).",
    },
    {
        "key": "weekly_report_lookback_days",
        "label": "Weekly Status Report — Lookback (days)",
        "help": "How far back to look for still-open items. Default: 7.",
    },
    {
        "key": "email_sender_address",
        "label": "Bucket Emails — Send As (Google Workspace user)",
        "help": "The Workspace email address the reports are sent FROM. Overridden "
                "by the GOOGLE_WORKSPACE_IMPERSONATED_USER env var if set. The email "
                "service account (GMAIL_SERVICE_ACCOUNT_JSON, or "
                "GOOGLE_SERVICE_ACCOUNT_PRIVATE_KEY + GOOGLE_SERVICE_ACCOUNT_EMAIL) "
                "must have domain-wide delegation for the gmail.send scope, and this "
                "must be a real user in your domain (e.g. alerts@ramosjames.com).",
    },
    {
        "key": "email_lookback_days",
        "label": "Bucket Emails — Lookback (days)",
        "help": "How far back the bucket status emails look for still-open items. "
                "Applies to all four emails. Default: 60.",
    },
    {
        "key": "unanswered_report_recipients",
        "label": "Unanswered Asks Email — Recipients",
        "placeholder": "jon@ramosjames.com, ana@ramosjames.com",
        "help": "Comma-separated addresses for the weekday case-channel report. "
                "The total is unique requests. A request tagged to two people "
                "is listed under each of them. Age marks a request overdue; "
                "it does not hide it. Leave empty to turn the email off. "
                "Send test email uses these addresses and does not replace "
                "the 4pm send.",
    },
    {
        "key": "unanswered_biz_start",
        "label": "Unresolved Requests — Business day starts",
        "placeholder": "08:00",
        "help": "Central Time. Age is counted only inside these hours, on weekdays. "
                "Default: 08:00.",
    },
    {
        "key": "unanswered_biz_end",
        "label": "Unresolved Requests — Business day ends",
        "placeholder": "18:00",
        "help": "Central Time. Default: 18:00.",
    },
    {
        "key": "unanswered_urgent_minutes",
        "label": "Unresolved Requests — Urgent wait (business minutes)",
        "placeholder": "30",
        "help": "How long before an asap or urgent request is marked overdue. "
                "It is still listed before then. Default: 30.",
    },
    {
        "key": "unanswered_callback_minutes",
        "label": "Unresolved Requests — Callback wait (business minutes)",
        "placeholder": "120",
        "help": "How long before a callback is marked overdue. Default: 120 (2 business hours).",
    },
    {
        "key": "unanswered_question_minutes",
        "label": "Unresolved Requests — Question or approval overdue (business minutes)",
        "placeholder": "120",
        "help": "How long before a question or approval is marked overdue. "
                "Default: 120 (2 business hours).",
    },
    {
        "key": "unanswered_action_minutes",
        "label": "Unresolved Requests — Standard task overdue (business minutes)",
        "placeholder": "240",
        "help": "How long before a standard task is marked overdue. "
                "Default: 240 (4 business hours).",
    },
    {
        "key": "unanswered_ack_business_days",
        "label": "Unresolved Requests — Acknowledged overdue (business days)",
        "placeholder": "1",
        "help": "An acknowledged task with no deadline is marked overdue after "
                "this many business days. It stays on the report before then. Default: 1.",
    },
    {
        "key": "unanswered_report_time",
        "label": "Unanswered Asks Email — Time (Central)",
        "help": "Weekday send time, 24-hour or AM/PM — e.g. 16:00 or 4:00 PM. "
                "Central Time. Default: 16:00. Covers everything since the "
                "previous working day at this same time (Monday includes the "
                "weekend). The scan starts at this time; the email arrives "
                "once case channels have been read.",
    },
]

# Three settings per reporting bucket: who receives the email, and when it
# goes out. Generated so the four buckets stay in lock-step.
for _bkey, _blabel, _btrigs, _brole in WORKFLOW_BUCKETS:
    SETTINGS.extend([
        {
            "key": f"email_{_bkey}_recipients",
            "label": f"{_blabel} Email — Recipients",
            "help": f"Comma-separated email addresses that receive the weekly "
                    f"{_blabel} status email ({', '.join(_btrigs)}). "
                    f"Leave empty to turn this email off.",
        },
        {
            "key": f"email_{_bkey}_day",
            "label": f"{_blabel} Email — Day",
            "help": "Day of week to send, e.g. monday / mon / 0 "
                    "(Monday=0 … Sunday=6). Default: monday.",
        },
        {
            "key": f"email_{_bkey}_time",
            "label": f"{_blabel} Email — Time (Central)",
            "help": "Local send time, 24-hour or AM/PM — e.g. 08:00 or 8:00 AM. "
                    "Central Time. Default: 08:00.",
        },
    ])


def _requires_auth(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        password = os.getenv("WEB_PASSWORD", "")
        if not password:
            return f(*args, **kwargs)
        auth = request.authorization
        if not auth or auth.password != password:
            return Response(
                "Authentication required", 401,
                {"WWW-Authenticate": 'Basic realm="Jamie Admin"'},
            )
        return f(*args, **kwargs)
    return decorated


@flask_app.route("/", methods=["GET"])
@_requires_auth
def index():
    cfg = storage.get_all_config()
    saved = request.args.get("saved") == "1"
    test_status = request.args.get("test") or ""
    _seed_hidden_scoreboard_people()
    return render_template(
        "index.html",
        settings=SETTINGS,
        cfg=cfg,
        saved=saved,
        test_status=test_status,
        test_message={
            "started": "Test email started. It arrives after the case channels "
                       "are scanned, about 20 minutes. The 4pm email still sends.",
            "off": "Add at least one address under Unanswered Asks Email — "
                   "Recipients, then send the test again.",
            "no-email": "Email sending is not configured, so the test was not sent.",
            "busy": "A scan is already running. Wait for that email, then send "
                    "the test again.",
        }.get(test_status, ""),
        scoreboard_people=_scoreboard_people_by_role(),
    )


def _slack_permalink(workspace_url: str, channel_id: str, parent_ts: str) -> str:
    """https://acme.slack.com/archives/C123/p1780000000000100 — Slack's
    permalink form is the ts with the dot removed, prefixed with 'p'."""
    if not (workspace_url and channel_id and parent_ts):
        return ""
    return f"{workspace_url}/archives/{channel_id}/p{parent_ts.replace('.', '')}"


def _parse_date(raw: str):
    from datetime import datetime
    try:
        return datetime.strptime((raw or "").strip(), "%Y-%m-%d").date()
    except (ValueError, TypeError):
        return None


@flask_app.route("/open-items", methods=["GET"])
@_requires_auth
def open_items():
    from datetime import date, datetime, time as dtime, timedelta

    today = date.today()
    d_from = _parse_date(request.args.get("from", "")) or (today - timedelta(days=30))
    d_to = _parse_date(request.args.get("to", "")) or today
    if d_from > d_to:
        d_from, d_to = d_to, d_from

    status = request.args.get("status", "open")
    if status not in ("open", "escalated", "completed", "dismissed", "all"):
        status = "open"
    f_attorney = (request.args.get("attorney", "") or "").strip()
    f_paralegal = (request.args.get("paralegal", "") or "").strip()
    f_la = (request.args.get("la", "") or "").strip()
    f_intake = (request.args.get("intake", "") or "").strip()
    # Multi-select: ?type=a&type=b (Intake card toggles). Drop blanks.
    wtypes = [t.strip() for t in request.args.getlist("type") if (t or "").strip()]
    # De-dupe while preserving order
    seen = set()
    wtypes = [t for t in wtypes if not (t in seen or seen.add(t))]
    wtype = wtypes[0] if len(wtypes) == 1 else ""
    bucket = (request.args.get("bucket", "") or "").strip()
    sort = request.args.get("sort", "type")

    start_ts = datetime.combine(d_from, dtime.min).timestamp()
    # exclusive upper bound at midnight after d_to, so d_to is inclusive
    end_ts = datetime.combine(d_to + timedelta(days=1), dtime.min).timestamp()

    scoreboard = build_scoreboard(start_ts, end_ts)
    # Attach multi-select toggle state for type rows on cards (Intake).
    for b in scoreboard:
        for t in b.get("open_types") or []:
            selected = t["key"] in wtypes
            t["selected"] = selected
            if selected:
                t["next_types"] = [x for x in wtypes if x != t["key"]]
            else:
                t["next_types"] = list(wtypes) + [t["key"]]
    rows = storage.workflows_in_window(start_ts, end_ts, status=status)
    names = storage.get_user_names()
    roles = storage.get_channel_roles()
    workspace = storage.get_config("slack_workspace_url", default="").rstrip("/")

    def _role_of(channel_id: str, key: str):
        return (roles.get(channel_id) or {}).get(key)

    # Facet values from the unfiltered window so a filter can always be widened.
    # One person list per role, so each dropdown offers only people who
    # actually hold that role in the window.
    def _people_by(key: str) -> list:
        ids = {_role_of(r["channel_id"], key) for r in rows}
        ids.discard(None)
        return sorted(ids, key=lambda u: names.get(u, u).lower())

    def _pids(row) -> list[str]:
        return [u.strip() for u in (row.get("participants") or "").split(",") if u.strip()]

    all_types = sorted({r["trigger_name"] for r in rows})
    attorneys = _people_by("attorney_id")
    paralegals = _people_by("paralegal_id")
    las = _people_by("la_id")
    intake_ids: set[str] = set()
    for r in rows:
        if r["trigger_name"] in _INTAKE_TRIGGERS:
            intake_ids.update(_pids(r))
    if f_intake:
        intake_ids.add(f_intake)
    intake_people = sorted(intake_ids, key=lambda u: names.get(u, u).lower())

    # Scoreboard cards link here with ?bucket=<key> to show just that bucket's
    # workflow types.
    bucket_trigs = {t for k, _l, trigs, _r in WORKFLOW_BUCKETS if k == bucket for t in trigs}
    if bucket_trigs:
        rows = [r for r in rows if r["trigger_name"] in bucket_trigs]
    bucket_label = next((l for k, l, _t, _r in WORKFLOW_BUCKETS if k == bucket), "")
    if wtypes:
        wanted = set(wtypes)
        rows = [r for r in rows if r["trigger_name"] in wanted]
    if f_attorney:
        rows = [r for r in rows if _role_of(r["channel_id"], "attorney_id") == f_attorney]
    if f_paralegal:
        rows = [r for r in rows if _role_of(r["channel_id"], "paralegal_id") == f_paralegal]
    if f_la:
        rows = [r for r in rows if _role_of(r["channel_id"], "la_id") == f_la]
    if f_intake:
        rows = [
            r for r in rows
            if r["trigger_name"] in _INTAKE_TRIGGERS and f_intake in _pids(r)
        ]

    def _named(uid):
        return {"id": uid, "name": names.get(uid, uid)} if uid else None

    now = __import__("time").time()
    view = []
    for r in rows:
        cr = roles.get(r["channel_id"]) or {}
        pids = [u for u in (r.get("participants") or "").split(",") if u]
        # Best channel name: the one saved on the workflow, else the roles
        # table (backfilled from topics), else the raw ID.
        cname = r.get("channel_name") or cr.get("channel_name") or r["channel_id"]
        opened_dt = datetime.fromtimestamp(r["created_at"])
        view.append({
            "channel_name": cname,
            "channel_id": r["channel_id"],
            "type": r["trigger_name"],
            "type_label": WORKFLOW_LABELS.get(r["trigger_name"], r["trigger_name"]),
            "opened_ts": r["created_at"],
            "opened": f"{opened_dt.strftime('%b')} {opened_dt.day}, {opened_dt.year}",
            "age_days": max(0, int((now - r["created_at"]) // 86400)),
            "escalated": bool(r.get("escalations_sent")),
            "completed": bool(r.get("completed_at")),
            "dismissed": bool(r.get("dismissed_at")),
            "dismissed_reason": r.get("dismissed_reason") or "no longer needed",
            "open_items": r.get("open_items") or 0,
            "done_word": WORKFLOW_DONE_WORD.get(r["trigger_name"], "done"),
            "people": [{"id": u, "name": names.get(u, u)} for u in pids],
            "attorney": _named(cr.get("attorney_id")),
            "paralegal": _named(cr.get("paralegal_id")),
            "la": _named(cr.get("la_id")),
            "link": _slack_permalink(workspace, r["channel_id"], r["parent_ts"]),
        })

    def _rolename(v, key):
        return (v[key]["name"].lower() if v.get(key) else "~")  # "~" sorts blanks last

    sorters = {
        "type":      lambda v: (v["type_label"].lower(), -v["opened_ts"]),
        "channel":   lambda v: (v["channel_name"].lower(), -v["opened_ts"]),
        "oldest":    lambda v: v["opened_ts"],
        "newest":    lambda v: -v["opened_ts"],
        "status":    lambda v: (not v["escalated"], -v["opened_ts"]),
        "attorney":  lambda v: (_rolename(v, "attorney"), -v["opened_ts"]),
        "paralegal": lambda v: (_rolename(v, "paralegal"), -v["opened_ts"]),
        "la":        lambda v: (_rolename(v, "la"), -v["opened_ts"]),
        "tagged":    lambda v: (
            (v["people"][0]["name"].lower() if v.get("people") else "~"),
            -v["opened_ts"],
        ),
    }
    view.sort(key=sorters.get(sort, sorters["type"]))

    return render_template(
        "open_items.html",
        rows=view,
        total=len(view),
        scoreboard=scoreboard,
        escalated_count=sum(1 for v in view if v["escalated"]),
        d_from=d_from.isoformat(), d_to=d_to.isoformat(),
        status=status, wtype=wtype, wtypes=wtypes, sort=sort,
        bucket=bucket, bucket_label=bucket_label,
        wtype_labels=[WORKFLOW_LABELS.get(t, t) for t in wtypes],
        f_attorney=f_attorney, f_paralegal=f_paralegal, f_la=f_la,
        f_intake=f_intake,
        f_intake_name=names.get(f_intake, f_intake) if f_intake else "",
        intake_people=[(u, names.get(u, u)) for u in intake_people],
        all_types=[(t, WORKFLOW_LABELS.get(t, t)) for t in all_types],
        attorneys=[(u, names.get(u, u)) for u in attorneys],
        paralegals=[(u, names.get(u, u)) for u in paralegals],
        las=[(u, names.get(u, u)) for u in las],
        has_workspace=bool(workspace),
    )


@flask_app.route("/settings", methods=["POST"])
@_requires_auth
def save_settings():
    for s in SETTINGS:
        value = request.form.get(s["key"], "").strip()
        storage.set_config(s["key"], value)
    listed = request.form.getlist("scoreboard_person")
    if listed:
        shown = set(request.form.getlist("scoreboard_show"))
        hidden = [uid for uid in listed if uid and uid not in shown]
        storage.set_config("scoreboard_hidden_user_ids", ",".join(hidden))
        storage.set_config("scoreboard_hidden_seeded", "1")
    test_status = ""
    if request.form.get("send_unanswered_test") == "1":
        test_status = _queue_unanswered_test()
    return redirect(url_for("index", saved=1, test=test_status or None))


def _queue_unanswered_test() -> str:
    """Start a test send from the running bot. The web page shares the process."""
    try:
        import app as botapp
        client = botapp.app.client
    except Exception:
        return "no-email"
    return unanswered.queue_test_report(client)


def start():
    port = int(os.getenv("PORT", "8080"))
    flask_app.run(host="0.0.0.0", port=port, use_reloader=False)
