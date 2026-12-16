"""GoHighLevel's API client (services.leadconnectorhq.com): sign-in and its endpoints."""
from functools import lru_cache

from app.domain.errors import CredentialsRejected, NotFound, ProviderUnavailable, RequestRefused
from app.domain.operations import RequestNotSent
from app.infrastructure.circuit_breaker import CircuitBreaker
from app.infrastructure.http_client import ProviderErrors, call_provider
from app.integrations.crm.ghl.payloads import create_contacts, create_appointments, update_appointments
from app.integrations.crm.ghl.schemas import create_contact_ghl, create_appointment_ghl, update_appointment_ghl
from typing import Annotated


# GoHighLevel's own names for the shared failures (app.domain.errors).
class GhlAuthError(CredentialsRejected):
    pass


class GhlUnavailableError(ProviderUnavailable):
    pass


class GhlNotReachedError(GhlUnavailableError, RequestNotSent):
    """No connection could be opened: nothing was sent."""


class GhlRequestError(RequestRefused):
    pass


class GhlNotFoundError(GhlRequestError, NotFound):
    """GoHighLevel has no such record (404): a calendar id that does not exist, for one."""


GHL_ERRORS = ProviderErrors(name="GoHighLevel", unavailable=GhlUnavailableError, not_reached=GhlNotReachedError,
                            rejected=GhlAuthError, refused=GhlRequestError, not_found=GhlNotFoundError,
                            refused_hint="check the location and calendar settings")


# Contacts asked for in one search; more than one match already means a person must choose.
CONTACT_PAGE = 20


@lru_cache(maxsize=1024)
def location_breaker(location_id: str) -> CircuitBreaker:
    """One per GoHighLevel location, so one clinic's outage never blocks the others."""
    return CircuitBreaker(max_failures=5, reset_timeout=30, half_open_max_calls=1, name=f"ghl:{location_id}")


class GHL():
    def __init__ (self, access_token, location_id, sub_account_token):
        self.access_token = access_token
        self.sub_account_token = sub_account_token
        self.location_id = location_id
        self.cb = location_breaker(location_id)
        self.base_url = "https://services.leadconnectorhq.com"
        self.headers = {
                "Authorization": f"Bearer {self.access_token}" ,
                "Version": "2021-07-28",
                "Content-Type": "application/json",
                "Accept": "application/json"
        }

    async def _request(self, method: str , endpoint : str , **kwargs):
        return await call_provider(method=method, url=f"{self.base_url}{endpoint}", headers=self.headers,
                                   breaker=self.cb, errors=GHL_ERRORS, **kwargs)

    async def get_location(self):
        """The location's settings, including its timezone. Asked while someone waits on the
        registration form, and by each clinic's line before it sends changes, so it is tried
        once with a short timeout: a CRM that cannot answer leaves the clock unchecked."""
        return await self._request("GET", f"/locations/{self.location_id}", read_tries=1, timeout=5.0)

    async def get_calendar(self, calendar_id: str):
        """One calendar, with the location it belongs to ({"calendar": {"locationId": ...}}).
        Asked while someone waits on the settings page: tried once, short timeout."""
        return await self._request("GET", f"/calendars/{calendar_id}", read_tries=1, timeout=5.0)

    async def get_calendars(self):
        """The location's calendars: GET /calendars/?locationId= answers {"calendars": [{"id",
        "name", "isActive", ...}]}. Asked while someone waits on the settings page."""
        return await self._request("GET", "/calendars/", params={"locationId": self.location_id}, read_tries=1,
                                   timeout=5.0)

    async def search_contacts(self, *, last_name: str, phone: str):
        """Contacts with this last name and primary phone (E.164): POST /contacts/search answers
        {"contacts": [...], "total": n}. Both filters must match. One page of CONTACT_PAGE is
        asked for; a person rarely has more than one contact, so more means "ambiguous"."""
        body = {"locationId": self.location_id, "pageLimit": CONTACT_PAGE, "filters": [
            {"field": "lastNameLowerCase", "operator": "eq", "value": last_name.strip().lower()},
            {"field": "phone", "operator": "eq", "value": phone},
        ]}
        return await self._request("POST", "/contacts/search", json=body)

    async def get_appointment(self, event_id: str):
        """One appointment: {"event": {"id", "calendarId", "contactId", "appointmentStatus",
        "startTime", "endTime", "dateAdded", "dateUpdated", "deleted", ...}}."""
        return await self._request("GET", f"/calendars/events/appointments/{event_id}")

    async def get_contact_appointments(self, contact_id: str):
        """Every appointment of one contact: {"events": [...]}, each shaped as get_appointment's."""
        return await self._request("GET", f"/contacts/{contact_id}/appointments")

    async def create_contact(self, contact_data: create_contact_ghl ):
        endpoint = f"/contacts"
        body = create_contacts(contact_data, location_id=self.location_id)
        return await self._request("POST", endpoint, json = body )
    
    async def create_appointments(self, appointment_data : create_appointment_ghl ):
        endpoint = f"/calendars/events/appointments"
        body = create_appointments(appt_data = appointment_data)
        return await self._request("POST", endpoint, json = body )
    
    async def update_appointments(self,  appointment_data: update_appointment_ghl, event_Id : str ):
        endpoint =f"/calendars/events/appointments/{event_Id}" 
        body = update_appointments(appt_data= appointment_data)
        return await self._request("PUT", endpoint, json = body)

