"""OpenDental's way of writing times: "YYYY-MM-DD HH:MM:SS" and a 5-minute "Pattern" (one X per slot)."""
from datetime import datetime, timedelta
from typing import Any


fmt = "%Y-%m-%d %H:%M:%S"


def pattern_for(start: datetime, end: datetime) -> str:
    """OpenDental's Pattern for a booking: one "X" per 5 minutes."""
    return "X" * int((end - start).total_seconds() // 300)


def opendental_pattern_time_build(date_str: str, start_time: str, end_time: str,
                                  clinic_timezone: str) -> tuple[datetime, datetime, str]:
    """The core's booking window plus OpenDental's Pattern for it (kept for existing callers)."""
    from app.services.booking_rules import appointment_window
    start_dt, end_dt = appointment_window(date_str, start_time, end_time, clinic_timezone)
    return start_dt, end_dt, pattern_for(start_dt, end_dt)


def get_pattern_from_od(start_time_str: str, pattern: str) -> datetime:
    starttime = datetime.strptime(start_time_str.strip(), fmt)
    duration_minutes = len(pattern) * 5
    endtime = starttime + timedelta(minutes = duration_minutes)
    return endtime    


def check_time_slot(
    existing_appt: list[dict[str, Any]],
    new_start_time: datetime,
    new_end_time: datetime,
    exclude_apt_num: int | None = None,
) -> bool:
    for appt in existing_appt:
        if exclude_apt_num is not None and str(appt.get("AptNum")) == str(exclude_apt_num):
            continue
        starttime = datetime.strptime(appt["AptDateTime"].strip(), fmt)
        endtime = get_pattern_from_od(start_time_str= appt["AptDateTime"], pattern = appt["Pattern"])

        if (new_start_time < endtime) and (new_end_time > starttime):
            return False 
    return True
