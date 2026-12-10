from django.core.management.base import BaseCommand

from portal.qcc_processor import (
    extract_non_empty_lines,
    parse_with_templates,
    process_pending_queue,
)


class Command(BaseCommand):
    help = "Validate pending BatchUploadQueue PDFs against XML templates and publish released Batches."

    def add_arguments(self, parser):
        parser.add_argument(
            "--show-lines",
            type=str,
            help="Print 1-based non-empty pdfplumber lines for a PDF (for authoring XML templates).",
        )
        parser.add_argument(
            "--test-pdf",
            type=str,
            help="Dry-run XML template parsing against a single PDF without writing to DB.",
        )

    def handle(self, *args, **options):
        if options["show_lines"]:
            lines, _ = extract_non_empty_lines(options["show_lines"])
            for idx, line in enumerate(lines, start=1):
                self.stdout.write(f"{idx} {line}")
            return

        if options["test_pdf"]:
            parsed = parse_with_templates(options["test_pdf"])
            self.stdout.write(self.style.SUCCESS(str(parsed)))
            return

        processed, failed = process_pending_queue()
        self.stdout.write(
            self.style.SUCCESS(f"Queue processing complete: {processed} processed, {failed} failed.")
        )
