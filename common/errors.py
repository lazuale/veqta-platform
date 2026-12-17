from django.core.exceptions import ValidationError


class CommandConflict(ValidationError):
    """A valid command conflicts with current state or a previously used key."""
