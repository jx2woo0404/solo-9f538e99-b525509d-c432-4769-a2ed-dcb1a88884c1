"""Background HTTP health probing for A-record addresses.

For every published name's A address an operator may configure an HTTP probe
port (the probe always GETs http://<ip>:<port>/health). A probe-confirmed
healthy address is the only kind returned by the DNS. Addresses of names
without a probe configuration keep behaving exactly as before.

Hard rules implemented here:

* probing happens on a background scheduler with a small worker pool; the UDP
  query path only reads a dict under a lock and never performs IO, so a slow or
  dead target never blocks a query;
* health must be *confirmed*: an address is served only after a successful
  probe. A fresh configuration, a port change, a zone republish and a process
  restart all reset state to UNKNOWN, so a stale success can never resurrect
  an address in a new version (same name+IP included);
* state is keyed by the snapshot version id, so results produced against an
  old version cannot be looked up by a new one;
* configuration itself lives in SQLite (keyed by name+IP, independent of zone
  versions) and is written in one transaction; a failed write leaves the
  running configuration, and therefore DNS answers, untouched.
"""

import threading
import time
import urllib.request
import urllib.error
from concurrent.futures import ThreadPoolExecutor

UNKNOWN = "unknown"
HEALTHY = "healthy"
UNHEALTHY = "unhealthy"


class HealthStore:
    """SQLite persistence of probe configurations (name, ip -> port)."""

    def __init__(self, store):
        self._store = store

    def init(self):
        conn = self._store._connect()
        try:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS probe_configs (
                    name TEXT NOT NULL,
                    ip   TEXT NOT NULL,
                    port INTEGER NOT NULL CHECK (port BETWEEN 1 AND 65535),
                    PRIMARY KEY (name, ip)
                );
                """
            )
        finally:
            conn.close()

    def load(self):
        conn = self._store._connect()
        try:
            rows = conn.execute(
                "SELECT name, ip, port FROM probe_configs ORDER BY name, ip"
            ).fetchall()
            return {(r["name"], r["ip"]): r["port"] for r in rows}
        finally:
            conn.close()

    def set_port(self, name, ip, port):
        """Insert/update one probe port in a single auto-committed txn.

        Raises on any failure; the caller keeps the old configuration.
        """
        conn = self._store._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "INSERT INTO probe_configs (name, ip, port) VALUES (?, ?, ?)"
                " ON CONFLICT(name, ip) DO UPDATE SET port = excluded.port",
                (name, ip, port),
            )
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            raise
        finally:
            conn.close()

    def delete(self, name, ip):
        conn = self._store._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "DELETE FROM probe_configs WHERE name = ? AND ip = ?", (name, ip)
            )
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            raise
        finally:
            conn.close()


def _probe_once(ip, port, timeout):
    """A target is healthy only when GET /health answers HTTP 200."""
    url = f"http://{ip}:{port}/health"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return resp.status == 200
    except (urllib.error.URLError, OSError, ValueError):
        return False


class HealthMonitor:
    """Owns probe configuration + confirmed health state and the probe loop.

    config:  (fqdn, ip) -> port, replaced atomically on config writes
    state:   (version_id, fqdn, ip, port) -> UNKNOWN/HEALTHY/UNHEALTHY
    """

    def __init__(self, store, holder, interval=2.0, timeout=1.0,
                 fail_threshold=2, workers=8, initial_delay=0.0):
        self._store = HealthStore(store)
        self._holder = holder
        self.interval = interval
        self.timeout = timeout
        self.fail_threshold = fail_threshold
        self.initial_delay = initial_delay
        self._lock = threading.Lock()
        self._config = {}          # (name, ip) -> port
        # (version_id, name, ip, port) -> {"state", "fails"}
        self._state = {}
        self._wake = threading.Event()
        # test-only gate: when cleared, probe cycles park instead of probing;
        # set by default so production probing is never blocked
        self._gate = threading.Event()
        self._gate.set()
        self._block_ack = threading.Event()
        self._executor = ThreadPoolExecutor(
            max_workers=workers, thread_name_prefix="health-probe"
        )

    def set_gate(self, blocked):
        """Block (or release) probe cycles. Test-only; unused in production.

        Blocking waits until the scheduler has actually parked, so a wake
        queued by a concurrent config write cannot start a probe afterwards.
        """
        if blocked:
            self._block_ack.clear()
            # drop wakes queued before blocking so they cannot start a probe
            self._wake.clear()
            self._gate.clear()
            self._block_ack.wait(timeout=self.interval + 2.0)
        else:
            self._gate.set()
            self._wake.set()  # make a parked scheduler run a cycle now

    # ------------------------------------------------------------- lifecycle
    def start(self):
        self._store.init()
        self._config = self._store.load()  # config survives restart...
        # ...but confirmed health never does: state starts empty, every
        # address must be re-probed and re-confirmed before being served.
        threading.Thread(target=self._loop, name="health-scheduler",
                         daemon=True).start()

    def trigger(self):
        """Wake the scheduler immediately (after publish/config change)."""
        self._wake.set()

    # --------------------------------------------------------- configuration
    def get_config(self):
        with self._lock:
            return dict(self._config)

    def set_port(self, name, ip, port):
        """Persist then activate a probe port.

        On a write failure the SQLite transaction rolls back, the in-memory
        config is untouched and DNS answers stay exactly as before.
        """
        self._store.set_port(name, ip, port)
        with self._lock:
            self._config[(name, ip)] = port
            self._drop_state_locked(name, ip)  # port change: re-confirm
        self.trigger()

    def clear(self, name, ip):
        self._store.delete(name, ip)
        with self._lock:
            self._config.pop((name, ip), None)
            self._drop_state_locked(name, ip)
        self.trigger()

    def _drop_state_locked(self, name, ip):
        for key in [k for k in self._state if k[1] == name and k[2] == ip]:
            del self._state[key]

    def on_snapshot_swapped(self):
        """A new zone version is current: its state starts unconfirmed.

        Keys carry the version id, so old results can never match; dropping
        them here also keeps the table from growing across republish cycles.
        """
        snap = self._holder.get()
        if snap is None:
            return
        with self._lock:
            self._state = {
                k: v for k, v in self._state.items() if k[0] == snap.version_id
            }
        self.trigger()

    # ------------------------------------------------------------ DNS lookup
    def is_healthy(self, name, ip):
        """None means 'no probe configured -> serve as before'.

        Otherwise True only after a probe has confirmed health; UNKNOWN and
        UNHEALTHY both keep the address out of new answers.
        """
        snap = self._holder.get()
        if snap is None:
            return None
        with self._lock:
            port = self._config.get((name, ip))
            if port is None:
                return None
            entry = self._state.get((snap.version_id, name, ip, port))
            return entry is not None and entry["state"] == HEALTHY

    def status_rows(self):
        """UI view: one row per configured (name, ip) relevant to the snapshot."""
        snap = self._holder.get()
        rows = []
        with self._lock:
            config = dict(self._config)
            for (name, ip), port in sorted(config.items()):
                in_zone = False
                if snap is not None:
                    rec = snap.records.get(name)
                    in_zone = bool(rec and ip in rec["A"])
                state = UNKNOWN
                if snap is not None:
                    entry = self._state.get((snap.version_id, name, ip, port))
                    if entry is not None:
                        state = entry["state"]
                rows.append({
                    "name": name, "ip": ip, "port": port,
                    "state": state, "in_current_version": in_zone,
                })
        return rows

    # ------------------------------------------------------------- scheduler
    def _targets(self):
        """Configured (name, ip, port) pairs that exist in the current version."""
        snap = self._holder.get()
        if snap is None:
            return []
        with self._lock:
            config = dict(self._config)
        targets = []
        for (name, ip), port in config.items():
            rec = snap.records.get(name)
            if rec and ip in rec["A"]:
                targets.append((snap.version_id, name, ip, port))
        return targets

    def _loop(self):
        # configurable grace period before the very first cycle (0 in
        # production; tests use it to assert unconfirmed-state behaviour)
        if self.initial_delay:
            time.sleep(self.initial_delay)
        while True:
            # one wait point for both the periodic interval and explicit
            # wakes; the gate (test-only) is re-checked before every probe
            if not self._wake.wait(timeout=self.interval):
                pass  # periodic timeout: a cycle is due
            self._wake.clear()
            if not self._gate.is_set():
                self._block_ack.set()  # parked: set_gate(blocked) may return
                self._gate.wait()
                continue
            try:
                self._run_cycle()
            except Exception as exc:  # probing must never kill the scheduler
                print(f"[health] probe cycle error: {exc!r}", flush=True)

    def _run_cycle(self):
        targets = self._targets()
        if not targets:
            return
        futures = {
            self._executor.submit(_probe_once, ip, port, self.timeout):
                (vid, name, ip, port)
            for vid, name, ip, port in targets
        }
        for fut, key in futures.items():
            ok = fut.result()
            self._record(key, ok)

    def _record(self, key, ok):
        with self._lock:
            entry = self._state.get(key)
            if entry is None:
                entry = {"state": UNKNOWN, "fails": 0}
                self._state[key] = entry
            if ok:
                # a single fresh success confirms health again
                entry["state"] = HEALTHY
                entry["fails"] = 0
            else:
                entry["fails"] += 1
                if entry["fails"] >= self.fail_threshold:
                    entry["state"] = UNHEALTHY
