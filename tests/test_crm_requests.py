"""What we send the CRM: the field names it reads, and times that keep the clinic's clock.

OpenDental keeps an appointment as a wall-clock time with no timezone ("2026-12-01 08:00").
The CRM keeps an exact moment and shows it on the location's clock. So 08:00 in OpenDental
is sent with the clinic's offset on that date (clinic_time.clinic_moment), and the CRM's
appointment body takes no time without an offset. The round trip below is why it matters
once appointments go both ways: if 08:00 came back from the CRM as 09:00, we would move
OpenDental to 09:00, send that on as 10:00, and the appointment would walk an hour a round.
Field names are GoHighLevel's published API (AppointmentCreateSchema, CreateContactDto).
"""
from datetime import datetime, timezone
import unittest
from zoneinfo import ZoneInfo

from runtime_support import configure_test_environment
configure_test_environment()

from pydantic import ValidationError

from app.integrations.crm.ghl.adapter import GhlCrm
from app.integrations.crm.ghl.payloads import create_appointments, create_contacts, update_appointments
from app.integrations.crm.ghl.schemas import create_appointment_ghl, create_contact_ghl, update_appointment_ghl
from app.services.booking_rules import appointment_window
from app.services.clinic_time import clinic_moment

LAGOS = "Africa/Lagos"
NEW_YORK = "America/New_York"


def appointment(schema=create_appointment_ghl, **fields):
    values = dict(calendarId="cal-1", locationId="loc-1", contactId="contact-1",
                  startTime=clinic_moment(datetime(2026, 12, 1, 8, 0), LAGOS),
                  endTime=clinic_moment(datetime(2026, 12, 1, 8, 30), LAGOS),
                  ignoreFreeSlotValidation=True, assignedUserId="user-1", appointmentStatus="confirmed")
    if schema is update_appointment_ghl:
        # Not in GoHighLevel's AppointmentEditSchema: the appointment, named in the URL, has them already.
        values.pop("contactId"), values.pop("locationId")
    return schema(**(values | fields))


class CrmFieldNameTests(unittest.TestCase):
    def test_an_appointment_body_uses_the_crms_field_names(self):
        sent = {"calendarId": "cal-1", "startTime": "2026-12-01T08:00:00+01:00",
                "endTime": "2026-12-01T08:30:00+01:00", "ignoreFreeSlotValidation": True,
                "assignedUserId": "user-1", "appointmentStatus": "confirmed", "toNotify": True}
        self.assertEqual(create_appointments(appointment()), {**sent, "locationId": "loc-1", "contactId": "contact-1"})
        # Only the fields GoHighLevel's edit lists: it may refuse one it does not.
        self.assertEqual(update_appointments(appointment(update_appointment_ghl)), sent)

    def test_no_host_is_left_out_and_automations_can_be_kept_quiet(self):
        # No host: GoHighLevel gives the calendar's own. toNotify False: the first load's quiet booking.
        for schema, write in ((create_appointment_ghl, create_appointments), (update_appointment_ghl, update_appointments)):
            with self.subTest(schema=schema.__name__):
                body = write(appointment(schema, assignedUserId=None, toNotify=False))
                self.assertNotIn("assignedUserId", body)
                self.assertIs(body["toNotify"], False)

    def test_a_contact_without_an_email_or_birth_date_leaves_them_out(self):
        contact = create_contact_ghl(firstName="Ann", lastName="Cole", phone="+15550100123")
        self.assertEqual(create_contacts(contact, location_id="loc-1"), {
            "locationId": "loc-1", "firstName": "Ann", "lastName": "Cole", "phone": "+15550100123"})

    def test_a_contact_body_uses_the_crms_field_names_and_says_which_location(self):
        contact = create_contact_ghl(firstName="Ann", lastName="Cole", email="ann@example.com", phone="+15550100",
                                     dateOfBirth="1990-01-01")
        self.assertEqual(create_contacts(contact, location_id="loc-1"), {
            "locationId": "loc-1", "firstName": "Ann", "lastName": "Cole", "email": "ann@example.com",
            "phone": "+15550100", "dateOfBirth": "1990-01-01"})


class ClinicMomentTests(unittest.TestCase):
    def test_a_clinic_time_gets_the_clinics_offset_on_that_date(self):
        cases = {
            (datetime(2026, 12, 1, 8, 0), LAGOS): "2026-12-01T08:00:00+01:00",
            (datetime(2026, 7, 14, 8, 0), NEW_YORK): "2026-07-14T08:00:00-04:00",   # summer time
            (datetime(2026, 12, 1, 8, 0), NEW_YORK): "2026-12-01T08:00:00-05:00",   # winter time
        }
        for (wall, tz_name), sent in cases.items():
            with self.subTest(tz_name=tz_name, wall=wall):
                self.assertEqual(clinic_moment(wall, tz_name).isoformat(), sent)

    def test_what_cannot_be_placed_exactly_is_refused_never_guessed(self):
        cases = {
            "already has a timezone": (datetime(2026, 12, 1, 8, 0, tzinfo=timezone.utc), NEW_YORK),
            "no clinic timezone (not read as UTC)": (datetime(2026, 12, 1, 8, 0), None),
            "not a timezone": (datetime(2026, 12, 1, 8, 0), "Mars/Olympus"),
            "the hour clocks skip": (datetime(2026, 3, 8, 2, 30), NEW_YORK),
            "the hour clocks repeat": (datetime(2026, 11, 1, 1, 30), NEW_YORK),
        }
        for case, (wall, tz_name) in cases.items():
            with self.subTest(case), self.assertRaises(ValueError):
                clinic_moment(wall, tz_name)


class CrmTimeTests(unittest.TestCase):
    def test_a_time_without_its_offset_is_refused(self):
        # The CRM could read 08:00 with no offset as 08:00 UTC: 09:00 on a Lagos calendar.
        for schema in (create_appointment_ghl, update_appointment_ghl):
            for start in ("2026-12-01T08:00:00", datetime(2026, 12, 1, 8, 0), "08:00", ""):
                with self.subTest(schema=schema.__name__, start=start), self.assertRaises(ValidationError):
                    appointment(schema, startTime=start)

    def test_it_must_end_after_it_starts(self):
        for schema in (create_appointment_ghl, update_appointment_ghl):
            with self.subTest(schema=schema.__name__), self.assertRaises(ValidationError):
                appointment(schema, endTime=clinic_moment(datetime(2026, 12, 1, 8, 0), LAGOS))

    def test_eight_in_opendental_comes_back_from_the_crm_as_eight(self):
        cases = [
            (LAGOS, LAGOS, datetime(2026, 12, 1, 8, 0)),
            (NEW_YORK, NEW_YORK, datetime(2026, 7, 14, 8, 0)),
            # The location's timezone may have another name for the same clock; registration allows it.
            (NEW_YORK, "US/Eastern", datetime(2026, 12, 1, 8, 0)),
            # 17:00 in Los Angeles is already the next day in UTC; the date must not move either.
            ("America/Los_Angeles", "America/Los_Angeles", datetime(2026, 12, 1, 17, 0)),
        ]
        for clinic_tz, location_tz, start in cases:
            with self.subTest(clinic_tz=clinic_tz, start=start):
                end = start.replace(minute=30)
                body = create_appointments(appointment(startTime=clinic_moment(start, clinic_tz),
                                                       endTime=clinic_moment(end, clinic_tz)))
                [event] = GhlCrm().read_events(crm_workflow_sends(body, location_tz))
                change = GhlCrm().to_change(event)
                self.assertEqual(appointment_window(change.date, change.start_time, change.end_time, clinic_tz),
                                 (start, end))


def crm_workflow_sends(body, location_tz):
    """What the CRM does with what we sent: keeps the moment, and its workflow writes the
    appointment's date and times on the location's clock (the webhook phase one reads)."""
    start, end = (datetime.fromisoformat(body[name]).astimezone(ZoneInfo(location_tz))
                  for name in ("startTime", "endTime"))
    return dict(event_id="apt-1", contact_id="contact-1", commslog="", status="Scheduled",
                Date=f"{start:%Y-%m-%d}", start_time=f"{start:%H:%M}", end_time=f"{end:%H:%M}",
                first_name="Ann", last_name="Cole", BirthDate="1990-01-01", Gender="Female",
                calendar_id="cal-1", Note="", WirelessPhone="000", Email="ann@example.com", PriProv="1")


if __name__ == "__main__":
    unittest.main()
