import re
import unicodedata
from itertools import product

from django import forms


def normalized_identifier(value):
    return unicodedata.normalize("NFC", value.casefold())


def identifier_condition(model, parent, values, field="normalized"):
    return {"pk__in": model.objects.filter(**{f"{field}__in": values}).values(f"{parent}_id")}


def plate_variants(value):
    """Only standard passenger-vehicle plates get Cyrillic/Latin spelling candidates."""
    latin, cyrillic = "abekmhopctyx", "авекмнорстух"
    plate = re.fullmatch(
        r"([abekmhopctyx])\s*(\d{3})\s*([abekmhopctyx]{2})\s*(\d{2,3})",
        value.translate(str.maketrans(cyrillic, latin)),
        flags=re.ASCII,
    )
    if not plate:
        return ()
    first, number, following, region = plate.groups()
    to_cyrillic = str.maketrans(latin, cyrillic)
    return sorted(
        {
            spelling
            for a, b, c in product(
                *[(char, char.translate(to_cyrillic)) for char in first + following]
            )
            for spelling in (
                f"{a}{number}{b}{c}{region}",
                f"{a}{number}{b}{c} {region}",
                f"{a} {number} {b}{c} {region}",
            )
            if spelling != value
        }
    )


class IdentifierField(forms.CharField):
    def __init__(self, *, max_length=250000):
        super().__init__(
            label="Поисковые идентификаторы",
            required=False,
            max_length=max_length,
            widget=forms.Textarea(attrs={"rows": 3, "placeholder": "Один номер на строку"}),
        )

    def clean(self, value):
        text = super().clean(value)
        values = list(
            dict.fromkeys(
                unicodedata.normalize("NFC", line.strip())
                for line in text.splitlines()
                if line.strip()
            )
        )
        if len(values) > 2000 or any(
            len(item) > 255 or len(normalized_identifier(item)) > 512 for item in values
        ):
            raise forms.ValidationError("До 2000 идентификаторов, не более 255 символов каждый.")
        return values
