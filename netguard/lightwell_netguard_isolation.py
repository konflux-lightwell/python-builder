"""Redirect Fromager's network isolation to the task image's netguard wrapper.

Fromager's default isolation mechanism uses ``unshare(1)`` network
namespaces. The restricted SCC enforced on Konflux tenant pods
(``seccompProfile: RuntimeDefault``) blocks the syscalls that requires, so
fromager's isolation cannot engage there at all. The task image therefore
ships ``netguard`` (see ``netguard/netguard.c``): an unprivileged,
kernel-enforced alternative that denies ``socket(AF_INET/AF_INET6)`` for the
wrapped process and its descendants.

This module is installed into the Fromager environment (``/src/venv``) and
imported at interpreter startup through a ``.pth`` entry, so every Fromager
invocation -- its startup probe included -- uses netguard for
``--network-isolation`` before Fromager's own modules are imported. The
redirect is invisible to callers: the standard flag keeps its meaning, and
Fromager's ``detect_network_isolation()`` probe now exercises netguard.
"""

from fromager import external_commands

NETGUARD_PATH = "/usr/local/libexec/netguard"

external_commands.NETWORK_ISOLATION = [NETGUARD_PATH]
