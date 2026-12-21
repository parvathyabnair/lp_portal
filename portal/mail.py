from django.conf import settings
from django.core.mail import send_mail
from django.core.mail.backends.smtp import EmailBackend
from portal.models import OutgoingMailConfig


def resolve_portal_from_email():
    """Return configured sender email, preferring active OutgoingMailConfig over Django's default."""
    configured = getattr(settings, "DEFAULT_FROM_EMAIL", "") or ""
    if configured and configured != "webmaster@localhost":
        return configured
    cfg = OutgoingMailConfig.objects.filter(is_active=True).order_by("-updated_at").first()
    if cfg and "@" in cfg.username:
        return cfg.username
    return configured or "noreply@canna.com"


def send_portal_email(
    recipient_email,
    subject,
    message,
    *,
    html_message=None,
    fail_silently=True,
):
    """Send a portal notification email via Django's configured mail backend."""
    send_mail(
        subject=subject,
        message=message,
        from_email=resolve_portal_from_email(),
        recipient_list=[recipient_email],
        fail_silently=fail_silently,
        html_message=html_message,
    )


class DatabaseSmtpEmailBackend(EmailBackend):
    def __init__(self, host=None, port=None, username=None, password=None, use_tls=None, **kwargs):
        cfg = OutgoingMailConfig.objects.filter(is_active=True).order_by("-updated_at").first()
        if cfg:
            host = host or cfg.host
            port = port or cfg.port
            username = username or cfg.username
            password = password or cfg.password
            if use_tls is None:
                use_tls = cfg.port == 587
        super().__init__(
            host=host,
            port=port,
            username=username,
            password=password,
            use_tls=use_tls,
            **kwargs,
        )