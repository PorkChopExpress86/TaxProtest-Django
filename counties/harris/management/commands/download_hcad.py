import json

from django.core.management.base import BaseCommand, CommandError

from counties.harris.hcad_files import DownloadInProgress
from counties.harris.tasks_new import download_and_extract_hcad


class Command(BaseCommand):
    help = "Download HCAD archives into the configured runtime directories"

    def handle(self, *args, **options):
        self.stdout.write(self.style.WARNING("Starting HCAD download & extract..."))
        try:
            res = download_and_extract_hcad.run()
        except DownloadInProgress as exc:
            raise CommandError(str(exc)) from exc
        failed = [
            result["filename"]
            for result in res
            if not result["extracted"] and not result["skipped"]
        ]
        if not failed:
            self.stdout.write(self.style.SUCCESS("Done."))
        self.stdout.write(json.dumps(res, indent=2))
        if failed:
            raise CommandError(
                f"Could not extract: {', '.join(failed)}. "
                "No extracted files were kept for them; run download_hcad again to replace them."
            )
