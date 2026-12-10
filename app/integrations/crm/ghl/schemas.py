"""GoHighLevel's own payloads: the workflow webhook it sends us, and the bodies we send it."""
import re
from datetime import date, time
from typing import Annotated, Literal, Optional

from pydantic import AwareDatetime, BaseModel, EmailStr, StringConstraints, field_validator, model_validator

Datestr = Annotated[str, StringConstraints(pattern=r"^\d{4}-\d{2}-\d{2}$")]


def _valid_times(day, start, end):
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
        raise ValueError("Date must use YYYY-MM-DD")
    date.fromisoformat(day)
    for value in (start, end):
        if not re.fullmatch(r"\d{2}:\d{2}(:\d{2})?", value):
            raise ValueError("Appointment time must use HH:MM or HH:MM:SS")
    a, b = time.fromisoformat(start), time.fromisoformat(end)
    seconds = (b.hour-a.hour)*3600 + (b.minute-a.minute)*60 + b.second-a.second
    if seconds <= 0 or seconds > 32400 or seconds % 300:
        raise ValueError("Appointment duration must be positive, five-minute aligned and at most nine hours")


class Webhook_requests(BaseModel):
    event_id : str
    contact_id : str 
    commslog: str
    status : str
    Date : str 
    start_time : str
    end_time: str   
    first_name: str 
    last_name : str 
    BirthDate: str 
    Gender: str 
    Notes: Optional[str] = None 
    pop_up: Optional[str] = None 
    calendar_id : str
    # Optional (owner, 2026-12-07): many clinics use no notes, not every patient has an email, and
    # marketing may pick no dentist, so OpenDental uses the patient's own or the office's default.
    Note : Optional[str] = None
    WirelessPhone:str
    Email: Optional[EmailStr] = None
    PriProv: Optional[str] = None

    @field_validator("Email", "PriProv", mode="before")
    @classmethod
    def blank_is_none(cls, value):
        """GoHighLevel sends an empty contact field as "": that is no email, and no dentist."""
        return None if isinstance(value, str) and not value.strip() else value

    @model_validator(mode="after")
    def valid_event(self):
        for name in ("event_id", "contact_id", "calendar_id", "status", "first_name", "last_name"):
            if not getattr(self, name).strip() or len(getattr(self, name)) > 255:
                raise ValueError(f"{name} must be nonempty and at most 255 characters")
        _valid_times(self.Date, self.start_time, self.end_time)
        date.fromisoformat(self.BirthDate)
        return self


class create_contact_ghl(BaseModel):
    firstName: str
    lastName:str
    # Optional: a patient the front desk books in the dental system may have no email or birth date there.
    email: Optional[EmailStr] = None
    phone:str
    dateOfBirth: Optional[Datestr] = None


class _AppointmentTimes(BaseModel):
    """An appointment's start and end as exact moments, each with its offset
    (2026-12-01T08:00:00+01:00, made by clinic_time.clinic_moment). GoHighLevel shows them on
    the location's clock; a time without an offset could be read as UTC and shown an hour or
    more away, so one is refused."""
    startTime: AwareDatetime
    endTime: AwareDatetime

    @model_validator(mode="after")
    def ends_after_it_starts(self):
        if self.endTime <= self.startTime:
            raise ValueError("endTime must be after startTime")
        return self


class create_appointment_ghl(_AppointmentTimes):
    calendarId: str
    locationId: str
    contactId : str
    ignoreFreeSlotValidation : Literal[True]
    # None: no host is sent, and GoHighLevel assigns the calendar's own (owner's default, 2026-12-08).
    assignedUserId : Optional[str] = None
    appointmentStatus : str
    toNotify: bool = True  # False: GoHighLevel's automations (reminders, confirmations) do not run for it


class update_appointment_ghl(_AppointmentTimes):
    # No locationId or contactId: GoHighLevel's edit does not list them (the appointment,
    # named in the URL, has them already), and a field it does not list may be refused.
    calendarId: str
    ignoreFreeSlotValidation : Literal[True]
    assignedUserId : Optional[str] = None
    # Always sent: GoHighLevel resets the status of an appointment whose time is sent without one.
    appointmentStatus : str
    toNotify: bool = True
