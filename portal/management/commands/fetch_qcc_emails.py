import email
import imaplib
from email.header import decode_header
from pathlib import Path
from urllib.parse import unquote, urlsplit

from django.core.management.base import BaseCommand, CommandError

from portal.models import IncomingMailConfig
from portal.qcc_processor import (
    compute_sha256_bytes,
    enqueue_qcc_pdf,
    find_existing_hash_match,
    process_pending_queue,
)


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
        try:
            host = parsed.hostname
            port = parsed.port or 993
        except ValueError as exc:
            raise CommandError(
                f"Invalid IMAP URL port in IncomingMailConfig ({cfg.name}): {exc}"
            ) from exc
        username = unquote(parsed.username or cfg.username or "")
        password = unquote(parsed.password or "")
    else:
        host, _, port_str = raw_url.partition(":")
        if port_str and not port_str.isdigit():
            raise CommandError(
                f"Invalid IMAP URL port '{port_str}' in IncomingMailConfig ({cfg.name})."
            )
        port = int(port_str) if port_str else 993
        username = (cfg.username or "").strip()
        password = ""
    return host, port, username, password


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
        dry_run = options["dry_run"]
        fetch_only = options["fetch_only"]
        cfg = IncomingMailConfig.objects.filter(is_active=True).order_by("-updated_at").first()
        if not cfg:
            raise CommandError("No active IncomingMailConfig found. Save settings in /mail_config/ first.")

        host, port, username, password = _parse_imap_config(cfg)
        if not host or not username or not password:
            raise CommandError("IncomingMailConfig is missing host, email, or password.")

        self.stdout.write(f"Connecting to {host}:{port} as {username}...")
        mail = imaplib.IMAP4_SSL(host, port, timeout=30)
        queued_count = 0
        duplicate_count = 0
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
                        file_hash = compute_sha256_bytes(payload)
                        dup = find_existing_hash_match(file_hash)
                        tag = "[DRY-RUN DUPLICATE -> FAILED]" if dup else "[DRY-RUN NEW -> PENDING]"
                        self.stdout.write(f"   {tag} {fname} ({len(payload)} bytes, sha256={file_hash[:12]})")
                    continue

                for fname, payload in pdf_parts:
                    queue_item, is_dup = enqueue_qcc_pdf(fname, payload)
                    if is_dup:
                        duplicate_count += 1
                        self.stdout.write(
                            self.style.WARNING(
                                f"   Duplicate logged as FAILED: {fname} (sha256={queue_item.file_hash[:12]})"
                            )
                        )
                    else:
                        queued_count += 1
                        self.stdout.write(
                            self.style.SUCCESS(
                                f"   Queued: {fname} (sha256={queue_item.file_hash[:12]})"
                            )
                        )

                # Mark email as \Seen only after queueing succeeded
                mail.uid("store", uid, "+FLAGS", r"(\Seen)")

            if dry_run:
                self.stdout.write(self.style.WARNING("Dry-run complete. No DB rows or IMAP flags modified."))
                return

            self.stdout.write(
                self.style.SUCCESS(f"Fetch done: {queued_count} queued, {duplicate_count} duplicate(s) logged as failed.")
            )
        finally:
            try:
                mail.close()
            except Exception:
                pass
            mail.logout()

        if not dry_run and not fetch_only:
            processed, failed = process_pending_queue()
            self.stdout.write(
                self.style.SUCCESS(f"Phase 2 complete: {processed} processed, {failed} failed.")
            )