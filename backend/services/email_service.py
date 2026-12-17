"""Send report notification, welcome, and admin emails via AgentMail (SMTP or HTTP API)."""

import logging
from pathlib import Path
from typing import List, Optional

from dotenv import load_dotenv
from jinja2 import Environment, FileSystemLoader, select_autoescape

from database import SessionLocal
from config import get_frontend_url
from models.db_models import Subscription, User, Execution, Report
from services.cost_facts import parse_metadata

# Sending lives in email_delivery and brief formatting in email_brief_format;
# these names are re-exported because routers, scripts/send_announcement_email.py
# and backend/scripts/send_email_samples.py import them from here.
from services import email_delivery
from services.email_delivery import (  # noqa: F401
    SMTP_TIMEOUT_SECONDS,
    SENT,
    UNKNOWN,
    FAILED,
    _EMAIL_LOGO_DATA_URI,
    _EMAIL_LOGO_PNG_BYTES,
    _get_api_key,
    _get_smtp_password,
    _get_agentmail_base,
    _get_smtp_host,
    _get_smtp_port,
    _get_smtp_user,
    _get_inbox_id,
    _smtp_send_each,
    _api_send_each,
    _never_connected,
    _deliver,
    _delivered_any,
)
from services.email_brief_format import (  # noqa: F401
    BRIEF_SECTION_TOKENS,
    _convert_inline_markdown_to_html,
    _convert_markdown_lists_to_html,
    _format_brief_narrative_for_email,
)

# Load env from backend/.env
_env_path = Path(__file__).resolve().parent.parent / ".env"
load_dotenv(dotenv_path=_env_path)
load_dotenv(dotenv_path=_env_path.parent.parent / ".env")

# Setup Jinja2 template environment
_template_dir = Path(__file__).resolve().parent.parent / "templates"
_jinja_env = Environment(
    loader=FileSystemLoader(_template_dir),
    autoescape=select_autoescape(['html', 'xml'])
)

# Brand colors and layout (email-safe inline styles)
_BRAND_PRIMARY = "#2563eb"   # blue-600
_FONT_FAMILY = "'Segoe UI', Tahoma, Geneva, Verdana, sans-serif"

logger = logging.getLogger(__name__)


_jinja_env.globals["email_logo_src"] = _EMAIL_LOGO_DATA_URI


def _detect_text_direction(text: str) -> str:
    """
    Detect if text contains RTL (right-to-left) characters.
    Returns 'rtl' for Hebrew, Arabic, Persian, etc., otherwise 'ltr'.
    """
    if not text:
        return "ltr"
    
    # RTL Unicode ranges:
    # Hebrew: 0x0590-0x05FF
    # Arabic: 0x0600-0x06FF, 0x0750-0x077F, 0xFB50-0xFDFF, 0xFE70-0xFEFF
    # Persian/Urdu additions are within Arabic range
    rtl_chars = 0
    total_chars = 0
    
    for char in text:
        code = ord(char)
        # Skip whitespace and punctuation
        if char.isspace() or not char.isalnum():
            continue
        total_chars += 1
        # Check if character is in RTL range
        if (0x0590 <= code <= 0x05FF or  # Hebrew
            0x0600 <= code <= 0x06FF or  # Arabic
            0x0750 <= code <= 0x077F or  # Arabic Supplement
            0xFB50 <= code <= 0xFDFF or  # Arabic Presentation Forms-A
            0xFE70 <= code <= 0xFEFF):   # Arabic Presentation Forms-B
            rtl_chars += 1
    
    # If more than 30% of characters are RTL, consider the text RTL
    if total_chars > 0 and (rtl_chars / total_chars) > 0.3:
        return "rtl"
    return "ltr"

def _html_email_wrapper(
    title: str,
    inner_body: str,
    preheader: Optional[str] = None,
) -> str:
    """Wrap email content in a consistent Flowdeck layout; content centered, with Flowdeck title."""
    preheader_html = ""
    if preheader:
        preheader_html = f'<div style="display:none;max-height:0;overflow:hidden;mso-hide:all;">{preheader}</div>'
    logo_html = ""
    if _EMAIL_LOGO_DATA_URI:
        logo_html = (
            f'<img src="{_EMAIL_LOGO_DATA_URI}" alt="Flowdeck" width="34" height="34" '
            'style="display:block;width:34px;height:34px;border:0;outline:none;text-decoration:none;">'
        )
    else:
        logo_html = (
            '<div style="width:34px;height:34px;border-radius:10px;background:#dbeafe;'
            'text-align:center;line-height:34px;font-size:13px;font-weight:700;color:#1d4ed8;">FD</div>'
        )
    return f"""
<!DOCTYPE html>
<html>
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <meta http-equiv="X-UA-Compatible" content="IE=edge">
</head>
<body style="margin:0;padding:0;background:#dbe4ee;font-family:{_FONT_FAMILY};color:#0f172a;">
  {preheader_html}
  <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="background:#dbe4ee;">
    <tr><td align="center" style="padding:28px 16px;">
      <table role="presentation" width="600" align="center" cellspacing="0" cellpadding="0" style="width:100%;max-width:600px;margin:0 auto;background:#f4f7fa;border:1px solid #bfccda;border-collapse:separate;border-spacing:0;border-radius:20px;">
        <tr>
          <td style="padding:26px 40px 22px;background:#1b2638;border-bottom:1px solid #314154;">
            <table role="presentation" cellspacing="0" cellpadding="0" style="margin:0 0 18px;">
              <tr>
                <td style="vertical-align:middle;">{logo_html}</td>
                <td style="padding-left:12px;vertical-align:middle;">
                  <p style="margin:0;font-size:13px;line-height:1.4;color:#bfdbfe;text-transform:uppercase;letter-spacing:0.18em;font-weight:700;">Flowdeck</p>
                </td>
              </tr>
            </table>
            <h1 style="margin:0 0 12px;font-size:28px;line-height:1.2;color:#f8fafc;font-weight:700;">{title}</h1>
            <div style="font-size:15px;line-height:1.7;color:#d7e0ea;">
              {inner_body}
            </div>
          </td>
        </tr>
        <tr>
          <td style="padding:18px 40px 24px;background:#eef3f7;border-top:1px solid #d5dee8;">
            <p style="margin:0;font-size:12px;color:#64748b;">
              You received this email because you use <strong>Flowdeck</strong>.
            </p>
            <p style="margin:12px 0 0;font-size:11px;color:#94a3b8;">
              &copy; Flowdeck. All rights reserved.
            </p>
          </td>
        </tr>
      </table>
    </td></tr>
  </table>
</body>
</html>"""


def _get_frontend_url() -> str:
    """Public frontend base URL (web app users open in the browser). Used for all links in emails — dashboard, stock pages, etc. Set FRONTEND_URL in .env (e.g. https://your-domain.com); never use the backend API URL here."""
    return get_frontend_url()


def get_subscriber_emails_for_ticker(ticker: str) -> List[str]:
    """Return distinct user emails subscribed to the given ticker."""
    ticker_upper = (ticker or "").strip().upper()
    if not ticker_upper:
        return []
    db = SessionLocal()
    try:
        rows = (
            db.query(User.email)
            .join(Subscription, Subscription.user_id == User.id)
            .filter(Subscription.ticker == ticker_upper, Subscription.email_updates)
            .distinct()
            .all()
        )
        return [r.email for r in rows if r.email]
    finally:
        db.close()


_CHANGES_HEADING = "Changes since last report"

_REPORT_EMAIL_WITH_CHANGES = """{% extends "report_notification_email.html" %}
{% block content %}
<div style="margin:0 0 24px;">
  <p style="margin:0 0 12px;font-size:13px;line-height:1.4;color:#64748b;text-transform:uppercase;letter-spacing:0.08em;font-weight:700;">{{ changes_heading }}</p>
  <ul style="margin:0;padding-left:20px;font-size:14px;line-height:1.6;color:#334155;">
    {% for line in change_lines %}<li style="margin:4px 0;">{{ line }}</li>{% endfor %}
  </ul>
</div>
{{ super() }}
{% endblock %}
"""


def _fmt_score(value: float) -> str:
    return f"{value:g}"


def _report_change_lines(changes: Optional[dict]) -> List[str]:
    """Plain lines for the "Changes since last report" block; [] when there is no earlier run."""
    if not changes:
        return []
    lines: List[str] = []
    since = f" on {changes['previous_date']}" if changes.get("previous_date") else ""
    previous_call, current_call = changes.get("previous_call"), changes.get("current_call")
    if changes.get("call_changed"):
        lines.append(f"Call: {previous_call} → {current_call}")
    elif changes.get("call_unchanged"):
        lines.append(f"Call: {current_call}, same as{since}")
    elif previous_call and not current_call:
        lines.append(f"Call: none in this report (was {previous_call}{since})")
    for item in changes.get("score_changes") or []:
        lines.append(f"{item['name']}: {_fmt_score(item['previous'])} → {_fmt_score(item['current'])}")
    for item in changes.get("new_reports") or []:
        lines.append(f"{item['name']}: new in this report")
    for item in changes.get("dropped_reports") or []:
        lines.append(f"{item['name']}: not in this report")
    if not lines:
        return []
    if len(lines) == 1 and lines[0].startswith("Call:") and not changes.get("call_changed"):
        lines.append(f"No score changes since the report{since}")
    return lines


def _build_report_email_bodies(
    ticker: str,
    recommendation: Optional[str] = None,
    confidence: Optional[float] = None,
    scores: Optional[dict] = None,
    changes: Optional[dict] = None,
) -> tuple[str, str, str]:
    """Return (subject, text_body, html_body). Link is to the stock page only, not a specific report.

    ``changes`` is report_service.diff_run_reports output against the previous
    completed run, or None for a first run (then no changes block at all).
    """
    display_confidence = confidence
    # Backward compatibility: some callers/store metadata as normalized 0-1 confidence.
    if display_confidence is not None and 0 <= display_confidence <= 1:
        display_confidence = display_confidence * 5

    report_url = f"{_get_frontend_url()}/tickers/{ticker.upper()}"
    ticker_upper = ticker.upper()
    subject = f"Your {ticker_upper} report is ready — Flowdeck"
    change_lines = _report_change_lines(changes)
    if changes and changes.get("call_changed"):
        subject = f"{ticker_upper}: call changed {changes['previous_call']} → {changes['current_call']}"
    summary_lines = []
    if recommendation:
        summary_lines.append(f"Recommendation: {recommendation}")
    if display_confidence is not None:
        summary_lines.append(f"Confidence: {display_confidence:.0f}/5")
    # Add scores to text body
    if scores:
        summary_lines.append("")
        summary_lines.append("Analysis Scores:")
        for report_type, report_data in scores.items():
            score = report_data.get("score")
            score_label = report_data.get("score_label")
            if score is not None or score_label:
                display_name = report_type.replace("_", " ").title()
                if score is not None:
                    summary_lines.append(f"  • {display_name}: {score:.0f}/5" + (f" ({score_label})" if score_label else ""))
                elif score_label:
                    summary_lines.append(f"  • {display_name}: {score_label}")
    
    if change_lines:
        summary_lines.append("")
        summary_lines.append(_CHANGES_HEADING + ":")
        summary_lines.extend(f"  • {line}" for line in change_lines)

    summary_lines.append("")
    summary_lines.append(f"View full report: {report_url}")
    text_body = "\n".join(summary_lines)
    if not summary_lines or summary_lines == [""]:
        text_body = f"Your analysis report for {ticker_upper} is ready.\n\nView your report: {report_url}"

    # These variables are kept for backwards compatibility with older templates,
    # but the current template reads data directly from the context.
    
    # Prepare scores data for template
    scores_list = []
    bull_view = None
    bear_view = None
    neutral_view = None
    key_insights = []
    
    if scores:
        for report_type, report_data in scores.items():
            score = report_data.get("score")
            score_label = report_data.get("score_label")
            # Only include items that have a score, exclude final_trade_decision
            if score is not None and report_type != "final_trade_decision":
                display_name = report_type.replace("_", " ").title()
                # Remove " Report" suffix from display name
                display_name = display_name.replace(" Report", "")
                # Use consistent terminology with frontend
                if display_name == "Investment Plan":
                    display_name = "Research"
                # Color code based on score (1-5 scale, matching the frontend tiers)
                if score <= 1.5:
                    score_color = "#dc2626"  # red-600 (Poor)
                elif score <= 2.5:
                    score_color = "#d97706"  # amber-600 (Fair)
                elif score <= 3.5:
                    score_color = "#2563eb"  # blue-600 (Good)
                else:
                    score_color = "#16a34a"  # green-600 (Excellent)
                
                scores_list.append({
                    "name": display_name,
                    "score": f"{score:.0f}",
                    "label": score_label,
                    "color": score_color
                })
            
            # Extract bull/bear/neutral viewpoints (keep as list for bullet points in email).
            # investment_plan (Research Manager) now carries the debate viewpoints;
            # final_trade_decision is checked for backward compatibility with historical runs.
            if report_type in ("investment_plan", "trader_investment_plan", "final_trade_decision"):
                if not bull_view and report_data.get("bull_viewpoint"):
                    bv = report_data.get("bull_viewpoint")
                    if isinstance(bv, list) and bv:
                        bull_view = bv
                    elif isinstance(bv, str) and bv:
                        bull_view = [bv]
                if not bear_view and report_data.get("bear_viewpoint"):
                    bv = report_data.get("bear_viewpoint")
                    if isinstance(bv, list) and bv:
                        bear_view = bv
                    elif isinstance(bv, str) and bv:
                        bear_view = [bv]
                if not neutral_view and report_data.get("neutral_viewpoint"):
                    nv = report_data.get("neutral_viewpoint")
                    if isinstance(nv, list) and nv:
                        neutral_view = nv
                    elif isinstance(nv, str) and nv:
                        neutral_view = [nv]
            
            # Extract key takeaways/insights only from Market, News & Sentiment, and Fundamentals reports
            if report_type in ("market_report", "sentiment_report", "fundamentals_report"):
                if report_data.get("key_takeaways"):
                    takeaways = report_data.get("key_takeaways")
                    if isinstance(takeaways, list):
                        key_insights.extend(takeaways[:2])  # Limit to first 2 per report
                    elif isinstance(takeaways, str):
                        key_insights.append(takeaways)
    
    # Limit key insights to 4 total (to keep email concise)
    key_insights = key_insights[:4] if key_insights else None
    
    # Render HTML from template
    try:
        # The changes block goes at the top of the template's content block,
        # just under the intro, via super(), so the shared template stays as is.
        template = (
            _jinja_env.from_string(_REPORT_EMAIL_WITH_CHANGES)
            if change_lines
            else _jinja_env.get_template("report_notification_email.html")
        )
        # Detect text direction from key insights and viewpoints
        text_to_check = " ".join([
            " ".join(key_insights) if key_insights else "",
            " ".join(bull_view) if bull_view else "",
            " ".join(bear_view) if bear_view else "",
            " ".join(neutral_view) if neutral_view else "",
        ])
        text_direction = _detect_text_direction(text_to_check)
        html_body = template.render(
            ticker=ticker_upper,
            recommendation=recommendation,
            confidence=f"{display_confidence:.0f}" if display_confidence is not None else None,
            scores=scores_list if scores_list else None,
            key_insights=key_insights,
            bull_view=bull_view,
            bear_view=bear_view,
            neutral_view=neutral_view,
            report_url=report_url,
            profile_url=f"{_get_frontend_url()}/profile",
            preheader=f"New analysis for {ticker_upper}. " + (f"Recommendation: {recommendation}." if recommendation else "View your report."),
            text_direction=text_direction,
            changes_heading=_CHANGES_HEADING,
            change_lines=change_lines,
        )
    except Exception:
        # Fallback to simple wrapper if template fails
        html_body = _html_email_wrapper(
            title=f"Report for {ticker_upper}",
            inner_body=f"<p>Your report for {ticker_upper} is ready. <a href='{report_url}'>View report</a></p>",
            preheader=f"New analysis for {ticker_upper}."
        )
    
    return subject, text_body, html_body


def deliver_watchlist_update_email(user_email: str, article: dict, moves: list, local_date: str) -> str:
    """Send one grounded morning article; return SENT, UNKNOWN or FAILED for the recipient.

    The caller needs all three: a sure failure (rotated SMTP password, refused
    connection, no transport) must be retried, while a timeout after the message
    may have gone out must not be, or the user gets a second copy.
    """
    profile_url = f"{_get_frontend_url()}/profile#overview"
    subject = "Flowdeck watchlist: " + " ".join(str(article["headline"]).split())[:160]
    html_body = _jinja_env.get_template("watchlist_update_email.html").render(
        article=article, moves=moves, local_date=local_date, profile_url=profile_url,
    )
    paragraphs = [article["headline"], article["introduction"]]
    paragraphs.extend(f"{m['ticker']}: {m['change_percent']:+.2f}% on {m['session_date']}" for m in moves)
    for section in article["sections"]:
        paragraphs.extend([section["heading"], section["body"]])
    paragraphs.extend(["What to watch", article["watch_next"], "Sources"])
    paragraphs.extend(f"{s['title']}: {s['url']}" for s in article.get("sources", []))
    paragraphs.append(f"Manage or turn off morning watchlist updates: {profile_url}")
    text_body = "\n\n".join(paragraphs)
    summary = _deliver([user_email], subject, text_body, html_body)
    for status in (SENT, UNKNOWN):
        if user_email in summary.get(status, ()):
            return status
    return FAILED


def send_watchlist_update_email(user_email: str, article: dict, moves: list, local_date: str) -> bool:
    """True only when delivery is confirmed; see deliver_watchlist_update_email for the outcome."""
    return deliver_watchlist_update_email(user_email, article, moves, local_date) == SENT


def send_report_notification(
    to_emails: List[str],
    ticker: str,
    recommendation: Optional[str] = None,
    confidence: Optional[float] = None,
    scores: Optional[dict] = None,
    changes: Optional[dict] = None,
) -> bool:
    """
    Send one email per recipient with report link and optional summary.
    Delivered by _deliver: SMTP first, the HTTP API only for recipients SMTP
    surely failed for (never for SMTP timeouts, which may have been delivered).
    Returns True if at least one email was confirmed sent.
    """
    if not to_emails:
        return True
    subject, text_body, html_body = _build_report_email_bodies(
        ticker=ticker,
        recommendation=recommendation,
        confidence=confidence,
        scores=scores,
        changes=changes,
    )
    return _delivered_any(to_emails, subject, text_body, html_body)


# Admin email to notify when a user subscribes
ADMIN_SUBSCRIBE_NOTIFY_EMAIL = "kourgeorge@gmail.com"


def notify_admin_new_subscription(user_email: str, ticker: str) -> None:
    """
    Send a notification to the admin when a user subscribes.
    No-op if AgentMail is not configured.
    """
    ticker_upper = ticker.upper()
    subject = f"New subscriber: {user_email} → {ticker_upper}"
    text_body = (
        f"A user just subscribed to {ticker_upper} on Flowdeck.\n\n"
        f"User: {user_email}\nTicker: {ticker_upper}\n\n"
        f"Dashboard: {_get_frontend_url()}"
    )
    
    try:
        template = _jinja_env.get_template("admin_new_subscription_email.html")
        html_body = template.render(
            user_email=user_email,
            ticker=ticker_upper,
            dashboard_url=_get_frontend_url(),
            text_direction="ltr"  # Admin emails are in English
        )
    except Exception:
        # Fallback to simple wrapper if template fails
        html_body = _html_email_wrapper(
            title="New subscription",
            inner_body=f"<p>New subscription: {user_email} → {ticker_upper}</p>",
        )
    
    to_emails = [ADMIN_SUBSCRIBE_NOTIFY_EMAIL]
    _deliver(to_emails, subject, text_body, html_body)


# Contact form submissions are sent to the same admin address
CONTACT_FORM_RECIPIENT = "kourgeorge@gmail.com"


NOT_CONFIGURED = "not_configured"


def deliver_contact_form_email(name: str, email: str, message: str) -> str:
    """Send the contact form submission to the admin; return what happened.

    Returns NOT_CONFIGURED (no SMTP password and no API key), or SENT, UNKNOWN
    or FAILED for the admin recipient. The route needs all four: telling a
    visitor "not configured" after a timeout (the message may already be in the
    inbox) invited them to resend and the admin got duplicates, and a real
    failure was blamed on missing setup.
    """
    if not email_delivery._get_smtp_password() and not email_delivery._get_api_key():
        return NOT_CONFIGURED
    subject = "Flowdeck – Contact form"
    text_body = (
        f"Contact form submission from Flowdeck.\n\n"
        f"Name: {name or '(not provided)'}\n"
        f"Email: {email or '(not provided)'}\n\n"
        f"Message:\n{message or '(empty)'}\n\n"
        f"Dashboard: {_get_frontend_url()}"
    )

    def safe(s: str) -> str:
        return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace("@", "&#64;")

    dashboard_url = _get_frontend_url()
    try:
        template = _jinja_env.get_template("contact_form_email.html")
        # Detect text direction from the message content
        text_direction = _detect_text_direction(message or "")
        html_body = template.render(
            name=name or "(not provided)",
            email=email or "",
            message=message or "(empty)",
            dashboard_url=dashboard_url,
            text_direction=text_direction,
        )
    except Exception:
        inner = f"""
        <p style="margin:0 0 16px;font-size:15px;color:#475569;line-height:1.7;">A new message was sent from the Flowdeck contact form.</p>
        <p style="margin:0 0 12px;font-size:15px;color:#475569;line-height:1.6;"><strong>Name:</strong> {safe(name) or '(not provided)'}</p>
        <p style="margin:0 0 12px;font-size:15px;color:#475569;line-height:1.6;"><strong>Email:</strong> {safe(email) or '(not provided)'}</p>
        <p style="margin:0 0 24px;font-size:15px;color:#475569;line-height:1.6;white-space:pre-wrap;"><strong>Message:</strong><br>{safe(message) or '(empty)'}</p>
        <p style="margin:0;"><a href="{dashboard_url}" style="display:inline-block;padding:13px 24px;background:{_BRAND_PRIMARY};color:#ffffff !important;text-decoration:none;font-weight:700;font-size:14px;border-radius:10px;">Open Flowdeck</a></p>
        """
        html_body = _html_email_wrapper(
            title="Contact form submission",
            inner_body=inner,
        )
    summary = _deliver([CONTACT_FORM_RECIPIENT], subject, text_body, html_body)
    for status in (SENT, UNKNOWN):
        if CONTACT_FORM_RECIPIENT in summary.get(status, ()):
            return status
    return FAILED


def send_contact_form_email(name: str, email: str, message: str) -> bool:
    """True only when delivery is confirmed; see deliver_contact_form_email for the outcome."""
    return deliver_contact_form_email(name, email, message) == SENT


def send_welcome_email(user_email: str) -> bool:
    """
    Send a welcome email to a newly registered user.
    Returns True if sent successfully (or email not configured).
    """
    subject = "Welcome to Flowdeck — you're all set"
    dashboard_url = _get_frontend_url()
    text_body = (
        f"Welcome to Flowdeck!\n\n"
        f"You're all set. Sign in and start exploring AI-powered stock analysis.\n\n"
        f"Get started: {dashboard_url}\n\n"
        f"— The Flowdeck team"
    )
    
    try:
        template = _jinja_env.get_template("welcome_email.html")
        html_body = template.render(
            dashboard_url=dashboard_url,
            text_direction="ltr"  # Welcome emails are in English
        )
    except Exception:
        # Fallback to simple wrapper if template fails
        html_body = _html_email_wrapper(
            title="Welcome to Flowdeck",
            inner_body=f"<p>Welcome to Flowdeck! <a href='{dashboard_url}'>Get started</a></p>",
            preheader="You're all set."
        )
    
    to_emails = [user_email]
    if not to_emails or "@" not in (to_emails[0] or ""):
        return True
    return _delivered_any(to_emails, subject, text_body, html_body)


def send_subscription_confirmation(user_email: str, ticker: str) -> bool:
    """
    Send the user an email confirming their subscription and explaining what they get.
    Returns True if sent successfully (or email not configured).
    """
    if not user_email or "@" not in user_email:
        return True
    ticker_upper = ticker.upper()
    stock_url = f"{_get_frontend_url()}/tickers/{ticker_upper}"
    subject = "Subscription confirmed — Flowdeck"
    text_body = (
        f"Your subscription is confirmed.\n\n"
        f"What you get:\n"
        f"• We'll email you when a new analysis report is ready for {ticker_upper}\n"
        f"• You can view the latest report and run new analyses anytime on the stock page\n"
        f"• Unsubscribe anytime from your Flowdeck account\n\n"
        f"View {ticker_upper}: {stock_url}\n\n"
        f"— The Flowdeck team"
    )
    
    try:
        template = _jinja_env.get_template("subscription_confirmation_email.html")
        html_body = template.render(
            ticker=ticker_upper,
            stock_url=stock_url,
            text_direction="ltr"  # Subscription emails are in English
        )
    except Exception:
        # Fallback to simple wrapper if template fails
        html_body = _html_email_wrapper(
            title="Subscription confirmed",
            inner_body=f"<p>Your subscription to {ticker_upper} is confirmed. <a href='{stock_url}'>View stock</a></p>",
            preheader=f"You'll get an email when new {ticker_upper} reports are ready."
        )
    
    to_emails = [user_email]
    return _delivered_any(to_emails, subject, text_body, html_body)


def notify_subscribers_new_report(
    ticker: str,
    execution_id: int,
    recommendation: Optional[str] = None,
    confidence: Optional[float] = None,
    initiator_email: Optional[str] = None,
) -> None:
    """
    Get all subscribers for the ticker (and optionally the initiator) and send report notification emails.
    initiator_email: if set, the user who ran the analysis is also notified (in addition to subscribers).
    No-op if email is not configured or there are no recipients.
    """
    emails = list(get_subscriber_emails_for_ticker(ticker))
    if initiator_email and initiator_email.strip() and "@" in initiator_email:
        initiator_email = initiator_email.strip().lower()
        if initiator_email not in [e.lower() for e in emails]:
            emails.append(initiator_email)
    if not emails:
        return
    
    # Fetch scores from the report
    from services.report_service import ReportService
    report_service = ReportService()
    scores = None
    try:
        scores = report_service.get_reports_with_scores(execution_id, execution_type="ticker")
    except Exception:
        pass  # Continue without scores if fetch fails
    changes = None
    try:
        changes = report_service.compare_with_previous_run(execution_id)
    except Exception:
        # The comparison is extra; a failed lookup must not stop the email.
        logger.warning("Run comparison failed for execution_id=%s", execution_id, exc_info=True)
    
    send_report_notification(
        to_emails=emails,
        ticker=ticker,
        recommendation=recommendation,
        confidence=confidence,
        scores=scores,
        changes=changes,
    )


NO_BRIEF = "no_brief"


def deliver_daily_digest_email_to_user(execution_id: int, user_email: str) -> str:
    """Send a User Daily Brief (daily_digest execution) to `user_email`; return what happened.

    Returns NO_BRIEF (no such brief run, or the run never saved its Report),
    NOT_CONFIGURED (no usable address, or neither SMTP nor the API is set up),
    or SENT, UNKNOWN or FAILED for the recipient. "Email this brief" used to
    turn all of these into one 503, so after a slow SMTP server timed out
    (the brief may already be in the inbox) users pressed the button again
    and got duplicates.
    """
    db = SessionLocal()
    try:
        ex = (
            db.query(Execution)
            .filter(
                Execution.id == execution_id,
                Execution.execution_type == "daily_digest",
                Execution.subject_type == "user_date",
            )
            .first()
        )
        if not ex:
            return NO_BRIEF

        report = (
            db.query(Report)
            .filter(
                Report.execution_id == ex.id,
                Report.report_type == "daily_digest",
            )
            .first()
        )
        if not report:
            return NO_BRIEF

        if not user_email or "@" not in user_email:
            return NOT_CONFIGURED
        # Looked up on email_delivery so one patch there covers both this check
        # and the transports _deliver picks.
        if not email_delivery._get_smtp_password() and not email_delivery._get_api_key():
            return NOT_CONFIGURED

        meta: dict = parse_metadata(report.metadata_json)

        digest_date = str(meta.get("digest_date") or "")
        span_label = str(meta.get("span_label") or "Daily")
        priority_tickers = meta.get("priority_tickers") or []
        if not isinstance(priority_tickers, list):
            priority_tickers = []
        what_to_watch = str(meta.get("what_to_watch") or "")
        narrative = report.content or ""

        from services.share_service import get_share_url

        share_url = get_share_url(execution_id)
        brief_url = share_url or f"{_get_frontend_url()}/dashboard?tab=digest"

        # Use span_label to determine if it's Daily or Weekly
        brief_type = span_label if span_label in ["Daily", "Weekly"] else "Daily"
        
        subject_parts = [f"Your Flowdeck {brief_type} Brief"]
        if digest_date:
            subject_parts.append(f"- {digest_date}")
        subject = " ".join(part for part in subject_parts if part)

        lines = []
        header_line = f"Your latest {brief_type} Brief is ready."
        if digest_date:
            header_line = f"Your {brief_type} Brief for {digest_date} is ready."
        lines.append(header_line)
        if priority_tickers:
            lines.append("")
            lines.append("Focus: " + ", ".join(str(t) for t in priority_tickers))
        lines.append("")
        lines.append(narrative.strip())
        lines.append("")
        lines.append(f"View this brief in Flowdeck: {brief_url}")
        text_body = "\n".join(lines)

        # Render from shared template to match other emails
        try:
            template = _jinja_env.get_template("daily_digest_email.html")
            # Format narrative so section headings and colors roughly match the dashboard Brief card.
            narrative_html = _format_brief_narrative_for_email(narrative)
            # Detect text direction from narrative content
            text_direction = _detect_text_direction(narrative)
            html_body = template.render(
                digest_date=digest_date,
                span_label=span_label,
                priority_tickers=priority_tickers,
                narrative_html=narrative_html,
                what_to_watch=what_to_watch,
                brief_url=brief_url,
                preheader=f"Your {brief_type} Brief for {digest_date} is ready." if digest_date else f"Your {brief_type} Brief is ready.",
                text_direction=text_direction,
            )
        except Exception:
            # Fallback to simple wrapper if template fails
            html_body = _html_email_wrapper(
                title=f"{brief_type} Brief",
                inner_body=f"<p>Your {brief_type} Brief is ready. <a href='{brief_url}'>Open brief</a></p>",
                preheader=f"Your {brief_type} Brief for {digest_date} is ready." if digest_date else f"Your {brief_type} Brief is ready.",
            )

        summary = _deliver([user_email], subject, text_body, html_body)
        for status in (SENT, UNKNOWN):
            if user_email in summary.get(status, ()):
                return status
        return FAILED
    finally:
        db.close()


def send_daily_digest_email_to_user(execution_id: int, user_email: str) -> bool:
    """True only when delivery is confirmed; see deliver_daily_digest_email_to_user.

    The scheduler counts its sends with this. It must stay a bool: the outcome
    strings are all truthy, so returning "failed" would count as a success.
    """
    return deliver_daily_digest_email_to_user(execution_id, user_email) == SENT
