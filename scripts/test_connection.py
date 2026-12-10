"""Connection test: log in, LIST each instrument folder, show the newest files.

Downloads nothing and changes nothing. Run on the lab PC:  python scripts\\test_connection.py
(reads settings_local.json; the password comes from the Windows variable FTP_PASS).
"""
import os

from common import load_config
from remote import ReadOnlyRemote


def main():
    # same settings as the daily run: settings_local.json + Windows environment (FTP_PASS)
    from solar_daily import settings
    os.environ.update({k: v for k, v in settings().items() if v != "" and not os.environ.get(k)})
    cfg = load_config()
    with ReadOnlyRemote(cfg["remote"].get("default_protocol"), cfg["remote"].get("timeout_s", 60)) as r:
        print(f"Connected to {r.host} via {r.protocol.upper()} as {r.user}")
        print(f"Base dir: '{r.base or '(login folder)'}'")
        try:
            print("Top level:", ", ".join(r.list_dir("")[:30]))
        except Exception as e:
            print("Top level listing failed:", e)
        for key, src in cfg["sources"].items():
            names = r.list_dir(src["folder"])
            print(f"\n[{key}] folder '{src['folder']}': {len(names)} entries")
            for n in names[-5:]:
                print("   ", n)
    print("\nOK — nothing was downloaded or modified.")


if __name__ == "__main__":
    main()
