from django.core.mail.backends.smtp import EmailBackend
from portal.models import OutgoingMailConfig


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