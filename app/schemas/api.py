from pydantic import BaseModel, EmailStr, ConfigDict, Field, model_validator
from app.domain import dental_systems
from datetime import date, time
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
import re
from datetime import datetime
from typing import Optional, Literal
from typing import Literal, List, Dict, Any, Union
from uuid import UUID



def _username(value):
    """A DSO's or clinic's name."""
    value = value.strip()
    if not value or len(value) > 128:
        raise ValueError("Name must contain 1 to 128 characters")
    return value


# A link, a web address or an email address, or markup: none belong in a person's name. Names
# go into emails to other people ("{name} invited you"), so they must not carry a link.
_LINK_OR_EMAIL = re.compile(r"@|<|>|://|www\.|\b[a-z0-9-]+\.[a-z]{2,}\b", re.IGNORECASE)


def full_name_value(value: str) -> str:
    """A person's full name as FumiSync keeps it: spaces tidied, 2 to 80 characters, and no link
    or email address inside (owner, 2026-12-08). Raises ValueError."""
    value = " ".join(value.split())
    if not 2 <= len(value) <= 80:
        raise ValueError("Full name must be 2 to 80 characters")
    if _LINK_OR_EMAIL.search(value):
        raise ValueError("A full name can't contain a link, an email address, or < >")
    return value


def _code(value: str) -> str:
    """The 6-digit code from an email, spaces allowed (people copy "123 456")."""
    value = "".join(value.split())
    if not re.fullmatch(r"\d{6}", value):
        raise ValueError("Enter the 6-digit code from the email")
    return value


def _password(value):
    if not value.strip() or len(value.encode("utf-8")) > 72:
        raise ValueError("Password must be nonempty and at most 72 UTF-8 bytes")


def signer_title_value(value: str) -> str:
    """The job title of whoever signs a Business Associate Agreement ("Owner", "Practice
    manager"): spaces tidied, 2 to 80 characters, no link or email address inside."""
    value = " ".join(value.split())
    if not 2 <= len(value) <= 80:
        raise ValueError("Job title must be 2 to 80 characters")
    if _LINK_OR_EMAIL.search(value):
        raise ValueError("A job title can't contain a link, an email address, or < >")
    return value


# FumiSync's agreements (app.domain.agreements, owner 2026-12-15). The version is the one the
# person read: an agreement in any other version is not recorded as accepted.
class agreement_in(BaseModel):
    """A person accepting their own Terms of Service or Privacy Policy."""
    document: Literal["terms", "privacy"]
    version: str = Field(max_length=20)


class baa_signature_in(BaseModel):
    """An admin signing the Business Associate Agreement for the DSO or standalone clinic they
    are registering. Their name and email come from their account."""
    version: str = Field(max_length=20)
    signer_title: str = Field(max_length=200)

    @model_validator(mode="after")
    def valid_title(self):
        self.signer_title = signer_title_value(self.signer_title)
        return self


class baa_for_business_in(baa_signature_in):
    """An admin signing the BAA for a business they already have: a DSO, or a clinic with no DSO."""
    business_type: Literal["dso", "clinic"]
    business_id: UUID


class accept_agreements_request(BaseModel):
    """What someone accepts on the one-time agreements screen: their own documents, and the BAA
    of each business they are an admin of that has not signed it yet."""
    accept: List[agreement_in] = Field(default_factory=list, max_length=2)
    baa: List[baa_for_business_in] = Field(default_factory=list, max_length=20)

    @model_validator(mode="after")
    def something_to_accept(self):
        if not self.accept and not self.baa:
            raise ValueError("Nothing to accept")
        return self


class agreement_ref_out(BaseModel):
    document: Literal["terms", "privacy"]
    version: str


class agreement_accepted_out(BaseModel):
    document: Literal["terms", "privacy"]
    version: str
    accepted_at: datetime


class my_agreements_out(BaseModel):
    """needed: the person's own documents they have not accepted in their current version.
    accepted: the last version of each they accepted, and when."""
    needed: List[agreement_ref_out]
    accepted: List[agreement_accepted_out]


class business_baa_out(BaseModel):
    """The Business Associate Agreement of the business a workspace belongs to: its DSO, or the
    clinic itself when it has no DSO."""
    business_type: Literal["dso", "clinic"]
    business_id: UUID
    business_name: str
    version: str                   # the version to sign now
    signed: bool                   # signed in that version
    can_sign: bool                 # this person is one of the business's admins
    signed_version: Optional[str] = None  # the last version signed, if any
    signed_by_name: Optional[str] = None
    signed_by_title: Optional[str] = None
    signed_at: Optional[datetime] = None






class webhook_response(BaseModel):
    status: int
    job_id: str
    message: str
    clinic: UUID
    crm_type: str


class installed_webhook_response(BaseModel):
    """What NexHealth's webhook is told: what became of its message (taken, written, resend,
    ignored, ...). Any 2xx tells it the message arrived."""
    outcome: str


class practice_webhook_response(BaseModel):
    """What the dental system's webhook is told: how many changes it sent, and how many joined the
    clinic's line (the rest cannot change anything in the CRM)."""
    status: int
    received: int
    queued: int
    clinic: UUID


class shared_practice_webhook_response(BaseModel):
    """What the webhook of a DSO's shared dental-system database is told: how many changes it sent,
    how many joined their clinics' lines, and how many were dropped because their clinic does not
    take changes (not registered, switched off, or its first load not finished)."""
    status: int
    received: int
    queued: int
    ignored: int
    dso: UUID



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
    full_name: Optional[str] = None  # empty: the name Google gives
    credential:str
    # The Terms of Service and Privacy Policy ticked on the sign-up form, saved with the account.
    agreements: List[agreement_in] = Field(default_factory=list, max_length=2)

    @model_validator(mode="after")
    def valid_identity(self):
        self.full_name = full_name_value(self.full_name) if self.full_name and self.full_name.strip() else None
        if not self.credential.strip():
            raise ValueError("Google credential is required")
        return self

class google_login_request(BaseModel):
    credential:str

##################################UserRegistration and clinic registration 
class usercreate(BaseModel):
    full_name: str
    email: EmailStr
    password: str

    @model_validator(mode="after")
    def valid_user(self):
        self.full_name = full_name_value(self.full_name)
        _password(self.password)
        return self


class signup_started_out(BaseModel):
    """The sign-up waits for its code: no account exists until the code is entered."""
    message: str
    email: EmailStr
    code_expires_in: int  # seconds the emailed code works
    resend_after: int     # seconds before another code can be asked for


class signup_verify_request(BaseModel):
    email: EmailStr
    code: str
    password: str  # the one typed at sign-up: only the person who chose it finishes the sign-up
    # The Terms of Service and Privacy Policy ticked on the sign-up form, saved with the account.
    agreements: List[agreement_in] = Field(default_factory=list, max_length=2)

    @model_validator(mode="after")
    def valid_code(self):
        self.code = _code(self.code)
        _password(self.password)
        return self


class email_request(BaseModel):
    email: EmailStr


class password_reset_request(BaseModel):
    email: EmailStr
    code: str
    new_password: str

    @model_validator(mode="after")
    def valid_reset(self):
        self.code = _code(self.code)
        _password(self.new_password)
        return self


class message_out(BaseModel):
    message: str


class my_password_code_out(BaseModel):
    """A code sent to the signed-in account's own email; sent_to is that email, masked."""
    message: str
    sent_to: str


class my_password_change_request(BaseModel):
    """The signed-in account's new password, with the code its email got. No email: the account is
    the one signed in (owner, 2026-12-16)."""
    code: str
    new_password: str

    @model_validator(mode="after")
    def valid_change(self):
        self.code = _code(self.code)
        _password(self.new_password)
        return self

class registerdso(BaseModel):
    name : str 
    # Do the DSO's clinics share one dental-system database (owner, 2026-12-08)? Then its changes
    # are sent once for all of them (services.shared_practice_changes): the DSO names the system,
    # and may type the computer that sends them now or later, on the DSO's settings.
    shares_practice_database: bool = False
    emr_type: Optional[str] = None       # the shared database's dental system, e.g. "opendental"
    computer_name: Optional[str] = None  # the computer that sends its changes (as dental_computer_in)
    # The Business Associate Agreement, signed by its creator for the DSO and all its clinics.
    baa: Optional[baa_signature_in] = None

    @model_validator(mode="after")
    def valid_name(self):
        self.name = _username(self.name)
        if not self.shares_practice_database:
            if (self.emr_type or "").strip() or (self.computer_name or "").strip():
                raise ValueError("emr_type and computer_name are only for clinics sharing one dental-system database")
            self.emr_type = self.computer_name = None
            return self
        self.emr_type = (self.emr_type or "").strip().lower()
        if not self.emr_type:
            raise ValueError("emr_type is required when the clinics share one dental-system database")
        self.computer_name = computer_name_value(self.computer_name)
        return self

class dsoout(BaseModel):
    id : UUID 
    name : str 
    shares_practice_database: bool = False
    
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
    emr_type: str                  # the clinic's dental system, e.g. "opendental"; the frontend offers only those we sync
    clinic_name : str
    clinic_number : int 
    clinic_timezone : str 
    # The dental system's keys, for a system the clinic connects with its own (OpenDental). None
    # for one reached through a program on the clinic's server (app.domain.dental_systems).
    od_developer_key : str = ""
    od_customer_key : str = ""
    crm_api_key : str 
    location_id : str 
    calendar_id : str 
    # Its chairs, mapped to CRM calendars. Not for a system reached through a program on the
    # clinic's server: its chairs are matched once it is connected (FumiSync can list them then).
    operatory_calendar_map : Dict[str, List[operatorymap]] = Field(default_factory=dict)
    # The computer that sends the dental system's changes (as dental_computer_in), if known now.
    # Not for a clinic of a DSO sharing one database: the DSO's computer sends them.
    computer_name: Optional[str] = None
    # A system reached through a program on the clinic's server: who installs it (clinic_it or
    # fumisync; for Dentrix Enterprise our install partner does, with the clinic's IT), and the IT contact
    # FumiSync's team works with: required when anyone but the clinic's own IT installs it alone.
    installer: Optional[str] = None
    it_name: Optional[str] = None
    it_email: Optional[EmailStr] = None
    it_phone: Optional[str] = None
    # A standalone clinic's Business Associate Agreement, signed by whoever registers it. A DSO's
    # clinic is covered by its DSO's: ignored there.
    baa: Optional[baa_signature_in] = None

    @model_validator(mode="after")
    def valid_clinic(self):
        self.clinic_name = _username(self.clinic_name)
        self.computer_name = computer_name_value(self.computer_name)
        installed = dental_systems.is_installed(self.emr_type)
        required = ("crm_type", "emr_type", "crm_api_key", "location_id", "calendar_id")
        for field in required + (() if installed else ("od_developer_key", "od_customer_key")):
            if not getattr(self, field).strip():
                raise ValueError(f"{field} is required")
        try:
            ZoneInfo(self.clinic_timezone)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError("clinic_timezone must be an IANA timezone") from exc
        if self.clinic_number < 0:
            raise ValueError("Clinic number and operatory mapping are invalid")
        if installed:
            return self._installed()
        if self.installer or self.it_name or self.it_email or self.it_phone:
            raise ValueError("installer and the IT contact are only for a dental system installed on the clinic's server")
        if not self.operatory_calendar_map:
            raise ValueError("Clinic number and operatory mapping are invalid")
        check_chair_map(self.operatory_calendar_map)
        return self

    def _installed(self):
        """A dental system reached through a program on the clinic's server: no keys, computer or
        chairs yet; who installs it, and the IT contact."""
        if self.od_developer_key.strip() or self.od_customer_key.strip() or self.computer_name:
            raise ValueError("This dental system connects through a program on the clinic's server: it takes no "
                             "keys and no computer name")
        self.od_developer_key = self.od_customer_key = ""
        self.operatory_calendar_map = {}  # matched once it is connected
        with_team = dental_systems.installed_with_team(self.emr_type)
        installer = (self.installer or (dental_systems.CLINIC_IT if with_team else "")).strip().lower()
        if installer not in dental_systems.INSTALLERS:
            raise ValueError("installer must be clinic_it or fumisync")
        if with_team and installer != dental_systems.CLINIC_IT:
            raise ValueError("Dentrix Enterprise is installed by our install partner's team with the clinic's IT "
                             "(installer clinic_it)")
        self.installer = installer
        self.it_name = (self.it_name or "").strip()[:120] or None
        self.it_phone = (self.it_phone or "").strip()[:40] or None
        if (with_team or installer == dental_systems.FUMISYNC_TEAM) and not (self.it_name and self.it_email):
            raise ValueError("The IT contact's name and email are required: they are who the program is installed with")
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
    broken_kind: Optional[str] = None  # why the CRM says a Broken one broke (no_show, cancelled), when it says
    new_patient: bool = False  # FumiSync added the patient to the dental system for this booking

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
    # The BAA of the business this workspace belongs to (its DSO, or a standalone clinic).
    baa: Optional[business_baa_out] = None



class workspace_ref(BaseModel):
    scope_type: Literal["dso", "clinic"]
    dso_id: Optional[UUID] = None
    clinic_id: Optional[UUID] = None


class change_full_name_request(BaseModel):
    """A person changing their own name on Settings > Profile (owner, 2026-12-09): the sign-up
    rules, 2 to 80 characters with no link or email address inside."""
    full_name: str = Field(max_length=200)

    @model_validator(mode="after")
    def valid_name(self):
        self.full_name = full_name_value(self.full_name)
        return self


class my_profile_out(BaseModel):
    full_name: str
    email: str


class my_workspaces_out(BaseModel):
    user_id: UUID
    workspace_count: int
    workspaces: List[workspace_item]
    default_workspace: Optional[workspace_ref] = None
    full_name: str
    email: Optional[str] = None
    # Their own Terms of Service and Privacy Policy: what is still to accept, and what was.
    agreements: Optional[my_agreements_out] = None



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
    # pending: a dental system that writes later (Dentrix and the others) took it; the clinic's
    # server has not written it yet. It becomes processed (Synced) or failed.
    status:Literal["queued", "processing", "retrying", "pending", "processed", "failed"]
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
    can_enable: bool = False  # switch it back on: the same people as switch it off (owner, 2026-12-09)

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


class dso_clinic_enabled_out(BaseModel):
    """A DSO's clinic switched back on (owner, 2026-12-09; services.clinic_switch_on).

    sync: catching_up (off 30 days or less: its dental system sends again every change made while
    it was off), starting_again (like a new clinic: its keys tested, then its appointments of the
    next 60 days copied), or already_on (it was on: nothing changed, nobody told). message: what
    happens, in the words the people told read."""
    id: UUID
    clinic_name: str
    status: Literal["active"]
    sync: Literal["catching_up", "starting_again", "already_on"]
    message: str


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


class change_team_member_role_request(BaseModel):
    """A member's new role. Admin is not one: the team's admin is who set it up."""
    role: Literal["manager", "staff"]




######Wallet creation 
class toroforge_wallet_create_request(BaseModel):
    """The wallet's name: shown on its pages, and need not be unique (its address is)."""
    name: str = Field(min_length=1, max_length=200)


class toroforge_wallet_create_response(BaseModel):
    """A balance in FumiSync's ledger (owner, 2026-12-10), with FumiSync's own address; no password or KYC."""
    wallet_id: UUID
    scope_type: Literal["clinic", "dso"]
    clinic_id: Optional[UUID] = None
    dso_id: Optional[UUID] = None
    name: str
    address: str
    status: str
    currency: str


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
    fee_minor: int = 0  # FumiSync's fee, paid on top (owner, 2026-12-09); ToroForge adds its own at checkout


class toroforge_funding_fee_out(BaseModel):
    """What a top-up costs, shown before it starts (owner, 2026-12-09): the amount that reaches the
    wallet and FumiSync's fee on top. No total: ToroForge adds its own fee on its payment page and
    does not say how much beforehand, so any total shown here would not match what is paid."""
    payment_type: Literal["card", "bank"]
    currency: str
    amount_minor: int
    fee_minor: int
    amount_display: str
    fee_display: str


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


class toroforge_wallet_funding_cancel_by_link_request(BaseModel):
    """The key the cancel link carries (owner, 2026-12-12): it stands in for a login, which the tab
    ToroForge's checkout brings the payer back to may not have."""
    key: str = Field(min_length=1, max_length=128)


class toroforge_wallet_funding_cancel_response(BaseModel):
    """What came of cancelling a top-up from ToroForge's checkout page (owner, 2026-12-10).

    outcome "cancelled": closed, no money taken (now, or before: cancelled, expired or failed).
    "added": ToroForge already had the payment, so it went into the wallet instead. "pending":
    not cancelled. Either ToroForge may have it (paid but not yet in the wallet, or a record
    FumiSync must check), or ToroForge could not be reached to say whether it was paid (review,
    2026-12-17: never "cancelled, no money was taken" without its answer); `message` says which.
    FumiSync keeps checking it: added if the money came, closed with no money taken if not."""
    payment_transaction_id: UUID
    outcome: Literal["cancelled", "added", "pending"]
    message: str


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
    name: str
    address: str  # FSW-XXXX-XXXX-XXXX: what a transfer to this wallet goes to
    auto_debit_enabled: bool 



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
    # What the treasury can send now: its balance (a transfer is done the moment it is saved).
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
    """to_address: the clinic's wallet address (FSW-XXXX-XXXX-XXXX); it must be that clinic's wallet."""
    to_address: str = Field(min_length=1, max_length=64)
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
    sender_new_cached_balance_minor: Optional[int] = None
    receiver_new_cached_balance_minor: Optional[int] = None
    reused: bool = False  # the same Idempotency-Key again: the transfer already made, not a new one







class notification_out(BaseModel):
    """One notification in the bell, as one person sees it.

    kind "sync_alert": a clinic's sync alert. problem is its code, message says what to fix,
    resolved_at is set once the problem is gone (the waiting CRM changes then went through).
    kind "clinic_switched_off": the clinic's DSO switched it off. message says who did it (and,
    to the DSO's team, where the DSO's shared sending goes); problem repeats the kind; never
    resolved. dso_id is set when it was sent to the DSO's team (link to the DSO's page), absent
    when sent to the clinic's own team (link to the clinic's page).
    kind "clinic_switched_on": the clinic's DSO switched it back on (same people, same links as
    clinic_switched_off). message says who, what happens to its appointments, and that what the
    CRM sent while it was off must be saved again there; never resolved.
    kind "transfer_update": older notices only (until 2026-12-10, when a transfer went through
    ToroForge): to the DSO's team, about a transfer ToroForge did not confirm at once. A transfer
    is now done the moment it is saved, so no new ones are written; never resolved.
    kind "wallet_topped_up": money came into a wallet the reader can see: someone else topped it up
    (the one who paid gets the receipt by email instead), or, to a DSO clinic's team, its DSO sent
    it ("Your DSO (Tola Adeyemi) sent $250.00 to Harbour's wallet."). message says which wallet, how
    much and from whom.
    kind "top_up_expired": to whoever started a top-up, when nobody paid it within an hour: it was
    closed and no money was taken (billing.top_up_confirmation). message says how much and which
    wallet; never resolved.
    kind "dental_server_connected": to the clinic's team, when FumiSync's team connected the server
    its dental system runs on (services.installed_settings): its chairs are to be matched to
    calendars on the clinic's settings (link there). Never resolved.
    kind "booking_not_written": to the clinic's team, when its dental system (Dentrix and the
    others, written by the program on the clinic's server) did not write a booking or change it had
    accepted, even once sent again (services.practice_writes). message says when the visit is and
    what to do; the sync log shows the patient (link there). Never resolved.
    kind "booking_unconfirmed": to the clinic's team, when whether its dental system wrote a booking
    or change it had accepted is still not known a day after the visit's time: the system never
    said, and reading it could not tell (services.practice_writes). Neither written nor failed: the
    sync log stays Pending, saying so. message says when the visit is and what to check; the sync
    log shows the patient (link there). Never resolved.
    kind "eligibility_to_fix": to the clinic's team, when a visit's insurance check ended needing a
    fix before the patient arrives (services.eligibility.notices): one notice per visit. message
    says when the visit is and what is wrong, never who the patient is; the clinic's Eligibility
    page shows that (link there). Never resolved: FumiSync takes it out of the bell by itself once
    the visit no longer needs fixing, is cancelled, or has passed.
    About the DSO's own wallet: dso_id is set and clinic_id and clinic_name are null (link to the
    DSO's wallet). About a stand-alone clinic's wallet: clinic_id is set (link to its wallet).
    Every other notification has a clinic_id and clinic_name."""
    id: UUID
    kind: Literal["sync_alert", "clinic_switched_off", "clinic_switched_on", "transfer_update",
                  "wallet_topped_up", "top_up_expired", "dental_server_connected",
                  "booking_not_written", "booking_unconfirmed", "eligibility_to_fix"] = "sync_alert"
    dso_id: Optional[UUID] = None
    clinic_id: Optional[UUID] = None
    clinic_name: Optional[str] = None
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


class notifications_cleared_out(BaseModel):
    """How many notices were taken out of the person's bell."""
    cleared: int


AuditCategory = Literal["organization", "team", "money", "settings", "support"]


class audit_log_row_out(BaseModel):
    """One row of a DSO's or a clinic's audit log. Who did it by name and email, never by id."""
    id: UUID                       # the row's own id (a key for the list), not a person's
    at: datetime                   # UTC
    who: str                       # their full name, or "FumiSync (automatic)" / "FumiSync support"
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
    name: str                      # their full name
    email: Optional[str] = None


class dental_changes_out(BaseModel):
    """The dental system's own changes, sent to FumiSync (services.practice_changes)."""
    computer_name: Optional[str] = None  # the computer that sends them, as the clinic typed it
    status: Literal["no_computer", "waiting_for_first_load", "connecting", "connected", "problem"]
    message: str                   # what the status means, for the clinic's team
    connected_at: Optional[datetime] = None    # UTC: since when it sends them
    last_change_at: Optional[datetime] = None  # UTC: when its last delivery arrived
    # The clinic's DSO sends them for all its clinics (services.shared_practice_changes): the
    # computer is the DSO's, and only its owner changes it, on the DSO's settings.
    shared: bool = False


class dental_system_settings_out(BaseModel):
    provider: str                  # e.g. "opendental"
    name: str                      # how staff know it, e.g. "OpenDental"
    keys_saved: bool               # every key it needs is saved
    keys_changed_at: Optional[datetime] = None  # UTC
    keys_changed_by: Optional[settings_changed_by_out] = None  # None: not known, or no longer a member
    changes: dental_changes_out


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


class first_load_out(BaseModel):
    """The clinic's start (services.first_load): its keys tested, then its dental system's
    appointments of the coming 60 days copied to its CRM."""
    # not_started: registered before this existed, saving its keys starts it; keys_wrong: the
    # message names the key a system said is not correct. loading: some still to go through,
    # even after the dental system started sending its changes. done: every one reached the CRM.
    # incomplete: tried to the end, failed of them never could (the sync log says which).
    stage: Literal["not_started", "testing_keys", "keys_wrong", "loading", "done", "incomplete"]
    message: str                   # what it means, for the clinic's team
    appointments: Optional[int] = None  # how many it copies, once read
    left: Optional[int] = None          # how many still wait their turn, or are tried again
    failed: Optional[int] = None        # how many stopped for good without reaching the CRM


class it_contact_out(BaseModel):
    name: Optional[str] = None
    email: str
    phone: Optional[str] = None


class install_settings_out(BaseModel):
    """A dental system reached through a sync program on the clinic's server
    (services.installed_settings): how far its setup has come. Times are UTC."""
    # install: its IT installs the program with the key. booked: it is installed on a session
    # (session_at: booked for then; None: being booked). chairs: connected, the clinic matches its
    # chairs. live: chairs matched; first_load says how the first load goes.
    stage: Literal["install", "booked", "chairs", "live"]
    installer: Literal["clinic_it", "fumisync"]
    with_team: bool                       # our install partner installs it with the clinic's IT (Dentrix Enterprise)
    it: Optional[it_contact_out] = None   # who the key is emailed to, and sessions are booked with
    install_key: Optional[str] = None     # in full until the clinic is connected; then None
    install_key_end: Optional[str] = None  # its last 4 characters, once FumiSync's team saved it
    download_url: Optional[str] = None    # the installer; None: FumiSync's team sends it
    registered_at: datetime
    key_saved_at: Optional[datetime] = None
    key_emailed_at: Optional[datetime] = None
    session_asked_at: Optional[datetime] = None
    session_at: Optional[datetime] = None
    linked_at: Optional[datetime] = None
    chairs_matched_at: Optional[datetime] = None
    loaded_at: Optional[datetime] = None      # the first load finished: changes are read since
    last_read_at: Optional[datetime] = None   # when the last read of its changes that worked began


class clinic_settings_out(BaseModel):
    clinic_id: UUID
    clinic_name: str
    clinic_timezone: str
    can_edit: bool                 # the clinic's admins and managers; staff only see the page
    dental_system: dental_system_settings_out
    crm: crm_settings_out
    chair_map: Dict[str, List[operatorymap]]
    first_load: first_load_out
    install: Optional[install_settings_out] = None  # only for a system installed on the clinic's server


class it_contact_in(BaseModel):
    name: str
    email: EmailStr
    phone: Optional[str] = None

    @model_validator(mode="after")
    def valid_contact(self):
        self.name = self.name.strip()[:120]
        if not self.name:
            raise ValueError("name is required")
        self.phone = (self.phone or "").strip()[:40] or None
        return self


class install_ask_in(BaseModel):
    """What FumiSync's team should know: good times, who to call."""
    note: Optional[str] = None

    @model_validator(mode="after")
    def valid_note(self):
        self.note = (self.note or "").strip()[:500] or None
        return self


class installed_chair_out(BaseModel):
    id: int
    code: str                      # as the dental system names it, e.g. "OP1"
    name: str                      # its display name, else its code
    active: bool                   # False: switched off there (listed only while mapped)
    calendar_id: Optional[str] = None  # the calendar it books onto now; None: books nothing


class installed_named_out(BaseModel):
    id: Union[int, str]
    name: str


class installed_chairs_out(BaseModel):
    system: str
    crm: str
    chairs: List[installed_chair_out]
    dentists: List[installed_named_out]
    calendars: Optional[List[installed_named_out]] = None  # None: the CRM did not list them, ask for ids
    chosen_dentists: Dict[str, int]  # {calendar id: dentist id}


class installed_chair_in(BaseModel):
    chair: int
    calendar_id: Optional[str] = None  # None or "": the chair books nothing from the CRM


class installed_chairs_in(BaseModel):
    chairs: List[installed_chair_in]
    dentists: Dict[str, int]       # {calendar id: dentist id}, for every calendar a chair books onto

    @model_validator(mode="after")
    def valid_choices(self):
        seen = set()
        for item in self.chairs:
            if item.chair <= 0 or item.chair in seen:
                raise ValueError("Each chair once, by its positive id")
            seen.add(item.chair)
            item.calendar_id = (item.calendar_id or "").strip() or None
            if item.calendar_id and len(item.calendar_id) > 200:
                raise ValueError("calendar_id is too long")
        if not any(item.calendar_id for item in self.chairs):
            raise ValueError("Choose a calendar for at least one chair")
        cleaned = {}
        for calendar, dentist in self.dentists.items():
            if not calendar.strip() or dentist <= 0:
                raise ValueError("Dentists are chosen by calendar id and positive dentist id")
            cleaned[calendar.strip()] = dentist
        self.dentists = cleaned
        return self

    def chosen(self) -> dict[int, str]:
        return {item.chair: item.calendar_id for item in self.chairs if item.calendar_id}


class installed_chairs_saved_out(BaseModel):
    started: bool                  # the first load started: the page shows how it goes
    message: str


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


# A Windows computer name: letters, digits, "-", "_" and "."; no spaces (so never "All Workstations").
_COMPUTER_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}")


def computer_name_value(name: str | None) -> str | None:
    """A computer name as it is saved: checked, in capitals, as Windows gives it; None when blank."""
    name = (name or "").strip()
    if name and not _COMPUTER_NAME.fullmatch(name):
        raise ValueError("computer_name must be 1 to 63 letters, digits, '-', '_' or '.', with no spaces")
    return name.upper() or None


class dental_computer_in(BaseModel):
    """The computer that sends the dental system's changes (OpenDental: the server running its
    API Service). Kept in capitals, as Windows gives it. None or "": remove it."""
    computer_name: Optional[str] = None

    @model_validator(mode="after")
    def valid_computer_name(self):
        self.computer_name = computer_name_value(self.computer_name)
        return self


class dso_dental_system_in(BaseModel):
    """A DSO's dental system (services.dso_dental_settings), set by its owner: do its clinics share
    one database, which system it is, and the computer that sends its changes (None or "": none
    yet). Separate databases: each clinic types its own computer, and emr_type and computer_name
    are not sent."""
    shares_practice_database: bool
    emr_type: Optional[str] = None
    computer_name: Optional[str] = None

    @model_validator(mode="after")
    def valid_dental_system(self):
        self.emr_type = (self.emr_type or "").strip().lower() or None
        self.computer_name = computer_name_value(self.computer_name)
        if not self.shares_practice_database and (self.emr_type or self.computer_name):
            raise ValueError("emr_type and computer_name are only for clinics sharing one dental-system database")
        return self


class dso_dental_system_out(BaseModel):
    """A DSO's dental system, on its settings: shared or not, and its one sending when shared."""
    dso_id: UUID
    shares_practice_database: bool
    can_edit: bool                      # only the DSO's owner changes it
    emr_type: Optional[str] = None      # the shared database's system; None when not shared
    name: Optional[str] = None          # how staff call it, e.g. "OpenDental"
    changes: Optional[dental_changes_out] = None  # the one sending; None when not shared


class dso_dental_system_saved_out(BaseModel):
    shares_practice_database: bool
    connected: bool                     # the dental system sends its changes now
    message: str


class dental_computer_saved_out(BaseModel):
    connected: bool                # the dental system sends its changes from that computer now
    message: str


class keys_saved_out(BaseModel):
    checked: bool                  # the provider accepted the keys; False: it could not be asked, saved unchecked
    message: str
    sync_restarted: bool = False   # the line was waiting for new OpenDental keys and starts again


class webhook_secret_rotated_out(webhook_config_out):
    message: str                   # the old secret has stopped: paste this one into the CRM workflow now


###########  DASHBOARD (the Overview; services.dashboard_service says what each number means)
class dashboard_totals_out(BaseModel):
    bookings: int
    previous_bookings: int
    booked_crm: int                # booked in the CRM: marketing
    booked_practice: int           # booked in the dental system: the front desk
    booked_unknown: int            # both systems had it before FumiSync
    booked_while_closed: int       # at weekends, or before 8 AM or from 6 PM, clinic time
    booked_while_closed_by_crm: int
    show_rate: float | None        # percent; None: no visit to count yet
    previous_show_rate: float | None
    show_rate_crm: float | None
    show_rate_practice: float | None
    counted: int                   # the visits show_rate is worked out from (showed, no-shows, late cancels)
    counted_crm: int               # ... show_rate_crm's
    counted_practice: int          # ... show_rate_practice's
    no_shows: int
    previous_no_shows: int
    freed_minutes: int             # no-shows and late cancels
    refilled_minutes: int
    lost_minutes: int
    previous_lost_minutes: int


class dashboard_day_out(BaseModel):
    date: date                     # day i of the period; previous_*: day i of the period before
    booked_crm: int
    booked_practice: int
    booked_unknown: int
    previous_booked: int
    showed: int
    missed: int                    # no-shows and late cancels
    previous_showed: int
    previous_missed: int
    no_shows: int
    previous_no_shows: int
    freed_minutes: int
    refilled_minutes: int


class visit_outcomes_out(BaseModel):
    showed: int
    no_show: int
    late_cancel: int               # cancelled in the 24 hours before its time
    cancelled: int                 # cancelled earlier, or not known when
    not_marked: int                # still Scheduled after its time


class dashboard_outcomes_out(BaseModel):
    all: visit_outcomes_out
    crm: visit_outcomes_out
    practice: visit_outcomes_out


class dashboard_heat_cell_out(BaseModel):
    weekday: int                   # 0 Monday .. 6 Sunday
    band: int                      # 0 before 10 AM, 1 10-12, 2 12-2 PM, 3 2-4 PM, 4 from 4 PM
    visits: int
    missed: int


class dashboard_lead_time_out(BaseModel):
    bucket: Literal["same_week", "1_2_weeks", "3_4_weeks", "5_plus_weeks"]
    visits: int
    missed: int


class dashboard_first_visits_out(BaseModel):
    new_patient: bool
    booked_by: Literal["crm", "practice"]
    visits: int
    showed: int


class dashboard_patterns_out(BaseModel):
    days: int                      # always the last 90 days, whatever the range
    visits: int
    heatmap: List[dashboard_heat_cell_out]
    lead_time: List[dashboard_lead_time_out]
    first_visits: List[dashboard_first_visits_out]


class dashboard_call_reason_out(BaseModel):
    code: str                      # missed_often, missed_last, moved, booked_ahead, first_visit
    text: str
    strong: bool


class dashboard_call_out(BaseModel):
    appointment_id: UUID
    start: str                     # the clinic's wall-clock time, YYYY-MM-DDTHH:MM
    minutes: int
    patient_name: str
    phone: Optional[str] = None
    booked_by: Optional[str] = None
    reasons: List[dashboard_call_reason_out]


class clinic_dashboard_out(BaseModel):
    clinic_id: UUID
    clinic_name: str
    timezone: Optional[str] = None
    days: int
    start: date
    end: date
    data_since: Optional[date] = None  # the earliest visit FumiSync holds for the clinic
    crm_name: str
    practice_name: str
    totals: dashboard_totals_out
    daily: List[dashboard_day_out]
    outcomes: dashboard_outcomes_out
    patterns: dashboard_patterns_out
    call_list: List[dashboard_call_out]  # the next 7 days, soonest first
    updated_at: datetime               # when the oldest of its numbers were read
    refreshing: bool = False           # a newer copy is being made: ask again in a few seconds


class dso_dashboard_clinic_out(BaseModel):
    clinic_id: UUID
    clinic_name: str
    status: Literal["active", "disabled"]
    attention: Optional[str] = None
    totals: dashboard_totals_out
    daily_bookings: List[int]


class dso_dashboard_out(BaseModel):
    """Totals only: no patient is named anywhere in it (owner, 2026-12-15)."""
    dso_id: UUID
    days: int
    start: date
    end: date
    totals: dashboard_totals_out
    daily: List[dashboard_day_out]
    patterns: dashboard_patterns_out
    clinics: List[dso_dashboard_clinic_out]
    updated_at: datetime               # when the oldest of its numbers were read
    refreshing: bool = False           # a newer copy is being made: ask again in a few seconds


# ------------------------------------------------------------------ eligibility settings

class npi_registered_out(BaseModel):
    """What the national NPI registry showed for a number: the name insurers know it by."""
    name: str
    kind: Literal["organisation", "individual"]   # a practice, or one dentist in their own name
    speciality: Optional[str] = None               # what it is registered as first
    address: Optional[str] = None                  # where it practises


class eligibility_permission_out(BaseModel):
    """The admin's permission the clinic's checks run under: kept for good."""
    given_by: str
    role: Optional[str] = None
    given_at: datetime
    npi: str
    npi_name: str
    terms_version: str


class eligibility_settings_out(BaseModel):
    """A clinic's Settings, Eligibility (services.eligibility.settings). enabled false with no npi:
    never switched on (show the switch-on card); enabled false with an npi: switched off, with the
    number and the permission kept.

    available: FumiSync can read insurance from the clinic's dental system (false: say so, offer
    nothing). can_switch: the reader is the clinic's admin, who alone switches eligibility on or
    off and changes the NPI. can_edit: the reader may change the other settings and choose
    insurers (admins and managers). terms_version: the eligibility terms to show and to send back
    as agreed. registered: what the national registry showed for the NPI when it was allowed.
    insurers_to_choose: how many of the clinic's insurers wait for a person to say which they are.
    write_back: the day an insurer confirms a patient's coverage is also written to the patient's
    plan in the dental system. write_back_available: FumiSync can write it to this clinic's system
    (false: show the switch as not available for dental_system; write_back is then false)."""
    available: bool
    enabled: bool
    can_switch: bool
    can_edit: bool
    dental_system: str
    terms_version: str
    automatic: bool
    check_hour: int
    check_hours: List[int]
    bell: bool
    morning_email: bool
    write_back: bool
    write_back_available: bool
    npi: Optional[str] = None
    registered: Optional[npi_registered_out] = None
    permission: Optional[eligibility_permission_out] = None
    insurers_to_choose: int


class npi_lookup_out(BaseModel):
    """The national registry's answer for a number someone typed. found false: it holds no such
    number. active false: it holds it as deactivated; insurers refuse it. permission_on_record:
    the clinic already allowed this number on the current terms, so nothing is asked again."""
    npi: str
    found: bool
    active: bool
    name: Optional[str] = None
    kind: Optional[Literal["organisation", "individual"]] = None
    speciality: Optional[str] = None
    address: Optional[str] = None
    permission_on_record: bool


class eligibility_switch_on_in(BaseModel):
    """terms_version: the version of the eligibility terms the admin ticked the box for; leave it
    out only when the clinic already allowed this NPI (npi_lookup_out.permission_on_record)."""
    npi: str = Field(min_length=1, max_length=20)
    automatic: bool = True
    terms_version: Optional[str] = Field(default=None, max_length=20)


class eligibility_npi_in(BaseModel):
    npi: str = Field(min_length=1, max_length=20)
    terms_version: Optional[str] = Field(default=None, max_length=20)


class eligibility_settings_in(BaseModel):
    """Leave out what does not change."""
    automatic: Optional[bool] = None
    check_hour: Optional[Literal[6, 7, 8]] = None   # the clinic's own morning
    bell: Optional[bool] = None
    morning_email: Optional[bool] = None
    write_back: Optional[bool] = None

    @model_validator(mode="after")
    def something_to_change(self):
        if all(value is None for value in (self.automatic, self.check_hour, self.bell, self.morning_email,
                                           self.write_back)):
            raise ValueError("Send automatic, check_hour, bell, morning_email or write_back")
        return self


class insurer_choice_out(BaseModel):
    """An insurer as the clearinghouse knows it. checks: whether it can carry eligibility checks
    there (needs_enrolment and not_supported: FumiSync cannot check with it yet)."""
    ref: str
    payer_id: str
    name: str
    checks: Literal["supported", "needs_enrolment", "not_supported"]


class clinic_insurer_out(BaseModel):
    """An insurer as the clinic's dental system has it (name, electronic_id), and which of the
    clearinghouse's it is. state to_choose or not_found: a person has to say; offered holds the
    nearest FumiSync found. matched_by person: someone chose it."""
    id: UUID
    name: str
    electronic_id: Optional[str] = None
    state: Literal["matched", "to_choose", "not_found"]
    matched_by: Optional[Literal["id", "name", "person"]] = None
    insurer: Optional[insurer_choice_out] = None
    offered: List[insurer_choice_out] = []


class clinic_insurers_out(BaseModel):
    """Those waiting for a choice first."""
    items: List[clinic_insurer_out]


class insurer_choices_out(BaseModel):
    """The clearinghouse's insurers nearest to what was searched for, nearest first."""
    items: List[insurer_choice_out]


class insurer_choice_in(BaseModel):
    """The insurer chosen: ref and payer_id as an insurer_choice_out gave them."""
    payer_ref: str = Field(min_length=1, max_length=40)
    payer_id: str = Field(default="", max_length=40)


class insurer_chosen_out(clinic_insurer_out):
    """visits_checked: how many coming visits that waited on this choice are being checked now."""
    visits_checked: int


# ------------------------------------------------------------------ the Eligibility page

EligibilityStatus = Literal["covered", "fix", "waiting", "no_answer", "not_checked", "checking", "no_insurance",
                            "self_pay", "unchecked"]


class eligibility_result_out(BaseModel):
    """A check's result in the clinic team's words (services.eligibility.page). status: covered;
    fix (the insurer said no, could not match what is on file, or did not say: headline, detail
    and steps say what to do, fixed_by who can); waiting (nobody answered yet, asked again at
    retry_at); no_answer (nobody answered, and FumiSync stopped asking); not_checked (FumiSync
    could not ask); checking (asked for, not answered yet); no_insurance (no dental plan on file);
    self_pay (a person said the patient pays themselves); unchecked (no check yet).

    Every time is the clinic's own wall-clock time, as text ("2026-12-16T08:30"), with no
    timezone: show it as it is. holder: who holds the plan, seen from the patient (self, spouse,
    child, other_adult, other). checked_by: who pressed Check; nobody when FumiSync checked by
    itself."""
    status: EligibilityStatus
    check_id: Optional[UUID] = None
    insurer: Optional[str] = None
    holder: Optional[str] = None
    headline: Optional[str] = None
    detail: Optional[str] = None
    steps: List[str] = []
    fixed_by: Optional[Literal["front_desk", "admin"]] = None
    checked_at: Optional[str] = None
    checked_by: Optional[str] = None
    retry_at: Optional[str] = None


class eligibility_visit_out(eligibility_result_out):
    """One booked visit and where its check stands. check_at: when FumiSync checks it by itself,
    for a visit with no check yet at a clinic with automatic checks (a time already past: at its
    next look, minutes away)."""
    appointment_id: UUID
    patient_name: str
    new_patient: bool
    day: date
    starts_at: Optional[str] = None
    check_at: Optional[str] = None


class eligibility_quick_check_out(eligibility_result_out):
    """A Quick check: someone with no visit. status checking: read it again in a few seconds
    (GET quick-checks/{id}) until it is anything else. patient_ref: the dental system's own id
    for someone on file (POST people/{patient_ref}/quick-check checks them again); null for
    someone typed from a card, whose words speak of the card and not of the dental system."""
    id: UUID
    name: str
    asked_at: Optional[str] = None
    patient_ref: Optional[str] = None


class eligibility_day_out(BaseModel):
    """One day of the strip: how many booked visits, and how many stand where (counts, by
    eligibility_result_out.status). checks_at: when FumiSync checks the day's unchecked visits by
    itself, while that is still to come."""
    day: date
    visits: int
    counts: Dict[str, int]
    checks_at: Optional[str] = None


class eligibility_page_out(BaseModel):
    """The Eligibility page, for the clinic's own team. enabled false: eligibility is not switched
    on (Settings, Eligibility), and nothing else is filled. available false: FumiSync cannot read
    insurance from the clinic's dental system.

    days: the strip, from today or from start. day: the day whose visits are listed. to_fix: the
    coming visits that need fixing, soonest first, whichever day they are on (to_fix_total: all
    of them, when more than are sent). recent: the newest Quick checks. now, today: the clinic's
    own clock."""
    available: bool
    enabled: bool
    dental_system: str
    automatic: bool
    check_hour: int
    today: date
    now: str
    day: date
    days: List[eligibility_day_out]
    can_go_back: bool
    to_fix: List[eligibility_visit_out]
    to_fix_total: int
    visits: List[eligibility_visit_out]
    recent: List[eligibility_quick_check_out]


class eligibility_day_checked_out(BaseModel):
    """asked: how many of the day's visits had no check and are being checked now."""
    asked: int


class eligibility_to_fix_out(BaseModel):
    """count: how many coming visits need fixing before the patient arrives (the page's to_fix_total)."""
    count: int


class eligibility_person_out(BaseModel):
    """Someone in the clinic's dental system. patient_ref: the system's own id for them, as text."""
    patient_ref: str
    name: str
    birth_date: Optional[date] = None


class eligibility_people_out(BaseModel):
    """more: the dental system has more people than are listed; narrow the search."""
    items: List[eligibility_person_out]
    more: bool


def _card_name(value: str) -> str:
    """A name as printed on an insurance card: spaces tidied, 1 to 60 characters."""
    value = " ".join(value.split())
    if not 1 <= len(value) <= 60:
        raise ValueError("A name must be 1 to 60 characters")
    return value


class eligibility_card_person_in(BaseModel):
    """A person as their insurance card names them."""
    first_name: str
    last_name: str
    birth_date: date

    @model_validator(mode="after")
    def as_on_the_card(self):
        self.first_name, self.last_name = _card_name(self.first_name), _card_name(self.last_name)
        if not date(1900, 1, 1) <= self.birth_date <= date.today():
            raise ValueError("Enter the date of birth as it is on the card")
        return self


class eligibility_quick_check_in(BaseModel):
    """A Quick check of someone who is not in the dental system, typed from their insurance card.
    payer_ref, payer_id: the insurer, as an insurer_choice_out gave it (ref, payer_id).
    policyholder and relationship: only when the plan is someone else's; relationship is how the
    patient is related to them. Nothing typed here is kept: only the result is."""
    patient: eligibility_card_person_in
    member_id: str = Field(min_length=2, max_length=40)
    payer_ref: str = Field(min_length=1, max_length=40)
    payer_id: str = Field(min_length=1, max_length=40)
    policyholder: Optional[eligibility_card_person_in] = None
    relationship: Optional[Literal["SPOUSE", "CHILD", "OTHER_ADULT"]] = None

    @model_validator(mode="after")
    def whose_plan(self):
        if (self.policyholder is None) != (self.relationship is None):
            raise ValueError("Send policyholder and relationship together, or neither")
        return self


class eligibility_history_item_out(eligibility_result_out):
    """One check that was asked for. kind visit: about a booked visit on visit_on; quick: someone
    with no visit."""
    id: UUID
    kind: Literal["visit", "quick"]
    name: str
    visit_on: Optional[date] = None
    asked_at: Optional[str] = None


class eligibility_history_next_out(BaseModel):
    """Where a page of checks ended: send both back to read on."""
    before: datetime
    after_id: UUID


class eligibility_history_out(BaseModel):
    """The clinic's checks, the newest first. next: empty on the last page."""
    items: List[eligibility_history_item_out]
    next: Optional[eligibility_history_next_out] = None


# Vendor payloads live with their adapters; still importable here for older imports.
from app.integrations.crm.ghl.schemas import (  # noqa: E402,F401  (re-exported)
    Webhook_requests, create_appointment_ghl, create_contact_ghl, update_appointment_ghl,
)
from app.integrations.practice.opendental.schemas import (  # noqa: E402,F401  (re-exported)
    Appointments_create, Appointments_update, create_commslogs, create_pop_ups,
)
