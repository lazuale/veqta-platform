import unicodedata

from django import forms


def normalized_identifier(value):
    return unicodedata.normalize("NFC", value.casefold())


class IdentifierField(forms.CharField):
    def __init__(self):
        super().__init__(
            label="Поисковые идентификаторы",
            required=False,
            max_length=250000,
            widget=forms.Textarea(attrs={"rows": 3, "placeholder": "Один номер на строку"}),
        )

    def clean(self, value):
        text = super().clean(value)
        values = list(dict.fromkeys(
            unicodedata.normalize("NFC", line.strip())
            for line in text.splitlines() if line.strip()
        ))
        if len(values) > 2000 or any(
            len(item) > 255 or len(normalized_identifier(item)) > 512 for item in values
        ):
            raise forms.ValidationError("До 2000 идентификаторов, не более 255 символов каждый.")
        return values
