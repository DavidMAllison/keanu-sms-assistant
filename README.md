# Keanu — iMessage Family Assistant

Keanu is an iMessage bot that answers family questions about dinner, weekly schedules, recipes, and more. It runs 24/7 on a dedicated Mac account and responds via a shared Apple ID.

The key design goal: every family member uses the device they already have. No app to install, no account to create, no new tool to learn — just iMessage.

## What it does

- **Meal planning** — what's for dinner, ingredients, recipe details
- **Schedule** — upcoming soccer games, practices, events pulled from a calendar
- **Recipes** — searches local collection first (all statuses, scored by keyword match); falls back to online search (Rick Bayless, Pati Jinich, Smitten Kitchen, Serious Eats, and more) when nothing is found locally; returns GitHub Pages URL for collection hits; appends any standing family notes/feedback for the recipe (via MenuBuilder's `get_recipe_notes`)
- **Fun** — jokes, riddles, trivia (kid-safe mode for younger family members)
- **Group chat games** — add Keanu to a group text that includes at least one family member. A family member starts a game, players reply "in" (or "in" plus a nickname for that game, like "in Sam"; friends need one or show up as "Player N"), and "keanu go" begins; mentioning Keanu while it waits shows who's in. **Story Chain** ("@keanu story", 2+ players): everyone adds one sentence in turn while Keanu writes the opening and the ending. **Imposter** ("@keanu imposter", 3+ players): Keanu privately texts every player the secret word except the imposter, who only gets the category; two rounds of clues, then everyone votes, and a caught imposter gets one guess at the word ("keanu reveal" tallies early). Private texts go only to that game's players, only at the start, and the game is cancelled if one fails; the word and the imposter are never logged. **Balderdash** ("@keanu balderdash" or "fake definitions", 3+ players, 3 rounds): Keanu posts a strange real word and privately asks each player for a fake definition; players text it back 1:1, then everyone votes by number in the group (+2 for finding the real one, +1 to a writer per vote their fake gets; "keanu reveal" moves on without stragglers). **Emoji Guess** ("@keanu emoji", no lobby, 5 rounds): Keanu posts a movie or book as emojis and the first right answer scores; wrong guesses get no reply; "keanu hint" / "keanu skip". **Hangman** ("@keanu hangman", no lobby): one shared word, anyone texts a letter or "guess <word>", 6 lives; one person can play it alone. In no-lobby games friends can say "in Sam" to show up by name. "keanu skip" / "keanu stop" control a game; "keanu who's next?" gives the turn. Games are saved per chat in `game_state/` and survive restarts; a game expires after 24 hours idle (30 minutes if it was never started) and Keanu posts what happened when it does. In a group where everyone is family, any message mentioning Keanu gets a normal agent answer posted in the group (its own history, separate from each person's 1:1; no menu-build start from a group). With a friend in the chat it's games only: a mention gets a short "I can only run games here" reply, and friends never reach the agent
- **Feedback** — logs family reactions to meals for future planning
- **Proactive messages** — holiday morning messages, trash reminders, game-day good-luck texts
- **Relay** — admin can ask Keanu to forward a message to another family member
- **Grocery receipts** — send a photo of a receipt and Keanu parses it into the shopping inventory
- **Recipe ideas from photos** — caption a recipe photo with "save this as an idea" and Keanu drops the raw image into the recipe ideas inbox for later review
- **Duplicate check before saving an idea** — `check_recipe_similarity` matches a link against each recipe's saved `url`/`source_url`, then the same name (ignoring case and punctuation), then a similar name: at least 2 shared words, ignoring filler like "with" or "quick", making up at least half of both names' words
- **Study-guide quizzes** — send a photo of a study guide, worksheet, or practice test (caption keyword like "quiz" or "practice test" skips confirmation; otherwise Haiku vision detects it and asks first) and Keanu generates a practice quiz with an answer key
- **Image vision** — reads images sent via iMessage (HEIC auto-converted to JPEG)
- **Sunday menu trigger** — the polling loop fires the weekly menu workflow on the first poll after 9 AM Sunday (no launchd dependency — if the Mac was asleep at 9:00 it fires as soon as Keanu is back up). An 8:30 AM pre-flight checks API credits, the MenuBuilder bridge, shared-file writability, and the tool contract; it texts the admin only on failure — success is log-only. The trigger stands down for the day when a build is already in flight, when MenuBuilder reports the coming week `complete`, or when MenuBuilder refuses the start because the week already has a plan file (e.g. it was built from the MenuBuilder terminal)
- **Partner's weekly lunch** — Saturday 10 AM launchd job sends the menu partner 3 lunch suggestions; she replies to pick one; 6 PM nudge if no pick by then; Keanu handles pick and feedback via `set_lunch_pick` and `log_lunch_feedback` (bridge to MenuBuilder); if she replies with a recipe link, `add_lunch_recipe_url` runs MenuBuilder's full recipe intake and tags it as a lunch recipe (asks use-existing-or-new on a lookalike, asks her to paste the recipe if the site won't give it up)
- **URL-based meal swaps** — the menu partner (or David) can send a recipe URL during menu signoff to add a new recipe and schedule it for a specific day; Keanu checks for similar existing recipes and asks which to use if a close match is found. In the planning chat, David's recipe links go through the `add_recipe_url` menu tool (MenuBuilder's `process_recipe_url`) — a URL is never turned into a guessed name for `swap_meal`
- **Post-finalize swaps** — once the plan is final, swaps go through MenuBuilder's `meal_swap.execute_swap` (`swap_meal` tool) so the plan, shopping list and calendar update together; to put two already-planned dinners on each other's nights, the `switch_days` tool wraps `meal_swap.reorder_days` (no decline cooldown or "skipped" feedback). If a swap's recipe is already on another night, Keanu offers the switch instead. Both import MenuBuilder in-process, so a Keanu restart is needed to pick up MenuBuilder changes
- **Typed recipe names are always confirmed** — a recipe name someone types is never applied on its own; only an exact link is trusted. `swap_meal` (planning and post-finalize) and `update_meal_plan` first get MenuBuilder's `needs_confirmation` question ("Is this the right recipe? X - url" or a numbered list of up to 3), Keanu relays it word for word, and the change happens only on a re-call with the chosen exact name and `confirmed=true`. In the planning chat a reply of "1"/"2"/"3", an option's name, or "yes" (the suggested one) picks the recipe. Names MenuBuilder derived from the partner's links are passed as already confirmed. A link that exactly matches a recipe's source comes back as `exists` and is used directly. A link to our own recipe site (MenuBuilder's `github_pages_base_url`) is mapped back to its collection recipe by filename and swapped in as confirmed, with no fetch. Keanu ends its turn on the question itself (no further tool calls or model text), so it can't answer its own question; any "Couldn't…" failure from earlier in that turn is sent with it. In the planning chat a reply that isn't a pick or a whole-word "yes" goes back to the agent instead of a canned reply, and handled picks are kept in the conversation. In the regular chat, the next `swap_meal` from the same person naming one of the options counts as confirmed (30 minutes). **Eating-out nights**: `swap_meal` with "Going Out to Eat" (or similar) as the recipe is sent to MenuBuilder as reason "eating out" with no replacement, which is how MenuBuilder blanks a day
- **Recipe links in menu texts** — before the plan is finalized, every recipe name shown during the build is followed by its URL on the next line (multi-recipe days get one URL per recipe); after finalize, MenuBuilder sends a single "Plan ready!" text with the review-site link to David and the menu partner — Keanu no longer sends a separate "Plan ready" message of its own
- **No handles in logs** — a logging filter installed at startup writes family members' handles to `keanu.log` as their names and masks any other phone number or email; capability gaps record the person's name, not their handle
- **Partner reply-capture gating** — while a menu approval is pending, Keanu classifies her reply (via MenuBuilder's reply classifier) before treating it as her answer; only approval/swap/eating-out replies consume the pending state — anything else (an unrelated message, a bridge failure) falls through to the normal agent instead of silently eating her real reply. A captured reply sends one outcome text to David ("asked for a change… re-sent to her" or "approved the menu"); she gets the re-sent menu or "Plan ready!", and "Thanks! Passed it on to David." only when Keanu didn't act on it itself. While her signoff is still pending, any text of hers that wasn't read as her answer is forwarded to David; nothing else of hers is forwarded
- **Meals not made last week** — feedback like "didn't make it" comes back from MenuBuilder as `not_cooked_meals` (put on a short cooldown there); the generated plan ends with "Not made last week: X. Want it on a night this week?" and the `carry_over_meal` menu tool swaps it onto the night David names (only names from that list, passed as confirmed)
- **Skipped-meal wording** — before last week's feedback goes to MenuBuilder, skip phrasing like "not made", "skipped" or "never got to it" is rewritten to "didn't make it (...)", the phrase MenuBuilder reads as not cooked; other wording logs the meal as cooked
- **No recipe on two nights** — during the menu build, `swap_meal` refuses a recipe that is already on another night (also on the "Is this the right recipe?" replay) and asks whether to move it; `allow_duplicate=true` only after David says he wants it twice
- **Menu queue** — idea submitters can text "add it to the queue" or "queue X for Wednesday"; the `add_to_menu_queue` tool calls MenuBuilder's tool of the same name (exact title match, optional Sun-Sat day). A near miss returns up to 3 candidates to confirm; Keanu never picks one itself
- **Menu workflow cancel confirmation** — cancel intent ("stop", "never mind", "already planned", etc.) during any menu-build state prompts for a yes/no confirmation before cancelling, so an offhand remark doesn't nuke real progress; "no" resumes exactly where the session left off
- **Partner recipe batch send** — idea submitters can ask Keanu to send the menu partner 5 fresh recipe candidates from the idea queue to review; kicks off a queue refresh automatically if the queue is empty
- **Music playlist seeding** — admin can text a song or artist to seed the week's Spotify discovery playlist, or ask Keanu to build the playlist on demand instead of waiting for the scheduled build

## How it works

A Python server polls `chat.db` (iMessage's local SQLite database) every 3 seconds for new messages. Incoming messages are handled by a Claude agent via tool use — Claude decides which tools to call based on the message, rather than keyword routing.

```
iMessage → chat.db → server.py → agent.py → Claude API (tool use) → tools.py → AppleScript → iMessage
```

Outbound proactive messages go through the **outbox spool**: any process queues a message by dropping one JSON file into `/Users/Shared/cooking-state/outbox/` (see `tools.queue_outbox`), and the main loop drains the directory every poll. Unparseable entries are quarantined to `.bad/` instead of wedging the drain.

**Split-message coalescing** — iMessage often delivers "Let's add this recipe:" and its link as separate messages. The poll loop (`coalesce_messages` in `server.py`) merges a sender's back-to-back messages into one turn and waits until they've been quiet for 4s — or 15s after a lead-in (ends in ":" or announces a recipe with no link) — before replying. A photo is merged only after a lead-in; tapbacks and different senders never merge.

**Group chats** — `poll_new_messages` returns each message's `chat_guid` and flags groups by `chat.style = 43` (macOS 26 group identifiers no longer start with `chat`). Group messages never take the 1:1 path: `handle_group_message` answers only when the chat includes an allowed handle and replies into the group via `send_imessage_chat` (`send ... to chat id`). Games (`group_games.py`) come first; otherwise a Keanu mention goes to `get_reply` with `history_key="chat:<guid>"` only when every participant is an allowed handle, and gets a games-only reply when anyone else is in the chat. Coalescing only merges messages from the same sender in the same chat. Balderdash definitions arrive as 1:1 texts: before the allowed-handle check, `group_games.handle_private_game_message` claims a text only from a player of a Balderdash game that is still waiting on their definition, stores it (150 chars max), and never passes it to the agent; anything else falls through to normal routing or rejection.

**Reading chat.db** — since macOS Ventura some messages leave `message.text` NULL and store their content only in `attributedBody`; `poll_new_messages` decodes it in that case (logged as `[from attributedBody]`). Tapbacks and emoji reactions are excluded in SQL via `associated_message_type = 0`, with `is_tapback`'s text-prefix check kept as a fallback.

## Admin keywords

Texts from the menu admin that route to fixed handlers instead of the agent:

- **`start menu`** — kick off the weekly menu workflow by hand (it also fires automatically on Sunday; the workflow refuses to double-start if a build is already active)
- **`menu status`** — one-glance workflow status: local session state, bridge state, last Sunday trigger date, last pre-flight date, and the week being planned. Works mid-workflow.
- **`replan`** (or `replan for July 6`) — rebuild a week that's already planned; `start menu` on a planned week replies "This week's already planned" and changes nothing
- **`recycle koala`** — reset a stuck menu session back to normal chat. A session left over from a different week than MenuBuilder's is also discarded automatically

The agent also has an admin-only `start_menu_workflow` tool, so asking Keanu conversationally to "plan the menu" starts the real workflow instead of improvised meal planning.

## Mac setup

Keanu requires two Mac user accounts:

- **Your main account** — where you edit code and manage config
- **A bot account** — runs the server 24/7, has iMessage logged in as the bot's Apple ID

The code lives in `/Users/Shared/sms-assistant/` so both accounts can read and write it without any deploy step.

### Prerequisites

- macOS with iMessage
- A dedicated Apple ID for the bot (e.g. `mybot@icloud.com`) logged into iMessage on the bot account
- Python 3.9 (macOS Command Line Tools default — `python3 --version` should show 3.9.x).
  sms-assistant intentionally runs on the CLT Python; MenuBuilder and GroceryAgent each
  run in their own newer venv (3.12) and are called via subprocess bridges
  (`menubuilder_bridge.py`, `groceryagent_bridge.py`) rather than imported directly —
  see those files for why. Don't "fix" this by installing Python 3.11 on the bot
  account; it won't be used unless `start.sh` is also repointed to it.
- An [Anthropic API key](https://console.anthropic.com/)

### Installation

1. Clone the repo into `/Users/Shared/sms-assistant/`

2. Install dependencies (run as the bot account):
   ```bash
   pip3 install -r requirements.txt
   python3 -m playwright install chromium
   ```

3. Copy and fill in config:
   ```bash
   cp config/settings.yaml.example config/settings.yaml
   cp system_prompts/family.txt.example system_prompts/family.txt
   cp .env.example .env
   ```
   Edit `config/settings.yaml` with your family's phone numbers and paths.  
   Edit `system_prompts/family.txt` with your family's names and roles (gitignored, so names never reach the repo).  
   Edit `.env` with your Anthropic API key.

4. Install the launchd service (run as the bot account) so Keanu starts on login and restarts automatically:
   ```bash
   cp com.keanu.sms-assistant.plist ~/Library/LaunchAgents/
   launchctl load ~/Library/LaunchAgents/com.keanu.sms-assistant.plist
   ```

### Restarting

Preferred — self-restart via the HTTP API, no password prompt (runs as the bot account):
```bash
curl -X POST http://localhost:5050/restart
```
launchd's `KeepAlive: true` restarts it automatically after the exit.

Fallback — from your main account (prompts for Mac password):
```bash
osascript -e 'do shell script "kill $(pgrep -u botaccount -f server.py)" with administrator privileges'
```

## Project structure

```
server.py                  # Main loop — polls chat.db, routes messages, sends replies; HTTP API on :5050 (/send, /start_menu_workflow)
agent.py                   # Conversation loop — Claude tool use, per-handle history
group_games.py             # Group chat games (shared lobby, Story Chain, Imposter, Balderdash; no-lobby Emoji Guess, Hangman) — chat-scoped, disk-persisted state in game_state/
tools.py                   # Tool definitions and implementations
trigger_menu.py            # Manual fallback — POSTs to /start_menu_workflow on Keanu's HTTP API (Sunday scheduling is handled in-loop now)
groceryagent_bridge.py     # Subprocess bridge to GroceryAgent receipt parser
kidquiz_bridge.py          # Subprocess bridge to KidQuiz practice-quiz generator
menubuilder_bridge.py      # Subprocess bridge to MenuBuilder MCP (Python 3.9→3.12)
agents/
  menu_workflow.py         # Weekly menu workflow — feedback/schedule/cuisine via agent tool-use; all plan/selection/finalization delegates to MenuBuilder MCP; idea activation handles no-URL case (asks for URL first) and existing URL fetch failures (asks for paste)
  menu_agent.py            # Meal plans, recipes, inventory, feedback
system_prompts/
  menu.txt                 # Keanu's main personality prompt
  family.txt.example       # Family names/roles template — copy to family.txt (gitignored), appended to menu.txt at load
config/
  settings.yaml.example    # Config template — copy to settings.yaml
evals/
  dataset.json             # Eval test cases (fake handles only — no real numbers)
  runner.py                # Eval harness
tests/
  test_menu_workflow.py    # Unit tests for menu workflow routing and state (no API calls)
  test_menu_guardrails.py  # start_menu_workflow tool guard + "menu status" keyword
  test_partner_reply_capture.py  # Pending-reply classification gate (maybe_capture_partner_reply) + pending-file re-arm
  test_log_redaction.py    # keanu.log never holds raw handles: family handles -> names, others masked
  test_message_coalesce.py # Split-message merging and quiet-window hold
  test_chat_db_poll.py     # attributedBody decoding + reaction filtering in poll_new_messages
  test_outbox_spool.py     # Outbox spool queue/drain/quarantine
  test_sunday_trigger.py   # In-loop Sunday trigger guard
  test_group_chat.py       # Group routing gate, family-only agent replies, chat-scoped coalescing/history, Story Chain, Imposter, Emoji Guess, Hangman and Balderdash lifecycle/expiry
  test_swap_tools.py       # switch_days, swap_meal already_planned/confirmation, add_lunch_recipe_url (MenuBuilder faked)
  test_menu_queue.py       # add_to_menu_queue replies for each MenuBuilder result (MenuBuilder faked)
  test_tool_contract.py    # Bridge call sites vs live MenuBuilder signatures (also pre-flight check 4)
  test_tools_update.py     # Unit tests for update_meal_plan confirmation flow
  mb_fixtures.py           # Shared fixtures — placeholder handles only
```

## Data files (not in repo)

Keanu reads from a few external data sources you set up separately:

| What | Default path | Format |
|------|-------------|--------|
| Meal plans | `cooking_base/weeklyplan/` | `.txt` files named `mealplan_YYYY-MM-DD.txt` |
| Recipes | `cooking_base/Recipes/` | PDF files |
| Inventory | `cooking_base/inventory.md` | Markdown |
| Condiments | `cooking_base/condiments.json` | JSON |
| Family schedule | `paths.schedule_file` in settings | JSON |

Configure paths in `config/settings.yaml` under the `paths` key.
