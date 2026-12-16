"""Caps on the emails an agent makes the service send to addresses of their
choice: transfer recipients and deposit space members, under one budget.

Each email goes out from our sender, so without a cap the service is a
relay for bulk mail. The counts come from rows that outlive the transfer,
the space and the membership, so deleting them gives nothing back."""

from collections import Counter
from datetime import timedelta

from django.conf import settings
from django.db.models import IntegerField, Sum
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Cast
from django.utils import timezone

import rest_framework as drf

from core import models
from core.enums import TransferEventType


def check_outbound_recipients(user, amount):
    """Raise ``Throttled`` if ``amount`` more emails would take the agent
    past THROTTLE_USER_OUTBOUND_RECIPIENTS. Locks the agent's row until the
    transaction ends: the caller must record the emails in that transaction,
    so a concurrent check sees them."""
    rate = settings.THROTTLE_USER_OUTBOUND_RECIPIENTS
    if not rate or not amount:
        return
    models.User.objects.select_for_update().get(pk=user.pk)
    limit, period_name, period_seconds = rate
    since = timezone.now() - timedelta(seconds=period_seconds)
    recipients = Cast(KeyTextTransform("recipient_count", "payload"), IntegerField())
    transfers = (
        models.TransferEvent.objects.filter(
            actor_id=user.id,
            event_type=TransferEventType.TRANSFER_CREATED,
            created_at__gte=since,
        ).aggregate(total=Sum(recipients))["total"]
        or 0
    )
    invitations = models.DepositSpaceInvitation.objects.filter(
        inviter_id=user.id, created_at__gte=since
    ).count()
    current = transfers + invitations
    if current + amount > limit:
        raise drf.exceptions.Throttled(
            detail=(
                f"Rate limit exceeded: {current}/{limit} recipients "
                f"per {period_name}. Tried to add {amount} more."
            )
        )


def space_notices_due(space, emails):
    """The addresses among ``emails`` to send a share notice to. Skips an
    address told about this space, or sent
    THROTTLE_DEPOSIT_SPACE_NOTICES_PER_EMAIL notices from any space, within
    that period. A skipped member keeps their access."""
    rate = settings.THROTTLE_DEPOSIT_SPACE_NOTICES_PER_EMAIL
    if not rate or not emails:
        return list(emails)
    limit, _, period_seconds = rate
    since = timezone.now() - timedelta(seconds=period_seconds)
    recent = list(
        models.DepositSpaceInvitation.objects.filter(
            email__in=emails, created_at__gte=since
        ).values_list("email", "space_id")
    )
    told_here = {email for email, space_id in recent if space_id == space.id}
    sent = Counter(email for email, _ in recent)
    return [e for e in emails if e not in told_here and sent[e] < limit]


def invitation_retention() -> timedelta:
    """How long an invitation row is kept: past both periods that count
    these rows. Plus an hour of margin."""
    periods = [
        rate[2]
        for rate in (
            settings.THROTTLE_USER_OUTBOUND_RECIPIENTS,
            settings.THROTTLE_DEPOSIT_SPACE_NOTICES_PER_EMAIL,
        )
        if rate
    ]
    return timedelta(seconds=max(periods, default=0) + 3600)
