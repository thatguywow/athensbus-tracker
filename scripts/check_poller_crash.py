"""Kill the real poller at random moments and count the lost passages. Local test server only.

    python scripts/check_poller_crash.py [--seconds 40] [--kills 4]
"""
import argparse
import json
import os
import random
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

HERE = Path(__file__).resolve().parent
STOPS, PERIOD, SEEN = 90, 10.0, 5.0       # every 10 s one bus is announced for 5 s, then it is gone


class Feed(BaseHTTPRequestHandler):
    def do_GET(self):
        stop = parse_qs(urlparse(self.path).query)["p1"][0]
        turn, phase = divmod(time.time() - self.server.start + int(stop) * 0.37, PERIOD)
        rows = []
        if phase < SEEN:
            bus = f"1{int(stop):02d}{int(turn):02d}"
            rows = [dict(route_code=stop[:-1] or "0", veh_code=bus, btime2=0)]
            self.server.shown[bus, stop] = time.time()
        body = json.dumps(rows).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def handle(self):
        try:
            super().handle()
        except ConnectionError:
            pass                                        # the killed poller hung up

    def log_message(self, *_):
        pass


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seconds", type=float, default=40)
    parser.add_argument("--kills", type=int, default=4)
    parser.add_argument("--scripts", default=str(HERE), help="another version to compare with")
    args = parser.parse_args()
    server = ThreadingHTTPServer(("127.0.0.1", 0), Feed)
    server.daemon_threads, server.start, server.shown = True, time.time(), {}
    threading.Thread(target=server.serve_forever, daemon=True).start()
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        path = os.path.join(folder, "test.db")
        env = dict(os.environ, ATHENSBUS_DB_PATH=path, ATHENSBUS_TARGET_RATE="90", PYTHONUTF8="1")
        run = [sys.executable, "-c",
               "import sys; sys.path.insert(0, sys.argv[1]); import oasa_client, local_poller; "
               "oasa_client.BASE_URL = sys.argv[2]; local_poller.main()",
               args.scripts, f"http://127.0.0.1:{server.server_port}/api/"]
        subprocess.run([sys.executable, "-c", "import sys; sys.path.insert(0, sys.argv[1]); import db; "
                        "db.ensure_schema()", args.scripts], env=env, check=True)
        conn = sqlite3.connect(path)
        conn.execute("INSERT INTO lines(line_code,last_synced) VALUES('L','now')")
        for i in range(STOPS):
            route = str(i)[:-1] or "0"
            conn.execute("INSERT OR IGNORE INTO routes(route_code,line_code,last_synced) VALUES(?,'L','now')", (route,))
            # Ten stops per route: only the first and last three are asked.
            conn.execute("INSERT INTO stops(route_code,stop_order,stop_code,last_synced) VALUES(?,?,?,'now')",
                         (route, i % 10 + 1, str(i)))
        conn.commit()
        rng, end = random.Random(1), time.time() + args.seconds
        for n in range(args.kills + 1):
            process = subprocess.Popen(run, cwd=folder, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            time.sleep(max(1, args.seconds / (args.kills + 1) + (rng.uniform(-2, 2) if n < args.kills else
                                                               end - time.time() - args.seconds / (args.kills + 1))))
            process.kill()
            process.wait()
        done = {(v, s) for v, s in conn.execute("SELECT vehicle_no, stop_code FROM stop_passages")}
        conn.close()
        # Buses gone for a while before the end must have been confirmed and saved.
        expected = {key for key, seen in server.shown.items() if seen < end - 6}
        lost = expected - done
        print(json.dumps(dict(kills=args.kills, buses=len(expected), lost=len(lost),
                              percent=round(100 * len(lost) / len(expected), 2))))
    server.shutdown()
    return lost


if __name__ == "__main__":
    sys.exit(bool(main()))
