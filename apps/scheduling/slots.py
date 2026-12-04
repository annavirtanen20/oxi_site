"""Availability engine: which blocks of time a client can book for a service.

A booking is a block [start, end): at least `service.min_duration` long, growing in
`service.duration_step`, starting on the step grid of the day (e.g. every full hour).
Several bookings a day are fine as long as they (plus the service's buffers) don't
overlap. Blocks may run past midnight when the policy allows it and the working
hours of both days join at midnight.

All arithmetic is done on aware datetimes in UTC, so DST changes never shift or
duplicate hours. Results are returned in the business time zone (settings.TIME_ZONE).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from django.conf import settings
from django.db.backends.postgresql.psycopg_any import DateTimeTZRange
from django.utils import timezone

from apps.catalog.models import Service

from .models import BookingPolicy, TimeOff, WorkingHours

# Without a max_duration, offer end times up to this long after the start
# (a working day; set max_duration on the service to allow longer blocks).
DEFAULT_MAX_BLOCK = timedelta(hours=12)


def business_tz() -> ZoneInfo:
    return ZoneInfo(settings.TIME_ZONE)


def local_midnight(day: date) -> datetime:
    """00:00 Malta time on `day`, as an aware UTC datetime."""
    return datetime.combine(day, time(0), tzinfo=business_tz()).astimezone(UTC)


@dataclass(frozen=True)
class Interval:
    start: datetime
    end: datetime

    def overlaps(self, other: Interval) -> bool:
        return self.start < other.end and other.start < self.end

    def contains(self, other: Interval) -> bool:
        return self.start <= other.start and other.end <= self.end


# --- interval helpers -----------------------------------------------------------


def _merge(intervals: list[Interval]) -> list[Interval]:
    """Join overlapping or touching intervals."""
    merged: list[Interval] = []
    for iv in sorted(intervals, key=lambda i: i.start):
        if merged and iv.start <= merged[-1].end:
            last = merged[-1]
            merged[-1] = Interval(last.start, max(last.end, iv.end))
        else:
            merged.append(iv)
    return merged


def _subtract(intervals: list[Interval], holes: list[Interval]) -> list[Interval]:
    result = intervals
    for hole in holes:
        nxt = []
        for iv in result:
            if not iv.overlaps(hole):
                nxt.append(iv)
                continue
            if iv.start < hole.start:
                nxt.append(Interval(iv.start, hole.start))
            if hole.end < iv.end:
                nxt.append(Interval(hole.end, iv.end))
        result = nxt
    return result


def _clip(intervals: list[Interval], lo: datetime, hi: datetime) -> list[Interval]:
    out = []
    for iv in intervals:
        s, e = max(iv.start, lo), min(iv.end, hi)
        if s < e:
            out.append(Interval(s, e))
    return out


def _split_at_midnights(intervals: list[Interval]) -> list[Interval]:
    """Cut intervals at local midnights, so no block can run into the next day."""
    tz = business_tz()
    out = []
    for iv in intervals:
        start = iv.start
        while True:
            next_midnight = local_midnight(start.astimezone(tz).date() + timedelta(days=1))
            if next_midnight >= iv.end:
                out.append(Interval(start, iv.end))
                break
            out.append(Interval(start, next_midnight))
            start = next_midnight
    return out


# --- what is open and what is taken ------------------------------------------------


def working_windows(first: date, last: date) -> list[Interval]:
    """Working hours from `first` to `last` (inclusive), merged where they touch.

    An end of 00:00 means midnight at the end of that day, so Friday 18:00–00:00
    and Saturday 00:00–03:00 become one window Friday 18:00 → Saturday 03:00.
    """
    by_weekday: dict[int, list[WorkingHours]] = {}
    for wh in WorkingHours.objects.all():
        by_weekday.setdefault(wh.weekday, []).append(wh)
    tz = business_tz()
    windows = []
    day = first
    while day <= last:
        for wh in by_weekday.get(day.weekday(), []):
            start = datetime.combine(day, wh.start, tzinfo=tz).astimezone(UTC)
            end_day = day + timedelta(days=1) if wh.ends_at_midnight else day
            end = datetime.combine(end_day, wh.end, tzinfo=tz).astimezone(UTC)
            windows.append(Interval(start, end))
        day += timedelta(days=1)
    return _merge(windows)


def busy_intervals(span: Interval, exclude_booking_id: int | None = None) -> list[Interval]:
    """Everything that blocks time inside `span`: active bookings (with their
    buffers, as stored in blocked_period) and time off."""
    from apps.bookings.models import Booking  # avoid import cycle

    bookings = Booking.objects.filter(
        status__in=Booking.ACTIVE_STATUSES,
        blocked_period__overlap=DateTimeTZRange(span.start, span.end, "[)"),
    )
    if exclude_booking_id is not None:
        bookings = bookings.exclude(pk=exclude_booking_id)
    busy = [
        Interval(b.blocked_period.lower, b.blocked_period.upper)
        for b in bookings.only("blocked_period")
    ]
    busy += [
        Interval(t.start, t.end)
        for t in TimeOff.objects.filter(start__lt=span.end, end__gt=span.start)
    ]
    return busy


def free_intervals(
    service: Service,
    span: Interval,
    *,
    now: datetime | None = None,
    policy: BookingPolicy | None = None,
    exclude_booking_id: int | None = None,
    apply_notice: bool = True,
) -> list[Interval]:
    """Stretches inside `span` where this service's block (the client's own time,
    without buffers) may lie. `apply_notice=False` skips the min-notice/horizon cut."""
    now = now or timezone.now()
    policy = policy or BookingPolicy.get()
    tz = business_tz()

    if service.respects_working_hours:
        first = span.start.astimezone(tz).date() - timedelta(days=1)
        last = span.end.astimezone(tz).date()
        base = working_windows(first, last)
    else:
        base = [span]

    if apply_notice:
        lo, hi = max(span.start, now + policy.min_notice), min(span.end, now + policy.horizon)
    else:
        lo, hi = span.start, span.end
    base = _clip(base, lo, hi)

    # A new block [s, e) blocks [s - before, e + after); it overlaps existing busy
    # [B.s, B.e) iff s < B.e + before and e > B.s - after, so the forbidden zone is
    # [B.s - after, B.e + before). That zone overlaps `span` iff
    # B.e > span.start - before and B.s < span.end + after.
    look = Interval(
        span.start - service.buffer_before,
        span.end + service.buffer_after,
    )
    holes = [
        Interval(b.start - service.buffer_after, b.end + service.buffer_before)
        for b in busy_intervals(look, exclude_booking_id)
    ]
    free = _subtract(base, holes)
    if not policy.allow_overnight:
        free = _split_at_midnights(free)
    return free


# --- what the booking wizard offers ------------------------------------------------


def _max_block(service: Service) -> timedelta:
    return service.max_duration or DEFAULT_MAX_BLOCK


def _starts_for_day(
    free: list[Interval], service: Service, day_start: datetime, day_end: datetime
) -> list[datetime]:
    step, tz = service.duration_step, business_tz()
    starts = []
    for iv in free:
        if iv.end <= day_start:
            continue
        if iv.start >= day_end:
            break
        iv_start = max(iv.start, day_start)
        offset = (iv_start - day_start) % step
        s = iv_start if not offset else iv_start + (step - offset)
        while s < day_end and s + service.min_duration <= iv.end:
            starts.append(s.astimezone(tz))
            s += step
    return starts


def _timeline_for_day(
    free: list[Interval], service: Service, day_start: datetime, day_end: datetime
) -> list[dict]:
    """Build hourly cells for `day`, marking free only hours reachable by a valid block."""
    step = service.duration_step
    max_block = _max_block(service)
    bookable: list[Interval] = []
    for iv in free:
        if iv.end <= day_start:
            continue
        if iv.start >= day_end:
            break
        iv_start = max(iv.start, day_start)
        offset = (iv_start - day_start) % step
        first_s = iv_start if not offset else iv_start + (step - offset)
        if first_s >= day_end or first_s + service.min_duration > iv.end:
            continue
        latest_allowed = min(day_end - timedelta(microseconds=1), iv.end - service.min_duration)
        steps_after = (latest_allowed - first_s) // step
        last_s = first_s + steps_after * step
        cover_end = min(iv.end, last_s + max_block, day_end)
        if first_s < cover_end:
            bookable.append(Interval(first_s, cover_end))

    tz = business_tz()
    hours = []
    h = day_start
    while h < day_end:
        cell = Interval(h, h + timedelta(hours=1))
        hours.append({"start": h.astimezone(tz), "free": any(iv.contains(cell) for iv in bookable)})
        h += timedelta(hours=1)
    return hours


def day_availability(
    service: Service, day: date, *, now: datetime | None = None
) -> tuple[list[dict], list[datetime]]:
    """Both the 24-hour strip and valid start times for `day` from a single DB fetch."""
    day_start = local_midnight(day)
    day_end = local_midnight(day + timedelta(days=1))
    if not service.is_active:
        return _timeline_for_day([], service, day_start, day_end), []
    free = free_intervals(service, Interval(day_start, day_end + _max_block(service)), now=now)
    return (
        _timeline_for_day(free, service, day_start, day_end),
        _starts_for_day(free, service, day_start, day_end),
    )


def available_starts(service: Service, day: date, *, now: datetime | None = None) -> list[datetime]:
    """Start times on `day` (Malta time) where at least a minimum block fits."""
    if not service.is_active:
        return []
    day_start = local_midnight(day)
    day_end = local_midnight(day + timedelta(days=1))
    free = free_intervals(service, Interval(day_start, day_end + _max_block(service)), now=now)
    return _starts_for_day(free, service, day_start, day_end)


def available_ends(
    service: Service,
    start: datetime,
    *,
    now: datetime | None = None,
    exclude_booking_id: int | None = None,
) -> list[datetime]:
    """Possible end times for a block starting at `start`, shortest first."""
    start = start.astimezone(UTC)
    span = Interval(start, start + _max_block(service))
    free = free_intervals(service, span, now=now, exclude_booking_id=exclude_booking_id)
    room = next((iv for iv in free if iv.start <= start < iv.end), None)
    if room is None:
        return []
    tz = business_tz()
    ends = []
    end = start + service.min_duration
    while end <= room.end and end - start <= _max_block(service):
        ends.append(end.astimezone(tz))
        end += service.duration_step
    return ends


def availability_problem(
    service: Service,
    start: datetime,
    end: datetime,
    *,
    now: datetime | None = None,
    exclude_booking_id: int | None = None,
    policy: BookingPolicy | None = None,
) -> str | None:
    """Why the block [start, end) can't be booked for `service`, or None if it can."""
    if timezone.is_naive(start) or timezone.is_naive(end):
        raise ValueError("start and end must be timezone-aware")
    now = now or timezone.now()
    policy = policy or BookingPolicy.get()
    tz = business_tz()
    start, end = start.astimezone(UTC), end.astimezone(UTC)
    block = Interval(start, end)

    if not service.is_active:
        return "This service is not available for booking."
    if end <= start:
        return "The end must be after the start."
    if not service.allowed_duration(end - start):
        return f"Please choose at least {service.min_duration_label}, in whole steps" + (
            f", up to {service.max_duration.total_seconds() / 3600:g} h."
            if service.max_duration
            else "."
        )
    day_start = local_midnight(start.astimezone(tz).date())
    if (start - day_start) % service.duration_step:
        return "Please start on the hour grid shown."
    if start < now + policy.min_notice:
        return "This time is too soon to book."
    if end > now + policy.horizon:
        return "This date is too far in the future."
    next_midnight = local_midnight(start.astimezone(tz).date() + timedelta(days=1))
    if not policy.allow_overnight and end > next_midnight:
        return "Bookings can't continue past midnight."
    if service.respects_working_hours:
        windows = working_windows(
            start.astimezone(tz).date() - timedelta(days=1), end.astimezone(tz).date()
        )
        if not any(w.contains(block) for w in windows):
            return "This time is outside working hours."
    free = free_intervals(
        service,
        Interval(start, end),
        now=now,
        policy=policy,
        exclude_booking_id=exclude_booking_id,
        apply_notice=False,  # checked above with clearer messages
    )
    if not any(iv.contains(block) for iv in free):
        return "This time is already taken."
    return None


def is_available(service: Service, start: datetime, end: datetime, **kwargs) -> bool:
    return availability_problem(service, start, end, **kwargs) is None


def day_timeline(service: Service, day: date, *, now: datetime | None = None) -> list[dict]:
    """One entry per hour of `day` for the visual strip in the wizard:
    {'start': local datetime, 'free': bool}. Why an hour is unavailable is not shown."""
    timeline, _ = day_availability(service, day, now=now)
    return timeline


def available_days(
    service: Service, first: date, last: date, *, now: datetime | None = None
) -> list[date]:
    """Days in [first, last] with at least one possible start (for the month view)."""
    if not service.is_active or first > last:
        return []
    full_span = Interval(
        local_midnight(first),
        local_midnight(last + timedelta(days=1)) + _max_block(service),
    )
    free = free_intervals(service, full_span, now=now)
    days = []
    day = first
    while day <= last:
        day_start = local_midnight(day)
        day_end = local_midnight(day + timedelta(days=1))
        if _starts_for_day(free, service, day_start, day_end):
            days.append(day)
        day += timedelta(days=1)
    return days


def upcoming_free_days(
    *, count: int = 3, search_days: int = 31, now: datetime | None = None
) -> list[dict]:
    """The next `count` days with free working time, for the "Next free dates" card.

    Free time is working hours minus bookings (with their buffers) and time off,
    after the minimum notice and within the horizon. Only stretches long enough for
    the shortest active service count. Each day: {'day': date, 'ranges': [(start,
    end), ...] in Malta time, 'hours': float, 'all_day': bool}.
    """
    shortest = (
        Service.objects.filter(is_active=True)
        .order_by("min_duration")
        .values_list("min_duration", flat=True)
        .first()
    )
    if shortest is None:
        return []
    now = now or timezone.now()
    policy = BookingPolicy.get()
    tz = business_tz()
    lo, hi = now + policy.min_notice, now + policy.horizon
    first = now.astimezone(tz).date()
    last = first + timedelta(days=search_days - 1)

    # Load working hours and busy time for the whole period once, then work per day
    # in memory: a constant handful of queries however many days we have to look at.
    period = Interval(local_midnight(first), local_midnight(last + timedelta(days=1)))
    all_windows = working_windows(first - timedelta(days=1), last)
    all_busy = busy_intervals(period)

    days = []
    for offset in range(search_days):
        day = first + timedelta(days=offset)
        day_start, day_end = local_midnight(day), local_midnight(day + timedelta(days=1))
        if day_start >= hi:
            break
        span = Interval(day_start, day_end)
        windows = _clip(all_windows, max(day_start, lo), min(day_end, hi))
        busy = [b for b in all_busy if b.overlaps(span)]
        free = [iv for iv in _subtract(windows, busy) if iv.end - iv.start >= shortest]
        if not free:
            continue
        total = sum((iv.end - iv.start for iv in free), timedelta())
        days.append(
            {
                "day": day,
                "ranges": [(iv.start.astimezone(tz), iv.end.astimezone(tz)) for iv in free],
                "hours": total.total_seconds() / 3600,
                "all_day": len(free) == 1 and free[0] == span,
            }
        )
        if len(days) == count:
            break
    return days
