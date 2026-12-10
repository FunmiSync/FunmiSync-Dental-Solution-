"""Ask ToroForge and OpenDental, read-only, whether a stuck action really happened.

Each check answers with a Finding:
- HAPPENED  exactly one provider record matches, so its id is reused;
- NOT_DONE  the provider shows nothing after long enough that it would have shown;
- WAITING   nothing shows yet, but it is too early to call it not done;
- UNCLEAR   anything else (several matches, a near match, a provider error). A person decides.

The checks never write to a provider. reconciliation_service applies the answer.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, cast
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.errors import IncompleteAnswer
from app.infrastructure.providers.toroforge.exceptions import ToroForgeValidationError
from app.models.entities import (
    Appointments, ExternalOperation, Patients, PaymentTransaction, RegisteredClinics, Wallet, WalletTransfer,
    WalletTransferStatus,
)
from app.security.encryption import decode_json_secret
from app.services.billing.funding_fees import amounts_toroforge_may_report
from app.services.billing.toroforge_records import wallet_amount_minor
from app.services.billing.money import coerce_amount_decimal, to_amount_minor
from app.services.billing_service import money_amount_string
from app.services.clinic_time import zone
from app.services.external_operations import stored_request

HAPPENED, NOT_DONE, WAITING, UNCLEAR = "happened", "not_done", "waiting", "unclear"

# Silence from a provider only means "not done" once this much time has passed:
# Toronet and OpenDental show a completed action within minutes.
NOT_DONE_AFTER = timedelta(hours=1)
# OpenDental answers or gives up within seconds (our client stops waiting after 15), so a
# booking or patient that is still missing after this long was not created. A shorter wait
# matters here: the clinic's later changes to that appointment wait until it is settled.
PRACTICE_NOT_DONE_AFTER = timedelta(minutes=10)
OPENDENTAL_NOT_DONE_AFTER = PRACTICE_NOT_DONE_AFTER  # its old name, kept for existing imports
# A patient search that cannot be read in full: never matched from part of it.
TOO_MANY_PATIENTS = "The dental system has more patients with this last name and birth date than can be read"
# A booking that timed out may have landed and then been moved by staff before anyone looked.
# Look for appointments entered this long before it was sent: the dental system's clock and
# ours may differ, and erring early only means a person checks.
ENTERED_MARGIN = timedelta(hours=1)
# Toronet's clock and ours can differ slightly; accept records this much older than our row.
CLOCK_SKEW = timedelta(minutes=2)
# Newest transactions read from Toronet. If all of them are newer than the transfer,
# older history was cut off and "nothing found" proves nothing.
TRANSFER_HISTORY_SIZE = 100


@dataclass(frozen=True)
class Finding:
    outcome: str
    evidence: str
    fields: dict[str, str] = field(default_factory=dict)


def as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def parse_provider_time(value: Any) -> datetime | None:
    try:
        return as_utc(datetime.fromisoformat(str(value).replace("Z", "+00:00")))
    except ValueError:
        return None


def same_address(left: Any, right: str) -> bool:
    return str(left or "").strip().lower() == right.strip().lower()


def amount_minor_or_none(value: Any, currency: str) -> int | None:
    """Exact minor units, or None when the amount is missing or has fractional cents."""
    if value is None:
        return None
    try:
        return to_amount_minor(amount=coerce_amount_decimal(value), currency=currency)
    except ToroForgeValidationError:
        return None


def money(amount_minor: int, currency: str) -> str:
    return f"{money_amount_string(amount_minor=amount_minor, currency=currency)} {currency}"


def not_done_or_wait(age: timedelta, evidence: str, *, after: timedelta = NOT_DONE_AFTER) -> Finding:
    if age < after:
        wait = "an hour" if after == timedelta(hours=1) else f"{int(after.total_seconds() // 60)} minutes"
        return Finding(WAITING, f"{evidence} so far; it is closed as not done once it is {wait} old")
    return Finding(NOT_DONE, evidence)


def _requested(request: dict) -> tuple:
    """(patient id, chair, start "YYYY-MM-DD HH:MM:SS") of a stored create request, in either
    shape: the core's (patient_id, chair, start), or the OpenDental body (PatNum, Op,
    AptDateTime) the journal kept before the dental-system port existed."""
    patient = request.get("patient_id", request.get("PatNum"))
    chair = request.get("chair", request.get("Op"))
    start = str(request.get("start") or request.get("AptDateTime") or "")[:19]
    return patient, chair, start


def appointment_to_look_for(request: dict | None) -> tuple[int, date] | None:
    """(chair, day) to read from the dental system for a create request; None if its details were not kept."""
    if not request:
        return None
    patient, chair, start = _requested(request)
    if not start or chair in (None, "") or patient in (None, ""):
        return None
    try:
        return int(chair), datetime.strptime(start[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def is_same_patient(match, *, first_name, last_name, birth_date) -> bool:
    """The identity rule for patients: first name, last name and birth date all agree, ignoring
    case and spacing. match: a PatientMatch from the dental system."""
    def normalized(value):
        return " ".join(str(value or "").casefold().split())
    return (normalized(match.first_name) == normalized(first_name)
            and normalized(match.last_name) == normalized(last_name)
            and match.birth_date == birth_date)


def patient_to_look_for(request: dict | None) -> tuple[str, str] | None:
    """(last name, birth date) to search the dental system by for a stored patient-create
    request; None if its details were not kept."""
    if not request or not request.get("LName") or not request.get("Birthdate"):
        return None
    return request["LName"], request["Birthdate"]


def created_patient_finding(matches: list, request: dict, age: timedelta) -> Finding:
    """Did a patient create that timed out add the patient it sent? Used by the automatic check
    and by patient matching. Judged by the request kept in the journal, never by the CRM's
    current details, which may have been corrected since. matches: the dental system's
    patients with the request's last name and birth date."""
    candidates = [match for match in matches or [] if is_same_patient(
        match, first_name=request.get("FName"), last_name=request["LName"], birth_date=request["Birthdate"])]
    if len(candidates) == 1 and candidates[0].patient_id:
        return Finding(HAPPENED, f"The dental system has the patient: PatNum {candidates[0].patient_id}",
                       {"PatNum": str(candidates[0].patient_id)})
    if candidates or matches:
        return Finding(UNCLEAR, "The dental system has similar patients; a person must pick one")
    return not_done_or_wait(age, "The dental system has no such patient", after=PRACTICE_NOT_DONE_AFTER)


def created_appointment_finding(bookings: list, request: dict, age: timedelta) -> Finding:
    """Did a create that timed out land in the dental system? Used by the automatic check and
    by the booking itself. bookings: the ChairBookings of that chair and day."""
    patient, _, when = _requested(request)
    matches = [booking for booking in bookings or []
               if str(booking.patient_id) == str(patient)
               and booking.start.strftime("%Y-%m-%d %H:%M:%S") == when and booking.appointment_id]
    if len(matches) == 1:
        return Finding(HAPPENED, f"The dental system has the appointment at {when}: AptNum {matches[0].appointment_id}",
                       {"AptNum": str(matches[0].appointment_id)})
    if matches:
        return Finding(UNCLEAR, f"The dental system has {len(matches)} appointments for this patient at {when}")
    return not_done_or_wait(age, f"The dental system has no appointment for this patient at {when}",
                            after=PRACTICE_NOT_DONE_AFTER)


async def look_elsewhere_for_patient(db: AsyncSession, clinic: RegisteredClinics, not_found: Finding, request: dict,
                                     *, sent_at: datetime,
                                     read_patient_bookings: Callable[[int], Awaitable[list | None]]) -> Finding:
    """A booking missing from the slot it was made in is only not done if it is nowhere else.

    Called once the slot check says NOT_DONE. Reads all of the patient's appointments: any
    entered since the booking was sent (or with no entry time) that this app did not book
    itself could be the missing one, moved by staff, so a person decides. Otherwise, and
    only then, it was not made. read_patient_bookings: the PracticeSystem's
    patient_bookings, called the caller's way."""
    patient = _requested(request)[0]
    try:
        patient_id = int(patient)
    except (TypeError, ValueError):
        return Finding(UNCLEAR, f"{not_found.evidence}; the patient's number is unreadable, so a person must check")
    bookings = await read_patient_bookings(patient_id)
    if bookings is None:
        return Finding(UNCLEAR, f"{not_found.evidence}, and the patient's other appointments could not all be "
                                "read; a person must check")
    # The dental system's times are the clinic's local wall-clock times.
    since = as_utc(sent_at).astimezone(zone(clinic.clinic_timezone)).replace(tzinfo=None) - ENTERED_MARGIN
    recent = [booking for booking in bookings
              if booking.appointment_id and (booking.entered_at is None or booking.entered_at >= since)]
    ours = set((await db.scalars(select(Appointments.AptNum).where(
        Appointments.clinic_id == clinic.id,
        Appointments.AptNum.in_([booking.appointment_id for booking in recent])))).all()) if recent else set()
    unexplained = [booking for booking in recent if booking.appointment_id not in ours]
    if unexplained:
        numbers = ", ".join(str(booking.appointment_id) for booking in unexplained[:5])
        return Finding(UNCLEAR, f"{not_found.evidence}, but it has {len(unexplained)} other appointment(s) for this "
                                f"patient entered since the booking was sent (AptNum {numbers}). Staff may have "
                                "moved it there: a person must check")
    return Finding(NOT_DONE, f"{not_found.evidence}, nor any other appointment for this patient since it was sent")


def history_reaches_back(records: list[dict], since: datetime) -> bool:
    """True when Toronet returned everything since `since`, not just the newest page."""
    if len(records) < TRANSFER_HISTORY_SIZE:
        return True
    times = [parse_provider_time(record.get("EV_Time")) for record in records]
    return any(when is not None and when < since for when in times)


class ProviderChecks:
    """Read-only provider questions for each kind of stuck action."""

    def __init__(self, db: AsyncSession, *, transfers, payments, tns, keystore,
                 practice_for: Callable[[RegisteredClinics], Any]) -> None:
        self.db = db
        self.transfers = transfers          # ToroForgeWalletTransferClient
        self.payments = payments            # ToroForgePaymentClient
        self.tns = tns                      # ToroForgeTNSClient
        self.keystore = keystore            # ToroForgeKeyStoreClient
        self.practice_for = practice_for    # the clinic's PracticeSystem (app.integrations.practice)

    async def check(self, item) -> Finding:
        if item.kind == "funding_start":
            return await self.funding_start(item, await self.db.get(PaymentTransaction, item.id))
        if item.kind == "unfinished_transfer":
            return await self.unfinished_transfer(item, await self.db.get(WalletTransfer, item.id))
        operation = await self.db.get(ExternalOperation, item.id)
        check = {
            "wallet_transfer": self.wallet_transfer,
            "wallet_keystore": self.wallet_keystore,
            "wallet_tns": self.wallet_tns,
            "wallet_password_rotation": self.wallet_password_rotation,
            "patient_create": self.patient_create,
            "appointment_create": self.appointment_create,
        }.get(item.action)
        if operation is None or check is None:
            return Finding(UNCLEAR, "Not checked automatically; a person must check the provider")
        return await check(item, operation)

    # ------------------------------------------------------------ ToroForge

    async def wallet_transfer(self, item, operation: ExternalOperation) -> Finding:
        transfer = await self.db.get(WalletTransfer, UUID(operation.operation_key.split("#", 1)[0].split(":", 1)[1]))
        return await self.transfer_on_toronet(item, transfer)

    async def unfinished_transfer(self, item, transfer: WalletTransfer | None) -> Finding:
        """A pending transfer with no unknown call in the journal: the journal's own record
        when it has one, else Toronet."""
        operation = await self.db.scalar(select(ExternalOperation).where(
            ExternalOperation.operation_key == f"wallet-transfer:{transfer.id}").limit(1)) if transfer else None
        if operation is not None and operation.state == "succeeded":
            return Finding(HAPPENED, "The journal holds ToroForge's confirmation; it was never applied")
        if operation is not None and operation.state == "failed":
            return Finding(NOT_DONE, "The journal records that ToroForge refused it; it was never closed")
        return await self.transfer_on_toronet(item, transfer)

    async def transfer_on_toronet(self, item, transfer: WalletTransfer | None) -> Finding:
        """Did the money move? The treasury's own history on Toronet says (owner, 2026-12-09): one
        line from the treasury to this clinic, of this amount, since it was sent, whose id no other
        transfer of ours holds. Its TX_ID is then reused. "Not sent" takes two proofs: no such line
        after an hour, and the treasury's balance on Toronet still holding the money."""
        sender = await self.db.get(Wallet, transfer.from_wallet_id) if transfer else None
        receiver = await self.db.get(Wallet, transfer.to_wallet_id) if transfer else None
        if not (sender and receiver and sender.external_wallet_address and receiver.external_wallet_address):
            return Finding(UNCLEAR, "The transfer or its wallet addresses are missing")
        sender_address, receiver_address = sender.external_wallet_address, receiver.external_wallet_address
        since = as_utc(transfer.created_at) - CLOCK_SKEW

        records = await self.transfers.get_dollar_transactions(address=sender_address, count=TRANSFER_HISTORY_SIZE)
        seen = await self.seen_on_toronet(records, transfer, sender_address, receiver_address)
        if isinstance(seen, Finding):
            return seen
        to_receiver, matches = seen

        amount = money(transfer.amount_minor, transfer.currency)
        if len(matches) == 1:
            return Finding(HAPPENED, f"Toronet shows {amount} from {sender_address} to {receiver_address}: {matches[0]}",
                           {"TX_ID": matches[0]})
        if matches:
            return Finding(UNCLEAR, f"Toronet shows {len(matches)} transfers of {amount} to this clinic; a person must pick one")
        if to_receiver:
            return Finding(UNCLEAR, "Toronet shows a transfer to this clinic with a different amount or an already used id")
        if not history_reaches_back(records, since):
            return Finding(UNCLEAR, "The treasury has too many recent transactions to be sure; a person must check")
        evidence = f"No transfer from {sender_address} to {receiver_address} on Toronet since {since:%Y-%m-%d %H:%M} UTC"
        if item.age < NOT_DONE_AFTER:
            return Finding(WAITING, f"{evidence} so far; it is closed as not sent once it is an hour old and the "
                                    "treasury's balance shows the money is still there")
        return await self.treasury_still_holds(transfer, sender, records, evidence)

    async def late_arrival(self, transfer: WalletTransfer) -> Finding:
        """A transfer closed as not sent, still watched for a day: does Toronet show it made after
        all? HAPPENED with its TX_ID for one line nobody else holds; UNCLEAR for several; NOT_DONE
        while there is none."""
        sender = await self.db.get(Wallet, transfer.from_wallet_id)
        receiver = await self.db.get(Wallet, transfer.to_wallet_id)
        if not (sender and receiver and sender.external_wallet_address and receiver.external_wallet_address):
            return Finding(UNCLEAR, "The transfer or its wallet addresses are missing")
        sender_address, receiver_address = sender.external_wallet_address, receiver.external_wallet_address
        records = await self.transfers.get_dollar_transactions(address=sender_address, count=TRANSFER_HISTORY_SIZE)
        seen = await self.seen_on_toronet(records, transfer, sender_address, receiver_address)
        if isinstance(seen, Finding):
            return seen
        matches = seen[1]
        amount = money(transfer.amount_minor, transfer.currency)
        if len(matches) == 1:
            return Finding(HAPPENED, f"Toronet now shows {amount} from {sender_address} to {receiver_address}: "
                                     f"{matches[0]}", {"TX_ID": matches[0]})
        if matches:
            return Finding(UNCLEAR, f"Toronet now shows {len(matches)} transfers of {amount} to this clinic")
        return Finding(NOT_DONE, "Still no such transfer on Toronet")

    async def seen_on_toronet(self, records: list[dict], transfer: WalletTransfer, sender_address: str,
                              receiver_address: str):
        """(the lines from the treasury to this receiver since the transfer was sent, the ids of those
        of its amount that no other transfer of ours holds), or an unclear Finding when a line to
        this receiver has no readable time."""
        since = as_utc(transfer.created_at) - CLOCK_SKEW
        to_receiver = []
        for record in records:
            if not (same_address(record.get("EV_From"), sender_address) and same_address(record.get("EV_To"), receiver_address)):
                continue
            when = parse_provider_time(record.get("EV_Time"))
            if when is None:
                return Finding(UNCLEAR, "Toronet returned a transfer to this clinic without a readable time")
            if when >= since:
                to_receiver.append(record)

        hashes = [str(record.get("EV_Hash") or "").strip() for record in to_receiver]
        claimed = set((await self.db.scalars(select(WalletTransfer.external_transaction_id).where(
            WalletTransfer.id != transfer.id,
            WalletTransfer.external_transaction_id.in_([value for value in hashes if value])))).all())
        matches = [value for record, value in zip(to_receiver, hashes)
                   if value and value not in claimed
                   and amount_minor_or_none(record.get("EV_Value"), transfer.currency) == transfer.amount_minor]
        return to_receiver, matches

    async def treasury_still_holds(self, transfer: WalletTransfer, sender: Wallet, records: list[dict],
                                   evidence: str) -> Finding:
        """The second proof of "not sent": Toronet's balance for the treasury is what our records
        say it holds with this transfer not made. Our balance only changes when a transfer or a
        deposit is confirmed, so the treasury's other transfers still waiting are taken out when
        Toronet shows them made. Anything else is for a person: we never guess about money."""
        sender_address = cast(str, sender.external_wallet_address)
        balance = amount_minor_or_none(await self.transfers.get_dollar_balance(address=sender_address),
                                       transfer.currency)
        if balance is None:
            return Finding(UNCLEAR, f"{evidence}, and ToroForge gave no readable balance for the treasury")
        others = (await self.db.scalars(select(WalletTransfer).where(
            WalletTransfer.from_wallet_id == sender.id, WalletTransfer.id != transfer.id,
            WalletTransfer.status == WalletTransferStatus.PENDING))).all()
        moved = 0
        for other in others:
            receiver = await self.db.get(Wallet, other.to_wallet_id)
            seen = (await self.seen_on_toronet(records, other, sender_address, receiver.external_wallet_address)
                    if receiver is not None and receiver.external_wallet_address else None)
            if (seen is None or isinstance(seen, Finding) or len(seen[1]) > 1
                    or not history_reaches_back(records, as_utc(other.created_at) - CLOCK_SKEW)):
                return Finding(UNCLEAR, f"{evidence}, and another transfer from the treasury is still being confirmed: "
                                        "a person must check its balance")
            moved += other.amount_minor if seen[1] else 0
        expected = sender.cached_balance_minor - moved
        if balance == expected:
            return Finding(NOT_DONE, f"{evidence}, and Toronet shows the treasury still holds it: "
                                     f"{money(balance, transfer.currency)}, as our records expect")
        return Finding(UNCLEAR, f"{evidence}, but Toronet shows the treasury holds {money(balance, transfer.currency)}, "
                                f"not the {money(expected, transfer.currency)} our records expect: a person must check")

    async def funding_start(self, item, payment: PaymentTransaction | None) -> Finding:
        wallet = await self.db.get(Wallet, payment.wallet_id) if payment else None
        if not (wallet and wallet.external_wallet_address):
            return Finding(UNCLEAR, "The payment or its wallet address is missing")
        address, currency = wallet.external_wallet_address, payment.currency.strip().upper()
        created = as_utc(payment.created_at)
        config = self.payments.client.config
        records = await self.payments.get_payments_for_address(
            admin=config.admin, adminpwd=config.adminpwd, address=address,
            start_date=(created - timedelta(days=1)).date().isoformat(),
            end_date=(datetime.now(timezone.utc) + timedelta(days=1)).date().isoformat())

        same = [record for record in records
                if same_address(record.get("TX_Address"), address)
                and str(record.get("TX_Currency") or "").strip().upper() == currency
                and wallet_amount_minor(record, currency) in amounts_toroforge_may_report(payment)
                and str(record.get("TX_ID") or "").strip()]
        txids = [str(record["TX_ID"]).strip() for record in same]
        linked = set((await self.db.scalars(select(PaymentTransaction.external_payment_id).where(
            PaymentTransaction.external_payment_id.in_(txids)))).all())
        free = [txid for txid in txids if txid not in linked]

        amount = money(payment.amount_minor, currency)
        if len(free) == 1:
            return Finding(HAPPENED, f"ToroForge has a payment of {amount} for this wallet: {free[0]}", {"TX_ID": free[0]})
        if free:
            return Finding(UNCLEAR, f"ToroForge has {len(free)} unlinked payments of {amount}; a person must pick one")
        return not_done_or_wait(item.age, f"ToroForge has no unlinked payment of {amount} for this wallet")

    async def wallet_keystore(self, item, operation: ExternalOperation) -> Finding:
        wallet = await self.db.get(Wallet, operation.resource_id)
        if wallet is None or wallet.external_wallet_address:
            return Finding(UNCLEAR, "The wallet is missing or already has an address; a person must check")
        # The address never came back, so no one could have paid into a key made by this
        # call and its name was never registered. Starting again is safe.
        return not_done_or_wait(item.age, "No address came back from ToroForge")

    async def wallet_tns(self, item, operation: ExternalOperation) -> Finding:
        wallet = await self.db.get(Wallet, operation.resource_id)
        if not (wallet and wallet.external_wallet_username and wallet.external_wallet_address):
            return Finding(UNCLEAR, "The wallet's name or address is missing")
        username, address = wallet.external_wallet_username, wallet.external_wallet_address
        registered_to = await self.tns.get_address_for_name(username=username)
        if registered_to and same_address(registered_to, address):
            return Finding(HAPPENED, f"TNS name {username} points to this wallet", {"address": address, "username": username})
        if registered_to:
            return Finding(UNCLEAR, f"TNS name {username} points to a different address; a person must check")
        return not_done_or_wait(item.age, f"TNS name {username} is not registered")

    async def wallet_password_rotation(self, item, operation: ExternalOperation) -> Finding:
        wallet = await self.db.get(Wallet, operation.resource_id)
        new_password = (decode_json_secret(operation.secrets_encrypted) or {}).get("new_password")
        if not (wallet and wallet.external_wallet_address and new_password):
            return Finding(UNCLEAR, "The wallet address or the new password is missing")
        if await self.keystore.verify_key(address=wallet.external_wallet_address, password=new_password):
            return Finding(HAPPENED, "ToroForge accepts the new password")
        # The old password still working does not prove a delayed change failed.
        return Finding(UNCLEAR, "ToroForge does not accept the new password; a person must check")

    # ----------------------------------------------------------- OpenDental

    async def patient_create(self, item, operation: ExternalOperation) -> Finding:
        patient = await self.db.get(Patients, operation.resource_id)
        if patient is None:
            return Finding(UNCLEAR, "The patient row is missing")
        if patient.pat_num:
            return Finding(HAPPENED, f"A later attempt already linked OpenDental patient {patient.pat_num}",
                           {"PatNum": str(patient.pat_num)})
        request = stored_request(operation)
        lookup = patient_to_look_for(request)
        if lookup is None:
            return Finding(UNCLEAR, "Started before request details were kept; a person must check OpenDental")
        clinic = await self.db.get(RegisteredClinics, patient.clinic_id)
        if clinic is None:
            return Finding(UNCLEAR, "The clinic is missing")
        last_name, birth_date = lookup
        try:
            matches = await self.practice_for(clinic).find_patients(last_name=last_name, birth_date=birth_date)
        except IncompleteAnswer:
            # Not an error to try again on the next run: the list stays this long.
            return Finding(UNCLEAR, f"{TOO_MANY_PATIENTS}; a person must pick one")
        return created_patient_finding(matches, request, item.age)

    async def appointment_create(self, item, operation: ExternalOperation) -> Finding:
        request = stored_request(operation)
        lookup = appointment_to_look_for(request)
        if lookup is None:
            return Finding(UNCLEAR, "Started before request details were kept; a person must check OpenDental")
        clinic = await self.db.get(RegisteredClinics, UUID(operation.operation_key.split(":")[1]))
        if clinic is None:
            return Finding(UNCLEAR, "The clinic is missing")
        chair, day = lookup
        practice = self.practice_for(clinic)
        finding = created_appointment_finding(await practice.chair_bookings(chair, day) or [], request, item.age)
        if finding.outcome == NOT_DONE:
            finding = await look_elsewhere_for_patient(self.db, clinic, finding, request, sent_at=operation.created_at,
                                                       read_patient_bookings=practice.patient_bookings)
        return finding
