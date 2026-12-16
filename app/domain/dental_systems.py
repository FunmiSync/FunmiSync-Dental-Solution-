"""How a clinic's dental system is connected (owner, 2026-12-16).

OpenDental: the clinic types its own API keys, and FumiSync tells OpenDental where to send its
changes. Dentrix, Eaglesoft and Dentrix Enterprise: a program is installed on the clinic's server
(NexHealth's Synchronizer), FumiSync's team links it to the clinic, and FumiSync reads its changes.
The clinic types no keys for those, and matches its chairs to its CRM calendars only once the
program is connected, since only then can FumiSync list them.

The names are the providers a clinic registers with (clinic_integrations.provider); their adapters
are listed in integrations.practice.registry.
"""

# Reached through a program installed on the clinic's server.
INSTALLED_SYSTEMS = frozenset({"dentrix", "eaglesoft", "dentrix_enterprise"})
# Of those, installed by our install partner's team (the program's makers, NexHealth) with the
# clinic's IT team, never by FumiSync or the clinic alone: the clinic gives its IT contact when it registers.
INSTALLED_WITH_TEAM = frozenset({"dentrix_enterprise"})

# Who installs the program, as the clinic chose when it registered.
CLINIC_IT = "clinic_it"
FUMISYNC_TEAM = "fumisync"
INSTALLERS = (CLINIC_IT, FUMISYNC_TEAM)


def is_installed(provider: str | None) -> bool:
    """The dental system is reached through a program installed on the clinic's server."""
    return (provider or "").strip().lower() in INSTALLED_SYSTEMS


def installed_with_team(provider: str | None) -> bool:
    return (provider or "").strip().lower() in INSTALLED_WITH_TEAM
