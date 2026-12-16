from django.contrib.auth.forms import AuthenticationForm, PasswordChangeForm


class BootstrapFields:
    """Use native Django form fields with Bootstrap presentation."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            field.widget.attrs["class"] = "form-control"


class LoginForm(BootstrapFields, AuthenticationForm):
    pass


class AccountPasswordForm(BootstrapFields, PasswordChangeForm):
    pass
