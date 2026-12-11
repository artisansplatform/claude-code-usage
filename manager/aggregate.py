#!/usr/bin/env python3
"""Combine everyone's shared report-YYYY-MM.json files into one team snapshot.

Usage: python3 aggregate.py <folder-or-zip> [--month YYYY-MM] [--out team-summary.md]
Reports are found at any depth: loose .json files, member folders, member zips,
and zips inside a zip. Zips are read in memory, never extracted. Anything under a
snapshots/ folder is skipped (it is a copy of the report). The .md reports are
for reading; this consumes only the shared-safe .json.
With --month, reports for any other month are left out and listed, and so are
members who only sent another month. Folders and zips with no report are always
listed.

Schema 2.0 files (collector 0.2.0+; the skill copies the collector's shared.json
verbatim) are read by fixed paths. Older free-form files get a best-effort read
and are marked "old schema": their keys differ per member and their numbers are
not comparable (whole-session main-thread tokens), so their token and context
columns stay empty. They did not know the office holidays, so their usage % is
recomputed here from holidays.txt and shown with a "~": active weekdays, capped
at the workdays, over workdays. It can read high for someone who worked a holiday.
One row per (member, window start); a schema 2.0 file wins over an old one, a
finished report (llm block filled) over a raw shared.json, then the newer
generated_at.
Per the README ground rules: this table is for spotting shared training needs
and celebrating wins, not for ranking people.
"""

import argparse
import io
import json
import re
import sys
import zipfile
from datetime import date, timedelta
from pathlib import Path

HOLIDAYS_FILE = Path(__file__).resolve().parent.parent / "holidays.txt"
MAX_ZIP_DEPTH = 4
MAX_JSON_BYTES = 5 * 1024 * 1024
MAX_ZIP_BYTES = 200 * 1024 * 1024

COLUMNS = ["Member", "Window", "Usage % (holiday-adjusted)", "Active wd", "Prompts",
           "Sessions", "Output M", "Context re-read B (main+subagents)", "Median ctx K",
           "Long-ctx prompts %", "Cold resumes", "Opus % of output", "Prompt score %",
           "Plan %", "Delegate %", "Safety items", "Retention off?"]

# Old free-form reports: the key paths members' reports actually used, first hit wins.
OLD_SCHEMA_PATHS = {
    "Prompts": ["headline.prompts_total", "headline.prompts",
                "headline.prompts_in_sessions"],
    "Sessions": ["headline.sessions"],
    "Prompt score %": ["prompt_quality.overall_pct"],
    "Plan %": ["working_style.plan_mode_session_pct", "style.plan_mode_pct",
               "plan_mode_session_pct"],
    "Delegate %": ["working_style.delegation_session_pct", "style.delegation_pct",
                   "delegation_session_pct"],
    "Safety items": ["security.flags_total"],
    "Retention off?": ["security.data_retention_attestation.answer",
                       "security.data_retention_attestation",
                       "security.attestation.answer",
                       "data_retention_attestation.answer",
                       "data_retention_attestation"],
}
# Same idea for usage. headline.active_days is not used: it can include weekends.
OLD_USAGE_PATHS = ["headline.usage_pct", "headline.monthly_usage_pct",
                   "headline.usage_pct_sessions"]
OLD_ACTIVE_WD_PATHS = ["headline.active_workdays", "headline.active_workdays_sessions",
                       "session_based_supplement.weekdays_with_a_session"]


def get(d, path):
    """Value at a dotted path in nested dicts, or None."""
    for part in path.split("."):
        if not isinstance(d, dict):
            return None
        d = d.get(part)
    return d


def num(v):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def scaled(v, div, nd):
    v = num(v)
    if v is None:
        return None
    return int(round(v / div)) if nd == 0 else round(v / div, nd)


def total(*vals):
    vals = [num(v) for v in vals]
    return None if all(v is None for v in vals) else sum(v or 0 for v in vals)


def window_label(w):
    w = w if isinstance(w, dict) else {}
    if not w.get("from"):
        return None
    label = f"{w['from']}..{w['to']}" if w.get("to") else str(w["from"])
    return label + " (partial)" if w.get("partial") or w.get("partial_month") else label


def opus_share(shares):
    if not isinstance(shares, dict) or not shares:
        return None
    return round(sum(num(v) or 0 for m, v in shares.items() if "opus" in str(m).lower()), 1)


def row_v2(d):
    """Schema 2.0: every column from a fixed path."""
    active = get(d, "headline.active_workdays")
    workdays = get(d, "window.workdays_excl_holidays")
    output = total(get(d, "tokens.main.output"), get(d, "tokens.subagents.output"))
    reread = total(get(d, "tokens.main.cache_read"), get(d, "tokens.subagents.cache_read"))
    return {
        "Member": d.get("member"),
        "Window": window_label(d.get("window")),
        "Usage % (holiday-adjusted)": get(d, "headline.usage_pct"),
        "Active wd": f"{active}/{workdays}" if num(active) is not None
        and num(workdays) is not None else active,
        "Prompts": get(d, "headline.prompts_total"),
        "Sessions": get(d, "headline.sessions"),
        "Output M": scaled(output, 1e6, 1),
        "Context re-read B (main+subagents)": scaled(reread, 1e9, 2),
        "Median ctx K": scaled(get(d, "context_hygiene.median_context_at_prompt"), 1e3, 0),
        "Long-ctx prompts %": get(d, "context_hygiene.long_context_prompts.pct_of_prompts"),
        "Cold resumes": get(d, "context_hygiene.cold_resume_prompts.count"),
        "Opus % of output": opus_share(get(d, "tokens.model_output_share_pct")),
        "Prompt score %": get(d, "llm.prompt_quality.overall_pct"),
        "Plan %": get(d, "working_style.plan_mode_session_pct"),
        "Delegate %": get(d, "working_style.delegation_session_pct"),
        "Safety items": get(d, "security.flags_total"),
        "Retention off?": get(d, "security.data_retention_attestation.answer"),
        "_output": output, "_reread": reread,
    }


def load_holidays(path):
    """Dates in holidays.txt: one YYYY-MM-DD per line, '#' comments allowed."""
    days = set()
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except OSError as e:
        print(f"warning: no holiday list ({e}); usage % is not holiday-adjusted",
              file=sys.stderr)
        return days
    for line in lines:
        text = line.split("#", 1)[0].strip()
        if text:
            try:
                days.add(date.fromisoformat(text))
            except ValueError:
                print(f"warning: holidays.txt: not a date: {text}", file=sys.stderr)
    return days


def first_num(d, paths):
    return next((v for v in (num(get(d, p)) for p in paths) if v is not None), None)


def old_usage(d, holidays):
    """(usage %, active workdays) of an old report, adjusted for office holidays."""
    raw = first_num(d, OLD_USAGE_PATHS)
    active = first_num(d, OLD_ACTIVE_WD_PATHS)
    try:
        start = date.fromisoformat(str(get(d, "window.from")))
        end = date.fromisoformat(str(get(d, "window.to")))
    except ValueError:
        return (None if raw is None else f"{raw} raw"), active
    weekdays = [day for day in (start + timedelta(n) for n in range((end - start).days + 1))
                if day.weekday() < 5]
    workdays = sum(day not in holidays for day in weekdays)
    if active is None and raw is not None:
        active = round(raw * len(weekdays) / 100)
    if active is None or not workdays:
        return (None if raw is None else f"{raw} raw"), active
    capped = min(active, workdays)
    return f"~{100 * capped / workdays:.1f}", f"~{capped}/{workdays}"


def row_old(d, holidays):
    """Pre-2.0 free-form report: best effort over the keys members used."""
    row = {c: None for c in COLUMNS}
    row.update({"Member": f"{d.get('member')} (old schema)",
                "Window": window_label(d.get("window")),
                "_output": None, "_reread": None})
    for col, paths in OLD_SCHEMA_PATHS.items():
        for path in paths:
            v = get(d, path)
            if v is not None and not isinstance(v, (dict, list)):
                row[col] = v
                break
    row["Usage % (holiday-adjusted)"], row["Active wd"] = old_usage(d, holidays)
    return row


def zip_entries(data, label, depth):
    """(path, json text or None) per file in a zip, including zips inside it."""
    try:
        with zipfile.ZipFile(data) as z:
            for info in sorted(z.infolist(), key=lambda i: i.filename):
                if info.is_dir():
                    continue
                path = f"{label}/{info.filename.replace(chr(92), '/')}"
                try:
                    yield from file_entries(path, info.file_size,
                                            lambda: z.read(info), depth)
                except Exception as e:
                    print(f"skip {path}: {e}", file=sys.stderr)
    except zipfile.BadZipFile as e:
        print(f"skip {label}: {e}", file=sys.stderr)


def file_entries(path, size, read, depth=0):
    """One file: (path, json text), the contents of a zip, or (path, None)."""
    low = path.lower()
    name = low.rsplit("/", 1)[-1]
    if ("__macosx/" in low or "snapshots/" in low or name.startswith("._")
            or name == ".ds_store"):
        return
    if low.endswith(".zip"):
        yield path, None
        if depth >= MAX_ZIP_DEPTH or size > MAX_ZIP_BYTES:
            print(f"skip {path}: zip too large or nested too deep", file=sys.stderr)
            return
        yield from zip_entries(io.BytesIO(read()), path, depth + 1)
    elif low.endswith(".json"):
        if size > MAX_JSON_BYTES:
            print(f"skip {path}: too large for a report", file=sys.stderr)
            yield path, None
            return
        yield path, read().decode("utf-8-sig")
    else:
        yield path, None


def report_entries(source):
    """(path, json text or None) for every file under a folder, or in one zip."""
    src = Path(source)
    if src.is_file() and src.suffix.lower() == ".zip":
        yield from file_entries(src.name, src.stat().st_size, src.read_bytes)
        return
    if not src.is_dir():
        sys.exit(f"not a folder or .zip: {source}")
    for f in sorted(p for p in src.rglob("*") if p.is_file()):
        path = f.relative_to(src).as_posix()
        try:
            yield from file_entries(path, f.stat().st_size, f.read_bytes)
        except Exception as e:
            print(f"skip {path}: {e}", file=sys.stderr)


def parents(path):
    """Every folder and zip that holds this path, outermost first."""
    parts = path.split("/")
    return ["/".join(parts[:n]) for n in range(1, len(parts))]


def cell(v):
    return "-" if v is None else str(v)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("reports", help="folder or .zip with the members' reports")
    ap.add_argument("--month", metavar="YYYY-MM",
                    help="keep only this month's reports and list the rest")
    ap.add_argument("--out", default="team-summary.md")
    args = ap.parse_args()
    if args.month and not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", args.month):
        ap.error("--month must look like 2026-11")
    holidays = load_holidays(HOLIDAYS_FILE)

    best = {}   # (member, window start) -> (rank, label, row)
    containers, with_report = set(), set()
    months, names = {}, {}   # member key -> months sent / name as written
    for label, text in report_entries(args.reports):
        if label.lower().endswith(".zip"):
            containers.add(label)
        containers.update(parents(label)[-1:])
        if text is None:
            continue
        try:
            data = json.loads(text)
        except Exception as e:
            print(f"skip {label}: {e}", file=sys.stderr)
            continue
        if not isinstance(data, dict) or not data.get("member"):
            print(f"skip {label}: not a member report", file=sys.stderr)
            continue
        v2 = str(data.get("schema_version", "")).startswith("2.")
        with_report.update(parents(label))
        start = str(get(data, "window.from"))
        member = " ".join(str(data["member"]).split())
        names.setdefault(member.casefold(), member)
        month = start[:7] if get(data, "window.from") else "undated"
        months.setdefault(member.casefold(), set()).add(month)
        if args.month and month != args.month:
            print(f"wrong month: {label} is {month}", file=sys.stderr)
            continue
        row = row_v2(data) if v2 else row_old(data, holidays)
        row["_v2"] = v2
        key = (member.casefold(), start)
        # a finished report (llm block filled) beats a raw shared.json copy
        filled = v2 and any(v is not None for v in (data.get("llm") or {}).values())
        rank = (v2, filled, str(data.get("generated_at") or ""),
                label.rsplit("/", 1)[-1].startswith("report-"))
        if key in best:
            kept = max(best[key], (rank, label, row), key=lambda t: t[0])
            dropped = best[key] if kept is not best[key] else (rank, label, row)
            print(f"skip {dropped[1]}: duplicate of {kept[1]}", file=sys.stderr)
            best[key] = kept
        else:
            best[key] = (rank, label, row)
    if not best:
        sys.exit("no readable report .json found" + (f" for {args.month}" if args.month
                                                     else ""))

    rows = [r for _, _, r in sorted(best.values(),
                                    key=lambda t: (str(t[2]["Member"]).casefold(),
                                                   str(t[2]["Window"])))]
    lines = ["| " + " | ".join(COLUMNS) + " |",
             "|" + "|".join("---" for _ in COLUMNS) + "|"]
    for r in rows:
        lines.append("| " + " | ".join(cell(r.get(c)) for c in COLUMNS) + " |")

    v2_rows = [r for r in rows if r["_v2"]]
    old_rows = len(rows) - len(v2_rows)
    output = sum(num(r["_output"]) or 0 for r in v2_rows)
    reread = sum(num(r["_reread"]) or 0 for r in v2_rows)
    summary = [
        f"Team totals ({len(rows)} rows): prompts {sum(num(r['Prompts']) or 0 for r in rows)}"
        f" | sessions {sum(num(r['Sessions']) or 0 for r in rows)}"
        f" | output {output / 1e6:.1f}M | context re-read {reread / 1e9:.2f}B"
        f" (tokens: schema 2.0 rows only)",
        f"Old-schema rows: {old_rows} (best-effort read; not comparable with 2.0 rows;"
        f" ~ = usage adjusted here from holidays.txt)",
    ]
    if args.month:
        late = [f"{names[m]} (sent {', '.join(sorted(sent))})"
                for m, sent in sorted(months.items()) if args.month not in sent]
        if late:
            summary.append(f"No {args.month} report, another month sent instead: "
                           + "; ".join(late))
    empty = sorted(c for c in containers - with_report
                   if not any(c.startswith(o + "/") for o in containers - with_report))
    if empty:
        summary.append("No report inside: " + "; ".join(empty))
    windows = {r["Window"] for r in rows}
    if len(windows) > 1:
        summary.append(f"Note: rows cover {len(windows)} different windows; check the "
                       f"Window column before comparing"
                       + ("." if args.month else ", or pass --month YYYY-MM."))
    Path(args.out).write_text("\n".join(lines) + "\n\n" + "\n\n".join(summary) + "\n",
                              encoding="utf-8")
    print(f"{len(rows)} reports -> {args.out}")
    for s in summary:
        print(s)


if __name__ == "__main__":
    main()
