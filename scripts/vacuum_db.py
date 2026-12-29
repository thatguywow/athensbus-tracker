"""
vacuum_db.py — συντήρηση χώρου (για μηχανήματα με μικρό δίσκο).

Το SQLite δεν επιστρέφει χώρο στο λειτουργικό μετά τα καθαρίσματα. Εδώ γράφεται
ένα νέο, συμπαγές αρχείο, ελέγχεται, και μόνο τότε παίρνει τη θέση του παλιού.
Χρειάζεται ελεύθερο χώρο όσο τα ΠΡΑΓΜΑΤΙΚΑ δεδομένα, όχι όσο όλο το αρχείο. Αν
κάτι πάει στραβά, η βάση μένει ακριβώς όπως ήταν.

ΠΡΟΣΟΧΗ: μόνο με ΣΤΑΜΑΤΗΜΕΝΑ poller και server.

Χρήση:  python scripts/vacuum_db.py [--keep]     (--keep: κρατά το παλιό ως .old)
Cron (Linux, 1η κάθε μήνα, αφού τελειώσει το αντίγραφο ασφαλείας των 04:40):
  15 5 1 * *  systemctl stop athensbus-poller athensbus-server; \
              cd /opt/athensbus-tracker && python3 scripts/vacuum_db.py; \
              systemctl start athensbus-poller athensbus-server
"""
import os
import shutil
import sqlite3
import sys

sys.path.insert(0, os.path.dirname(__file__))
import db  # noqa: E402

RESERVE = 200_000_000


def tables(conn):
    names = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' "
                                        "AND name NOT LIKE 'sqlite_stat%' ORDER BY name")]
    return {n: conn.execute(f'SELECT COUNT(*) FROM "{n}"').fetchone()[0] for n in names}


def main():
    path = os.path.abspath(db.DB_PATH)
    new = path + ".new"
    before = os.path.getsize(path)
    conn = sqlite3.connect(path, timeout=5)
    try:
        # Only works, and only empties the WAL, when no other program is connected.
        try:
            mode = conn.execute("PRAGMA journal_mode=DELETE").fetchone()[0]
        except sqlite3.OperationalError:
            mode = "locked"
        if mode != "delete":
            sys.exit("ΣΦΑΛΜΑ: η βάση χρησιμοποιείται. Σταμάτησε πρώτα poller και server.")
        size, pages, unused = (conn.execute(f"PRAGMA {p}").fetchone()[0]
                               for p in ("page_size", "page_count", "freelist_count"))
        need = size * (pages - unused) + RESERVE
        free = shutil.disk_usage(os.path.dirname(path)).free
        if free < need:
            sys.exit(f"ΣΦΑΛΜΑ: ελεύθερα {free/1e6:.0f}MB, χρειάζονται {need/1e6:.0f}MB. Δεν άλλαξε τίποτα.")
        if os.path.exists(new):
            os.remove(new)                          # από διακοπή προηγούμενης φοράς
        print(f"Μέγεθος πριν: {before/1e6:.1f} MB — σε εξέλιξη (μην διακόψεις)…", flush=True)
        conn.execute("VACUUM INTO ?", (new,))
        counts = tables(conn)
    finally:
        conn.close()

    check = sqlite3.connect(new)
    good = check.execute("PRAGMA quick_check").fetchone()[0] == "ok" and tables(check) == counts
    check.close()
    if not good:
        os.remove(new)
        sys.exit("ΣΦΑΛΜΑ: το νέο αρχείο δεν πέρασε τον έλεγχο. Η βάση δεν άλλαξε.")
    with open(new, "rb+") as f:
        os.fsync(f.fileno())
    if "--keep" in sys.argv:
        os.replace(path, path + ".old")
    os.replace(new, path)
    after = os.path.getsize(path)
    print(f"Μέγεθος μετά: {after/1e6:.1f} MB (εξοικονόμηση {(before-after)/1e6:.1f} MB)")


if __name__ == "__main__":
    main()
