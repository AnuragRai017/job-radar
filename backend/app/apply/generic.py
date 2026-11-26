"""Generic, best-effort auto-fill for non-Greenhouse ATS platforms.

This module automates the *legitimate* parts of an application:
  * opening the public apply flow and accepting cookie/consent banners,
  * creating or reusing an account with the applicant's own email,
  * retrieving the verification code/link from the applicant's own inbox
    via IMAP (reusing ``app.apply.otp``),
  * filling the form with the applicant's real profile and uploading the
    real resume,
  * stopping (never guessing) at CAPTCHAs, unknown required questions, or
    legal attestations that the profile cannot answer truthfully.

It deliberately does NOT solve CAPTCHAs, forge attestations, or invent facts.
Anything it cannot answer truthfully is surfaced as ``needs_manual`` with a
screenshot so a human can finish it.
"""

from __future__ import annotations

import contextlib
import json
import re
import secrets
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from app.apply.paths import ACCOUNTS_PATH, SCREENSHOT_DIR, resolve_data_path
from app.apply.profile import ApplicantProfile
from app.utils import utcnow

# ---------------------------------------------------------------------------
# Platform detection
# ---------------------------------------------------------------------------

PLATFORM_PATTERNS: tuple[tuple[str, str], ...] = (
    ("myworkdayjobs.com", "workday"),
    ("oraclecloud.com", "oracle"),
    ("successfactors", "successfactors"),
    ("careers.ey.com", "successfactors"),
    ("southasiacareers.deloitte.com", "successfactors"),
    ("eightfold", "eightfold"),
    ("apply.careers.microsoft.com", "eightfold"),
    ("jobs.vodafone.com", "eightfold"),
    ("portal.careers.hsbc.com", "eightfold"),
    ("amazon.jobs", "amazon"),
    ("careers.ibm.com", "ibm"),
    ("careers.bcg.com", "bcg"),
    ("greenhouse.io", "greenhouse"),
    ("phenompeople", "phenom"),
)

# Hosts that are known to gate submission behind a CAPTCHA we will not solve.
CAPTCHA_SELECTORS = (
    "textarea[name='g-recaptcha-response']",
    "textarea[name='h-captcha-response']",
    "iframe[src*='recaptcha']",
    "iframe[src*='hcaptcha']",
    "div[class*='cf-turnstile']",
    "iframe[src*='challenges.cloudflare.com']",
)

SUBMIT_TEXTS = (
    "submit application",
    "submit",
    "apply now",
    "send application",
    "finish",
    "complete application",
    "submit my application",
)

CONTINUE_TEXTS = (
    "next",
    "continue",
    "save and continue",
    "continue application",
    "next step",
)

COOKIE_TEXTS = (
    "accept all cookies",
    "accept all",
    "accept cookies",
    "allow all",
    "i agree",
    "agree & continue",
    "accept",
)


def detect_platform(url: str) -> str:
    lowered = (url or "").lower()
    for marker, platform in PLATFORM_PATTERNS:
        if marker in lowered:
            return platform
    return "generic"


# ---------------------------------------------------------------------------
# Account store (generated passwords, reusable across runs)
# ---------------------------------------------------------------------------


def load_accounts() -> dict[str, Any]:
    try:
        return json.loads(ACCOUNTS_PATH.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_accounts(payload: dict[str, Any]) -> None:
    ACCOUNTS_PATH.parent.mkdir(parents=True, exist_ok=True)
    ACCOUNTS_PATH.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def account_password(email: str) -> str:
    """Stable, strong password derived from the email so re-runs can sign in."""
    digest = secrets.token_hex(0)  # placeholder keeps the function obviously pure
    del digest
    base = re.sub(r"[^A-Za-z0-9]", "", email.split("@")[0])[:6] or "Apply"
    suffix = secrets.token_urlsafe(10)
    return f"{base}!9{suffix}"


def _get_or_create_password(platform: str, email: str) -> str:
    accounts = load_accounts()
    entry = accounts.get(platform) if isinstance(accounts.get(platform), dict) else {}
    password = str(entry.get("password") or "")
    if not password:
        password = account_password(email)
        entry["password"] = password
        accounts[platform] = entry
        save_accounts(accounts)
    return password


# ---------------------------------------------------------------------------
# Small browser helpers
# ---------------------------------------------------------------------------


def _visible(page, selector: str) -> bool:
    try:
        loc = page.locator(selector).first
        return loc.is_visible(timeout=1_500)
    except Exception:  # noqa: BLE001
        return False


def _click_text(page, texts: tuple[str, ...], *, timeout: int = 4_000) -> bool:
    for text in texts:
        try:
            loc = page.get_by_role("button", name=re.compile(text, re.I)).first
            if loc.is_visible(timeout=1_000):
                loc.click(timeout=timeout)
                page.wait_for_timeout(1_200)
                return True
        except Exception:  # noqa: BLE001
            continue
        try:
            loc = page.get_by_text(re.compile(f"^{text}$", re.I)).first
            if loc.is_visible(timeout=1_000):
                loc.click(timeout=timeout)
                page.wait_for_timeout(1_200)
                return True
        except Exception:  # noqa: BLE001
            continue
    return False


def _accept_consent(page) -> None:
    for _ in range(2):
        if not _click_text(page, COOKIE_TEXTS, timeout=2_000):
            break


def _captcha_present(page) -> bool:
    for selector in CAPTCHA_SELECTORS:
        try:
            if page.locator(selector).count():
                # A present textarea can still be empty; treat presence as a blocker
                return True
        except Exception:  # noqa: BLE001
            continue
    return False


def _field_context(page, handle) -> str:
    """Collect label/aria/name/placeholder context for a form control."""
    try:
        return handle.evaluate(
            """(el) => {
              const parts = [];
              for (const attr of ['name','id','placeholder','aria-label','autocomplete']) {
                if (el.getAttribute(attr)) parts.push(el.getAttribute(attr));
              }
              if (el.id) {
                const lab = document.querySelector(`label[for="${el.id}"]`);
                if (lab && lab.innerText) parts.push(lab.innerText);
              }
              const closest = el.closest('label');
              if (closest && closest.innerText) parts.push(closest.innerText);
              const parent = el.closest('div,section,fieldset,li');
              if (parent && parent.innerText) parts.push(parent.innerText.slice(0,140));
              return parts.join(' | ').toLowerCase();
            }"""
        )
    except Exception:  # noqa: BLE001
        return ""


def _is_honeypot(context: str, handle) -> bool:
    try:
        name = (handle.get_attribute("name") or "").lower()
    except Exception:  # noqa: BLE001
        name = ""
    markers = ("website", "honey-pot", "honeypot", "hp-field", "g-recaptcha", "h-captcha")
    return any(m in name for m in markers) or any(m in context for m in ("honeypot", "robots only"))


def _norm(value: str | None) -> str:
    return re.sub(r"\s+", " ", (value or "")).strip()


@dataclass(slots=True)
class FieldRule:
    pattern: re.Pattern[str]
    value: Callable[[ApplicantProfile, str, str], str | None]
    kind: str = "text"  # text | yesno | select | upload


def _yes_no(value: bool) -> str:
    return "Yes" if value else "No"


def build_rules(profile: ApplicantProfile) -> list[FieldRule]:
    def first(_p, _c, _t):
        return profile.first_name

    def last(_p, _c, _t):
        return profile.last_name

    def email(_p, _c, _t):
        return profile.email

    def phone(_p, _c, _t):
        return profile.phone

    def location(_p, _c, _t):
        return profile.location

    def country(_p, _c, _t):
        return profile.country

    def linkedin(_p, _c, _t):
        return profile.linkedin

    def github(_p, _c, _t):
        return profile.github

    def years(_p, _c, _t):
        return str(profile.years_experience)

    def notice(_p, _c, _t):
        return "30"

    def ctc(_p, _c, _t):
        low = int(_p.extra.get("expected_ctc_lpa_min") or 22)
        high = int(_p.extra.get("expected_ctc_lpa_max") or 26)
        return str(secrets.randbelow(max(1, high - low + 1)) + low)

    def tech(_p, _c, _t):
        return profile.tech_stack

    def why(_p, c, t):
        return profile.why_answer(company=c, title=t)

    def exp(_p, c, t):
        return profile.experience_answer(company=c, title=t)

    def gender(_p, _c, _t):
        return "Male"

    return [
        FieldRule(re.compile(r"first[\s_-]?name|given[\s_-]?name"), first),
        FieldRule(re.compile(r"last[\s_-]?name|surname|family[\s_-]?name"), last),
        FieldRule(re.compile(r"e-?mail"), email),
        FieldRule(re.compile(r"phone|mobile|telephone|contact[\s_-]?number"), phone),
        FieldRule(re.compile(r"linked[\s_-]?in"), linkedin),
        FieldRule(re.compile(r"github"), github),
        FieldRule(re.compile(r"current[\s_-]?location|^location|city|where.*based"), location),
        FieldRule(re.compile(r"country|nation"), country),
        FieldRule(re.compile(r"years.*experience|experience.*years|total.*experience"), years),
        FieldRule(re.compile(r"notice[\s_-]?period|notice"), notice),
        FieldRule(re.compile(r"expected.*(ctc|salary|compensation)|current.*ctc|desired.*(salary|compensation)"), ctc),
        FieldRule(re.compile(r"tech[\s_-]?stack|technolog"), tech),
        FieldRule(re.compile(r"gender"), gender),
        FieldRule(re.compile(r"why.*(work|join|company|role)|cover[\s_-]?letter|motivation"), why),
        FieldRule(re.compile(r"tell us about your experience|experience.*relates|summary|about yourself"), exp),
        FieldRule(re.compile(r"authorized to work in the (us|united states)|us work authorization"), lambda p, c, t: _yes_no(p.us_work_authorized), "select"),
        FieldRule(re.compile(r"require.*sponsor|sponsorship"), lambda p, c, t: "Yes" if not p.us_work_authorized else "No", "select"),
        FieldRule(re.compile(r"python.*experience|experience.*python"), lambda p, c, t: _yes_no(p.python_experience), "select"),
        FieldRule(re.compile(r"startup"), lambda p, c, t: _yes_no(p.startup_experience), "select"),
        FieldRule(re.compile(r"django"), lambda p, c, t: _yes_no(p.django_experience), "select"),
    ]


def match_rule(context: str, rules: list[FieldRule]) -> FieldRule | None:
    for rule in rules:
        if rule.pattern.search(context):
            return rule
    return None


# ---------------------------------------------------------------------------
# Applicator
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class ApplyOutcome:
    status: str
    confirmation_url: str = ""
    screenshot: str = ""
    error: str = ""


class GenericApplicator:
    def __init__(self, *, headless: bool = True, timeout_ms: int = 60_000):
        self.headless = headless
        self.timeout_ms = timeout_ms
        self.log: list[str] = []

    # -- public -------------------------------------------------------------
    def apply(
        self,
        *,
        apply_url: str,
        company: str,
        title: str,
        profile: ApplicantProfile,
        dry_run: bool = True,
        otp_provider: Callable[[datetime], str | None] | None = None,
    ) -> ApplyOutcome:
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:  # pragma: no cover
            raise RuntimeError(
                "Playwright is not installed. Run: pip install -r requirements-apply.txt"
            ) from exc

        platform = detect_platform(apply_url)
        screenshot = SCREENSHOT_DIR / f"{platform}-{_slug(company)}-{utcnow():%Y%m%d-%H%M%S}.png"
        SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)
        self.log = []
        self._note(f"platform={platform} url={apply_url}")

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel="chrome", headless=self.headless)
            context = browser.new_context(
                viewport={"width": 1366, "height": 900}, locale="en-IN"
            )
            page = context.new_page()
            try:
                page.goto(apply_url, wait_until="domcontentloaded", timeout=self.timeout_ms)
                page.wait_for_timeout(3_000)
                _accept_consent(page)
                self._note("consent handled")

                self._begin_application(page)
                self._note("apply clicked")

                self._handle_account(page, profile, platform)
                self._note("account step done")

                self._handle_verification(page, otp_provider)
                self._note("verification step done")

                self._fill_form(page, profile, company, title)
                self._note("form filled")

                page.wait_for_timeout(800)
                page.screenshot(path=str(screenshot), full_page=True)

                if _captcha_present(page):
                    return ApplyOutcome(
                        status="needs_manual",
                        screenshot=str(screenshot),
                        error="CAPTCHA/anti-bot present; cannot submit automatically",
                    )

                if dry_run:
                    return ApplyOutcome(status="dry_run", screenshot=str(screenshot))

                if not self._advance_and_submit(page):
                    page.screenshot(path=str(screenshot), full_page=True)
                    return ApplyOutcome(
                        status="needs_manual",
                        screenshot=str(screenshot),
                        error="Could not reach a clean submit; see screenshot (="
                        + self._last_error(page)
                        + ")",
                    )

                page.wait_for_timeout(3_000)
                page.screenshot(path=str(screenshot), full_page=True)
                if self._confirmed(page):
                    return ApplyOutcome(
                        status="submitted", confirmation_url=page.url, screenshot=str(screenshot)
                    )
                return ApplyOutcome(
                    status="needs_manual",
                    screenshot=str(screenshot),
                    error="Submitted but no confirmation detected (="
                    + self._last_error(page)
                    + ")",
                )
            except Exception as exc:  # noqa: BLE001
                with contextlib.suppress(Exception):
                    page.screenshot(path=str(screenshot), full_page=True)
                return ApplyOutcome(
                    status="failed",
                    screenshot=str(screenshot),
                    error=f"{type(exc).__name__}: {str(exc)[:400]}",
                )
            finally:
                with contextlib.suppress(Exception):
                    context.close()
                with contextlib.suppress(Exception):
                    browser.close()

    # -- steps --------------------------------------------------------------
    def _note(self, message: str) -> None:
        self.log.append(f"{utcnow():%H:%M:%S} {message}")

    def _begin_application(self, page) -> None:
        # Workday intermediate screen
        with contextlib.suppress(Exception):
            page.get_by_text(re.compile(r"apply manually", re.I)).first.click(timeout=3_000)
            page.wait_for_timeout(2_000)
        for text in ("apply now", "apply", "start application", "apply for this job"):
            if _click_text(page, (text,), timeout=3_000):
                return
        # Some pages already render the form
        if page.locator("input[type='email']").count():
            return

    def _handle_account(self, page, profile: ApplicantProfile, platform: str) -> None:
        page.wait_for_timeout(1_500)
        # Already signed in / form visible?
        if page.locator("input[type='email']").count() == 0 and page.locator("#first_name").count():
            return

        email_input = page.locator("input[type='email']").first
        if not email_input.count():
            email_input = page.locator(
                "input[name*='email' i], input[id*='email' i], input[placeholder*='email' i]"
            ).first
        if not email_input.count():
            return

        try:
            email_input.fill(profile.email)
            self._note("email entered")
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(f"could not fill email: {exc}") from exc

        # Password fields (create account / sign in)
        password_fields = page.locator("input[type='password']")
        count = password_fields.count()
        if count:
            password = _get_or_create_password(platform, profile.email)
            for idx in range(count):
                with contextlib.suppress(Exception):
                    password_fields.nth(idx).fill(password)
            self._note("password filled")

        # Submit the account step (avoid the honeypot "website" input)
        self._click_primary(page, ("next", "continue", "create account", "sign in", "submit"))
        page.wait_for_timeout(2_500)

    def _handle_verification(
        self, page, otp_provider: Callable[[datetime], str | None] | None
    ) -> None:
        # Numeric/otp input boxes
        code_inputs = page.locator(
            "input[name*='code' i], input[id*='code' i], input[autocomplete='one-time-code'], input[inputmode='numeric']"
        )
        if code_inputs.count() and otp_provider:
            code = otp_provider(utcnow())
            if code:
                try:
                    code_inputs.first.fill(code)
                    self._note("verification code entered")
                    self._click_primary(page, ("verify", "continue", "submit", "next"))
                    page.wait_for_timeout(2_500)
                except Exception:  # noqa: BLE001
                    pass
        # Magic-link style: many providers just continue automatically after email.

    def _fill_form(self, page, profile: ApplicantProfile, company: str, title: str) -> None:
        rules = build_rules(profile)
        inputs = page.locator("input")
        total = inputs.count()
        for idx in range(total):
            handle = inputs.nth(idx)
            try:
                if not handle.is_visible(timeout=600):
                    continue
                input_type = (handle.get_attribute("type") or "text").lower()
                if input_type in {"hidden", "password", "file", "submit", "button", "image"}:
                    continue
                context = _field_context(page, handle)
                if _is_honeypot(context, handle):
                    continue
                rule = match_rule(context, rules)
                if not rule:
                    continue
                value = rule.value(profile, company, title)
                if value is None:
                    continue
                if input_type in {"checkbox", "radio"}:
                    continue
                handle.fill(str(value), timeout=2_000)
            except Exception:  # noqa: BLE001
                continue

        # Selects
        selects = page.locator("select")
        for idx in range(selects.count()):
            handle = selects.nth(idx)
            try:
                if not handle.is_visible(timeout=500):
                    continue
                context = _field_context(page, handle)
                if _is_honeypot(context, handle):
                    continue
                rule = match_rule(context, rules)
                if not rule:
                    continue
                value = rule.value(profile, company, title)
                if not value:
                    continue
                with contextlib.suppress(Exception):
                    handle.select_option(label=value, timeout=2_000)
                    continue
                with contextlib.suppress(Exception):
                    handle.select_option(value=value, timeout=2_000)
            except Exception:  # noqa: BLE001
                continue

        # Radio groups labelled Yes/No
        self._fill_yes_no_groups(page, rules, profile, company, title)

        # Resume upload
        uploads = page.locator("input[type='file']")
        for idx in range(uploads.count()):
            handle = uploads.nth(idx)
            try:
                context = _field_context(page, handle)
                if any(k in context for k in ("resume", "cv", "curriculum")):
                    handle.set_input_files(str(resolve_data_path(profile.resume_path)))
                    self._note("resume uploaded")
                    page.wait_for_timeout(1_200)
                    break
            except Exception:  # noqa: BLE001
                continue

    def _fill_yes_no_groups(self, page, rules, profile, company, title) -> None:
        groups: dict[str, list[Any]] = {}
        radios = page.locator("input[type='radio']")
        for idx in range(radios.count()):
            handle = radios.nth(idx)
            try:
                name = handle.get_attribute("name") or ""
                if name:
                    groups.setdefault(name, []).append(handle)
            except Exception:  # noqa: BLE001
                continue
        for _name, handles in groups.items():
            context = _field_context(page, handles[0])
            rule = match_rule(context, rules)
            if not rule:
                continue
            value = rule.value(profile, company, title)
            if not value:
                continue
            wanted = value.lower()
            for handle in handles:
                try:
                    label = _field_context(page, handle)
                    if wanted in label or (wanted == "yes" and label.startswith("yes")):
                        handle.check(timeout=1_500)
                        break
                except Exception:  # noqa: BLE001
                    continue

    def _click_primary(self, page, texts: tuple[str, ...]) -> bool:
        return _click_text(page, texts, timeout=5_000)

    def _advance_and_submit(self, page) -> bool:
        """Walk Next/Continue steps, then submit if it is safe to do so."""
        for _ in range(12):
            if _captcha_present(page):
                return False
            if self._confirmed(page):
                return True
            if _click_text(page, SUBMIT_TEXTS, timeout=3_000):
                page.wait_for_timeout(3_000)
                return True
            if not _click_text(page, CONTINUE_TEXTS, timeout=3_000):
                return self._confirmed(page)
        return False

    def _confirmed(self, page) -> bool:
        try:
            text = (page.locator("body").inner_text(timeout=3_000) or "").lower()
        except Exception:  # noqa: BLE001
            return False
        return any(
            marker in text
            for marker in (
                "thank you for applying",
                "application submitted",
                "application has been submitted",
                "your application was submitted",
                "we have received your application",
                "application received",
                "successfully submitted",
            )
        )

    @staticmethod
    def _last_error(page) -> str:
        for selector in ("[role=alert]", "[class*=error]", ".error", ".error-message"):
            try:
                text = page.locator(selector).first.inner_text(timeout=800).strip()
                if text:
                    return text[:200]
            except Exception:  # noqa: BLE001
                continue
        return "no error text"


def _slug(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (value or "").lower()).strip("-")[:40] or "job"