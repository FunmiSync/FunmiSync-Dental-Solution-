"""Adapters for the outside systems a clinic connects: CRMs and dental (practice) systems.

Each vendor lives in its own folder and keeps its own language there: its field names,
statuses, sign-in and webhook rules. The core (services, the worker) never imports a vendor
folder; it asks the registry for the clinic's adapter and talks to the port it implements:
    crm/        GoHighLevel today; HubSpot, Salesforce next
    practice/   OpenDental today; other dental systems next
What every vendor needs alike (HTTP calls, retries, errors, the journal, alerts) is shared.
"""
