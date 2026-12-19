"""Email sender interface and adapters (Console, SMTP, Resend)."""

from __future__ import annotations

import html
import logging
import smtplib
from dataclasses import dataclass
from email.message import EmailMessage as MimeEmailMessage
from typing import Protocol

import httpx

from app.config import Settings
from app.models import EventConfig

logger = logging.getLogger("sk.email")


@dataclass(frozen=True)
class EmailMessage:
    """Provider-agnostic transactional email payload."""

    to: str
    subject: str
    html_body: str
    text_body: str


class EmailSender(Protocol):
    """Interface implemented by all transactional email adapters."""

    def send(self, message: EmailMessage) -> None:
        """Deliver a single email message."""


class ConsoleEmailSender:
    """Development/test sender that logs emails and keeps them in memory."""

    def __init__(self, app_env: str) -> None:
        if app_env not in ("dev", "test"):
            raise RuntimeError(
                "ConsoleEmailSender não pode ser usado em produção (APP_ENV=prod). "
                "Configure EMAIL_PROVIDER=smtp ou EMAIL_PROVIDER=resend."
            )
        self.sent_messages: list[EmailMessage] = []

    def send(self, message: EmailMessage) -> None:
        self.sent_messages.append(message)
        logger.info(
            "[EMAIL DEV]\nPara: %s\nAssunto: %s\n%s\n",
            message.to,
            message.subject,
            message.text_body,
        )


class SmtpEmailSender:
    """Real SMTP sender (ready for Gmail with App Password + STARTTLS)."""

    def __init__(
        self,
        *,
        host: str,
        port: int,
        user: str,
        password: str,
        use_tls: bool,
        email_from: str,
    ) -> None:
        self.host = host
        self.port = port
        self.user = user
        self.password = password
        self.use_tls = use_tls
        self.email_from = email_from

    def send(self, message: EmailMessage) -> None:
        mime = MimeEmailMessage()
        mime["Subject"] = message.subject
        mime["From"] = self.email_from
        mime["To"] = message.to
        mime.set_content(message.text_body)
        mime.add_alternative(message.html_body, subtype="html")

        with smtplib.SMTP(self.host, self.port, timeout=15) as server:
            server.ehlo()
            if self.use_tls:
                server.starttls()
                server.ehlo()
            if self.user:
                server.login(self.user, self.password)
            server.send_message(mime)


class ResendEmailSender:
    """Real Resend HTTP API sender."""

    API_URL = "https://api.resend.com/emails"

    def __init__(self, *, api_key: str, email_from: str) -> None:
        if not api_key:
            raise RuntimeError("RESEND_API_KEY não configurada para EMAIL_PROVIDER=resend.")
        self.api_key = api_key
        self.email_from = email_from

    def send(self, message: EmailMessage) -> None:
        response = httpx.post(
            self.API_URL,
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
            },
            json={
                "from": self.email_from,
                "to": [message.to],
                "subject": message.subject,
                "html": message.html_body,
                "text": message.text_body,
            },
            timeout=15.0,
        )
        response.raise_for_status()


def get_email_sender(settings: Settings) -> EmailSender:
    """Factory returning the configured EmailSender adapter."""
    provider = settings.email_provider
    if provider == "console":
        return ConsoleEmailSender(app_env=settings.app_env)
    if provider == "smtp":
        return SmtpEmailSender(
            host=settings.smtp_host,
            port=settings.smtp_port,
            user=settings.smtp_user,
            password=settings.smtp_password,
            use_tls=settings.smtp_use_tls,
            email_from=settings.email_from,
        )
    if provider == "resend":
        return ResendEmailSender(
            api_key=settings.resend_api_key,
            email_from=settings.email_from,
        )
    raise ValueError(f"Provedor de e-mail desconhecido: {provider}")


def send_password_reset_email(
    *,
    sender: EmailSender,
    settings: Settings,
    event_config: EventConfig,
    to_email: str,
    user_name: str,
    reset_url: str,
) -> EmailMessage:
    """Render and send a branded password reset email in pt-BR."""
    first_name = (user_name or "").strip().split(" ")[0] or "Olá"
    event_name = event_config.event_name
    republic_name = event_config.republic_name
    ttl_minutes = settings.password_reset_ttl_minutes
    ttl_label = "1 hora" if ttl_minutes == 60 else f"{ttl_minutes} minutos"

    subject = f"Redefinição de senha — {republic_name}: {event_name}"

    text_body = (
        f"Olá, {first_name}!\n\n"
        f"Recebemos um pedido para redefinir a senha da sua conta em {republic_name}: {event_name}.\n"
        f"Acesse o link abaixo para criar uma nova senha (válido por {ttl_label} e de uso único):\n\n"
        f"{reset_url}\n\n"
        "Se você não solicitou esta alteração, pode ignorar este e-mail com segurança.\n\n"
        f"{republic_name}\n"
        "Proibido para menores de 18 anos. Beba com moderação."
    )

    safe_name = html.escape(first_name)
    safe_event = html.escape(event_name)
    safe_republic = html.escape(republic_name)
    safe_url = html.escape(reset_url, quote=True)
    safe_ttl = html.escape(ttl_label)

    html_body = f"""<!DOCTYPE html>
<html lang="pt-BR">
<head>
  <meta charset="utf-8" />
  <title>{html.escape(subject)}</title>
</head>
<body style="margin:0;padding:24px;background-color:#FAF7F7;font-family:Arial,Helvetica,sans-serif;color:#141112;">
  <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="max-width:520px;margin:0 auto;background:#FFFFFF;border:1px solid #E6DCDB;border-radius:12px;overflow:hidden;">
    <tr>
      <td style="height:8px;background:#7F0E1D;font-size:0;line-height:0;">&nbsp;</td>
    </tr>
    <tr>
      <td style="height:4px;background:#FFFFFF;font-size:0;line-height:0;">&nbsp;</td>
    </tr>
    <tr>
      <td style="height:8px;background:#7F0E1D;font-size:0;line-height:0;">&nbsp;</td>
    </tr>
    <tr>
      <td style="padding:28px 24px 20px 24px;">
        <p style="margin:0 0 6px 0;font-size:12px;font-weight:bold;letter-spacing:1.2px;text-transform:uppercase;color:#7F0E1D;">
          {safe_republic}
        </p>
        <h1 style="margin:0 0 16px 0;font-size:24px;line-height:1.2;color:#141112;">
          Redefinir sua senha
        </h1>
        <p style="margin:0 0 14px 0;font-size:15px;line-height:1.5;color:#251818;">
          Olá, <strong>{safe_name}</strong>! Recebemos um pedido para redefinir a senha da sua conta para o evento <strong>{safe_event}</strong>.
        </p>
        <p style="margin:0 0 22px 0;font-size:15px;line-height:1.5;color:#251818;">
          Clique no botão abaixo para criar uma nova senha. Este link é de uso único e expira em <strong>{safe_ttl}</strong>.
        </p>
        <p style="margin:0 0 24px 0;text-align:center;">
          <a href="{safe_url}" style="display:inline-block;padding:13px 26px;background-color:#7F0E1D;color:#FFFFFF;text-decoration:none;font-weight:bold;font-size:15px;border-radius:8px;">
            Redefinir senha
          </a>
        </p>
        <p style="margin:0 0 8px 0;font-size:12px;line-height:1.4;color:#5C4E4F;">
          Se o botão não funcionar, copie e cole este link no seu navegador:
        </p>
        <p style="margin:0 0 20px 0;font-size:12px;line-height:1.4;word-break:break-all;color:#7F0E1D;">
          {safe_url}
        </p>
        <p style="margin:0;font-size:13px;line-height:1.4;color:#5C4E4F;">
          Se você não solicitou esta alteração, ignore este e-mail — sua senha continua a mesma.
        </p>
      </td>
    </tr>
    <tr>
      <td style="padding:14px 24px;background:#FAF7F7;border-top:1px solid #E6DCDB;text-align:center;font-size:12px;color:#5C4E4F;">
        {safe_republic} • Proibido para menores de 18 anos. Beba com moderação.
      </td>
    </tr>
  </table>
</body>
</html>"""

    msg = EmailMessage(
        to=to_email,
        subject=subject,
        html_body=html_body,
        text_body=text_body,
    )
    sender.send(msg)
    return msg
