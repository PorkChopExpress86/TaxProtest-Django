from django.apps import AppConfig


class HarrisConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "counties.harris"
    # The app moved from the top-level ``data`` package into ``counties.harris``.
    # The label is pinned so existing tables (``data_*``), migration history, and
    # content types keep working without a data migration.
    label = "data"
    verbose_name = "Harris County (HCAD)"

    def ready(self):
        # Models are importable only once the app registry is ready.
        from counties.common.county_registry import CountyRegistration, HistoryFolders, register
        from counties.harris.etl_pipeline.candidate import HarrisCandidatePort, source_roots
        from counties.harris.history_check import check_published_candidate
        from counties.harris.history_folders import history_roots, last_good_files

        register(
            CountyRegistration(
                slug="harris",
                port=HarrisCandidatePort(),
                writer_lock_key=742101,  # every running process must agree; never change
                warning_logger="etl_orchestrator",
                source_roots=source_roots,
                history_check=check_published_candidate,
                history_folders=HistoryFolders(history_roots, last_good_files),
            )
        )
