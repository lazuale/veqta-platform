from django import forms
from django.contrib.auth.forms import AuthenticationForm, PasswordChangeForm


class BootstrapFields:
    """Use native Django form fields with Bootstrap presentation."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            widget = field.widget
            if widget.is_hidden:
                continue
            if isinstance(widget, forms.CheckboxInput):
                widget.attrs["class"] = "form-check-input"
            elif isinstance(widget, forms.Select):
                widget.attrs["class"] = "form-select"
            else:
                widget.attrs["class"] = "form-control"


class LoginForm(BootstrapFields, AuthenticationForm):
    pass


class AccountPasswordForm(BootstrapFields, PasswordChangeForm):
    pass
