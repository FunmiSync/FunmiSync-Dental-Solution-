"""GoHighLevel request bodies, in GoHighLevel's field names."""
from app.integrations.crm.ghl.schemas import create_contact_ghl, create_appointment_ghl, update_appointment_ghl


def create_contacts(data: create_contact_ghl, *, location_id: str):
    # GoHighLevel requires the location on every new contact.
    return {
        "locationId": location_id,
        "firstName": data.firstName,
        "lastName": data.lastName,
        "email": data.email,
        "phone": data.phone,
        "dateOfBirth": data.dateOfBirth,
    }


def create_appointments(appt_data: create_appointment_ghl):
    return {
        "calendarId": appt_data.calendarId,
        "locationId": appt_data.locationId,
        "contactId": appt_data.contactId,
        # With the offset: "2026-12-01T08:00:00+01:00".
        "startTime": appt_data.startTime.isoformat(),
        "endTime": appt_data.endTime.isoformat(),
        "ignoreFreeSlotValidation": appt_data.ignoreFreeSlotValidation,
        "assignedUserId": appt_data.assignedUserId,
        "appointmentStatus": appt_data.appointmentStatus,
    }


def update_appointments(appt_data: update_appointment_ghl):
    return {
        "calendarId": appt_data.calendarId,
        "startTime": appt_data.startTime.isoformat(),
        "endTime": appt_data.endTime.isoformat(),
        "ignoreFreeSlotValidation": appt_data.ignoreFreeSlotValidation,
        "assignedUserId": appt_data.assignedUserId,
        "appointmentStatus": appt_data.appointmentStatus,
    }
