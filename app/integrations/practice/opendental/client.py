"""OpenDental's API client (https://api.opendental.com): sign-in, the clinic on every call, its endpoints."""
from app.models.entities import RegisteredClinics
from app.integrations.practice.opendental.payloads import patient_payload, appointment_payload, appointment_payload_update, create_commlog, create_pops
from app.infrastructure.circuit_breaker import CircuitBreaker
from app.infrastructure.http_client import ProviderErrors, call_provider
from app.domain.errors import CredentialsRejected, NotFound, ProviderUnavailable, RequestRefused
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

class OpenDentalRequestError(RequestRefused):
    pass

class OpenDentalNotFoundError(OpenDentalRequestError, NotFound):
    """OpenDental has no such record (404): an appointment deleted there, for one."""


OPENDENTAL_ERRORS = ProviderErrors(name="OpenDental", unavailable=OpenDentalUnavailableError,
                                   not_reached=OpenDentalNotReachedError,
                                   rejected=OpenDentalAuthError, refused=OpenDentalRequestError,
                                   not_found=OpenDentalNotFoundError,
                                   refused_hint="check clinic mapping and appointment data")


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

    def __init__(self, clinic: RegisteredClinics, keys: Mapping[str, str | None]) -> None:
        """keys: developer_key and customer_key, readable (the registry reads the saved ones,
        or passes keys the settings page checks before saving them). The caller loads the
        clinic in its own (async) session; no I/O happens here."""
        if clinic.is_disabled:
            raise OpenDentalAuthError("Clinic is disabled")
        self.developer_key = keys.get("developer_key")
        self.customer_key = keys.get("customer_key")
        if not self.developer_key or not self.customer_key:
            raise OpenDentalAuthError("OpenDental credentials are missing or cannot be decrypted")
        self.clinic_num = clinic.clinic_number
        self.cb = clinic_breaker(clinic.id)
        self.base_url = "https://api.opendental.com/api/v1"
        self.headers = {
            "Authorization": f"ODFHIR {self.developer_key}/{self.customer_key}",
            "Content-Type": "application/json"
        }

    async def _request(self, method:str , endpoint:str, **kwargs):
        # OpenDental needs the clinic on every call: a query parameter for reads, a body
        # field for writes. The rest (breaker, retries, errors) is shared: call_provider.
        if method.upper() == "GET":
            kwargs.setdefault("params", {})["clinicnum"] = self.clinic_num
        else:
            kwargs.setdefault("json", {})["ClinicNum"] = self.clinic_num
        return await call_provider(method=method, url=f"{self.base_url}{endpoint}", headers=self.headers,
                                   breaker=self.cb, errors=OPENDENTAL_ERRORS, **kwargs)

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

    async def create_patients(self, patient_data: patient_model):
        return await self.create_patient(patient_data)
    
    async def get_appointments_in_operatory(self, operatory: int | str, dateStart: str, dateEnd: str, *,
                                            offset: int = 0):
        # Results come a page at a time (Offset); the first page is a plain GET, as OpenDental advises.
        params = {"Op": operatory, "dateStart": dateStart, "dateEnd": dateEnd}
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
        
    
