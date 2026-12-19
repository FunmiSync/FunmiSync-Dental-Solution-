# Eligibility checks with Stedi: what we learned before building

Read on 2026-12-15 from Stedi's public docs (sources at the end). Field names, URLs, error codes and test patients marked **(checked)** were compared word for word against Stedi's pages. Everything else is from Stedi's pages but summarised, or marked as a question to confirm.

Nothing here is built yet. Product rules come first, because they decide how we use the API.

---

## 1. Our product rules (owner, 2026-12-15)

- **One paid check per visit, never two.**
  - A visit booked more than 2 days ahead is checked once, on the **last working day before the visit**, so a Monday visit is checked on Friday (owner, 2026-12-15). Staff are there to fix a ✗ before the patient arrives.
  - A visit booked 2 days or less ahead is checked when it is booked. That is its one check.
  - If the insurer sends a coverage end date before the visit, the check fails and gives the reason ("Coverage ends Dec 31, visit is Jan 10").
  - Extra paid checks happen only when staff press **Check again** after fixing something, or when a visit moves to a new date.
  - A **Quick check** for the same person inside that window counts as their check.
- **Answer shown to staff:** covered or not covered, plus a plain-words reason and what to fix. No benefit amounts (owner rule from 2026-12-07; still open for Quick check).
- **What we keep:** the result, the reason and when it was checked. Never the member ID or benefits.
- **Where the patient's insurance comes from:** the clinic's dental system: OpenDental (`GET /familymodules/{PatNum}/Insurance`), and Dentrix, Dentrix Enterprise and Eaglesoft through NexHealth (`GET /insurance_coverages`); see section 3. The clinic NPI comes from clinic settings.
- **Who sees names:** only the clinic's own team. The DSO sees counts per clinic.

---

## 2. Account and money

### Plans (https://www.stedi.com/pricing, https://www.stedi.com/docs/healthcare/billing)

| Plan | What it is |
|---|---|
| Sandbox (free) | Test API keys and mock checks only. Nothing reaches a real insurer. |
| Pay as you go | No monthly minimum, no per-provider fees, no per-payer fees. Signed BAA included. |
| Custom | Volume pricing; contact sales. |

The old free "Basic" plan (100 free checks a month) no longer appears on the pricing page.

### Price per eligibility check, by monthly volume across the whole account

| Checks this month | Price each |
|---|---|
| 1–250 | $0.30 |
| 251–3,500 | $0.15 |
| 3,501–10,000 | $0.10 |
| 10,001+ | $0.08 |

- "Each unit is billed at the price of the tier it falls into." So the first 250 checks each month cost $0.30, the next ones $0.15, and so on.
- **Example:** one clinic with 25 visits a day is about 550 checks a month, or 250 × $0.30 + 300 × $0.15 = **about $120 a month**. Volume is counted across all our clinics together, so the per-check price falls as we grow.
- A few insurers add their own fee, passed on at cost.
- Insurance discovery (finding an unknown insurer from name, date of birth and SSN) is priced separately: $1.50 down to $0.65.
- An eligibility PDF costs $0.05.

### Checks we are not charged for (https://www.stedi.com/docs/healthcare/intro-eligibility-checks, "Billing for eligibility checks")

- Every check sent with a test key (test mode).
- Checks the insurer answers with error `42` (can't answer now) or `80` (no answer).
- Checks that fail with `79` (problem reaching the insurer).
- Any call that returns an HTTP 4xx or 5xx.

Every other answer is billed, including "member not found" (`75`) and "wrong member ID" (`72`). Each retry that reaches the insurer is presumably its own charge (to confirm with Stedi).

### Paying (https://www.stedi.com/docs/healthcare/billing)

- Prepaid credit. The first top-up is at least $25.
- Auto-recharge can be set: trigger at $10 or more, recharge $25 or more.
- **At a $0 balance, access stops at once and API calls fail.** We must keep auto-recharge on, or every check fails.
- Invoices are monthly. A month with no checks costs nothing.

### One Stedi account for all clinics (confirmed 2026-12-15)

FumiSync uses **one** Stedi account (the owner's) for every clinic. Clinics don't need their own Stedi accounts. Each check names the clinic by putting **that clinic's NPI** in `provider.npi`.

**Proof:**
- **Stedi's docs:** "Instead of using a single Stedi account to manage transactions and enrollments across all providers, you can set up an integrated account for each provider or practice." Source: https://www.stedi.com/docs/healthcare/integrated-account-overview
  - One account across all providers is the normal way.
  - Separate accounts per practice ("integrated accounts") are an optional extra. We don't use them.
- **The pricing page:** "no per-provider fees" and "Unlimited providers and transaction enrollments".
- **The Customer Agreement** (https://legal.stedi.com/legal/customer-agreement) allows using Stedi "to provide Customer's own products and services to its customers and other End Users".

**The one condition** is in the same agreement: we may "submit transactions only for healthcare providers that have authorized Customer, directly or indirectly, to submit them". Stedi's NPI page says the same: "our Customer Agreement requires that you have legal authority to use an NPI with Stedi."
- So each clinic must agree to FumiSync checking eligibility under its NPI.
- This goes in our clinic terms, next to the BAA, and the clinic accepts it when switching eligibility on.

**What sharing one account means:**
- All clinics' checks count toward one monthly volume, so the price per check falls as we grow.
- They all draw on one prepaid balance, which FumiSync pays. How we charge each clinic is our decision (still open).
- They share the 50-checks-at-once limit.
- The Stedi portal can filter checks by NPI, which helps when answering a clinic's support question.

### Upgrading from sandbox

1. In the Stedi portal side menu, click **Upgrade account**.
2. Choose pay as you go, add a card, and fund the first $25 or more.
3. Accept the BAA (https://legal.stedi.com/legal/baa, version 2.1, effective 2026-11-19). The pages don't show where in the portal it is accepted, so ask Stedi support if it isn't obvious.

Review or approval time is not documented.

### API keys (https://www.stedi.com/docs/healthcare/api-reference)

- **Two kinds:**
  - A **test** key is made with the portal's Test mode toggle on. It only accepts the mock requests in section 6 and is free.
  - A **production** key reaches real insurers and is billed.
- **Creating one:** in the portal, go to Developer → API keys → Generate new API key. The key is shown once only.
- **Expiry:** keys don't expire. To revoke one, delete it.
- **Permissions:** a production key keeps the permissions of the person who created it.
- **Header:** `Authorization: <key>`. The older `Authorization: Key <key>` still works, and Stedi's mock examples use it. **(checked)**
- **Our rule:** keys go in `.env` locally and in Render's Environment settings. Never in code, chat or logs.

### Support

Every paid account gets a shared Slack or Microsoft Teams channel, plus email. Typical reply is under 10 minutes in business hours. Raise limits and ask the questions in section 8 there.

---

## 3. Sending a check

### Endpoint **(checked)**

```
POST https://healthcare.us.stedi.com/2026-06-01/eligibility-check
Authorization: <api key>
Content-Type: application/json
```

This is the redesigned JSON endpoint Stedi recommends for new work. The older `2024-04-01/change/medicalnetwork/eligibility/v3` endpoint is no longer developed, and its field names differ (`tradingPartnerServiceId`, `dependents[]`, `controlNumber`). Don't mix the two.

The redesigned endpoint **rejects unknown fields**. It returns 400 instead of ignoring them.

### Request body

- **Required:**
  - `payerId`: Stedi's primary payer ID, Stedi ID or any alias, as a string. Keep leading zeros (`00540`, not `540`).
  - `provider`: we send only `{ "npi": "<clinic NPI>" }`. Stedi recommends leaving the name out, and then uses the name on the NPI's public record.
  - `subscriber`: the policyholder.
    - `memberId`: always send it when we have it.
    - `dateOfBirth`: `YYYY-MM-DD`.
    - `name.person.firstName` / `lastName`: exactly as on the card. Suffixes like Jr. go in `suffix`, not in `lastName`. No titles.
    - `gender` (`MALE` / `FEMALE`) only if an insurer asks for it.
    - SSN goes in `subscriber.additionalInformation.ssn` (not top level).
- **Optional:**
  - `dependent`: see "Patient is not the policyholder" below.
  - `encounter.services`: `[{ "system": "STC", "value": "35" }]`. Code 35 is "Dental Care". Without it Stedi uses 30 (medical), and many dental insurers then return nothing useful. Send one code per request.
  - `encounter.dates.service`: see "Which date to ask about" below.
  - `externalPatientId`: Stedi recommends it on every request. We should send our own opaque id, never a patient name.
- **Never put these characters in any field:** `~ * : ^ >`.

### Minimal dental check (shape **(checked)** against Stedi's dental mock request)

```json
{
  "payerId": "62308",
  "provider": { "npi": "1999999984" },
  "subscriber": {
    "memberId": "U3141592653",
    "dateOfBirth": "1996-05-05",
    "name": { "person": { "firstName": "Jaguar", "lastName": "Dent" } }
  },
  "encounter": { "services": [{ "system": "STC", "value": "35" }] }
}
```

### Patient is not the policyholder (for example a child or spouse)

- **The patient has their own member ID** (often the policyholder's ID with `01` or `02` on the end): send the patient as `subscriber` and leave `dependent` out.
- **The patient has no member ID of their own:** send the policyholder as `subscriber` and the patient as `dependent`. The dependent needs:
  - `name.person.firstName` and `lastName`;
  - `dateOfBirth`, because many insurers fail without it;
  - `relationToSubscriber`: `SPOUSE`, `CHILD` or `OTHER_ADULT`.

  Only one dependent is allowed per check.
- **Error `77`** means the policyholder was found but the dependent wasn't. If the patient has their own ID, resend them as `subscriber`.
- **From OpenDental:** the relationship on the patient's plan tells us which case applies, and `InsSub.SubscriberID` is the member ID.

### Which date to ask about

- With no `encounter.dates.service`, the insurer answers for **today** in its own time zone.
- Stedi recommends dates "up to 12 months in the past or up to the end of the current month". Insurers don't have to answer for later dates. Some reply with `62` (date not allowed) or `63` (future date). **(checked)**
- **Our rule:**
  - **The visit is in the current month:** send the visit date.
  - **The visit is next month** (only possible near the end of a month, because we check 1–2 days ahead): leave the date out, so the insurer answers for today, then apply our end-date rule. This avoids a billed `62`/`63` and a second paid check.

### Payer ID from OpenDental's carrier

- OpenDental stores the carrier's electronic ID (`Carrier.ElectID`), the ID clinics use with their claims clearinghouse.
- **Payer search (checked live with the test key, 2026-12-17):** `GET https://healthcare.us.stedi.com/2024-04-01/payers/search?query=<name or id>&coverageTypes=dental&pageSize=20`, with the same `Authorization` header as a check. It is free and names no patient.
  - `pageSize` must be 10 to 100 (3 was refused with HTTP 400). We ask for 20.
  - We do **not** send `eligibilityCheck=SUPPORTED`: an insurer Stedi lists but cannot check should be found and shown as "not checked", not look unknown.
- **Answer fields (checked):** `items[]` of `{score, matches, payer}`; `payer` has:
  - `stediId`: never changes. We store it (`clinic_insurers.payer_ref`).
  - `primaryPayerId`: the id a check names the insurer by ("you can use it as the payerId in subsequent eligibility check requests"). Stored as `payer_id`.
  - `aliases[]`: every id the insurer goes by, old ones included. A clinic's `ElectID` is usually one of these.
  - `displayName`, `names[]`, `coverageTypes[]`.
  - `transactionSupport.eligibilityCheck`: `SUPPORTED`, `NOT_SUPPORTED` or `ENROLLMENT_REQUIRED`.
- **The search is loose (checked):** a name no insurer has still returns results (a made-up "Zzyzx Mutual Dental Plan" returned every insurer with "Mutual" in its name). So nothing is taken from the order or the score.
- **Our rule (built, `app/domain/insurers.py`):**
  1. The carrier's `ElectID` equals one of an insurer's ids exactly, and one dental insurer has it (several: the one whose name is the carrier's).
  2. Else the carrier's name equals an insurer's `displayName` or one of its `names` exactly, ignoring case, punctuation and spacing.
     When several insurers go by that name, the one whose own `displayName` it is (seen live: "Cigna" is also one of Loyal American's `names`).
  3. Else nobody is guessed: the nearest five are kept and the clinic's admin chooses once.
- **Tried live on 15 sample carrier names:** 11 matched; the rest, such as "Delta Dental", "BCBS" and "Out of Network Insurance", were offered for a person to choose, which is right (each could be several companies, or none). `tools.eligibility insurer "<name>" --id <id>` shows the decision for any carrier.
- Most insurers need no enrollment for eligibility. A payer marked `ENROLLMENT_REQUIRED` needs each clinic enrolled first, which takes 1–30 days. We send it no check and show "not checked".
- **When it is matched (built):** not all at once when a clinic connects (an OpenDental database can hold thousands of old carriers). Each carrier is matched the first time a patient with it is checked, then remembered per clinic. An unmatched one is searched again after a day (Stedi adds insurers daily), or at once when its name or id changes in OpenDental.

### Insurance on file in OpenDental (fields read from its API documentation)

- `GET /familymodules/{PatNum}/Insurance` (API 21.4+): one row per plan. We read:
  - `PatPlanNum` (the plan's id on this patient; step 6 writes "last verified" against it), `Ordinal` (1 = primary), `IsMedical`, `IsPending` (the words "true"/"false").
  - `Subscriber` (the policyholder's PatNum), `SubscriberID` (the member ID), `Relationship` (Self, Spouse, Child, Employee, HandicapDep, SignifOther, InjuredPlaintiff, LifePartner, Dependent).
  - `PatID`: "an optional patient ID which overrides Subscriber ID on eclaims". When set, the patient has a member ID of their own and is asked about by it.
  - `CarrierNum`, `CarrierName`, `GroupNum`. **No `ElectID` and no dates** in this answer.
- `GET /carriers/{CarrierNum}` (API 24.4.5+): `CarrierName`, `ElectID`. An older OpenDental refuses this address; the carrier is then matched by the name on the plan.
- `GET /inssubs/{InsSubNum}` has `DateEffective` and `DateTerm`. Not used: the insurer's own dates decide.
- Relationships insurers have a word for in a check: spouse, child, and other adult (LifePartner, SignifOther). The rest are sent without one.
- Cost: 2 to 4 requests per check (plans, patient, the policyholder when the plan is someone else's, the carrier the first time or when a person asked). OpenDental allows about one request a second per database.
- **Not verified against a real OpenDental yet:** these field names come from the documentation. The first real clinic's rows should be looked at before step 7.

### Insurance on file in Dentrix, Dentrix Enterprise and Eaglesoft (through NexHealth)

Read from NexHealth's documentation and then **checked live on its sandbox (a Dentrix practice) on 2026-12-17**: 130 coverages, 5 plans.

- `GET /insurance_coverages?subdomain=&patient_id=` (active ones by default; a patient NexHealth does not have is a 404). Every field was filled on all 130 rows:
  - `id`, `patient_id`, `plan_id`, `subscriber_num` (the member ID), `insurance_type` (`dental`, `medical`, `vision`).
  - `priority`: the lowest is the primary. The sandbox uses 0 for the primary and 1 for the secondary.
  - `subscription_relation`: self, spouse, child, employee, handicap_dep, signif_other, injured_plaintiff, life_partner, dependent, other.
  - `effective_date`, `expiration_date`, `active`. Not used: the insurer's own dates decide.
- `GET /insurance_coverages/{id}` adds `subscriber {id, name, date_of_birth}`. `subscriber.id` is a patient record: its name and birth date equalled `GET /patients/{id}` on every row compared.
- `GET /insurance_plans/{id}`: `name` is the insurer's name ("Aetna", "Cigna"), `payer_id` its electronic id (made-up numbers in the sandbox), plus `group_num` and `employer_name`. A practice has one plan per employer, so the same insurer appears on many plans.
- **Must be switched on for real clinics.** NexHealth's documentation: it reads financial data from a practice "only on request"; email developers@nexhealth.com to turn it on for the API key. Sandbox locations have it on. What a real clinic returns before that (an empty list, or a refusal) is not known: check on the first one.
- **No write-back.** The stable API has no insurance write and no eligibility endpoint; the beta's insurance writes are not for verification dates. Step 6 applies to OpenDental only.
- **Delay.** A server system is read every 10 to 15 minutes, so a correction made in Dentrix reaches a check after the next sync.
- **Limits.** 50 requests a second for the whole key; these reads are 2 to 5 per check.
- **Not seen in the sandbox:** a patient on someone else's plan (all 130 are held by their own patient, including the 26 marked "employee"), a plan without a `payer_id`, and a dependent with a member ID of their own (NexHealth has no field for one).

---

## 4. Reading the answer

### Shape (redesigned endpoint)

- **Top level:** `id` (`ec_…`), `payer`, `subscriber`, `dependent`, `plans[]`, `errors[]`, `warnings[]`.
- **`plans[].benefits.statuses[]`:** `status`, `coverageLevel`, `service` (`system`, `value`, `definition`), `dates`, `network`, `messages`.
- **Plan dates:** `subscriber.dates.plan.start` / `.end`, and `subscriber.dates.eligibility.start` / `.end`. For a dependent, read `dependent.dates.*`. Format `YYYY-MM-DD`. **`end` is optional and often missing for ongoing coverage.**
- **Benefit dates:** `statuses[].dates.benefit.start` / `.end`. Stedi's own dental example has a plan running January–December, but dental coverage starting July 1. **Use the dental line's own dates when they're present, not the plan's.**
- **`errors[]`:** `code`, `description`, `followupAction`, `location`, `possibleResolutions`.
  - `location` is one of `ENVELOPE`, `PAYER`, `PROVIDER`, `SUBSCRIBER`, `SUBSCRIBER_BENEFITS`, `DEPENDENT` or `DEPENDENT_BENEFITS`.
  - Insurer errors come back with **HTTP 200**, so always read `errors[]`.

### Status values **(checked)**

`ACTIVE_COVERAGE`, `ACTIVE_FULL_RISK_CAPITATION`, `ACTIVE_SERVICES_CAPITATED`, `ACTIVE_SERVICES_CAPITATED_TO_PRIMARY_CARE_PROVIDER`, `ACTIVE_PENDING_INVESTIGATION`, `INACTIVE`, `INACTIVE_PENDING_ELIGIBILITY_UPDATE`, `INACTIVE_PENDING_INVESTIGATION`

### Proposed rule for "covered on the visit date"

1. `errors[]` is empty, or holds only warnings.
2. A `statuses[]` entry for dental (STC `35`, or a dental CDT code) has a status starting with `ACTIVE_`, other than `ACTIVE_PENDING_INVESTIGATION`.
3. The visit date is inside that entry's `dates.benefit` if present. Otherwise it is inside `dates.plan` / `dates.eligibility`. **A missing end date means no end was sent, not that coverage has ended.**
4. **Not covered:**
   - `INACTIVE`;
   - any end date before the visit (reason: "Coverage ends {end}, visit is {date}");
   - a start date after the visit (for example a waiting period).
5. **Not a ✗, shown as "Insurer unsure":** `*_PENDING_*` statuses, and `cannotProcess` (the insurer couldn't answer). The insurer didn't say no. No automatic re-check (one-check rule). Staff can press Check again or phone the insurer.
6. If an insurer sends dental and medical plans together, use only the dental entries.
7. **Dental Care listed as not covered** (`plans[].benefits.nonCovered[]` with STC `35`) and no dental status line saying active: not covered, even when the plan's general line (STC `30`) is active. This is a medical plan entered as the dental one. One dental service listed as not covered (for example orthodontics, STC `38`) does not count.
8. **Benefits with no status line:** Stedi says a benefit named for a service means active coverage for it. We count only the lists that say what the plan pays (`coInsurance`, `coPayment`, `deductible`, `outOfPocket`, `limitations`, `unlimited`, `costContainment`), never `nonCovered` or `exclusions`.
9. **`cannotProcess` beside an active line** is covered: insurers answer a code they group under another with "cannot process" plus the code they prefer.

**Built 2026-12-17** as `app/domain/eligibility.py` (`read`). The README section "Insurance eligibility" describes the code.

Stedi: an eligibility answer "isn't a guarantee of payment". Coverage can also be cancelled after the check.

### Error codes → what staff see (codes and meanings **(checked)**)

| Code | Insurer's meaning | Plain words for staff | What happens |
|---|---|---|---|
| `42` | Unable to respond at current time | "{Insurer} isn't answering right now" | Retry automatically (see section 5). Not billed. |
| `80` | No response received | same | Retry automatically. Not billed. |
| `79` | Invalid participant identification (problem reaching this insurer) | "We couldn't reach {insurer}" | Don't retry. Check the payer ID and tell our team. Not billed. |
| `72` | Invalid/missing subscriber ID | "The member ID doesn't match {insurer}'s records" | Staff fix the ID in OpenDental. Tip: no card-issuer prefix (80840). |
| `73` | Invalid/missing subscriber name | "The name doesn't match the card" | Fix the spelling; use the legal name, no nicknames. |
| `71` | Birth date doesn't match | "The date of birth doesn't match" | Fix the date of birth. |
| `58` | Missing date of birth | "Date of birth missing" | Add it in OpenDental. |
| `75` | Subscriber not found | "{Insurer} can't find this member" | Check member ID, name and date of birth together. |
| `76` | Duplicate member ID | "{Insurer} has two members with this ID" | Call the insurer. |
| `77` | Subscriber found, dependent not found | "The policyholder was found, but not this patient" | Resend the patient as subscriber if they have their own ID. Otherwise fix the dependent's details. |
| `78` | Not in group/plan | "Not on this plan" | Check member ID and group number. |
| `62` / `63` | Date outside inquiry period / future date | (shouldn't happen with our date rule) | Log it for us. |
| `41`, `43`, `45`, `47`, `51`, `52`, `53` | Provider problems (NPI, enrolment, specialty, address) | "{Insurer} doesn't recognise the clinic" | Tell the clinic admin. Check the NPI in Settings. Some need the clinic to call the insurer. |
| `15`, `33` | Missing or insufficient data | "Not enough details to find the member" | Add member ID, name and date of birth. |

HTTP-level answers:
- `400`: our request is wrong. Fix it and don't retry. Not billed.
  - An insurer ID Stedi doesn't know, or doesn't carry checks for, is a `400` with only `{"message": "Payer … is not configured …"}` and no AAA error. **(checked)**
  - A `400` with AAA `79` in `errors[]` means Stedi couldn't route the request, or the insurer couldn't identify a participant.
  - Both become "insurer unreachable" (our team fixes the payer ID); every other `400` is a "request problem".
- `401`: bad key.
- `429`: too many checks running at once. Retry. Not billed.

---

## 5. Speed, limits and retries

- **Speed:** "Most eligibility checks complete in 1-2 seconds. Nine out of ten complete within 9 seconds", and the slowest take up to a minute. Stedi holds the request open for up to **120 seconds** and retries the insurer itself during that time. **(checked)** Our HTTP client timeout must be above 120 s, or run checks on the worker, not inside a web request.
- **Concurrency:** real-time eligibility, legacy JSON, raw X12 and real-time claim status **share 50 requests in flight** per account. Going over returns HTTP `429` (`TOO_MANY_REQUESTS`, AAA `42`). Stedi support can raise the limit. The worker's checks queue must stay below 50 for the whole company, not per clinic.
- **Retries (Stedi's guidance):**
  - **Real time** (Quick check, a staff member waiting): retry `42` (unless `followupAction` is `C`, `N` or `S`), `80` and `429` immediately, for up to 2 minutes. Then show "isn't answering, try again later".
  - **Scheduled** (our day-before checks): first retry after 1 minute, then back off up to 30 minutes between tries, for at least 8 hours. This fits the 7:00 AM run: a busy insurer is retried through the morning.
  - **Never retry:** `79`, `42` with follow-up `C`/`N`/`S`, `400` validation errors, or insurer errors about our own data (`72`, `73`, `75`, …). Those need fixing first.
- **No idempotency key for eligibility.** Correlate retries with our own check id. Store Stedi's `id` (`ec_…`) on the check row for support questions.
- **Hedging:** Stedi allows sending a second request after, say, 30 s without cancelling the first. Don't do this: it can double-bill and uses up concurrency.

---

## 6. Testing in the sandbox (free)

- **Test keys only accept Stedi's mock requests.** Real patient data with a test key returns an error. Never put real patients into test mode. Test-mode checks are free.
- **Dental mock requests (checked):**
  - All use STC `35` and provider NPI `1999999984`.
  - "You must use the exact values". Other names, dates of birth or member IDs return errors.

| Insurer | payerId | First name | Last name | memberId | dateOfBirth |
|---|---|---|---|---|---|
| Ameritas | `AMTAS00425` | Falcon | Dent | `007007007` | 1985-06-07 |
| Anthem BCBS (dental) | `84103` | Aardvark | Dent | `AFK987654321` | 1970-12-12 |
| Cigna | `62308` | Jaguar | Dent | `U3141592653` | 1996-05-05 |
| Cigna (with CDT codes) | `62308` | James | Doe | `U9876543210` | 1901-01-01 |
| MetLife | `10134` | Elephant | Dent | `88877788` | 1984-02-29 |
| UnitedHealthcare (dental) | `52133` | Beaver | Dent | `404404404` | 1969-06-28 |

- **Error mocks exist only for UnitedHealthcare medical** (`payerId` `87726`, STC 30):
  - member IDs `UHCAAA42`, `UHCAAA43`, `UHCAAA72`, `UHCAAA73`, `UHCAAA75`, `UHCAAA79`;
  - `UHCINACTIVE` for inactive coverage.

  Use them to test our error handling even though they are medical.
- **Test keys start with `test_`** (seen on our own key, 2026-12-17; Stedi's docs don't promise it). With a production key the mock patients would go to real insurers as paid checks. `tools.eligibility sandbox` therefore sends nothing unless the key starts with `test_`, and stops if the first mock patient isn't found.
- **Run the mocks:** `.venv/bin/python -m tools.eligibility sandbox` (five dental mocks, then the medical inactive and error mocks asked for STC 30).
- **Run live 2026-12-17, all 12 answered:**
  - The bare `Authorization: <key>` header works, and our request is accepted as it is.
  - Statuses come as `ACTIVE_COVERAGE` / `INACTIVE`; services as `STC` or `CDT`; dates under `subscriber.dates` (`plan`, `eligibility`, `policy`).
  - **The mock plans are frozen in 2024** (plan `2024-01-01` to `2024-12-31`; Ameritas to `2025-01-01`). Read today they are "coverage ended"; with `--as-of 2024-06-15` they are covered.
  - Dental Care's own line (STC `35`) came from Ameritas, Anthem and Cigna. MetLife sent only the general line (STC `30`) plus dental benefits. UnitedHealthcare sent STC `30`, `23`, `41` and CDT-code lines, no `35`.
  - **`nonCovered` is normal on an active dental plan** for single services (Cigna STC `27`; UnitedHealthcare eight service types and CDT codes; MetLife CDT codes). None listed STC `35`.
  - The answer repeats the member's name, date of birth, member ID and address (`subscriber`) and the raw `x12`. We keep none of it.
  - Rejections: `42` came with follow-up "Resubmission Allowed"; `43` at `PROVIDER`; `72`, `73`, `75` at `SUBSCRIBER`; the `79` mock is an HTTP `400` with `79` in `errors[]`.
- **Not available:** dental error or inactive mocks. Our "not covered" path for dental needs unit tests with saved responses.

---

## 7. Privacy (HIPAA)

- FumiSync becomes a HIPAA business associate: a BAA with Stedi (included in pay as you go) and one with each clinic.
- **The Stedi BAA:**
  - security incidents and breaches are reported within 5 business days;
  - Stedi doesn't sell PHI;
  - Stedi returns or destroys PHI when the contract ends.
- How long Stedi keeps each request and response is **not documented**. Ask (section 8).
- **On our side:**
  - Never log request or response bodies (they contain name, date of birth and member ID).
  - Store only: our check id, Stedi `id`, appointment/patient reference, result, reason code, plain-words reason, checked at, checked by.
  - Don't test with Postman (Stedi's advice for PHI).

---

## 8. Questions for Stedi support after upgrading

1. Are rejected checks billed (`72`, `75`, `73`, `71`, `77`)? Is each retry a separate charge?
2. ~~May one Stedi account send checks for many clinics?~~ **Answered from Stedi's docs and agreement: yes** (see "One Stedi account for all clinics" in section 2). The only condition is each clinic's permission to use its NPI.
3. How long are eligibility requests and responses kept, and can we have them deleted?
4. Which payer-search host is correct: `healthcare.us.stedi.com` or `payers.us.stedi.com`?
5. Do OpenDental carrier electronic IDs (`ElectID`) work directly as `payerId` (aliases)?
6. Is there a dental mock for inactive coverage or a dental error, for testing?
7. Delta Dental has separate companies by state: what's the right way to pick the payer ID?

---

## Sources

- https://www.stedi.com/pricing
- https://www.stedi.com/docs/healthcare/billing
- https://www.stedi.com/docs/healthcare/intro-eligibility-checks
- https://www.stedi.com/docs/healthcare/send-eligibility-checks
- https://www.stedi.com/docs/healthcare/api-reference/post-eligibility-check
- https://www.stedi.com/docs/healthcare/api-reference
- https://www.stedi.com/docs/healthcare/eligibility-response-shapes
- https://www.stedi.com/docs/healthcare/eligibility-active-coverage-benefits
- https://www.stedi.com/docs/healthcare/eligibility-troubleshooting
- https://www.stedi.com/docs/healthcare/api-reference/mock-requests-eligibility-checks
- https://www.stedi.com/docs/healthcare/api-reference/get-search-payers
- https://www.stedi.com/docs/healthcare/supported-payers
- https://www.stedi.com/docs/healthcare/transaction-enrollment
- https://www.stedi.com/docs/healthcare/insurance-discovery
- https://www.stedi.com/docs/healthcare/test-mode
- https://www.stedi.com/blog/common-questions-about-dental-eligibility-checks
- https://www.stedi.com/blog/quick-start-guide-to-eligibility-checks
- https://www.stedi.com/blog/how-to-evaluate-stedi-for-eligibility-checks (2026-03-20)
- https://legal.stedi.com/legal/baa (BAA v2.1, effective 2026-11-19)
- https://legal.stedi.com/legal/customer-agreement
- https://www.stedi.com/docs/healthcare/integrated-account-overview
- https://www.stedi.com/docs/healthcare/national-provider-identifier
