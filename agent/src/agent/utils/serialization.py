import datetime


def json_serial(obj):
    """JSON serializer for values json can't write: dates as ISO strings, anything else from Trino
    (Decimal, time, bytes, ...) as its string form, so a result row never breaks serialization."""
    if isinstance(obj, (datetime.datetime, datetime.date, datetime.time)):
        return obj.isoformat()
    return str(obj)
