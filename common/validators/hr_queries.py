from datetime import date

from rest_framework.exceptions import ValidationError


def validate_hr_query(params, *fields, statuses=None):
    """Validate supported filters before Django coerces raw query strings."""
    dates = {}
    for field in fields:
        raw = params.get(field)
        if not raw:
            continue
        try:
            if field in ("date", "start_date", "end_date"):
                dates[field] = date.fromisoformat(raw)
            elif field == "is_active":
                if raw.lower() not in ("true", "false"):
                    raise ValueError
            else:
                maximum = {"month": 12, "year": 9999}.get(field, 2**63 - 1)
                if not 1 <= int(raw) <= maximum:
                    raise ValueError
        except ValueError:
            raise ValidationError({field: "Invalid filter value."})
    if "start_date" in dates and "end_date" in dates and dates["start_date"] > dates["end_date"]:
        raise ValidationError({"end_date": "End date cannot precede start date."})
    if statuses and params.get("status") and params["status"] not in statuses:
        raise ValidationError({"status": "Invalid status."})
