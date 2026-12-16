from .base import *
from .base import database_settings

VEQTA_MIGRATION = True
DATABASES = {"default": database_settings(migration=True)}
