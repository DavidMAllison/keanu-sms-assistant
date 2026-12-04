"""Tool definitions and implementations for Keanu."""

import base64
import json
import logging
import os
import subprocess
import time
from datetime import date, timedelta
from pathlib import Path

import re
from typing import Optional

from agents.menu_agent import (
    load_context,
    find_all_recipe_matches,
    extract_recipe_text,
    save_recipe_idea as _save_idea,
    update_meal_plan as _update_plan,
    save_preference,
    _load_handle_to_name,
    COOKING_BASE,
    COOKING_STATE_BASE,
    IDEAS_DIR,
    RECIPES_DIR,
    WEEKLYPLAN_DIR,
    RECIPE_CHUNK_CHARS,
    get_dropbox_preview_url,
    METADATA_FILE,
    recipe_name_for_site_url,
)
from agents.schedule_agent import (
    _load_schedule,
    _next_occurrence,
    _biweekly_active,
    _format_time,
)

import sys as _sys
_sys.path.insert(0, "/Users/davidallison/projects/personal/MenuBuilder")
from recipe_agent import run_agent as _recipe_run_agent, search_local_collection as _search_local_collection

from menubuilder_bridge import call_menubuilder_tool as _call_menubuilder_tool

log = logging.getLogger(__name__)

_DAVID_HOME = "/Users/davidallison"


def _search_local_collection_safe(query: str) -> list:
    import os
    orig = os.environ.get("HOME")
    os.environ["HOME"] = _DAVID_HOME
    try:
        results = _search_local_collection(query)
        return [r for r in results if isinstance(r, dict)]
    except Exception:
        return []
    finally:
        if orig is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = orig

_BASE = Path(__file__).parent
GAPS_FILE = _BASE / "capability_gaps.json"
OUTBOX_DIR = Path("/Users/Shared/cooking-state/outbox")
PENDING_FRIEND_FILE = _BASE / ".pending_friend_requests.json"
INVENTORY_FILE = COOKING_STATE_BASE / "inventory.json"
MUSIC_API_BASE = os.environ.get("MUSIC_API_BASE")
MUSIC_ADMIN_KEY = os.environ.get("MUSIC_ADMIN_KEY")


def queue_outbox(entry: dict):
    """Queue an outbound iMessage as one create-exclusive spool file.
    Safe for concurrent writers across threads, processes, and Mac accounts —
    unlike the legacy .outbox.json read-modify-write, which could drop messages.
    Entry schema unchanged: {"handle": ..., "text": ...} or {"handles": [...], "text": ...}.
    """
    OUTBOX_DIR.mkdir(exist_ok=True)
    path = OUTBOX_DIR / f"{time.time_ns()}_{os.getpid()}.json"
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
    with os.fdopen(fd, "w") as f:
        f.write(json.dumps(entry))


def send_imessage(handle: str, text: str) -> bool:
    safe_text = text.replace("\\", "\\\\").replace('"', '\\"')
    script = f'''
    tell application "Messages"
        set targetService to 1st service whose service type = iMessage
        set targetBuddy to buddy "{handle}" of targetService
        send "{safe_text}" to targetBuddy
    end tell
    '''
    result = subprocess.run(["osascript", "-e", script], capture_output=True, text=True)
    if result.returncode != 0:
        log.error(f"AppleScript error sending to {handle}: {result.stderr.strip()}")
        return False
    log.info(f"Sent reply to {handle}")
    return True


def send_imessage_chat(chat_guid: str, text: str):
    """Send into an existing chat (e.g. a group a family member added Keanu to)."""
    safe_text = text.replace("\\", "\\\\").replace('"', '\\"')
    safe_guid = chat_guid.replace("\\", "\\\\").replace('"', '\\"')
    script = f'''
    tell application "Messages"
        send "{safe_text}" to chat id "{safe_guid}"
    end tell
    '''
    result = subprocess.run(["osascript", "-e", script], capture_output=True, text=True)
    if result.returncode != 0:
        log.error(f"AppleScript error sending to chat {chat_guid[-6:]}: {result.stderr.strip()}")
    else:
        log.info(f"Sent reply to chat {chat_guid[-6:]}")


def send_imessage_group(handles: list, text: str):
    safe_text = text.replace("\\", "\\\\").replace('"', '\\"')
    buddy_refs = ", ".join(f'buddy "{h}"' for h in handles)
    script = f'''
    tell application "Messages"
        set theService to 1st service whose service type = iMessage
        tell theService
            set theChat to make new chat with properties {{participants: {{{buddy_refs}}}}}
        end tell
        send "{safe_text}" to theChat
    end tell
    '''
    result = subprocess.run(["osascript", "-e", script], capture_output=True, text=True)
    if result.returncode != 0:
        log.error(f"AppleScript error sending group message to {handles}: {result.stderr.strip()}")
    else:
        log.info(f"Sent group message to {handles}")


def _send_outbox_entry(entry: dict):
    if "handles" in entry:
        send_imessage_group(entry["handles"], entry["text"])
        log.info(f"Outbox: sent group message to {entry['handles']}")
    else:
        send_imessage(entry["handle"], entry["text"])
        log.info(f"Outbox: sent to {entry['handle']}")


def drain_outbox():
    # Spool dir — one entry per file. Any bad file (unparseable or wrong
    # schema) is quarantined to .bad/ so it can never wedge the drain loop.
    if not OUTBOX_DIR.is_dir():
        return
    for path in sorted(OUTBOX_DIR.glob("*.json")):
        try:
            entry = json.loads(path.read_text())
            _send_outbox_entry(entry)
        except Exception as e:
            log.error(f"Outbox spool: bad entry {path.name} ({e}) — quarantining to .bad/")
            bad_dir = OUTBOX_DIR / ".bad"
            try:
                bad_dir.mkdir(exist_ok=True)
                path.rename(bad_dir / path.name)
            except Exception as e2:
                log.error(f"Outbox spool: could not quarantine {path.name}: {e2}")
            continue
        try:
            path.unlink()
        except FileNotFoundError:
            pass


# ── Tool definitions (sent to Claude API) ─────────────────────────────────────

_pending_image_recipe: dict = {}  # handle -> {"image_path": str, "mime": str, "caption": str}

_DEFS = {
    "get_meal_plan": {
        "name": "get_meal_plan",
        "description": "Get the current week's meal plan, inventory, and family preferences.",
        "input_schema": {"type": "object", "properties": {}, "required": []},
    },
    "get_recipe": {
        "name": "get_recipe",
        "description": (
            "Look up or find a recipe. Use for both lookup ('show me the lamb barbacoa') and "
            "discovery ('find a carnitas recipe', 'suggest something with chicken'). "
            "Searches the local collection first; searches online sources for discovery requests "
            "or when nothing is found locally. Returns recipe text or a link. "
            "Pass effort='low', 'medium', or 'high' when the user wants easy/low-effort or "
            "complex recipes (e.g. 'something easy', 'low effort', 'nothing complicated', "
            "'fast weeknight', or conversely 'I want a project recipe')."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "name":   {"type": "string", "description": "Recipe name or search query"},
                "effort": {
                    "type": "string",
                    "enum": ["low", "medium", "high"],
                    "description": "Filter by weeknight effort level",
                },
            },
            "required": ["name"],
        },
    },
    "get_schedule": {
        "name": "get_schedule",
        "description": "Get upcoming games and practices for a family member.",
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
    "check_recipe_similarity": {
        "name": "check_recipe_similarity",
        "description": (
            "Search the ideas list and recipe collection by name or keyword. Use this to answer "
            "'is X on my ideas list?' questions, and always call it before save_recipe_idea."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "content": {
                    "type": "string",
                    "description": "The recipe URL, name, or description to check",
                },
            },
            "required": ["content"],
        },
    },
    "save_recipe_idea": {
        "name": "save_recipe_idea",
        "description": "Save a recipe idea (URL, name, or description) to the ideas list.",
        "input_schema": {
            "type": "object",
            "properties": {
                "content": {
                    "type": "string",
                    "description": "The recipe URL, name, or description to save",
                },
            },
            "required": ["content"],
        },
    },
    "add_to_menu_queue": {
        "name": "add_to_menu_queue",
        "description": (
            "Add a recipe already in the collection to the menu queue, so the next weekly menu "
            "build picks it first, optionally on a set day. Use when someone says 'add it to the "
            "queue' or 'queue X for Wednesday'. For a new URL, add it to the collection first "
            "(process_recipe_url), then queue it. If the result starts with 'not_found', ask which "
            "of the listed recipes they meant and call again with that exact title; never pick one yourself."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "Exact recipe name from the collection"},
                "day": {
                    "type": "string",
                    "description": "Day to plan it on (Sun-Sat), only if the user named one. Omit for any day.",
                },
            },
            "required": ["title"],
        },
    },
    "update_meal_plan": {
        "name": "update_meal_plan",
        "description": (
            "Change a meal in the weekly plan. Admin only. "
            "If this tool returns needs_confirmation, send its question to the user word for word; "
            "once they pick, re-call with instruction like 'change [day] to [exact chosen name]' and confirmed=true."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "instruction": {
                    "type": "string",
                    "description": (
                        "Natural language, e.g. 'change Thursday to chicken tacos'. "
                        "When confirming a fuzzy match, use the exact name from the previous response."
                    ),
                },
                "confirmed": {"type": "boolean", "description": "True only on the re-call after the user picked one of the recipes MenuBuilder asked about"},
            },
            "required": ["instruction"],
        },
    },
    "log_feedback": {
        "name": "log_feedback",
        "description": "Log meal feedback or ratings about a recipe.",
        "input_schema": {
            "type": "object",
            "properties": {
                "recipe": {"type": "string", "description": "Recipe name"},
                "feedback": {"type": "string", "description": "The feedback to log"},
                "sentiment": {
                    "type": "string",
                    "enum": ["liked", "disliked", "mixed"],
                    "description": "Overall sentiment inferred from the message",
                },
            },
            "required": ["recipe", "feedback", "sentiment"],
        },
    },
    "log_preference": {
        "name": "log_preference",
        "description": "Record a dietary preference or food note for the family.",
        "input_schema": {
            "type": "object",
            "properties": {
                "preference": {"type": "string", "description": "The preference to record"},
            },
            "required": ["preference"],
        },
    },
    "add_schedule_event": {
        "name": "add_schedule_event",
        "description": (
            "Add an event to the family schedule. Use date for one-time events, "
            "day_of_week for recurring ones."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "person": {
                    "type": "string",
                    "description": "Family member's first name (see the Family section)",
                },
                "description": {
                    "type": "string",
                    "description": "Event description or note (e.g. 'Soccer game 2:00-3:00 PM at Miller Park')",
                },
                "affects_dinner": {
                    "type": "boolean",
                    "description": "Whether this event affects dinner timing",
                },
                "date": {
                    "type": "string",
                    "description": "For one-time events: ISO date YYYY-MM-DD",
                },
                "day_of_week": {
                    "type": "string",
                    "description": "For recurring events: Monday, Tuesday, etc.",
                },
                "activity": {
                    "type": "string",
                    "description": "For recurring events: short activity name (e.g. 'Soccer practice')",
                },
                "start_time": {
                    "type": "string",
                    "description": "For recurring events: start time in HH:MM 24h format",
                },
                "end_time": {
                    "type": "string",
                    "description": "For recurring events: end time in HH:MM 24h format",
                },
            },
            "required": ["person", "description", "affects_dinner"],
        },
    },
    "update_inventory": {
        "name": "update_inventory",
        "description": "Add an item to the food inventory (freezer, pantry, etc.).",
        "input_schema": {
            "type": "object",
            "properties": {
                "item": {"type": "string", "description": "Item with quantity, e.g. '6 Costco chicken breast packages'"},
                "section": {
                    "type": "string",
                    "enum": ["Frozen - Chicken", "Frozen - Pork", "Frozen - Beef", "Frozen Meals", "Vegetables/Produce", "Pantry Staples", "Dairy", "Other"],
                    "description": "Which inventory section to add it to",
                },
            },
            "required": ["item", "section"],
        },
    },
    "check_inventory": {
        "name": "check_inventory",
        "description": (
            "Check whether a specific ingredient, protein, or food item is in the family's inventory. "
            "Use when someone asks 'do we have X?', 'is there any Y?', 'what chicken do we have?', etc. "
            "Returns matching items with quantities, or a clear 'not in stock' answer."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "The ingredient or item to look up, e.g. 'chicken', 'pasta', 'heavy cream'",
                },
            },
            "required": ["query"],
        },
    },
    "log_capability_gap": {
        "name": "log_capability_gap",
        "description": (
            "Log a request you couldn't fulfil, or feedback about your own behaviour, "
            "for the admin to review."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "description": {"type": "string", "description": "What was requested or the feedback"},
            },
            "required": ["description"],
        },
    },
    "check_friend_dinner": {
        "name": "check_friend_dinner",
        "description": (
            "Check if it's OK for a friend to join dinner on a given night. "
            "Checks the family schedule for kid activities and whether the meal has enough servings. "
            "Automatically notifies parents if the schedule is clear."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "date": {
                    "type": "string",
                    "description": "ISO date YYYY-MM-DD to check (defaults to today if omitted). Always use the next upcoming occurrence — e.g. if today is Monday and the kid says 'Sunday', use the coming Sunday's date.",
                },
            },
            "required": [],
        },
    },
    "relay_message": {
        "name": "relay_message",
        "description": (
            "Send a message to another family member on the admin's behalf. "
            "Use when the admin asks you to forward something or message someone else."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "recipient": {"type": "string", "description": "Name of the recipient (e.g. 'David')"},
                "message": {"type": "string", "description": "The message text to send"},
            },
            "required": ["recipient", "message"],
        },
    },
    "get_prep_guide": {
        "name": "get_prep_guide",
        "description": (
            "Returns a prep guide for the current week's meal plan. "
            "Use mode='weekly' when the user asks what they can prep for the week, "
            "prep for Sunday, or prep for the rest of the week. "
            "Use mode='tonight' when the user asks what to prep for tonight's dinner. "
            "Omit mode (or pass 'auto') when intent is unclear — Sunday defaults to weekly, "
            "weekdays default to tonight. "
            "Never generate prep advice from recipe files or your own reasoning — always call this tool."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "mode": {
                    "type": "string",
                    "enum": ["auto", "weekly", "tonight"],
                    "description": "Prep scope: 'weekly' = remaining meals this week, 'tonight' = tonight's dinner only, 'auto' = detect from day of week",
                }
            },
            "required": [],
        },
    },
    "set_lunch_pick": {
        "name": "set_lunch_pick",
        "description": "Save the menu partner's lunch pick for the week. Called when she replies to the Saturday lunch suggestion text with a choice.",
        "input_schema": {
            "type": "object",
            "properties": {
                "recipe_name": {"type": "string", "description": "The recipe name she selected"},
            },
            "required": ["recipe_name"],
        },
    },
    "add_lunch_recipe_url": {
        "name": "add_lunch_recipe_url",
        "description": (
            "Add a recipe URL the menu partner sent as a lunch recipe (e.g. in reply to the Saturday lunch text). "
            "Checks for similar existing recipes first. If similar_exists comes back and she says it's "
            "a new recipe, call again with force_add=true."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "url":       {"type": "string", "description": "Recipe URL"},
                "force_add": {"type": "boolean", "description": "Skip similarity check and add anyway"},
            },
            "required": ["url"],
        },
    },
    "log_lunch_feedback": {
        "name": "log_lunch_feedback",
        "description": "Log the menu partner's feedback on last week's lunch. Call when she rates or comments on her lunch in reply to the weekly check-in.",
        "input_schema": {
            "type": "object",
            "properties": {
                "recipe":    {"type": "string", "description": "Recipe name"},
                "sentiment": {"type": "string", "enum": ["liked", "ok", "disliked"]},
                "note":      {"type": "string", "description": "Optional comment"},
            },
            "required": ["recipe", "sentiment"],
        },
    },
    "add_music_seed": {
        "name": "add_music_seed",
        "description": "Mark a song or artist as a seed for this week's music discovery "
                        "playlist. Call when the user texts something like 'seed this' with a "
                        "song/artist name, or otherwise clearly asks to add a track/artist as "
                        "this week's playlist seed.",
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Song and/or artist name as texted, e.g. 'Hurt by Nine Inch Nails' or just 'Nine Inch Nails'"},
            },
            "required": ["query"],
        },
    },
    "build_music_playlist": {
        "name": "build_music_playlist",
        "description": "Build and create this week's Spotify discovery playlist from whatever "
                        "artists have been seeded so far. Call when the user texts something like "
                        "'build my playlist', 'make the playlist now', or 'create playlist' — an "
                        "on-demand alternative to waiting for the Sunday auto-build.",
        "input_schema": {
            "type": "object",
            "properties": {},
            "required": [],
        },
    },
    "get_lunch_pick": {
        "name": "get_lunch_pick",
        "description": "Look up the menu partner's lunch pick for this week. Returns the recipe name, URL, and status ('picked' or 'none'). Use when anyone asks what the menu partner is having for lunch this week.",
        "input_schema": {
            "type": "object",
            "properties": {},
            "required": [],
        },
    },
    "swap_meal": {
        "name": "swap_meal",
        "description": (
            "Swap a meal in the current week's plan. Confirm day + outgoing recipe with the user first. "
            "Pass incoming as a recipe name (existing collection) or a URL (new recipe). "
            "If the result starts with 'fetch_failed', ask the user to paste the recipe content and "
            "call again with incoming_content. If it starts with 'needs_confirmation', send the question "
            "to the user word for word; once they pick, call again with that exact recipe name as "
            "incoming and confirmed=true."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "day": {"type": "string", "description": "Day label as shown in the meal plan, e.g. 'Thu 5/21'"},
                "outgoing": {"type": "string", "description": "Exact recipe name being replaced"},
                "incoming": {"type": "string", "description": "Replacement recipe name (from collection) or a URL"},
                "incoming_content": {
                    "type": "object",
                    "description": "Parsed recipe content when URL fetch failed — only set on retry after fetch_failed",
                    "properties": {
                        "title": {"type": "string"},
                        "time": {"type": "string"},
                        "servings": {"type": "string"},
                        "ingredients": {"type": "array", "items": {"type": "string"}},
                        "instructions": {"type": "array", "items": {"type": "string"}},
                    },
                },
                "confirmed": {"type": "boolean", "description": "True only on the re-call after the user picked one of the recipes MenuBuilder asked about"},
            },
            "required": ["day", "outgoing", "incoming"],
        },
    },
    "switch_days": {
        "name": "switch_days",
        "description": (
            "Switch the dinners on two days already in this week's plan (e.g. 'switch Tue and Wed', "
            "'do the salad tonight and the miso tomorrow'). Both meals stay in the plan, so use this "
            "instead of two swap_meal calls. Also offer it when swap_meal says the recipe is already planned."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "day_a": {"type": "string", "description": "Day label as shown in the meal plan, e.g. 'Tue 10/27'"},
                "day_b": {"type": "string", "description": "The other day label, e.g. 'Wed 10/28'"},
            },
            "required": ["day_a", "day_b"],
        },
    },
    "process_recipe_url": {
        "name": "process_recipe_url",
        "description": (
            "Add a recipe URL to the collection. Checks for similar existing recipes first. "
            "If similar_exists was already returned and the user confirms they want the new "
            "variety, call again with force_add=true."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "url":       {"type": "string", "description": "Recipe URL"},
                "force_add": {"type": "boolean", "description": "Skip similarity check and add anyway"},
            },
            "required": ["url"],
        },
    },
    "process_recipe_image": {
        "name": "process_recipe_image",
        "description": (
            "Add a recipe from a pending image to the collection. Only call this when a "
            "pending_image_recipe exists for the user and they confirmed adding the new recipe. "
            "Re-read the image from pending_image_recipe['image_path'] and encode as base64."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "image_b64":   {"type": "string", "description": "Base64-encoded image bytes"},
                "mime_type":   {"type": "string", "description": "MIME type (default: image/jpeg)"},
                "source_note": {"type": "string", "description": "Source attribution (e.g. 'Julia Child')"},
                "force_add":   {"type": "boolean", "description": "Skip similarity check and add anyway"},
            },
            "required": ["image_b64"],
        },
    },
    "set_recipe_image": {
        "name": "set_recipe_image",
        "description": (
            "Update the image for an existing recipe using a user-submitted photo. "
            "Call this when the user sends a photo captioned 'photo of [meal name]'. "
            "Fuzzy-matches recipe_name and saves the photo to the collection."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "recipe_name": {"type": "string", "description": "Recipe name from the caption"},
                "image_b64":   {"type": "string", "description": "Base64-encoded image bytes"},
                "mime_type":   {"type": "string", "description": "MIME type (default: image/jpeg)"},
            },
            "required": ["recipe_name", "image_b64"],
        },
    },
    "start_menu_workflow": {
        "name": "start_menu_workflow",
        "description": (
            "Start the weekly menu-building workflow (the same one 'start menu' triggers). "
            "Use when David asks to build, plan, or redo the weekly menu and no build is "
            "already active. Never plan a menu yourself with other tools. Returns the "
            "workflow's opening message — relay it to the user exactly as written, never "
            "summarize or rephrase it."
        ),
        "input_schema": {"type": "object", "properties": {}, "required": []},
    },
    "send_partner_recipe_batch": {
        "name": "send_partner_recipe_batch",
        "description": (
            "Pick 5 fresh recipe candidates from the idea queue (favoring quick cook times) "
            "and text the menu partner a link to review just those 5 in the Review UI. Use when David "
            "asks to send the menu partner new recipes to look at, clear out the idea queue, or similar — "
            "or when the menu partner herself asks for more recipes to look through. Returns a confirmation "
            "to relay back to whoever asked — do not text the menu partner directly yourself, this tool "
            "already does that (even when she's the one who asked, since the link needs to land "
            "in her own thread)."
        ),
        "input_schema": {"type": "object", "properties": {}, "required": []},
    },
}


def build_tool_list(is_kid: bool, is_admin: bool, is_idea_submitter: bool) -> list:
    if is_kid:
        return [_DEFS["get_meal_plan"], _DEFS["get_schedule"], _DEFS["check_friend_dinner"]]
    names = ["get_meal_plan", "get_recipe", "get_schedule", "add_schedule_event",
             "log_feedback", "log_preference", "log_capability_gap", "relay_message",
             "get_prep_guide", "check_inventory", "get_lunch_pick", "set_lunch_pick", "log_lunch_feedback"]
    if is_idea_submitter:
        names += ["check_recipe_similarity", "save_recipe_idea", "swap_meal", "switch_days",
                  "process_recipe_url", "process_recipe_image", "set_recipe_image",
                  "send_partner_recipe_batch", "add_lunch_recipe_url", "add_to_menu_queue"]
    if is_admin:
        names += ["update_meal_plan", "update_inventory", "start_menu_workflow", "add_music_seed", "build_music_playlist"]
    return [_DEFS[n] for n in names]


# ── Tool implementations ───────────────────────────────────────────────────────

def _tool_get_meal_plan() -> str:
    return load_context()


def _find_in_meal_plan(name: str) -> Optional[tuple]:
    """Search the current week's meal plan for a meal. Returns (meal_name, url) or None."""
    today = date.today()
    _DAY_ABBREVS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
    _DAY_NAMES = {
        "monday": "Mon", "tuesday": "Tue", "wednesday": "Wed",
        "thursday": "Thu", "friday": "Fri", "saturday": "Sat", "sunday": "Sun",
    }

    name_lower = name.lower().strip()
    day_prefix = None
    if any(w in name_lower for w in ("tonight", "today", "dinner")):
        day_prefix = _DAY_ABBREVS[today.weekday()]
    else:
        for day_word, abbrev in _DAY_NAMES.items():
            if day_word in name_lower:
                day_prefix = abbrev
                break

    try:
        result = _call_menubuilder_tool("get_current_plan")
        if not result.get("found"):
            return None
        for m in result.get("meals", []):
            if day_prefix:
                if m.get("day") == day_prefix:
                    return m.get("title", ""), m.get("url") or None
            else:
                keywords = [w for w in name_lower.split() if len(w) > 3]
                title_lower = m.get("title", "").lower()
                if not keywords or sum(1 for k in keywords if k in title_lower) >= max(1, len(keywords) // 2):
                    return m.get("title", ""), m.get("url") or None
    except Exception:
        pass
    return None


def _parse_min_servings(s: str) -> Optional[int]:
    if not s:
        return None
    m = re.search(r'(\d+)', s)
    return int(m.group(1)) if m else None


def _find_in_condiments(name: str) -> Optional[str]:
    condiments_file = COOKING_BASE / "condiments.json"
    if not condiments_file.exists():
        return None
    try:
        data = json.loads(condiments_file.read_text())
    except Exception:
        return None
    name_lower = name.lower()
    keywords = [w for w in name_lower.split() if len(w) > 2]
    best = None
    for key, entry in data.items():
        key_lower = key.lower()
        if not keywords or any(k in key_lower for k in keywords):
            best = (key, entry)
            break
    if not best:
        return None
    key, entry = best
    lines = [f"# {entry['name']}"]
    if entry.get("servings"):
        lines.append(f"Servings: {entry['servings']}")
    lines.append("\n## Ingredients")
    for ing in entry.get("ingredients", []):
        qty = f"{ing['quantity']} {ing['unit']}".strip()
        lines.append(f"- {qty} {ing['name']}".strip())
    lines.append("\n## Instructions")
    for i, step in enumerate(entry.get("instructions", []), 1):
        lines.append(f"{i}. {step}")
    if entry.get("notes"):
        lines.append(f"\nNotes: {entry['notes']}")
    return "\n".join(lines)


def _append_recipe_notes(text: str, recipe_name: str) -> str:
    """Append standing family notes/feedback for a recipe, via MenuBuilder's get_recipe_notes."""
    try:
        from agents.menu_workflow import call_menubuilder_tool
        result = call_menubuilder_tool("get_recipe_notes", name=recipe_name)
        notes = result.get("notes")
        if notes and result.get("status") != "needs_confirmation":
            return f"{text}\n\nNotes: {notes}"
    except Exception:
        pass
    return text


def _tool_get_recipe(name: str, handle: str = "", effort: Optional[str] = None) -> str:
    # First: check the meal plan for a URL
    plan_result = _find_in_meal_plan(name)
    if plan_result:
        meal_name, url = plan_result
        if not url:
            # Meal is on the plan but has no URL — ask MenuBuilder
            try:
                from agents.menu_workflow import call_menubuilder_tool
                mb_result = call_menubuilder_tool("get_recipe_url", name=meal_name)
                url = mb_result.get("url", "")
            except Exception:
                pass
            if not url:
                return f"I have {meal_name} on the plan this week but don't have the recipe link yet."
        if "dropbox.com" in url:
            # Try to serve from local recipe file via existing machinery
            matches = find_all_recipe_matches(name)
            if matches:
                m = matches[0]
                text = extract_recipe_text(RECIPES_DIR / m["filename"])
                if text:
                    text = _append_recipe_notes(text, meal_name)
                    return f"{text}\n\n[Dropbox link if user wants full recipe: {url}]"
            return f"Full recipe at: {url}"
        else:
            # External URL — still try local JSON metadata for ingredients first
            matches = find_all_recipe_matches(meal_name)
            if matches:
                m = matches[0]
                text = extract_recipe_text(RECIPES_DIR / m["filename"])
                if text:
                    text = _append_recipe_notes(text, meal_name)
                    return f"{text}\n\n[Full recipe at: {url}]"
            if METADATA_FILE.exists():
                try:
                    data = json.loads(METADATA_FILE.read_text()).get("recipes", {})
                    meal_lower = meal_name.lower()
                    for rname, meta in data.items():
                        if not isinstance(meta, dict):
                            continue
                        rname_lower = rname.lower()
                        words = [w for w in rname_lower.split() if len(w) > 3]
                        if rname_lower == meal_lower or (len(words) >= 2 and sum(1 for w in words if w in meal_lower) >= 2):
                            ingredients = meta.get("ingredients", [])
                            if ingredients:
                                lines = [f"{meal_name} - Ingredients:"]
                                for ing in ingredients:
                                    qty = f"{ing.get('quantity', '')} {ing.get('unit', '')}".strip()
                                    lines.append(f"- {qty} {ing['name']}".strip())
                                text = _append_recipe_notes("\n".join(lines), meal_name)
                                return text + f"\n\n[Full recipe at: {url}]"
                except Exception:
                    pass
            return f"That one's from an external site — full recipe and ingredients at: {url}"

    # Check condiments collection
    condiment = _find_in_condiments(name)
    if condiment:
        return condiment

    # Try direct file-based match first (no status filter — searches all recipes by file existence)
    direct_matches = find_all_recipe_matches(name, effort=effort)
    if direct_matches:
        # Score by number of query words found in recipe name; surface top scorer unambiguously
        query_words = [w for w in name.lower().split() if len(w) > 2]
        def _score(m):
            rname = m["name"].lower()
            return sum(1 for w in query_words if w in rname)
        direct_matches.sort(key=_score, reverse=True)
        top_score = _score(direct_matches[0])
        tied = [m for m in direct_matches if _score(m) == top_score]

        if len(tied) > 1:
            titles = ", ".join(m["name"] for m in tied)
            return f"Found these in your collection: {titles}. Which one?"

        m = direct_matches[0]
        try:
            _mb_cfg = json.loads(
                Path("/Users/davidallison/projects/personal/MenuBuilder/config.json").read_text()
            )
            _base = _mb_cfg.get("github_pages_base_url", "")
            _url = f"{_base}/{Path(m['filename']).stem}" if _base else ""
        except Exception:
            _url = ""
        if _url:
            return f"{m['name']}\n{_url}"
        # No URL available — fall back to recipe text
        text = extract_recipe_text(RECIPES_DIR / m["filename"])
        if text:
            return _append_recipe_notes(text, m["name"])

    # Fall back to search_local_collection (includes URLs, active recipes only)
    local_results = _search_local_collection_safe(name)
    if local_results:
        if len(local_results) > 1:
            titles = ", ".join(r["title"] for r in local_results)
            return f"Found multiple matches: {titles}. Which one?"
        r = local_results[0]
        title = r.get("title", name)
        url = r.get("url", "")
        matches = find_all_recipe_matches(title)
        if matches:
            text = extract_recipe_text(RECIPES_DIR / matches[0]["filename"])
            if text:
                text = _append_recipe_notes(text, title)
                hint = "Dropbox link if user wants full recipe" if "dropbox.com" in url else "Full recipe"
                suffix = f"\n\n[{hint}: {url}]" if url else ""
                return f"{text}{suffix}"
        if url:
            return f"{title}\n{url}"

    # Not found locally — search externally
    if handle:
        queue_outbox({"handle": handle, "text": "Nothing in the local collection — searching online, this takes about a minute..."})
        drain_outbox()
    try:
        results = _recipe_run_agent(name)
        if results:
            lines = [f"Found {len(results)} recipe(s) online:"]
            for r in results[:3]:
                title = r.get("title", "Unknown")
                url = r.get("url", "")
                source = r.get("source", "")
                if url:
                    lines.append(f"- {title} ({source}): {url}" if source else f"- {title}: {url}")
            return "\n".join(lines)
    except Exception as e:
        import traceback
        log.error(f"run_agent error: {e}\n{traceback.format_exc()}")
    return f"No recipe found matching '{name}'."


def _tool_get_schedule(person: str, event_type: str = "any") -> str:
    schedule = _load_schedule()
    today = date.today()
    results = []

    if event_type in ("game", "any"):
        for date_str in sorted(schedule.get("weekly_overrides", {}).keys()):
            event_date = date.fromisoformat(date_str)
            if event_date < today:
                continue
            for entry in schedule["weekly_overrides"][date_str]:
                if entry.get("person") != person:
                    continue
                note = entry.get("note", "")
                if any(w in note.lower() for w in ("game", "match", "tournament", "cup")):
                    results.append(("game", event_date, note))

    if event_type in ("practice", "any"):
        for day_name, entries in schedule.get("standing", {}).items():
            for entry in entries:
                if entry.get("person") != person:
                    continue
                next_date = _next_occurrence(day_name, today)
                if not _biweekly_active(entry, next_date):
                    next_date += timedelta(weeks=2)
                activity = entry.get("activity", "")
                start = _format_time(entry.get("start", ""))
                end = _format_time(entry.get("end", ""))
                location = entry.get("note", "").split(" — ")[0] if entry.get("note") else ""
                desc = f"{activity}, {start}–{end}"
                if location:
                    desc += f" ({location})"
                results.append(("practice", next_date, desc))

    if not results:
        what = event_type if event_type != "any" else "event"
        return f"No upcoming {what} found for {person}."

    results.sort(key=lambda x: x[1])
    lines = []
    for kind, event_date, desc in results[:3]:
        day_str = event_date.strftime("%A, %B %-d")
        lines.append(f"{kind.title()}: {day_str} — {desc}")
    return "\n".join(lines)


# Words that say nothing about which dish it is — "with" alone matched most of the collection
_SIMILARITY_FILLER = {
    "with", "and", "the", "for", "recipe", "easy", "quick", "best", "simple",
    "homemade", "style", "from", "into", "our", "your",
}


def _name_words(text: str) -> set:
    """Distinct meaningful words in a recipe name, slug or filename."""
    return {w for w in re.findall(r"[a-z]+", text.lower())
            if len(w) > 2 and w not in _SIMILARITY_FILLER}


def _names_similar(a: set, b: set) -> bool:
    """At least 2 shared words, making up at least half of both names' words."""
    shared = a & b
    return len(shared) >= 2 and len(shared) / len(a | b) >= 0.5


def _norm_url(u: str) -> str:
    return re.sub(r"^https?://(www\.)?", "", u.strip().lower()).rstrip("/")


def _tool_check_recipe_similarity(content: str) -> str:
    results = []

    url_match = re.search(r"https?://\S+", content)
    url = url_match.group().rstrip(".,)") if url_match else None
    slug = re.sub(r"^\d+[-_]?", "", url.rstrip("/").split("/")[-1]) if url else ""
    search_term = slug.replace("-", " ").replace("_", " ") if url else content
    search_words = _name_words(search_term)

    if IDEAS_DIR.exists():
        # 1. Exact URL match in ideas list
        if url:
            for f in IDEAS_DIR.iterdir():
                if f.suffix == ".txt" and url in f.read_text():
                    results.append(f"Already in ideas list: {f.name}")

        # 2. Name match against ideas list filenames
        for f in IDEAS_DIR.iterdir():
            if f.suffix != ".txt":
                continue
            if _names_similar(search_words, _name_words(f.stem)):
                if not any(f.name in r for r in results):
                    results.append(f"Similar idea already saved: {f.name}")

    # 3. Match against all JSON entries (active, idea, any status):
    # same link, then same name, then similar name
    try:
        meta_data = json.loads(METADATA_FILE.read_text()).get("recipes", {})
    except Exception:
        meta_data = {}
    json_matches = []
    target_url = _norm_url(url) if url else ""
    search_key = " ".join(re.findall(r"[a-z0-9]+", search_term.lower()))
    for name, meta in meta_data.items():
        if not isinstance(meta, dict):
            continue
        if target_url and any(_norm_url(str(meta.get(k) or "")) == target_url
                              for k in ("url", "source_url")):
            json_matches = [name]
            break
        if " ".join(re.findall(r"[a-z0-9]+", name.lower())) == search_key:
            json_matches = [name]
            break
        if _names_similar(search_words, _name_words(name)):
            json_matches.append(name)
    for name in json_matches[:4]:
        meta = meta_data.get(name, {})
        status = meta.get("status", "active")
        cuisine = meta.get("cuisine", "")
        method = meta.get("cooking_method", "")
        # A malformed entry can hold a list here; join it rather than crash
        cuisine = ", ".join(map(str, cuisine)) if isinstance(cuisine, list) else str(cuisine or "")
        method = ", ".join(map(str, method)) if isinstance(method, list) else str(method or "")
        ingredients = meta.get("ingredients", [])
        key_ingr = ", ".join(i["name"] for i in ingredients[:4]) if ingredients else ""
        detail = " | ".join(filter(None, [status, cuisine, method, key_ingr]))
        results.append(f"Already in collection: {name}" + (f" ({detail})" if detail else ""))

    if not results:
        return "No duplicates or similar recipes found."
    return "\n".join(results)


def _tool_save_recipe_idea(content: str) -> str:
    import re
    if re.match(r'https?://', content.strip()):
        result = _call_menubuilder_tool("process_recipe_url", url=content.strip())
        status = result.get("status")
        if status == "added":
            return f"Added '{result['recipe']}' to the collection. It's ready to use."
        elif status == "exists":
            return f"'{result['recipe']}' is already in the collection — that's the same link."
        elif status == "similar_exists":
            return f"Already have something similar: \"{result['recipe']}\" ({result.get('match_score', 0):.0%} match). Use that one, or confirm to add this new variety?"
        else:
            return "Couldn't fetch that recipe. Can you paste the content?"
    return "Saved to the ideas list." if _save_idea(content) else "Couldn't save that one."


def _tool_update_meal_plan(instruction: str, confirmed: bool = False) -> str:
    result = _update_plan(instruction, confirmed=confirmed)
    if result is None:
        return "Couldn't parse that — try 'change Thursday to chicken tacos'."
    if result.get("status") == "needs_confirmation":
        # MenuBuilder never applies a typed name until the user picks one
        return (
            f"needs_confirmation: {result.get('message') or 'Did you mean ' + repr(result['suggested']) + '?'}\n"
            "Send that to the user word for word. After they pick, call update_meal_plan again "
            "with the exact recipe name and confirmed=true."
        )
    if result.get("success"):
        return f"Updated: {result['title']}"
    return f"Couldn't update: {result.get('error', 'unknown error')}"


_MENU_BUILD_IN_PROGRESS = "A menu build is already in progress — just keep texting."


def _tool_start_menu_workflow(config: dict) -> str:
    # Imported here — module-level would cycle (menu_workflow imports from tools)
    from agents import menu_workflow
    session = menu_workflow._load_session()
    if session.get("state") in menu_workflow.LOCAL_STATES:
        return _MENU_BUILD_IN_PROGRESS
    wf = _call_menubuilder_tool("get_workflow_state")
    if isinstance(wf, dict) and wf.get("state") in menu_workflow.ACTIVE_BRIDGE_STATES:
        return _MENU_BUILD_IN_PROGRESS
    return menu_workflow.handle_start(config)


def _tool_log_feedback(recipe: str, feedback: str, sentiment: str, handle: str) -> str:
    from datetime import datetime, timedelta
    queue_file = COOKING_STATE_BASE / "feedback_queue.json"
    handle_map = _load_handle_to_name()
    entry = {
        "timestamp": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
        "handle": handle,
        "person": handle_map.get(handle, "Someone"),
        "recipe": recipe,
        "feedback": feedback,
        "sentiment": sentiment,
    }
    try:
        existing = json.loads(queue_file.read_text()) if queue_file.exists() else []
        cutoff = datetime.now() - timedelta(minutes=30)
        for e in existing:
            if e.get("recipe") == recipe and e.get("handle") == handle:
                try:
                    if datetime.fromisoformat(e["timestamp"]) >= cutoff:
                        log.info(f"Duplicate feedback suppressed: {recipe} from {handle}")
                        return "Feedback logged."
                except (KeyError, ValueError):
                    pass
        existing.append(entry)
        queue_file.write_text(json.dumps(existing, indent=2))
        return "Feedback logged."
    except Exception as e:
        log.error(f"feedback queue write failed: {e}", exc_info=True)
        return "Couldn't save feedback."


def _tool_log_preference(preference: str, handle: str) -> str:
    return "Preference noted." if save_preference(preference, handle) else "Couldn't save that."


def _tool_add_schedule_event(inputs: dict) -> str:
    from agents.schedule_agent import _load_schedule_path
    schedule_file = _load_schedule_path()
    try:
        data = json.loads(schedule_file.read_text())
    except Exception as e:
        return f"Couldn't read schedule: {e}"

    person = inputs["person"]
    description = inputs["description"]
    affects_dinner = inputs.get("affects_dinner", False)
    date_str = inputs.get("date")
    day_of_week = inputs.get("day_of_week")

    if date_str:
        # One-time event → weekly_overrides
        overrides = data.setdefault("weekly_overrides", {})
        existing = [e for e in overrides.get(date_str, []) if e.get("person") == person]
        if existing:
            existing_notes = "; ".join(e.get("note", "") for e in existing)
            new_times = set(re.findall(r'\d{1,2}:\d{2}', description))
            existing_times = set(re.findall(r'\d{1,2}:\d{2}', existing_notes))
            if new_times & existing_times:
                return f"Already have '{existing_notes}' for {person} on {date_str}. Not added."
        overrides.setdefault(date_str, []).append({
            "person": person,
            "note": description,
            "affects_dinner": affects_dinner,
        })
        label = date_str
    elif day_of_week:
        # Recurring event → standing
        standing = data.setdefault("standing", {})
        entry = {
            "person": person,
            "activity": inputs.get("activity", description),
            "affects_dinner": affects_dinner,
        }
        if inputs.get("start_time"):
            entry["start"] = inputs["start_time"]
        if inputs.get("end_time"):
            entry["end"] = inputs["end_time"]
        if description != inputs.get("activity"):
            entry["note"] = description
        standing.setdefault(day_of_week, []).append(entry)
        label = f"every {day_of_week}"
    else:
        return "Need either a date or a day_of_week to add an event."

    data["last_updated"] = time.strftime("%Y-%m-%d")
    try:
        schedule_file.write_text(json.dumps(data, indent=2))
        return f"Added {person}'s event on {label}."
    except Exception as e:
        return f"Couldn't save schedule: {e}"


def _tool_update_inventory(item: str, section: str) -> str:
    """Add an item to inventory.json."""
    try:
        data = json.loads(INVENTORY_FILE.read_text()) if INVENTORY_FILE.exists() else {"last_updated": "", "items": []}
    except Exception as e:
        return f"Couldn't read inventory: {e}"

    # Map section enum values to JSON category names
    SECTION_TO_CATEGORY = {
        "Frozen - Chicken": "Proteins",
        "Frozen - Pork": "Proteins",
        "Frozen - Beef": "Proteins",
        "Frozen Meals": "Frozen Meals",
        "Vegetables/Produce": "Produce",
        "Pantry Staples": "Pantry",
        "Dairy": "Dairy",
        "Other": "Other",
    }
    category = SECTION_TO_CATEGORY.get(section, "Other")

    # Parse "6 Costco chicken breast packages" → name + quantity
    import re
    m = re.match(r'^(\d+(?:\.\d+)?)\s+(.+)$', item.strip())
    if m:
        qty = float(m.group(1))
        name = m.group(2).strip()
    else:
        qty = 1.0
        name = item.strip()

    # Check if item already exists (case-insensitive)
    existing = {entry["name"].lower(): entry for entry in data["items"]}
    key = name.lower()
    if key in existing:
        existing[key]["quantity"] = round(existing[key].get("quantity", 0) + qty, 3)
    else:
        data["items"].append({
            "name": name,
            "quantity": qty,
            "unit": "ea",
            "category": category,
            "subcategory": "",
            "date_added": date.today().isoformat(),
        })

    data["last_updated"] = date.today().isoformat()
    try:
        INVENTORY_FILE.write_text(json.dumps(data, indent=2))
        return f"Added to {category}: {item}"
    except Exception as e:
        return f"Couldn't save inventory: {e}"


def _tool_check_inventory(query: str) -> str:
    """Search inventory.json for items matching the query."""
    try:
        data = json.loads(INVENTORY_FILE.read_text()) if INVENTORY_FILE.exists() else {"items": []}
    except Exception as e:
        return f"Couldn't read inventory: {e}"

    items = [i for i in data.get("items", []) if i.get("quantity", 0) > 0]
    if not items:
        return "Inventory is empty."

    query_lower = query.lower().strip()
    query_words = [w for w in query_lower.split() if len(w) > 2]

    matches = []
    for item in items:
        name = item.get("name", "").lower()
        # Match if any query word appears in the item name
        if query_lower in name or any(w in name for w in query_words):
            qty = item.get("quantity", 0)
            unit = item.get("unit", "")
            qty_int = int(qty) if qty == int(qty) else qty
            qty_str = f"{qty_int} {unit}".strip() if unit not in ("ea", "") else str(qty_int)
            matches.append(f"{item['name']} ({qty_str})")

    if not matches:
        return f"No {query} in the inventory."
    if len(matches) == 1:
        return f"Yes — {matches[0]}."
    return "Yes:\n" + "\n".join(f"- {m}" for m in matches)


def _partner_name(config: Optional[dict] = None) -> str:
    """Menu partner's first name from config, so it never appears in committed code."""
    if config is None:
        import yaml
        config = yaml.safe_load((Path(__file__).parent / "config/settings.yaml").read_text())
    sec = config.get("security", {})
    return sec.get("handle_to_person", {}).get(sec.get("partner_handle", ""), "your partner")


def _notify_parents_individual(kid_handle: str, kid_name: str, meal: str, food_ok, food_reason: str, day_label: str, config: dict) -> None:
    sec = config.get("security", {})
    parent_handles = [h for h in [sec.get("menu_admin"), sec.get("partner_handle")] if h]

    if food_ok is True:
        msg = (
            f"{kid_name} wants to bring a friend to dinner on {day_label} ({meal}). "
            f"Schedule's clear and there's plenty of food. Reply yes or no and I'll pass it on!"
        )
    elif food_ok == "tight":
        msg = (
            f"{kid_name} wants to bring a friend to dinner on {day_label} ({meal}). "
            f"Schedule's clear but it {food_reason}. Reply yes or no and I'll pass it on!"
        )
    else:
        msg = (
            f"{kid_name} wants to bring a friend to dinner on {day_label} ({meal}). "
            f"Schedule's clear but I don't have serving info. Reply yes or no and I'll pass it on!"
        )

    for h in parent_handles:
        queue_outbox({"handle": h, "text": msg})

    import time as _time
    pending = json.loads(PENDING_FRIEND_FILE.read_text()) if PENDING_FRIEND_FILE.exists() else []
    pending = [p for p in pending if p.get("kid_handle") != kid_handle]
    pending.append({
        "kid_handle": kid_handle,
        "kid_name": kid_name,
        "meal": meal,
        "day": day_label,
        "asked_at": _time.strftime("%Y-%m-%dT%H:%M:%S"),
    })
    PENDING_FRIEND_FILE.write_text(json.dumps(pending))


def _tool_check_friend_dinner(handle: str, config: dict, date_str: Optional[str] = None) -> str:
    today = date.today()
    check_date = date.fromisoformat(date_str) if date_str else today
    day_name = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"][check_date.weekday()]
    day_label = "tonight" if check_date == today else day_name

    handle_map = config.get("security", {}).get("handle_to_person", {})
    kid_name = handle_map.get(handle, "One of the kids")

    schedule = _load_schedule()
    kids = {handle_map[h] for h in config.get("security", {}).get("kids", []) if h in handle_map}
    activities = []

    for entry in schedule.get("weekly_overrides", {}).get(check_date.isoformat(), []):
        if entry.get("person") in kids:
            activities.append(f"{entry['person']} has {entry.get('note', 'an activity')}")

    for entry in schedule.get("standing", {}).get(day_name, []):
        if entry.get("person") in kids:
            activities.append(f"{entry['person']} has {entry.get('activity', 'an activity')}")

    if activities:
        return json.dumps({"can_join": False, "reason": "busy_schedule", "activities": activities})

    meal_result = _find_in_meal_plan(day_name.lower() if check_date != today else "tonight")
    if not meal_result:
        return json.dumps({"can_join": False, "reason": "no_dinner_planned"})

    meal_name, _ = meal_result

    try:
        meta_data = json.loads(METADATA_FILE.read_text()).get("recipes", {})
    except Exception:
        meta_data = {}

    servings_str = ""
    meal_lower = meal_name.lower()
    for rname, meta in meta_data.items():
        if not isinstance(meta, dict):
            continue
        rname_lower = rname.lower()
        if rname_lower == meal_lower:
            servings_str = meta.get("servings", "")
            break
        words = [w for w in meal_lower.split() if len(w) > 3]
        if words and sum(1 for w in words if w in rname_lower) >= max(1, len(words) // 2):
            candidate = meta.get("servings", "")
            if candidate:
                servings_str = candidate
                break

    min_servings = _parse_min_servings(servings_str)
    if min_servings is None:
        food_ok = "unknown"
        food_reason = "no serving info"
    elif min_servings >= 5:
        food_ok = True
        food_reason = f"serves {servings_str}"
    else:
        food_ok = "tight"
        food_reason = f"only serves {servings_str}"

    _notify_parents_individual(handle, kid_name, meal_name, food_ok, food_reason, day_label, config)

    return json.dumps({
        "can_join": food_ok is True,
        "food_ok": food_ok,
        "meal": meal_name,
        "food_reason": food_reason,
        "day": day_label,
        "parents_notified": True,
    })


def _tool_relay_message(recipient: str, message: str, config: dict) -> str:
    name_to_handle = {v: k for k, v in config.get("security", {}).get("handle_to_person", {}).items()}
    handle = name_to_handle.get(recipient) or name_to_handle.get(recipient.title())
    if not handle:
        return f"Don't know a handle for '{recipient}' — check the name and try again."
    queue_outbox({"handle": handle, "text": message})
    return f"Sent to {recipient}."


def _tool_log_capability_gap(description: str, handle: str) -> str:
    gaps = json.loads(GAPS_FILE.read_text()) if GAPS_FILE.exists() else []
    gaps.append({
        "date": time.strftime("%Y-%m-%d"),
        "person": _load_handle_to_name().get(handle, "unknown"),
        "request": description,
        "reviewed": False,
    })
    GAPS_FILE.write_text(json.dumps(gaps, indent=2))
    return "Noted."


# The recipe question swap_meal last asked each person. Their next swap_meal
# naming one of the options is their answer, even if the model drops
# confirmed=true: three "Yes" replies each got the same question again (Nov 22).
_pending_swap_confirmation: dict = {}
SWAP_CONFIRM_TTL = 30 * 60


def _confirmation_question(result: dict) -> str:
    opts = [o for o in result.get("options", []) if o.get("recipe")]
    if len(opts) == 1:
        return f"Is this the right recipe? {opts[0]['recipe']} - {opts[0].get('url', '')}".strip(" -")
    if opts:
        lines = [f"{i}. {o['recipe']} - {o.get('url', '')}".strip(" -") for i, o in enumerate(opts, 1)]
        return "Which one did you mean?\n" + "\n".join(lines)
    # MenuBuilder appends instructions meant for the caller; keep only the question
    return result.get("detail", "Which recipe did you mean?").split(" Ask the user")[0].strip()


def _tool_swap_meal(day: str, outgoing: str, incoming: str,
                    incoming_content: Optional[dict] = None, confirmed: bool = False,
                    handle: str = "") -> str:
    import os
    pending = _pending_swap_confirmation.pop(handle, None) if handle else None
    if (not confirmed and pending and time.time() - pending["at"] < SWAP_CONFIRM_TTL
            and incoming.strip().lower() in pending["options"]):
        confirmed = True
    own = recipe_name_for_site_url(incoming) if incoming.startswith("http") else None
    if own:
        # A link to our own recipe site names the recipe exactly
        incoming, confirmed = own, True
    is_url = incoming.startswith("http")
    kwargs = {"day": day, "outgoing_recipe": outgoing, "confirmed": confirmed}
    if incoming_content:
        kwargs["incoming_content"] = incoming_content
    elif is_url:
        kwargs["incoming_url"] = incoming
    else:
        matches = find_all_recipe_matches(incoming)
        kwargs["incoming_name"] = matches[0]["name"] if len(matches) == 1 else incoming

    orig = os.environ.get("HOME")
    os.environ["HOME"] = _DAVID_HOME
    try:
        from meal_swap import execute_swap
        result = execute_swap(**kwargs)
    except Exception as e:
        log.error(f"execute_swap error: {e}", exc_info=True)
        return f"Swap failed: {e}"
    finally:
        if orig is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = orig

    if not result.get("success"):
        if result.get("message") == "fetch_failed":
            return (
                "fetch_failed: Couldn't fetch that recipe automatically. "
                "Ask the user to paste the full recipe content (title, cook time, servings, "
                "ingredients as a list, and instructions), then call swap_meal again with "
                "incoming_content set to {title, time, servings, ingredients: [str], instructions: [str]}."
            )
        if result.get("message") == "needs_confirmation":
            # Typed names are never trusted on their own — ask, then re-call confirmed.
            # The question is the first line; agent.py sends it and ends the turn.
            if handle:
                _pending_swap_confirmation[handle] = {
                    "at": time.time(),
                    "options": [o["recipe"].lower() for o in result.get("options", []) if o.get("recipe")],
                }
            return (
                f"needs_confirmation: {_confirmation_question(result)}\n"
                "Send that to the user word for word. After they pick, call swap_meal again with "
                "that exact recipe name as incoming and confirmed=true."
            )
        if result.get("message") == "already_planned":
            # Recipe is already on another night — reorder instead of duplicating
            return (
                f"already_planned: {result.get('detail', 'That recipe is already on another night.')} "
                "Offer to switch the two days with switch_days instead."
            )
        return f"Swap failed: {result.get('message', 'unknown error')}"

    return result.get("message", f"Swapped {outgoing} → {incoming} on {day}.")


def _tool_switch_days(day_a: str, day_b: str) -> str:
    import os
    orig = os.environ.get("HOME")
    os.environ["HOME"] = _DAVID_HOME
    try:
        from meal_swap import reorder_days
        result = reorder_days(day_a, day_b)
    except Exception as e:
        log.error(f"reorder_days error: {e}", exc_info=True)
        return f"Switch failed: {e}"
    finally:
        if orig is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = orig

    if not result.get("success"):
        return f"Switch failed: {result.get('message', 'unknown error')}"
    return result.get("message", f"Switched {day_a} and {day_b}.")


def _tool_get_prep_guide(mode: str = "auto") -> str:
    result = _call_menubuilder_tool("get_prep_guide", mode=mode)
    if "error" in result:
        log.error(f"get_prep_guide bridge error: {result['error']}")
        return "Sorry, couldn't fetch the prep guide right now."
    return result.get("prep_guide", "No prep guide available for this week.")


def _tool_send_partner_recipe_batch(config: dict) -> str:
    result = _call_menubuilder_tool("send_partner_recipe_batch")
    if "error" in result:
        if result["error"] == "queue_empty":
            handle = config["security"]["partner_handle"]
            trigger = _call_menubuilder_tool("refresh_partner_recipe_queue", notify_handle=handle)
            if trigger.get("status") == "started":
                return ("Idea queue is empty right now — kicking off a refresh. "
                        "I'll text a fresh batch over in a few minutes once it's ready.")
            if trigger.get("status") == "already_running":
                return "Idea queue is empty, and a refresh is already running — hang tight, a batch is on its way."
            return f"Idea queue is empty right now — nothing fresh to send {_partner_name(config)}."
        log.error(f"send_partner_recipe_batch bridge error: {result['error']}")
        return "something went wrong on my end"
    handle = config["security"]["partner_handle"]
    picks = result["picks"]
    queue_outbox({"handle": handle, "text": "5 new recipe ideas to look through when you get a sec:"})
    for p in picks:
        time_part = f" ({p['time']})" if p.get("time") else ""
        queue_outbox({"handle": handle, "text": f"{p['title']}{time_part}\n{p['url']}"})
    titles = ", ".join(p["title"] for p in picks)
    return f"Sent {_partner_name(config)} {len(picks)} new recipes to look through: {titles}."


def _tool_add_music_seed(query: str) -> str:
    import urllib.request
    import urllib.error
    try:
        req = urllib.request.Request(
            f"{MUSIC_API_BASE}/api/seed-from-text",
            data=json.dumps({"query": query}).encode(),
            headers={
                "x-admin-key": MUSIC_ADMIN_KEY,
                "Content-Type": "application/json",
                "User-Agent": "Keanu-SMS-Assistant/1.0",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        try:
            data = json.loads(e.read().decode())
        except Exception:
            log.error(f"add_music_seed request failed: HTTP {e.code}")
            return "something went wrong reaching the music dashboard"
    except Exception as e:
        log.error(f"add_music_seed request failed: {e}")
        return "something went wrong reaching the music dashboard"
    if not data.get("ok"):
        return f"Couldn't find an artist match for '{query}' — try a clearer name."
    return f"Seeded {data['artist']['name']} for this week's playlist."


def _tool_build_music_playlist() -> str:
    import urllib.request
    import urllib.error
    try:
        req = urllib.request.Request(
            f"{MUSIC_API_BASE}/api/build-playlist",
            data=b"{}",
            headers={
                "x-admin-key": MUSIC_ADMIN_KEY,
                "Content-Type": "application/json",
                "User-Agent": "Keanu-SMS-Assistant/1.0",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=45) as resp:
            data = json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        try:
            data = json.loads(e.read().decode())
        except Exception:
            log.error(f"build_music_playlist request failed: HTTP {e.code}")
            return "something went wrong reaching the music dashboard"
    except Exception as e:
        log.error(f"build_music_playlist request failed: {e}")
        return "something went wrong reaching the music dashboard"
    if not data.get("ok"):
        if data.get("error") == "no seeds yet":
            return "No seeds picked yet this week — add some first, then ask me to build the playlist."
        return "Couldn't build a playlist from this week's seeds — try again in a bit."
    return f"Built \"{data['playlist_name']}\" ({data['track_count']} tracks): {data['playlist_url']}"


def _tool_get_lunch_pick() -> str:
    result = _call_menubuilder_tool("get_lunch_pick")
    if "error" in result:
        log.error(f"get_lunch_pick bridge error: {result['error']}")
        return "something went wrong on my end"
    if result.get("status") == "none":
        return f"{_partner_name()} hasn't picked a lunch recipe for this week yet."
    name = result.get("name", "unknown")
    url = result.get("url", "")
    return f"{_partner_name()}'s lunch this week: {name}" + (f" — {url}" if url else "")


def _tool_set_lunch_pick(recipe_name: str) -> str:
    result = _call_menubuilder_tool("set_lunch_pick", recipe_name=recipe_name)
    if "error" in result:
        log.error(f"set_lunch_pick bridge error: {result['error']}")
        return "something went wrong on my end"
    return result.get("message", f"Lunch pick saved: {recipe_name}")


def _tool_add_to_menu_queue(title: str, day: str = "") -> str:
    result = _call_menubuilder_tool("add_to_menu_queue", title=title, day=day or "")
    err = result.get("error")
    if err == "not_found":
        cands = result.get("candidates") or []
        if cands:
            return "not_found: No exact match. Did they mean: " + "; ".join(cands) + "?"
        return f"not_found: '{title}' isn't in the collection. Add it first (e.g. from a URL), then queue it."
    if err == "not_active":
        return (f"Can't queue '{result.get('title', title)}': it's marked "
                f"{result.get('recipe_status', 'inactive')}, not an active recipe.")
    if err == "invalid_day":
        return f"'{result.get('day', day)}' isn't a day. Use Sun-Sat, or leave the day off."
    if err:
        log.error(f"add_to_menu_queue bridge error: {err}")
        return "something went wrong on my end"
    when = f" for {result['day']}" if result.get("day") else ""
    name = result.get("title", title)
    if result.get("status") == "already_queued":
        return f"'{name}' was already in the queue{when}."
    return f"Queued '{name}'{when}. It'll go on the next weekly menu."


def _tool_add_lunch_recipe_url(url: str, force_add: bool = False) -> str:
    result = _call_menubuilder_tool("add_lunch_recipe_url", url=url, force_add=bool(force_add))
    if "error" in result:
        log.error(f"add_lunch_recipe_url bridge error: {result['error']}")
        return "something went wrong on my end"
    recipe = result.get("recipe", "")
    link = result.get("url", "")
    if result.get("ok"):
        # Covers both a new add and an exact-link match (marked lunch_suitable)
        msg = result.get("message") or f"Added '{recipe}' as a lunch recipe."
        return msg + (f"\n{link}" if link else "")
    if result.get("status") == "similar_exists":
        return (
            f"similar_exists: Already have \"{recipe}\" ({result.get('match_score', 0):.0%} match)"
            + (f"\n{link}" if link else "")
            + "\nAsk her: use that one or add this as a new one? If new, call add_lunch_recipe_url "
            "again with force_add=true. If existing and she wants it this week, call set_lunch_pick; "
            "otherwise just acknowledge."
        )
    return (
        f"fetch_failed: {result.get('message') or 'unknown error'}. Nothing was saved. "
        "Tell her the site wouldn't give up the recipe and ask her to paste the ingredients and steps."
    )


def _tool_log_lunch_feedback(recipe: str, sentiment: str, note: str = "") -> str:
    result = _call_menubuilder_tool("log_lunch_feedback", recipe=recipe, sentiment=sentiment, note=note)
    if "error" in result:
        log.error(f"log_lunch_feedback bridge error: {result['error']}")
        return "something went wrong on my end"
    times = result.get("times_eaten_lunch", "?")
    return f"Logged lunch feedback for {recipe} ({sentiment}). Times eaten: {times}"


def execute_tool(name: str, inputs: dict, handle: str, config: dict) -> str:
    try:
        if name == "get_meal_plan":
            return _tool_get_meal_plan()
        if name == "get_recipe":
            return _tool_get_recipe(inputs["name"], handle, effort=inputs.get("effort"))
        if name == "get_schedule":
            return _tool_get_schedule(inputs["person"], inputs.get("event_type", "any"))
        if name == "add_schedule_event":
            return _tool_add_schedule_event(inputs)
        if name == "check_recipe_similarity":
            return _tool_check_recipe_similarity(inputs["content"])
        if name == "save_recipe_idea":
            return _tool_save_recipe_idea(inputs["content"])
        if name == "update_meal_plan":
            return _tool_update_meal_plan(inputs["instruction"], bool(inputs.get("confirmed")))
        if name == "log_feedback":
            return _tool_log_feedback(inputs["recipe"], inputs["feedback"], inputs["sentiment"], handle)
        if name == "log_preference":
            return _tool_log_preference(inputs["preference"], handle)
        if name == "update_inventory":
            return _tool_update_inventory(inputs["item"], inputs["section"])
        if name == "log_capability_gap":
            return _tool_log_capability_gap(inputs["description"], handle)
        if name == "check_friend_dinner":
            return _tool_check_friend_dinner(handle, config, inputs.get("date"))
        if name == "relay_message":
            return _tool_relay_message(inputs["recipient"], inputs["message"], config)
        if name == "swap_meal":
            return _tool_swap_meal(inputs["day"], inputs["outgoing"], inputs["incoming"],
                                   inputs.get("incoming_content"), bool(inputs.get("confirmed")),
                                   handle=handle)
        if name == "switch_days":
            return _tool_switch_days(inputs["day_a"], inputs["day_b"])
        if name == "add_to_menu_queue":
            return _tool_add_to_menu_queue(inputs["title"], inputs.get("day", ""))
        if name == "get_prep_guide":
            return _tool_get_prep_guide(inputs.get("mode", "auto"))
        if name == "check_inventory":
            return _tool_check_inventory(inputs["query"])
        if name == "get_lunch_pick":
            return _tool_get_lunch_pick()
        if name == "set_lunch_pick":
            return _tool_set_lunch_pick(inputs["recipe_name"])
        if name == "start_menu_workflow":
            return _tool_start_menu_workflow(config)
        if name == "send_partner_recipe_batch":
            return _tool_send_partner_recipe_batch(config)
        if name == "add_lunch_recipe_url":
            return _tool_add_lunch_recipe_url(inputs["url"], inputs.get("force_add", False))
        if name == "log_lunch_feedback":
            return _tool_log_lunch_feedback(inputs["recipe"], inputs["sentiment"], inputs.get("note", ""))
        if name == "add_music_seed":
            return _tool_add_music_seed(inputs["query"])
        if name == "build_music_playlist":
            return _tool_build_music_playlist()
        if name == "process_recipe_url":
            result = _call_menubuilder_tool("process_recipe_url",
                                            url=inputs["url"],
                                            force_add=inputs.get("force_add", False))
            status = result.get("status")
            if status == "added":
                return f"Added '{result['recipe']}' to the collection. It's ready to use."
            elif status == "exists":
                return f"'{result['recipe']}' is already in the collection — that's the same link."
            elif status == "similar_exists":
                return (f"Similar recipe already exists: \"{result['recipe']}\" "
                        f"({result.get('match_score', 0):.0%} match). "
                        "Confirm to add the new variety anyway.")
            return f"Couldn't fetch that recipe: {result.get('error', 'unknown error')}"
        if name == "process_recipe_image":
            pending = _pending_image_recipe.get(handle, {})
            image_b64 = inputs.get("image_b64", "")
            if not image_b64 and pending.get("image_path"):
                image_b64 = base64.standard_b64encode(
                    Path(pending["image_path"]).read_bytes()
                ).decode("utf-8")
            result = _call_menubuilder_tool("process_recipe_image",
                                            image_b64=image_b64,
                                            mime_type=inputs.get("mime_type", pending.get("mime", "image/jpeg")),
                                            source_note=inputs.get("source_note", pending.get("caption", "")),
                                            force_add=inputs.get("force_add", False))
            if result.get("status") == "added":
                _pending_image_recipe.pop(handle, None)
                return f"Added '{result['recipe']}' ({result.get('health', '')}) to the collection."
            return f"Couldn't add it: {result.get('error', 'unknown')}"
        elif name == "set_recipe_image":
            pending = _pending_image_recipe.get(handle, {})
            image_b64 = inputs.get("image_b64", "")
            if not image_b64 and pending.get("image_path"):
                image_b64 = base64.standard_b64encode(
                    Path(pending["image_path"]).read_bytes()
                ).decode("utf-8")
            result = _call_menubuilder_tool("set_recipe_image",
                                            recipe_name=inputs["recipe_name"],
                                            image_b64=image_b64,
                                            mime_type=inputs.get("mime_type", "image/jpeg"))
            if result.get("status") == "updated":
                return f"Got it — saved your photo as the image for {result['recipe']}."
            elif result.get("status") == "ambiguous":
                candidates = result.get("candidates", [])
                return f"Not sure which recipe — did you mean: {', '.join(candidates)}? Try 'photo of [exact name]'."
            elif result.get("status") == "not_found":
                return f"Couldn't find a recipe called '{inputs['recipe_name']}'. Check the name and try again."
            return f"Something went wrong: {result.get('error', 'unknown')}"
        return f"Unknown tool: {name}"
    except Exception as e:
        log.error(f"Tool error ({name}): {e}")
        return f"Tool error: {e}"
