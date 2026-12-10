from django.contrib.auth.forms import AuthenticationForm, PasswordChangeForm


class PlatformAuthenticationForm(AuthenticationForm):
    """Поля входа используют штатные Bootstrap-классы."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["username"].widget.attrs.update(
            {
                "class": "form-control py-2 border-2",
                "autocomplete": "username",
                "autofocus": True,
            }
        )
        self.fields["password"].widget.attrs.update(
            {
                "class": "form-control py-2 border-2",
                "autocomplete": "current-password",
            }
        )


class PlatformPasswordChangeForm(PasswordChangeForm):
    """Поля смены пароля используют штатные Bootstrap-классы."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for name in ("old_password", "new_password1", "new_password2"):
            self.fields[name].widget.attrs["class"] = "form-control py-2 border-2"
        self.fields["old_password"].widget.attrs["autocomplete"] = "current-password"
        self.fields["new_password1"].widget.attrs["autocomplete"] = "new-password"
        self.fields["new_password2"].widget.attrs["autocomplete"] = "new-password"
