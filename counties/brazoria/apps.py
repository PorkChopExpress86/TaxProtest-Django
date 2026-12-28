from django.apps import AppConfig


class BrazoriaConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "counties.brazoria"
    label = "brazoria_cad"
    verbose_name = "Brazoria County (BCAD)"

    def ready(self):
        # Models are importable only once the app registry is ready.
        from counties.brazoria.candidate import BrazoriaCandidatePort, source_roots
        from counties.common.county_registry import CountyRegistration, register

        register(
            CountyRegistration(
                slug="brazoria",
                port=BrazoriaCandidatePort(),
                writer_lock_key=742103,  # every running process must agree; never change
                warning_logger="brazoria_cad",
                source_roots=source_roots,
            )
        )
