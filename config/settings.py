from .base import *
from .base import database_settings

VEQTA_MIGRATION = False
DATABASES = {"default": database_settings()}
