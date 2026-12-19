"""OpenDental's API client (https://api.opendental.com): sign-in, the clinic on every call, its endpoints.

Every call keeps its database's pace (database_pace): OpenDental takes one request a second
from each customer key and runs each on the office's own server, so FumiSync never sends it
more, whichever of its processes is calling. Clinics sharing one database each have their own
customer key (owner, 2026-12-08), so they share one pace by their DSO: their calls all land on
the same server. A 429 is no outage (OpenDentalBusyError)."""
from app.config import settings
from app.models.entities import RegisteredClinics, shared_database_of
from app.integrations.practice.opendental.payloads import patient_payload, appointment_payload, appointment_payload_update, create_commlog, create_pops
from app.infrastructure.circuit_breaker import CircuitBreaker
from app.infrastructure.http_client import ProviderErrors, call_provider
from app.infrastructure.pacer import Pacer
from app.domain.errors import CredentialsRejected, NotFound, ProviderBusy, ProviderUnavailable, RequestRefused
from app.security.encryption import fingerprint_value
from app.domain.operations import RequestNotSent
from app.integrations.practice.opendental.schemas import Appointments_create, Appointments_update, create_commslogs, create_pop_ups
from app.schemas.api import patient_model
from uuid import UUID
from collections.abc import Mapping
from functools import lru_cache

# OpenDental's own names for the shared failures (app.domain.errors).
class OpenDentalAuthError(CredentialsRejected):
    pass

class OpenDentalUnavailableError(ProviderUnavailable):
    pass

class OpenDentalNotReachedError(OpenDentalUnavailableError, RequestNotSent):
    """No connection could be opened: nothing was sent."""

class OpenDentalBusyError(OpenDentalUnavailableError, ProviderBusy):
    """OpenDental asked FumiSync to slow down (429), or the database's pace had no turn in time:
    nothing was sent, and it is no outage."""

class OpenDentalRequestError(RequestRefused):
    pass

class OpenDentalNotFoundError(OpenDentalRequestError, NotFound):
    """OpenDental has no such record (404): an appointment deleted there, for one."""


OPENDENTAL_ERRORS = ProviderErrors(name="OpenDental", unavailable=OpenDentalUnavailableError,
                                   not_reached=OpenDentalNotReachedError,
                                   rejected=OpenDentalAuthError, refused=OpenDentalRequestError,
                                   not_found=OpenDentalNotFoundError, busy=OpenDentalBusyError,
                                   refused_hint="check clinic mapping and appointment data")


def database_pace(customer_key: str, *, shared_by: UUID | None = None) -> Pacer:
    """The pace of one OpenDental database. shared_by: the DSO whose clinics share it, each with its
    own customer key: one pace for all of them, as one pace is never faster than one key's.
    Otherwise the database is its customer key's, kept under a fingerprint: the key itself never
    leaves here."""
    if shared_by is not None:
        return Pacer(f"opendental:dso:{shared_by}", every=settings.opendental_pace_seconds)
    return Pacer(f"opendental:{fingerprint_value(customer_key, length=24)}", every=settings.opendental_pace_seconds)


@lru_cache(maxsize=1024)
def clinic_breaker(clinic_id: UUID) -> CircuitBreaker:
    """A clinic's invalid credentials must not trip other clinics' breakers."""
    return CircuitBreaker(max_failures=5, reset_timeout=30, half_open_max_calls=1,
                          name=f"opendental:{clinic_id}")

class openDentalApi:
    cb = CircuitBreaker(
        max_failures=5,
        reset_timeout= 30,
        half_open_max_calls= 1,
        name= "opendental"
    )

    def __init__(self, clinic: RegisteredClinics, keys: Mapping[str, str | None], *,
                 allow_switched_off: bool = False) -> None:
        """keys: developer_key and customer_key, readable (the registry reads the saved ones,
        or passes keys the settings page checks before saving them). The caller loads the
        clinic in its own (async) session; no I/O happens here.

        allow_switched_off: only to tell OpenDental to stop sending a switched-off clinic's
        changes (services.practice_changes); nothing else is ever sent for such a clinic."""
        if clinic.is_disabled and not allow_switched_off:
            raise OpenDentalAuthError("Clinic is disabled")
        self.developer_key = keys.get("developer_key")
        self.customer_key = keys.get("customer_key")
        if not self.developer_key or not self.customer_key:
            raise OpenDentalAuthError("OpenDental credentials are missing or cannot be decrypted")
        self.clinic_num = clinic.clinic_number
        self.cb = clinic_breaker(clinic.id)
        self.pace = database_pace(self.customer_key, shared_by=shared_database_of(clinic))
        self.base_url = "https://api.opendental.com/api/v1"
        self.headers = {
            "Authorization": f"ODFHIR {self.developer_key}/{self.customer_key}",
            "Content-Type": "application/json"
        }

    async def _request(self, method:str , endpoint:str, *, for_clinic: bool = True, **kwargs):
        # OpenDental needs the clinic on every call about its records: a query parameter for
        # reads, a body field for writes. Subscriptions belong to the customer key, not to a
        # clinic, so they go without (for_clinic=False). The rest (breaker, retries, errors) is
        # shared: call_provider.
        if for_clinic and method.upper() == "GET":
            kwargs.setdefault("params", {})["clinicnum"] = self.clinic_num
        elif for_clinic:
            kwargs.setdefault("json", {})["ClinicNum"] = self.clinic_num
        return await call_provider(method=method, url=f"{self.base_url}{endpoint}", headers=self.headers,
                                   breaker=self.cb, errors=OPENDENTAL_ERRORS, pace=self.pace, **kwargs)

    # Subscriptions: OpenDental's webhook. Each tells the office's OpenDental to post one table's
    # changed rows to a URL, from one computer, every PollingSeconds. Made with the customer key,
    # so the list holds other programs' subscriptions too.

    async def list_subscriptions(self):
        """Every subscription made with the clinic's customer key (GET /subscriptions). Tried
        twice, briefly: a person may be waiting on the settings page."""
        return await self._request("GET", "/subscriptions", for_clinic=False, read_tries=2, timeout=10.0)

    async def create_subscription(self, body: dict):
        """POST /subscriptions: 201 and the new subscription, with its SubscriptionNum."""
        return await self._request("POST", "/subscriptions", for_clinic=False, json=body)

    async def update_subscription(self, number: int, body: dict):
        """PUT /subscriptions/{SubscriptionNum}: only the fields sent change."""
        return await self._request("PUT", f"/subscriptions/{number}", for_clinic=False, json=body)

    async def delete_subscription(self, number: int):
        """DELETE /subscriptions/{SubscriptionNum}."""
        return await self._request("DELETE", f"/subscriptions/{number}", for_clinic=False)

    async def list_operatories(self):
        """The clinic's chairs (GET /operatories, OpenDental 21.1+): no patient data, so it is
        what the settings page asks to check new keys. Tried once: a person is waiting."""
        return await self._request("GET", "/operatories", read_tries=1, timeout=8.0)

    async def search_patients(self, last_name: str, date_of_birth: str | None, *, offset: int = 0):
        # Results come a page at a time (Offset); the first page is a plain GET, as OpenDental advises.
        params = {"Lname": last_name, "BirthDate": date_of_birth or ""}
        if offset:
            params["Offset"] = offset
        return await self._request("GET", "/patients", params=params)

    async def create_patient(self, patient_data: patient_model):
        endpoint = f"/patients"
        body = patient_payload(patient_data)
        return  await self._request("POST", endpoint, json=body)

    async def get_patient(self, PatNum: int | str):
        """One patient (GET /patients/{PatNum}, API 21.1+): LName, FName, Birthdate, WirelessPhone, Email..."""
        return await self._request("GET", f"/patients/{PatNum}")

    async def get_patient_insurance(self, PatNum: int | str):
        """The plans on a patient's Family Module (GET /familymodules/{PatNum}/Insurance, API 21.4+):
        one row per plan, usually none to two, with the subscriber, the member ID and the carrier's
        name. The carrier's electronic id is not in it (get_carrier)."""
        return await self._request("GET", f"/familymodules/{PatNum}/Insurance")

    async def get_carrier(self, CarrierNum: int | str):
        """One insurance carrier (GET /carriers/{CarrierNum}, API 24.4.5+): CarrierName, ElectID..."""
        return await self._request("GET", f"/carriers/{CarrierNum}")

    async def set_eligibility_verified(self, PatPlanNum: int | str, DateLastVerified: str):
        """PUT /insverifies (API 21.1+): the "Eligibility Last Verified" date on one patient's plan
        (VerifyType PatientEnrollment, FKey the PatPlanNum), as yyyy-MM-dd. OpenDental keeps every
        earlier date in its own history (insverifyhist). 400 when it has no such PatPlanNum.
        The body is exactly the documented one: an insurance verification has no ClinicNum."""
        return await self._request("PUT", "/insverifies", for_clinic=False, json={
            "DateLastVerified": DateLastVerified, "VerifyType": "PatientEnrollment", "FKey": int(PatPlanNum)})

    async def get_procedurelogs(self, *, AptNum: int | None = None, PatNum: int | None = None,
                                ProcDate: str | None = None, offset: int = 0):
        """Procedures charted (GET /procedurelogs). Filters: AptNum (22.3.32+), PatNum, ProcDate
        (25.4.14+); an older OpenDental ignores the ones it does not know, so callers check each
        row. Results come a page at a time (Offset)."""
        params = {name: value for name, value in (("AptNum", AptNum), ("PatNum", PatNum), ("ProcDate", ProcDate))
                  if value is not None}
        if offset:
            params["Offset"] = offset
        return await self._request("GET", "/procedurelogs", params=params)

    async def create_patients(self, patient_data: patient_model):
        return await self.create_patient(patient_data)
    
    async def get_appointments_in_operatory(self, operatory: int | str, dateStart: str, dateEnd: str, *,
                                            offset: int = 0):
        # Results come a page at a time (Offset); the first page is a plain GET, as OpenDental advises.
        params = {"Op": operatory, "dateStart": dateStart, "dateEnd": dateEnd}
        if offset:
            params["Offset"] = offset
        return await self._request("GET", "/appointments", params=params)

    async def get_appointments_between(self, dateStart: str, dateEnd: str, *, offset: int = 0):
        """Every appointment of the clinic dated from dateStart to dateEnd (YYYY-MM-DD, both
        included), in every chair. Results come a page at a time (Offset); the first page is a
        plain GET, as OpenDental advises."""
        params = {"dateStart": dateStart, "dateEnd": dateEnd}
        if offset:
            params["Offset"] = offset
        return await self._request("GET", "/appointments", params=params)

    async def get_appointment(self, Aptnum: int | str):
        """One appointment as OpenDental has it now (API 21.1+). Its answer carries DateTStamp, when
        it was last changed, and serverDateTime, OpenDental's clock as it answered (21.2+)."""
        return await self._request("GET", f"/appointments/{Aptnum}")

    async def get_patient_appointments(self, patient_num: int, *, offset: int = 0):
        # PatNum filter: OpenDental API 21.4 and later. Results come a page at a time (Offset).
        return await self._request("GET", "/appointments", params={"PatNum": patient_num, "Offset": offset})
    
    async def create_appointments(self, appointment_data: Appointments_create ):
        endpoint = f"/appointments"
        body = appointment_payload(appointment_data) 
        return  await self._request("POST", endpoint, json=body)
    

    async def update_appointment(self, Aptnum: int | str, appointment_data: Appointments_update):
        endpoint = f"/appointments/{Aptnum}"
        body = appointment_payload_update(appointment_data)
        return await self._request("PUT", endpoint, json =body )
    
    async def update_appointment_note(self, Aptnum: int | str, note: str):
        """Replace the appointment's note and change nothing else (OpenDental: "Note will
        overwrite any existing note"; fields not sent are left as they are)."""
        return await self._request("PUT", f"/appointments/{Aptnum}", json={"Note": note})

    async def  create_commslog(self, comms_logs:create_commslogs):
        endpoint = f"/commlogs"
        body = create_commlog(comms_logs)
        return await self._request("POST", endpoint, json=body)
    
    async def  create_pops(self,  pops:create_pop_ups ):
        endpoint = f"/popups"
        body = create_pops(pops)
        return await self._request("POST", endpoint, json=body)
        
    
