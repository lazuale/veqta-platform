from django.db.models import OuterRef, Subquery

from .models import ContactKind, RequestEntry


def requests_with_sent(queryset):
    sent = RequestEntry.objects.filter(request_id=OuterRef("pk"), kind=ContactKind.SENT).order_by()
    return queryset.annotate(sent_on=Subquery(sent.values("occurred_on")[:1]))
