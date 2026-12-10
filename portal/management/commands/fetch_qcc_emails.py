import email
import imaplib
from email.header import decode_header
from pathlib import Path
from urllib.parse import unquote, urlsplit

from django.core.files.base import ContentFile
from django.core.management.base import BaseCommand, CommandError

from portal.models import BatchUploadQueue, IncomingMailConfig


def _decode_mime_text(value):
    if not value:
        return ""
    parts = []
    for chunk, charset in decode_header(value):
        if isinstance(chunk, bytes):
            parts.append(chunk.decode(charset or "utf-8", errors="replace"))
        else:
            parts.append(chunk)
    return "".join(parts)


def _parse_imap_config(cfg):
    raw_url = (cfg.url or "").strip()
    if "://" in raw_url:
        parsed = urlsplit(raw_url)
        host = parsed.hostname
        port = parsed.port or 993
        username = unquote(parsed.username or cfg.username or "")
        password = unquote(parsed.password or "")
    else:
        host, _, port_str = raw_url.partition(":")
        port = int(port_str) if port_str.isdigit() else 993
        username = (cfg.username or "").strip()
        password = ""
    return host, port, username, password


class Command(BaseCommand):
    help = "Phase 1: Fetch unread QCC emails via IMAP and queue PDF attachments."

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="List unread emails and PDFs without saving to DB or marking messages as Seen.",
        )

    def handle(self, *args, **options):
        dry_run = options["dry_run"]
        cfg = IncomingMailConfig.objects.filter(is_active=True).order_by("-updated_at").first()
        if not cfg:
            raise CommandError("No active IncomingMailConfig found. Save settings in /mail_config/ first.")

        host, port, username, password = _parse_imap_config(cfg)
        if not host or not username or not password:
            raise CommandError("IncomingMailConfig is missing host, email, or password.")

        self.stdout.write(f"Connecting to {host}:{port} as {username}...")
        mail = imaplib.IMAP4_SSL(host, port, timeout=30)
        try:
            mail.login(username, password)
            status, _ = mail.select("INBOX")
            if status != "OK":
                raise CommandError("Could not select INBOX.")

            # PEEK / UNSEEN search
            status, data = mail.uid("search", None, "UNSEEN")
            if status != "OK":
                raise CommandError("IMAP SEARCH UNSEEN failed.")

            uids = data[0].split()
            self.stdout.write(f"Found {len(uids)} unread email(s).")

            queued_count = 0
            for uid in uids:
                # BODY.PEEK[] reads the message WITHOUT marking it \Seen yet
                fetch_status, msg_data = mail.uid("fetch", uid, "(BODY.PEEK[])")
                if fetch_status != "OK" or not msg_data or not isinstance(msg_data[0], tuple):
                    self.stderr.write(f"Skipping UID {uid.decode()}: failed to fetch.")
                    continue

                msg = email.message_from_bytes(msg_data[0][1])
                subject = _decode_mime_text(msg.get("Subject"))
                sender = _decode_mime_text(msg.get("From"))
                self.stdout.write(f"-> UID {uid.decode()} | From: {sender} | Subject: {subject}")

                pdf_parts = []
                for part in msg.walk():
                    if part.get_content_maintype() == "multipart":
                        continue
                    raw_name = _decode_mime_text(part.get_filename())
                    safe_name = Path(raw_name).name if raw_name else ""
                    is_pdf = (
                        part.get_content_type() == "application/pdf"
                        or safe_name.lower().endswith(".pdf")
                    )
                    if not is_pdf:
                        continue
                    payload = part.get_payload(decode=True)
                    if payload:
                        pdf_parts.append((safe_name or f"attachment_{uid.decode()}.pdf", payload))

                self.stdout.write(f"   PDF attachments found: {len(pdf_parts)}")
                if dry_run:
                    for fname, payload in pdf_parts:
                        self.stdout.write(f"   [DRY-RUN] Would queue: {fname} ({len(payload)} bytes)")
                    continue

                for fname, payload in pdf_parts:
                    BatchUploadQueue.objects.create(
                        filename=fname[:255],
                        file=ContentFile(payload, name=fname),
                        status=BatchUploadQueue.Status.PENDING,
                    )
                    queued_count += 1
                    self.stdout.write(self.style.SUCCESS(f"   Queued: {fname}"))

                # Mark email as \Seen only after queueing succeeded
                mail.uid("store", uid, "+FLAGS", r"(\Seen)")

            if dry_run:
                self.stdout.write(self.style.WARNING("Dry-run complete. No DB rows or IMAP flags modified."))
            else:
                self.stdout.write(self.style.SUCCESS(f"Done. Queued {queued_count} PDF(s)."))
        finally:
            try:
                mail.close()
            except Exception:
                pass
            mail.logout()