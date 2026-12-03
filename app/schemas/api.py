from pydantic import BaseModel, EmailStr, ConfigDict, StringConstraints, Field, model_validator
from datetime import date, time
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
import re
from datetime import datetime
from typing import Optional, Literal
from typing import Literal, Annotated, List, Dict,Any
from uuid import UUID


Datestr = Annotated[str, StringConstraints(pattern=r"^\d{4}-\d{2}-\d{2}$")]

def _username(value):
    value = value.strip()
    if not value or len(value) > 128:
        raise ValueError("Name must contain 1 to 128 characters")
    return value


def _password(value):
    if not value.strip() or len(value.encode("utf-8")) > 72:
        raise ValueError("Password must be nonempty and at most 72 UTF-8 bytes")






class webhook_response(BaseModel):
    status: int
    job_id: str
    message: str
    clinic: UUID
    crm_type: str



class patient_model(BaseModel):
    FName: str
    LName: str
    Gender: Optional[str] = None
    Address: Optional[str] = None
    Birthdate: Optional[str] = None
    WirelessPhone: Optional[str] = None
    Email: Optional[EmailStr] = None
    position: Optional[str] = None








###########################################  GHL  WORKKS 


    






################Authentication Schema 
class loginresponse(BaseModel):
    access_token : str
    csrf_token: str

class refreshresponse(BaseModel):
    access_token: str
    csrf_token: str



class loginrequest(BaseModel):
    email : EmailStr
    password: str

    @model_validator(mode="after")
    def valid_password(self):
        _password(self.password)
        return self

class logoutresponse(BaseModel):
    message : str 

###################Googe registration  and login schema 
class google_register_request(BaseModel):
    username:str
    credential:str

    @model_validator(mode="after")
    def valid_identity(self):
        self.username = _username(self.username)
        if not self.credential.strip():
            raise ValueError("Google credential is required")
        return self

class google_login_request(BaseModel):
    credential:str

##################################UserRegistration and clinic registration 
class usercreate(BaseModel):
    username: str
    email: EmailStr
    password: str

    @model_validator(mode="after")
    def valid_user(self):
        self.username = _username(self.username)
        _password(self.password)
        return self

class userout(BaseModel):
    id : UUID 
    email : EmailStr 
    username : str 

    model_config = ConfigDict(from_attributes=True) 

class registerdso(BaseModel):
    name : str 

    @model_validator(mode="after")
    def valid_name(self):
        self.name = _username(self.name)
        return self

class dsoout(BaseModel):
    id : UUID 
    name : str 
    
    model_config = ConfigDict(from_attributes=True) 

class operatorymap(BaseModel):
    calendar_id : str 
    operatories : List[int]


def check_chair_map(chair_map: Dict[str, List[operatorymap]]) -> None:
    """Every mapped status needs at least one CRM calendar, each with at least one chair."""
    for status, mappings in chair_map.items():
        if not status.strip() or not mappings:
            raise ValueError("Every mapped status needs an operatory")
        for item in mappings:
            if not item.calendar_id.strip() or not item.operatories or any(op <= 0 for op in item.operatories):
                raise ValueError("Calendar IDs and positive operatory numbers are required")


def chair_map_value(chair_map: Dict[str, List[operatorymap]]) -> dict:
    """The chair map as it is saved (registered_clinics.operatory_calendar_map)."""
    return {status: [item.model_dump() for item in items] for status, items in chair_map.items()}

class cliniccreate(BaseModel):
    crm_type: str
    clinic_name : str
    clinic_number : int 
    clinic_timezone : str 
    od_developer_key : str 
    od_customer_key : str 
    crm_api_key : str 
    location_id : str 
    calendar_id : str 
    operatory_calendar_map : Dict[str, List[operatorymap]] = Field ()  

    @model_validator(mode="after")
    def valid_clinic(self):
        self.clinic_name = _username(self.clinic_name)
        for field in ("crm_type", "od_developer_key", "od_customer_key", "crm_api_key", "location_id", "calendar_id"):
            if not getattr(self, field).strip():
                raise ValueError(f"{field} is required")
        try:
            ZoneInfo(self.clinic_timezone)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError("clinic_timezone must be an IANA timezone") from exc
        if self.clinic_number < 0 or not self.operatory_calendar_map:
            raise ValueError("Clinic number and operatory mapping are invalid")
        check_chair_map(self.operatory_calendar_map)
        return self

class clinicout(BaseModel):
    id: UUID 
    clinic_name : str 

    model_config = ConfigDict(from_attributes=True)


###########################Appointment###############################
class AppointmentRequest(BaseModel):
    date_str : str
    start_str: str
    end_str : str
    status: str
    calendar_id: str
    event_id: str  
    contact_id : str 
    Note : Optional[str] = None 
    pop_up : Optional[str] = None 
    pat_id : UUID 
    commslog : Optional[str] = None 
    pat_Num : int 
    clinic_timezone:  str 

######  Invite Request
class create_dso_invite_request(BaseModel):
    email : EmailStr
    role: Literal["manager", "staff"]

class create_clinic_invite_request(BaseModel):
    email: EmailStr
    role: Literal["manager", "staff"]

class accept_invite_request(BaseModel):
    token: str

class invite_out(BaseModel):
    message: str
    invite_token: str
    expires_at: str

    model_config = ConfigDict(from_attributes=True)

#### webhook details 
class webhook_config_out(BaseModel):
    webhook_url: str
    header_name: str
    header_value: str

#Workspace schemas 
class workspace_item(BaseModel):
    scope_type: Literal["dso", "clinic"]
    role: Literal["admin", "manager", "staff"]
    access_source: Literal["owner", "dso_assignment", "clinic_assignment"]
    dso_id: Optional[UUID] = None
    dso_name: Optional[str] = None
    clinic_id: Optional[UUID] = None
    clinic_name: Optional[str] = None



class workspace_ref(BaseModel):
    scope_type: Literal["dso", "clinic"]
    dso_id: Optional[UUID] = None
    clinic_id: Optional[UUID] = None


class my_workspaces_out(BaseModel):
    user_id: UUID
    workspace_count: int
    workspaces: List[workspace_item]
    default_workspace: Optional[workspace_ref] = None
    username: str 



##### For the sync log page 

class sync_log_summary_out(BaseModel):
    synced_today: int 
    in_progress: int
    needs_attention:int
    failed: int

class sync_log_clinic_option_out(BaseModel):
    id: UUID
    name: str

class sync_log_row_out(BaseModel):
    id: UUID
    started_at:datetime
    clinic_id: UUID
    clinic_name:str
    # Times are UTC; show them on this clinic's clock (an IANA name such as "Africa/Lagos").
    clinic_timezone: str
    patient_name: Optional[str] = None
    record_label:str
    what_happened:str
    direction:Literal["crm_to_od", "od_to_crm"]
    direction_label:str
    status:Literal["queued", "processing", "retrying", "processed", "failed"]
    status_label:str
    reason:Optional[str] = None
    event_id: Optional[str] = None
    apt_num: Optional[int] = None
    operation: Optional[str] = None
    attempt_count: int 



class sync_log_page_out(BaseModel):
    generated_at: datetime
    visible_count: int
    summary: sync_log_summary_out
    clinics: List[sync_log_clinic_option_out]
    items: List[sync_log_row_out]
    next_cursor: Optional[str] = None


class sync_log_detail_out(sync_log_row_out):
    completed_at: Optional[datetime] = None
    appointment_id: Optional[UUID]
    inbound_event_id: Optional[UUID]
    pat_id: Optional[UUID] = None
    appointment_status: str 
    payload: Optional[Dict[str, Any]] = None



###########  DSO CLINIC PAGE 
class dso_clinic_summary_Out(BaseModel):
    total_clinics: int
    active_clinics: int
    needs_attention: int
    disabled_clinics: int
    synced_today: int

class dso_clinic_actions_out(BaseModel):
    can_view: bool
    can_edit: bool
    can_disable: bool

class dso_clinic_row_out(BaseModel):
    id:UUID
    clinic_name:str
    clinic_number: int
    clinic_timezone:str
    synced_today: int 
    last_sync_at: Optional[datetime] = None
    status:  str 
    needs_attention: bool
    attention_reason: Optional[str] = None
    actions: dso_clinic_actions_out
    disabled_at: Optional[datetime] = None

class dso_clinic_list_out(BaseModel):
    generated_at:datetime
    visible_count: int
    summary: dso_clinic_summary_Out
    items: List[dso_clinic_row_out]


class dso_clinic_disabled_out(BaseModel):
    id:UUID
    clinic_name: str
    status: Literal["disabled"]
    disabled_at: datetime


class team_member_row_out(BaseModel):
    user_id: UUID
    email: str
    role: Literal["admin", "manager", "staff"]
    scope: Literal["dso", "clinic"]
    joined_at: datetime


class team_member_list_out(BaseModel):
    generated_at: datetime
    active_count: int
    items: List[team_member_row_out]




######Wallet creation 
class toroforge_wallet_create_request(BaseModel):
    username: str = Field(min_length=1, max_length=128)


class toroforge_wallet_create_response(BaseModel):
    wallet_id: UUID
    scope_type: Literal["clinic", "dso"]
    clinic_id: Optional[UUID] = None
    dso_id: Optional[UUID] = None
    external_wallet_address: str
    external_wallet_username: str
    # No password: the wallets are custodial (see app/services/billing/kyc_service.py).


class toroforge_wallet_funding_initialize_request(BaseModel):
    amount: str = Field(min_length=1, max_length=32)
    currency: str = Field(min_length=1, max_length=16)
    payment_type: Literal["card", "bank"]
    success_url: str = Field(min_length=1, max_length=2048)
    cancel_url: str = Field(min_length=1, max_length=2048)
    token: Optional[str] = Field(default=None, max_length=16)
    payer_name: Optional[str] = Field(default=None, max_length=255)
    payer_address: Optional[str] = Field(default=None, max_length=255)
    payer_city: Optional[str] = Field(default=None, max_length=100)
    payer_state: Optional[str] = Field(default=None, max_length=100)
    payer_country: Optional[str] = Field(default=None, max_length=100)
    payer_zipcode: Optional[str] = Field(default=None, max_length=32)
    payer_phone: Optional[str] = Field(default=None, max_length=32)
    description: Optional[str] = Field(default=None, max_length=500)


class toroforge_wallet_funding_initialize_response(BaseModel):
    payment_transaction_id: UUID
    ledger_entry_id: Optional[UUID] = None
    status: str
    external_payment_id: Optional[str] = None
    provider_response: Dict[str, Any]
    amount_minor: Optional[int] = None


class toroforge_wallet_deposit_verify_request(BaseModel):
    txid: str = Field(min_length=1, max_length=128)


class toroforge_wallet_deposit_verify_response(BaseModel):
    payment_transaction_id: UUID
    ledger_entry_id: UUID
    wallet_id: UUID
    status: str
    currency: str
    txid: str
    new_cached_balance_minor: int
    provider_response: Dict[str, Any]


class toroforge_kyc_submit_request(BaseModel):
    first_name: str = Field(min_length=1, max_length=100)
    middle_name: Optional[str] = Field(default=None, max_length=100)
    last_name: str = Field(min_length=1, max_length=100)
    bvn: str = Field(min_length=1, max_length=32)
    currency: str = Field(min_length=1, max_length=16)
    phone_number: str = Field(min_length=1, max_length=32)
    dob: Datestr
    address: str = Field(min_length=1, max_length=255)


class toroforge_kyc_submit_response(BaseModel):
    wallet_id: UUID
    result: bool
    message: Optional[str] = None
    provider_response: Dict[str, Any]


class toroforge_wallet_kyc_status_response(BaseModel):
    wallet_id: UUID
    verified: bool
    provider: Optional[str] = None


###### Wwallet kyc 
class toroforge_kyc_link_response(BaseModel):
    wallet_id: UUID
    external_wallet_address: str
    kyc_url: str





######## wallet reading##########
class toroforge_wallet_read_item_out(BaseModel):
    wallet_id: UUID
    wallet_type: Literal["dso_treasury", "clinic"]
    wallet_label: str 
    clinic_id: Optional[UUID] = None
    clinic_name: Optional[str] = None
    dso_id: Optional[UUID] = None
    status: str 
    currency: str 
    available_balance_minor: int 
    available_balance: Optional[str] = None
    available_balance_display: Optional[str] = None
    external_wallet_username: Optional[str] = None
    external_wallet_address: Optional[str] = None
    auto_debit_enabled: bool 
    last_balance_sync_at: Optional[datetime] = None 



class toroforge_wallet_ledger_row_out(BaseModel):
    ledger_entry_id: UUID
    wallet_id: UUID
    wallet_label: str
    counterparty_wallet_id: Optional[UUID] = None
    counterparty_wallet_label: Optional[str] = None
    counterparty_clinic_id: Optional[UUID] = None
    counterparty_clinic_name: Optional[str] = None
    event_type: str
    event_label: str
    event_subtitle: Optional[str] = None
    direction: Literal["debit", "credit"]
    status: str
    amount_minor: int
    amount: Optional[str] = None
    amount_display: Optional[str] = None
    balance_after_minor: Optional[int] = None
    balance_after: Optional[str] = None
    balance_after_display: Optional[str] = None
    currency: str
    created_at: datetime
    posted_at: Optional[datetime] = None
    reference_type: Optional[str] = None
    reference_id: Optional[str] = None


class toroforge_billing_subscription_out(BaseModel):
    subscription_id: UUID
    plan_code: str
    status: str
    next_billing_at: Optional[datetime] = None
    amount_minor: int
    amount: Optional[str] = None
    amount_display: Optional[str] = None
    currency: str
    payment_provider: str 


class toroforge_dso_billing_out(BaseModel):
    has_wallet: bool
    next_action: Optional[Literal["create_wallet"]] = None
    message: Optional[str] = None
    generated_at: Optional[datetime] = None
    dso_id: UUID
    treasury_wallet: Optional[toroforge_wallet_read_item_out] = None
    available_balance_minor: int = 0
    available_balance: Optional[str] = None
    available_balance_display: Optional[str] = None
    clinic_wallet_count: int = 0
    clinic_wallets: List[toroforge_wallet_read_item_out] = Field(default_factory=list)
    wallet_inflow_this_month_minor: int = 0
    wallet_inflow_this_month: Optional[str] = None
    wallet_inflow_this_month_display: Optional[str] = None
    premium_charges_this_month_minor: int = 0
    premium_charges_this_month: Optional[str] = None
    premium_charges_this_month_display: Optional[str] = None
    failed_payment_count: int = 0
    billing_health_status: Optional[Literal["good", "attention"]] = None
    billing_health_reason: Optional[str] = None
    recent_ledger: List[toroforge_wallet_ledger_row_out] = Field(default_factory=list)
    active_subscription: Optional[toroforge_billing_subscription_out] = None



class toroforge_clinic_billing_out(BaseModel):
    has_wallet:bool
    next_action: Optional[Literal["create_wallet"]] = None
    message: Optional[str] = None
    generated_at: Optional[datetime] = None
    clinic_id: UUID
    dso_id: Optional[UUID] = None
    clinic_wallet: Optional[toroforge_wallet_read_item_out] = None
    parent_wallet_label: Optional[str] = None
    available_balance_minor: int = 0
    available_balance: Optional[str] = None
    available_balance_display: Optional[str] = None
    wallet_inflow_this_month_minor: int = 0
    wallet_inflow_this_month: Optional[str] = None
    wallet_inflow_this_month_display: Optional[str] = None
    premium_charges_this_month_minor: int = 0
    premium_charges_this_month: Optional[str] = None
    premium_charges_this_month_display: Optional[str] = None
    failed_payment_count: int = 0
    billing_health_status: Optional[Literal["good", "attention"]] = None
    billing_health_reason: Optional[str] = None
    recent_ledger: List[toroforge_wallet_ledger_row_out] = Field(default_factory=list)
    active_subscription: Optional[toroforge_billing_subscription_out] = None



##### wallet transfers
class toroforge_wallet_transfer_request(BaseModel):
    amount: str = Field(min_length=1, max_length=32)
    currency: str = Field(min_length=1, max_length=16)



class toroforge_wallet_transfer_response(BaseModel):
    wallet_transfer_id: UUID | str
    sender_ledger_entry_id: Optional[UUID | str] = None
    receiver_ledger_entry_id: Optional[UUID | str] = None
    from_wallet_id: Optional[UUID | str] = None
    to_wallet_id: Optional[UUID | str] = None
    status: str
    amount_minor: int
    currency: str
    external_transaction_id: Optional[str] = None
    sender_new_cached_balance_minor: Optional[int] = None
    receiver_new_cached_balance_minor: Optional[int] = None
    provider_response: Optional[Dict[str, Any]] = None
    reused: bool = False







class notification_out(BaseModel):
    """A sync alert as one team member sees it. message says what to fix; resolved_at is
    set once the problem is gone (the waiting CRM changes then went through)."""
    id: UUID
    clinic_id: UUID
    clinic_name: str
    problem: str
    message: str
    created_at: datetime
    read_at: Optional[datetime] = None
    resolved_at: Optional[datetime] = None


class notification_page_out(BaseModel):
    items: List[notification_out]
    unread: int


class notifications_read_out(BaseModel):
    updated: int


AuditCategory = Literal["organization", "team", "money", "settings", "support"]


class audit_log_row_out(BaseModel):
    """One row of a DSO's or a clinic's audit log. Who did it by name and email, never by id."""
    id: UUID                       # the row's own id (a key for the list), not a person's
    at: datetime                   # UTC
    who: str                       # their name (username), or "FumiSync (automatic)" / "FumiSync support"
    who_email: Optional[str] = None
    who_kind: Literal["person", "fumisync", "support"]
    action: str                    # e.g. invite_sent, for icons and filters
    category: AuditCategory
    summary: str                   # what happened, e.g. "Invited ade@example.com as Staff"
    target: Optional[str] = None   # what it was done to, e.g. "ade@example.com"
    result: Literal["success", "failed", "refused"]


class audit_log_page_out(BaseModel):
    items: List[audit_log_row_out]  # newest first
    next_cursor: Optional[str] = None  # older rows: ask again with this cursor; None at the first row


# Clinic settings (services.clinic_settings). Saved keys are never sent back: only who
# changed them and when.

class settings_changed_by_out(BaseModel):
    name: str                      # their name (username)
    email: Optional[str] = None


class dental_system_settings_out(BaseModel):
    provider: str                  # e.g. "opendental"
    name: str                      # how staff know it, e.g. "OpenDental"
    keys_saved: bool               # every key it needs is saved
    keys_changed_at: Optional[datetime] = None  # UTC
    keys_changed_by: Optional[settings_changed_by_out] = None  # None: not known, or no longer a member


class crm_settings_out(BaseModel):
    provider: str                  # e.g. "ghl"
    name: str                      # e.g. "GoHighLevel"
    location_id: Optional[str] = None
    calendar_id: Optional[str] = None  # not a key: shown so the team can see which calendar is used
    keys_saved: bool               # the key and the calendar are saved
    keys_changed_at: Optional[datetime] = None
    keys_changed_by: Optional[settings_changed_by_out] = None
    webhook_url: str
    webhook_secret_changed_at: Optional[datetime] = None
    webhook_secret_changed_by: Optional[settings_changed_by_out] = None
    old_webhook_secret_works_until: Optional[datetime] = None  # UTC; None: only the current one works


class clinic_settings_out(BaseModel):
    clinic_id: UUID
    clinic_name: str
    clinic_timezone: str
    can_edit: bool                 # the clinic's admins and managers; staff only see the page
    dental_system: dental_system_settings_out
    crm: crm_settings_out
    chair_map: Dict[str, List[operatorymap]]


def _key(value: str, name: str) -> str:
    value = value.strip()
    if not value or len(value) > 512:
        raise ValueError(f"{name} must contain 1 to 512 characters")
    return value


class dental_keys_in(BaseModel):
    developer_key: str
    customer_key: str

    @model_validator(mode="after")
    def valid_keys(self):
        self.developer_key = _key(self.developer_key, "developer_key")
        self.customer_key = _key(self.customer_key, "customer_key")
        return self


class crm_connection_in(BaseModel):
    """All three together: a calendar belongs to one location, and the key must reach both."""
    api_key: str
    location_id: str
    calendar_id: str               # the calendar appointments from OpenDental are booked on

    @model_validator(mode="after")
    def valid_connection(self):
        self.api_key = _key(self.api_key, "api_key")
        self.location_id = _key(self.location_id, "location_id")
        self.calendar_id = _key(self.calendar_id, "calendar_id")
        return self


class chair_map_in(BaseModel):
    chair_map: Dict[str, List[operatorymap]]

    @model_validator(mode="after")
    def valid_map(self):
        if not self.chair_map:
            raise ValueError("Map at least one status to a chair")
        check_chair_map(self.chair_map)
        return self


class clinic_details_in(BaseModel):
    """Leave out what does not change."""
    clinic_name: Optional[str] = None
    clinic_timezone: Optional[str] = None

    @model_validator(mode="after")
    def valid_details(self):
        if self.clinic_name is None and self.clinic_timezone is None:
            raise ValueError("Send clinic_name, clinic_timezone or both")
        if self.clinic_name is not None:
            self.clinic_name = _username(self.clinic_name)
        if self.clinic_timezone is not None:
            try:
                ZoneInfo(self.clinic_timezone)
            except (ZoneInfoNotFoundError, ValueError) as exc:
                raise ValueError("clinic_timezone must be an IANA timezone") from exc
        return self


class keys_saved_out(BaseModel):
    checked: bool                  # the provider accepted the keys; False: it could not be asked, saved unchecked
    message: str
    sync_restarted: bool = False   # the line was waiting for new OpenDental keys and starts again


class webhook_secret_rotate_in(BaseModel):
    stop_old_now: bool = False     # True when the old secret leaked: it stops at once


class webhook_secret_rotated_out(webhook_config_out):
    old_secret_works_until: Optional[datetime] = None  # UTC; None: the old one has stopped


class webhook_secret_stopped_out(BaseModel):
    stopped: bool                  # False: no old secret was still working


# Vendor payloads live with their adapters; still importable here for older imports.
from app.integrations.crm.ghl.schemas import (  # noqa: E402,F401  (re-exported)
    Webhook_requests, create_appointment_ghl, create_contact_ghl, update_appointment_ghl,
)
from app.integrations.practice.opendental.schemas import (  # noqa: E402,F401  (re-exported)
    Appointments_create, Appointments_update, create_commslogs, create_pop_ups,
)
