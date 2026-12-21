from django.core.management.base import BaseCommand
from django.utils import timezone
from django_q.models import Schedule


class Command(BaseCommand):
    help = "Idempotently seed default Django Q2 schedules for QCC email polling and log pruning."

    def handle(self, *args, **options):
        qcc_sched, qcc_created = Schedule.objects.get_or_create(
            func="portal.tasks.run_fetch_qcc_emails",
            defaults={
                "name": "QCC Email Poller (Every 5 min)",
                "schedule_type": Schedule.MINUTES,
                "minutes": 5,
                "repeats": -1,
                "next_run": timezone.now(),
            },
        )
        self.stdout.write(
            f"Schedule {'Created' if qcc_created else 'Exists'}: {qcc_sched.name or qcc_sched.func}"
        )

        prune_sched, prune_created = Schedule.objects.get_or_create(
            func="portal.tasks.run_prune_task_history",
            defaults={
                "name": "Prune Old Successful Job Logs",
                "schedule_type": Schedule.DAILY,
                "kwargs": "{'days': 30}",
                "repeats": -1,
                "next_run": timezone.now().replace(hour=2, minute=0, second=0, microsecond=0),
            },
        )
        self.stdout.write(
            f"Schedule {'Created' if prune_created else 'Exists'}: {prune_sched.name or prune_sched.func}"
        )
