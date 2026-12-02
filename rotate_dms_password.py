#!/usr/bin/env python3
"""Guide a managed DMS admin or support password change.

Lab use only. The operator changes the DMS password and verifies a new SSH
login; this script then updates Deepfield's locally stored password.
"""

import argparse
import sys
from getpass import getpass

from deepy.defender.dfdb import SharedSessionFactory
from deepy.defender.models import DmsManaged


def print_dms_commands(account: str, password: str) -> None:
    print("DMS MD-CLI commands:")
    print("  configure private")
    if '"' in password or "\\" in password:
        print(f"  New password (exactly as entered): {password}")
        print(
            '  system security user-params local-user user '
            f'"{account}" password "<NEW_PASSWORD>"'
        )
        print("Replace <NEW_PASSWORD> using the DMS CLI's quoting rules.")
    else:
        print(
            '  system security user-params local-user user '
            f'"{account}" password "{password}"'
        )
    print("  commit")
    print("From the MD-CLI root, save the running configuration:")
    print("  admin save")
    print("Check 'password ?' for release-specific syntax and secure input options.")
    print("Passwords entered on the CLI may be exposed in history or logs.")


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Run on the Deepfield Master DCU. "
            "Pause managed-DMS configuration pushes until the device and stored "
            "passwords match. This is an untested lab procedure."
        ),
    )
    parser.add_argument(
        "--user",
        choices=("admin", "support"),
        help="DMS account to update (prompted if omitted)",
    )
    args = parser.parse_args()

    if not sys.stdin.isatty():
        print("Error: an interactive terminal is required.", file=sys.stderr)
        return 1

    print("This updates the locally stored Deepfield database password only.")
    print("It does not change the password on the DMS, but it provides the CLI commands.")
    print("Before continuing:")
    print("  1. Keep an existing DMS admin session open for recovery.")
    print("  2. Pause managed-DMS configuration pushes until the passwords match.")
    print("  3. Securely retain the previous password in case rollback is needed.")
    print("  4. Be aware that the new password will be displayed on this terminal.")
    if input("Type READY to confirm these precautions: ") != "READY":
        print("Cancelled; no database update made.")
        return 1

    factory = SharedSessionFactory.get_session_factory()
    with factory.get_session_handler(autocommit=False) as session:
        dmses = (
            session.query(DmsManaged)
            .filter_by(deleted=False)
            .order_by(DmsManaged.id.asc())
            .all()
        )
        devices = [(dms.id, dms.name, str(dms.management_ip)) for dms in dmses]

    if not devices:
        print("Error: no managed DMS devices found on this deployment.", file=sys.stderr)
        return 1

    print("\nManaged DMS devices:")
    print(f"{'ID':<8} {'Name':<30} Management IP")
    for dms_id, name, management_ip in devices:
        print(f"{dms_id:<8} {name:<30} {management_ip}")

    target = input("Select managed DMS ID: ").strip()
    if not target.isascii() or not target.isdecimal() or int(target) < 1:
        print("Error: enter a positive numeric DMS ID.", file=sys.stderr)
        return 1
    if int(target) not in {dms_id for dms_id, _, _ in devices}:
        print("Error: choose a DMS ID from the list.", file=sys.stderr)
        return 1
    account = args.user or input("Account (admin/support): ").strip()
    if account not in ("admin", "support"):
        print(
            "Error: only the admin and support accounts are supported; exiting.",
            file=sys.stderr,
        )
        return 1

    with factory.get_session_handler(autocommit=False) as session:
        dms = DmsManaged.lookup(session, target)
        if dms is None or dms.deleted:
            print("Error: active managed DMS not found.", file=sys.stderr)
            return 1

        print(f"Target: {dms.name}, ID {dms.id}, IP {dms.management_ip}")
        print(f"Account: {account}")
        old = getpass("Current stored password: ")
        current = (
            dms.get_admin_password()
            if account == "admin"
            else dms.get_support_password()
        )
        if not old or old != current:
            print("Error: current stored password does not match.", file=sys.stderr)
            return 1
        name = dms.name
        management_ip = str(dms.management_ip)

    new = getpass("New DMS password: ")
    if not new or new != getpass("Confirm new DMS password: "):
        print("Error: new passwords are empty or do not match.", file=sys.stderr)
        return 1
    if new == old:
        print("Error: new password is unchanged.", file=sys.stderr)
        return 1
    if not new.isprintable():
        print("Error: new password contains non-printable characters.", file=sys.stderr)
        return 1

    print("\nIn another DCU terminal, connect to this DMS as admin:")
    print(f"  def.py dms ssh --dms {int(target)} --user admin")
    print("This command uses the admin password stored by Deepfield.")
    print("To view stored credentials, run: def.py dms credentials")
    print("Warning: that command displays credentials for all managed DMS devices.")
    if input("Type CONNECTED after opening the DMS admin session: ") != "CONNECTED":
        print("Cancelled; no database update made.")
        return 1

    print("\nIn the DMS admin session, run these commands:")
    print_dms_commands(account, new)
    print("Keep the admin session open for recovery.")
    print("From another DCU terminal, test the new password directly:")
    print(f"  ssh -l {account} {management_ip}")
    print("Do not use def.py dms ssh to test the new password until the database is updated.")
    if input("Type VERIFIED after commit, save, and a successful new login: ") != "VERIFIED":
        print("Cancelled; no database update made.")
        print("If the DMS password was changed, restore it or reconcile both sides.")
        return 1
    if input("Type UPDATE to commit the database change: ") != "UPDATE":
        print("Cancelled; no database update made.")
        print("The DMS and database passwords may now differ; reconcile both sides.")
        return 1

    with factory.get_session_handler(autocommit=False) as session:
        dms = DmsManaged.lookup(session, target)
        if (
            dms is None
            or dms.deleted
            or dms.name != name
            or str(dms.management_ip) != management_ip
        ):
            print("Error: DMS no longer matches; reconcile both sides.", file=sys.stderr)
            return 1
        current = (
            dms.get_admin_password()
            if account == "admin"
            else dms.get_support_password()
        )
        if current != old:
            print("Error: stored password changed; reconcile both sides.", file=sys.stderr)
            return 1
        if account == "admin":
            dms.set_admin_password(new)
        else:
            dms.set_support_password(new)
        session.commit()

    print("Local database password updated; the DMS password was not changed.")
    print("Run 'def.py dms credentials' to check the stored password.")
    print("Warning: this displays credentials for all managed DMS devices.")
    print("Then verify a new login using 'def.py dms ssh'.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
