"""Add biosimilars that are new in the CMS files to the biosimilar_groups sheet.

Runs after scripts/parse.py. Looks at the latest quarter's payment limit
file for biosimilar codes (HCPCS Q5101-Q5299, or a CMS descriptor or note
that says biosimilar / 8% of reference add-on) that are not in the sheet
yet, under any role or verified status, and works out each one's molecule
from CMS text only (the short descriptor, e.g. "Inj, aflibercept-jbvf, 1 mg",
or the crosswalk's generic name):

  - molecule already in the sheet, with one verified reference product
    billed in the same unit: added with verified = yes, so it is published
    on the next build;
  - anything else (a new molecule, a different billing unit, or no molecule
    in the CMS text, e.g. "Inj, filkri, 1 mcg"): added with verified = no
    and molecule "To check", for the owner to fill in.

Rows are written through a small Google Apps Script web app attached to
the sheet (google_apps_script/biosimilar_groups_webhook.gs explains the
one-time setup). It needs two environment variables, repository secrets on
GitHub: GROUPS_SHEET_WEBHOOK (the web app URL) and GROUPS_SHEET_TOKEN (the
shared password saved in the script's properties). Without them nothing is
written and the note lists the rows to paste in by hand.

The sheet holds no prices; every number still comes from the CMS files.

Usage (from the repository root, after parse.py):
    .venv\\Scripts\\python scripts/sync_groups.py --note-file groups_note.md
    .venv\\Scripts\\python scripts/sync_groups.py --note-file groups_note.md --dry-run
Exit code 0 always unless something unexpected happens; it prints
"added=N" so the workflow knows whether to fetch the sheet again.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request
from datetime import date
from pathlib import Path

import duckdb

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = ROOT / "data" / "asp.duckdb"
COLUMNS = ["molecule", "hcpcs", "role", "brand_names", "cms_description", "qualifies_8pct",
           "valid_from", "valid_to", "verified", "source", "notes"]
UNKNOWN_MOLECULE = "To check"
BIOSIMILAR_CODE = re.compile(r"Q5[12]\d\d")
# Biosimilar nonproprietary names end in a four-letter suffix: "aflibercept-jbvf".
SUFFIXED = re.compile(r"\b([a-z][a-z ]*?[a-z])-[a-z]{4}\b")
ADDON_NOTE = "8% of reference add-on applied"


def same_unit(a: str | None, b: str | None) -> bool:
    return " ".join((a or "").upper().split()) == " ".join((b or "").upper().split())


def find_new(con) -> tuple[str, list[dict]]:
    quarter = con.execute("SELECT max(effective_quarter) FROM payment_limits").fetchone()[0]
    sheet = con.execute("SELECT molecule, hcpcs_code, role, verified FROM biosimilar_groups").fetchall()
    in_sheet = {code for _, code, _, _ in sheet}
    molecules = {m.lower(): m for m, _, _, _ in sheet if m and m != UNKNOWN_MOLECULE}
    refs: dict[str, set[str]] = {}
    for m, code, role, verified in sheet:
        if role == "reference" and verified:
            refs.setdefault(m, set()).add(code)
    rows = con.execute("""
        SELECT p.hcpcs_code, p.short_description, p.hcpcs_dosage, coalesce(p.notes, ''), p.source_file,
               (SELECT list(DISTINCT x.drug_name) FROM crosswalks x
                 WHERE x.hcpcs_code = p.hcpcs_code AND x.effective_quarter = p.effective_quarter
                   AND x.is_current AND x.crosswalk_type = 'ASP'),
               (SELECT list(DISTINCT x.drug_generic_name) FROM crosswalks x
                 WHERE x.hcpcs_code = p.hcpcs_code AND x.effective_quarter = p.effective_quarter
                   AND x.is_current AND x.crosswalk_type = 'ASP')
        FROM payment_limits p
        WHERE p.is_current AND p.effective_quarter = ?
        ORDER BY p.hcpcs_code
    """, [quarter]).fetchall()
    units = {code: unit for code, _, unit, *_ in rows}

    found = []
    for code, desc, unit, notes, source, brands, generics in rows:
        looks = (BIOSIMILAR_CODE.fullmatch(code) or "biosimilar" in (desc or "").lower()
                 or ADDON_NOTE.lower() in notes.lower())
        if not looks or code in in_sheet:
            continue
        text = " ".join([desc or ""] + [g for g in (generics or []) if g]).lower()
        molecule = next((molecules[m] for m in sorted(molecules, key=len, reverse=True) if m in text), None)
        why = ""
        if molecule is None:
            m = SUFFIXED.search(text)
            why = ("new molecule, no reference product in the sheet yet" if m
                   else "the CMS files do not name its molecule")
            molecule = m.group(1).strip().capitalize() if m else UNKNOWN_MOLECULE
            verified = False
        else:
            ref = refs.get(molecule, set())
            if len(ref) != 1:
                verified, why = False, f"{molecule} has {len(ref)} verified reference products in the sheet"
            elif not same_unit(units.get(next(iter(ref))), unit):
                verified, why = False, f"billing unit {unit} differs from the reference product's"
            else:
                verified = True
        names = sorted({b.strip() for b in (brands or []) if b and b.strip()})
        found.append({
            "molecule": molecule, "hcpcs": code, "role": "biosimilar",
            "brand_names": "; ".join(names), "cms_description": desc or "",
            "qualifies_8pct": "yes" if ADDON_NOTE.lower() in notes.lower() else "",
            "valid_from": "", "valid_to": "", "verified": "yes" if verified else "no",
            "source": f"CMS {quarter} payment limit file ({source.rsplit('/', 1)[-1]})",
            "notes": f"Added automatically {date.today().isoformat()}" + (f"; to check: {why}" if why else ""),
        })
    return quarter, found


def clean(value: str) -> str:
    """One line of text per cell. (The Apps Script writes cells as plain text,
    so nothing is read as a formula or a date.)"""
    return " ".join(value.split())


def post(url: str, token: str, rows: list[dict]) -> dict:
    payload = {"token": token, "columns": COLUMNS,
               "rows": [{k: clean(str(r[k])) for k in COLUMNS} for r in rows]}
    req = urllib.request.Request(url, method="POST", data=json.dumps(payload).encode("utf-8"),
                                 headers={"Content-Type": "application/json", "User-Agent": "rxcurve sync_groups.py"})
    # Apps Script answers with a redirect to its result; urllib follows it with a GET.
    with urllib.request.urlopen(req, timeout=120) as resp:
        text = resp.read().decode("utf-8", "replace")
    try:
        return json.loads(text)
    except ValueError:
        raise RuntimeError(f"the web app did not answer with JSON (is it deployed for 'Anyone'?): {text[:200]}")


def table(rows: list[dict]) -> str:
    out = ["| " + " | ".join(COLUMNS) + " |", "|" + "---|" * len(COLUMNS)]
    out += ["| " + " | ".join(str(r[k]).replace("|", "/") for k in COLUMNS) + " |" for r in rows]
    return "\n".join(out) + "\n"


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--note-file", required=True, help="Markdown note for the GitHub issue (written only if rows are found)")
    parser.add_argument("--dry-run", action="store_true", help="list the rows but never write to the sheet")
    args = parser.parse_args()

    con = duckdb.connect(str(DB_PATH), read_only=True)
    quarter, rows = find_new(con)
    con.close()
    if not rows:
        print(f"No new biosimilars in {quarter}.\nadded=0")
        return 0
    for r in rows:
        print(f"  {r['hcpcs']} {r['brand_names'] or r['cms_description']}: {r['molecule']}, verified={r['verified']}")

    published = [r for r in rows if r["verified"] == "yes"]
    waiting = [r for r in rows if r["verified"] != "yes"]
    url = os.environ.get("GROUPS_SHEET_WEBHOOK", "").strip()
    token = os.environ.get("GROUPS_SHEET_TOKEN", "").strip()
    note = [f"### New biosimilars in the {quarter} CMS file", ""]
    added = 0
    if args.dry_run or not (url and token):
        reason = "dry run" if args.dry_run else "the GROUPS_SHEET_WEBHOOK and GROUPS_SHEET_TOKEN secrets are not set"
        note += [f"**Not added to the sheet** ({reason}). Paste these rows into the biosimilar_groups sheet:", "", table(rows)]
        print(f"Not written to the sheet ({reason}).")
    else:
        try:
            answer = post(url, token, rows)
        except (urllib.error.URLError, TimeoutError, RuntimeError) as err:
            note += [f"**Adding these rows to the sheet failed** ({err}). Paste them in by hand:", "", table(rows)]
            Path(args.note_file).write_text("\n".join(note) + "\n", encoding="utf-8")
            print(f"FAILED: {err}\nadded=0")
            return 1
        if not answer.get("ok"):
            note += [f"**The sheet refused the rows** ({answer.get('error')}). Paste them in by hand:", "", table(rows)]
            Path(args.note_file).write_text("\n".join(note) + "\n", encoding="utf-8")
            print(f"FAILED: sheet answered {answer}\nadded=0")
            return 1
        added = len(answer.get("added", []))
        note += [f"Added {added} row(s) to the biosimilar_groups sheet:", "", table(rows)]
    if published:
        when = "Published on the site in this run" if added else "Published as soon as these rows are in the sheet"
        note += [f"{when} (verified = yes, molecule already has a reference product): "
                 + ", ".join(f"{r['brand_names'] or r['hcpcs']} ({r['hcpcs']}, {r['molecule']})" for r in published), ""]
    if waiting:
        note += ["**Needs you** (verified = no until you fill in the molecule and change verified to yes):", ""]
        note += [f"- {r['hcpcs']} {r['brand_names'] or r['cms_description']}: {r['notes'].split('to check: ')[-1]}"
                 for r in waiting]
    Path(args.note_file).write_text("\n".join(note) + "\n", encoding="utf-8")
    print(f"added={added}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
