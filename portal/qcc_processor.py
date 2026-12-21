from dataclasses import dataclass
from datetime import datetime
from functools import lru_cache
import hashlib
from pathlib import Path
import re
import xml.etree.ElementTree as ET

from django.conf import settings
from django.core.files.base import ContentFile
from django.db import IntegrityError, transaction
import pdfplumber

from portal.models import Batch, BatchUploadQueue, DocumentType, Product

TEMPLATES_DIR = Path(settings.BASE_DIR) / "portal" / "qcc_templates"
RELEASE_RE = re.compile(r"(?is)(?:analy[sz]ed\s+and\s+released|approved\s*:)")


class QccValidationError(Exception):
    """Raised when a queued QCC PDF fails extraction, duplicate checks, or validation."""


@dataclass(frozen=True)
class FieldRule:
    name: str
    label: str
    line: int
    replace: str = ""
    replace_with: str = ""
    strip_at: int | None = None
    field_type: str = "text"
    date_format: str = ""


@dataclass(frozen=True)
class TemplateRule:
    filename: str
    meta_name: str
    fields: tuple[FieldRule, ...]


def compute_sha256_bytes(payload: bytes) -> str:
    """Return the hex SHA-256 digest of raw PDF bytes."""
    return hashlib.sha256(payload).hexdigest()


def compute_sha256_filefield(file_field) -> str:
    """Stream a Django FileField in chunks and return its hex SHA-256 digest."""
    digest = hashlib.sha256()
    with file_field.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def find_existing_hash_match(
    file_hash: str,
    exclude_queue_id=None,
    statuses=None,
) -> BatchUploadQueue | None:
    """Return the earliest matching BatchUploadQueue row for an active/processed SHA-256 hash."""
    if not file_hash:
        return None
    if statuses is None:
        statuses = (
            BatchUploadQueue.Status.PENDING,
            BatchUploadQueue.Status.PARSED,
            BatchUploadQueue.Status.PROCESSED,
        )
    qs = BatchUploadQueue.objects.filter(file_hash=file_hash, status__in=statuses)
    if exclude_queue_id is not None:
        qs = qs.exclude(pk=exclude_queue_id)
    return qs.select_related("matched_product", "doc_type", "matched_batch").order_by("created_at").first()


@lru_cache(maxsize=1)
def load_xml_templates() -> tuple[TemplateRule, ...]:
    """Load and cache all XML rules from portal/qcc_templates/, ordered by specificity."""
    rules = []
    if not TEMPLATES_DIR.exists():
        return ()

    for xml_path in sorted(TEMPLATES_DIR.glob("*.xml")):
        root = ET.parse(xml_path).getroot()
        meta_name = (root.findtext("./meta/name") or xml_path.stem).strip()
        parsed_fields = []
        for el in root.findall("./fields/field"):
            strip_raw = el.attrib.get("strip_at")
            parsed_fields.append(
                FieldRule(
                    name=el.attrib["name"].strip(),
                    label=el.attrib.get("label", ""),
                    line=int(el.attrib["line"]),
                    replace=el.attrib.get("replace", ""),
                    replace_with=el.attrib.get("replace_with", ""),
                    strip_at=int(strip_raw) if strip_raw is not None else None,
                    field_type=el.attrib.get("type", "text"),
                    date_format=el.attrib.get("date_format", ""),
                )
            )
        if parsed_fields:
            rules.append(
                TemplateRule(
                    filename=xml_path.name,
                    meta_name=meta_name,
                    fields=tuple(parsed_fields),
                )
            )

    # Prefer templates with more matching fields (e.g. E.xml before I.xml),
    # then deterministic alphabetical order (e.g. G.xml before I.xml).
    rules.sort(key=lambda r: (-len(r.fields), r.filename))
    return tuple(rules)


def _extract_lines_from_pdf(pdf) -> tuple[list[str], str]:
    if not pdf.pages:
        raise QccValidationError("PDF has no pages.")
    raw_text = (pdf.pages[0].extract_text() or "").strip()
    if not raw_text and len(pdf.pages) > 1:
        raw_text = "\n".join((page.extract_text() or "") for page in pdf.pages).strip()

    lines = [ln.strip() for ln in raw_text.splitlines() if ln.strip()]
    if not lines:
        raise QccValidationError("PDF contains no selectable text (likely scanned or flattened).")
    return lines, "\n".join(lines)


def extract_non_empty_lines(pdf_source) -> tuple[list[str], str]:
    """Extract stripped 1-based non-empty lines via pdfplumber from a path or FileField."""
    try:
        if hasattr(pdf_source, "open"):
            with pdf_source.open("rb") as fh:
                with pdfplumber.open(fh) as pdf:
                    return _extract_lines_from_pdf(pdf)
        with pdfplumber.open(str(pdf_source)) as pdf:
            return _extract_lines_from_pdf(pdf)
    except QccValidationError:
        raise
    except Exception as exc:
        raise QccValidationError(f"Unable to read PDF: {exc}") from exc


def _apply_field_rule(lines: list[str], rule: FieldRule):
    """Apply one XML <field> rule against 1-based non-empty PDF lines."""
    if rule.line < 1 or rule.line > len(lines):
        raise ValueError(f"Line {rule.line} out of range (PDF has {len(lines)} lines).")

    raw_line = lines[rule.line - 1]
    label = rule.label.strip()
    if label:
        if not raw_line.lower().startswith(label.lower()):
            raise ValueError(f"Line {rule.line} expected label '{label}', found '{raw_line}'.")
        value = raw_line[len(label):].strip()
    else:
        value = raw_line

    if rule.replace:
        value = value.replace(rule.replace, rule.replace_with)
        trimmed_replace = rule.replace.strip()
        if trimmed_replace and trimmed_replace != rule.replace:
            value = value.replace(trimmed_replace, rule.replace_with.strip())
        value = " ".join(value.split()).strip()

    if rule.strip_at is not None:
        tokens = value.split()
        if not tokens or rule.strip_at >= len(tokens):
            raise ValueError(f"Line {rule.line} has no token at index {rule.strip_at}.")
        value = tokens[rule.strip_at]

    value = value.strip()
    if not value:
        raise ValueError(f"Field '{rule.name}' on line {rule.line} extracted an empty value.")

    if rule.field_type == "date":
        if not rule.date_format:
            raise ValueError(f"Missing date_format for date field '{rule.name}'.")
        return datetime.strptime(value, rule.date_format).date()

    return value


def parse_with_templates(pdf_source) -> dict:
    """Match a PDF against XML templates and return parsed QCC metadata."""
    lines, full_text = extract_non_empty_lines(pdf_source)

    if "quality control certificate" not in full_text.lower():
        raise QccValidationError("Document does not appear to be a Quality Control Certificate.")
    if not RELEASE_RE.search(full_text):
        raise QccValidationError("Certificate is missing QC approval/release confirmation.")

    templates = load_xml_templates()
    if not templates:
        raise QccValidationError("No QCC XML templates found in portal/qcc_templates/.")

    best_score = -1
    best_error = "No XML template matched."

    for tpl in templates:
        extracted = {}
        matched_count = 0
        failed_reason = None

        for field_rule in tpl.fields:
            try:
                extracted[field_rule.name] = _apply_field_rule(lines, field_rule)
                matched_count += 1
            except ValueError as exc:
                failed_reason = f"{tpl.filename}: {exc}"
                break

        if failed_reason is None and extracted.get("batch_code") and extracted.get("product_name"):
            return {
                "template_file": tpl.filename,
                "meta_name": tpl.meta_name,
                "product_name": str(extracted["product_name"]),
                "description": str(extracted.get("description", "")),
                "batch_code": str(extracted["batch_code"]),
                "sample_date": extracted.get("sample_date"),
                "order_id": str(extracted.get("order_id", "")),
            }

        if matched_count > best_score:
            best_score = matched_count
            best_error = failed_reason or f"{tpl.filename}: missing batch_code or product_name."

    raise QccValidationError(f"No matching XML template ({best_error})")


def _normalize_token_key(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


def match_product(product_name: str) -> Product:
    """Resolve an extracted product name to a unique published Product."""
    clean = " ".join(product_name.split()).strip()
    candidates = [clean]
    if clean.lower().startswith("canna "):
        candidates.append(clean[6:].strip())
    else:
        candidates.append(f"CANNA {clean}")

    active_products = Product.objects.filter(is_active=True)

    for candidate in candidates:
        if not candidate:
            continue
        exact_qs = active_products.filter(name__iexact=candidate)
        count = exact_qs.count()
        if count == 1:
            return exact_qs.first()
        if count > 1:
            raise QccValidationError(f"Ambiguous product match for '{product_name}'.")

    # Fallback: punctuation/whitespace-normalized match (e.g. "COCO - A" vs "COCO A")
    target_keys = {_normalize_token_key(c) for c in candidates if _normalize_token_key(c)}
    normalized_matches = [
        p for p in active_products if _normalize_token_key(p.name) in target_keys
    ]
    if len(normalized_matches) == 1:
        return normalized_matches[0]
    if len(normalized_matches) > 1:
        raise QccValidationError(f"Ambiguous product match for '{product_name}'.")

    raise QccValidationError(f"Published product '{product_name}' not found in catalog.")


def process_queue_item(queue_item: BatchUploadQueue) -> Batch:
    """
    Validate a queued QCC PDF, enforce SHA-256 and batch-number uniqueness,
    and publish a new released Batch without modifying existing Batches.
    """
    try:
        if not queue_item.file or not queue_item.file.storage.exists(queue_item.file.name):
            raise QccValidationError("Queued PDF file is missing on storage.")

        file_hash = queue_item.file_hash or compute_sha256_filefield(queue_item.file)
        if queue_item.file_hash != file_hash:
            queue_item.file_hash = file_hash
            queue_item.save(update_fields=["file_hash", "updated_at"])

        dup_item = find_existing_hash_match(
            file_hash,
            exclude_queue_id=queue_item.pk,
            statuses=(BatchUploadQueue.Status.PARSED, BatchUploadQueue.Status.PROCESSED),
        )
        if dup_item is not None:
            queue_item.extracted_batch_number = dup_item.extracted_batch_number
            queue_item.matched_product = dup_item.matched_product
            queue_item.doc_type = dup_item.doc_type
            queue_item.matched_batch = dup_item.matched_batch
            batch_suffix = (
                f" (Batch {dup_item.matched_batch.batch_number})"
                if dup_item.matched_batch
                else ""
            )
            raise QccValidationError(
                f"Duplicate file: identical PDF was already processed "
                f"as '{dup_item.filename}'{batch_suffix}."
            )

        parsed = parse_with_templates(queue_item.file)
        product = match_product(parsed["product_name"])
        doc_type = DocumentType.objects.filter(code="QCC").first()
        if not doc_type:
            raise QccValidationError("DocumentType 'QCC' does not exist. Run seed_portal first.")

        batch_number = parsed["batch_code"][:100]
        prod_date = parsed["sample_date"]

        queue_item.extracted_batch_number = batch_number
        queue_item.matched_product = product
        queue_item.doc_type = doc_type
        queue_item.status = BatchUploadQueue.Status.PARSED
        queue_item.save(
            update_fields=[
                "extracted_batch_number",
                "matched_product",
                "doc_type",
                "status",
                "updated_at",
            ]
        )

        existing_batch = (
            Batch.objects.filter(batch_number__iexact=batch_number)
            .select_related("product")
            .first()
        )
        if existing_batch is not None:
            queue_item.matched_batch = existing_batch
            raise QccValidationError(
                f"Duplicate batch number '{batch_number}': already exists for product "
                f"'{existing_batch.product}'."
            )

        with transaction.atomic():
            with queue_item.file.open("rb") as fh:
                pdf_bytes = fh.read()
            cert_filename = Path(queue_item.filename or queue_item.file.name).name

            try:
                batch = Batch(
                    product=product,
                    doc_type=doc_type,
                    batch_number=batch_number,
                    production_date=prod_date,
                    expiry_date=None,
                    status=Batch.Status.RELEASED,
                    created_by=queue_item.created_by,
                    updated_by=queue_item.updated_by or queue_item.created_by,
                )
                batch.certificate.save(cert_filename, ContentFile(pdf_bytes), save=False)
                batch.save()
            except IntegrityError as exc:
                existing_after_race = (
                    Batch.objects.filter(batch_number__iexact=batch_number)
                    .select_related("product")
                    .first()
                )
                queue_item.matched_batch = existing_after_race
                raise QccValidationError(
                    f"Duplicate batch number '{batch_number}': a batch with this number already exists."
                ) from exc

            queue_item.matched_batch = batch
            queue_item.status = BatchUploadQueue.Status.PROCESSED
            queue_item.failure_reason = ""
            queue_item.save(
                update_fields=["matched_batch", "status", "failure_reason", "updated_at"]
            )

        return batch

    except QccValidationError as exc:
        queue_item.status = BatchUploadQueue.Status.FAILED
        queue_item.failure_reason = str(exc)
        queue_item.save(
            update_fields=[
                "file_hash",
                "extracted_batch_number",
                "matched_product",
                "doc_type",
                "matched_batch",
                "status",
                "failure_reason",
                "updated_at",
            ]
        )
        raise
    except Exception as exc:
        queue_item.status = BatchUploadQueue.Status.ERROR
        queue_item.failure_reason = str(exc)
        queue_item.save(
            update_fields=[
                "file_hash",
                "extracted_batch_number",
                "matched_product",
                "doc_type",
                "matched_batch",
                "status",
                "failure_reason",
                "updated_at",
            ]
        )
        raise


def enqueue_qcc_pdf(
    filename: str,
    payload: bytes,
    *,
    created_by=None,
) -> tuple[BatchUploadQueue, bool]:
    """
    Save an incoming QCC PDF to BatchUploadQueue (default doc_type='QCC').
    If an active/processed queue row already has the same SHA-256 hash, record a
    FAILED queue row with a descriptive failure_reason for tracking.
    Returns (queue_item, is_duplicate).
    """
    safe_name = Path(filename or "qcc_upload.pdf").name
    file_hash = compute_sha256_bytes(payload)
    qcc_doc_type = DocumentType.objects.filter(code="QCC").first()

    dup = find_existing_hash_match(file_hash)
    if dup is not None:
        batch_info = f" (Batch {dup.matched_batch.batch_number})" if dup.matched_batch else ""
        reason = (
            f"Duplicate file: identical PDF was already "
            f"{dup.get_status_display().lower()} as '{dup.filename}'{batch_info}."
        )
        item = BatchUploadQueue.objects.create(
            filename=safe_name[:255],
            file=ContentFile(payload, name=safe_name),
            file_hash=file_hash,
            status=BatchUploadQueue.Status.FAILED,
            extracted_batch_number=dup.extracted_batch_number,
            matched_product=dup.matched_product,
            doc_type=dup.doc_type or qcc_doc_type,
            matched_batch=dup.matched_batch,
            failure_reason=reason,
            created_by=created_by,
            updated_by=created_by,
        )
        return item, True

    item = BatchUploadQueue.objects.create(
        filename=safe_name[:255],
        file=ContentFile(payload, name=safe_name),
        file_hash=file_hash,
        doc_type=qcc_doc_type,
        status=BatchUploadQueue.Status.PENDING,
        created_by=created_by,
        updated_by=created_by,
    )
    return item, False


def process_pending_queue() -> tuple[int, int]:
    """Process all pending BatchUploadQueue rows and return (processed_count, failed_count)."""
    processed = 0
    failed = 0
    pending_items = BatchUploadQueue.objects.filter(
        status=BatchUploadQueue.Status.PENDING
    ).order_by("created_at")
    for item in pending_items:
        try:
            process_queue_item(item)
            processed += 1
        except Exception:
            failed += 1
    return processed, failed
