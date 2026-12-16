import csv
import io
import os
import subprocess
import sys
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class ProcessIdentity:
    name: str
    identifier: str


def process_identity() -> ProcessIdentity:
    if sys.platform == "win32":
        completed = subprocess.run(["whoami", "/user", "/fo", "csv", "/nh"], check=True,
                                   capture_output=True, text=True, timeout=3)
        name, sid = next(csv.reader(io.StringIO(completed.stdout)))
        return ProcessIdentity(name=name, identifier=sid)
    else:
        import pwd

        uid = os.geteuid()
        return ProcessIdentity(name=pwd.getpwuid(uid).pw_name, identifier=f"uid:{uid}")
