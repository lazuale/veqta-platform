import os

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.core.wsgi import get_wsgi_application

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
if settings.VEQTA_MIGRATION:
    raise ImproperlyConfigured("WSGI requires the runtime database role.")
application = get_wsgi_application()
