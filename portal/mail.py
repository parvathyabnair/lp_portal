import logging
import threading

from django.conf import settings
from django.core.mail import EmailMultiAlternatives, get_connection, send_mail
from django.core.mail.backends.smtp import EmailBackend
from portal.models import OutgoingMailConfig

logger = logging.getLogger(__name__)
DEFAULT_EMAIL_TIMEOUT = 10


def resolve_portal_from_email():
    """Return configured sender email, preferring active OutgoingMailConfig over Django's default."""
    configured = getattr(settings, "DEFAULT_FROM_EMAIL", "") or ""
    if configured and configured != "webmaster@localhost":
        return configured
    cfg = OutgoingMailConfig.objects.filter(is_active=True).order_by("-updated_at").first()
    if cfg and "@" in cfg.username:
        return cfg.username
    return configured or "noreply@canna.com"


def _dispatch_message(connection, msg, fail_silently):
    """Send a prepared EmailMultiAlternatives message over the given connection."""
    try:
        connection.send_messages([msg])
    except Exception:
        if not fail_silently:
            raise
        logger.warning("Portal email dispatch failed", exc_info=True)


def send_portal_email(
    recipient_email,
    subject,
    message,
    *,
    html_message=None,
    fail_silently=True,
    async_dispatch=False,
):
    """Send a portal notification email via Django's configured mail backend."""
    if not async_dispatch:
        send_mail(
            subject=subject,
            message=message,
            from_email=resolve_portal_from_email(),
            recipient_list=[recipient_email],
            fail_silently=fail_silently,
            html_message=html_message,
        )
        return

    try:
        from_email = resolve_portal_from_email()
        connection = get_connection(fail_silently=fail_silently)
    except Exception:
        if not fail_silently:
            raise
        logger.warning("Unable to initialize portal email connection", exc_info=True)
        return

    msg = EmailMultiAlternatives(
        subject=subject,
        body=message,
        from_email=from_email,
        to=[recipient_email],
        connection=connection,
    )
    if html_message:
        msg.attach_alternative(html_message, "text/html")

    # Keep test/locmem backends synchronous so mail.outbox assertions remain deterministic.
    if isinstance(connection, EmailBackend):
        worker = threading.Thread(
            target=_dispatch_message,
            args=(connection, msg, fail_silently),
            daemon=True,
        )
        worker.start()
        return

    _dispatch_message(connection, msg, fail_silently)


class DatabaseSmtpEmailBackend(EmailBackend):
    def __init__(
        self,
        host=None,
        port=None,
        username=None,
        password=None,
        use_tls=None,
        use_ssl=None,
        timeout=None,
        **kwargs,
    ):
        self._unconfigured = False
        if host is None and port is None and username is None and password is None:
            cfg = OutgoingMailConfig.objects.filter(is_active=True).order_by("-updated_at").first()
            if cfg:
                host = cfg.host
                port = cfg.port
                username = cfg.username
                password = cfg.password
                if use_tls is None and use_ssl is None:
                    use_tls = cfg.port == 587
                    use_ssl = cfg.port == 465
            else:
                self._unconfigured = True
                host = "localhost"
        if timeout is None:
            timeout = DEFAULT_EMAIL_TIMEOUT
        if use_tls is None:
            use_tls = False
        if use_ssl is None:
            use_ssl = False
        if "alias" not in kwargs and getattr(settings, "MAILERS", None):
            kwargs["alias"] = "default"
        super().__init__(
            host=host,
            port=port,
            username=username,
            password=password,
            use_tls=use_tls,
            use_ssl=use_ssl,
            timeout=timeout,
            **kwargs,
        )

    def send_messages(self, email_messages):
        if self._unconfigured:
            return 0
        return super().send_messages(email_messages)