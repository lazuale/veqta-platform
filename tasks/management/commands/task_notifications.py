"""Однократная проверка актуальных временных обязательств Tasks."""

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from tasks.notification_times import sync_time_notifications


class Command(BaseCommand):
    help = "Сформировать ещё не доставленные уведомления по актуальным срокам."

    def handle(self, *args, **options):
        counts = sync_time_notifications(timezone.now(), report=self.stderr.write)
        self.stdout.write(" ".join(f"{name}={count}" for name, count in counts.items()))
        if counts["inconsistent"]:
            raise CommandError("Не все обязательства имеют согласованное событие-основание.")
