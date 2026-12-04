"""
menu_workflow.py — SMS-triggered weekly menu workflow, agent-driven.

Local sub-state lives in /Users/Shared/cooking-state/menu_session.json.
Bridge workflow state is owned by MenuBuilder (menu_activity.json) and is
read only via call_menubuilder_tool("get_workflow_state") — no state value
is ever written in two places.
"start menu" from admin triggers handle_start(). Subsequent messages
from admin route to menu_agent_reply(), which uses Claude Sonnet with
tool use to drive the conversation naturally.
"""

import json
import logging
import os
import re
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Optional


log = logging.getLogger(__name__)

DRY_RUN = False

MENU_SESSION_FILE = Path("/Users/Shared/cooking-state/menu_session.json")
MENU_PENDING_FILE = Path("/Users/Shared/sms-assistant/menu_feedback_pending.json")

# State ownership — local sub-states are stored in session["state"]
# (menu_session.json); bridge states are owned by MenuBuilder and are only
# ever read via get_workflow_state. While the workflow is in a bridge phase,
# menu_session.json has no "state" key at all.
LOCAL_STATES = (
    "awaiting_week_confirmation",
    "awaiting_recipe_confirmation",
    "awaiting_idea_content",
    "awaiting_idea_url",
    "awaiting_first_cook_feedback",
    "awaiting_meal_logging",
    "awaiting_schedule",
    "awaiting_cancel_confirmation",
)
SIGNOFF_STATES = ("awaiting_partner_signoff",)
ACTIVE_BRIDGE_STATES = (
    "awaiting_meal_approval",
    *SIGNOFF_STATES,
    "awaiting_idea_activation",
    "awaiting_finalization",
)

DAYS_ORDER = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"]

DAY_NAME_MAP = {
    "monday": "Mon", "tuesday": "Tue", "wednesday": "Wed", "thursday": "Thu",
    "friday": "Fri", "saturday": "Sat", "sunday": "Sun",
    "mon": "Mon", "tue": "Tue", "wed": "Wed", "thu": "Thu",
    "fri": "Fri", "sat": "Sat", "sun": "Sun",
}

from agents.menu_agent import load_system_prompt, recipe_name_for_site_url  # noqa: E402
_MENU_SYSTEM = load_system_prompt()

MONTH_MAP = {
    "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3,
    "apr": 4, "april": 4, "may": 5, "jun": 6, "june": 6,
    "jul": 7, "july": 7, "aug": 8, "august": 8, "sep": 9, "september": 9,
    "oct": 10, "october": 10, "nov": 11, "november": 11, "dec": 12, "december": 12,
}


def _parse_week_start(for_week_str: str) -> str:
    """Convert a human week string ('next week', 'July 6', etc.) to a Monday ISO date."""
    if not for_week_str:
        return ""
    lower = for_week_str.lower().strip()
    lower = re.sub(r'^(for|the week of)\s+', '', lower).strip()
    if "next week" in lower:
        return _get_week_start().isoformat()
    m = re.search(r'\b([a-z]+)\s+(\d+)\b', lower)
    if m:
        month = MONTH_MAP.get(m.group(1))
        if month:
            try:
                d = date(date.today().year, month, int(m.group(2)))
                monday = d - timedelta(days=d.weekday())
                return monday.isoformat()
            except ValueError:
                pass
    return ""


def _format_week_label(week_start_str: str) -> str:
    """Return 'Jul 7–13' from a Monday ISO date string."""
    try:
        ws = date.fromisoformat(week_start_str)
        end = ws + timedelta(days=6)
        if ws.month == end.month:
            return f"{ws.strftime('%b')} {ws.day}–{end.day}"
        return f"{ws.strftime('%b %-d')}–{end.strftime('%b %-d')}"
    except Exception:
        return week_start_str


# ── Session I/O ───────────────────────────────────────────────────────────────

def _load_session() -> dict:
    if MENU_SESSION_FILE.exists():
        try:
            return json.loads(MENU_SESSION_FILE.read_text())
        except Exception:
            pass
    return {}


def _save_session(session: dict):
    if DRY_RUN:
        log.info(f"[DRY_RUN] Would write session state={session.get('state')}")
        return
    MENU_SESSION_FILE.write_text(json.dumps(session, indent=2))


# ── MenuBuilder MCP bridge ────────────────────────────────────────────────────

from menubuilder_bridge import call_menubuilder_tool  # noqa: E402
from tools import queue_outbox, _tool_get_schedule, _partner_name  # noqa: E402


def _send_outbox(handle: str, text: str):
    if DRY_RUN:
        log.info(f"[DRY_RUN] Would send to {handle}: {text[:80]}")
        return
    queue_outbox({"handle": handle, "text": text})


def _recreate_pending_file(handle: str):
    """Recreate PENDING_FILE so the partner's next reply is routed back to signoff capture."""
    if DRY_RUN or not handle:
        return
    MENU_PENDING_FILE.write_text(json.dumps({
        "sent_at": datetime.now().isoformat(),
        "partner_handle": handle,
    }))


def _send_to_partner(text: str, handle: str):
    """Send a message to the menu partner via outbox and recreate PENDING_FILE so her reply is routed back."""
    if not handle:
        log.error("No partner_handle in settings — cannot send to partner.")
        return
    _send_outbox(handle, text)
    _recreate_pending_file(handle)


def _format_meal_list(meals: list) -> str:
    lines = []
    for m in meals:
        fb = f" — {m['sms_feedback']}" if m.get("sms_feedback") else ""
        lines.append(f"{m['day']}: {m['name']}{fb}")
    return "\n".join(lines)





def _day_label(val) -> str:
    """Normalize a selected_meals value (str or list) to a display string."""
    if isinstance(val, list):
        return " + ".join(str(v) for v in val if v)
    return str(val)


def _format_numbered_list(selected: dict, week_start: date, quick_days: Optional[list] = None) -> str:
    """Format selected meals as compact Sun-Sat list for SMS approval."""
    ordered = [(day, selected[day]) for day in DAYS_ORDER if day in selected]
    lines = [f"{day}: {_day_label(name)}" for day, name in ordered]
    return "\n".join(lines)


# ── handle_finalize ───────────────────────────────────────────────────────────

def handle_finalize(session: dict, config: dict):
    """Delegates fully to MenuBuilder's finalize_plan MCP tool."""
    result = call_menubuilder_tool("finalize_plan")
    admin_handle = config["security"].get("menu_admin")
    if result.get("state") == "complete":
        # MenuBuilder's finalize_plan already sent the "Plan ready!" + review-UI link
        # text to admin_handle and partner_handle — don't send a second text here.
        session.pop("state", None)  # "complete" is bridge-owned — MenuBuilder holds it
        _save_session(session)
        log.info("Menu workflow complete.")
    else:
        log.error(f"finalize_plan returned unexpected result: {result}")
        if admin_handle:
            _send_outbox(admin_handle, f"Finalization failed: {result.get('error', 'unknown')}")


# ── Week helpers ──────────────────────────────────────────────────────────────

def _get_week_start() -> date:
    """Return next Monday (or this Monday if today is Monday)."""
    today = date.today()
    days_ahead = (0 - today.weekday()) % 7
    if days_ahead == 0:
        days_ahead = 7
    return today + timedelta(days=days_ahead)


# ── handle_start ──────────────────────────────────────────────────────────────

ALREADY_PLANNED_REPLY = "This week's already planned. Say 'replan' if you want to rebuild it."


def handle_start(config: dict, for_week_str: str = "", replan: bool = False) -> str:
    """idle → awaiting_week_confirmation. Calls MB bridge, shows which week is being planned.
    MenuBuilder refuses a week that already has a plan file unless replan=True,
    which only an explicit "replan" from the admin passes."""
    week_start_iso = _parse_week_start(for_week_str)
    kwargs = {"week_start": week_start_iso} if week_start_iso else {}
    if replan:
        kwargs["replan"] = True
    result = call_menubuilder_tool("start_menu_workflow", **kwargs)
    if result.get("already_planned"):
        log.info(f"Menu start refused: week {result.get('week_start')} already planned")
        return ALREADY_PLANNED_REPLY
    if "error" in result:
        return "Sorry, couldn't start the menu workflow. Check the logs."

    meals = result.get("last_week_meals", [])

    # Normalize week_start to Monday — MCP may return today (Sunday) on trigger day
    raw_week_start = result.get("week_start", "")
    try:
        ws = date.fromisoformat(raw_week_start)
        if ws.weekday() != 0:  # 0 = Monday
            ws = ws + timedelta(days=(7 - ws.weekday()) % 7)
        week_start_str = ws.isoformat()
    except (ValueError, TypeError):
        week_start_str = week_start_iso or _get_week_start().isoformat()

    week_label = result.get("week_label") or _format_week_label(week_start_str)

    # Partition meals missing feedback into first-cooks (prompt) vs known (skip silently)
    first_cook_missing = [
        m for m in meals
        if not m.get("sms_feedback") and m.get("times_cooked", 0) == 0
    ]

    session = _load_session()
    session["last_week_meals"] = meals
    session["week_start"] = week_start_str
    session["schedule_notes"] = []
    session["quick_days"] = []
    session["selected_meals"] = {}
    session["state"] = "awaiting_week_confirmation"
    session["feedback_queue"] = [m["name"] for m in first_cook_missing]

    reply = f"Let's plan the week of {week_label}.\n\nDoes that sound right? (Or say a different week to switch.)"

    session["conversation"] = [
        {"role": "user", "content": "[Menu build started]"},
        {"role": "assistant", "content": reply},
    ]

    _save_session(session)
    return reply


# ── _handle_week_confirmation ─────────────────────────────────────────────────

_CHANGE_WEEK_KEYWORDS = ("next week", "different", "change", "actually", "instead", "no,", "nope", "wrong")

def _handle_week_confirmation(text: str, session: dict, config: dict) -> str:
    """
    awaiting_week_confirmation state handler.
    Re-confirms if user specifies a different week; otherwise advances to first prompt.
    Always re-calls handle_start on any week-change intent (per 'always confirm the dates').
    """
    lower = text.lower()
    has_month = bool(re.search(r'\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)\w*\s+\d+', lower))

    if has_month or any(k in lower for k in _CHANGE_WEEK_KEYWORDS):
        return handle_start(config, for_week_str=text)

    # Confirmed — advance to first real prompt
    queue = session.get("feedback_queue", [])
    if queue:
        session["state"] = "awaiting_meal_logging"
        reply = f"How did {queue[0]} go?"
    else:
        session["state"] = "awaiting_schedule"
        reply = "Any schedule changes this week?"

    now_str = datetime.now().strftime("%A, %B %-d at %-I:%M %p")
    conversation = session.get("conversation", [])
    conversation.append({"role": "user", "content": f"[{now_str}] {text}"})
    conversation.append({"role": "assistant", "content": reply})
    session["conversation"] = conversation
    _save_session(session)
    return reply


# ── _handle_needs_confirmation ────────────────────────────────────────────────

def _handle_needs_confirmation(
    result: dict,
    tool_name: str,
    args: dict,
    session: dict,
) -> Optional[str]:
    """
    Check a MenuBuilder MCP result for needs_confirmation.
    If present: saves pending operation to session and returns the message to send.
    Returns None if no confirmation is needed (caller continues normally).
    """
    if result.get("status") != "needs_confirmation":
        return None
    session["pending_confirmation"] = {
        "tool": tool_name,
        "args": args,
        "options": [o.get("recipe", "") for o in result.get("options", []) if o.get("recipe")],
    }
    session["pending_suggested"] = result["suggested"]
    session["pre_confirmation_state"] = session.get("state")
    session["state"] = "awaiting_recipe_confirmation"
    _save_session(session)
    return result.get("message", f"Did you mean '{result['suggested']}'?")


# ── _handle_recipe_confirmation ───────────────────────────────────────────────

_CONFIRM_WORDS = ("yes", "yeah", "yep", "yup", "that's it", "correct", "ok", "okay")
# Whole words only: "looks good" and "book" contain "ok"
_CONFIRM_RE = re.compile(r"\b(" + "|".join(re.escape(w) for w in _CONFIRM_WORDS) + r")\b")


def _pick_confirmation_option(lower: str, options: list) -> Optional[str]:
    """Match a reply like '2', '2)' or an option's recipe name to one of the
    needs_confirmation options. None when the reply names no option."""
    m = re.match(r"^#?([1-9])\)?\.?$", lower)
    if m:
        i = int(m.group(1)) - 1
        return options[i] if i < len(options) else None
    for name in options:
        if name.lower() in lower:
            return name
    return None

def _handle_recipe_confirmation(text: str, session: dict, config: dict) -> Optional[str]:
    """
    awaiting_recipe_confirmation state handler.
    '1'/'2'/'3' or an option's name → re-calls original tool with that recipe.
    'yes' → re-calls original tool with suggested name.
    Anything else → restores previous state and returns None so the agent
    answers it. A canned "What's the recipe name?" here swallowed "Friday is
    not right, should be a red curry pasta" and lost the thread (Nov 22).
    MenuBuilder only applies a typed-name change on a confirmed=True re-call.
    """
    lower = text.lower().strip()
    pending = session.get("pending_confirmation", {})
    options = pending.get("options", [])
    chosen = _pick_confirmation_option(lower, options)
    if chosen is None and _CONFIRM_RE.search(lower):
        chosen = session.get("pending_suggested", "")
    # prev_state is None when confirmation began during a bridge phase
    prev_state = session.get("pre_confirmation_state")

    def _clear_pending():
        session.pop("pending_confirmation", None)
        session.pop("pending_suggested", None)
        session.pop("pre_confirmation_state", None)

    if chosen:
        tool_name = pending.get("tool", "swap_meal")
        args = dict(pending.get("args", {}))
        args["replacement"] = chosen
        args["confirmed"] = True
        dup = None
        if tool_name == "swap_meal":
            dup = _other_day_with(session.get("selected_meals", {}), chosen, args.get("day", ""))
        result = {} if dup else call_menubuilder_tool(tool_name, **args)
        _clear_pending()

        if prev_state:
            session["state"] = prev_state
        else:
            session.pop("state", None)
        if dup:
            _save_session(session)
            return f"{dup[1]} is already on {dup[0]}. Move it, or pick something else for {args.get('day', '')}?"
        if result.get("error"):
            _save_session(session)
            return f"Couldn't make that swap: {result['error']}"
        updated = result.get("selected_meals")
        if updated:
            session["selected_meals"] = updated
        _save_session(session)

        week_start = date.fromisoformat(session.get("week_start", date.today().isoformat()))
        plan = _format_numbered_list(
            session.get("selected_meals", {}), week_start, session.get("quick_days", [])
        )
        note = result.get("note", "")
        return f"{note}\n\n{plan}".strip() if note else plan
    else:
        if prev_state:
            session["state"] = prev_state
        else:
            session.pop("state", None)
        _clear_pending()
        _save_session(session)
        return None


# ── cancel confirmation ───────────────────────────────────────────────────────

_CANCEL_PHRASES = (
    "cancel", "stop", "abort", "don't build", "dont build",
    "never mind", "nevermind", "we already planned", "already planned",
    "already did this", "skip this week", "forget it", "not needed",
)


def _maybe_start_cancel_confirmation(text: str, session: dict, bridge_state: str) -> Optional[str]:
    """
    Detect cancel intent (any state, local or bridge). Doesn't cancel immediately —
    asks for confirmation first so an offhand "stop" doesn't nuke real progress.
    Remembers the state to resume to if the answer is no.
    """
    if not any(p in text.lower() for p in _CANCEL_PHRASES):
        return None
    session["_pre_cancel_state"] = session.get("state", "")
    session["_pre_cancel_bridge_state"] = bridge_state
    session["state"] = "awaiting_cancel_confirmation"
    _save_session(session)
    return "Just to confirm — want me to cancel this week's menu planning? (yes/no)"


def _handle_cancel_confirmation(text: str, session: dict, config: dict) -> str:
    """
    awaiting_cancel_confirmation state handler.
    'yes' -> clears local session; also cancels the MenuBuilder-side workflow via
    the bridge if the interrupted phase was bridge-owned.
    Anything else -> restores the state that was active before the cancel prompt.
    """
    lower = text.lower().strip()
    prev_state = session.get("_pre_cancel_state", "")
    prev_bridge_state = session.get("_pre_cancel_bridge_state", "")

    if any(w in lower for w in _CONFIRM_WORDS) or any(p in lower for p in _CANCEL_PHRASES):
        note = ""
        if prev_bridge_state in ACTIVE_BRIDGE_STATES:
            try:
                result = call_menubuilder_tool("cancel_workflow")
                if not isinstance(result, dict) or result.get("error"):
                    note = (" (Heads up — MenuBuilder's own state may still show "
                            "this in progress; the cancel_workflow bridge call failed.)")
            except Exception as e:
                log.error(f"cancel_workflow bridge call failed: {e}")
                note = (" (Heads up — MenuBuilder's own state may still show "
                        "this in progress; couldn't reach the bridge to cancel it.)")
        _save_session({})
        return f"Menu planning cancelled — text 'start menu' whenever you want to build it.{note}"

    session["state"] = prev_state
    session.pop("_pre_cancel_state", None)
    session.pop("_pre_cancel_bridge_state", None)
    _save_session(session)
    return "No worries — picking back up where we left off."


# ── handle_partner_reply ───────────────────────────────────────────────────────

def handle_partner_reply(text: str, session: dict, config: dict):
    """
    Called from server.py after the partner replies while awaiting partner signoff.
    Delegates to MenuBuilder via bridge.

    Returns True when she has already been sent the outcome (the re-sent menu,
    "Plan ready!", or a URL result), so the caller skips its generic
    "Passed it on to David" — which was wrong when Keanu made the change itself.
    """
    admin_handle = config["security"].get("menu_admin")
    partner_handle = config["security"].get("partner_handle", "")

    # If we're mid URL-swap resolution, handle that first
    if session.get("pending_url_swap"):
        _handle_pending_url_swap(text, session, config)
        return True

    result = call_menubuilder_tool("handle_partner_reply", reply=text)

    # MenuBuilder detected a URL in the partner's message — resolve it
    if result.get("has_url"):
        url = result["url"]
        day = result.get("extracted_day", "")
        url_result = call_menubuilder_tool("process_recipe_url", url=url, day=day)
        status = url_result.get("status")

        if status == "similar_exists":
            existing = url_result["recipe"]
            score = url_result.get("match_score", 0)
            session = _load_session()
            session["pending_url_swap"] = {"url": url, "day": day, "existing_recipe": existing}
            _save_session(session)
            _send_to_partner(
                f"I already have something similar: \"{existing}\" ({score:.0%} match). "
                f"Use that one, or add this new recipe?",
                partner_handle,
            )
            if admin_handle:
                _send_outbox(admin_handle, f"{_partner_name(config)} sent a URL for {day} — similar recipe exists. Waiting on her choice.")
        elif status in ("added", "exists"):
            # "exists": her link exactly matches a recipe already in the collection
            new_recipe = url_result["recipe"]
            how = "added as" if status == "added" else "matches existing recipe"
            if day and url_result.get("swapped_day"):
                _send_to_partner(f"Got it — swapped {day} to {new_recipe}.", partner_handle)
            elif day:
                # Name comes from MenuBuilder's processing of her exact link, not typed — trusted
                swap_result = call_menubuilder_tool("swap_meal", day=day, reason="partner request",
                                                    replacement=new_recipe, confirmed=True)
                if swap_result.get("error"):
                    _send_to_partner(f"Added {new_recipe}, but couldn't swap it onto {day} — David will sort it.", partner_handle)
                    if admin_handle:
                        _send_outbox(admin_handle, f"{_partner_name(config)}'s URL {how} '{new_recipe}' but swap onto {day} failed: {swap_result['error']}")
                    return True
                _send_to_partner(f"Got it — swapped {day} to {new_recipe}.", partner_handle)
            if admin_handle:
                _send_outbox(admin_handle, f"{_partner_name(config)}'s URL {how} '{new_recipe}' and scheduled for {day}.")
            # No day in her message: nothing was sent to her
            return bool(day)
        else:
            _send_to_partner("Couldn't fetch that recipe. Can you paste the name?", partner_handle)
            if admin_handle:
                _send_outbox(admin_handle, f"{_partner_name(config)} sent an unfetchable URL: {url}")
        return True

    new_state = result.get("state", "")

    if new_state == "complete":
        # MenuBuilder's finalize texts both of them "Plan ready!" with the site link
        if admin_handle:
            _send_outbox(admin_handle, f"{_partner_name(config)} approved the menu: '{text}'")
        return True
    elif new_state == "awaiting_idea_activation":
        pending_ideas = result.get("pending_ideas", [])  # list of {"name": str, "source_url": str}
        if admin_handle and pending_ideas:
            first = pending_ideas[0]
            name = first["name"]
            has_url = bool(first.get("source_url", ""))

            session = _load_session()
            session["pending_idea"] = name
            session["remaining_ideas"] = [p["name"] for p in pending_ideas[1:]]

            if has_url:
                session["state"] = "awaiting_idea_content"
                _save_session(session)
                _send_outbox(admin_handle, f"Couldn't fetch '{name}' — paste the recipe content and I'll activate it.")
            else:
                session["state"] = "awaiting_idea_url"
                _save_session(session)
                _send_outbox(admin_handle, f"I don't have a source URL for '{name}'. What's the URL?")
        return False
    elif new_state in SIGNOFF_STATES:
        if result.get("parsed") is False:
            # Unparseable reply — nothing was changed or re-sent
            _recreate_pending_file(partner_handle)
            if admin_handle:
                _send_outbox(admin_handle, f"Couldn't parse {_partner_name(config)}'s reply: '{text}'. Handle manually.")
            return False
        else:
            # Partner requested a change — MenuBuilder re-sent the updated menu.
            # Re-arm capture so her reply to the re-sent menu isn't missed.
            _recreate_pending_file(partner_handle)
            if admin_handle:
                _send_outbox(admin_handle, f"{_partner_name(config)} asked for a change: '{text}'. Updated and re-sent to her.")
            return True
    if admin_handle:
        _send_outbox(admin_handle, f"{_partner_name(config)} replied but something went wrong. Handle manually: '{text}'")
    return False


# ── _handle_pending_url_swap ──────────────────────────────────────────────────

def _handle_pending_url_swap(text: str, session: dict, config: dict):
    """
    The partner replied to the 'similar recipe exists' question.
    Pending context is in session["pending_url_swap"].
    """
    admin_handle = config["security"].get("menu_admin")
    partner_handle = config["security"].get("partner_handle", "")
    pending = session.get("pending_url_swap", {})
    url = pending.get("url", "")
    day = pending.get("day", "")
    existing = pending.get("existing_recipe", "")

    lower = text.lower()
    if any(w in lower for w in ("new", "add", "different", "that one", "yes", "yeah", "yep")):
        result = call_menubuilder_tool("process_recipe_url", url=url, day=day, force_add=True)
        new_recipe = result.get("recipe", url)
        _send_to_partner(f"Added and swapped {day} to {new_recipe}.", partner_handle)
        if admin_handle:
            _send_outbox(admin_handle, f"{_partner_name(config)} chose to add new recipe '{new_recipe}' for {day}.")
    else:
        # existing_recipe came from process_recipe_url's match on her link, not typed — trusted
        swap_result = call_menubuilder_tool("swap_meal", day=day, reason="partner request",
                                            replacement=existing, confirmed=True)
        if swap_result.get("error"):
            _send_to_partner(f"Couldn't swap {day} to {existing} — David will sort it.", partner_handle)
            if admin_handle:
                _send_outbox(admin_handle, f"{_partner_name(config)} chose existing recipe '{existing}' for {day}, but the swap failed: {swap_result['error']}")
        else:
            _send_to_partner(f"Got it — using {existing} for {day}.", partner_handle)
            if admin_handle:
                _send_outbox(admin_handle, f"{_partner_name(config)} chose existing recipe '{existing}' for {day}.")

    session.pop("pending_url_swap", None)

    # process_recipe_url doesn't return the full selected_meals dict (only
    # swapped_day/outgoing_recipe) — refresh from the bridge instead of
    # trusting a partial/stale local mirror.
    wf = call_menubuilder_tool("get_workflow_state")
    if isinstance(wf, dict) and wf.get("selected_meals"):
        session["selected_meals"] = wf["selected_meals"]
    _save_session(session)

    call_menubuilder_tool(
        "approve_menu",
        expected_selected_meals=session.get("selected_meals", {}),
    )


# ── _handle_idea_content ──────────────────────────────────────────────────────

def _handle_idea_content(text: str, session: dict, config: dict) -> str:
    """awaiting_idea_content — admin pasted recipe text for an idea that couldn't be fetched."""
    pending = session.get("pending_idea", "")
    if pending:
        call_menubuilder_tool("activate_idea_recipe", name=pending, content=text)
        log.info(f"Activated idea '{pending}' via MenuBuilder.")

    remaining = session.get("remaining_ideas", [])
    if remaining:
        session["pending_idea"] = remaining[0]
        session["remaining_ideas"] = remaining[1:]
        _save_session(session)
        return f"Got it! Now paste the content for '{remaining[0]}'."

    session.pop("pending_idea", None)
    session.pop("remaining_ideas", None)
    _save_session(session)
    handle_finalize(session, config)
    return "Thanks! Finishing up the plan..."


# ── _handle_idea_url ─────────────────────────────────────────────────────────

def _handle_idea_url(text: str, session: dict, config: dict) -> str:
    """awaiting_idea_url — admin provided a URL for an idea that had none."""
    pending = session.get("pending_idea", "")

    result = call_menubuilder_tool("activate_idea_recipe", name=pending, source_url=text.strip())

    if result.get("auto_activated"):
        remaining = session.get("remaining_ideas", [])
        if remaining:
            session["pending_idea"] = remaining[0]
            session["remaining_ideas"] = remaining[1:]
            session["state"] = "awaiting_idea_content"
            _save_session(session)
            return f"Got it! Now paste the content for '{remaining[0]}'."
        session.pop("pending_idea", None)
        session.pop("remaining_ideas", None)
        _save_session(session)
        handle_finalize(session, config)
        return "Thanks! Finishing up the plan..."
    else:
        # Fetch failed — fall back to paste
        session["state"] = "awaiting_idea_content"
        _save_session(session)
        return f"Couldn't fetch that URL. Paste the recipe content for '{pending}'."


# ── Agent tool definitions ────────────────────────────────────────────────────

def _build_menu_tools() -> list:
    return [
        {
            "name": "log_meal_feedback",
            "description": (
                "Record David's feedback for a single meal from last week. "
                "Call once per meal after he responds about how it went."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "meal_name": {
                        "type": "string",
                        "description": "Name of the meal from last week's plan",
                    },
                    "feedback": {
                        "type": "string",
                        "description": (
                            "David's feedback, e.g. 'loved it', 'kids weren't into it', 'make again soon'. "
                            "If the meal wasn't cooked at all, send exactly \"didn't make it\" "
                            "(plus any detail after it) — other wording logs it as cooked."
                        ),
                    },
                },
                "required": ["meal_name", "feedback"],
            },
        },
        {
            "name": "record_schedule_note",
            "description": (
                "Save a schedule constraint for this week. "
                "Call whenever David mentions a busy night, game, practice, or other constraint."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "note": {
                        "type": "string",
                        "description": "The schedule note, e.g. 'soccer game Tuesday', 'busy Wednesday evening'",
                    },
                },
                "required": ["note"],
            },
        },
        {
            "name": "get_schedule",
            "description": (
                "Look up upcoming games and practices for a family member from the family schedule. "
                "Use this to check what's already on the calendar, separately from "
                "record_schedule_note (which saves a constraint David tells you about)."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "person": {
                        "type": "string",
                        "description": "Family member's first name (see the Family section)",
                    },
                    "event_type": {
                        "type": "string",
                        "enum": ["game", "practice", "any"],
                        "description": "Type of event to look up",
                    },
                },
                "required": ["person", "event_type"],
            },
        },
        {
            "name": "generate_meal_plan",
            "description": (
                "Generate this week's meal suggestions based on accumulated schedule notes "
                "and the cuisine direction David gives. "
                "Call after asking about schedule and getting a cuisine direction. "
                "Returns the proposed meal list to show David."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "cuisine_direction": {
                        "type": "string",
                        "description": "Cuisine preference, e.g. 'Mexican', 'Asian', 'Italian', \"what we've got\"",
                    },
                },
                "required": ["cuisine_direction"],
            },
        },
        {
            "name": "swap_meal",
            "description": (
                "Swap the meal for a specific day in the current plan. "
                "Call once per day when David asks to change something. "
                "Pass the day abbreviation and his reason — the system handles finding a replacement. "
                "If David names a recipe (even without a link), pass that name as replacement — "
                "the system looks it up in the collection; don't ask him for a link. "
                "For a night with no cooking (eating out, takeout), pass reason 'eating out' and "
                "leave replacement empty. "
                "Never use this for a recipe URL, and never pass a name guessed from a URL — "
                "use add_recipe_url instead."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "day": {
                        "type": "string",
                        "description": "Three-letter day abbreviation to swap: Mon, Tue, Wed, Thu, Fri, Sat, or Sun",
                    },
                    "reason": {
                        "type": "string",
                        "description": (
                            "Why this day is being swapped. Be specific — the system uses this to pick a replacement. "
                            "Examples: 'prefer ideas', 'swap to Indian', 'too much chicken this week', "
                            "'try a new recipe we haven't made before'. "
                            "If David asks to look at new ideas, pass 'prefer ideas'."
                        ),
                    },
                    "replacement": {
                        "oneOf": [
                            {"type": "string"},
                            {"type": "array", "items": {"type": "string"}},
                        ],
                        "description": (
                            "Exact recipe name if David names a specific recipe. "
                            "Pass a list of two names to assign two recipes to one night (e.g. tonight's double). "
                            "Leave empty to let the system auto-pick based on the reason."
                        ),
                    },
                    "allow_duplicate": {
                        "type": "boolean",
                        "description": (
                            "True only after David said he wants a recipe that's already on another "
                            "night on this night too. Before swapping in a recipe, check the plan: if "
                            "it's already on another night, ask whether to move it instead."
                        ),
                    },
                },
                "required": ["day", "reason"],
            },
        },
        {
            "name": "add_recipe_url",
            "description": (
                "Add a recipe from a URL David sends and put it on a day in the plan. "
                "Use this for every recipe link — never turn a URL into a name for swap_meal. "
                "If it returns a similar existing recipe, ask David which he wants: for the existing "
                "one call swap_meal with that exact name; for the new one call this again with force_add=true."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "The recipe URL exactly as David sent it"},
                    "day": {
                        "type": "string",
                        "description": "Three-letter day abbreviation to put it on (Mon–Sun). Omit if David didn't name a day.",
                    },
                    "force_add": {
                        "type": "boolean",
                        "description": "True only after David chose the new recipe over a similar existing one",
                    },
                },
                "required": ["url"],
            },
        },
        {
            "name": "carry_over_meal",
            "description": (
                "Put a meal that wasn't made last week onto a night this week. Only for the meals "
                "the plan lists as 'Not made last week'. Call when David says yes and names the "
                "night; ask which night if he didn't say."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "meal_name": {
                        "type": "string",
                        "description": "Exact meal name from the 'Not made last week' line",
                    },
                    "day": {
                        "type": "string",
                        "description": "Three-letter day abbreviation: Mon, Tue, Wed, Thu, Fri, Sat, or Sun",
                    },
                },
                "required": ["meal_name", "day"],
            },
        },
        {
            "name": "approve_menu",
            "description": (
                "Approve the current meal plan and send it to the menu partner for sign-off. "
                "Call when David says the plan looks good, or approves it."
            ),
            "input_schema": {
                "type": "object",
                "properties": {},
                "required": [],
            },
        },
    ]


# ── Agent tool execution ──────────────────────────────────────────────────────

# Names the model passes as a "recipe" when it means no cooking that night.
# MenuBuilder blanks a day only from the reason with no replacement, so
# "Going Out to Eat" as a replacement failed as "recipe not found" (Nov 22).
_EATING_OUT_NAMES = ("going out to eat", "going out", "eating out", "eat out", "out to eat",
                     "restaurant", "takeout", "take out", "no dinner")

# Phrases MenuBuilder's "done" step reads as "not cooked" (menu_server.py
# log_meal_feedback). Anything else is logged as cooked.
_MB_SKIP_PHRASES = ("not_cooked", "not cooked", "did not make", "did not cook", "did not eat",
                    "didn't make", "didn't cook", "didn't eat", "didnt make", "didnt cook", "didnt eat")
# Other ways a skipped meal gets phrased. 2026-11-29: the agent sent "not made"
# for four skipped meals and MenuBuilder logged all four as cooked.
_SKIP_RE = re.compile(
    r"\b(not made|never made|wasn't made|wasnt made|not making|skipped|skip(ped)? it|"
    r"didn't get to|didnt get to|did not get to|never got to|didn't have|didnt have|"
    r"didn't do|didnt do|not cooking)\b"
)


def _normalize_meal_feedback(feedback: str) -> str:
    """Straighten apostrophes and make sure a skipped meal carries a phrase
    MenuBuilder recognizes, keeping David's own words after it."""
    fb = feedback.replace("’", "'").strip()
    lower = fb.lower()
    if any(p in lower for p in _MB_SKIP_PHRASES):
        return fb
    if _SKIP_RE.search(lower):
        return f"didn't make it ({fb})"
    return fb


def _other_day_with(selected: dict, replacement, day: str) -> Optional[tuple]:
    """(day, recipe) if a replacement recipe already sits on another night, else None.
    2026-11-29: Wed was swapped to the Hearty Bean Salad already on Thu."""
    names = replacement if isinstance(replacement, list) else [replacement]
    wanted = {n.strip().lower() for n in names if isinstance(n, str) and n.strip()}
    if not wanted:
        return None
    target = day.strip()[:3].lower()
    for other_day, recipes in (selected or {}).items():
        if other_day.strip()[:3].lower() == target:
            continue
        on_day = recipes if isinstance(recipes, list) else [recipes]
        for r in on_day:
            if isinstance(r, str) and r.strip().lower() in wanted:
                return other_day, r
    return None


def _duplicate_msg(dup: tuple, day: str) -> str:
    other_day, recipe = dup
    return (f"Not swapped: {recipe} is already on {other_day}, so this would put it on two nights. "
            f"Ask David whether to move it (then swap {other_day} to something else) or pick a "
            f"different recipe for {day}. Only if he wants it twice, call swap_meal again with "
            f"allow_duplicate=true.")


def _menu_swap(day: str, reason: str, replacement, session: dict, confirmed: bool = False,
               allow_duplicate: bool = False) -> str:
    if isinstance(replacement, str) and replacement.strip().lower() in _EATING_OUT_NAMES:
        replacement = ""
        reason = "eating out"
    if not allow_duplicate:
        dup = _other_day_with(session.get("selected_meals", {}), replacement, day)
        if dup:
            return _duplicate_msg(dup, day)
    cuisine_direction = session.get("cuisine_direction", "")
    kwargs = {"day": day, "reason": reason, "replacement": replacement,
              "cuisine_direction": cuisine_direction}
    if confirmed:
        kwargs["confirmed"] = True
    result = call_menubuilder_tool("swap_meal", **kwargs)
    confirm_msg = _handle_needs_confirmation(
        result, "swap_meal",
        {"day": day, "reason": reason, "replacement": replacement, "cuisine_direction": cuisine_direction},
        session,
    )
    if confirm_msg is not None:
        return confirm_msg
    if result.get("error") == "plan_finalized":
        return ("This week's plan is already finalized, so it can't be changed from the menu build. "
                "Tell David to text the swap as a normal message and it'll update the plan, "
                "shopping list and calendar.")
    if result.get("error"):
        return f"Couldn't make that swap: {result['error']}"
    updated = result.get("selected_meals")
    if updated:
        session["selected_meals"] = updated
    _save_session(session)
    week_start = date.fromisoformat(session["week_start"])
    plan = _format_numbered_list(session.get("selected_meals", {}), week_start, session.get("quick_days", []))
    note = result.get("note", "")
    return f"{note}\n\n{plan}" if note else plan


def _execute_menu_tool(tool_name: str, tool_input: dict, session: dict, config: dict) -> str:
    if tool_name == "log_meal_feedback":
        meal_name = tool_input.get("meal_name", "")
        # MenuBuilder only reads a meal as skipped from a few exact phrases
        feedback = _normalize_meal_feedback(tool_input.get("feedback", ""))
        meals = session.get("last_week_meals", [])
        queue = session.get("feedback_queue", [])

        # Record feedback on the matching meal locally (for conversation context)
        for meal in meals:
            name_lower = meal["name"].lower()
            input_lower = meal_name.lower()
            if name_lower == input_lower or input_lower in name_lower or name_lower in input_lower:
                if not meal.get("sms_feedback"):
                    meal["sms_feedback"] = feedback
                break

        # Forward each individual feedback to MenuBuilder as it arrives.
        # MCP matches by keyword — include meal name so it lands on the right meal.
        call_menubuilder_tool("log_meal_feedback", feedback=f"{meal_name}: {feedback}")

        # Remove from queue
        queue = [
            m for m in queue
            if m.lower() != meal_name.lower() and meal_name.lower() not in m.lower()
        ]
        session["last_week_meals"] = meals
        session["feedback_queue"] = queue

        # When all feedback is collected, signal done and handle first-cook detection
        if not queue:
            result = call_menubuilder_tool("log_meal_feedback", feedback="done")
            # Skipped meals get a cooldown in MenuBuilder, so the plan won't
            # pick them — offered back to David once the plan is shown
            session["not_cooked_meals"] = result.get("not_cooked_meals", [])
            first_cooks = result.get("first_cook_meals", [])
            if first_cooks:
                session["first_cook_queue"] = first_cooks
                session["state"] = "awaiting_first_cook_feedback"
            else:
                session["state"] = "awaiting_schedule"

        _save_session(session)
        log.info(f"Logged feedback for '{meal_name}': {feedback}")
        remaining = len(queue)
        if remaining:
            return f"Feedback recorded for {meal_name}. {remaining} meal(s) still need feedback."
        return f"Feedback recorded for {meal_name}. All feedback collected."

    if tool_name == "record_schedule_note":
        note = tool_input.get("note", "")
        notes = session.get("schedule_notes", [])
        if note not in notes:
            notes.append(note)
        session["schedule_notes"] = notes
        _save_session(session)
        log.info(f"Schedule note recorded: {note}")
        return f"Schedule note saved: {note}"

    if tool_name == "get_schedule":
        return _tool_get_schedule(tool_input.get("person", ""), tool_input.get("event_type", "any"))

    if tool_name == "generate_meal_plan":
        cuisine_direction = tool_input.get("cuisine_direction", "")
        session["cuisine_direction"] = cuisine_direction

        constraints = "; ".join(session.get("schedule_notes", []))

        result = call_menubuilder_tool(
            "get_meal_suggestions",
            cuisine_direction=cuisine_direction,
            constraints=constraints,
        )

        if "error" in result:
            return f"Couldn't generate a plan: {result['error']}"

        selected = result.get("selected_meals", {})
        quick_days = result.get("quick_days", [])
        session["selected_meals"] = selected
        session["quick_days"] = quick_days
        # awaiting_meal_approval is bridge-owned — hand state over to MenuBuilder
        session.pop("state", None)
        _save_session(session)

        # MCP already wrote to activity — no advance_to_meal_approval needed
        ws = date.fromisoformat(session.get("week_start", date.today().isoformat()))
        plan = _format_numbered_list(selected, ws)
        # Dishes named in the request ("red curry pasta one night") that
        # MenuBuilder gave a night of their own
        placed = [f"{recipe} is on {day}, like you asked."
                  for day, recipe in (result.get("dish_placements") or {}).items()]
        skipped = [m for m in session.get("not_cooked_meals", []) if m not in selected.values()]
        if skipped:
            placed.append(f"Not made last week: {', '.join(skipped)}. Want it on a night this week?")
        return "\n\n".join([plan, "\n".join(placed)]) if placed else plan

    if tool_name == "carry_over_meal":
        meal_name = tool_input.get("meal_name", "")
        day = tool_input.get("day", "")
        skipped = session.get("not_cooked_meals", [])
        match = next((m for m in skipped if m.lower() == meal_name.strip().lower()), None)
        if not match:
            return (f"Couldn't carry that over: '{meal_name}' isn't one of last week's unmade meals "
                    f"({', '.join(skipped) or 'none'}). Use swap_meal for other recipes.")
        # Name came from MenuBuilder's not_cooked_meals, not typed — trusted
        return _menu_swap(day, "carry over a meal not made last week", match, session, confirmed=True)

    if tool_name == "swap_meal":
        return _menu_swap(tool_input.get("day", ""), tool_input.get("reason", ""),
                          tool_input.get("replacement", ""), session,
                          allow_duplicate=bool(tool_input.get("allow_duplicate")))

    if tool_name == "add_recipe_url":
        url = tool_input.get("url", "")
        day = tool_input.get("day", "")
        own = recipe_name_for_site_url(url)
        if own:
            # Our own recipe page: the link names the recipe exactly, so no
            # fetch and no "is this the right recipe?" round trip
            if not day:
                return (f"'{own}' is already in the collection. Ask David which day it's for, "
                        f"then call swap_meal with replacement '{own}'.")
            return _menu_swap(day, "recipe David linked from our collection", own, session, confirmed=True)
        result = call_menubuilder_tool(
            "process_recipe_url", url=url, day=day, force_add=bool(tool_input.get("force_add")),
        )
        status = result.get("status")
        if status == "similar_exists":
            return (
                f"Similar recipe already in the collection: \"{result.get('recipe', '')}\" "
                f"({result.get('match_score', 0):.0%} match). Ask David whether to use that one "
                f"or add the new recipe from the link."
            )
        if status not in ("added", "exists"):
            return f"Couldn't add that recipe: {result.get('error') or result.get('message') or 'fetch failed'}"
        title = result.get("recipe", "")
        # "exists": the link exactly matches a recipe already in the collection
        lead = f"Added '{title}'" if status == "added" else f"'{title}' is already in the collection"
        if result.get("note"):
            # Plan already finalized — recipe not put on the day
            return f"{lead}. {result['note']}"
        if result.get("swapped_day"):
            selected = dict(session.get("selected_meals", {}))
            selected[result["swapped_day"]] = title
            session["selected_meals"] = selected
            _save_session(session)
            week_start = date.fromisoformat(session["week_start"])
            plan = _format_numbered_list(selected, week_start, session.get("quick_days", []))
            return f"{lead} — put it on {result['swapped_day']}.\n\n{plan}"
        return f"{lead} (no day given — ask David which day it's for)."

    if tool_name == "approve_menu":
        result = call_menubuilder_tool(
            "approve_menu",
            expected_selected_meals=session.get("selected_meals", {}),
        )
        if result.get("error") == "selected_meals_mismatch":
            log.warning(
                f"approve_menu blocked — plan drifted. "
                f"expected={result.get('expected')} actual={result.get('actual')}"
            )
            session["selected_meals"] = result.get("actual", {})
            _save_session(session)
            week_start = date.fromisoformat(session["week_start"])
            plan = _format_numbered_list(
                session["selected_meals"], week_start, session.get("quick_days", [])
            )
            return (
                "Hold on — the plan changed since we last talked about it "
                "(maybe another session touched it). Here's what's actually "
                f"current:\n\n{plan}\n\nSay \"send it\" again if this looks "
                "right, or make changes first."
            )
        if "error" in result:
            log.error(f"approve_menu MCP error: {result['error']}")
            return f"Something went wrong sending the menu to {_partner_name(config)} — check the logs."
        # Generate shopping list now that meals are locked
        sl_result = call_menubuilder_tool(
            "generate_shopping_list",
            meals=session.get("selected_meals", {}),
            week_start=session.get("week_start", ""),
        )
        if "error" in sl_result:
            log.warning(f"generate_shopping_list failed: {sl_result['error']}")
        # partner signoff is bridge-owned — hand state over to MenuBuilder
        session.pop("state", None)
        _save_session(session)
        return f"Menu sent to {_partner_name(config)}."

    return f"Unknown tool: {tool_name}"


# ── Agent system prompt ───────────────────────────────────────────────────────

def _build_menu_system_prompt(session: dict) -> str:
    """Build a context-aware system prompt for the menu agent turn."""
    meals = session.get("last_week_meals", [])
    queue = session.get("feedback_queue", [])
    schedule_notes = session.get("schedule_notes", [])
    selected = session.get("selected_meals", {})
    week_start_str = session.get("week_start", date.today().isoformat())

    lines = ["\n\n## Menu Workflow Active\n"]

    if meals:
        lines.append("**Last week's meals:**")
        for m in meals:
            fb = f" — {m['sms_feedback']}" if m.get("sms_feedback") else " — no feedback yet"
            lines.append(f"- {m['day']}: {m['name']}{fb}")
        lines.append("")

    if queue:
        lines.append(f"**Feedback still needed from David:** {', '.join(queue)}\n")
    else:
        lines.append("**All meal feedback collected.**\n")

    if schedule_notes:
        lines.append(f"**Schedule notes collected:** {'; '.join(schedule_notes)}\n")

    if selected:
        try:
            ws = date.fromisoformat(week_start_str)
        except Exception:
            ws = date.today()
        lines.append("**Current meal selection:**")
        lines.append(_format_numbered_list(selected, ws))
        lines.append("")

    lines.append(
        "**Your job:** Continue the menu build conversation naturally — one question at a time.\n"
        "1. Collect any remaining meal feedback (log_meal_feedback for each meal, one at a time).\n"
        "2. Ask about schedule changes this week (record_schedule_note for any constraints).\n"
        "3. Ask for cuisine direction, then call generate_meal_plan.\n"
        "4. Show the list. Refine with swap_meal if David requests changes.\n"
        "   IMPORTANT: if David says 'lock in', 'keep', 'yes', or 'looks good' for a specific day without naming a new recipe — just confirm it verbally. Do NOT call swap_meal.\n"
        "   A day can hold two recipes — pass replacement as a list: [\"Recipe A\", \"Recipe B\"]. Both flow through to the shopping list.\n"
        "5. Call approve_menu when David is happy with the plan.\n"
        "\nTool results are the truth. If one starts with \"Couldn't\", that change did NOT happen: "
        "tell David plainly. When you show the plan, show only what the last tool result or the "
        "current meal selection above says, never a day's meal from memory.\n"
        "\nThis is SMS — keep replies short. One question per message.\n"
        "David may step away and return hours later. If there's conversation history, "
        "pick up naturally where you left off without asking him to re-explain anything."
    )

    return _MENU_SYSTEM + "\n".join(lines)


# ── Main agent entry point ────────────────────────────────────────────────────

def _describe_tool_call(name: str, tool_input: dict) -> str:
    """Terse record of an executed tool call, safe to persist in the
    conversation history (goes through the 40-turn cap)."""
    try:
        args = json.dumps(tool_input, default=str)
    except Exception:
        args = str(tool_input)
    if len(args) > 100:
        args = args[:100] + "..."
    return f"{name} {args}"


_REPLY_NUDGE = ("(Reply to David now in one short text: say what you just did, "
                "then ask the next question in the menu build.)")


def _with_reply_nudge(messages: list) -> list:
    """The finisher's messages with a nudge in the last user turn. The model
    returned blank text twice in a row on Nov 22 when nothing asked it to talk."""
    if not messages or messages[-1]["role"] != "user":
        return messages
    last = messages[-1]["content"]
    blocks = list(last) if isinstance(last, list) else [{"type": "text", "text": last}]
    return messages[:-1] + [{"role": "user", "content": blocks + [{"type": "text", "text": _REPLY_NUDGE}]}]


def _fallback_reply(session: dict) -> str:
    """When the model still says nothing, ask the build's actual next question.
    The old "text 'menu' to see the updated week" pointed at a keyword that
    doesn't exist (only "menu status" does)."""
    queue = session.get("feedback_queue", [])
    if queue:
        return f"Got it! How was {queue[0]}?"
    selected = session.get("selected_meals", {})
    if selected:
        try:
            ws = date.fromisoformat(session.get("week_start", ""))
        except ValueError:
            ws = date.today()
        plan = _format_numbered_list(selected, ws, session.get("quick_days", []))
        return f"Here's where we are:\n\n{plan}\n\nAnything to change?"
    return "Got it! What's next?"


def _remember_exchange(session: dict, text: str, reply: str):
    """Record a turn handled outside the agent, so the agent's next turn knows it happened."""
    conversation = session.get("conversation", [])
    now_str = datetime.now().strftime("%A, %B %-d at %-I:%M %p")
    conversation += [{"role": "user", "content": f"[{now_str}] {text}"},
                     {"role": "assistant", "content": reply}]
    session["conversation"] = conversation[-40:]
    _save_session(session)


def menu_agent_reply(text: str, session: dict, config: dict, bridge_state: str = "") -> str:
    """
    Route an inbound message from the menu admin through Claude agent tool-use.
    Replaces the old dispatch() state machine.
    bridge_state is MenuBuilder's workflow state as read by server.py routing
    via get_workflow_state (empty when routing matched a local sub-state).
    Conversation history is accumulated in session["conversation"] and persisted
    to menu_session.json so context survives across SMS gaps.
    """
    import anthropic as _anthropic

    state = session.get("state") or ""

    # Cancel confirmation in progress — bypass everything else until answered
    if state == "awaiting_cancel_confirmation":
        return _handle_cancel_confirmation(text, session, config)

    # Cancel intent — any state, local or bridge. Asks for confirmation rather
    # than cancelling immediately (an offhand "stop" shouldn't nuke real progress).
    cancel_prompt = _maybe_start_cancel_confirmation(text, session, bridge_state)
    if cancel_prompt:
        return cancel_prompt

    # Hold/pause — acknowledge and exit without advancing state
    if any(p in text.lower() for p in ("hold", "pause", "not now", "later", "stop for now")):
        return "Got it — pick it up whenever you're ready."

    # Week confirmation — bypass agent entirely
    if state == "awaiting_week_confirmation":
        return _handle_week_confirmation(text, session, config)

    # Recipe confirmation — a pick or "yes" is applied directly; anything else
    # falls through to the agent with the state restored
    if state == "awaiting_recipe_confirmation":
        reply = _handle_recipe_confirmation(text, session, config)
        if reply is not None:
            _remember_exchange(session, text, reply)
            return reply
        state = session.get("state") or ""

    # Paste-based idea activation — doesn't fit agent model
    if state == "awaiting_idea_content":
        return _handle_idea_content(text, session, config)

    if state == "awaiting_idea_url":
        return _handle_idea_url(text, session, config)

    # Waiting on the partner — David just gets a status update
    if bridge_state in SIGNOFF_STATES:
        return f"Still waiting on {_partner_name(config)}'s OK — I'll let you know when she replies."

    # Finalization pass-through — MenuBuilder owns the transition to complete
    if bridge_state == "awaiting_finalization":
        call_menubuilder_tool("finalize_plan")
        return "Plan ready!"

    # Build conversation history for this turn
    conversation = session.get("conversation", [])
    now_str = datetime.now().strftime("%A, %B %-d at %-I:%M %p")
    conversation.append({"role": "user", "content": f"[{now_str}] {text}"})

    system = _build_menu_system_prompt(session)
    tools = _build_menu_tools()

    try:
        client = _anthropic.Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"])
    except Exception as e:
        log.error(f"Could not create Anthropic client: {e}")
        return "Sorry, I ran into an error — try again in a moment."

    # Local copy of messages for this turn (may grow with tool_use/tool_result blocks)
    messages = list(conversation)
    final_reply = ""
    turn_results: list = []

    try:
        for _ in range(8):
            response = client.messages.create(
                model="claude-sonnet-4-6",
                max_tokens=500,
                system=system,
                tools=tools,
                tool_choice={"type": "auto", "disable_parallel_tool_use": True},
                messages=messages,
            )

            if response.stop_reason == "tool_use":
                tool_results = []
                executed = []
                for block in response.content:
                    if block.type == "tool_use":
                        result = _execute_menu_tool(block.name, block.input, session, config)
                        log.info(f"Menu tool {block.name}({block.input}) -> {result[:120]}")
                        tool_results.append({
                            "type": "tool_result",
                            "tool_use_id": block.id,
                            "content": result,
                        })
                        executed.append(_describe_tool_call(block.name, block.input))
                # Append tool use/result to local messages only (not persisted)
                messages.append({"role": "assistant", "content": response.content})
                messages.append({"role": "user", "content": tool_results})
                # Persist a terse record of what ran — tool blocks themselves
                # are never persisted, and without this the model re-calls the
                # same tools on the next message
                if executed:
                    conversation.append({
                        "role": "assistant",
                        "content": "[already done: " + "; ".join(executed) + "]",
                    })
                turn_results += [r["content"] for r in tool_results]
                if session.get("state") == "awaiting_recipe_confirmation":
                    # Send MenuBuilder's question as-is and end the turn. Letting
                    # the model carry on is how it answered its own "Is this the
                    # right recipe?" with "Yep, that's the one!" (Nov 22).
                    failures = [r for r in turn_results[:-1] if r.startswith("Couldn't")]
                    final_reply = "\n\n".join(failures + [turn_results[-1]])
                    break
            else:
                final_reply = next(
                    (b.text for b in response.content if hasattr(b, "text")),
                    ""
                ).strip()
                if not final_reply:
                    # Empty text after a tool round — fall through to the
                    # text-only finisher below instead of sending a canned error
                    log.warning(f"Menu agent returned no text (stop_reason={response.stop_reason})")
                break

        if not final_reply:
            # Every round went to tool calls — force a text-only wrap-up so
            # the turn never ends with nothing to send. Tools have already
            # saved their changes, so on error don't invite a retry.
            try:
                response = client.messages.create(
                    model="claude-sonnet-4-6",
                    max_tokens=500,
                    system=system,
                    tools=tools,
                    tool_choice={"type": "none"},
                    messages=_with_reply_nudge(messages),
                )
                final_reply = next(
                    (b.text for b in response.content if hasattr(b, "text")),
                    ""
                ).strip()
            except Exception as e:
                log.error(f"Menu finisher error: {e}")
            if not final_reply:
                final_reply = _fallback_reply(session)

    except Exception as e:
        log.error(f"Menu agent error: {e}")
        final_reply = "Sorry, I ran into a snag — try again in a moment."

    if final_reply:
        conversation.append({"role": "assistant", "content": final_reply})

    # Persist only simple text turns (cap at 40 to avoid bloat)
    session["conversation"] = conversation[-40:]
    _save_session(session)

    return final_reply
