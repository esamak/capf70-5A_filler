"""End-to-end checks for the built app (docs/index.html) in WebKit, Safari's engine.

Runs the page with iPhone emulation, drives its state and UI, and inspects the
PDFs it generates. Run after `python3 tools/build.py`:

    .venv/bin/pip install pymupdf playwright && .venv/bin/python -m playwright install webkit
    .venv/bin/python tests/test_app.py          # add --shots DIR to save screenshots
    .venv/bin/python tests/test_app.py --chromium   # Chrome / Brave / Edge (playwright install chromium)
"""
import base64
import functools
import http.server
import json
import pathlib
import sys
import tempfile
import threading

import pymupdf
from playwright.sync_api import sync_playwright

ROOT = pathlib.Path(__file__).resolve().parent.parent
L = json.loads((ROOT / "web/layout.json").read_text())
TASKS = {t["id"]: t for t in L["tasks"]}
SHOTS = pathlib.Path(sys.argv[sys.argv.index("--shots") + 1]) if "--shots" in sys.argv else None

# Required (italic) tasks on an annual ASEL evaluation, and the substitutions.
S1 = {"IV.A", "IV.B", "IV.E", "IV.F", "IV.N", "V.A", "VII.A", "VII.B", "IX.B"} | {f"VIII.{c}" for c in "ABCDEF"}
SEA = S1 - {"IV.E", "IV.F"} | {"IV.G", "IV.H"}
MULTI = S1 - {"IX.B"} | {"IX.G"}
XV = {f"XV.{c}" for c in "ABCDG"} | {"XV.E"}  # XV.E stands for the "one approach" rule
FULL = {i: "Q" for i in S1}

failures = 0


def ck(name, ok, extra=""):
    global failures
    failures += not ok
    print("PASS" if ok else "FAIL", name, extra if not ok else "")


# ---- page state helpers -------------------------------------------------------
# Every scenario starts from a complete, signed evaluation; `o` overrides fields,
# `e` lists checked endorsements, `g` sets grades (each U gets a debrief note).
SET = """([o, e, g]) => {
  const s = __capf.state;
  const c = document.createElement('canvas'); c.width = 200; c.height = 60;
  const x = c.getContext('2d'); x.lineWidth = 3; x.moveTo(5, 50); x.lineTo(190, 10); x.stroke();
  const sig = c.toDataURL();
  Object.assign(s, {checkType: 'annual', failRide: false, ipcVerbal: false, ipcDate: '', airplaneClass: 'ASEL',
    date: '2026-11-24', memberName: 'Doe, Jane', capId: '1', aircraft: 'C172', sortieTime: '1.3',
    faaCert: '1', medical: '3rd', flightReview: 'x', cfiExp: '31 Dec 2030', pilotSignDate: '2026-11-24', evalCapId: '9',
    otherEndorsements: '', qualsToRenew: 'C182RENEW', comments: '', includeNotes: true,
    signatures: {evalSignature: sig, pilotSignature: sig, evalInitialsSig: sig}});
  s.endorsements = Object.fromEntries(e.map(k => [k, true]));
  s.grades = g; s.notes = {};
  for (const [k, v] of Object.entries(g)) if (v === 'U') s.notes[k] = 'debriefed ' + k;
  Object.assign(s, o);
  __capf.state = s;
}"""
PDF = """async () => { const b = await __capf.buildPdf(); let s = '';
  for (let i = 0; i < b.length; i += 8192) s += String.fromCharCode(...b.subarray(i, i + 8192)); return btoa(s); }"""


def fitz_xy(x, y):
    """PDF user space -> PyMuPDF page coordinates for this form's MediaBox."""
    return x + 11.9622, 803.991 - y


def inspect(raw):
    """Which grade box is marked in each row, page text, and image placements."""
    d = pymupdf.open(stream=raw, filetype="pdf")
    cent = []
    for i in (0, 1):
        pg = d[i]
        inv = ~pg.transformation_matrix
        c = []
        for dr in pg.get_drawings():
            if dr["type"] == "s" and dr["rect"].width < 6:
                r = dr["rect"]
                p = pymupdf.Point((r.x0 + r.x1) / 2, (r.y0 + r.y1) / 2) * inv
                c.append((p.x, p.y))
        cent.append(c)
    marks = {t["id"]: [g for g in L["grades"]
                       if sum(abs(x - t["boxes"][g][0]) < .6 and abs(y - t["boxes"][g][1]) < .6 for x, y in cent[t["page"]]) == 2]
             for t in L["tasks"]}
    return {
        "marks": marks, "strokes": sum(map(len, cent)),
        "text": [" ".join(p.get_text().split()) for p in d],
        "images": [[im["bbox"] for im in p.get_image_info()] for p in d],
        "words": [p.get_text("words") for p in d],
    }


def at(r, page, word, x0, x1, y0, y1):
    """True if `word` is printed inside the given region (PyMuPDF coordinates)."""
    return any(w[4] == word and x0 <= w[0] and w[2] <= x1 and y0 <= w[1] and w[3] <= y1 for w in r["words"][page])


# Where filled values print (PyMuPDF coordinates).
OTHER_ENDO = (100, 445, 144, 160)
CFI_EXP = (315, 590, 170, 196)


def one_mark_each(r):
    return all(len(v) == 1 for v in r["marks"].values()) and r["strokes"] == 2 * 117


def main():
    class Quiet(http.server.SimpleHTTPRequestHandler):
        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Quiet, directory=str(ROOT / "docs")))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_port}/"

    with sync_playwright() as p:
        if "--chromium" in sys.argv:  # Chrome, Brave, Edge
            b = p.chromium.launch()
            ctx = b.new_context(**p.devices["Pixel 7"], accept_downloads=True)
        else:  # Safari
            b = p.webkit.launch()
            ctx = b.new_context(**p.devices["iPhone 13"], accept_downloads=True)
        pg = ctx.new_page()
        errors = []
        pg.on("pageerror", lambda e: errors.append(str(e)))
        pg.goto(url)
        pg.wait_for_timeout(500)

        def st(o=None, e=(), g=None, js=""):
            pg.evaluate(SET, [o or {}, list(e), g or {}])
            if js:
                pg.evaluate(js)

        def missing(*a, **k):
            st(*a, **k)
            return [m["id"] for m in pg.evaluate("__capf.missingRequired()")]

        def tasks_missing(*a, **k):
            st(*a, **k)
            return [m["id"] for m in pg.evaluate("__capf.missingTasks()")]

        def pdf(*a, **k):
            if a or k:
                st(*a, **k)
            return inspect(base64.b64decode(pg.evaluate(PDF)))

        # ---- required tasks -------------------------------------------------
        for name, o, e, exp in [
            ("annual ASEL", {}, [], S1), ("annual AMEL", {"airplaneClass": "AMEL"}, [], MULTI),
            ("annual ASES", {"airplaneClass": "ASES"}, [], SEA), ("annual AMES", {"airplaneClass": "AMES"}, [], SEA - {"IX.B"} | {"IX.G"}),
            ("+Instrument Demo", {}, ["instrumentDemo"], S1 | XV), ("+G1000 VFR", {}, ["g1000Vfr"], S1 | {"XIV.L"}),
            ("+Orientation", {}, ["orientation"], S1 | {"XXI.B"}), ("+Instructor", {}, ["instructor"], S1 | {"XXII.D"}),
            ("+Check Pilot", {}, ["checkPilot"], S1 | {"XXII.D", "XXIII.C"}),
            ("+endorsements with no italic tasks", {}, ["highPerfDemo", "complexDemo", "mountain", "turbo", "g1000Ifr", "g1000Ip"], S1),
            ("abbreviated: flagged, not required", {"checkType": "abbreviated"}, ["g1000Vfr", "instrumentDemo", "checkPilot"], set()),
        ]:
            got = tasks_missing(o, e)
            ck("required: " + name, set(got) == exp and len(got) == len(exp), set(got) ^ exp)
            if exp:
                st(o, e, {i: "NP" for i in exp})
                ck("  NP doesn't satisfy", {m["id"] for m in pg.evaluate("__capf.missingTasks()")} == exp)
                try:
                    pg.evaluate(PDF)
                    ck("  PDF blocked", False)
                except Exception as ex:
                    ck("  PDF blocked", "not complete" in str(ex))
                g = {i: "Q" for i in exp}
                g["I.A"] = "V"
                r = pdf(o, e, g)
                ck("  every row has exactly one mark", one_mark_each(r), r["strokes"])
                ck("  graded kept, the rest NP", all(r["marks"][i] == [g.get(i, "NP")] for i in TASKS))

        base = {i: "Q" for i in S1 | XV if i != "XV.E"}
        ck("flown circling counts as the approach", tasks_missing({}, ["instrumentDemo"], base) == [])
        ck("verbal circling alone doesn't", tasks_missing({}, ["instrumentDemo"], {**base, "XV.G": "V"}) == ["XV.E"])
        for dt, ok in (("2026-05-01", True), ("2026-04-30", False), ("2026-11-24", True), ("2026-11-25", False), ("", False)):
            got = set(tasks_missing({"ipcVerbal": True, "ipcDate": dt}, ["instrumentDemo"], FULL))
            ck(f"IPC {dt or 'blank'}: {'only XV.G' if ok else 'all of XV'}", got == ({"XV.G"} if ok else XV), got)
        r = pdf({"ipcVerbal": True, "ipcDate": "2026-08-10"}, ["instrumentDemo"], {**FULL, "XV.G": "V"})
        ck("IPC: A-D print NP, comment cites 7.6.3", r["marks"]["XV.A"] == ["NP"] and "7.6.3" in r["text"][2] and "10 Aug 2026" in r["text"][2])

        # ---- failures --------------------------------------------------------
        three = ["instrumentDemo", "g1000Vfr", "highPerfDemo"]
        sat = {**FULL, **{i: "Q" for i in XV}, "XIV.L": "Q"}
        r = pdf({}, three, sat)
        ck("pass: 3 initials, renewal, signatures", len(r["images"][0]) == 3 and "C182RENEW" in r["text"][2]
           and "UNSATISFACTORY" not in r["text"][2] and len(r["images"][2]) == 2, (len(r["images"][0]), len(r["images"][2])))
        for tid in ("IV.B", "I.A", "XIII.D"):
            r = pdf({}, three, {tid: "U"})
            ck(f"U in {tid} fails the ride", pg.evaluate("__capf.missingTasks().length") == 0 and len(r["images"][0]) == 0
               and "C182RENEW" not in r["text"][2] and "UNSATISFACTORY" in r["text"][2] and len(r["images"][2]) == 1 and r["marks"][tid] == ["U"])
        ck("endorsement U: its tasks stop being required", set(tasks_missing({}, three, {"XIV.A": "U"})) == S1 | XV)
        r = pdf({}, three, {**sat, "XIV.A": "U"})
        ck("endorsement U: only its initials drop", len(r["images"][0]) == 2 and "UNSATISFACTORY" not in r["text"][2])
        ck("XXIII U fails CP; IP still needs XXII.D", tasks_missing({}, ["instructor", "checkPilot"], {**FULL, "XXIII.C": "U"}) == ["XXII.D"])
        r = pdf({}, ["instructor", "checkPilot"], {**FULL, "XXIII.C": "Q", "XXII.D": "U"})
        ck("XXII U fails both IP and CP", len(r["images"][0]) == 0 and "UNSATISFACTORY" not in r["text"][2])
        r = pdf({}, [], {**FULL, "XIV.A": "U"})
        ck("U in an unchecked endorsement is ignored", r["marks"]["XIV.A"] == ["NP"] and "UNSATISFACTORY" not in r["text"][2])
        r = pdf({"failRide": True}, three, {**sat, "XIV.A": "U"})
        ck("judgment switch fails the ride", len(r["images"][0]) == 0 and "UNSATISFACTORY" in r["text"][2])

        # ---- certification, signatures, initials, debrief --------------------
        empty = {"faaCert": "", "medical": " ", "flightReview": "", "pilotSignDate": "", "evalCapId": "", "signatures": {}}
        basic = ["f:faaCert", "f:medical", "f:flightReview", "f:pilotSignDate", "f:pilotSignature", "f:evalCapId"]
        ck("complete: nothing missing", missing({}, [], FULL) == [])
        ck("all blank, passed annual", missing(empty, [], FULL) == basic + ["f:evalSignature"])
        for k in ("faaCert", "medical", "flightReview", "pilotSignDate", "evalCapId"):
            ck("only " + k + " blank", missing({k: ""}, [], FULL) == ["f:" + k])
        for keys, g in ((["instructor"], {**FULL, "XXII.D": "Q"}), (["checkPilot"], {**FULL, "XXII.D": "Q", "XXIII.C": "Q"}),
                        (["g1000Ip"], FULL), (["instructor"], {**FULL, "XXII.A": "U"}), (["g1000Ip"], {"I.A": "U"})):
            ck(f"CFI date needed: {keys[0]} {'failed' if 'U' in g.values() else 'passed'}", "f:cfiExp" in missing({"cfiExp": ""}, keys, g))
        ck("CFI date not needed otherwise", "f:cfiExp" not in missing({"cfiExp": ""}, ["g1000Vfr", "orientation"], {**FULL, "XIV.L": "Q", "XXI.B": "Q"}))
        ck("evaluator signature: not needed on a failed ride", missing(empty, [], {"IV.A": "U"}) == basic)
        ck("evaluator signature: needed on a passed abbreviated", "f:evalSignature" in missing({**empty, "checkType": "abbreviated"}, ["g1000Vfr"], {"XIV.L": "Q"}))
        ck("abbreviated endorsement fail: sign or mark unsat", "f:evalSignature" in missing({**empty, "checkType": "abbreviated"}, ["g1000Vfr"], {"XIV.L": "U"})
           and "f:evalSignature" not in missing({**empty, "checkType": "abbreviated", "failRide": True}, ["g1000Vfr"], {"XIV.L": "U"}))
        ini = "__capf.state.signatures={evalSignature:'x',pilotSignature:'x'}"
        ck("initials: required when an endorsement is awarded", missing({}, ["g1000Vfr"], {**FULL, "XIV.L": "Q"}, ini) == ["f:evalInitialsSig"])
        ck("initials: not required with no endorsement", missing({}, [], FULL, ini) == [])
        ck("initials: not required when every checked one failed", missing({}, ["g1000Vfr"], {**FULL, "XIV.L": "U"}, ini) == [])
        ck("initials: not required on a failed ride", missing({}, ["g1000Vfr"], {"IV.A": "U"}, ini) == [])
        ck("initials: still required if one of two failed", missing({}, ["g1000Vfr", "highPerfDemo"], {**FULL, "XIV.L": "U"}, ini) == ["f:evalInitialsSig"])
        no_notes = "__capf.state.notes={}"
        ck("debrief: one per section with a U", missing({}, ["g1000Vfr"], {"IV.A": "U", "V.A": "U", "XIII.A": "U", "XIV.A": "U"}, no_notes) == ["n:IV.A", "n:XIII.A", "n:XIV.A"])
        ck("debrief: general comments don't replace it", missing({"comments": "fine"}, [], {"IV.A": "U"}, no_notes) == ["n:IV.A"])
        ck("debrief: judgment failure needs comments", missing({"failRide": True}, [], FULL) == ["f:comments"])
        st({"comments": "General", "includeNotes": False}, [], {"IV.A": "U", "IV.B": "QT"}, "__capf.state.notes['IV.B']='qtnote'")
        t = pg.evaluate("__capf.commentText()")
        ck("U debrief prints first, even with notes off", t.startswith("IV.A Normal Takeoff and Climb (U): debriefed IV.A") and "qtnote" not in t and "General" in t)

        # ---- None / N/A defaults and initials placement ----------------------
        r = pdf({"cfiExp": ""}, [], FULL)
        ck("blank Other endorsements prints None", at(r, 0, "None", *OTHER_ENDO))
        ck("blank CFI date prints N/A when not IP/CP", at(r, 2, "N/A", *CFI_EXP))
        r = pdf({"otherEndorsements": "Tow pilot", "cfiExp": "31 Dec 2026"}, [], FULL)
        ck("filled values print as entered", at(r, 0, "Tow", *OTHER_ENDO) and not at(r, 0, "None", *OTHER_ENDO)
           and at(r, 2, "Dec", *CFI_EXP) and not at(r, 2, "N/A", *CFI_EXP))
        r = pdf({"cfiExp": "31 Dec 2026"}, ["instructor"], {**FULL, "XXII.D": "Q"})
        ck("CFI date prints for IP", at(r, 2, "Dec", *CFI_EXP))
        r = pdf({"otherEndorsements": "Tow pilot"}, [], {"IV.A": "U"})
        ck("failed ride: Other endorsements prints None", at(r, 0, "None", *OTHER_ENDO) and not at(r, 0, "Tow", *OTHER_ENDO))
        every = [e["key"] for e in L["endorsements"]]
        g = {**FULL, **{i: "Q" for i in XV}, "XIV.L": "Q", "XXI.B": "Q", "XXII.D": "Q", "XXIII.C": "Q"}
        r = pdf({"cfiExp": "x"}, every, g)
        boxes = []
        for e in L["endorsements"]:
            cx, cy = fitz_xy(e["x"], e["y"])
            boxes.append((cx - e["w"] / 2, cy - e["h"] / 2, cx + e["w"] / 2, cy + e["h"] / 2))
        placed = r["images"][0]
        inside = all(any(bx[0] - .1 <= im[0] and im[2] <= bx[2] + .1 and bx[1] - .1 <= im[1] and im[3] <= bx[3] + .1 for bx in boxes) for im in placed)
        ck("initials: one inside each of the 11 boxes", len(placed) == 11 and inside
           and len({next(i for i, bx in enumerate(boxes) if bx[0] - .1 <= im[0] <= bx[2]) * 100 + round(im[1]) for im in placed}) == 11, placed)
        if SHOTS:
            raw = base64.b64decode(pg.evaluate(PDF))
            pymupdf.open(stream=raw, filetype="pdf")[0].get_pixmap(dpi=200, clip=pymupdf.Rect(10, 45, 445, 160)).save(SHOTS / "initials.png")

        # ---- UI: pads, checkboxes, mishap question ---------------------------
        def tab(v):
            pg.click(f"[data-view={v}]")
            pg.wait_for_timeout(200)

        def draw(sel):
            pg.locator(sel).scroll_into_view_if_needed()
            bx = pg.locator(sel + " canvas").bounding_box()
            pg.mouse.move(bx["x"] + 20, bx["y"] + 40)
            pg.mouse.down()
            pg.mouse.move(bx["x"] + 90, bx["y"] + 60)
            pg.mouse.up()

        st({"signatures": {}, "cfiExp": ""}, [], FULL)
        tab("cert")
        ck("initials pad hidden with no endorsement", not pg.is_visible("#initBlock"))
        ck("CFI placeholder says N/A prints", "N/A" in pg.get_attribute("[data-k=cfiExp]", "placeholder"))
        st({"signatures": {}}, ["g1000Vfr", "highPerfDemo"], {**FULL, "XIV.L": "Q"})
        tab("cert")
        ck("initials pad shown, required, lists endorsements", pg.is_visible("#initBlock") and pg.text_content("[data-reqf=evalInitialsSig]") == "Required"
           and "High Performance Demo, G1000 VFR" in pg.inner_text("#initHint"))
        draw("[data-sig=evalInitialsSig]")
        ck("drawing initials satisfies it", pg.text_content("[data-reqf=evalInitialsSig]") == "Required ✓")
        pg.click("[data-clear=evalInitialsSig]")
        ck("clearing un-satisfies it", pg.text_content("[data-reqf=evalInitialsSig]") == "Required")
        draw("[data-sig=pilotSignature]")
        draw("[data-sig=evalSignature]")
        draw("[data-sig=evalInitialsSig]")
        if SHOTS:
            pg.locator("#initBlock").scroll_into_view_if_needed()
            pg.screenshot(path=str(SHOTS / "cert.png"))
        st({}, ["g1000Vfr"], {**FULL, "XIV.L": "U"})
        tab("cert")
        ck("all endorsements failed: initials pad shows not awarded", pg.is_visible("[data-sig=evalInitialsSig] .unsat") and pg.is_disabled("[data-clear=evalInitialsSig]"))
        un, rv = "#unsatRow input", "#view-review [data-k=failRide]"
        ck("unsat checkbox shown for a failed endorsement", pg.is_visible(un) and not pg.is_checked(un))
        pg.check(un)
        ck("checking it locks the signature pad and matches Review", pg.is_visible("[data-sig=evalSignature] .unsat") and pg.is_checked(rv))
        pg.uncheck(un)
        st({}, [], {"I.A": "U"})
        tab("cert")
        ck("Section 1 U: box checked, says why", pg.is_checked(un) and pg.is_checked(rv) and "Set by the U in I.A" in pg.inner_text("#unsatRow")
           and pg.get_attribute(rv, "aria-disabled") == "true")
        pg.click(un, force=True)  # a real tap works; Playwright won't click aria-disabled
        ck("  tapping it keeps it checked and explains", pg.is_checked(un) and pg.is_checked(rv) and pg.evaluate("__capf.rideFailed()")
           and "Change that grade" in pg.inner_text("#toast"))
        tab("review")
        pg.click(rv, force=True)
        ck("  same on the Review tab", pg.is_checked(rv) and "Set by the U in I.A" in pg.inner_text("#view-review"))
        st({}, [], {"I.A": "Q"})
        tab("review")
        ck("  clearing the U unchecks it and removes the note", not pg.is_checked(rv) and pg.get_attribute(rv, "aria-disabled") == "false"
           and "Set by the U" not in pg.inner_text("#view-review"))
        st({}, ["g1000Vfr"], {**FULL, "XIV.L": "U"})
        tab("review")
        pg.click(rv)
        ck("judgment box checks by tapping", pg.is_checked(rv) and pg.evaluate("__capf.state.failRide"))
        pg.click(rv)
        ck("  and unchecks by tapping", not pg.is_checked(rv) and not pg.evaluate("__capf.state.failRide"))

        downloads = []
        pg.on("download", lambda d: downloads.append(d))
        st({}, [], {**FULL, "IV.A": "U"})
        tab("review")
        pg.click("#genBtn")
        pg.wait_for_timeout(200)
        ck("failed ride: mishap question before download", pg.is_visible("#mishapQ") and not downloads)
        pg.click("#mishapYes")
        ck("Yes: report message", "proper channels" in pg.inner_text("#mishapMore") and not downloads)
        with pg.expect_download() as dl:
            pg.click("#mishapGo")
        txt = " ".join(" ".join(x.get_text() for x in pymupdf.open(dl.value.path())).split()).lower()
        ck("Yes: downloads, nothing about it on the form", not any(w in txt for w in ("mishap", "capsis", "incident")))
        pg.wait_for_timeout(300)
        downloads.clear()
        pg.click("#genBtn")
        pg.wait_for_timeout(200)
        pg.click("#mishapYesNo [data-mishap-cancel]")
        pg.wait_for_timeout(300)
        ck("Cancel: no download", not downloads)
        st({}, [], FULL)
        tab("review")
        with pg.expect_download():
            pg.click("#genBtn")
        ck("passed ride: no question", not pg.is_visible("#mishapDlg"))

        st({}, [], {})
        tab("tasks")
        pg.click('.task[data-id="IV.A"] [data-g=Q]')
        pg.reload()
        pg.wait_for_timeout(600)
        ck("a tap survives an immediate reload", pg.evaluate("__capf.state.grades['IV.A']") == "Q")
        # note box follows the grade
        st({}, [], {})
        tab("tasks")
        row = '.task[data-id="IV.C"]'
        note = row + " .note textarea"
        def tap(g):
            pg.click(f"{row} [data-g={g}]")
            pg.wait_for_timeout(150)
        tap("QT")
        ck("QT opens the note box", pg.is_visible(note))
        tap("Q")
        ck("switching QT to Q closes it", not pg.is_visible(note))
        tap("U")
        ck("U (fails the ride) opens it", pg.is_visible(note))
        tap("Q")
        ck("switching U to Q closes it", not pg.is_visible(note))
        tap("QT")
        pg.fill(note, "Slightly fast on final")
        tap("Q")
        ck("a written note: box closes, text kept", not pg.is_visible(note) and pg.inner_text(row + " .notebtn") == "Edit note (not printed)"
           and pg.evaluate("__capf.state.notes['IV.C']") == "Slightly fast on final")
        ck("left-behind note isn't printed", "Slightly fast" not in pg.evaluate("__capf.commentText()")
           and pg.inner_text(row + " .notebtn") == "Edit note (not printed)")
        tab("cert")
        tab("tasks")
        ck("stays closed after switching pages", not pg.is_visible(note))
        tap("QT")
        ck("back to QT shows the note again", pg.is_visible(note) and pg.input_value(note) == "Slightly fast on final")
        ck("  and prints again under QT", "IV.C Soft-Field Takeoff and Climb (QT): Slightly fast on final" in pg.evaluate("__capf.commentText()"))
        tap("QT")
        ck("clearing the grade closes it", not pg.is_visible(note))
        ck("clearing the grade also parks it", "Slightly fast" not in pg.evaluate("__capf.commentText()"))
        pg.click(row + " .notebtn")
        ck("+ Note still opens it by hand", pg.is_visible(note))
        pg.fill(note, "Good recovery")
        ck("editing a parked note while not QT/U prints it", "IV.C Soft-Field Takeoff and Climb (NP): Good recovery" in pg.evaluate("__capf.commentText()")
           and pg.inner_text(row + " .notebtn") == "Edit note")
        tap("V")
        pg.click('.task[data-id="IV.D"] .notebtn')
        pg.fill('.task[data-id="IV.D"] .note textarea', "Discussed technique")
        ck("a note added by hand on another grade prints", "IV.D Soft-Field Approach and Landing (NP): Discussed technique" in pg.evaluate("__capf.commentText()"))
        ck("note on a task changed V (not from QT/U) still prints", "IV.C Soft-Field Takeoff and Climb (V): Good recovery" in pg.evaluate("__capf.commentText()"))
        pg.reload()
        pg.wait_for_timeout(600)
        tab("tasks")
        tap("QT")
        tap("Q")
        pg.reload()
        pg.wait_for_timeout(600)
        tab("tasks")
        ck("parked state survives a reload", "Good recovery" not in pg.evaluate("__capf.commentText()") and pg.inner_text(row + " .notebtn") == "Edit note (not printed)")
        # aircraft dropdown
        opts = pg.evaluate("[...document.querySelectorAll('#acSelect option')].map(o => o.value)")
        ck("aircraft dropdown includes T182 and T206, with G1000", all(a in opts for a in ("Cessna T182", "Cessna T182 G1000", "Cessna T206", "Cessna T206 G1000")), opts)
        ck("it's a real dropdown, no autocomplete list", pg.evaluate("document.querySelector('#acSelect').tagName") == "SELECT" and pg.locator("datalist").count() == 0)
        st({"aircraft": ""}, [], {})
        tab("info")
        ck("blank: 'Select aircraft…', no text box", pg.input_value("#acSelect") == "" and not pg.is_visible("#acOther"))
        pg.select_option("#acSelect", "Cessna T206 G1000")
        ck("picking one saves it", pg.evaluate("__capf.state.aircraft") == "Cessna T206 G1000" and not pg.is_visible("#acOther"))
        pg.select_option("#acSelect", "__other")
        ck("Other… shows a text box", pg.is_visible("#acOther") and pg.evaluate("__capf.state.aircraft") == "")
        pg.fill("#acOther", "Cessna 182 GTN")
        ck("typed aircraft saves", pg.evaluate("__capf.state.aircraft") == "Cessna 182 GTN")
        pg.reload()
        pg.wait_for_timeout(600)
        ck("unlisted aircraft reloads as Other… with its text", pg.input_value("#acSelect") == "__other" and pg.input_value("#acOther") == "Cessna 182 GTN")
        pg.select_option("#acSelect", "Cessna 172")
        pg.reload()
        pg.wait_for_timeout(600)
        ck("listed aircraft reloads selected", pg.input_value("#acSelect") == "Cessna 172" and not pg.is_visible("#acOther"))
        r = pdf({"aircraft": "Cessna T182 G1000"}, [], FULL)
        ck("aircraft prints on the form", at(r, 0, "T182", 440, 590, 95, 112))
        st({"aircraft": "Cessna 182 GTN"}, [], {})
        tab("info")
        ck("loading a draft with an unlisted aircraft shows it under Other…", pg.input_value("#acSelect") == "__other" and pg.input_value("#acOther") == "Cessna 182 GTN")
        ck("no horizontal scroll", pg.evaluate("document.scrollingElement.scrollWidth <= innerWidth"))
        ck("no page errors", not errors, errors)
        b.close()

    print("ALL PASS" if not failures else f"{failures} FAILED")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
