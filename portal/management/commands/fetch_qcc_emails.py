from django.core.management.base import BaseCommand, CommandError

from portal.tasks import ImapConfigError, fetch_qcc_emails_job


class Command(BaseCommand):
    help = "Fetch unread QCC emails via IMAP, track/deduplicate PDFs by SHA-256, and process the queue."

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="List unread emails and PDFs without saving to DB or marking messages as Seen.",
        )
        parser.add_argument(
            "--fetch-only",
            action="store_true",
            help="Queue PDF attachments only.",
        )

    def handle(self, *args, **options):
        def _out(msg: str, style: str | None = None):
            if style == "SUCCESS":
                self.stdout.write(self.style.SUCCESS(msg))
            elif style == "WARNING":
                self.stdout.write(self.style.WARNING(msg))
            else:
                self.stdout.write(msg)

        def _err(msg: str):
            self.stderr.write(msg)

        try:
            fetch_qcc_emails_job(
                dry_run=options["dry_run"],
                fetch_only=options["fetch_only"],
                raise_on_missing_config=True,
                out_fn=_out,
                err_fn=_err,
            )
        except ImapConfigError as exc:
            raise CommandError(str(exc)) from exc