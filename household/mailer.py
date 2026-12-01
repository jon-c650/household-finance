"""Send plain-text email through the household's own SMTP server or mail provider.

Connections are always encrypted: implicit TLS ("ssl", usually port 465) or STARTTLS
(usually port 587). Certificates are verified, so a misconfigured or intercepted server
fails loudly instead of receiving financial details in the clear.
"""
import re
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import formataddr, make_msgid

TIMEOUT = 20
SECURITY = {"starttls": "STARTTLS (usually port 587)", "ssl": "SSL/TLS (usually port 465)"}
ADDRESS = re.compile(r"[^@\s<>,;\"]+@[^@\s<>,;\"]+\.[^@\s<>,;\"]+")


class MailError(Exception):
    pass


def valid_address(value):
    value = (value or "").strip()
    return value if len(value) <= 254 and ADDRESS.fullmatch(value) else None


def send(settings, password, to, subject, body, html=None, attachments=()):
    """Send one message. ``settings`` has host, port, security, username and sender. ``body`` is the
    plain-text version; ``html``, when given, is the designed version mail apps show by default.
    ``attachments`` lists (filename, bytes, mimetype)."""
    message = EmailMessage()
    message["From"] = formataddr(("Household Finance", settings["sender"]))
    message["To"] = to
    message["Subject"] = subject
    message["Message-ID"] = make_msgid(domain=settings["sender"].rsplit("@", 1)[-1])
    message["Auto-Submitted"] = "auto-generated"  # tells mail servers not to send vacation replies
    message.set_content(body)
    if html:
        message.add_alternative(html, subtype="html")
    for filename, payload, mimetype in attachments:
        maintype, subtype = mimetype.split("/", 1)
        message.add_attachment(payload, maintype=maintype, subtype=subtype, filename=filename)
    context = ssl.create_default_context()
    try:
        if settings["security"] == "ssl":
            server = smtplib.SMTP_SSL(settings["host"], settings["port"], timeout=TIMEOUT, context=context)
        else:
            server = smtplib.SMTP(settings["host"], settings["port"], timeout=TIMEOUT)
        with server:
            if settings["security"] != "ssl":
                server.starttls(context=context)
            if settings["username"]:
                server.login(settings["username"], password or "")
            server.send_message(message)
    except smtplib.SMTPAuthenticationError as exc:
        raise MailError("The mail server rejected the username or password.") from exc
    except smtplib.SMTPNotSupportedError as exc:
        raise MailError("The mail server doesn't offer STARTTLS on that port. Try SSL/TLS on port 465.") from exc
    except ssl.SSLError as exc:
        raise MailError(f"The secure connection failed ({exc.reason or exc}). Check the port and security setting.") from exc
    except (smtplib.SMTPException, OSError) as exc:
        raise MailError(f"Couldn't send email: {exc}") from exc
