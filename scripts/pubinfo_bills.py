#!/usr/bin/env python3
"""California bills that touch tracked Code sections, from the Legislature's daily bulk download (pubinfo).

The Legislature publishes no bill API; its own bill data (the same database behind leginfo.legislature.ca.gov) is in
the pubinfo download. pubinfo_daily_<Day>.zip (about 1.1 GB, every night) holds all current-session data except the
Code tables: bills, every version's XML text, history, authors and votes. This script reads the newest daily file,
keeps the bills whose text amends, adds or repeals a section listed in config.json (the same file the statute
snapshot uses), and writes:

  bills/index.json                       "<session> <BILL>" -> status, chapter, latest action, sections, hash
  bills/<session>/<BILL>.json            one file per bill: status, history, authors, versions, digest, and for the
                                         latest version every tracked section's new text (paragraphs). A bill whose
                                         latest version no longer touches a tracked section stays listed, with no
                                         sections and "amended_out": the sections it used to touch and the version
                                         that removed them, so its status keeps updating. A bill that changes no
                                         tracked section but names a tracked law (config.json "mention_names") or
                                         cites a tracked section, such as an intent ("spot") bill, is kept with
                                         "mentions": {names, sections}
  bills/changes/<date>.json, latest.json bills new to the list or changed since the previous run
  bills/last-run.json                    written every run

Standard library only (Python 3.9+). Usage:
  python scripts/pubinfo_bills.py --config config.json --out bills                 # nightly run
  python scripts/pubinfo_bills.py --source-zip pubinfo_daily_Mon.zip ...           # use a file already on disk
  python scripts/pubinfo_bills.py --inspect ...                                     # print layouts and sample rows only

Column names come from the load scripts in the download (as in pubinfo_snapshot.py); the fallback layouts below are
from the published capublic schema and are used only if the scripts are missing. The first --inspect run on GitHub
confirms them. The text is the Legislature's; leginfo.legislature.ca.gov is the official publication.
"""
import argparse, datetime as dt, hashlib, json, os, pathlib, re, sys, tempfile, time, zipfile
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from pubinfo_snapshot import BASE, http, download, find_member, table_layout, read_dat, xml_paras, in_ranges, norm, log, FALLBACK_COLUMNS

BILL_TABLES = ["BILL_TBL", "BILL_VERSION_TBL", "BILL_HISTORY_TBL", "BILL_VERSION_AUTHORS_TBL"]
EXTRA_TABLES = ["BILL_SUMMARY_VOTE_TBL", "BILL_MOTION_TBL", "LOCATION_CODE_TBL", "LEGISLATOR_TBL"]   # optional: votes, motions, party
FALLBACK_COLUMNS.update({
    "BILL_TBL": ["bill_id", "session_year", "session_num", "measure_type", "measure_num", "measure_state", "chapter_year",
                 "chapter_type", "chapter_session_num", "chapter_num", "latest_bill_version_id", "active_flg", "trans_uid",
                 "trans_update", "current_location", "current_secondary_loc", "current_house", "current_status", "days_31st_in_print"],
    "BILL_VERSION_TBL": ["bill_version_id", "bill_id", "version_num", "bill_version_action_date", "bill_version_action",
                         "request_num", "subject", "vote_required", "appropriation", "fiscal_committee", "local_program",
                         "substantive_changes", "urgency", "taxlevy", "bill_xml", "active_flg", "trans_uid", "trans_update"],
    "BILL_HISTORY_TBL": ["bill_id", "bill_history_id", "action_date", "action", "trans_uid", "trans_update_dt", "action_sequence",
                         "action_code", "action_status", "primary_location", "secondary_location", "ternary_location", "end_status"],
    "BILL_VERSION_AUTHORS_TBL": ["bill_version_id", "type", "house", "name", "contribution", "committee_members", "active_flg",
                                 "trans_uid", "trans_update", "primary_author_flg"],
    "BILL_SUMMARY_VOTE_TBL": ["bill_id", "location_code", "vote_date_time", "vote_date_seq", "motion_id", "ayes", "noes", "abstain",
                              "vote_result", "trans_uid", "trans_update", "file_item_num", "file_location", "display_lines", "session_date"],
    "BILL_MOTION_TBL": ["motion_id", "motion_text", "trans_uid", "trans_update"],
    "LOCATION_CODE_TBL": ["session_year", "location_code", "location_type", "consent_calendar_code", "description", "long_description",
                          "active_flg", "trans_uid", "trans_update", "inactive_file_flg"],
    "LEGISLATOR_TBL": ["district", "session_year", "legislator_name", "house_type", "author_name", "first_name", "last_name", "middle_initial",
                       "name_suffix", "name_title", "web_name_title", "party", "active_flg", "trans_uid", "trans_update", "active_legislator"],
})
CODE_NAMES = {"GOV": "Government Code", "HSC": "Health and Safety Code", "PRC": "Public Resources Code", "CIV": "Civil Code",
              "RTC": "Revenue and Taxation Code", "WIC": "Welfare and Institutions Code", "PUC": "Public Utilities Code",
              "WAT": "Water Code", "VEH": "Vehicle Code", "BPC": "Business and Professions Code", "EDC": "Education Code",
              "FGC": "Fish and Game Code", "CCP": "Code of Civil Procedure", "PEN": "Penal Code", "LAB": "Labor Code",
              "SHC": "Streets and Highways Code", "FAC": "Food and Agricultural Code", "PCC": "Public Contract Code"}
SECNUM = re.compile(r"\b\d{1,6}(?:\.\d+)*\b")


def sha(s): return hashlib.sha256(s.encode("utf-8")).hexdigest()[:16]
def strip_tags(s): return re.sub(r"\s+([,.;:)])", r"\1", norm(re.sub(r"<[^>]+>", " ", s)))
def nn(v):
    """Field value with the database's NULL marker removed."""
    v = (v or "").strip()
    return "" if v.upper() == "NULL" else v


def chamber(*vals):
    """'A' (Assembly) or 'S' (Senate) from a location code or name such as AFLOOR, CX05, Assembly, SFLOOR, CS62, Senate."""
    for v in vals:
        v = (v or "").strip().upper()
        if not v: continue
        if v.startswith(("AFLOOR", "ASM", "ASSEMBLY", "CX")): return "A"
        if v.startswith(("SFLOOR", "SEN", "SENATE", "CS")): return "S"
    return ""


def optional_rows(z, table, layout):
    """Rows of a table that may be missing from the download (votes, motions, legislators): empty if absent."""
    if not find_member(z, table + ".dat"):
        log(f"{table}.dat not in the download; skipped"); return []
    return read_dat(z, table, layout)


def newest_daily():
    """The most recently modified pubinfo_daily_<Day>.zip."""
    for attempt in range(1, 4):                  # the server sometimes refuses connections for a few minutes: retry
        best = _newest_once()
        if best: return best
        if attempt < 3: log(f"no daily file reachable (try {attempt}); waiting {120 * attempt} s"); time.sleep(120 * attempt)
    raise SystemExit("No pubinfo_daily_<Day>.zip reachable after 3 tries (see the HEAD errors above). If they are TLS errors "
                     "the server or the runner changed its TLS settings; if 404, the site layout may have changed.")


def _newest_once():
    best = None
    for day in ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"):
        name = f"pubinfo_daily_{day}.zip"
        try:
            with http(BASE + name, "HEAD") as r: lm = r.headers.get("Last-Modified", "")
        except Exception as e:
            log("HEAD failed", name, e); continue
        when = dt.datetime.strptime(lm, "%a, %d %b %Y %H:%M:%S %Z") if lm else dt.datetime.min
        if best is None or when > best[1]: best = (name, when, lm)
    return (best[0], best[2]) if best else None


def sections_named(action, codes):
    """[(code_abbr, section)] named by a bill section's action line, e.g. 'Section 65302 of the Government Code is
    amended to read:' or 'Sections 21080.1 and 21080.2 of the Public Resources Code are amended'."""
    out = []
    names = {v: k for k, v in CODE_NAMES.items() if k in codes}
    parts = re.split("(" + "|".join(re.escape(n) for n in names) + ")", action) if names else [action]
    for i in range(1, len(parts), 2):
        before = parts[i - 1]
        before = before[before.rfind(" Code") + 5:] if " Code" in before else before      # numbers since the previous code name only
        before = re.sub(r"\(commencing with Section ([\d.]+)\)", r"\1", before)
        for n in SECNUM.findall(before):
            if "." in n or len(n) >= 3: out.append((names[parts[i]], n.rstrip(".")))
    return out


def bill_sections(xml, codes, cfg_codes):
    """Bill sections of one version's XML that touch tracked Code sections: [{code, sec, action, verb, paras}]."""
    out = []
    for m in re.finditer(r"<(?:\w+:)?BillSection\b[^>]*>(.*?)</(?:\w+:)?BillSection>", xml, re.S):
        body = m.group(1)
        am = re.search(r"<(?:\w+:)?ActionLine\b[^>]*>(.*?)</(?:\w+:)?ActionLine>", body, re.S)
        if not am: continue
        action = strip_tags(am.group(1))
        # only an operative action line changes the Code; uncodified text (intent, findings) that cites a section does not
        if not re.search(r"\b(?:is|are) (?:hereby )?(?:amended|added|repealed)|\bamended(?:,| and) (?:renumbered|repealed)|\badded to\b", action): continue
        named = [(c, s) for c, s in sections_named(action, codes) if in_ranges(s, cfg_codes[c])]
        if not named: continue
        verb = "repealed" if re.search(r"\bis repealed\b|\bare repealed\b", action) and "added" not in action else \
               "added" if re.search(r"\b(is|are) added\b|commencing with", action) else "amended"
        frag = body[am.end():]
        # one Fragment may hold several sections: split on the section number elements
        pieces = re.split(r"(<(?:\w+:)?(?:LawSectionNum|Num)\b[^>]*>.*?</(?:\w+:)?(?:LawSectionNum|Num)>)", frag, flags=re.S)
        cur, buf = None, {}
        for p in pieces:
            nm = re.match(r"<(?:\w+:)?(?:LawSectionNum|Num)\b[^>]*>(.*?)</", p, re.S)
            if nm:
                cur = strip_tags(nm.group(1)).rstrip("."); continue
            if cur: buf.setdefault(cur, []).append(p)
        for c, s in named:
            paras = xml_paras("".join(buf[s])) if s in buf else (xml_paras(frag) if len(named) == 1 and verb != "repealed" else [])
            x = {"code": c, "sec": s, "action": action, "verb": verb, "paras": paras}
            if not paras and verb != "repealed": x["note"] = "section text not found in this bill section"
            out.append(x)
    return out


# numbers joined by a required separator, so the pattern cannot backtrack exponentially on long runs of numbers
CITE = re.compile(r"\bSections? (\d+(?:\.\d+)*(?:(?:,? (?:and|or|to) |, )\d+(?:\.\d+)*)*) of(?: the)? (Government|Health and Safety|Public Resources) Code", re.I)
BILLREF = re.compile(r"\b(Senate|Assembly) Bill(?: No\.)? (\d+)\s*\((?:Chapter \d+,? (?:of the )?Statutes of )?(\d{4})\)", re.I)
CITE_CODE = {"government": "GOV", "health and safety": "HSC", "public resources": "PRC"}


def mentions(xml, cfg, skip=()):
    """Tracked laws named, and tracked sections cited, anywhere in a version's text (title, digest, bill sections) without
    the bill amending, adding or repealing them: an intent ("spot") bill, or a bill that relies on a tracked law.
    {"names": [{"name", "law"}], "sections": [{"code", "sec"}], "bills": [{"bill", "year"}]} or None. Names come from
    config.json "mention_names", enacted bills from "mention_bills"."""
    text = strip_tags(xml)
    low = text.lower()
    names, seen = [], set()
    for name, law in (cfg.get("mention_names") or {}).items():
        if name.startswith("_"): continue
        if re.search(r"\b" + re.escape(name.lower()) + r"s?\b", low) and name not in seen:
            seen.add(name); names.append({"name": name, "law": law or ""})
    secs, got = [], set(skip)
    for m in CITE.finditer(text):
        code = CITE_CODE[m.group(2).lower()]
        if code not in cfg["codes"]: continue
        for s in re.findall(r"\d+(?:\.\d+)*", m.group(1)):
            if (code, s) not in got and in_ranges(s, cfg["codes"][code]):
                got.add((code, s)); secs.append({"code": code, "sec": s})
    # enacted bills cited by number and year, e.g. "Senate Bill 9 (2021)"; config.json "mention_bills" lists the
    # navigator's enacted bills, and citing one of them is enough to keep the bill
    known = set(cfg.get("mention_bills") or [])
    bills, hit = [], False
    for m in BILLREF.finditer(text):
        b = ("SB " if m.group(1).lower() == "senate" else "AB ") + m.group(2)
        ref = {"bill": b, "year": m.group(3)}
        if ref in bills: continue
        bills.append(ref)
        if any(f"{b} ({int(m.group(3)) + d})" in known for d in (0, -1, 1)): hit = True
    if not (names or secs or hit): return None
    out = {"names": names, "sections": secs}
    if bills: out["bills"] = bills
    return out


def all_sections(xml):
    """Every bill section of one version, in the shape of the navigator's bill records: [{action, paras}].
    Code sections: action "SEC. 2. Section 18007 of the ... is amended to read:", paras starting "§18007. ...";
    a repeal has no paras; an uncodified section (findings, urgency clause) has its whole text in action."""
    out = []
    for m in re.finditer(r"<(?:\w+:)?BillSection\b[^>]*>(.*?)</(?:\w+:)?BillSection>", xml, re.S):
        body = m.group(1)
        nm = re.search(r"<(?:\w+:)?Num\b[^>]*>(.*?)</(?:\w+:)?Num>", body, re.S)
        num = strip_tags(nm.group(1)) if nm else ""
        am = re.search(r"<(?:\w+:)?ActionLine\b[^>]*>(.*?)</(?:\w+:)?ActionLine>", body, re.S)
        if am:
            frag, paras = body[am.end():], []
            laws = list(re.finditer(r"<(?:\w+:)?LawSection\b[^>]*>(.*?)</(?:\w+:)?LawSection>", frag, re.S))
            for lm in laws:
                ln = re.search(r"<(?:\w+:)?(?:LawSectionNum|Num)\b[^>]*>(.*?)</(?:\w+:)?(?:LawSectionNum|Num)>", lm.group(1), re.S)
                content = re.sub(r"<(?:\w+:)?(?:LawSectionNum|Num)\b[^>]*>.*?</(?:\w+:)?(?:LawSectionNum|Num)>", "", lm.group(1), count=1, flags=re.S)
                ps = xml_paras(content)
                if ps and ln: ps[0] = f"§{strip_tags(ln.group(1)).rstrip('.')}. " + ps[0]
                paras += ps
            if not laws: paras = xml_paras(frag)
            out.append({"action": norm(f"{num} {strip_tags(am.group(1))}"), "paras": paras})
        else:
            rest = re.sub(r"<(?:\w+:)?Num\b[^>]*>.*?</(?:\w+:)?Num>", "", body, count=1, flags=re.S)
            out.append({"action": norm(num + " " + " ".join(xml_paras(rest))), "paras": []})
    return out


def build(zpath, cfg, out, inspect=False, load_zip=None):
    zips = [zipfile.ZipFile(zpath)]
    if load_zip: zips.append(zipfile.ZipFile(load_zip))
    z = zips[0]
    lay = {t: table_layout(zips, t) for t in BILL_TABLES + EXTRA_TABLES}
    for t, L in lay.items(): log(f"{t}: {len(L['columns'])} columns from {L['source']}")
    if inspect:
        for t in BILL_TABLES + EXTRA_TABLES:
            print(f"\n== {t}  columns: {lay[t]['columns']}")
            for i, r in enumerate(optional_rows(z, t, lay[t])):
                print(json.dumps(r, ensure_ascii=False)[:600])
                if i >= 2: break
        return None
    missing = [t for t in ("BILL_TBL", "BILL_VERSION_TBL") if not find_member(z, t + ".dat")]
    if missing:
        # Between sessions (early December, before the new Legislature's first bills) the daily file carries no bill
        # tables. Keep the data on hand and report it instead of failing.
        log(f"no bill tables in this daily file ({', '.join(missing)} missing); keeping the existing bills")
        return None
    codes = cfg["codes"]
    names = {n.lower().rsplit("/", 1)[-1]: n for n in z.namelist()}
    def lob_text(v):
        n = names.get((v or "").lower().rsplit("/", 1)[-1])
        return z.read(n).decode("utf-8", "replace") if n and v.lower().endswith(".lob") else (v or "")
    # 1. every version; keep the bills with a version that touches a tracked section
    versions, hits, xmlref = {}, {}, {}
    for r in read_dat(z, "BILL_VERSION_TBL", lay["BILL_VERSION_TBL"]):
        if (r.get("active_flg") or "Y").strip().upper() not in ("Y", ""): continue
        bid = r["bill_id"].strip()
        x = {"id": r["bill_version_id"].strip(), "num": nn(r.get("version_num")), "date": nn(r.get("bill_version_action_date"))[:10],
             "action": norm(nn(r.get("bill_version_action"))), "subject": norm(nn(r.get("subject"))), "urgency": norm(nn(r.get("urgency")))}
        ref = next((v for k, v in r.items() if k == "bill_xml" or (v or "").lower().endswith(".lob")), "")
        xmlref[x["id"]] = ref
        xml = lob_text(ref)
        secs = bill_sections(xml, set(codes), codes) if xml else []
        men = mentions(xml, cfg) if xml and not secs else None   # only for bills that change no tracked section
        if secs or men:
            hits.setdefault(bid, {})[x["id"]] = {"sections": secs, "title": strip_tags((re.search(r"<(?:\w+:)?Title\b[^>]*>(.*?)</(?:\w+:)?Title>", xml, re.S) or [None, ""])[1]),
                                                 "digest": xml_paras((re.search(r"<(?:\w+:)?DigestText\b[^>]*>(.*?)</(?:\w+:)?DigestText>", xml, re.S) or [None, ""])[1]),
                                                 "all": all_sections(xml), "mentions": men}
        versions.setdefault(bid, []).append(x)
    log(f"versions read for {len(versions)} bills; {len(hits)} touch tracked sections")
    bills = {}
    for r in read_dat(z, "BILL_TBL", lay["BILL_TBL"]):
        bid = r["bill_id"].strip()
        if bid in hits: bills[bid] = r
    hist, authors = {}, {}
    for r in read_dat(z, "BILL_HISTORY_TBL", lay["BILL_HISTORY_TBL"]):
        bid = r["bill_id"].strip()
        if bid in hits: hist.setdefault(bid, []).append({"date": (r.get("action_date") or "")[:10], "action": norm(r.get("action") or ""), "seq": r.get("action_sequence", ""),
                                                         "chamber": chamber(nn(r.get("primary_location")))})
    vids = {v["id"]: bid for bid in hits for v in versions[bid]}
    for r in read_dat(z, "BILL_VERSION_AUTHORS_TBL", lay["BILL_VERSION_AUTHORS_TBL"]):
        vid = r["bill_version_id"].strip()
        if vid in vids: authors.setdefault(vid, []).append({"name": norm(nn(r.get("name"))), "house": nn(r.get("house")), "contribution": norm(nn(r.get("contribution"))),
                                                             "primary": (r.get("primary_author_flg") or "").upper() == "Y", "type": nn(r.get("type"))})
    # votes (summary counts per motion), motion text, location names and party: optional tables
    party = {}
    for r in optional_rows(z, "LEGISLATOR_TBL", lay["LEGISLATOR_TBL"]):
        for k in (nn(r.get("author_name")), nn(r.get("last_name"))):
            if k and nn(r.get("party")): party[k.lower()] = nn(r.get("party"))[:1].upper()
    for vs_ in authors.values():
        for a in vs_:
            p = party.get(a["name"].lower()) or (party.get(a["name"].split()[-1].lower()) if a["name"] else None)
            if p and a.get("type", "").upper() != "COMMITTEE": a["party"] = p
    motions = {nn(r.get("motion_id")): norm(nn(r.get("motion_text"))) for r in optional_rows(z, "BILL_MOTION_TBL", lay["BILL_MOTION_TBL"])}
    places = {nn(r.get("location_code")): norm(nn(r.get("description"))) for r in optional_rows(z, "LOCATION_CODE_TBL", lay["LOCATION_CODE_TBL"])}
    votes = {}
    for r in optional_rows(z, "BILL_SUMMARY_VOTE_TBL", lay["BILL_SUMMARY_VOTE_TBL"]):
        bid = r["bill_id"].strip()
        if bid not in hits: continue
        loc = nn(r.get("location_code")); res = nn(r.get("vote_result")).upper()
        num = lambda k: int(nn(r.get(k))) if nn(r.get(k)).isdigit() else 0
        votes.setdefault(bid, []).append({"date": nn(r.get("vote_date_time"))[:10], "seq": nn(r.get("vote_date_seq")), "location": places.get(loc, loc),
                                          "chamber": chamber(loc, places.get(loc)), "motion": motions.get(nn(r.get("motion_id")), ""),
                                          "yes": num("ayes"), "no": num("noes"), "nv": num("abstain"), "result": "pass" if "PASS" in res else "fail" if "FAIL" in res else res.lower()})
    # 2. one record per bill
    recs = {}
    for bid, b in bills.items():
        vs = sorted(versions[bid], key=lambda v: (v["date"], v["num"]))
        latest_id = (b.get("latest_bill_version_id") or "").strip() or vs[-1]["id"]
        lv = next((v for v in vs if v["id"] == latest_id), vs[-1])
        h = hits[bid].get(lv["id"])
        out_of_range = None
        if h is None:
            # an earlier version touched a tracked section but the latest no longer does (amended to another subject or other sections):
            # keep following the bill, with no sections, and record what it used to touch and the version that removed them
            last_hit = max((i for i, v in enumerate(vs) if v["id"] in hits[bid]), default=None)
            if last_hit is None: continue
            gone = vs[last_hit + 1] if last_hit + 1 < len(vs) else lv
            was = hits[bid][vs[last_hit]["id"]]
            out_of_range = {"sections": [{k: s[k] for k in ("code", "sec", "verb")} for s in was["sections"]] +
                                        [{"code": s["code"], "sec": s["sec"], "verb": "mentioned"} for s in (was.get("mentions") or {}).get("sections", [])],
                            "names": [n["name"] for n in (was.get("mentions") or {}).get("names", [])],
                            "last_version_touching": {k: vs[last_hit][k] for k in ("id", "num", "date", "action")},
                            "version": {k: gone[k] for k in ("id", "num", "date", "action")}, "date": gone["date"]}
            xml = lob_text(xmlref.get(lv["id"], ""))
            h = {"sections": [], "title": strip_tags((re.search(r"<(?:\w+:)?Title\b[^>]*>(.*?)</(?:\w+:)?Title>", xml, re.S) or [None, ""])[1]),
                 "digest": xml_paras((re.search(r"<(?:\w+:)?DigestText\b[^>]*>(.*?)</(?:\w+:)?DigestText>", xml, re.S) or [None, ""])[1]),
                 "all": all_sections(xml) if xml else []}
        session = (b.get("session_year") or bid[:8]).strip()
        num = f'{(b.get("measure_type") or "").strip()}{(b.get("measure_num") or "").strip()}' or bid[8:]
        hs = sorted(hist.get(bid, []), key=lambda x: (x["date"], int(x["seq"] or 0) if str(x["seq"]).isdigit() else 0))
        chapter = {"year": nn(b.get("chapter_year")), "num": nn(b.get("chapter_num"))} if nn(b.get("chapter_num")) else None
        rec = {"bill_id": bid, "session": session, "bill": num, "status": norm(nn(b.get("current_status")) or nn(b.get("measure_state"))),
               "location": norm(nn(b.get("current_location"))), "location_name": places.get(nn(b.get("current_location")), ""), "house": nn(b.get("current_house")), "chapter": chapter,
               "title": h["title"], "subject": lv["subject"], "urgency": lv["urgency"], "latest_version": {k: lv[k] for k in ("id", "num", "date", "action")},
               "authors": authors.get(lv["id"], []), "history": [{"date": x["date"], "action": x["action"], "chamber": x["chamber"]} for x in hs],
               "votes": sorted(votes.get(bid, []), key=lambda v: (v["date"], v["seq"])),
               "versions": [{k: v[k] for k in ("id", "num", "date", "action")} for v in vs], "digest": h["digest"], "sections": h["sections"], "bill_sections": h["all"]}
        if out_of_range: rec["amended_out"] = out_of_range
        if h.get("mentions"): rec["mentions"] = h["mentions"]
        rec["hash"] = sha(json.dumps({k: rec[k] for k in ("status", "chapter", "latest_version", "history", "sections", "votes", "amended_out", "mentions") if k in rec}, sort_keys=True))
        recs[f"{session} {num}"] = rec
    write(out, recs)
    return recs


def write(out, recs):
    out = pathlib.Path(out); (out / "changes").mkdir(parents=True, exist_ok=True)
    old = json.loads((out / "index.json").read_text(encoding="utf-8")) if (out / "index.json").exists() else None
    # keep bills from sessions this daily file no longer carries (a new two-year session starts every December)
    sessions = {r["session"] for r in recs.values()}
    index = {k: v for k, v in (old or {}).items() if k.split()[0] not in sessions}
    # a bill this file no longer lists at all: remove its old file so the folder matches the index
    for s in sessions:
        for f in (out / s).glob("*.json") if (out / s).is_dir() else []:
            if f"{s} {f.stem}" not in recs: f.unlink()
    for key, r in sorted(recs.items()):
        d = out / r["session"]; d.mkdir(exist_ok=True)
        (d / f'{r["bill"]}.json').write_text(json.dumps(r, ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8")
        last = r["history"][-1] if r["history"] else {"date": "", "action": ""}
        index[key] = {"status": r["status"], "chapter": r["chapter"], "last_action": last["action"], "last_action_date": last["date"],
                      "sections": sorted({f'{s["code"]} {s["sec"]}' for s in r["sections"]}), "authors": [a["name"] for a in r["authors"] if a["primary"]] or [a["name"] for a in r["authors"]][:1],
                      "title": r["title"], "hash": r["hash"]}
        if r.get("mentions"):
            index[key]["mentions"] = [n["name"] for n in r["mentions"]["names"]] + [f'{s["code"]} {s["sec"]}' for s in r["mentions"]["sections"]] + \
                                     [f'{b["bill"]} ({b["year"]})' for b in r["mentions"].get("bills", [])]
        if r.get("amended_out"):
            index[key]["amended_out"] = {"date": r["amended_out"]["date"], "sections": sorted({f'{s["code"]} {s["sec"]}' for s in r["amended_out"]["sections"]})}
    (out / "index.json").write_text(json.dumps(index, ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8")
    today = dt.date.today().isoformat()
    ch = {"date": today, "new": sorted(k for k in index if old is not None and k not in old),
          "changed": sorted(k for k in index if old and k in old and old[k]["hash"] != index[k]["hash"]),
          "dropped": sorted(k for k in (old or {}) if k not in index), "first_run": old is None,
          "amended_out": sorted(k for k in index if index[k].get("amended_out") and not (old or {}).get(k, {}).get("amended_out")),
          "back_in_range": sorted(k for k in index if (old or {}).get(k, {}).get("amended_out") and not index[k].get("amended_out")),
          "kept_from_earlier_sessions": sum(1 for k in index if k.split()[0] not in sessions)}
    ch["count"] = len(ch["new"]) + len(ch["changed"]) + len(ch["dropped"])  # amended_out / back_in_range bills are also in "changed"
    if ch["count"]: (out / "changes" / f"{today}.json").write_text(json.dumps(ch, indent=1), encoding="utf-8")
    (out / "changes" / "latest.json").write_text(json.dumps(ch, indent=1), encoding="utf-8")
    log(f"bills written: {len(index)}; new {len(ch['new'])}, changed {len(ch['changed'])}, dropped {len(ch['dropped'])}, amended out {len(ch['amended_out'])}")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--config", default="config.json"); ap.add_argument("--out", default="bills")
    ap.add_argument("--source-zip"); ap.add_argument("--load-zip"); ap.add_argument("--inspect", action="store_true"); ap.add_argument("--force", action="store_true")
    a = ap.parse_args()
    cfg = json.loads(pathlib.Path(a.config).read_text(encoding="utf-8"))
    out = pathlib.Path(a.out); out.mkdir(parents=True, exist_ok=True)
    run = {"started": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), "result": "running"}
    prev = json.loads((out / "last-run.json").read_text(encoding="utf-8")) if (out / "last-run.json").exists() else {}
    try:
        if a.source_zip: zpath, name, lm, loadz = a.source_zip, os.path.basename(a.source_zip), "local file", a.load_zip
        else:
            name, lm = newest_daily(); log("newest daily file:", name, lm)
            if not a.force and not a.inspect and prev.get("source") == name and prev.get("last_modified") == lm and prev.get("result") == "built":
                run.update(result="unchanged", source=name, last_modified=lm); return finish(out, run)
            tmp = pathlib.Path(tempfile.mkdtemp()); zpath = download(name, tmp / name); loadz = None
            try: loadz = download("pubinfo_load.zip", tmp / "pubinfo_load.zip")
            except Exception as e: log("pubinfo_load.zip not available:", e)
        recs = build(zpath, cfg, out, inspect=a.inspect, load_zip=loadz)
        if a.inspect: run["result"] = "inspected"; return
        if recs is None: run.update(result="no bills in daily file", source=name, last_modified=lm); return
        run.update(result="built", source=name, last_modified=lm, bills=len(recs))
    except BaseException as e:
        run.update(result="failed", error=f"{type(e).__name__}: {e}"); raise
    finally:
        if not a.inspect: finish(out, run)


def finish(out, run):
    run["finished"] = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    (pathlib.Path(out) / "last-run.json").write_text(json.dumps(run, indent=1), encoding="utf-8")
    log("run:", run["result"])


if __name__ == "__main__":
    main()
