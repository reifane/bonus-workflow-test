#!/usr/bin/env python3
"""
GambleGuru: bonus file (.xlsx or .csv) -> draft Telegram posts -> human approval -> publish.

Pure Python 3.9+ standard library. No dependencies.

Commands
  generate   Read the bonus file, check every row, write drafts to out/queue.json,
             a visual preview to out/review.html and a skip/flag report to out/report.md.
  list       Show the queue and each draft's status.
  show ID    Print one draft in full.
  approve ID Approve a draft (runs the compliance check on the final text first).
  reject ID  Reject a draft.
  edit ID    Replace a draft's text (--text "..." or --file path); it goes back to pending.
  publish    Send APPROVED drafts to the channel (use --dry-run to print instead).
  telegram-review  Send every pending draft to a private review chat with Approve/Reject buttons.
  listen     Long-poll the review chat; button presses approve/reject, approved drafts are published.
  clear-presses  Forget old Telegram button presses before a fresh run.

Markets: every market-specific rule (regulator, licence format, wagering cap, responsible-gambling
footer, post wording/language) lives in markets.json. Launching a market = filling one config block.

Rules built in (from the brief)
  * One post per operator in the target market + one weekly movers post.
  * Wagering, minimum deposit and expiry always sit next to the offer, plus 18+ and an RG line.
  * Unlicensed operators (or licences that are suspended / not on the register) are skipped and flagged.
  * Missing data is never invented: it is shown as "not stated" and flagged for the reviewer.
  * Offers above the market's legal wagering cap are drafted but locked: they can't be approved
    until a person checks the operator's live terms and fixes the text, or rejects the draft.
  * Nothing reaches the channel without a person approving it.
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import hashlib
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field, asdict
from pathlib import Path

# --------------------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------------------

MARKETS_FILE = Path(__file__).with_name("markets.json")


def load_market(code: str, path: Path = MARKETS_FILE) -> dict:
    """Per-market rules live in markets.json. A market with any empty/TODO field is refused."""
    allm = json.loads(path.read_text(encoding="utf-8"))
    if code not in allm or code.startswith("_"):
        ready = [k for k in allm if not k.startswith("_")]
        raise SystemExit(f"Market '{code}' isn't configured. Ready: {ready}. See _template in {path.name}.")
    cfg = dict(allm[code], code=code)

    def todo(v):
        if isinstance(v, str):
            return not v.strip() or "TODO" in v
        if isinstance(v, dict):
            return any(todo(x) for x in v.values())
        if isinstance(v, list):
            return not v or any(todo(x) for x in v)
        return False
    bad = [k for k, v in cfg.items() if todo(v)]
    if bad:
        raise SystemExit(f"Market '{code}' has unfinished fields: {bad}. Fill them from official sources first.")
    return cfg

# Wording that would break the brief's rules (promises of winnings / pressure tactics).
BANNED_PHRASES = [
    "guaranteed", "guarantee", "risk-free", "risk free", "sure win", "sure thing", "can't lose",
    "cannot lose", "win big", "easy money", "free money", "get rich", "hurry", "last chance",
    "ends soon", "don't miss", "dont miss", "act now", "only today", "today only", "limited time",
    "before it's gone", "now or never", "jackpot awaits", "beat the bookies",
]

MARKET_ALIASES = {
    "uk": "UK", "united kingdom": "UK", "gb": "UK", "great britain": "UK", "britain": "UK",
    "ie": "IE", "ireland": "IE", "roi": "IE", "republic of ireland": "IE",
    "global": "GLOBAL", "worldwide": "GLOBAL", "international": "GLOBAL", "row": "GLOBAL",
}

COLUMN_ALIASES = {
    "operator": ["operator", "operator_name", "name", "brand", "casino"],
    "market": ["market", "country", "region", "markets"],
    "licence": ["licence", "license", "licence_number", "license_number", "licence_id", "regulator"],
    "welcome_offer": ["welcome_offer", "offer", "bonus", "welcome_bonus", "welcome"],
    "wagering": ["wagering", "wagering_requirement", "wagering_requirements", "playthrough", "rollover"],
    "min_deposit": ["min_deposit", "minimum_deposit", "min_dep", "min_deposit_gbp"],
    "expiry": ["expiry", "expiry_days", "expires", "validity", "bonus_expiry", "expiration"],
    "rank_last_week": ["rank_last_week", "last_week_rank", "rank_lw", "previous_rank", "last_week"],
    "rank_this_week": ["rank_this_week", "this_week_rank", "rank_tw", "current_rank", "rank", "this_week"],
    "review_url": ["review_url", "review_link", "our_review", "url"],
}

EMPTY_VALUES = {"", "-", "—", "n/a", "na", "none", "null", "tbc", "?", "unknown"}
LICENCE_PROBLEM_WORDS = ["suspend", "revok", "lapsed", "expired", "pending", "applied", "surrender", "withdrawn"]

# Flags that stop a draft being created at all (the operator is skipped).
BLOCKING = {"OUT_OF_MARKET", "NO_LICENCE", "NOT_UKGC", "LICENCE_PROBLEM", "NOT_ON_REGISTER",
            "NO_OFFER"}
# Flags that keep an operator out of the ranking post. A held-back *offer* (over the cap, no offer text) does not:
# a licensed operator still belongs in the ranking.
RANK_BLOCKING = BLOCKING - {"NO_OFFER"}
# Flags that still produce a draft, but LOCK it: it can't be approved until a person fixes the text or rejects it.
LOCKING = {"WAGERING_OVER_CAP"}


# --------------------------------------------------------------------------------------
# Parsing helpers
# --------------------------------------------------------------------------------------

def norm_header(h: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", (h or "").strip().lower()).strip("_")


def clean(v) -> str | None:
    """Strip whitespace; return None for empty-ish values. Never fills anything in."""
    if v is None:
        return None
    s = re.sub(r"\s+", " ", str(v)).strip()
    return None if s.lower() in EMPTY_VALUES else s


def parse_rank(v) -> int | None:
    s = clean(v)
    if s is None:
        return None
    m = re.fullmatch(r"#?\s*(\d+)", s)
    return int(m.group(1)) if m else None


def parse_markets(v) -> set[str]:
    s = clean(v)
    if not s:
        return set()
    parts = re.split(r"\s*(?:,|/|;|&|\band\b|\+)\s*", s.lower())
    return {MARKET_ALIASES.get(p.strip(), p.strip().upper()) for p in parts if p.strip()}


def parse_wagering(v) -> tuple[float | None, str | None]:
    """Return (multiplier, basis). multiplier None = not stated / unreadable."""
    s = clean(v)
    if s is None:
        return None, None
    low = s.lower()
    if re.search(r"\bno wagering\b|\bwager[- ]?free\b|^0\s*x?\b|\bnone\b", low):
        return 0.0, None
    m = re.search(r"(\d+(?:\.\d+)?)\s*x|x\s*(\d+(?:\.\d+)?)|^(\d+(?:\.\d+)?)$", low)
    if not m:
        return None, None
    mult = float(next(g for g in m.groups() if g))
    if "deposit" in low and "bonus" in low:
        basis = "deposit+bonus"
    elif "winning" in low:
        basis = "winnings"
    elif "bonus" in low:
        basis = "bonus"
    else:
        basis = None
    return mult, basis


def has_currency(s: str) -> bool:
    return bool(re.search(r"[£€$₿]|\b(gbp|eur|usd|btc|eth|usdt)\b", s, re.I))


def lint(text: str) -> list[str]:
    """Return banned phrases found in text (case-insensitive)."""
    low = text.lower().replace("’", "'")
    return [p for p in BANNED_PHRASES if re.search(r"(?<![a-z])" + re.escape(p) + r"(?![a-z])", low)]


# --------------------------------------------------------------------------------------
# Data model
# --------------------------------------------------------------------------------------

@dataclass
class Row:
    line: int
    operator: str | None
    market_raw: str | None
    markets: set
    licence: str | None
    offer: str | None
    wagering_raw: str | None
    wagering_x: float | None
    wagering_basis: str | None
    min_deposit: str | None
    expiry: str | None
    rank_last: int | None
    rank_this: int | None
    rank_this_raw: str | None
    flags: list = field(default_factory=list)       # (code, message)
    licence_display: str | None = None
    review_url: str | None = None
    expiry_unit: str | None = None

    @property
    def blocking(self) -> bool:
        return any(code in BLOCKING for code, _ in self.flags)


@dataclass
class Draft:
    id: str
    kind: str                 # "offer" | "movers"
    title: str
    text: str                 # Telegram HTML
    status: str = "pending"   # pending | approved | rejected | published
    warnings: list = field(default_factory=list)
    source_lines: list = field(default_factory=list)
    created_at: str = ""
    decided_by: str | None = None
    decided_at: str | None = None
    telegram_message_id: int | None = None
    market: str = "UK"
    blockers: list = field(default_factory=list)  # text that must be gone before approval


def read_table(path: Path) -> list[list[str]]:
    """Rows of cell strings from a .csv or .xlsx file (xlsx read with the standard library only)."""
    if path.suffix.lower() in (".xlsx", ".xlsm"):
        import zipfile
        import xml.etree.ElementTree as ET
        ns = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
        with zipfile.ZipFile(path) as z:
            shared = []
            if "xl/sharedStrings.xml" in z.namelist():
                for si in ET.fromstring(z.read("xl/sharedStrings.xml")).findall("m:si", ns):
                    shared.append("".join(t.text or "" for t in si.iter(f"{{{ns['m']}}}t")))
            sheet = sorted(n for n in z.namelist() if re.match(r"xl/worksheets/sheet\d+\.xml$", n))[0]
            rows = []
            for row in ET.fromstring(z.read(sheet)).iter(f"{{{ns['m']}}}row"):
                cells = {}
                for c in row.findall("m:c", ns):
                    col = re.match(r"[A-Z]+", c.get("r")).group(0)
                    idx = 0
                    for ch in col:
                        idx = idx * 26 + ord(ch) - 64
                    t, v = c.get("t"), c.find("m:v", ns)
                    if t == "s" and v is not None:
                        val = shared[int(v.text)]
                    elif t == "inlineStr":
                        val = "".join(x.text or "" for x in c.iter(f"{{{ns['m']}}}t"))
                    else:
                        val = v.text if v is not None else ""
                        if re.fullmatch(r"-?\d+\.0+", val or ""):
                            val = val.split(".")[0]
                    cells[idx - 1] = val
                rows.append([cells.get(i, "") for i in range(max(cells) + 1)] if cells else [])
            return rows
    with path.open(newline="", encoding="utf-8-sig") as f:
        return [list(r) for r in csv.reader(f)]


def load_csv(path: Path) -> list[dict]:
    """Load the bonus data (.csv or .xlsx). Title rows above the header are skipped; headers are matched loosely."""
    table = read_table(path)
    operator_aliases = set(COLUMN_ALIASES["operator"])
    hdr_i = next((i for i, r in enumerate(table) if any(norm_header(c) in operator_aliases for c in r)), None)
    if hdr_i is None:
        raise SystemExit(f"No header row with an operator column found in {path.name}.")
    header = table[hdr_i]
    idx = {norm_header(h): i for i, h in enumerate(header) if h}
    mapping = {}
    for field_name, aliases in COLUMN_ALIASES.items():
        for a in aliases:
            if a in idx:
                mapping[field_name] = idx[a]
                break
    missing = [k for k in ("operator", "market", "licence", "welcome_offer") if k not in mapping]
    if missing:
        raise SystemExit(f"Data is missing required column(s): {missing}. Found: {header}")
    # A unit written in the column name (e.g. expiry_days) is data, not a guess.
    exp_h = norm_header(header[mapping["expiry"]]) if "expiry" in mapping else ""
    expiry_unit = "days" if "day" in exp_h else "hours" if "hour" in exp_h else None
    rows = []
    for i, r in enumerate(table[hdr_i + 1:], start=hdr_i + 2):  # spreadsheet row numbers
        if not any(str(c).strip() for c in r):
            continue
        rec = {k: (r[j] if j < len(r) else "") for k, j in mapping.items()}
        rows.append({"_line": i, "_expiry_unit": expiry_unit, **rec})
    return rows


def load_register(path: Path | None) -> dict[str, str] | None:
    """Map account number -> status from a regulator register export (e.g. the UKGC CSV download)."""
    if not path:
        return None
    with path.open(newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        cols = reader.fieldnames or []
        acc = next((c for c in cols if "account" in c.lower()), None)
        st = next((c for c in cols if "status" in c.lower()), None)
        if not acc or not st:
            raise SystemExit(f"Register file needs an account-number and a status column. Found: {cols}")
        return {re.sub(r"\D", "", r[acc] or ""): (r[st] or "").strip() for r in reader if r.get(acc)}


def check_row(raw: dict, cfg: dict, register: dict | None) -> Row:
    market = cfg["code"]
    w_in = str(raw.get("wagering") or "").strip()
    if w_in.lower() in ("none", "no", "nil", "0", "0x", "no wagering"):
        w_in = "No wagering"  # in a wagering column, "none" means none required, not missing data
    wag_x, wag_basis = parse_wagering(w_in)
    r = Row(
        line=raw["_line"],
        operator=clean(raw.get("operator")),
        market_raw=clean(raw.get("market")),
        markets=parse_markets(raw.get("market")),
        licence=clean(raw.get("licence")),
        offer=clean(raw.get("welcome_offer")),
        wagering_raw=clean(w_in),
        wagering_x=wag_x,
        wagering_basis=wag_basis,
        min_deposit=clean(raw.get("min_deposit")),
        expiry=clean(raw.get("expiry")),
        expiry_unit=raw.get("_expiry_unit"),
        rank_last=parse_rank(raw.get("rank_last_week")),
        rank_this=parse_rank(raw.get("rank_this_week")),
        rank_this_raw=clean(raw.get("rank_this_week")),
    )
    f = r.flags
    url = clean(raw.get("review_url"))
    if url and re.match(r"https?://[^\s<>\"]+$", url):
        r.review_url = url
    elif url:
        f.append(("BAD_REVIEW_URL", f"Review link '{url}' isn't a valid URL, left out."))

    # Market: operators listed for our market, or "Global" ones (which must still hold this market's licence).
    if not ({market, "GLOBAL"} & r.markets):
        f.append(("OUT_OF_MARKET", f"Market is '{r.market_raw or 'blank'}', not {market}."))

    # Licence
    lic = r.licence
    if not lic:
        f.append(("NO_LICENCE", "No licence in the data. Unlicensed operators are never posted."))
    elif any(w in lic.lower() for w in LICENCE_PROBLEM_WORDS):
        f.append(("LICENCE_PROBLEM", f"Licence field says '{lic}'."))
    else:
        ours = bool(re.search(cfg["licence_pattern"], lic, re.I))
        acct = re.sub(r"\D", "", lic) if ours else ""
        label = cfg["licence_label"]
        if not ours:
            f.append(("NOT_UKGC", f"Licence '{lic}' is not a {cfg['regulator']} licence."))
        elif len(acct) < cfg["account_min_digits"]:
            r.licence_display = cfg["licence_short"]
            f.append(("NO_LICENCE_NUMBER", f"Data says '{lic}' but gives no licence number, so the register can't be "
                                           "checked automatically. Confirm on the regulator's register before approving."))
        else:
            r.licence_display = f"{label} {acct}"
            if register is not None:
                status = register.get(acct)
                if status is None:
                    f.append(("NOT_ON_REGISTER", f"{label} {acct} not found in the register file."))
                elif status.lower() != "active":
                    f.append(("LICENCE_PROBLEM", f"Register shows {label} {acct} as '{status}'."))
                else:
                    r.licence_display = f"{label} {acct} ✅ {cfg['labels']['on_register']}"

    # Offer
    if not r.offer:
        f.append(("NO_OFFER", "No welcome offer in the data, nothing to post."))

    # Wagering
    if r.wagering_raw is None:
        f.append(("MISSING_WAGERING", "Wagering not stated, shown as 'not stated'."))
    elif r.wagering_x is None:
        f.append(("UNREADABLE_WAGERING", f"Couldn't read wagering '{r.wagering_raw}', shown as written."))
    elif cfg.get("wagering_cap") is not None and r.wagering_x > cfg["wagering_cap"]:
        f.append(("WAGERING_OVER_CAP",
                  f"LOCKED: wagering {r.wagering_raw} is above the {cfg['wagering_cap']}x cap "
                  f"({cfg['wagering_cap_note']}). Our data is probably out of date. Check the operator's current T&Cs, "
                  "then edit the wagering line, or reject."))

    # Min deposit / expiry
    if r.min_deposit is None:
        f.append(("MISSING_MIN_DEPOSIT", "Minimum deposit not stated."))
    elif re.fullmatch(r"\d+(?:\.\d+)?", r.min_deposit) and cfg.get("currency_symbol") and r.markets == {market}:
        r.min_deposit = f"{cfg['currency_symbol']}{r.min_deposit}"
        f.append(("CURRENCY_FROM_MARKET", f"Minimum deposit had no currency; shown in the market's currency "
                                          f"({r.min_deposit}). Check it matches the offer."))
    elif not has_currency(r.min_deposit):
        f.append(("MIN_DEPOSIT_NO_CURRENCY", f"Minimum deposit '{r.min_deposit}' has no currency. Shown as written."))
    if r.expiry is None:
        f.append(("MISSING_EXPIRY", "Expiry not stated."))
    elif re.fullmatch(r"\d+", r.expiry) and r.expiry_unit:
        r.expiry = f"{r.expiry} {r.expiry_unit}"
    elif re.fullmatch(r"\d+", r.expiry):
        f.append(("EXPIRY_NO_UNIT", f"Expiry '{r.expiry}' has no unit (days? hours?). Shown as written."))

    # Offer wording
    if r.offer and lint(r.offer):
        f.append(("PRESSURE_WORDING", f"Offer text contains {lint(r.offer)}. Edit before approving."))

    # Ranks
    if r.rank_this is None:
        f.append(("MISSING_RANK", f"This week's rank is '{r.rank_this_raw or 'blank'}'. Left out of the movers post."))
    if not r.operator:
        f.append(("NO_OPERATOR_NAME", "Operator name missing."))
        f.append(("NO_OFFER", "Can't post an offer without an operator name."))
    return r


# --------------------------------------------------------------------------------------
# Post builders
# --------------------------------------------------------------------------------------

def e(s) -> str:
    return html.escape(str(s), quote=False)


def L(cfg: dict, key: str, **kw) -> str:
    return cfg["labels"][key].format(**kw)


def not_stated(cfg) -> str:
    return f"<i>{e(L(cfg, 'not_stated'))}</i>"


def wagering_line(r: Row, cfg: dict) -> str:
    if r.wagering_raw is None:
        return not_stated(cfg)
    if r.wagering_x == 0 and "no wager" not in r.wagering_raw.lower():
        return e(L(cfg, "no_wagering"))
    return e(r.wagering_raw)


def min_deposit_line(r: Row, cfg: dict) -> str:
    if r.min_deposit is None:
        return not_stated(cfg)
    if not has_currency(r.min_deposit):
        return f"{e(r.min_deposit)} <i>({e(L(cfg, 'currency_not_stated'))})</i>"
    return e(r.min_deposit)


def expiry_line(r: Row, cfg: dict) -> str:
    if r.expiry is None:
        return not_stated(cfg)
    if re.fullmatch(r"\d+", r.expiry):
        return f"{e(r.expiry)} <i>({e(L(cfg, 'unit_not_stated'))})</i>"
    return e(r.expiry)


def wagering_explainer(r: Row, cfg: dict) -> str | None:
    """Plain-English maths, only when every input is explicit in the data (no guessing)."""
    if not r.offer or not r.wagering_x or r.wagering_basis != "bonus":
        return None
    amounts = re.findall(r"([£€$])\s?(\d+(?:\.\d{2})?)", r.offer)
    if len(amounts) != 1:
        return None
    cur, amt = amounts[0][0], float(amounts[0][1])
    fmt = lambda x: f"{cur}{x:,.0f}" if x == int(x) else f"{cur}{x:,.2f}"
    return L(cfg, "plain_english", x=f"{r.wagering_x:g}", bonus=fmt(amt), total=fmt(amt * r.wagering_x))


def tracked(url: str, campaign: str, content: str) -> str:
    """Add UTM tags so every visit from Telegram is attributable (keeps any existing query string)."""
    parts = urllib.parse.urlsplit(url)
    q = urllib.parse.parse_qsl(parts.query)
    q += [("utm_source", "telegram"), ("utm_medium", "social"), ("utm_campaign", campaign), ("utm_content", content)]
    return urllib.parse.urlunsplit(parts._replace(query=urllib.parse.urlencode(q)))


def slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")


def build_offer_post(r: Row, cfg: dict, campaign: str = "offers", hook: str | None = None) -> str:
    lines = [f"🎁 <b>{e(r.operator)}</b>: {e(L(cfg, 'welcome_offer'))}", ""]
    if hook:
        lines += [e(hook), ""]
    lines += [
        f"<b>{e(r.offer)}</b>",
        "",
        f"• {e(L(cfg, 'wagering'))}: {wagering_line(r, cfg)}",
        f"• {e(L(cfg, 'min_deposit'))}: {min_deposit_line(r, cfg)}",
        f"• {e(L(cfg, 'expires'))}: {expiry_line(r, cfg)}",
        f"• {e(L(cfg, 'licence'))}: {e(r.licence_display)}",
    ]
    ex = wagering_explainer(r, cfg)
    if ex:
        lines += ["", e(ex)]
    lines += ["", e(L(cfg, "terms_change"))]
    if r.review_url:
        link = tracked(r.review_url, campaign, f"offer-{slug(r.operator)}")
        lines += ["", f'🔎 <a href="{html.escape(link, quote=True)}">{e(L(cfg, "review_link"))}</a>']
    lines += ["", e(cfg["rg_footer"])]
    return "\n".join(lines)


def movers(rows: list[Row]):
    ranked = [r for r in rows if r.rank_this is not None]
    climbers = sorted([r for r in ranked if r.rank_last is not None and r.rank_this < r.rank_last],
                      key=lambda r: (r.rank_this - r.rank_last, r.rank_this))
    droppers = sorted([r for r in ranked if r.rank_last is not None and r.rank_this > r.rank_last],
                      key=lambda r: (r.rank_last - r.rank_this, r.rank_this))
    new = sorted([r for r in ranked if r.rank_last is None], key=lambda r: r.rank_this)
    same = sorted([r for r in ranked if r.rank_last is not None and r.rank_this == r.rank_last],
                  key=lambda r: r.rank_this)
    return climbers, droppers, new, same


def build_movers_post(rows: list[Row], cfg: dict, week_ending: dt.date) -> str:
    climbers, droppers, new, same = movers(rows)
    m = cfg["code"]
    out = [f"📊 <b>{e(L(cfg, 'movers_title', market=m))}</b>",
           f"{e(L(cfg, 'week_ending'))} {week_ending.isoformat()}", ""]
    out.append(f"⬆️ <b>{e(L(cfg, 'climbed'))}</b>")
    out += [f"• {e(r.operator)}: #{r.rank_last} → #{r.rank_this} (▲{r.rank_last - r.rank_this})" for r in climbers] \
        or [f"• {e(L(cfg, 'no_climbers'))}"]
    out += ["", f"⬇️ <b>{e(L(cfg, 'dropped'))}</b>"]
    out += [f"• {e(r.operator)}: #{r.rank_last} → #{r.rank_this} (▼{r.rank_this - r.rank_last})" for r in droppers] \
        or [f"• {e(L(cfg, 'no_drops'))}"]
    if new:
        out += ["", f"🆕 <b>{e(L(cfg, 'new'))}</b>"]
        out += [f"• {e(r.operator)}: {e(L(cfg, 'in_at'))} #{r.rank_this}" for r in new]
    if same:
        out += ["", f"➖ {e(L(cfg, 'no_change'))}: " + ", ".join(f"{e(r.operator)} (#{r.rank_this})" for r in same)]
    out += ["", e(L(cfg, "movers_note", market=m)), "", e(cfg["rg_footer"])]
    return "\n".join(out)


# --------------------------------------------------------------------------------------
# Optional AI step: one intro line per offer, written by an LLM, then checked by code
# --------------------------------------------------------------------------------------

AI_SYSTEM = (
    "You write ONE short intro line (max 120 characters) for a Telegram post by GambleGuru, a site that checks "
    "gambling operators' licences and bonus terms for adults. Write in the language with code {lang}. "
    "Use only the facts given. Never add numbers, never promise or imply winnings, no urgency, no hype, "
    "no emojis, no hashtags, no questions. Neutral, plain, useful: point at what a reader should check in the terms. "
    "Reply with the line only."
)


class AnthropicLLM:
    """Minimal Claude Messages API client (urllib only). Needs ANTHROPIC_API_KEY."""
    def __init__(self, key: str, model: str):
        self.key, self.model = key, model

    def __call__(self, system: str, prompt: str) -> str:
        body = json.dumps({"model": self.model, "max_tokens": 120, "system": system,
                           "messages": [{"role": "user", "content": prompt}]}).encode()
        req = urllib.request.Request("https://api.anthropic.com/v1/messages", data=body, headers={
            "x-api-key": self.key, "anthropic-version": "2023-06-01", "content-type": "application/json"})
        with urllib.request.urlopen(req, timeout=60) as resp:
            out = json.loads(resp.read().decode())
        return "".join(b.get("text", "") for b in out.get("content", [])).strip()


def numbers_in(s: str) -> set[str]:
    return {n.replace(",", "") for n in re.findall(r"\d+(?:[.,]\d+)?", s or "")}


def ai_hook(r: Row, cfg: dict, llm) -> tuple[str | None, str]:
    """Ask the model for an intro line; keep it only if it passes every check. Returns (line|None, reviewer note)."""
    facts = {"operator": r.operator, "offer": r.offer, "wagering": r.wagering_raw or "not stated",
             "min_deposit": r.min_deposit or "not stated", "expiry": r.expiry or "not stated"}
    try:
        line = llm(AI_SYSTEM.format(lang=cfg["language"]), json.dumps(facts, ensure_ascii=False)).strip()
    except Exception as ex:  # network/API trouble never blocks the template post
        return None, f"AI intro skipped: {type(ex).__name__}."
    line = line.strip('"').strip()
    allowed = numbers_in(" ".join(str(v) for v in facts.values()))
    problems = []
    if "\n" in line or not line:
        problems.append("not a single line")
    if len(line) > 140:
        problems.append(f"too long ({len(line)} chars)")
    if numbers_in(line) - allowed:
        problems.append(f"numbers not in our data: {sorted(numbers_in(line) - allowed)}")
    if lint(line):
        problems.append(f"banned wording {lint(line)}")
    if problems:
        return None, f"AI intro rejected by checks ({'; '.join(problems)}): '{line[:80]}'"
    return line, f"AI-written intro line (passed number and wording checks), review it: '{line}'"


# --------------------------------------------------------------------------------------
# Queue storage
# --------------------------------------------------------------------------------------

def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def draft_id(kind: str, key: str, text: str) -> str:
    return f"{kind}-" + hashlib.sha1(f"{key}|{text}".encode()).hexdigest()[:8]


class Queue:
    def __init__(self, path: Path):
        self.path = path
        self.drafts: list[Draft] = []
        if path.exists():
            self.drafts = [Draft(**d) for d in json.loads(path.read_text(encoding="utf-8"))]

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps([asdict(d) for d in self.drafts], ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.path)

    def get(self, did: str) -> Draft:
        matches = [d for d in self.drafts if d.id == did or d.id.startswith(did)]
        if len(matches) != 1:
            raise SystemExit(f"No unique draft matching '{did}'.")
        return matches[0]

    def upsert(self, new: Draft) -> bool:
        """Add a draft unless an identical one exists already. Decided drafts are never overwritten."""
        if any(d.id == new.id for d in self.drafts):
            return False
        self.drafts.append(new)
        return True


def approve(q: Queue, did: str, who: str) -> tuple[bool, str]:
    d = q.get(did)
    if d.status not in ("pending",):
        return False, f"{d.id} is {d.status}, only pending drafts can be approved."
    still = [b for b in d.blockers if b in d.text]
    if still:
        return False, (f"Can't approve {d.id}: wagering '{still[0]}' is above the legal cap. "
                       "Check the operator's current terms and edit it, or reject.")
    hits = lint(d.text)
    if hits:
        return False, f"Can't approve {d.id}: text still contains {hits}. Edit it first."
    missing = [t for t in load_market(d.market)["rg_required_text"] if t not in d.text]
    if missing:
        return False, f"Can't approve {d.id}: responsible gambling line incomplete (missing {missing})."
    d.status, d.decided_by, d.decided_at = "approved", who, now_iso()
    q.save()
    return True, f"Approved {d.id} ({d.title})."


def reject(q: Queue, did: str, who: str) -> tuple[bool, str]:
    d = q.get(did)
    if d.status == "published":
        return False, f"{d.id} is already published."
    d.status, d.decided_by, d.decided_at = "rejected", who, now_iso()
    q.save()
    return True, f"Rejected {d.id} ({d.title})."


# --------------------------------------------------------------------------------------
# Telegram Bot API (urllib only)
# --------------------------------------------------------------------------------------

class Telegram:
    def __init__(self, token: str):
        self.base = f"https://api.telegram.org/bot{token}/"

    def call(self, method: str, **params):
        data = urllib.parse.urlencode(
            {k: json.dumps(v) if isinstance(v, (dict, list)) else v for k, v in params.items() if v is not None}
        ).encode()
        req = urllib.request.Request(self.base + method, data=data)
        try:
            with urllib.request.urlopen(req, timeout=40) as resp:
                body = json.loads(resp.read().decode())
        except urllib.error.HTTPError as ex:
            body = json.loads(ex.read().decode() or "{}")
        if not body.get("ok"):
            raise RuntimeError(f"Telegram {method} failed: {body.get('description')}")
        return body["result"]


def load_dotenv(path: Path = Path(__file__).with_name(".env")):
    """Read KEY=value lines from .env next to the script (real environment variables win)."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def env(name: str, required=True) -> str | None:
    v = os.environ.get(name)
    if required and not v:
        raise SystemExit(f"Set {name} (see .env.example).")
    return v


def publish_one(tg, channel: str, d: Draft, q: Queue):
    if d.status != "approved":
        raise RuntimeError(f"Refusing to publish {d.id}: status is {d.status}.")
    msg = tg.call("sendMessage", chat_id=channel, text=d.text, parse_mode="HTML",
                  link_preview_options={"is_disabled": True})
    d.status, d.telegram_message_id = "published", msg.get("message_id")
    q.save()


def review_keyboard(did: str) -> dict:
    return {"inline_keyboard": [[{"text": "✅ Approve", "callback_data": f"approve:{did}"},
                                 {"text": "❌ Reject", "callback_data": f"reject:{did}"}]]}


def send_for_review(tg, review_chat: str, q: Queue):
    sent = 0
    for d in q.drafts:
        if d.status != "pending":
            continue
        warn = ""
        if d.warnings:
            warn = "\n\n⚠️ <b>Reviewer notes</b>\n" + "\n".join(f"• {e(w)}" for w in d.warnings)
        lock = " 🔒 LOCKED" if [b for b in d.blockers if b in d.text] else ""
        header = f"📝 <b>DRAFT {e(d.id)}</b>{lock}: {e(d.title)}\n──────────\n"
        tg.call("sendMessage", chat_id=review_chat, text=header + d.text + warn, parse_mode="HTML",
                link_preview_options={"is_disabled": True}, reply_markup=review_keyboard(d.id))
        sent += 1
    return sent


def safe(tg, method: str, **params):
    """Telegram calls that are only feedback (toasts, replies, removing buttons) must never stop the listener."""
    try:
        return tg.call(method, **params)
    except Exception as ex:
        print(f"  (note: {method} failed: {ex})")
        return None


def handle_callback(tg, q: Queue, cb: dict, admins: set[str], channel: str) -> str:
    user = cb.get("from", {})
    uid = str(user.get("id"))
    who = f"telegram:{user.get('username') or uid}"
    if admins and uid not in admins:
        safe(tg, "answerCallbackQuery", callback_query_id=cb["id"], text="You're not on the approver list.")
        return f"ignored press from non-admin {uid}"
    action, _, did = (cb.get("data") or "").partition(":")
    if action == "approve":
        ok, msg = approve(q, did, who)
        if ok:
            publish_one(tg, channel, q.get(did), q)
            msg += " Published to channel."
    elif action == "reject":
        ok, msg = reject(q, did, who)
    else:
        ok, msg = False, "Unknown action."
    safe(tg, "answerCallbackQuery", callback_query_id=cb["id"], text=msg[:190])
    m = cb.get("message")
    if m and ok:
        safe(tg, "editMessageReplyMarkup", chat_id=m["chat"]["id"], message_id=m["message_id"],
                reply_markup={"inline_keyboard": []})
    if m:  # every decision, including a refusal, is answered visibly in the review chat
        safe(tg, "sendMessage", chat_id=m["chat"]["id"], text=("" if ok else "⛔ ") + e(msg), parse_mode="HTML",
                reply_parameters={"message_id": m["message_id"]})
    return msg


# --------------------------------------------------------------------------------------
# Outputs: preview + report
# --------------------------------------------------------------------------------------

FLAG_LABELS = {
    "OUT_OF_MARKET": "Not in market", "NO_LICENCE": "Unlicensed", "NOT_UKGC": "No UK licence",
    "LICENCE_PROBLEM": "Licence problem", "NOT_ON_REGISTER": "Not on register", "NO_OFFER": "No offer",
    "WAGERING_OVER_CAP": "Over 10x cap",
}


def write_report(path: Path, rows: list[Row], created: list[Draft], market: str, csv_path: Path, register_used: bool):
    skipped = [r for r in rows if r.blocking]
    warned = [r for r in rows if not r.blocking and r.flags]
    L = [f"# GambleGuru Telegram run: {dt.date.today().isoformat()}", "",
         f"Source: `{csv_path.name}` ({len(rows)} rows) · Market: **{market}** · "
         f"Register check: **{'on' if register_used else 'off (licence text only)'}**", "",
         f"- Drafts created: **{len(created)}** (all waiting for approval)",
         f"- Operators skipped: **{len(skipped)}**",
         f"- Operators posted with warnings for the reviewer: **{len(warned)}**", "",
         "## Skipped (not posted)", "", "| Row | Operator | Why |", "|---|---|---|"]
    for r in skipped:
        why = "; ".join(m for c, m in r.flags if c in BLOCKING)
        L.append(f"| {r.line} | {r.operator or '—'} | {why} |")
    L += ["", "## Drafted, with notes for the reviewer", "", "| Row | Operator | Note |", "|---|---|---|"]
    for r in warned:
        L.append(f"| {r.line} | {r.operator} | {'; '.join(m for _, m in r.flags)} |")
    path.write_text("\n".join(L) + "\n", encoding="utf-8")


def tg_html_to_preview(t: str) -> str:
    return t.replace("\n", "<br>")


def write_preview(path: Path, q: Queue, rows: list[Row]):
    cards = []
    for d in q.drafts:
        warn = "".join(f"<li>{e(w)}</li>" for w in d.warnings)
        cards.append(f"""
<div class="card {d.status}">
  <div class="meta"><span class="badge s-{d.status}">{d.status.upper()}</span>{'<span class="badge s-rejected">🔒 LOCKED</span>' if [b for b in d.blockers if b in d.text] else ''}
    <code>{e(d.id)}</code> · {e(d.title)}</div>
  <div class="bubble">{tg_html_to_preview(d.text)}</div>
  {f'<ul class="warn">{warn}</ul>' if warn else ''}
</div>""")
    skipped = "".join(
        f"<tr><td>{r.line}</td><td>{e(r.operator or '—')}</td><td>"
        + ", ".join(f'<span class="tag">{FLAG_LABELS.get(c, c)}</span>' for c, _ in r.flags if c in BLOCKING)
        + "</td><td>" + e("; ".join(m for c, m in r.flags if c in BLOCKING)) + "</td></tr>"
        for r in rows if r.blocking)
    path.write_text(f"""<!doctype html><html><head><meta charset="utf-8">
<title>GambleGuru · Telegram drafts awaiting approval</title>
<style>
body{{font:15px/1.45 -apple-system,Segoe UI,Roboto,sans-serif;background:#0e1621;color:#e9eef3;margin:0;padding:32px}}
h1{{font-size:20px;margin:0 0 4px}} p.sub{{color:#8a9bb0;margin:0 0 24px}}
.grid{{display:grid;grid-template-columns:repeat(auto-fill,minmax(360px,1fr));gap:20px}}
.card{{background:#17212b;border-radius:12px;padding:14px}}
.meta{{font-size:12px;color:#8a9bb0;margin-bottom:10px}} code{{color:#c9d4df}}
.bubble{{background:#182533;border:1px solid #24364a;border-radius:12px 12px 12px 4px;padding:12px 14px}}
.bubble b{{color:#fff}} .bubble i{{color:#f6c56b}}
.badge{{padding:2px 7px;border-radius:6px;font-weight:600;margin-right:6px}}
.s-pending{{background:#3a3f1d;color:#f0e68c}} .s-approved{{background:#1d3a2a;color:#7ee2a8}}
.s-rejected{{background:#3a1d1d;color:#f28b82}} .s-published{{background:#1d2f3a;color:#8ecbff}}
ul.warn{{margin:10px 0 0;padding:10px 10px 10px 28px;background:#2b2414;border-radius:8px;color:#f6c56b;font-size:13px}}
table{{border-collapse:collapse;width:100%;margin-top:12px;font-size:13px}}
td,th{{border-bottom:1px solid #24364a;padding:8px;text-align:left;vertical-align:top}}
.tag{{background:#3a1d1d;color:#f28b82;border-radius:5px;padding:1px 6px;margin-right:4px;white-space:nowrap}}
h2{{font-size:16px;margin:36px 0 0}}
</style></head><body>
<h1>Telegram drafts: nothing is posted until a person approves it</h1>
<p class="sub">Generated {e(now_iso())} · {len(q.drafts)} drafts · {sum(1 for r in rows if r.blocking)} operators skipped</p>
<div class="grid">{''.join(cards)}</div>
<h2>Skipped operators (not posted)</h2>
<table><tr><th>Row</th><th>Operator</th><th>Flag</th><th>Detail</th></tr>{skipped}</table>
</body></html>""", encoding="utf-8")


# --------------------------------------------------------------------------------------
# Commands
# --------------------------------------------------------------------------------------

def cmd_generate(a):
    csv_path = Path(a.csv)
    register = load_register(Path(a.register)) if a.register else None
    cfg = load_market(a.market)
    rows = [check_row(raw, cfg, register) for raw in load_csv(csv_path)]
    q = Queue(Path(a.out) / "queue.json")
    created: list[Draft] = []
    stamp = now_iso()
    week = dt.date.fromisoformat(a.week_ending) if a.week_ending else dt.date.today()
    campaign = f"fine-print-{a.market.lower()}-{week.isoformat()}"
    llm = AnthropicLLM(env("ANTHROPIC_API_KEY"), os.environ.get("ANTHROPIC_MODEL", "claude-sonnet-5-5")) \
        if a.ai_hook else None

    postable = [r for r in rows if not r.blocking]
    for r in postable:
        notes = [m for _, m in r.flags]
        hook = None
        if llm:
            hook, note = ai_hook(r, cfg, llm)
            notes.append(note)
        text = build_offer_post(r, cfg, campaign, hook)
        locked = [r.wagering_raw] if any(c in LOCKING for c, _ in r.flags) else []
        d = Draft(id=draft_id("offer", r.operator, text), kind="offer", title=f"{r.operator} welcome offer",
                  text=text, warnings=notes, source_lines=[r.line], created_at=stamp, market=a.market,
                  blockers=locked)
        if q.upsert(d):
            created.append(d)

    rankable = [r for r in rows if not any(c in RANK_BLOCKING for c, _ in r.flags)]
    ranked = [r for r in rankable if r.rank_this is not None]
    if ranked:
        text = build_movers_post(ranked, cfg, week)
        excluded = [r.operator or f"row {r.line}" for r in rows if r not in rankable and r.rank_this is not None]
        warns = [f"Left out (failed checks or not in market): {', '.join(excluded)}"] if excluded else []
        warns.append("Ranks are shown exactly as in the source file, so numbers can skip where operators were left out.")
        warns += [f"{r.operator}: no rank this week, left out." for r in rankable if r.rank_this is None]
        d = Draft(id=draft_id("movers", week.isoformat(), text), kind="movers",
                  title=f"Weekly movers, week ending {week.isoformat()}", text=text, warnings=warns,
                  source_lines=[r.line for r in ranked], created_at=stamp, market=a.market)
        if q.upsert(d):
            created.append(d)
    q.save()
    write_report(Path(a.out) / "report.md", rows, created, a.market, csv_path, register is not None)
    write_preview(Path(a.out) / "review.html", q, rows)

    print(f"Read {len(rows)} rows from {csv_path.name} (market {a.market}, register {'on' if register else 'off'}).")
    for r in rows:
        if r.blocking:
            print(f"  SKIP  row {r.line:>2} {r.operator or '—':<18} " +
                  "; ".join(m for c, m in r.flags if c in BLOCKING))
    for d in created:
        print(f"  DRAFT {d.id:<16} {d.title}" + ("  🔒 LOCKED until fixed" if d.blockers else "")
              + (f"  ({len(d.warnings)} note(s) for reviewer)" if d.warnings else ""))
    print(f"\n{len(created)} new draft(s) waiting for approval. Preview: {Path(a.out) / 'review.html'}")


def cmd_list(a):
    q = Queue(Path(a.out) / "queue.json")
    for d in q.drafts:
        lock = " 🔒" if [b for b in d.blockers if b in d.text] else ""
        print(f"{d.status:<10} {d.id:<16} {d.title}{lock}" + (f"   ⚠ {len(d.warnings)}" if d.warnings else ""))


def cmd_show(a):
    d = Queue(Path(a.out) / "queue.json").get(a.id)
    print(json.dumps(asdict(d), ensure_ascii=False, indent=2))


def cmd_approve(a):
    ok, msg = approve(Queue(Path(a.out) / "queue.json"), a.id, a.by)
    print(msg)
    sys.exit(0 if ok else 1)


def cmd_reject(a):
    ok, msg = reject(Queue(Path(a.out) / "queue.json"), a.id, a.by)
    print(msg)
    sys.exit(0 if ok else 1)


def cmd_edit(a):
    q = Queue(Path(a.out) / "queue.json")
    d = q.get(a.id)
    if d.status == "published":
        raise SystemExit("Already published; edit it in Telegram instead.")
    text = Path(a.file).read_text(encoding="utf-8") if a.file else a.text
    if not text:
        raise SystemExit("Give --text or --file.")
    d.text, d.status = text, "pending"
    d.warnings = [w for w in d.warnings if "Edit before approving" not in w] + ["Edited by a person."]
    q.save()
    print(f"Updated {d.id}; back to pending. Remaining banned phrases: {lint(text) or 'none'}")


def cmd_publish(a):
    q = Queue(Path(a.out) / "queue.json")
    todo = [d for d in q.drafts if d.status == "approved"]
    if not todo:
        print("Nothing approved to publish.")
        return
    if a.dry_run:
        for d in todo:
            print(f"--- would publish {d.id} ---\n{d.text}\n")
        return
    tg, channel = Telegram(env("TELEGRAM_BOT_TOKEN")), env("TELEGRAM_CHANNEL_ID")
    for d in todo:
        publish_one(tg, channel, d, q)
        print(f"Published {d.id} -> message {d.telegram_message_id}")
        time.sleep(1.1)  # stay well under Telegram's per-chat rate limit


def cmd_telegram_review(a):
    tg = Telegram(env("TELEGRAM_BOT_TOKEN"))
    n = send_for_review(tg, env("TELEGRAM_REVIEW_CHAT_ID"), Queue(Path(a.out) / "queue.json"))
    print(f"Sent {n} draft(s) to the review chat.")


def cmd_listen(a):
    tg = Telegram(env("TELEGRAM_BOT_TOKEN"))
    channel = env("TELEGRAM_CHANNEL_ID")
    admins = {x.strip() for x in (env("TELEGRAM_ADMIN_IDS", required=False) or "").split(",") if x.strip()}
    if not admins:
        print("Warning: TELEGRAM_ADMIN_IDS not set, anyone in the review chat can approve.")
    offset = None
    print("Listening for Approve/Reject presses. Ctrl+C to stop.")
    while True:
        try:
            updates = tg.call("getUpdates", offset=offset, timeout=30, allowed_updates=["callback_query"])
        except Exception as ex:  # network hiccup: wait and try again
            print(f"  (connection problem: {ex}, retrying in 3 s)")
            time.sleep(3)
            continue
        for upd in updates:
            offset = upd["update_id"] + 1  # mark as handled even if handling fails, so one bad press can't loop
            if "callback_query" in upd:
                try:
                    q = Queue(Path(a.out) / "queue.json")  # reload each time; the CLI may have changed it
                    print(handle_callback(tg, q, upd["callback_query"], admins, channel))
                except (Exception, SystemExit) as ex:
                    print(f"  Error handling a button press ({type(ex).__name__}: {ex}). Still listening.")
        if a.once:
            return


def cmd_clear_presses(a):
    """Drop any button presses Telegram is still holding (e.g. from a test run), so they can't fire later."""
    tg = Telegram(env("TELEGRAM_BOT_TOKEN"))
    pending = tg.call("getUpdates", offset=-1, timeout=0)
    if pending:
        tg.call("getUpdates", offset=pending[-1]["update_id"] + 1, timeout=0)
    print("Cleared old button presses. Telegram is ready for a fresh run.")


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):  # Windows consoles default to cp1252
        try:
            stream.reconfigure(encoding="utf-8")
        except Exception:
            pass
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--out", default="out", help="output folder (queue, preview, report)")
    sub = p.add_subparsers(dest="cmd", required=True)

    g = sub.add_parser("generate")
    g.add_argument("--csv", default="data/gambleguru-sample-bonuses.xlsx", help=".xlsx or .csv")
    g.add_argument("--market", default="UK", help="market code from markets.json (default UK)")
    g.add_argument("--ai-hook", action="store_true",
                   help="add an AI-written intro line per offer (Claude API; checked by code, then by a person)")
    g.add_argument("--register", help="regulator register export (CSV with account number + status columns)")
    g.add_argument("--week-ending", help="YYYY-MM-DD for the movers post (default: today)")
    g.set_defaults(fn=cmd_generate)

    sub.add_parser("list").set_defaults(fn=cmd_list)
    s = sub.add_parser("show"); s.add_argument("id"); s.set_defaults(fn=cmd_show)
    for name, fn in (("approve", cmd_approve), ("reject", cmd_reject)):
        s = sub.add_parser(name); s.add_argument("id"); s.add_argument("--by", default=os.environ.get("USER") or os.environ.get("USERNAME") or "cli")
        s.set_defaults(fn=fn)
    s = sub.add_parser("edit"); s.add_argument("id"); s.add_argument("--text"); s.add_argument("--file")
    s.set_defaults(fn=cmd_edit)
    s = sub.add_parser("publish"); s.add_argument("--dry-run", action="store_true"); s.set_defaults(fn=cmd_publish)
    sub.add_parser("telegram-review").set_defaults(fn=cmd_telegram_review)
    s = sub.add_parser("listen"); s.add_argument("--once", action="store_true"); s.set_defaults(fn=cmd_listen)
    sub.add_parser("clear-presses", help="forget old Telegram button presses before a fresh run").set_defaults(
        fn=cmd_clear_presses)

    a = p.parse_args(argv)
    load_dotenv()
    try:
        a.fn(a)
    except KeyboardInterrupt:  # Ctrl+C is the normal way to stop `listen`
        print("\nStopped listening.")


if __name__ == "__main__":
    main()
