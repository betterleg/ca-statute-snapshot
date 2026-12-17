#!/usr/bin/env python3
"""Offline test for scripts/pubinfo_bills.py: builds a small fake pubinfo_daily zip (bill tables, one .lob XML file per
bill version), runs twice and checks the bill files and the change report. Run: python tests/test_bills.py"""
import json, pathlib, shutil, subprocess, sys, zipfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
OUT = ROOT / "tests" / "out-bills"

VERSION_LOAD = """LOAD DATA LOCAL INFILE 'BILL_VERSION_TBL.dat'
INTO TABLE bill_version_tbl
FIELDS TERMINATED BY '\\t' OPTIONALLY ENCLOSED BY '`' ESCAPED BY '\\\\'
LINES TERMINATED BY '\\n'
(bill_version_id, bill_id, version_num, bill_version_action_date, bill_version_action, request_num, subject, vote_required, appropriation, fiscal_committee, local_program, substantive_changes, urgency, taxlevy, @var1, active_flg, trans_uid, trans_update)
SET bill_xml=LOAD_FILE(concat(@path, @var1));
"""

def bill_xml(title, sections, digest="Existing law requires a general plan."):
    secs = "".join(
        f'<caml:BillSection id="s{i}"><caml:Num>SECTION {i}.</caml:Num><caml:ActionLine>{action}</caml:ActionLine>'
        f'<caml:Fragment><caml:LawSection><caml:Num>{num}.</caml:Num><caml:LawSectionVersion><caml:Content>'
        + "".join(f"<p>{p}</p>" for p in paras) + "</caml:Content></caml:LawSectionVersion></caml:LawSection></caml:Fragment></caml:BillSection>"
        for i, (action, num, paras) in enumerate(sections, 1))
    return (f'<?xml version="1.0"?><caml:MeasureDoc xmlns:caml="http://lc.ca.gov/legalservices/schemas/caml.1#"><caml:Description>'
            f'<caml:Title>{title}</caml:Title><caml:DigestText><p>{digest}</p></caml:DigestText></caml:Description><caml:Bill>{secs}</caml:Bill></caml:MeasureDoc>')

def q(x): return f"`{x}`" if (" " in x or "(" in x or ":" in x) else x

def make_zip(path, variant):
    bills = [  # bill_id, type, num, chapter, status, versions [(vid, num, date, action, xml)]
        ("20252026AB1457", "AB", "1457", "517" if variant == 2 else "", "Chaptered" if variant == 2 else "Enrolled", [
            ("v1", "99", "2025-02-21", "Introduced", bill_xml("An act to amend Section 65302 of the Government Code, relating to land use.",
             [("Section 65302 of the Government Code is amended to read:", "65302", ["The general plan shall include:", "(h) An environmental justice element."])])),
        ] + ([("v2", "95", "2026-09-27", "Chaptered by Secretary of State", bill_xml("An act to amend Section 65302 of the Government Code, relating to land use.",
             [("Section 65302 of the Government Code is amended to read:", "65302", ["The general plan shall include:", "(h) An environmental justice element.", "(2) Meaningful involvement."])]))] if variant == 2 else [])),
        ("20252026SB131", "SB", "131", "24", "Chaptered", [
            ("v3", "95", "2025-06-30", "Chaptered by Secretary of State", bill_xml("An act to amend Sections 21080.1 and 21080.47 of the Public Resources Code, and to amend Section 1940 of the Civil Code.",
             [("Sections 21080.1 and 21080.47 of the Public Resources Code are amended to read:", "21080.1", ["(a) The lead agency shall determine."]),
              ("Section 1940 of the Civil Code is amended to read:", "1940", ["Civil Code text, not tracked."])]))]),
        ("20252026SB1196", "SB", "1196", "684" if variant == 2 else "", "Chaptered" if variant == 2 else "In Committee", [
            ("v5", "99", "2026-02-01", "Introduced", bill_xml("An act to amend Section 66313 of the Government Code.", [("Section 66313 of the Government Code is amended to read:", "66313", ["(a) ADU definitions."])])),
        ] + ([("v6", "95", "2026-09-27", "Chaptered by Secretary of State", bill_xml("An act to amend Section 931 of the Public Utilities Code.", [("Section 931 of the Public Utilities Code is amended to read:", "931", ["Energization."])]))] if variant == 2 else [])),
        ("20252026AB50", "AB", "50", "", "Introduced", [   # intent ("spot") bill: names the HAA, cites § 65589.5, amends nothing
            ("v7", "99", "2026-12-07", "Introduced", bill_xml("An act relating to housing.",
             [("It is the intent of the Legislature to enact legislation to strengthen the Housing Accountability Act (Section 65589.5 of the Government Code).", "1", [])],
             digest="Existing law, the Housing Accountability Act, prohibits a local agency from disapproving certain housing projects. This bill would state the intent of the Legislature to enact legislation relating to that act."))]),
        ("20252026AB69", "AB", "69", "", "Introduced", [   # intent bill: names two laws and cites enacted bills by number and year
            ("v8", "99", "2026-12-08", "Introduced", bill_xml("An act relating to housing.",
             [("It is the intent of the Legislature to enact legislation that would repeal Senate Bill 9 (2021), Senate Bill 10 (2021), Senate Bill 79 (2025), and Senate Bill 958 (2026), restoring local authority.", "1", [])],
             digest="Existing law, the Planning and Zoning Law, requires a local agency to consider ministerially certain proposed housing developments. Existing law, the California Environmental Quality Act (CEQA), requires an environmental impact report."))]),
        ("20252026AB70", "AB", "70", "", "Introduced", [    # cites only an enacted bill the navigator follows: kept
            ("v9", "99", "2026-12-08", "Introduced", bill_xml("An act relating to land use.", [("It is the intent of the Legislature to repeal Senate Bill 9 (2021).", "1", [])], digest="This bill would state legislative intent."))]),
        ("20252026AB71", "AB", "71", "", "Introduced", [    # cites only a bill the navigator does not follow: not kept
            ("v10", "99", "2026-12-08", "Introduced", bill_xml("An act relating to water.", [("It is the intent of the Legislature to amend Assembly Bill 1 (2019).", "1", [])], digest="This bill would state legislative intent."))]),
        ("20252026AB9999", "AB", "9999", "NULL", "In Committee", [
            ("v4", "99", "2026-01-05", "Introduced", bill_xml("An act to amend Section 1940 of the Civil Code.", [("Section 1940 of the Civil Code is amended to read:", "1940", ["Not tracked."])]))]),
    ]
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("bill_version_tbl.sql", VERSION_LOAD)
        bt, vt, ht, at, vot = [], [], [], [], []
        n = 0
        for bid, mt, num, ch, status, vers in bills:
            bt.append("\t".join(q(x) for x in [bid, "20252026", "0", mt, num, status, ("2026" if ch not in ("", "NULL") else "NULL"), "", "", ch, vers[-1][0], "Y", "u", "2026-01-01 00:00:00", "Assembly Floor", "", "A", status, ""]))
            for vid, vnum, date, action, xml in vers:
                n += 1; lob = f"BILL_VERSION_TBL_{n}.lob"; z.writestr(lob, xml)
                vt.append("\t".join(q(x) for x in [vid, bid, vnum, date + " 00:00:00", action, "", "Subject", "Majority", "No", "No", "Yes", "No", "No", "No", lob, "Y", "u", "2026-01-01 00:00:00"]))
                at.append("\t".join(q(x) for x in [vid, "LEGISLATOR" if num == "1457" else "COMMITTEE", "ASSEMBLY", "Bryan" if num == "1457" else "Committee", "LEAD_AUTHOR", "", "Y", "u", "2026-01-01 00:00:00", "Y"]))
                if num == "1457": at.append("\t".join(q(x) for x in [vid, "LEGISLATOR", "ASSEMBLY", "Wicks", "PRINCIPAL_COAUTHOR", "", "Y", "u", "2026-01-01 00:00:00", "N"]))
                ht.append("\t".join(q(x) for x in [bid, f"h{n}", date + " 00:00:00", action, "u", "2026-01-01 00:00:00", str(n), "", "", "Assembly" if mt == "AB" else "Senate", "", "", ""]))
            if num == "1457":
                vot.append("\t".join(q(x) for x in [bid, "AFLOOR", "2026-05-28 10:00:00", "1", "m1", "61", "10", "8", "(PASS)", "u", "2026-01-01 00:00:00", "", "", "", ""]))
                vot.append("\t".join(q(x) for x in [bid, "CS62", "2026-06-17 13:30:00", "1", "m2", "6", "2", "1", "(PASS)", "u", "2026-01-01 00:00:00", "", "", "", ""]))
        z.writestr("BILL_TBL.dat", "\n".join(bt) + "\n"); z.writestr("BILL_VERSION_TBL.dat", "\n".join(vt) + "\n")
        z.writestr("BILL_HISTORY_TBL.dat", "\n".join(ht) + "\n"); z.writestr("BILL_VERSION_AUTHORS_TBL.dat", "\n".join(at) + "\n")
        z.writestr("BILL_SUMMARY_VOTE_TBL.dat", "\n".join(vot) + "\n")
        z.writestr("BILL_MOTION_TBL.dat", "m1\t`Assembly 3rd Reading AB1457 Bryan`\tu\t2026-01-01 00:00:00\nm2\t`Do pass.`\tu\t2026-01-01 00:00:00\n")
        z.writestr("LOCATION_CODE_TBL.dat", "20252026\tAFLOOR\tF\t\t`Assembly Floor`\t`Assembly Floor`\tY\tu\t2026-01-01 00:00:00\tN\n20252026\tCS62\tC\t\tHousing\t`Senate Housing`\tY\tu\t2026-01-01 00:00:00\tN\n")
        if variant == 2: z.writestr("LEGISLATOR_TBL.dat", "26\t20252026\t`Bryan, Isaac`\tA\tBryan\tIsaac\tBryan\t\t\t\t\tD\tY\tu\t2026-01-01 00:00:00\tY\n")

def run(zp):
    subprocess.run([sys.executable, str(ROOT / "scripts" / "pubinfo_bills.py"), "--config", str(ROOT / "config.json"), "--out", str(OUT), "--source-zip", str(zp)], check=True)

def speed_check():
    """The citation pattern must stay fast on long runs of digits (an earlier version took minutes on one bill)."""
    import time
    sys.path.insert(0, str(ROOT / "scripts")); import pubinfo_bills
    cfg = json.loads((ROOT / "config.json").read_text())
    t = time.time()
    pubinfo_bills.mentions("<p>Section " + "7" * 60 + " of the Civil Code. Sections " + ", ".join(str(65000 + i) for i in range(300)) + " of the Government Code.</p>" * 50, cfg)
    assert time.time() - t < 2, f"mentions() took {time.time() - t:.1f} s"

def main():
    speed_check()
    shutil.rmtree(OUT, ignore_errors=True); OUT.mkdir(parents=True)
    z1, z2 = OUT / "daily1.zip", OUT / "daily2.zip"
    make_zip(z1, 1); make_zip(z2, 2)
    run(z1)
    idx = json.loads((OUT / "index.json").read_text())
    assert set(idx) == {"20252026 AB1457", "20252026 SB131", "20252026 SB1196", "20252026 AB50", "20252026 AB69", "20252026 AB70"}, idx.keys()
    # 1b. the intent bill is kept with mentions and no sections (an intent sentence citing a section is not an amendment)
    ab50 = json.loads((OUT / "20252026" / "AB50.json").read_text())
    assert ab50["sections"] == [] and ab50["mentions"]["names"] == [{"name": "Housing Accountability Act", "law": "haa"}] and ab50["mentions"]["sections"] == [{"code": "GOV", "sec": "65589.5"}], ab50.get("mentions")
    assert idx["20252026 AB50"]["mentions"] == ["Housing Accountability Act", "GOV 65589.5"] and idx["20252026 AB50"]["sections"] == [], idx["20252026 AB50"]
    assert "mentions" not in json.loads((OUT / "20252026" / "SB131.json").read_text()), "mentions on a bill that changes tracked sections"
    ab69 = json.loads((OUT / "20252026" / "AB69.json").read_text())["mentions"]
    assert [n["name"] for n in ab69["names"]] == ["California Environmental Quality Act", "Planning and Zoning Law"] or [n["name"] for n in ab69["names"]] == ["Planning and Zoning Law", "California Environmental Quality Act"], ab69
    assert ab69["bills"] == [{"bill": "SB 9", "year": "2021"}, {"bill": "SB 10", "year": "2021"}, {"bill": "SB 79", "year": "2025"}, {"bill": "SB 958", "year": "2026"}], ab69
    assert json.loads((OUT / "20252026" / "AB70.json").read_text())["mentions"] == {"names": [], "sections": [], "bills": [{"bill": "SB 9", "year": "2021"}]}
    assert "20252026 AB71" not in idx, "a bill citing only an untracked bill was kept"
    assert idx["20252026 SB1196"]["sections"] == ["GOV 66313"] and "amended_out" not in idx["20252026 SB1196"], idx["20252026 SB1196"]
    assert idx["20252026 SB131"]["sections"] == ["PRC 21080.1", "PRC 21080.47"], idx["20252026 SB131"]
    sb = json.loads((OUT / "20252026" / "SB131.json").read_text())
    assert sb["chapter"] == {"year": "2026", "num": "24"} and sb["sections"][0]["paras"] == ["(a) The lead agency shall determine."], sb["sections"]
    assert json.loads((OUT / "changes" / "latest.json").read_text())["first_run"] is True
    bs = sb["bill_sections"]; assert [x["action"] for x in bs] == ["SECTION 1. Sections 21080.1 and 21080.47 of the Public Resources Code are amended to read:", "SECTION 2. Section 1940 of the Civil Code is amended to read:"], bs
    assert bs[0]["paras"][0] == "§21080.1. (a) The lead agency shall determine." and bs[1]["paras"] == ["§1940. Civil Code text, not tracked."], bs
    shutil.copy(OUT / "index.json", OUT / "old-index.json")
    (OUT / "20252026" / "AB4242.json").write_text("{}")   # a stale file for a bill the daily file no longer lists
    run(z2)
    ch = json.loads((OUT / "changes" / "latest.json").read_text())
    assert ch["changed"] == ["20252026 AB1457", "20252026 SB1196"] and not ch["new"] and not ch["dropped"], ch
    # 2b. SB 1196 was amended to another subject: it stays listed, with no sections and what it used to touch
    assert ch["amended_out"] == ["20252026 SB1196"] and not ch["back_in_range"], ch
    sb2 = json.loads((OUT / "20252026" / "SB1196.json").read_text())
    assert sb2["sections"] == [] and sb2["status"] == "Chaptered" and sb2["latest_version"]["id"] == "v6", sb2
    ao = sb2["amended_out"]; assert ao["sections"] == [{"code": "GOV", "sec": "66313", "verb": "amended"}] and ao["version"]["id"] == "v6" and ao["date"] == "2026-09-27" and ao["last_version_touching"]["id"] == "v5", ao
    assert sb2["title"] == "An act to amend Section 931 of the Public Utilities Code." and sb2["bill_sections"][0]["paras"] == ["§931. Energization."], sb2
    idx2 = json.loads((OUT / "index.json").read_text())
    assert idx2["20252026 SB1196"]["amended_out"] == {"date": "2026-09-27", "sections": ["GOV 66313"]} and idx2["20252026 SB1196"]["sections"] == [], idx2
    assert not (OUT / "20252026" / "AB4242.json").exists(), "stale bill file not removed"
    assert sorted(p.stem for p in (OUT / "20252026").glob("*.json")) == ["AB1457", "AB50", "AB69", "AB70", "SB1196", "SB131"]
    # 2c. daily digest for the GitHub issue
    subprocess.run([sys.executable, str(ROOT / "scripts" / "bills_digest.py"), "--bills", str(OUT), "--old", str(OUT / "old-index.json"), "--out", str(OUT / "digest.md")], check=True)
    md = (OUT / "digest.md").read_text()
    assert "### Chaptered or vetoed (1)" in md and "**AB 1457** (Bryan)" in md and "Ch. 517, Stats. 2026" in md, md
    assert "### No longer touches tracked sections (1)" in md and "Used to touch Gov. 66313" in md and "SB 1196" in md, md
    assert "### New bills" not in md and "### Moved" not in md, md
    ab = json.loads((OUT / "20252026" / "AB1457.json").read_text())
    assert ab["status"] == "Chaptered" and ab["chapter"]["num"] == "517" and ab["authors"][0]["name"] == "Bryan", ab
    assert ab["sections"][0]["paras"][-1] == "(2) Meaningful involvement." and ab["latest_version"]["id"] == "v2", ab["sections"]
    assert ab["digest"] == ["Existing law requires a general plan."], ab["digest"]
    assert [h["chamber"] for h in ab["history"]] == ["A", "A"], ab["history"]
    v = ab["votes"]; assert len(v) == 2 and v[0] == {"date": "2026-05-28", "seq": "1", "location": "Assembly Floor", "chamber": "A", "motion": "Assembly 3rd Reading AB1457 Bryan", "yes": 61, "no": 10, "nv": 8, "result": "pass"}, v
    assert v[1]["chamber"] == "S" and v[1]["motion"] == "Do pass.", v
    lead = [a for a in ab["authors"] if a["primary"]]; assert lead[0]["name"] == "Bryan" and lead[0]["party"] == "D", ab["authors"]
    assert any(a["contribution"] == "PRINCIPAL_COAUTHOR" and a["name"] == "Wicks" for a in ab["authors"]), ab["authors"]
    # 3. between sessions the daily file has no bill tables: keep the data, report it, do not fail
    z3 = OUT / "daily3.zip"
    with zipfile.ZipFile(z3, "w") as z: z.writestr("bill_version_tbl.sql", VERSION_LOAD); z.writestr("LEGISLATOR_TBL.dat", "")
    before = (OUT / "index.json").read_text()
    run(z3)
    assert json.loads((OUT / "last-run.json").read_text())["result"] == "no bills in daily file"
    assert (OUT / "index.json").read_text() == before, "index changed on a file without bills"
    # 4. a new session: the old session's bills stay in the index, the new ones are added
    z4 = OUT / "daily4.zip"
    with zipfile.ZipFile(z2) as src, zipfile.ZipFile(z4, "w") as dst:
        for n in src.namelist():
            data = src.read(n)
            dst.writestr(n, data.replace(b"20252026", b"20272028") if n.endswith(".dat") else data)
    run(z4)
    idx4 = json.loads((OUT / "index.json").read_text()); ch4 = json.loads((OUT / "changes" / "latest.json").read_text())
    assert {"20252026 AB1457", "20252026 SB131", "20252026 SB1196", "20252026 AB50", "20252026 AB69", "20252026 AB70", "20272028 AB1457", "20272028 SB131", "20272028 SB1196", "20272028 AB50", "20272028 AB69", "20272028 AB70"} == set(idx4), idx4.keys()
    assert not ch4["dropped"] and ch4["kept_from_earlier_sessions"] == 6 and sorted(ch4["new"]) == ["20272028 AB1457", "20272028 AB50", "20272028 AB69", "20272028 AB70", "20272028 SB1196", "20272028 SB131"], ch4
    assert (OUT / "20252026" / "SB131.json").exists(), "earlier session's files removed"
    print("bills test passed:", len(idx), "bills; change report", ch["count"], "; no-bills file and new session handled")
    shutil.rmtree(OUT)

if __name__ == "__main__":
    main()
