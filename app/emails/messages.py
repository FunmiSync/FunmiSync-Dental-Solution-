"""Every account and team email FumiSync sends, worded as the owner approved (2026-12-08).

Each message is written once, as blocks (a paragraph, a code, a button...), and each block
gives both forms: the designed HTML, put into layout.html, and the plain text sent beside it
for email apps that show no HTML. Whatever a person typed (a name, a clinic's name) is escaped
before it goes into the HTML, so it shows as text and can never become a link or markup.

render(kind, data) builds the message an outbox row names (services.account_emails); data
holds what fills it in, ready to show (dates already written out, links already made).
"""
import logging
from dataclasses import dataclass
from html import escape
from pathlib import Path
from string import Template

NEVER_ASKS = "FumiSync never asks for your password, codes or card details by email, phone or chat."
SUPPORT = "support@fumisync.com"
ADDRESS = "FumiSync, Victoria Island, Lagos, Nigeria"
CODE_MINUTES = 10  # services.email_codes.CODE_LIFETIME, as the emails say it

logger = logging.getLogger(__name__)

LAYOUT = Template((Path(__file__).with_name("layout.html")).read_text(encoding="utf-8"))

_TEXT = "margin:0 0 16px;font-size:16px;line-height:1.6;color:#1E293B;"
_SMALL = "margin:24px 0 0;padding-top:20px;border-top:1px solid #E2E8F0;font-size:13px;line-height:1.6;color:#64748B;"
_FONT = "'Bricolage Grotesque','Helvetica Neue',Helvetica,Arial,sans-serif"
# Hidden characters after the preview line, so the inbox shows only it (not the body after it).
_PREVIEW_PADDING = "&#847;&zwnj;&nbsp;" * 60


@dataclass(frozen=True)
class Attachment:
    filename: str
    content_type: str  # e.g. "application/pdf"
    data: bytes


@dataclass(frozen=True)
class Email:
    subject: str
    text: str
    html: str
    attachments: tuple[Attachment, ...] = ()


@dataclass(frozen=True)
class Strong:
    """Words shown in bold."""
    text: str


@dataclass(frozen=True)
class Block:
    html: str
    text: str


def _inline(parts) -> tuple[str, str]:
    html = "".join(f'<strong style="color:#0B0F1A;">{escape(part.text)}</strong>' if isinstance(part, Strong)
                   else escape(part) for part in parts)
    text = "".join(part.text if isinstance(part, Strong) else part for part in parts)
    return html, text


def para(*parts) -> Block:
    html, text = _inline(parts)
    return Block(f'<p style="{_TEXT}">{html}</p>', text)


def code_box(value: str) -> Block:
    """The code, large and spaced out, alone on its line so it is easy to read and copy."""
    html = (f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" '
            f'style="margin:4px 0 20px;"><tr><td align="center" style="padding:18px 12px;background-color:#F1F5FD;'
            f'border:1px solid #DCE6FB;border-radius:12px;font-family:Menlo,Consolas,\'Courier New\',monospace;'
            f'font-size:34px;line-height:1;font-weight:700;letter-spacing:10px;color:#0B0F1A;">{escape(value)}</td>'
            f'</tr></table>')
    return Block(html, f"    {value}")


def button(label: str, url: str) -> Block:
    html = (f'<table role="presentation" cellpadding="0" cellspacing="0" border="0" style="margin:8px 0 8px;">'
            f'<tr><td style="border-radius:10px;background-color:#2563EB;">'
            f'<a href="{escape(url)}" style="display:inline-block;padding:14px 28px;font-family:{_FONT};'
            f'font-size:16px;font-weight:700;color:#FFFFFF;text-decoration:none;border-radius:10px;">'
            f'{escape(label)}</a></td></tr></table>')
    return Block(html, f"{label}: {url}")


def link_fallback(url: str) -> Block:
    """The button's link written out, for an email app that does not show the button."""
    html = (f'<p style="margin:8px 0 0;font-size:13px;line-height:1.6;color:#64748B;">Button not working? Paste this '
            f'link into your browser:<br><a href="{escape(url)}" style="color:#2563EB;word-break:break-all;">'
            f'{escape(url)}</a></p>')
    return Block(html, "")  # the text form already gives the link with the button


def steps(*items) -> Block:
    """A numbered list; each item is a tuple of parts, as para takes."""
    rows = [_inline(item) for item in items]
    html = "".join(f'<li style="margin:0 0 10px;">{item_html}</li>' for item_html, _ in rows)
    text = "\n".join(f"{number}. {item_text}" for number, (_, item_text) in enumerate(rows, start=1))
    return Block(f'<ol style="margin:0 0 20px;padding-left:22px;font-size:16px;line-height:1.6;color:#1E293B;">'
                 f'{html}</ol>', text)


def small(*parts) -> Block:
    html, text = _inline(parts)
    return Block(f'<p style="{_SMALL}">{html}</p>', text)


def figure(label: str, value: str, note: str) -> Block:
    """One large figure on a quiet panel, e.g. the total a receipt is for."""
    html = (f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" '
            f'style="margin:4px 0 24px;"><tr><td style="padding:20px 22px;background-color:#F4F6FA;'
            f'border-radius:12px;"><p style="margin:0 0 4px;font-size:13px;line-height:1.4;color:#64748B;">'
            f'{escape(label)}</p><p style="margin:0;font-size:34px;line-height:1.15;font-weight:800;'
            f'letter-spacing:-0.5px;color:#0B0F1A;">{escape(value)}</p><p style="margin:6px 0 0;font-size:14px;'
            f'line-height:1.5;color:#475569;">{escape(note)}</p></td></tr></table>')
    return Block(html, f"{label}: {value}\n{note}")


@dataclass(frozen=True)
class Row:
    """A line of a table: what it is, its value, and small words under what it is."""
    label: str
    value: str
    note: str | None = None
    total: bool = False  # the line everything above adds up to: bold, under a dark rule


def table(*rows: Row, wrap: bool = False) -> Block:
    """Lines of a label and its value, the value on the right, as a receipt lists them. Amounts
    stay on one line; wrap=True lets long values (an id, a wallet's name) break, so the email
    still fits a phone's screen."""
    fit = "overflow-wrap:anywhere;word-break:break-word;" if wrap else "white-space:nowrap;"
    cells = []
    for row in rows:
        edge = "border-top:2px solid #0B0F1A;" if row.total else "border-bottom:1px solid #E2E8F0;"
        size, weight, colour = ("16px", "800", "#0B0F1A") if row.total else ("14px", "400", "#475569")
        note = (f'<br><span style="font-size:12px;color:#64748B;">{escape(row.note)}</span>' if row.note else "")
        cells.append(f'<tr><td style="padding:10px 12px 10px 0;{edge}font-size:{size};line-height:1.45;'
                     f'font-weight:{weight};color:{colour};">{escape(row.label)}{note}</td>'
                     f'<td align="right" style="padding:10px 0;{edge}font-size:{size};line-height:1.45;'
                     f'font-weight:{"800" if row.total else "600"};color:#0B0F1A;{fit}">'
                     f'{escape(row.value)}</td></tr>')
    html = (f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" '
            f'style="margin:0 0 24px;border-collapse:collapse;">{"".join(cells)}</table>')
    text = "\n".join(f"{row.label}: {row.value}" + (f" ({row.note})" if row.note else "") for row in rows)
    return Block(html, text)


def _email(*, subject: str, preview: str, headline: str, blocks: list[Block],
           attachments: tuple[Attachment, ...] = ()) -> Email:
    subject = " ".join(subject.split())  # one line: a name with a line break cannot add headers
    html = LAYOUT.substitute(title=escape(subject), preheader=escape(preview) + _PREVIEW_PADDING,
                             headline=escape(headline), content="\n".join(block.html for block in blocks),
                             never_asks=escape(NEVER_ASKS), support=SUPPORT, address=escape(ADDRESS))
    footer = f"--\n{NEVER_ASKS}\nQuestions? Write to {SUPPORT}\n{ADDRESS}\n"
    text = "\n\n".join(["FumiSync", headline, *(block.text for block in blocks if block.text), footer])
    return Email(subject=subject, text=text, html=html, attachments=attachments)


# ------------------------------------------------------------ the messages

def signup_code(*, name: str, code: str) -> Email:
    return _email(
        subject=f"Your FumiSync code: {code}",
        preview=f"Enter it to finish signing up. It expires in {CODE_MINUTES} minutes.",
        headline="Confirm your email",
        blocks=[para(f"Hi {name}, enter this code in FumiSync to confirm your email address:"),
                code_box(code),
                para(f"It works once and expires in {CODE_MINUTES} minutes."),
                small("Didn't sign up? You can ignore this email; nothing happens without the code.")])


def password_reset_code(*, email: str, code: str) -> Email:
    return _email(
        subject="Reset your FumiSync password",
        preview=f"Your code expires in {CODE_MINUTES} minutes.",
        headline="Reset your password",
        blocks=[para(f"We got a request to reset the password for {email}. Enter this code on the reset page:"),
                code_box(code),
                para(f"It works once and expires in {CODE_MINUTES} minutes."),
                small("Didn't ask for this? Ignore this email. Your password stays the same.")])


def google_sign_in_note(*, email: str) -> Email:
    """A password reset asked for an account that signs in with Google: it has no password."""
    return _email(
        subject="Reset your FumiSync password",
        preview="Use “Continue with Google” on the login page.",
        headline="You sign in with Google",
        blocks=[para(f"We got a request to reset the password for {email}. You sign in to FumiSync with Google, "
                     "so there is no password to reset."),
                para("Use ", Strong("“Continue with Google”"), " on the login page."),
                small("Didn't ask for this? You can ignore this email.")])


def password_changed(*, email: str, when: str) -> Email:
    return _email(
        subject="Your FumiSync password was changed",
        preview="If this was you, there's nothing to do.",
        headline="Your password was changed",
        blocks=[para(f"The password for {email} was changed on {when}. If this was you, there's nothing to do."),
                small("If it wasn't you, go to fumisync.com, choose “Forgot password”, and write to "
                      f"{SUPPORT} straight away.")])


def invite(*, inviter: str, inviter_email: str | None, team: str, role: str, email: str, expires_on: str,
           link: str) -> Email:
    who = f"{inviter} ({inviter_email})" if inviter_email else inviter
    return _email(
        subject=f"{inviter} invited you to join {team} on FumiSync",
        preview=f"Join as {role}. The invite expires on {expires_on}.",
        headline=f"You're invited to {team}",
        blocks=[para(f"{who} invited you to join ", Strong(team), " on FumiSync as ", Strong(role), "."),
                para(f"FumiSync keeps {team}'s dental system and CRM in step, so your front desk and marketing see "
                     "the same appointments."),
                button("Accept invite", link),
                link_fallback(link),
                small(f"This invite is for {email}. Sign up or log in with that email to accept. It expires on "
                      f"{expires_on}. Not expecting it? You can ignore this email.")])


def clinic_registered(*, name: str, clinic: str, practice_system: str, crm: str, link: str,
                      installed: bool = False) -> Email:
    """installed: the dental system is reached through a sync program on the clinic's server
    (app.domain.dental_systems): its install comes first, not a computer name."""
    first = ((f"Have the sync program installed on the server where {practice_system} runs. The Settings page "
              "has the install key and the steps for your IT, or a session with FumiSync's team.",)
             if installed else
             (f"Enter the name of the computer that runs {practice_system}'s API service, so "
              f"{practice_system} can send FumiSync its changes.",))
    return _email(
        subject=f"{clinic} is set up on FumiSync",
        preview="A couple of steps left before appointments start syncing.",
        headline=f"{clinic} is registered",
        blocks=[para(f"Hi {name}, {clinic} is now on FumiSync. To start syncing, open the clinic's ",
                     Strong("Settings"), " and:"),
                steps(first,
                      (f"Add FumiSync's webhook address and secret, shown on the Settings page, to your {crm} "
                       "workflow.",)),
                *([para(f"Once the program is running, FumiSync connects {clinic} to it and emails you to match "
                        f"its chairs to your {crm} calendars.")] if installed else []),
                button("Open settings", link),
                link_fallback(link),
                small("Questions? Reply to this email and our support team will help.")])


# The sync program's name as Windows lists it: the one place FumiSync names its connection partner
# (owner, 2026-12-16), so an IT team can allow it in their antivirus and firewall.
SYNC_PROGRAM_WINDOWS_NAME = "NexHealth Synchronizer"


def install_key(*, it_name: str, sender: str | None, clinic: str, practice_system: str, key: str,
                download_url: str | None) -> Email:
    """To the clinic's IT: the key that ties the sync program on the clinic's server to FumiSync.
    sender: who on the clinic's team sent it; None when FumiSync sent it once the key was ready."""
    opening = ((f"Hi {it_name}, {sender} at ", Strong(clinic), " asked FumiSync to send you this.") if sender else
               (f"Hi {it_name}, ", Strong(clinic), " is connecting its dental system to FumiSync and named you as its "
                "IT contact."))
    return _email(
        subject=f"Install key for {clinic}'s {practice_system} server",
        preview=f"Connect {clinic}'s {practice_system} to FumiSync: the key and four steps.",
        headline="Install the sync program",
        blocks=[para(*opening),
                para(f"FumiSync keeps the clinic's {practice_system} schedule and its CRM in step, through a small sync "
                     f"program on the server where {practice_system} runs."),
                para("The install key for this server:"),
                code_box(key),
                steps((f"Sign in to the server where {practice_system} runs. It is usually the computer that is always "
                       "on, often with SERVER in its name.",),
                      ("Allow the sync program in your antivirus and firewall. Windows lists it as ",
                       Strong(f"“{SYNC_PROGRAM_WINDOWS_NAME}”"), ", our connection partner's program."),
                      ("Run the installer and type in the install key above.",),
                      ("Leave the server on during opening hours. Bookings from the CRM wait while it is off.",)),
                *([button("Download the installer", download_url), link_fallback(download_url)] if download_url else []),
                para(f"Once it is running, FumiSync connects {clinic} to it and lets the clinic know. Usually the same "
                     "day."),
                small(f"The key works for this server only. Keep it out of shared chats. Questions, or would you "
                      f"rather install it with us on a remote session? Write to {SUPPORT}.")])


def dental_server_connected(*, name: str, clinic: str, practice_system: str, crm: str, link: str) -> Email:
    """To the clinic's managers: FumiSync's team linked the clinic to the sync program on its server."""
    return _email(
        subject=f"{clinic}'s {practice_system} server is connected",
        preview=f"Match its chairs to your {crm} calendars to start syncing.",
        headline="Your server is connected",
        blocks=[para(f"Hi {name}, FumiSync is now connected to the server where {clinic}'s {practice_system} runs."),
                para("One step left: open the clinic's ", Strong("Settings"), f" and pick the {crm} calendar each "
                     f"{practice_system} chair books onto. Saving starts syncing: first every appointment of the next "
                     "60 days, then each change as it is made."),
                button("Match chairs", link),
                link_fallback(link),
                small("Questions? Reply to this email and our support team will help.")])


def clinic_switched_off(*, name: str, who: str | None, who_email: str | None, clinic: str, when: str,
                        sending: str | None, link: str) -> Email:
    """To the DSO's owner. who: whoever switched it off; None when it was the owner."""
    by = "you" if who is None else f"{who} ({who_email})" if who_email else who
    return _email(
        subject=f"{clinic} was switched off on FumiSync",
        preview="Its appointments have stopped syncing.",
        headline=f"{clinic} is switched off",
        blocks=[para(f"Hi {name}, {by} switched off ", Strong(clinic), f" on {when}. Its appointments have stopped "
                     "syncing."),
                *([para(sending)] if sending else []),
                para(f"{clinic}'s team can still open its dashboard, sync logs and settings."),
                button("Open FumiSync", link),
                link_fallback(link),
                small(f"Didn't expect this? Check with your team, or write to {SUPPORT}.")])


def clinic_switched_on(*, name: str, who: str | None, who_email: str | None, clinic: str, when: str,
                       happens: str, crm_note: str, link: str) -> Email:
    """To the DSO's owner. who: whoever switched it back on; None when it was the owner."""
    by = "you" if who is None else f"{who} ({who_email})" if who_email else who
    return _email(
        subject=f"{clinic} was switched back on in FumiSync",
        preview=happens,
        headline=f"{clinic} is back on",
        blocks=[para(f"Hi {name}, on {when}, {by} switched ", Strong(clinic), " back on."),
                para(happens),
                para(crm_note),
                button("Open FumiSync", link),
                link_fallback(link),
                small(f"Didn't expect this? Check with your team, or write to {SUPPORT}.")])


def eligibility_to_fix(*, name: str, clinic: str, practice_system: str, total: int, days: list, link: str) -> Email:
    """To the clinic's managers, on a morning with visits whose insurance needs fixing. days: each
    coming day and how many of its visits do. No patient and no insurer is named: the page shows them."""
    count = lambda number: "1 visit" if number == 1 else f"{number} visits"
    need = f"{count(total)} {'needs its' if total == 1 else 'need their'} insurance fixed"
    return _email(
        subject=f"{clinic}: {need}",
        preview="Before the patients arrive. The Eligibility page shows who, and what to do.",
        headline="Fix before they arrive",
        blocks=[para(f"Hi {name}, FumiSync checked the insurance of {clinic}'s coming visits. ", Strong(need),
                     f" before the patient{'' if total == 1 else 's'} arrive{'s' if total == 1 else ''}:"),
                table(*(Row(str(day), count(int(number))) for day, number in days)),
                para("The ", Strong("Eligibility"), f" page shows which patients, what is wrong and what to do. Fix it "
                     f"in {practice_system}, then press Check again."),
                button("Open Eligibility", link),
                link_fallback(link),
                small("You get this email on mornings with something to fix. An admin or manager can switch it off "
                      "in the clinic's Settings, under Eligibility.")])


PROVIDER_FEE_NOTE = "Charged by ToroForge, our payment provider"
PROVIDER_FEE_MISSING = "ToroForge, our payment provider, did not report its fee for this payment"


def funding_receipt(*, name: str, email: str, receipt_number: str, paid_on: str, paid_at: str, method: str,
                    wallet: str, wallet_kind: str, amount: str, fee: str, processing_fee: str | None, total: str,
                    balance_after: str, reference: str | None, link: str) -> Email:
    """To the person who topped up a wallet, once it succeeded (owner, 2026-12-10): the receipt,
    with its PDF attached (receipt_pdf). Nobody else gets it; the rest of the wallet's team gets a
    notice in the bell (services.billing.funding_receipts). processing_fee: ToroForge's fee, as
    its payment record reported it; None when it did not, and then the total leaves it out, and
    says so."""
    from app.emails import receipt_pdf  # the PDF library loads only where receipts are built

    shown = dict(name=name, email=email, receipt_number=receipt_number, paid_on=paid_on, paid_at=paid_at,
                 method=method, wallet=wallet, wallet_kind=wallet_kind, amount=amount, fee=fee,
                 processing_fee=processing_fee, total=total, balance_after=balance_after, reference=reference,
                 support=SUPPORT, address=ADDRESS)
    attachments: tuple[Attachment, ...] = ()
    try:
        pdf = receipt_pdf.build(shown)
        attachments = (Attachment(f"FumiSync-receipt-{receipt_number[:8]}.pdf", "application/pdf", pdf),)
    except Exception:  # the email itself is the receipt too: it still goes, without the PDF
        logger.exception("Could not build a receipt's PDF; the receipt email goes without it",
                         extra={"receipt_number": receipt_number})
    known = processing_fee is not None
    return _email(
        subject=f"Your FumiSync receipt: {amount} added to {wallet}",
        preview=(f"Total paid {total}." if known else f"{total} paid, plus ToroForge's processing fee.")
        + (" Your PDF receipt is attached." if attachments else ""),
        headline="Receipt from FumiSync",
        blocks=[para(f"Hi {name}, your top-up went through: ", Strong(amount), f" is now in {wallet}'s wallet."),
                figure("Total paid" if known else "Total, without the processing fee", total,
                       f"Paid {paid_on}" if known else f"Paid {paid_on}, plus ToroForge's processing fee"),
                table(Row("Receipt number", receipt_number), Row("Date paid", paid_at),
                      Row("Payment method", method), Row("Paid into", f"{wallet} ({wallet_kind})"), wrap=True),
                table(Row("Added to the wallet", amount), Row("FumiSync fee", fee),
                      Row("Processing fee", processing_fee or "Not reported",
                          note=PROVIDER_FEE_NOTE if known else PROVIDER_FEE_MISSING),
                      Row("Total paid" if known else "Total, without the processing fee", total, total=True)),
                table(Row("Wallet balance after this top-up", balance_after),
                      *([Row("ToroForge reference", reference)] if reference else []), wrap=True),
                *([para("Your receipt is attached as a PDF, to download, print or send to your accountant.")]
                  if attachments else []),
                button("Open FumiSync", link),
                link_fallback(link),
                small(f"Keep this email for your records. Questions about this payment? Reply to this email or "
                      f"write to {SUPPORT}.")],
        attachments=attachments)


MESSAGES = {
    "signup_code": signup_code,
    "password_reset_code": password_reset_code,
    "google_sign_in_note": google_sign_in_note,
    "password_changed": password_changed,
    "invite": invite,
    "clinic_registered": clinic_registered,
    "install_key": install_key,
    "dental_server_connected": dental_server_connected,
    "clinic_switched_off": clinic_switched_off,
    "clinic_switched_on": clinic_switched_on,
    "funding_receipt": funding_receipt,
    "eligibility_to_fix": eligibility_to_fix,
}


def render(kind: str, data: dict) -> Email:
    """Raises KeyError for a kind this code does not know, TypeError for data that does not fit it."""
    return MESSAGES[kind](**data)
