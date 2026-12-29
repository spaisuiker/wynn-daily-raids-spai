"""Post daily Wynncraft raid stats (players + guilds) to a Discord webhook.

Once a day, after the reset hour (18:00 Europe/Amsterdam by default), this
fetches the raid leaderboards from the Wynncraft API, compares them with the
snapshot saved at the previous reset and posts the difference per raid as two
table images. GitHub Actions runs it on a schedule.

    python daily_raids.py            # fetch, post to Discord, save snapshot
    python daily_raids.py --dry-run  # fetch and write the images to out/ only
    python daily_raids.py --dry-run --year  # same, plus a preview of the yearly post

On the last reset of the year (December 31) it also posts the totals of the year.

Settings are environment variables, see .github/workflows/daily-raids.yml.
"""
import io
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
from PIL import Image, ImageDraw, ImageFont

# short name -> (full name, leaderboard prefix in the Wynncraft API)
ALL_RAIDS = {
    "TNA": ("The Nameless Anomaly", "nameless"),
    "NOTG": ("Nest of the Grootslangs", "grootslang"),
    "TCC": ("The Canyon Colossus", "colossus"),
    "NOL": ("Orphion's Nexus of Light", "orphion"),
    "WTP": ("The Wartorn Palace", "fruma"),
}


def env_int(name, default):
    return int(os.environ.get(name) or default)


def env_raids():
    names = [n.strip().upper() for n in (os.environ.get("RAIDS") or "TNA").split(",") if n.strip()]
    names = ["WTP" if n == "TWP" else n for n in names]  # old name of the Wartorn Palace
    unknown = [n for n in names if n not in ALL_RAIDS]
    if unknown or not names:
        sys.exit(f"Invalid RAIDS setting {os.environ.get('RAIDS')!r}. Choose from: {', '.join(ALL_RAIDS)}")
    return [(n, *ALL_RAIDS[n]) for n in names]


RAIDS = env_raids()  # raids to post, e.g. RAIDS="TNA" or RAIDS="TNA,NOTG"
TZ = ZoneInfo(os.environ.get("TIMEZONE") or "Europe/Amsterdam")
RESET_HOUR = env_int("RESET_HOUR", 18)  # local hour at which a new raid day starts
PLAYER_LIMIT = env_int("PLAYER_LIMIT", 1000)  # players tracked per raid (max 1000)
GUILD_LIMIT = env_int("GUILD_LIMIT", 100)  # guilds tracked per raid (max 1000)
SHOW_PLAYERS = env_int("SHOW_PLAYERS", 50)  # rows in the player image
SHOW_GUILDS = env_int("SHOW_GUILDS", 20)  # rows in the guild image

ROOT = Path(__file__).resolve().parent
SNAPSHOT = ROOT / "data" / "snapshot.json"
YEAR_SEED = "year_{year}.json"  # optional: baselines from before the yearly post existed
OUT_DIR = ROOT / "out"
API = "https://api.wynncraft.com/v3/leaderboards/{board}?resultLimit={limit}"
USER_AGENT = "wynn-daily-raids (github.com/actions)"


# ---------------------------------------------------------------- Wynncraft API

def fetch_board(board, limit):
    """Return {uuid: {name, rank, score, comp, gambits}} for one leaderboard."""
    url = API.format(board=board, limit=limit)
    for attempt in range(5):
        r = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=60)
        if r.status_code == 429:
            time.sleep(int(r.headers.get("ratelimit-reset", 30)) + 1)
            continue
        if r.status_code >= 500:
            time.sleep(10 * (attempt + 1))
            continue
        r.raise_for_status()
        entries = {}
        for rank, e in r.json().items():
            if e.get("restricted"):  # hidden profiles show up as "redacted", can't be tracked
                continue
            meta = e.get("metadata") or {}
            entries[e["uuid"]] = {
                "name": e["name"],
                "rank": int(rank),
                "score": e.get("score", 0),
                "comp": meta.get("completions", 0),
                "gambits": meta.get("gambits", 0),
            }
        return entries
    raise RuntimeError(f"Wynncraft API keeps failing for {board}")


def daily_rows(today, previous):
    """All players/guilds that did runs since the previous snapshot, best first."""
    rows = []
    for uuid, cur in today.items():
        old = previous.get(uuid)
        if old is None:  # was not in yesterday's tracked top, no baseline
            continue
        score, comp, gambits = cur["score"] - old[0], cur["comp"] - old[1], cur["gambits"] - old[2]
        if comp <= 0:
            continue
        rows.append({"rank": cur["rank"], "name": cur["name"], "score": score, "comp": comp, "gambits": gambits})
    rows.sort(key=lambda r: (-r["comp"], -r["score"], r["name"].lower()))
    return rows


# ---------------------------------------------------------------- raid days

def last_reset(now):
    """The most recent RESET_HOUR:00 in local time, at or before now."""
    local = now.astimezone(TZ)
    reset = local.replace(hour=RESET_HOUR, minute=0, second=0, microsecond=0)
    return reset if local >= reset else reset - timedelta(days=1)


def reset_due(previous, now):
    """True when no snapshot was taken since the last reset."""
    return datetime.fromisoformat(previous["taken_at"]) < last_reset(now)


def period_label(previous_iso, now, interim):
    """Name a period after the local date of the reset that ends it (YYYY-MM-DD)."""
    start = datetime.fromisoformat(previous_iso).astimezone(TZ)
    first = start.date() + timedelta(days=1) if start.hour >= RESET_HOUR else start.date()
    if interim:  # the day is still running
        return first.isoformat()
    last = last_reset(now).date()
    if last <= first:
        return first.isoformat()
    # a run was missed, so this covers more than one day
    return f"{first} – {last}"


# ---------------------------------------------------------------- raid years

def raid_year(now):
    """The year of the raid day that is running now (after the Dec 31 reset: next year)."""
    return (last_reset(now).date() + timedelta(days=1)).year


def load_year(previous):
    """Year state: the first [score, comp, gambits] seen this year per player/guild."""
    if "year" in previous:
        return previous["year"]
    taken = datetime.fromisoformat(previous["taken_at"])
    seed = ROOT / YEAR_SEED.format(year=raid_year(taken))
    if seed.exists():
        return json.loads(seed.read_text(encoding="utf-8"))
    return new_year(previous["boards"], taken)


def new_year(boards, now):
    since = now.astimezone(TZ).date().isoformat()
    return {"year": raid_year(now), "since": {b: since for b in boards}, "boards": boards}


def track_newcomers(year, boards, now):
    """Give players, guilds and raids that weren't tracked yet a baseline from now on."""
    today = now.astimezone(TZ).date().isoformat()
    for board, entries in boards.items():
        year["since"].setdefault(board, today)
        known = year["boards"].setdefault(board, {})
        for uuid, values in entries.items():
            known.setdefault(uuid, values)


# ---------------------------------------------------------------- image

SS = 2  # draw at twice the size and scale down, for smooth edges
DAILY_THEME = {
    "page": (13, 15, 20),
    "card": (22, 25, 33),
    "row_alt": (28, 32, 42),
    "divider": (52, 58, 74),
    "accent": (167, 139, 250),
    "text": (226, 230, 238),
    "muted": (128, 137, 156),
    "border": None,
}
YEAR_THEME = {  # gold on burgundy
    "page": (18, 9, 13),
    "card": (38, 18, 26),
    "row_alt": (50, 25, 34),
    "divider": (112, 74, 58),
    "accent": (245, 196, 94),
    "text": (250, 240, 226),
    "muted": (184, 150, 146),
    "border": (150, 112, 58),
}

FONTS = {
    False: ["DejaVuSans.ttf", "LiberationSans-Regular.ttf", "segoeui.ttf", "arial.ttf"],
    True: ["DejaVuSans-Bold.ttf", "LiberationSans-Bold.ttf", "segoeuib.ttf", "arialbd.ttf"],
}


def font(size, bold=False):
    for name in FONTS[bold]:
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            pass
    return ImageFont.load_default(size)


HEADERS = ["#", "LB Rank", "Name", "Score", "Runs", "Gambits", "Gambits/Run"]
NAME_COL = 2
RUNS_COL = 4


def table_cells(rows):
    return [
        [
            str(i),
            str(r["rank"]),
            r["name"],
            f"+{r['score']:,}",
            f"{r['comp']:,}",
            f"{r['gambits']:,}",
            f"{r['gambits'] / r['comp']:.2f}",
        ]
        for i, r in enumerate(rows, 1)
    ]


def render_table(heading, subtitle, rows, theme=DAILY_THEME):
    """Draw a table as a rounded card with a heading; returns PNG bytes."""
    s = SS
    f_heading, f_sub = font(40 * s, bold=True), font(24 * s)
    f_head = font(20 * s, bold=True)
    f_cell, f_bold = font(28 * s), font(28 * s, bold=True)
    margin, pad, row_h, top_h = 28 * s, 20 * s, 58 * s, 128 * s
    labels = [h.upper() for h in HEADERS]
    cells = table_cells(rows)

    widths = [
        max([f_head.getlength(label)] + [f_bold.getlength(row[i]) for row in cells]) + 2 * pad
        for i, label in enumerate(labels)
    ]
    widths[NAME_COL] += 32 * s  # a bit of air between the name and the numbers
    heading_w = max(f_heading.getlength(heading), f_sub.getlength(subtitle)) + 2 * pad + 40 * s
    if heading_w > sum(widths):
        widths[NAME_COL] += heading_w - sum(widths)
    widths = [int(w) for w in widths]
    card_w = sum(widths)
    card_h = top_h + row_h * (len(cells) + 1) + pad
    width, height = card_w + 2 * margin, card_h + 2 * margin

    img = Image.new("RGB", (width, height), theme["page"])
    d = ImageDraw.Draw(img)
    x0, y0 = margin, margin
    d.rounded_rectangle([x0, y0, x0 + card_w, y0 + card_h], radius=22 * s, fill=theme["card"],
                        outline=theme["border"], width=2 * s if theme["border"] else 0)

    # heading with an accent bar
    d.rounded_rectangle([x0 + pad, y0 + 30 * s, x0 + pad + 7 * s, y0 + 102 * s], radius=4 * s, fill=theme["accent"])
    d.text((x0 + pad + 24 * s, y0 + 28 * s), heading, font=f_heading, fill=theme["text"], anchor="lt")
    d.text((x0 + pad + 24 * s, y0 + 80 * s), subtitle, font=f_sub, fill=theme["muted"], anchor="lt")

    def draw_cell(i, x, w, y, value, fnt, color):
        mid = y + row_h / 2
        if i == 0:
            d.text((x + w / 2, mid), value, font=fnt, fill=color, anchor="mm")
        elif i == NAME_COL:
            d.text((x + pad, mid), value, font=fnt, fill=color, anchor="lm")
        else:
            d.text((x + w - pad, mid), value, font=fnt, fill=color, anchor="rm")

    y = y0 + top_h
    x = x0
    for i, (label, w) in enumerate(zip(labels, widths)):
        draw_cell(i, x, w, y, label, f_head, theme["accent"] if i == RUNS_COL else theme["muted"])
        x += w
    y += row_h
    d.line([x0 + pad, y, x0 + card_w - pad, y], fill=theme["divider"], width=2 * s)

    for n, values in enumerate(cells):
        if n % 2:
            d.rounded_rectangle([x0 + 10 * s, y + 3 * s, x0 + card_w - 10 * s, y + row_h - 3 * s],
                                radius=12 * s, fill=theme["row_alt"])
        x = x0
        for i, (value, w) in enumerate(zip(values, widths)):
            if i == RUNS_COL:
                draw_cell(i, x, w, y, value, f_bold, theme["accent"])
            elif i in (0, 1):
                draw_cell(i, x, w, y, value, f_cell, theme["muted"])
            else:
                draw_cell(i, x, w, y, value, f_cell, theme["text"])
            x += w
        y += row_h

    img = img.resize((width // s, height // s), Image.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, "PNG", optimize=True)
    return buf.getvalue()


# ---------------------------------------------------------------- Discord

def post_to_discord(webhook, content, images):
    """images: list of (filename, png bytes); Discord allows 10 per message."""
    payload = {"content": content, "allowed_mentions": {"parse": []}}
    files = {f"files[{i}]": (name, png, "image/png") for i, (name, png) in enumerate(images)}
    for _ in range(5):
        if files:
            r = requests.post(webhook, data={"payload_json": json.dumps(payload)}, files=files, timeout=60)
        else:
            r = requests.post(webhook, json=payload, timeout=60)
        if r.status_code == 429:
            time.sleep(float(r.json().get("retry_after", 2)) + 0.5)
            continue
        r.raise_for_status()
        return
    raise RuntimeError("Discord keeps rate limiting the webhook")


# ---------------------------------------------------------------- main

def build_messages(boards, previous, now, interim):
    label = period_label(previous["taken_at"], now, interim)
    slug = label.replace(" – ", "_to_")
    since = datetime.fromisoformat(previous["taken_at"]).astimezone(TZ)
    messages = []
    for short, full, key in RAIDS:
        images = []
        guilds = daily_rows(boards[f"{key}SrGuilds"], previous["boards"].get(f"{key}SrGuilds", {}))
        players = daily_rows(boards[f"{key}SrPlayers"], previous["boards"].get(f"{key}SrPlayers", {}))
        if guilds:
            shown = guilds[:SHOW_GUILDS]
            subtitle = f"{label}  ·  top {len(shown)} of {len(guilds)} guilds"
            images.append((f"{short}_guilds_{slug}.png", render_table(f"{short} Guild Raids", subtitle, shown)))
        if players:
            shown = players[:SHOW_PLAYERS]
            subtitle = f"{label}  ·  top {len(shown)} of {len(players)} players"
            images.append((f"{short}_players_{slug}.png", render_table(f"{short} Player Raids", subtitle, shown)))
        if images:
            if interim:
                line = f"Daily raids for **{label}** so far (since {since:%Y-%m-%d %H:%M}, manual run)"
            else:
                line = f"Daily raids for **{label}**"
            # counted over everyone tracked, not just the rows in the images
            totals = (
                f"Total completions{' so far' if interim else ''}: "
                f"**{sum(r['comp'] for r in guilds):,}** by the top {GUILD_LIMIT} guilds, "
                f"**{sum(r['comp'] for r in players):,}** by the top {PLAYER_LIMIT} players"
            )
            messages.append((f"## {full} ({short})\n{line}\n{totals}", images))
    if not messages:
        names = ", ".join(short for short, _, _ in RAIDS)
        messages.append((f"No {names} raid runs found for **{label}**{' so far' if interim else ''}.", []))
    return messages


def build_year_messages(boards, year):
    label = year["year"]
    messages = []
    for short, full, key in RAIDS:
        guilds = daily_rows(boards[f"{key}SrGuilds"], year["boards"].get(f"{key}SrGuilds", {}))
        players = daily_rows(boards[f"{key}SrPlayers"], year["boards"].get(f"{key}SrPlayers", {}))
        since = year["since"].get(f"{key}SrPlayers", "")
        partial = since > f"{label}-01-01"  # tracking started during the year
        period = f"Since {since}" if partial else f"Year {label}"
        images = []
        for kind, rows, show in (("Guild", guilds, SHOW_GUILDS), ("Player", players, SHOW_PLAYERS)):
            if rows:
                shown = rows[:show]
                subtitle = f"{period}  ·  top {len(shown)} of {len(rows)} {kind.lower()}s"
                png = render_table(f"{short} {kind} Raids {label}", subtitle, shown, YEAR_THEME)
                images.append((f"{short}_{kind.lower()}s_year_{label}.png", png))
        if images:
            line = f"Yearly raids for **{label}**"
            if partial:
                line += f" (tracked since {since})"
            totals = (
                f"Total completions: **{sum(r['comp'] for r in guilds):,}** by the top {GUILD_LIMIT} guilds, "
                f"**{sum(r['comp'] for r in players):,}** by the top {PLAYER_LIMIT} players"
            )
            messages.append((f"## {full} ({short}): {label}\n{line}\n{totals}", images))
    return messages


def main():
    dry_run = "--dry-run" in sys.argv
    # one or more webhook URLs, one per line, to post in several channels
    webhooks = os.environ.get("DISCORD_WEBHOOK_URL", "").split()
    if not webhooks and not dry_run:
        sys.exit("DISCORD_WEBHOOK_URL is not set (add it as a GitHub Actions secret)")
    now = datetime.now(timezone.utc)
    previous = json.loads(SNAPSHOT.read_text(encoding="utf-8")) if SNAPSHOT.exists() else None

    # A manual "Run workflow" click posts the numbers so far and keeps the daily baseline,
    # unless a reset is due: then it does the daily post the schedule would have done.
    manual = os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch"
    due = previous is not None and reset_due(previous, now)
    interim = manual and not due

    # The schedule fires several times around the reset (GitHub can delay or drop runs);
    # only the first run after the reset posts.
    if previous and not manual and not dry_run and not due:
        taken = datetime.fromisoformat(previous["taken_at"]).astimezone(TZ)
        print(f"Nothing to do: last snapshot {taken:%Y-%m-%d %H:%M} is newer than the last reset "
              f"({last_reset(now):%Y-%m-%d %H:%M} {TZ.key}).")
        return

    boards = {}
    for short, _, key in RAIDS:
        boards[f"{key}SrPlayers"] = fetch_board(f"{key}SrPlayers", PLAYER_LIMIT)
        boards[f"{key}SrGuilds"] = fetch_board(f"{key}SrGuilds", GUILD_LIMIT)
        print(f"{short}: {len(boards[f'{key}SrPlayers'])} players, {len(boards[f'{key}SrGuilds'])} guilds")

    if previous is None:
        messages = [(
            "First snapshot saved. From now on the daily raids are posted here every day "
            "after the gambit reset.",
            [],
        )]
    else:
        messages = build_messages(boards, previous, now, interim)

    values = {
        board: {uuid: [e["score"], e["comp"], e["gambits"]] for uuid, e in entries.items()}
        for board, entries in boards.items()
    }
    year = load_year(previous) if previous else new_year(values, now)
    year_over = not interim and raid_year(now) > year["year"]
    if year_over or (dry_run and "--year" in sys.argv):
        messages += build_year_messages(boards, year)
    if year_over:
        year = new_year(values, now)
    else:
        track_newcomers(year, values, now)

    if dry_run:
        OUT_DIR.mkdir(exist_ok=True)
        for content, images in messages:
            print(content)
            for name, png in images:
                (OUT_DIR / name).write_bytes(png)
                print(f"  wrote out/{name} ({len(png) // 1024} KB)")
        return

    for webhook in webhooks:
        for content, images in messages:
            post_to_discord(webhook, content, images)
            time.sleep(1)

    if previous is None or not interim:
        snapshot = {
            "taken_at": now.isoformat(timespec="seconds"),
            "boards": values,
            "year": year,
        }
        SNAPSHOT.parent.mkdir(exist_ok=True)
        SNAPSHOT.write_text(json.dumps(snapshot, separators=(",", ":")), encoding="utf-8")
        print(f"Saved snapshot {snapshot['taken_at']}")


if __name__ == "__main__":
    main()
