"""Актуальные полномочия Django Auth для прикладных команд."""

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied


def active_actor(actor, *permissions):
    if not actor.is_authenticated:
        raise PermissionDenied
    current = get_user_model().objects.filter(pk=actor.pk, is_active=True).first()
    if current is None or not current.has_perms(permissions):
        raise PermissionDenied
    return current
