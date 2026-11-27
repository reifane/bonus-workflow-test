# GambleGuru: bonus data → Telegram drafts → human approval

This is one Python file (`gg_telegram.py`). It uses only the standard library, so there is nothing to install. It reads the bonus file (.xlsx or .csv), checks every row, writes draft Telegram posts and holds them until a person approves them. Approval happens either in the terminal or with ✅/❌ buttons in a private Telegram review chat.

Market: **UK**. The UK has a public regulator register and clear bonus rules, which makes licence and wagering checks easy to show.

## What it does

| Brief requirement | How it's handled |
|---|---|
| One post per operator in your market | `generate` makes one offer draft per operator whose market is UK, or Global with a UK licence. |
| One weekly climbers/droppers post | `generate` also builds a movers post from `rank_last_week` → `rank_this_week`: climbed, dropped, new entries and no change. |
| Wagering, min deposit, expiry next to the offer | Each offer post shows them as fixed bullet lines straight under the offer. When the bonus amount and wagering basis are both explicit, the post also adds a plain-English line such as *"10x wagering on a £50 bonus means £500 of bets…"*. |
| 18+ and a responsible gambling line | Every post ends with a fixed footer: 18+, "Gambling can be addictive", the National Gambling Helpline 0808 8020 133 and GAMSTOP. A draft can't be approved if the footer has been removed. |
| Unlicensed operators skipped or flagged | Operators are **skipped** if the licence is missing, isn't a UKGC licence, says suspended/revoked/lapsed/pending, or (with `--register`) isn't *Active* on the register. Each skip is listed in `out/report.md` and `out/review.html`. |
| Missing data never invented | Empty fields appear as *"not stated in our data, check the operator's T&Cs"*. A value without a unit is shown as written, with *"currency/unit not stated"*, unless the data itself makes the unit clear (see "The data" below). Nothing is guessed. |
| Posts wait for approval | Every draft starts as `pending`. `publish` only sends `approved` drafts and refuses anything else. In Telegram, only user IDs listed in `TELEGRAM_ADMIN_IDS` can approve. |
| No promises of winnings, no pressure | A built-in check blocks approval while the text contains words such as *risk-free, guaranteed, hurry, last chance*. The reviewer has to edit the text first. |

## Built to scale beyond this test

| Need | What's in the code |
|---|---|
| **More markets and languages** | Every market rule lives in `markets.json`: regulator, licence format, wagering cap, responsible-gambling footer, and every word of the post templates. Launching a market means filling one block from `_template`. The script refuses any market with an empty or `TODO` field, so a half-configured market can never post. |
| **Tracking** | If the data has a `review_url` (a link to *our* review page, never an operator), the post links to it with UTM tags (`utm_source=telegram`, `utm_campaign=fine-print-uk-<week>`, `utm_content=offer-<operator>`). Analytics can then show which posts and weeks drive visits. |
| **AI where it's safe** | `--ai-hook` asks Claude for one neutral intro line per offer. Code then checks the line: any number not in our data, banned wording, or more than one line, and it is thrown away. The reviewer sees the line and the result of the checks. If the API fails, the draft simply uses the template without an intro line. The facts themselves (offer, wagering, deposit, expiry, licence) are never written by AI. |

There is one extra check. Since **19 Jan 2026** the UK Gambling Commission has capped bonus wagering at **10x**. An offer in the data above 10x is almost certainly stale or wrong, so its draft is created but **locked**: it can't be approved until a person checks the live terms and fixes the line, or rejects it.

## Quick start

```bash
# 1) Make drafts
python gg_telegram.py generate            # reads data/gambleguru-sample-bonuses.xlsx (the task file)

# 2) Look at them
python gg_telegram.py list
#   open out/review.html in a browser for the Telegram-style preview
#   out/report.md lists what was skipped and why

# 3a) Approve in the terminal…
python gg_telegram.py approve offer-27b2
python gg_telegram.py reject  offer-4928
python gg_telegram.py edit    offer-0223 --file fixed.txt   # then approve
python gg_telegram.py publish --dry-run                      # or without --dry-run to post

# 3b) …or approve in Telegram
python gg_telegram.py telegram-review    # drafts go to the private review chat with ✅/❌ buttons
python gg_telegram.py listen             # a ✅ press approves the draft and posts it to the channel
python gg_telegram.py clear-presses      # before a fresh run: forget old button presses
```

Tests: `python -m unittest discover -s tests -v` (20 tests, with a fake Telegram and a fake AI model, so no network is needed).

Optional AI intro lines: set `ANTHROPIC_API_KEY` (and optionally `ANTHROPIC_MODEL`), then add `--ai-hook` to `generate`.

## Telegram setup (10 minutes)

1. In Telegram, open **@BotFather**, send `/newbot` and follow the steps. Copy the token it gives you.
2. Create a **public** channel (e.g. `@gg_finepost_test`). Add your bot as an **admin** with "Post messages".
3. Create a **group** for reviewers and add the bot. In the group, send `/start@YourBotName`.
4. Open `https://api.telegram.org/bot<TOKEN>/getUpdates` in a browser. Find `"chat":{"id":…` for your group: the negative number, e.g. `-5404571880`. Your own `"from":{"id":…}` number is your user ID.
5. Copy `.env.example` to a file named `.env` in the same folder and fill in the four values. The script reads `.env` by itself, on Windows, Mac and Linux.

**Weekly schedule:** cron, GitHub Actions or Task Scheduler runs `generate` and then `telegram-review` every Monday at 09:00. `listen` runs as a small always-on process (or is triggered after review). The same steps could also run as an n8n flow: Schedule → Execute Command `generate` → Telegram "send message with inline keyboard" → Telegram Trigger on callback → Execute Command `approve` + `publish`. I kept the logic in code so the checks are testable.

## The data

`data/gambleguru-sample-bonuses.xlsx` is the file supplied with the task (`.csv` export alongside; both give identical drafts). On the UK run it drafts **one post for each of the 4 UK-licensed operators** (Lumen Spins, Harbour Bet Casino, Northgate Slots, Copper Crown) plus the movers post, and skips 8 operators with reasons:

- **Velvet Reels, Pixel Palace:** no licence.
- **Orbit Coin, Atlas Vegas, Nova Rakeback:** offshore licences (Curaçao, Anjouan), not UKGC.
- **Shamrock Play, Liffey Casino, Emerald Spin:** Irish market.

**Copper Crown** is UKGC-licensed, so it gets its draft, but the draft is **🔒 locked**: its 35x wagering is above the UK's 10x cap, so our data is probably out of date. Approval (in the CLI or by Telegram button) is refused until a person checks the operator's current terms and corrects the wagering line, or rejects the draft. It still appears in the weekly ranking (▼3).

How the file's quirks are handled, without inventing anything:

| In the file | What the script does |
|---|---|
| Title row above the headers | Finds the header row itself. Reads `.xlsx` with the standard library, so nothing needs installing. |
| `licence` = "UKGC", no licence number | Accepted as UK-licensed, with a reviewer note to confirm on the UKGC register (an automatic register check needs a number; `--register` supports that when numbers exist). |
| `expiry_days` = 30 | Shown as "30 days". The unit comes from the column name. |
| `min_deposit` = 10 on a UK-only row | Shown as "£10" with a reviewer note. Rows listed for several markets stay "currency not stated". |
| `wagering` = "none" | Means no wagering required, not missing data. |
| Blank wagering / min deposit / expiry | "not stated in our data, check the operator's T&Cs". |

`tests/fixtures/edge-cases.csv` is a hand-made file of extra edge cases used by the tests: suspended licence on the register, pressure wording ("risk-free… hurry"), bad units, multi-market rows.

## Design decisions

- **Skip rather than post with a warning** for anything licence-related. A comparison site posting an unlicensed operator is the one mistake that can't be undone.
- **Ranks are shown exactly as in the file**, even when there are gaps where skipped operators sat. Renumbering would be changing the data.
- **Global operators count as "in market"** only when they hold a UKGC licence. That is the case most worth catching.
- **The plain-English wagering line** only appears when the bonus amount and the wagering basis ("on bonus") are both explicit. Otherwise the post leaves it out rather than guessing.
- **Re-running is safe.** Drafts are keyed by content, so a re-run never duplicates drafts or overwrites a decision already made.

