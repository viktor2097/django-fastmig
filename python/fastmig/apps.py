from django.apps import AppConfig


class FastmigConfig(AppConfig):
    name = "fastmig"
    label = "fastmig"

    def ready(self):
        from . import install

        install()
