import json

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from counties.harris.etl_pipeline.download import DownloadError
from counties.harris.hcad_files import DownloadInProgress
from counties.harris.tasks_new import download_and_extract_hcad


class Command(BaseCommand):
    help = "Download HCAD archives into the configured runtime directories"

    def handle(self, *args, **options):
        self.stdout.write(self.style.WARNING("Starting HCAD download & extract..."))
        try:
            res = download_and_extract_hcad.run()
        except (DownloadInProgress, DownloadError) as exc:
            raise CommandError(str(exc)) from exc
        failed = [result for result in res if not result["extracted"] and not result["skipped"]]
        if not failed:
            self.stdout.write(self.style.SUCCESS("Done."))
        self.stdout.write(json.dumps(res, indent=2))
        if failed:
            raise CommandError(self._failures(failed))

    def _failures(self, failed: list[dict]) -> str:
        # Only a downloaded archive has a url.
        not_downloaded = [result["filename"] for result in failed if result["url"] is None]
        not_extracted = [result["filename"] for result in failed if result["url"] is not None]
        sentences = []
        if not_downloaded:
            sentences.append(
                f"Could not download: {', '.join(not_downloaded)}. "
                "Any files of an earlier download are kept, and an import would use those. "
                "Run download_hcad again to replace them."
            )
        if not_extracted:
            # A zip with the size and the date of HCAD's is not downloaded again, damaged or not.
            sentences.append(
                f"Could not extract: {', '.join(not_extracted)}. "
                "No extracted files were kept for them. "
                f"Move their zips out of {settings.HCAD_DOWNLOAD_DIR} and run download_hcad again."
            )
        return " ".join(sentences)
