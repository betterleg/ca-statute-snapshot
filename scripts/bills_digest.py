#!/usr/bin/env python3
"""Daily summary of bill changes, as Markdown, for the "Daily bill changes" GitHub issue (subscribers get it by email).

  python scripts/bills_digest.py --bills bills --old OLD_INDEX.json --out digest.md

OLD_INDEX.json is bills/index.json as it was before today's run (the workflow saves it with git show). Reads today's
bills/changes/latest.json and the bill files, and writes nothing (an empty file) when no bill changed. Standard library only.
"""
import argparse, datetime as dt, json, pathlib, re, urllib.parse

TRACKER = "https://betterleg.github.io/housing-laws-navigator/tracker.html"
LEGINFO = "https://leginfo.legislature.ca.gov/faces/billNavClient.xhtml?bill_id={}"
CODE = {"GOV": "Gov.", "HSC": "H&S", "PRC": "PRC"}
MAX_PER_GROUP = 60


def label(key):
    s, b = key.split()
    m = re.match(r"([A-Z]+)(\d+)", b)
    return (f"{m.group(1)} {m.group(2)}" if m else b), s


def fmt_date(d):
    try: return dt.date.fromisoformat(d).strftime("%b %-d")
    except ValueError: return d


def secs(r):
    ss = r.get("sections") or (r.get("amended_out") or {}).get("sections", [])
    seen, out = set(), []
    for s in ss:
        k = (s["code"], s["sec"])
        if k in seen: continue
        seen.add(k); out.append(f'{CODE.get(s["code"], s["code"])} {s["sec"]}')
    txt = ", ".join(out[:6]) + (f" +{len(out) - 6}" if len(out) > 6 else "")
    men = r.get("mentions")
    if men and not r.get("sections"):   # changes no tracked section yet (e.g. an intent bill)
        cited = ", ".join(f'{CODE.get(s["code"], s["code"])} {s["sec"]}' for s in men.get("sections", [])[:6])
        refs = ", ".join(f'{b["bill"]} ({b["year"]})' for b in men.get("bills", []))
        return "Mentions only: " + "; ".join(filter(None, [", ".join(n["name"] for n in men.get("names", [])), cited, refs]))
    return txt


def head(key, r):
    lab, s = label(key)
    lead = ", ".join(a["name"] for a in r.get("authors", []) if a.get("primary")) or ", ".join(a["name"] for a in r.get("authors", [])[:1])
    q = urllib.parse.quote(lab)
    links = f"[tracker]({TRACKER}#s={s}&q={q})" + (f" · [leginfo]({LEGINFO.format(r['bill_id'])})" if r.get("bill_id") else "")
    return f"**{lab}**" + (f" ({lead})" if lead else "") + f" — {r.get('subject') or r.get('title', '')} · {links}"


def new_actions(r, old):
    """History entries after the last action the old index knew."""
    h = r.get("history", [])
    if not old: return h[-2:]
    od, oa = old.get("last_action_date", ""), old.get("last_action", "")
    idx = max((i for i, x in enumerate(h) if x["date"] == od and x["action"] == oa), default=None)
    return h[idx + 1:] if idx is not None else [x for x in h if x["date"] > od]


def acts(xs):
    xs = xs[-3:]
    return "; ".join(f"{fmt_date(x['date'])}: {x['action']}" for x in xs)


def build(bills, old_index):
    ch = json.loads((bills / "changes" / "latest.json").read_text(encoding="utf-8"))
    if ch.get("first_run") or not ch.get("count"): return ""
    run = json.loads((bills / "last-run.json").read_text(encoding="utf-8")) if (bills / "last-run.json").exists() else {}
    rec = lambda k: json.loads((bills / k.split()[0] / f"{k.split()[1]}.json").read_text(encoding="utf-8"))
    out_set, back_set = set(ch.get("amended_out", [])), set(ch.get("back_in_range", []))
    final, moved = [], []
    for k in ch.get("changed", []):
        if k in out_set or k in back_set: continue
        r, o = rec(k), old_index.get(k, {})
        if r.get("status") != o.get("status") and (r.get("chapter") or "veto" in (r.get("status") or "").lower()):
            final.append((k, r, o))
        else:
            moved.append((k, r, o))
    order = lambda xs: sorted(xs, key=lambda t: (t[0].split()[0], int(re.sub(r"\D", "", t[0].split()[1]) or 0), t[0]))
    lines = [f"## Bill changes · {dt.date.fromisoformat(ch['date']).strftime('%B %-d, %Y')}", ""]
    src = run.get("last_modified", "")
    lines += [f"From the Legislature's daily data{(' published ' + src[5:16]) if src else ''}. "
              f"Bills that would amend, add or repeal a tracked section of the Gov., Health & Saf. or Pub. Resources Code, or that name a tracked law. "
              f"The [tracker]({TRACKER}) updates by about 7:30 a.m. Pacific.", ""]

    def group(title, items, render):
        if not items: return
        lines.append(f"### {title} ({len(items)})")
        for it in items[:MAX_PER_GROUP]: lines.append("- " + render(*it))
        if len(items) > MAX_PER_GROUP: lines.append(f"- …and {len(items) - MAX_PER_GROUP} more: see the [tracker]({TRACKER}#star=Moved%20this%20week).")
        lines.append("")

    group("Chaptered or vetoed", order(final), lambda k, r, o: head(k, r) + f"  \n  {r.get('status')}" +
          (f", Ch. {r['chapter']['num']}, Stats. {r['chapter']['year']}" if r.get("chapter") else "") + f" · {secs(r)}")
    group("New bills", order([(k, rec(k), None) for k in ch.get("new", [])]), lambda k, r, o: head(k, r) + f"  \n  {secs(r)}" +
          (f" · {acts(r.get('history', [])[-1:])}" if r.get("history") else ""))
    group("Moved", order(moved), lambda k, r, o: head(k, r) + "  \n  " +
          ((f"{o.get('status')} → {r.get('status')} · " if o.get("status") and o.get("status") != r.get("status") else "") +
           (acts(new_actions(r, o)) or "New version, votes or text") ))
    group("No longer touches tracked sections", order([(k, rec(k), old_index.get(k)) for k in sorted(out_set)]), lambda k, r, o:
          head(k, r) + f"  \n  Used to touch {secs(r)}; removed by the {r['amended_out']['version'].get('action') or 'latest'} version ({fmt_date(r['amended_out']['date'])})")
    group("Back in the tracked sections", order([(k, rec(k), old_index.get(k)) for k in sorted(back_set)]), lambda k, r, o: head(k, r) + f"  \n  {secs(r)}")
    group("Removed from the Legislature's data", [(k, None, old_index.get(k, {})) for k in ch.get("dropped", [])],
          lambda k, r, o: f"**{label(k)[0]}** ({', '.join(o.get('authors', []))}) — {o.get('title', '')[:120]}")
    lines += ["---", "Not legal advice; the bill text on leginfo is official. To stop these emails, click **Unsubscribe** on this issue."]
    return "\n".join(lines) + "\n"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--bills", default="bills"); ap.add_argument("--old", required=True); ap.add_argument("--out", required=True)
    a = ap.parse_args()
    op = pathlib.Path(a.old)
    old = json.loads(op.read_text(encoding="utf-8")) if op.exists() and op.stat().st_size else {}
    md = build(pathlib.Path(a.bills), old) if old else ""
    if len(md) > 60000: md = md[:60000].rsplit("\n- ", 1)[0] + f"\n\n…cut for length; see the [tracker]({TRACKER}).\n"
    pathlib.Path(a.out).write_text(md, encoding="utf-8")
    print(f"digest: {len(md.splitlines())} lines" if md else "digest: no changes")


if __name__ == "__main__":
    main()
