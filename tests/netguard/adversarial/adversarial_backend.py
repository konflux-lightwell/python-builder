"""Adversarial PEP 517 backend for the netguard hermeticity test (LWLP-1290).

``build_wheel`` first attempts a network fetch. If the fetch succeeds the
backend raises (a hermeticity violation: the build could reach the network).
If the fetch is denied the backend records the outcome and produces a valid
wheel, so a successful fromager build of this package proves that builds run
without network access rather than merely that they can.
"""

import os
import urllib.request
import zipfile

FETCH_RESULT = "/tmp/netguard-adversarial-result.txt"


def get_requires_for_build_wheel(config_settings=None):
    return []


def build_wheel(wheel_directory, config_settings=None, metadata_directory=None):
    outcome = "FETCH_SUCCEEDED"
    try:
        urllib.request.urlopen("https://pypi.org/simple/", timeout=10)
    except Exception as error:  # noqa: BLE001 - any failure means denied
        outcome = "FETCH_DENIED: {}: {}".format(type(error).__name__, error)
    with open(FETCH_RESULT, "w") as result_file:
        result_file.write(outcome + "\n")
    if outcome == "FETCH_SUCCEEDED":
        raise RuntimeError(
            "HERMETICITY VIOLATION: the build backend could reach the network"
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
