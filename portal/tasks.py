from contextlib import contextmanager
from datetime import datetime, timedelta
import email
from email.header import decode_header
from html import escape
import imaplib
import logging
from pathlib import Path
from urllib.parse import unquote, urlsplit

from django.db import connection
from django.utils import timezone

from portal.mail import send_portal_email
from portal.models import (
    BatchUploadQueue,
    Document,
    IncomingMailConfig,
    PortalSettings,
    User,
)
from portal.qcc_processor import (
    compute_sha256_bytes,
    enqueue_qcc_pdf,
    find_existing_hash_match,
    process_pending_queue,
)

logger = logging.getLogger(__name__)

_LOCK_FETCH_QCC = 914201
_LOCK_PROCESS_QCC = 914202
_LOCK_WEEKLY_STATUS_MAILS = 914203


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

def _format_qcc_report_rows(qcc_items) -> list[dict]:
    """Serialize BatchUploadQueue rows into fixed weekly report table columns."""
    rows = []
    for item in qcc_items:
        uploaded_dt = timezone.localtime(item.created_at)
        failure_reason = (
            item.failure_reason.strip()
            if item.status == BatchUploadQueue.Status.FAILED and item.failure_reason
            else ""
        )
        rows.append(
            {
                "filename": item.filename,
                "extracted_batch_no": item.extracted_batch_number or "—",
                "matched_product": (
                    item.matched_product.name if item.matched_product else "Unmatched"
                ),
                "uploaded": uploaded_dt.strftime("%b %d, %Y %H:%M UTC"),
                "status": item.get_status_display(),
                "is_failed": item.status == BatchUploadQueue.Status.FAILED,
                "failure_reason": failure_reason or "—",
            }
        )
    return rows


def _format_other_doc_rows(other_docs) -> list[dict]:
    """Serialize Document rows into fixed weekly report table columns."""
    rows = []
    for doc in other_docs:
        if doc.product and doc.package:
            product_or_pkg = f"{doc.product.name} · {doc.package.name}"
        elif doc.product:
            product_or_pkg = doc.product.name
        elif doc.package:
            product_or_pkg = doc.package.name
        else:
            product_or_pkg = "General"

        country_label = (
            f"{doc.country.name} ({doc.country.code})"
            if doc.country
            else "All entity countries"
        )
        uploaded_by = (
            (doc.created_by.get_full_name() or doc.created_by.email)
            if doc.created_by
            else "System"
        )
        display_dt = timezone.localtime(doc.published_at or doc.created_at)
        if doc.country_id:
            scope_codes = {doc.country_id.upper()}
        elif doc.product_id:
            scope_codes = {c.code.upper() for c in doc.product.countries.all()}
        elif doc.package_id:
            scope_codes = {c.code.upper() for c in doc.package.countries.all()}
        elif doc.created_by_id:
            scope_codes = {c.code.upper() for c in doc.created_by.countries.all()}
        else:
            scope_codes = set()
        rows.append(
            {
                "document": f"{doc.title} ({doc.filename})" if doc.filename else doc.title,
                "type": doc.doc_type.code if doc.doc_type_id else "—",
                "product_packaging": product_or_pkg,
                "country": country_label,
                "uploaded_by": uploaded_by,
                "published": doc.get_status_display(),
                "date": display_dt.strftime("%b %d, %Y"),
                "scope_country_codes": scope_codes,
                "created_by_id": doc.created_by_id,
            }
        )
    return rows


def _filter_other_rows_for_user(user, other_rows: list[dict]) -> list[dict]:
    """Restrict Other Documents rows to countries the user is permitted to access."""
    if user.is_superuser or user.has_perm("portal.view_all_entities"):
        return other_rows
    allowed_codes = {c.code.upper() for c in user.countries.all()}
    return [
        row
        for row in other_rows
        if (row["scope_country_codes"] & allowed_codes)
        or (not row["scope_country_codes"] and row["created_by_id"] == user.pk)
    ]


def _render_html_table(headers: list[str], body_rows_html: list[str], empty_text: str) -> str:
    """Build a styled HTML email table from header labels and pre-escaped <tr> rows."""
    th_style = (
        "padding:10px 12px;text-align:left;font-size:12px;font-weight:600;"
        "color:#ffffff;background-color:#0f766e;border:1px solid #0d5e57;"
    )
    ths = "".join(f'<th style="{th_style}">{escape(h)}</th>' for h in headers)
    if body_rows_html:
        tbody = "".join(body_rows_html)
    else:
        tbody = (
            f'<tr><td colspan="{len(headers)}" '
            'style="padding:14px 12px;text-align:center;color:#64748b;font-size:13px;'
            'border:1px solid #e2e8f0;background-color:#f8fafc;">'
            f"{escape(empty_text)}</td></tr>"
        )
    return (
        '<table style="width:100%;border-collapse:collapse;margin-top:8px;margin-bottom:24px;'
        'font-family:Arial,Helvetica,sans-serif;font-size:13px;">'
        f"<thead><tr>{ths}</tr></thead><tbody>{tbody}</tbody></table>"
    )


def _render_weekly_status_email(
    recipient_name: str,
    period_label: str,
    qcc_rows: list[dict],
    other_rows: list[dict],
    *,
    include_qcc: bool,
    include_other: bool,
) -> tuple[str, str]:
    """Build plain-text and HTML bodies containing only the sections the recipient can access."""
    greeting = f"Hello {recipient_name}," if recipient_name else "Hello,"
    td_style = "padding:9px 12px;border:1px solid #e2e8f0;color:#0f172a;vertical-align:top;"

    text_parts = [
        greeting,
        "",
        f"Here is your CANNA LP Portal weekly status report for {period_label}.",
    ]
    html_sections = [
        f"<p style=\"margin:0 0 8px 0;\">{escape(greeting)}</p>",
        (
            '<p style="margin:0 0 20px 0;color:#475569;">'
            f"Here is your CANNA LP Portal weekly status report for <strong>{escape(period_label)}</strong>."
            "</p>"
        ),
    ]

    if include_qcc and qcc_rows:
        text_parts.extend(["", f"=== QCC Documents / Batch Uploads ({len(qcc_rows)}) ==="])
        text_parts.append(
            "Filename | Extracted Batch No | Matched Product | Uploaded | Status | Failure Reason"
        )
        for r in qcc_rows:
            text_parts.append(
                f"{r['filename']} | {r['extracted_batch_no']} | {r['matched_product']} | "
                f"{r['uploaded']} | {r['status']} | {r['failure_reason']}"
            )

        qcc_headers = [
            "Filename",
            "Extracted Batch No",
            "Matched Product",
            "Uploaded",
            "Status",
            "Failure Reason",
        ]
        qcc_trs = []
        for idx, r in enumerate(qcc_rows):
            bg = "#ffffff" if idx % 2 == 0 else "#f8fafc"
            fail_color = "#b91c1c" if r["is_failed"] else "#0f172a"
            qcc_trs.append(
                f'<tr style="background-color:{bg};">'
                f'<td style="{td_style}">{escape(r["filename"])}</td>'
                f'<td style="{td_style}font-family:monospace;">{escape(r["extracted_batch_no"])}</td>'
                f'<td style="{td_style}">{escape(r["matched_product"])}</td>'
                f'<td style="{td_style}white-space:nowrap;">{escape(r["uploaded"])}</td>'
                f'<td style="{td_style}font-weight:600;color:{fail_color};">{escape(r["status"])}</td>'
                f'<td style="{td_style}color:{fail_color};">{escape(r["failure_reason"])}</td>'
                "</tr>"
            )
        html_sections.append(
            f'<h3 style="margin:16px 0 6px 0;font-size:15px;color:#0f172a;">'
            f"QCC Documents / Batch Uploads ({len(qcc_rows)})</h3>"
            + _render_html_table(
                qcc_headers,
                qcc_trs,
                "No QCC documents or batch uploads created in the last 7 days.",
            )
        )

    if include_other and other_rows:
        text_parts.extend(["", f"=== Other Documents ({len(other_rows)}) ==="])
        text_parts.append(
            "Document | Type | Product / Packaging | Country | Uploaded By | Published | Date"
        )
        for r in other_rows:
            text_parts.append(
                f"{r['document']} | {r['type']} | {r['product_packaging']} | "
                f"{r['country']} | {r['uploaded_by']} | {r['published']} | {r['date']}"
            )

        other_headers = [
            "Document",
            "Type",
            "Product / Packaging",
            "Country",
            "Uploaded By",
            "Published",
            "Date",
        ]
        other_trs = []
        for idx, r in enumerate(other_rows):
            bg = "#ffffff" if idx % 2 == 0 else "#f8fafc"
            other_trs.append(
                f'<tr style="background-color:{bg};">'
                f'<td style="{td_style}">{escape(r["document"])}</td>'
                f'<td style="{td_style}font-weight:600;">{escape(r["type"])}</td>'
                f'<td style="{td_style}">{escape(r["product_packaging"])}</td>'
                f'<td style="{td_style}">{escape(r["country"])}</td>'
                f'<td style="{td_style}">{escape(r["uploaded_by"])}</td>'
                f'<td style="{td_style}">{escape(r["published"])}</td>'
                f'<td style="{td_style}white-space:nowrap;">{escape(r["date"])}</td>'
                "</tr>"
            )
        html_sections.append(
            f'<h3 style="margin:16px 0 6px 0;font-size:15px;color:#0f172a;">'
            f"Other Documents ({len(other_rows)})</h3>"
            + _render_html_table(
                other_headers,
                other_trs,
                "No other documents created in the last 7 days.",
            )
        )

    text_parts.extend(["", "Regards,", "CANNA LP Portal"])
    html_sections.append(
        '<p style="margin:16px 0 0 0;font-size:12px;color:#64748b;">CANNA LP Portal Automated Weekly Digest</p>'
    )
    html_body = (
        '<div style="font-family:Arial,Helvetica,sans-serif;font-size:14px;color:#0f172a;max-width:900px;">'
        + "".join(html_sections)
        + "</div>"
    )
    return "\n".join(text_parts), html_body


def send_weekly_status_mails(days: int = 7) -> dict:
    """
    Build and send weekly QCC and other-document status mails.
    """
    now = timezone.now()
    since = now - timedelta(days=max(1, int(days)))

    qcc_items = list(
        BatchUploadQueue.objects.select_related(
            "matched_product", "matched_batch", "doc_type", "created_by"
        )
        .filter(created_at__gte=since, created_at__lte=now)
        .order_by("-created_at")
    )
    other_docs = list(
        Document.objects.select_related(
            "product", "package", "country", "doc_type", "created_by"
        )
        .prefetch_related(
            "product__countries", "package__countries", "created_by__countries"
        )
        .filter(created_at__gte=since, created_at__lte=now)
        .order_by("-created_at", "title")
    )

    qcc_rows = _format_qcc_report_rows(qcc_items)
    other_rows = _format_other_doc_rows(other_docs)
    if not qcc_rows and not other_rows:
        return {
            "status": "skipped",
            "reason": "no_new_data",
            "sent": 0,
            "failed": 0,
            "qcc_items": 0,
            "other_docs": 0,
        }

    settings_obj = (
        PortalSettings.objects.prefetch_related(
            "weekly_qcc_mail_groups", "weekly_other_doc_mail_groups"
        )
        .filter(pk=PortalSettings.SINGLETON_PK)
        .first()
    )
    qcc_group_ids = (
        set(settings_obj.weekly_qcc_mail_groups.values_list("pk", flat=True))
        if settings_obj
        else set()
    )
    other_group_ids = (
        set(settings_obj.weekly_other_doc_mail_groups.values_list("pk", flat=True))
        if settings_obj
        else set()
    )
    all_group_ids = qcc_group_ids | other_group_ids
    if not all_group_ids:
        return {
            "status": "skipped",
            "reason": "no_groups_configured",
            "sent": 0,
            "failed": 0,
            "qcc_items": len(qcc_rows),
            "other_docs": len(other_rows),
        }

    candidates = (
        User.objects.filter(
            groups__pk__in=all_group_ids,
            is_active=True,
            status=User.Status.ACTIVE,
        )
        .exclude(email="")
        .prefetch_related("groups", "countries")
        .distinct()
        .order_by("email")
    )

    recipient_plan: dict[str, dict] = {}
    for user in candidates:
        user_group_ids = {g.pk for g in user.groups.all()}
        has_qcc = bool(user_group_ids & qcc_group_ids)
        has_other = bool(user_group_ids & other_group_ids)
        if not (has_qcc or has_other):
            continue
        email_key = user.email.strip().lower()
        existing = recipient_plan.get(email_key)
        if existing is None:
            recipient_plan[email_key] = {
                "user": user,
                "email": user.email.strip(),
                "name": (user.get_full_name() or user.first_name or "").strip(),
                "include_qcc": has_qcc,
                "include_other": has_other,
            }
        else:
            existing["include_qcc"] = existing["include_qcc"] or has_qcc
            existing["include_other"] = existing["include_other"] or has_other

    if not recipient_plan:
        return {
            "status": "skipped",
            "reason": "no_active_recipients",
            "sent": 0,
            "failed": 0,
            "qcc_items": len(qcc_rows),
            "other_docs": len(other_rows),
        }

    period_label = (
        f"{timezone.localtime(since).strftime('%b %d, %Y')} – "
        f"{timezone.localtime(now).strftime('%b %d, %Y')} UTC"
    )
    subject = f"CANNA LP Portal — Weekly Status Report ({period_label})"

    sent_count = 0
    failed_count = 0
    for entry in recipient_plan.values():
        scoped_other_rows = (
            _filter_other_rows_for_user(entry["user"], other_rows)
            if entry["include_other"]
            else []
        )
        send_qcc = entry["include_qcc"] and bool(qcc_rows)
        send_other = entry["include_other"] and bool(scoped_other_rows)
        if not (send_qcc or send_other):
            continue
        text_body, html_body = _render_weekly_status_email(
            entry["name"],
            period_label,
            qcc_rows,
            scoped_other_rows,
            include_qcc=send_qcc,
            include_other=send_other,
        )
        try:
            send_portal_email(
                entry["email"],
                subject,
                text_body,
                html_message=html_body,
                fail_silently=False,
            )
            sent_count += 1
        except Exception:
            failed_count += 1
            logger.exception("Failed sending weekly status report to %s", entry["email"])

    return {
        "status": "ok",
        "sent": sent_count,
        "failed": failed_count,
        "qcc_items": len(qcc_rows),
        "other_docs": len(other_rows),
    }


def run_weekly_status_mails() -> str:
    """Django Q2 scheduled entrypoint: send weekly status summary emails."""
    with _advisory_lock(_LOCK_WEEKLY_STATUS_MAILS) as mail_lock:
        if not mail_lock:
            return "Skipped: another worker already holds the weekly status mail lock."
        summary = send_weekly_status_mails(days=7)
        if summary["status"] == "skipped":
            return (
                f"Skipped ({summary.get('reason', 'unknown')}); "
                f"qcc_items={summary['qcc_items']}, other_docs={summary['other_docs']}"
            )
        return (
            f"sent={summary['sent']}, failed={summary['failed']}, "
            f"qcc_items={summary['qcc_items']}, other_docs={summary['other_docs']}"
        )