# Screen recording plan (about 4 minutes, 5 max)

**Before you press record:** Telegram is set up (README, "Telegram setup") and `.env` is filled in. Delete the `out` folder if it exists. Make the terminal font large. Put the terminal on the left half of the screen and Telegram Desktop on the right.

**Record with:** Snipping Tool (Win+Shift+R on Windows 11, then select the whole screen), OBS, or Loom. Don't use Xbox Game Bar: it records only one window.

| Time | Do | Say (in your own words) |
|---|---|---|
| 0:00–0:20 | Open `data/gambleguru-sample-bonuses.xlsx` | "This is the file from the brief: 12 operators. Some rows are messy: no licence, offshore licences, blanks, numbers with no units." |
| 0:20–1:00 | Run `python gg_telegram.py generate` | "One draft for each UK-licensed operator. Eight are skipped, each with a reason: no licence, offshore licences, or the Irish market. Copper Crown is drafted but locked: 35x wagering is above the UK's 10x cap, so our data is probably out of date." |
| 1:00–1:40 | Open `out/review.html` in a browser | "Every offer shows wagering, min deposit and expiry right under it, plus 18+ and the helpline. Missing data says 'not stated'; I never fill it in. The yellow boxes are notes for the reviewer." Scroll to the movers card: "Who climbed and who dropped. Only UK-licensed operators." |
| 1:40–1:55 | Run `python gg_telegram.py telegram-review` | "The drafts go to a private review chat with Approve and Reject buttons." Show them arriving in the Telegram group. |
| 1:55–3:00 | Run `python gg_telegram.py listen`. In Telegram: ✅ on **Lumen Spins**, ✅ on **Copper Crown**, ❌ on **Northgate Slots** | Lumen: "Approved, and it's live in the channel." Open the channel and show the post. Copper: "Refused. It stays locked until someone checks the operator's live terms and fixes it." Northgate: "Rejected, so it never gets posted." |
| 3:00–3:15 | Press Ctrl+C, then run `python gg_telegram.py list` | "Every draft and its status. Who approved what is saved in out/queue.json." |
| 3:15–3:45 | Open `markets.json`, then run `python -m unittest discover -s tests` | "Every market rule lives in one config file, so a new market is a config change, not new code. 20 tests check the rules, including on the real file." |
