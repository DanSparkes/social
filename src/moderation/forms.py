"""Forms for the user-facing moderation report intake endpoint."""

from __future__ import annotations

from django import forms
from moderation.models import Report

REPORT_DETAILS_MAX_LENGTH = 2000
REPORT_TARGET_CHOICES: tuple[tuple[str, str], ...] = (
    ("forum.post", "Forum post"),
    ("forum.thread", "Forum thread"),
    ("identity.user", "User profile"),
)


class ReportForm(forms.Form):
    """Validate and normalize a user-submitted report request."""

    content_type = forms.ChoiceField(choices=REPORT_TARGET_CHOICES)
    object_id = forms.IntegerField(min_value=1)
    reason_code = forms.ChoiceField(choices=Report.ReasonCode.choices)
    details = forms.CharField(
        required=False,
        max_length=REPORT_DETAILS_MAX_LENGTH,
        widget=forms.Textarea(attrs={"rows": 3}),
    )
