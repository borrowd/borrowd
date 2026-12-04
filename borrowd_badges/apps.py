from django.apps import AppConfig


class BorrowdBadgesConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "borrowd_badges"
    verbose_name = "Borrow'd Badges"

    def ready(self) -> None:
        from . import signals  # noqa: F401 -- registers signal receivers
