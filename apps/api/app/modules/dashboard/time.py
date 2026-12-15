from datetime import timedelta, timezone

# The library UI uses Beijing calendar days, independent of the server's timezone.
REPORT_TZ = timezone(timedelta(hours=8))
