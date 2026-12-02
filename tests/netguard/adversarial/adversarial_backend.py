"""Adversarial PEP 517 backend for the netguard hermeticity test (LWLP-1290).

``build_wheel`` first tries to create an AF_INET socket. If the socket call
succeeds the backend raises (a hermeticity violation: the build could reach
the network). If it is denied with the kernel EAFNOSUPPORT that netguard's
seccomp filter returns, the backend records the outcome and produces a valid
wheel, so a successful fromager build of this package proves that builds run
without network access rather than merely that they can.

The outcome is written to the path in ``NETGUARD_ADVERSARIAL_RESULT`` (a
private per-run path provided by the caller through the environment). The
probe only creates a socket and never connects, so it needs no network
connectivity and works in hermetic build environments.
"""

import errno
import os
import socket
import zipfile

DENIED = "DENIED_EAFNOSUPPORT"


def get_requires_for_build_wheel(config_settings=None):
    return []


def build_wheel(wheel_directory, config_settings=None, metadata_directory=None):
    outcome = "SOCKET_CREATED"
    try:
        socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    except OSError as error:
        if error.errno == errno.EAFNOSUPPORT:
            outcome = DENIED
        else:
            outcome = "UNEXPECTED_ERRNO_%d" % error.errno
    result_path = os.environ.get("NETGUARD_ADVERSARIAL_RESULT")
    if result_path:
        with open(result_path, "w") as result_file:
            result_file.write(outcome + "\n")
    if outcome != DENIED:
        raise RuntimeError(
            "HERMETICITY VIOLATION: the build backend created a network socket"
            " (outcome: %s)" % outcome
        )
    name, version = "adversarial", "1.0"
    wheel_name = "{}-{}-py3-none-any.whl".format(name, version)
    path = os.path.join(wheel_directory, wheel_name)
    with zipfile.ZipFile(path, "w") as wheel:
        wheel.writestr(name + "/__init__.py", "")
        wheel.writestr(
            "{}-{}.dist-info/METADATA".format(name, version),
            "Metadata-Version: 2.1\nName: {}\nVersion: {}\n".format(name, version),
        )
        wheel.writestr(
            "{}-{}.dist-info/WHEEL".format(name, version),
            "Wheel-Version: 1.0\nGenerator: adversarial\n"
            "Root-Is-Purelib: true\nTag: py3-none-any\n",
        )
        wheel.writestr("{}-{}.dist-info/RECORD".format(name, version), "")
    return wheel_name
