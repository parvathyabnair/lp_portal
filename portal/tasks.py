from contextlib import contextmanager
from datetime import datetime, timedelta
import email
from email.header import decode_header
import imaplib
import logging
from pathlib import Path
from urllib.parse import unquote, urlsplit

from django.db import connection
from django.utils import timezone

from portal.models import IncomingMailConfig
from portal.qcc_processor import (
    compute_sha256_bytes,
    enqueue_qcc_pdf,
    find_existing_hash_match,
    process_pending_queue,
)

logger = logging.getLogger(__name__)

_LOCK_FETCH_QCC = 914201
_LOCK_PROCESS_QCC = 914202


class ImapConfigError(Exception):
    """Raised when IncomingMailConfig is missing, incomplete, or malformed."""


@contextmanager
def _advisory_lock(lock_key: int):
    """Acquire a non-blocking PostgreSQL advisory lock so overlapping runs skip cleanly."""
    if connection.vendor != "postgresql":
        yield True
        return

    acquired = False
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_try_advisory_lock(%s)", [lock_key])
        row = cursor.fetchone()
        acquired = bool(row and row[0])
    try:
        yield acquired
    finally:
        if acquired:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_unlock(%s)", [lock_key])


def decode_mime_text(value: str | None) -> str:
    """Decode RFC 2047 MIME header text safely."""
    if not value:
        return ""
    parts = []
    for chunk, charset in decode_header(value):
        if isinstance(chunk, bytes):
            parts.append(chunk.decode(charset or "utf-8", errors="replace"))
        else:
            parts.append(chunk)
    return "".join(parts)


def parse_imap_config(cfg: IncomingMailConfig) -> tuple[str | None, int, str, str]:
    """Parse host, port, username, and password from an IncomingMailConfig row."""
    raw_url = (cfg.url or "").strip()
    if "://" in raw_url:
        parsed = urlsplit(raw_url)
        try:
            host = parsed.hostname
            port = parsed.port or 993
        except ValueError as exc:
            raise ImapConfigError(
                f"Invalid IMAP URL port in IncomingMailConfig ({cfg.name}): {exc}"
            ) from exc
        username = unquote(parsed.username or cfg.username or "")
        password = unquote(parsed.password or "")
    else:
        host, _, port_str = raw_url.partition(":")
        if port_str and not port_str.isdigit():
            raise ImapConfigError(
                f"Invalid IMAP URL port '{port_str}' in IncomingMailConfig ({cfg.name})."
            )
        port = int(port_str) if port_str else 993
        username = (cfg.username or "").strip()
        password = ""
    return host, port, username, password


def _process_single_email(mail, uid: bytes, *, dry_run: bool, write_out, write_err) -> dict:
    """Fetch and enqueue PDF attachments from one email UID without failing sibling emails."""
    uid_str = uid.decode(errors="replace")
    fetch_status, msg_data = mail.uid("fetch", uid, "(BODY.PEEK[])")
    if fetch_status != "OK" or not msg_data or not isinstance(msg_data[0], tuple):
        write_err(f"Skipping UID {uid_str}: failed to fetch.")
        return {"queued": 0, "duplicates": 0, "errors": 1}

    msg = email.message_from_bytes(msg_data[0][1])
    subject = decode_mime_text(msg.get("Subject"))
    sender = decode_mime_text(msg.get("From"))
    write_out(f"-> UID {uid_str} | From: {sender} | Subject: {subject}")

    pdf_parts = []
    for part in msg.walk():
        if part.get_content_maintype() == "multipart":
            continue
        raw_name = decode_mime_text(part.get_filename())
        safe_name = Path(raw_name).name if raw_name else ""
        is_pdf = (
            part.get_content_type() == "application/pdf"
            or safe_name.lower().endswith(".pdf")
        )
        if not is_pdf:
            continue
        payload = part.get_payload(decode=True)
        if payload:
            pdf_parts.append((safe_name or f"attachment_{uid_str}.pdf", payload))

    write_out(f"   PDF attachments found: {len(pdf_parts)}")
    if dry_run:
        for fname, payload in pdf_parts:
            file_hash = compute_sha256_bytes(payload)
            dup = find_existing_hash_match(file_hash)
            tag = "[DRY-RUN DUPLICATE -> FAILED]" if dup else "[DRY-RUN NEW -> PENDING]"
            write_out(
                f"   {tag} {fname} ({len(payload)} bytes, sha256={file_hash[:12]})"
            )
        return {"queued": 0, "duplicates": 0, "errors": 0}

    queued = 0
    duplicates = 0
    attachment_errors = 0
    for fname, payload in pdf_parts:
        try:
            queue_item, is_dup = enqueue_qcc_pdf(fname, payload)
            if is_dup:
                duplicates += 1
                write_out(
                    f"   Duplicate logged as FAILED: {fname} (sha256={queue_item.file_hash[:12]})",
                    style="WARNING",
                )
            else:
                queued += 1
                write_out(
                    f"   Queued: {fname} (sha256={queue_item.file_hash[:12]})",
                    style="SUCCESS",
                )
        except Exception as exc:
            attachment_errors += 1
            logger.exception("Failed enqueuing PDF attachment %s from UID %s", fname, uid_str)
            write_err(f"   Failed attachment '{fname}' in UID {uid_str}: {exc}")

    if attachment_errors == 0:
        mail.uid("store", uid, "+FLAGS", r"(\Seen)")
    return {"queued": queued, "duplicates": duplicates, "errors": attachment_errors}


def fetch_qcc_emails_job(
    *,
    dry_run: bool = False,
    fetch_only: bool = False,
    raise_on_missing_config: bool = False,
    out_fn=None,
    err_fn=None,
) -> dict:
    """
    Poll unread QCC emails via IMAP, isolate per-email/per-attachment failures,
    and optionally process the pending BatchUploadQueue.
    """
    def write_out(msg: str, style: str | None = None):
        if out_fn:
            out_fn(msg, style)
        else:
            logger.info("%s", msg)

    def write_err(msg: str):
        if err_fn:
            err_fn(msg)
        else:
            logger.warning("%s", msg)

    cfg = IncomingMailConfig.objects.filter(is_active=True).order_by("-updated_at").first()
    if not cfg:
        message = "No active IncomingMailConfig found. Save settings in /mail_config/ first."
        if raise_on_missing_config:
            raise ImapConfigError(message)
        write_err(message)
        return {
            "status": "skipped_no_config",
            "message": message,
            "unread": 0,
            "queued": 0,
            "duplicates": 0,
            "email_errors": 0,
            "processed": 0,
            "failed": 0,
        }

    host, port, username, password = parse_imap_config(cfg)
    if not host or not username or not password:
        message = "IncomingMailConfig is missing host, email, or password."
        if raise_on_missing_config:
            raise ImapConfigError(message)
        write_err(message)
        return {
            "status": "skipped_invalid_config",
            "message": message,
            "unread": 0,
            "queued": 0,
            "duplicates": 0,
            "email_errors": 0,
            "processed": 0,
            "failed": 0,
        }

    with _advisory_lock(_LOCK_FETCH_QCC) as acquired:
        if not dry_run and not acquired:
            msg = "Skipped fetch_qcc_emails: another worker already holds the IMAP lock."
            write_out(msg, style="WARNING")
            return {
                "status": "skipped_locked",
                "message": msg,
                "unread": 0,
                "queued": 0,
                "duplicates": 0,
                "email_errors": 0,
                "processed": 0,
                "failed": 0,
            }

        write_out(f"Connecting to {host}:{port} as {username}...")
        mail = imaplib.IMAP4_SSL(host, port, timeout=30)
        queued_count = 0
        duplicate_count = 0
        email_errors = 0
        unread_count = 0
        try:
            mail.login(username, password)
            status, _ = mail.select("INBOX")
            if status != "OK":
                raise ImapConfigError("Could not select INBOX.")

            status, data = mail.uid("search", None, "UNSEEN")
            if status != "OK":
                raise ImapConfigError("IMAP SEARCH UNSEEN failed.")

            uids = data[0].split() if data and data[0] else []
            unread_count = len(uids)
            write_out(f"Found {unread_count} unread email(s).")

            for uid in uids:
                try:
                    counts = _process_single_email(
                        mail, uid, dry_run=dry_run, write_out=write_out, write_err=write_err
                    )
                    queued_count += counts["queued"]
                    duplicate_count += counts["duplicates"]
                    email_errors += counts["errors"]
                except Exception as exc:
                    email_errors += 1
                    uid_str = uid.decode(errors="replace")
                    logger.exception("Error processing IMAP email UID %s", uid_str)
                    write_err(f"Error processing email UID {uid_str}: {exc}")

            if dry_run:
                write_out(
                    "Dry-run complete. No DB rows or IMAP flags modified.",
                    style="WARNING",
                )
                return {
                    "status": "dry_run",
                    "unread": unread_count,
                    "queued": 0,
                    "duplicates": 0,
                    "email_errors": email_errors,
                    "processed": 0,
                    "failed": 0,
                }

            write_out(
                f"Fetch done: {queued_count} queued, {duplicate_count} duplicate(s) logged as failed, {email_errors} email error(s).",
                style="SUCCESS",
            )
        finally:
            try:
                mail.close()
            except Exception:
                pass
            try:
                mail.logout()
            except Exception:
                pass

    processed = 0
    failed = 0
    if not dry_run and not fetch_only:
        with _advisory_lock(_LOCK_PROCESS_QCC) as queue_lock:
            if queue_lock:
                processed, failed = process_pending_queue()
                write_out(
                    f"Phase 2 complete: {processed} processed, {failed} failed.",
                    style="SUCCESS",
                )
            else:
                write_out(
                    "Skipped Phase 2 queue processing: another worker holds the queue lock.",
                    style="WARNING",
                )

    return {
        "status": "ok",
        "unread": unread_count,
        "queued": queued_count,
        "duplicates": duplicate_count,
        "email_errors": email_errors,
        "processed": processed,
        "failed": failed,
    }


def run_fetch_qcc_emails() -> str:
    """Django Q2 scheduled entrypoint: fetch unread QCC emails and process queue."""
    res = fetch_qcc_emails_job(dry_run=False, fetch_only=False)
    if res["status"].startswith("skipped"):
        return res.get("message", res["status"])
    return (
        f"unread={res['unread']}, queued={res['queued']}, "
        f"duplicates={res['duplicates']}, email_errors={res['email_errors']}, "
        f"processed={res['processed']}, failed={res['failed']}"
    )


def run_fetch_qcc_emails_only() -> str:
    """Django Q2 scheduled entrypoint: fetch unread QCC emails without Phase 2 parsing."""
    res = fetch_qcc_emails_job(dry_run=False, fetch_only=True)
    if res["status"].startswith("skipped"):
        return res.get("message", res["status"])
    return (
        f"unread={res['unread']}, queued={res['queued']}, "
        f"duplicates={res['duplicates']}, email_errors={res['email_errors']}"
    )


def run_process_qcc_queue() -> str:
    """Django Q2 scheduled entrypoint: process all pending BatchUploadQueue items."""
    with _advisory_lock(_LOCK_PROCESS_QCC) as acquired:
        if not acquired:
            return "Skipped: another worker already holds the queue lock."
        processed, failed = process_pending_queue()
        return f"processed={processed}, failed={failed}"


def run_prune_task_history(days: int = 30) -> str:
    """Django Q2 maintenance task: prune old successful Task logs while keeping Failures."""
    from django_q.models import Task

    cutoff = timezone.now() - timedelta(days=max(1, int(days)))
    deleted_count, _ = Task.objects.filter(success=True, stopped__lt=cutoff).delete()
    return f"deleted_successful_tasks={deleted_count} (older than {days}d)"
