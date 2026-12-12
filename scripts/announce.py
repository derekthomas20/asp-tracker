"""Tell people about new CMS files, once each, even if an earlier run failed.

What has already been announced is recorded in data/announced.json, which
the workflows commit. Anything in data/manifest.json that is not recorded
there is still owed an announcement, so a run that fails before announcing
(for example because CMS changed a file format and the loader stopped) is
caught up by the next run that succeeds: the daily check, the weekly run,
or the deploy that follows a fix pushed to main.

For new or revised ASP pricing files it writes a GitHub issue title and
body (the workflow opens the issue, which @mentions the owner, so GitHub
emails them).

For a new quarter's first payment limit file it also SENDS the newsletter
(build/newsletter.json, written by build_site.py) to every Buttondown
subscriber, but only after checking that the live site already shows that
quarter. It is sent once per quarter: the quarter is recorded in
data/announced.json straight away, and Buttondown's own email list is
checked for the same subject first. Revised files for a past quarter send
no newsletter.

Needs BUTTONDOWN_API_KEY (a repository secret; the key is in Buttondown
under Settings > API). Without it nothing is sent and the issue holds the
email text to paste into Buttondown.

Usage (from the repository root, after build_site.py and the deploy):
    .venv\\Scripts\\python scripts/announce.py --check
        prints what is still owed; exit code 10 if anything is
    .venv\\Scripts\\python scripts/announce.py --title-file t.txt --body-file b.md --owner NAME
    .venv\\Scripts\\python scripts/announce.py ... --dry-run     (never contacts Buttondown, records nothing)
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MANIFEST_PATH = ROOT / "data" / "manifest.json"
ANNOUNCED_PATH = ROOT / "data" / "announced.json"
NEWSLETTER = ROOT / "build" / "newsletter.json"
SITE_URL = "https://therxcurve.com/"
API_URL = "https://api.buttondown.com/v1/emails"
EMAILS_PAGE = "https://buttondown.com/emails"
TIMEOUT_SECONDS = 60
# GitHub Pages can serve the old copy for a few minutes after a deploy.
LIVE_CHECK_TRIES, LIVE_CHECK_WAIT = 20, 30   # up to 10 minutes
# Statuses Buttondown gives an email that is being, or has been, sent.
SENDING = {"about_to_send", "in_flight", "sent", "throttled", "resending", "partially_sent"}
PENDING_EXIT = 10

CATEGORY_NAMES = {
    "payment_limit": "payment limit file",
    "crosswalk": "NDC-HCPCS crosswalk",
    "noc": "NOC pricing file",
    "vaccine": "vaccine file",
}
MONTHS = {"1": "January", "2": "April", "3": "July", "4": "October"}


def quarter_name(q: str) -> str:
    """'2027Q1' -> 'January 2027' (the month the quarter starts, as CMS names its files)."""
    return f"{MONTHS[q[5]]} {q[:4]}" if len(q) == 6 and q[4] == "Q" else q


def now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def load_announced() -> dict:
    if not ANNOUNCED_PATH.exists():
        raise SystemExit(f"STOPPED: {ANNOUNCED_PATH.relative_to(ROOT)} is missing. It records what has "
                         "already been announced; without it every file would be announced again.")
    return json.loads(ANNOUNCED_PATH.read_text(encoding="utf-8"))


def save_announced(record: dict) -> None:
    ANNOUNCED_PATH.write_text(json.dumps(record, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")


def owed(manifest: dict, record: dict) -> tuple[list[dict], str | None]:
    """Files not yet announced, and the newest quarter if its newsletter is
    still owed (its first payment limit file is in the manifest and no
    newsletter is recorded for it)."""
    done = set(record["files"])
    files = [e for e in manifest["files"] if e["local_path"] not in done]
    quarters = [e["effective_period"] for e in manifest["files"]
                if e["category"] == "payment_limit" and e["version"] == 1]
    latest = max(quarters) if quarters else None
    return files, (latest if latest and latest not in record["newsletters"] else None)


def title(files: list[dict]) -> str:
    kind = "Revised" if all(e["version"] > 1 for e in files) else "New"
    limits = sorted({e["effective_period"] for e in files if e["category"] == "payment_limit"})
    if limits:
        what = "payment limits for " + ", ".join(quarter_name(q) for q in limits)
    else:
        what = ", ".join(sorted({CATEGORY_NAMES.get(e["category"], e["category"]) for e in files}))
    return f"{kind} CMS file{'s' if len(files) > 1 else ''}: {what}"


def body(files: list[dict], owner: str | None, late: bool) -> str:
    lines = [f"@{owner}", ""] if owner else []
    lines += [
        "The automatic update downloaded new or revised files from the "
        "[CMS ASP pricing files page](https://www.cms.gov/medicare/payment/part-b-drugs/asp-pricing-files), "
        "rebuilt the site and published it.",
    ]
    if late:
        lines += ["", "These files were downloaded by an earlier run that did not finish; "
                      "this is the first run since then that built and published the site."]
    lines += ["", "| File | Quarter | New or revised | Posted by CMS |", "|---|---|---|---|"]
    for e in sorted(files, key=lambda e: (e["effective_period"], e["category"])):
        status = "new" if e["version"] == 1 else f"revised (version {e['version']})"
        link = f"[{e['link_text']}]({e['url']})" if e.get("url") else e["link_text"]
        lines.append(f"| {link} | {quarter_name(e['effective_period'])} | {status} | "
                     f"{e.get('posted_date') or 'not listed'} |")
    lines += [
        "",
        "Pages to look at:",
        "",
        f"- [Home]({SITE_URL}): the latest quarter at a glance",
        f"- [Movers]({SITE_URL}movers): biggest payment limit increases and decreases",
        f"- [New & dropped]({SITE_URL}changes): codes added to or removed from the file",
        f"- [Biosimilars]({SITE_URL}biosimilars)",
    ]
    if any(e["version"] > 1 for e in files):
        lines += ["", "A revised file replaces the earlier version as the current one; the earlier "
                      "version stays on each code page under \"earlier version\"."]
    return "\n".join(lines) + "\n"


def site_shows(quarter: str) -> bool:
    """True once the live home page says it was built for this quarter
    (base.html writes <meta name="rxcurve-quarter" content="2027Q1">)."""
    marker = f'<meta name="rxcurve-quarter" content="{quarter}">'
    for attempt in range(1, LIVE_CHECK_TRIES + 1):
        url = f"{SITE_URL}?check={int(time.time())}"
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "rxcurve announce.py",
                                                       "Cache-Control": "no-cache"})
            with urllib.request.urlopen(req, timeout=TIMEOUT_SECONDS) as resp:
                if marker in resp.read().decode("utf-8", "replace"):
                    return True
        except (urllib.error.URLError, TimeoutError) as err:
            print(f"  live site check {attempt}: {err}")
        if attempt < LIVE_CHECK_TRIES:
            time.sleep(LIVE_CHECK_WAIT)
    return False


def buttondown(api_key: str, method: str, url: str, payload: dict | None = None, send: bool = False) -> dict:
    headers = {"Authorization": f"Token {api_key}", "Content-Type": "application/json",
               "User-Agent": "rxcurve announce.py"}
    if send:
        # Buttondown refuses to create an email that sends straight away
        # (status "about_to_send") without this confirmation header.
        headers["X-Buttondown-Live-Dangerously"] = "true"
    req = urllib.request.Request(
        url, method=method, data=json.dumps(payload).encode("utf-8") if payload is not None else None,
        headers=headers)
    with urllib.request.urlopen(req, timeout=TIMEOUT_SECONDS) as resp:
        return json.loads(resp.read())


def already_in_buttondown(api_key: str, subject: str) -> dict | None:
    """An email with this subject that Buttondown already holds, if its list
    can be read. A second guard against sending twice; data/announced.json
    is the first."""
    try:
        listing = buttondown(api_key, "GET", API_URL + "?" + urllib.parse.urlencode({"ordering": "-creation_date"}))
    except (urllib.error.URLError, TimeoutError, ValueError) as err:
        print(f"  could not read Buttondown's email list ({err}); relying on data/announced.json")
        return None
    for e in listing.get("results", []):
        if e.get("subject") == subject:
            return e
    return None


def send_newsletter(quarter: str, record: dict, dry_run: bool) -> tuple[str, bool]:
    """Send the newsletter for quarter. Returns (note for the issue, ok).
    ok is False when it should be tried again by a later run."""
    if not NEWSLETTER.exists():
        raise SystemExit(f"STOPPED: {NEWSLETTER.relative_to(ROOT)} not found; run scripts/build_site.py first.")
    letter = json.loads(NEWSLETTER.read_text(encoding="utf-8"))
    if letter["quarter"] != quarter:
        # The site was built for another quarter; never send an email about the wrong one.
        return (f"**Newsletter not sent:** the site was built for {letter['quarter']}, not {quarter}. "
                "A later run will try again.\n", False)
    pasted = ("<details><summary>Email text</summary>\n\n**Subject:** " + letter["subject"]
              + "\n\n```markdown\n" + letter["body"] + "```\n</details>\n")
    api_key = os.environ.get("BUTTONDOWN_API_KEY", "").strip()
    if dry_run:
        return "**Newsletter not sent** (dry run).\n\n" + pasted, True
    if not api_key:
        record["newsletters"][quarter] = {"status": "not sent: no BUTTONDOWN_API_KEY secret", "at": now()}
        return ("**Newsletter not sent:** the repository has no `BUTTONDOWN_API_KEY` secret. To send it, "
                "start a new email in Buttondown and paste the text below.\n\n" + pasted, True)

    print(f"Checking that {SITE_URL} shows {quarter} before sending...")
    if not site_shows(quarter):
        return (f"**Newsletter not sent yet:** {SITE_URL} did not show {quarter_name(quarter)} within "
                f"{LIVE_CHECK_TRIES * LIVE_CHECK_WAIT // 60} minutes of publishing. The next run will check "
                "again and send it then.\n", False)

    existing = already_in_buttondown(api_key, letter["subject"])
    if existing and existing.get("status") in SENDING:
        record["newsletters"][quarter] = {"status": existing.get("status"), "buttondown_id": existing.get("id"),
                                          "subject": letter["subject"], "at": now(),
                                          "note": "found already in Buttondown; not sent again"}
        return (f"**Newsletter already sent:** Buttondown already has \"{letter['subject']}\" "
                f"(status `{existing.get('status')}`), so it was not sent again.\n", True)

    try:
        # "about_to_send" sends the email to every subscriber straight away.
        sent = buttondown(api_key, "POST", API_URL,
                          {"subject": letter["subject"], "body": letter["body"], "status": "about_to_send"}, send=True)
    except urllib.error.HTTPError as err:
        detail = err.read().decode("utf-8", "replace")[:500]
        return (f"**Sending the newsletter failed** (Buttondown said HTTP {err.code}: {detail}). "
                "The next run will try again, or paste the text below into a new Buttondown email.\n\n"
                + pasted, False)
    status = sent.get("status")
    # Recorded whatever the status, so a later run never sends a second copy.
    record["newsletters"][quarter] = {"status": status, "buttondown_id": sent.get("id"),
                                      "subject": letter["subject"], "at": now()}
    if status not in SENDING:
        return (f"**Check the newsletter:** Buttondown saved \"{letter['subject']}\" with status `{status}` "
                f"instead of sending it. Open it in [Buttondown]({EMAILS_PAGE}) and send it from there.\n", False)
    print(f"Sent Buttondown email {sent.get('id')} (status {status}): {letter['subject']}")
    return (f"**Newsletter sent to subscribers:** \"{letter['subject']}\" "
            f"([Buttondown]({EMAILS_PAGE}), status `{status}`).\n", True)


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--check", action="store_true", help=f"only report what is owed (exit {PENDING_EXIT} if anything)")
    parser.add_argument("--title-file")
    parser.add_argument("--body-file")
    parser.add_argument("--owner", help="GitHub user to @mention so the issue is emailed")
    parser.add_argument("--dry-run", action="store_true", help="never contact Buttondown; record nothing")
    args = parser.parse_args()

    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    record = load_announced()
    files, quarter = owed(manifest, record)
    if args.check:
        print(f"Owed: {len(files)} file announcement(s); newsletter for {quarter or 'none'}.")
        return PENDING_EXIT if files or quarter else 0
    if not (args.title_file and args.body_file):
        parser.error("--title-file and --body-file are needed unless --check")

    ok = True
    note = ""
    if quarter:
        note, ok = send_newsletter(quarter, record, args.dry_run)
    if files:
        late = any(e.get("downloaded_at", "") < (datetime.now(timezone.utc).date().isoformat()) for e in files)
        text = body(files, args.owner, late) + ("\n" + note if note else "")
        Path(args.title_file).write_text(title(files) + "\n", encoding="utf-8")
        Path(args.body_file).write_text(text, encoding="utf-8")
        record["files"] += [e["local_path"] for e in files]
        print(f"{len(files)} new CMS file(s) to announce: {title(files)}")
    elif note:
        # Only the newsletter (e.g. a retry after an earlier send failed).
        Path(args.title_file).write_text(f"Newsletter for {quarter_name(quarter)}\n", encoding="utf-8")
        Path(args.body_file).write_text((f"@{args.owner}\n\n" if args.owner else "") + note, encoding="utf-8")
    else:
        print("Nothing to announce.")
    if not args.dry_run:
        save_announced(record)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
