"""Apply to an Ashby posting using the saved RoleRadar profile.

Fills every field, clicks Submit, then waits for a human to solve the
reCAPTCHA challenge in the headed browser window (never automated).
"""

from __future__ import annotations

import argparse
import contextlib
import json
import time
from datetime import UTC, datetime
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(r"C:\Users\anura\OneDrive\Documents\Default Project")
PROFILE_PATH = ROOT / "data" / "applicant.json"
LEDGER_PATH = ROOT / "data" / "applications.json"
OUT_DIR = ROOT / "data" / "applications"

# The reCAPTCHA challenge only lives ~2 minutes; if it expires unsolved we
# re-click Submit to reopen it rather than waiting out the whole budget with
# a form that will never post. Measured against the live form: a re-click
# reopens a closed challenge in ~6s.
RECLICK_SECONDS = 25.0
MAX_SUBMIT_CLICKS = 80


def answer_yes_no(
    page, question_text: str, answer: str, *, required: bool = True
) -> str | None:
    """Click ``answer`` for the yes/no question containing ``question_text``.

    Returns None when the question is absent and ``required`` is False —
    Ashby forms differ per posting (some have no office question at all).
    """
    locator = page.locator(
        f"xpath=//button[normalize-space(text())='{answer}']"
        f"[ancestor::div[1][contains(normalize-space(.), '{question_text}')]]"
    )
    if locator.count() == 0:
        locator = page.locator(
            f"xpath=//*[contains(normalize-space(text()), '{question_text}')]"
            f"[following::button[normalize-space(text())='{answer}'][1]]"
        )
    if locator.count() == 0:
        if required:
            raise RuntimeError(f"Required yes/no question not found: {question_text!r}")
        return None
    locator.first.click(timeout=8_000)
    return f"{question_text[:40]} -> {answer}"


def fill_labeled(page, label_text: str, value: str) -> bool:
    """Fill the input tied to a label containing ``label_text``.

    Ashby renders custom fields with generated UUID ids and ``type=text``, so
    ``input[type=url]`` is not a reliable selector across postings.
    """
    try:
        page.get_by_label(label_text, exact=False).first.fill(value, timeout=4_000)
        return True
    except Exception:  # noqa: BLE001 - fall through to htmlFor lookup
        pass
    field_id = page.evaluate(
        """(needle) => {
             const lab = Array.from(document.querySelectorAll('label'))
               .find(l => (l.innerText || '').includes(needle));
             return lab && lab.htmlFor ? lab.htmlFor : null;
           }""",
        label_text,
    )
    if not field_id:
        return False
    try:
        page.locator(f"xpath=//input[@id={json.dumps(field_id)}]").fill(
            value, timeout=4_000
        )
        return True
    except Exception:  # noqa: BLE001 - label points at a non-text control
        return False


def choose_option(page, question_text: str, option_text: str) -> str | None:
    """Tick the label carrying ``option_text`` under the given question label.

    Returns None when the posting has no such question (it is not on every
    Ashby form), so callers can treat it as optional.
    """
    question = page.locator(
        f"xpath=//*[contains(normalize-space(text()), '{question_text}')]"
    )
    if question.count() == 0:
        return None
    locator = page.locator(
        f"xpath=(//*[contains(normalize-space(text()), '{question_text}')]"
        f"/following::label[contains(normalize-space(.), '{option_text}')])[1]"
    )
    if locator.count() == 0:
        locator = page.locator(f"xpath=//label[normalize-space(.)='{option_text}']")
    locator.first.click(timeout=8_000)
    return f"{question_text[:40]} -> {option_text}"


def record(
    key: str,
    company: str,
    title: str,
    url: str,
    screenshot: str,
    status: str = "submitted",
    error: str = "",
) -> None:
    ledger = (
        json.loads(LEDGER_PATH.read_text(encoding="utf-8"))
        if LEDGER_PATH.exists()
        else {"applications": {}}
    )
    applications = ledger.setdefault("applications", {})
    existing = applications.get(key, {})
    if existing.get("status") == "submitted":
        return
    applications[key] = {
        "apply_url": url,
        "attempted_at": datetime.now(UTC).isoformat(),
        "attempts": int(existing.get("attempts") or 0) + 1,
        "company": company,
        "confirmation_url": "",
        "error": error,
        "external_id": key.split(":")[-1],
        "job_id": None,
        "screenshot": screenshot,
        "source": "ashby",
        "status": status,
        "title": title,
        "origin": "findjobsin.healthcare",
    }
    LEDGER_PATH.write_text(json.dumps(ledger, indent=2), encoding="utf-8")


def screenshot_safely(page, path: Path) -> bool:
    """Capture the page; a timeout must never abort the run."""
    try:
        page.screenshot(path=str(path), full_page=True, timeout=10_000)
        return True
    except Exception as exc:  # noqa: BLE001 - fonts/animations can hang
        print(f"screenshot failed: {type(exc).__name__}", flush=True)
        return False


def apply(
    url: str,
    resume: Path,
    company: str,
    title: str,
    captcha_wait: int,
    office_answer: str = "No",
    location_answer: str = "",
    headless: bool = False,
) -> None:
    profile = json.loads(PROFILE_PATH.read_text(encoding="utf-8"))
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    posts: list[str] = []
    posted_file = OUT_DIR / f"ashby-{stamp}-posted.json"
    net_file = OUT_DIR / f"ashby-{stamp}-net.log"

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=headless, channel="chrome")
        page = browser.new_page(viewport={"width": 1366, "height": 1400})

        def on_response(response):
            try:
                if response.request.method == "POST" and "ashbyhq.com" in response.url:
                    with net_file.open("a", encoding="utf-8") as fh:
                        fh.write(f"{response.status} {response.url}\n")
            except Exception:  # noqa: BLE001 - request race
                pass
            if "postingApplication" in response.url:
                entry = f"{response.status} {response.url}"
                posts.append(entry)
                # Persist immediately: the window may close right after submit.
                posted_file.write_text(
                    json.dumps({"status": response.status, "url": response.url}),
                    encoding="utf-8",
                )

        page.on("response", on_response)
        page.goto(url, wait_until="networkidle", timeout=60_000)
        page.get_by_text("Apply for this Job", exact=False).first.click(timeout=10_000)
        page.wait_for_timeout(1_500)

        page.fill("#_systemfield_name", f"{profile['first_name']} {profile['last_name']}")
        page.fill("#_systemfield_email", profile["email"])
        page.set_input_files("#_systemfield_resume", str(resume))
        page.wait_for_timeout(2_500)
        answer_yes_no(page, "require sponsorship to work in the US", "Yes")
        if not fill_labeled(page, "LinkedIn URL", profile["linkedin"]):
            # Older postings expose a plain <input type=url>.
            page.fill("input[type=url]", profile["linkedin"])
        # Present only on office-based postings, and worded differently across
        # them ("...into the Mountain View office" vs "...into an office at
        # minimum 3 days a week"); remote postings omit it entirely.
        office = answer_yes_no(
            page, "comfortable coming into", office_answer, required=False
        )
        print(f"office: {office or 'question not present'}", flush=True)
        if location_answer:
            chosen = choose_option(page, "preferred working location", location_answer)
            print(f"location: {chosen or 'question not present'}", flush=True)
        page.get_by_label("Other Job Boards", exact=False).check(timeout=4_000)
        # Voluntary EEOC: reproduce the applicant's own prior selections.
        with contextlib.suppress(Exception):
            page.get_by_label("Male", exact=True).check(timeout=3_000)
        with contextlib.suppress(Exception):
            page.get_by_label("Decline to self-identify", exact=True).last.check(
                timeout=3_000
            )
        with contextlib.suppress(Exception):
            page.get_by_label(
                "I decline to self-identify for protected veteran status", exact=True
            ).check(timeout=3_000)
        print("Filled. Clicking Submit — solve the reCAPTCHA in the window.", flush=True)

        page.get_by_role("button", name="Submit Application").click(timeout=10_000)

        deadline = time.monotonic() + captcha_wait
        success = False
        closed = False
        last_token = ""
        submit_clicks = 0
        last_submit_click = time.monotonic()

        def token_value() -> str:
            try:
                return page.eval_on_selector(
                    "textarea.g-recaptcha-response", "el => el.value || ''"
                )
            except Exception:  # noqa: BLE001 - mid-navigation
                return ""

        def body_text() -> str:
            try:
                return page.inner_text("body").lower()
            except Exception:  # noqa: BLE001 - mid-navigation
                return ""

        def challenge_open() -> bool:
            """True only while the reCAPTCHA challenge is actually on screen.

            The challenge iframe is always present in the DOM (hidden), so a
            count/visibility-by-existence check is permanently true. Measured
            against the live form: closed = visibility:hidden with a hidden
            ancestor chain; open = visibility:visible and ~400x580.
            """
            try:
                return bool(
                    page.evaluate(
                        """() => {
                             const f = [...document.querySelectorAll('iframe')]
                               .find(i => (i.title || '').includes('challenge'));
                             if (!f) return false;
                             const cs = getComputedStyle(f);
                             if (cs.visibility !== 'visible' || cs.display === 'none') {
                               return false;
                             }
                             const r = f.getBoundingClientRect();
                             return r.width > 50 && r.height > 50;
                           }"""
                    )
                )
            except Exception:  # noqa: BLE001 - mid-navigation
                return False

        def click_submit(reason: str) -> None:
            nonlocal submit_clicks, last_submit_click
            submit = page.get_by_role("button", name="Submit Application")
            if submit.count() and submit.first.is_visible():
                submit.first.click(timeout=5_000)
                submit_clicks += 1
                last_submit_click = time.monotonic()
                print(f"clicked Submit ({submit_clicks}) — {reason}", flush=True)

        try:
            while time.monotonic() < deadline:
                body = body_text()
                if any(
                    marker in body
                    for marker in (
                        "application received",
                        "thanks for applying",
                        "thank you for applying",
                        "your application was",
                        "submitted successfully",
                    )
                ) or any(post.startswith("2") for post in posts):
                    success = True
                    break
                if submit_clicks >= MAX_SUBMIT_CLICKS:
                    page.wait_for_timeout(2_000)
                    continue
                token = token_value()
                now = time.monotonic()
                if token and token != last_token:
                    # Fresh token from a solve: re-click to complete the POST.
                    last_token = token
                    click_submit("captcha solved")
                elif (
                    not token
                    and not challenge_open()
                    and now - last_submit_click >= RECLICK_SECONDS
                ):
                    # The challenge expired unsolved (it only lives ~2 minutes)
                    # or never opened. Re-click Submit to bring it back —
                    # otherwise the wait is dead and nothing will ever post.
                    click_submit("no challenge on screen - re-triggering")
                page.wait_for_timeout(2_000)
        except Exception as exc:  # noqa: BLE001 - only a closed window ends this
            closed = "closed" in str(exc).lower() or "TargetClosed" in type(exc).__name__
            print(
                f"wait loop ended: {type(exc).__name__} (closed={closed})",
                flush=True,
            )

        if net_file.exists():
            print("network:", net_file.read_text(encoding="utf-8"), flush=True)

        if posted_file.exists():
            payload = json.loads(posted_file.read_text(encoding="utf-8"))
            if str(payload.get("status", "")).startswith("2"):
                success = True

        shot = OUT_DIR / f"ashby-{stamp}-final.png"
        if not closed:
            screenshot_safely(page, shot)
        print("POSTS:", posts)
        print("SUCCESS:", success)
        print("screenshot:", shot)

        key = f"commure:{url.rstrip('/').split('/')[-1]}"
        if success:
            record(key, company, title, url, str(shot))
        else:
            error = "window closed" if closed else "reCAPTCHA not solved before timeout"
            record(key, company, title, url, str(shot), status="failed", error=error)
            print(f"NOT SUBMITTED: {error}", flush=True)
        with contextlib.suppress(Exception):
            browser.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("url")
    parser.add_argument("--company", default="Commure")
    parser.add_argument("--title", default="Software Engineer, Claims & AI Billing")
    parser.add_argument("--captcha-wait", type=int, default=420)
    parser.add_argument(
        "--office-answer", choices=("Yes", "No"), default="No", help="Mountain View 3 days/week"
    )
    parser.add_argument(
        "--location-answer",
        default="",
        help="Preferred working location when the posting asks (e.g. 'Mountain View, CA')",
    )
    parser.add_argument(
        "--resume",
        default=r"C:\Users\anura\Downloads\Anurag Rai.pdf",
    )
    parser.add_argument(
        "--headless",
        action="store_true",
        help="Run without a window (for verifying fill/re-trigger logic)",
    )
    args = parser.parse_args()
    apply(
        args.url,
        Path(args.resume),
        args.company,
        args.title,
        args.captcha_wait,
        args.office_answer,
        args.location_answer,
        args.headless,
    )
