"""Runner sidecar: pull jobs, resolve inputs into the node cache, call the local adapter, upload results.

Environment:
  ORCH_URL, ORCH_WORKER_TOKEN     orchestrator and worker token
  ADAPTER_URL                     local adapter (same node), e.g. http://adapter:8000
  GEODATA_URL                     geodata service (terrain views)
  CACHE_DIR                       node cache, shared read-only with the adapter (same path in both)
  RESULTS_STORE                   local:/data/results or s3://bucket/prefix
  WORKER_ID                       default: hostname
  RUNNER_SLOTS                    concurrent jobs; default cpu_count / adapter cpu_per_job
  RUNNER_POLL_SECONDS (5), RUNNER_HEARTBEAT_SECONDS (60)
"""

from __future__ import annotations

import hashlib
import logging
import os
import signal
import socket
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

from ns_contracts import (
    ArtefactRef,
    ClaimRequest,
    Completion,
    ComponentInfo,
    ErrorCode,
    Heartbeat,
    JobError,
    JobResult,
    JobState,
    Lease,
    TerrainViewRef,
)
from ns_store import Store, store_from_spec

log = logging.getLogger("runner")


class InputUnavailable(Exception):
    pass


def find_view_refs(obj: Any) -> list[TerrainViewRef]:
    """All TerrainViewRefs anywhere in job inputs."""
    out: dict[str, TerrainViewRef] = {}

    def walk(o: Any) -> None:
        if isinstance(o, dict):
            if "view_id" in o and "recipe" in o:
                ref = TerrainViewRef.model_validate(o)
                out[ref.view_id] = ref
                return
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)

    walk(obj)
    return list(out.values())


def find_table_refs(obj: Any) -> list[ArtefactRef]:
    """All table artefacts (e.g. points lists) anywhere in job inputs."""
    out: dict[str, ArtefactRef] = {}

    def walk(o: Any) -> None:
        if isinstance(o, dict):
            if o.get("kind") == "table" and "uri" in o and "id" in o:
                ref = ArtefactRef.model_validate(o)
                out[ref.id] = ref
                return
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)

    walk(obj)
    return list(out.values())


def _poll(client: httpx.Client, url: str, stop: threading.Event, every: float = 1.0, timeout: float = 3600) -> JobState:
    t0 = time.monotonic()
    while True:
        st = JobState.model_validate(client.get(url).raise_for_status().json())
        if st.status in ("done", "failed", "cancelled"):
            return st
        if stop.is_set():
            raise InterruptedError("stopped")
        if time.monotonic() - t0 > timeout:
            raise TimeoutError(url)
        time.sleep(every)


class ViewCache:
    """Content-addressed terrain views on the node: <dir>/views/<hex>.<ext> + <hex>.json."""

    def __init__(self, root: Path, geodata: httpx.Client):
        self.dir = root / "views"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.geodata = geodata
        self._locks: dict[str, threading.Lock] = {}
        self._guard = threading.Lock()

    def view_ids(self) -> list[str]:
        return ["sha256:" + p.stem for p in self.dir.glob("*.json")]

    def ensure(self, ref: TerrainViewRef, stop: threading.Event) -> dict:
        """Local path + metadata of a view; builds it via the geodata service if needed."""
        import json

        hx = ref.view_id.split(":", 1)[1]
        meta_path = self.dir / f"{hx}.json"
        with self._guard:
            lock = self._locks.setdefault(ref.view_id, threading.Lock())
        with lock:
            if not meta_path.exists():
                self._fetch(ref, hx, stop)
            meta = json.loads(meta_path.read_text())
        ext = Path(urlparse(meta["artefact"]["uri"]).path).suffix
        return {"path": str(self.dir / f"{hx}{ext}"), "meta": meta}

    def _fetch(self, ref: TerrainViewRef, hx: str, stop: threading.Event) -> None:
        import json

        body = {"type": "terrain-view.v1", "inputs": {"recipe": ref.recipe.model_dump(mode="json", exclude_none=True)}}
        st = JobState.model_validate(self.geodata.post("/jobs", json=body).raise_for_status().json())
        if st.status not in ("done", "failed"):
            st = _poll(self.geodata, f"/jobs/{st.job_id}", stop)
        if st.status != "done":
            msg = st.error.message if st.error else st.status
            raise InputUnavailable(f"terrain view {ref.view_id}: {msg}")
        meta = self.geodata.get(f"/views/{ref.view_id}").raise_for_status().json()
        ext = Path(urlparse(meta["artefact"]["uri"]).path).suffix
        tmp = self.dir / f".{hx}{ext}.part"
        h = hashlib.sha256()
        with self.geodata.stream("GET", f"/views/{ref.view_id}/data") as r, open(tmp, "wb") as f:
            r.raise_for_status()
            for chunk in r.iter_bytes(1 << 20):
                h.update(chunk)
                f.write(chunk)
        if "sha256:" + h.hexdigest() != meta["artefact"]["id"]:
            tmp.unlink(missing_ok=True)
            raise InputUnavailable(f"terrain view {ref.view_id}: byte hash mismatch after download")
        os.replace(tmp, self.dir / f"{hx}{ext}")
        (self.dir / f".{hx}.json.part").write_text(json.dumps(meta))
        os.replace(self.dir / f".{hx}.json.part", self.dir / f"{hx}.json")  # meta last = complete


class Runner:
    def __init__(self, orch: httpx.Client, adapter: httpx.Client, geodata: httpx.Client, cache_dir: Path,
                 results: Store, worker_id: str, slots: int | None = None,
                 poll_seconds: float = 5.0, heartbeat_seconds: float = 60.0):
        self.orch, self.adapter = orch, adapter
        self.cache = ViewCache(cache_dir, geodata)
        self.results = results
        self.worker_id = worker_id
        self.poll_seconds, self.heartbeat_seconds = poll_seconds, heartbeat_seconds
        self.info = ComponentInfo.model_validate(adapter.get("/info").raise_for_status().json())
        self.slots = slots or max(1, int((os.cpu_count() or 1) // self.info.cpu_per_job))
        self.stop = threading.Event()
        self._active = 0
        self._lock = threading.Lock()

    # --- main loop -----------------------------------------------------------

    def claim(self, n: int) -> list[Lease]:
        req = ClaimRequest(worker_id=self.worker_id, job_types=self.info.job_types,
                           implementation=self.info.implementation, version=self.info.version,
                           max_jobs=n, view_ids_cached=self.cache.view_ids())
        r = self.orch.post("/queue/claim", json=req.model_dump(mode="json")).raise_for_status()
        return [Lease.model_validate(x) for x in r.json()]

    def register(self) -> None:
        """Tell the orchestrator what this adapter is (terrain inputs, options): needed to plan areas."""
        self.orch.post("/registry", json=self.info.model_dump(mode="json")).raise_for_status()

    def run_forever(self) -> None:
        log.info("runner %s: %s %s, %d slots", self.worker_id, self.info.implementation, self.info.version, self.slots)
        last_reg = 0.0
        while not self.stop.is_set():
            if time.monotonic() - last_reg > 600:
                try:
                    self.register()
                    last_reg = time.monotonic()
                except httpx.HTTPError as e:
                    log.warning("register failed: %s", e)
            with self._lock:
                free = self.slots - self._active
            leases = []
            if free > 0:
                try:
                    leases = self.claim(free)
                except httpx.HTTPError as e:
                    log.warning("claim failed: %s", e)
            for lease in leases:
                with self._lock:
                    self._active += 1
                threading.Thread(target=self._handle_counted, args=(lease,), daemon=True).start()
            if not leases:
                self.stop.wait(self.poll_seconds)

    def _handle_counted(self, lease: Lease) -> None:
        try:
            self.handle(lease)
        finally:
            with self._lock:
                self._active -= 1

    # --- one job -------------------------------------------------------------

    def handle(self, lease: Lease) -> None:
        lost = threading.Event()
        progress = {"v": 0.0}

        def beat() -> None:
            while not lost.wait(self.heartbeat_seconds):
                try:
                    r = self.orch.post(f"/queue/{lease.job_id}/heartbeat",
                                       json=Heartbeat(lease_id=lease.lease_id, progress=progress["v"]).model_dump())
                    if r.status_code == 409:
                        log.warning("job %s: lease lost", lease.job_id)
                        lost.set()
                except httpx.HTTPError as e:
                    log.warning("heartbeat failed: %s", e)

        hb = threading.Thread(target=beat, daemon=True)
        hb.start()
        try:
            completion = self._execute(lease, lost, progress)
        except InputUnavailable as e:
            completion = self._failed(lease, ErrorCode.input_unavailable, str(e), retryable=True)
        except InterruptedError:
            return
        except Exception as e:  # report, let the queue decide on retry
            log.exception("job %s failed", lease.job_id)
            completion = self._failed(lease, ErrorCode.internal, f"{type(e).__name__}: {e}", retryable=True)
        finally:
            lost_now = lost.is_set()
            lost.set()  # stops heartbeat thread
        if lost_now:
            return
        r = self.orch.post(f"/queue/{lease.job_id}/complete", json=completion.model_dump(mode="json"))
        if r.status_code == 409:
            log.warning("job %s: lease lost before completion", lease.job_id)
        else:
            r.raise_for_status()

    def _failed(self, lease: Lease, code: ErrorCode, msg: str, retryable: bool) -> Completion:
        return Completion(lease_id=lease.lease_id, outcome="failed",
                          error=JobError(code=code, message=msg, retryable=retryable))

    def _execute(self, lease: Lease, lost: threading.Event, progress: dict) -> Completion:
        req = lease.request
        views = {ref.view_id: self.cache.ensure(ref, lost) for ref in find_view_refs(req.inputs)}
        tables = {ref.id: {"path": self._fetch_artefact(ref)} for ref in find_table_refs(req.inputs)}
        progress["v"] = 0.1
        body = req.model_dump(mode="json")
        body["inputs"] = {**body["inputs"], "_resolved": {"views": views, "artefacts": tables}}
        st = JobState.model_validate(self.adapter.post("/jobs", json=body).raise_for_status().json())
        if st.status not in ("done", "failed"):
            st = _poll(self.adapter, f"/jobs/{st.job_id}", lost)
        if st.status != "done" or st.result is None:
            return Completion(lease_id=lease.lease_id, outcome="failed", error=st.error or JobError(
                code=ErrorCode.internal, message=f"adapter ended with {st.status}", retryable=True))
        progress["v"] = 0.9
        return Completion(lease_id=lease.lease_id, outcome="done", result=self._upload(lease.job_id, st.result))

    def _fetch_artefact(self, ref: ArtefactRef) -> str:
        """Local path of an input artefact held in the results store, byte hash verified."""
        key = self.results.key_for_uri(ref.uri)
        if key is None:
            raise InputUnavailable(f"artefact {ref.id} is not in this runner's store ({ref.uri})")
        try:
            path = self.results.local_path(key)
        except FileNotFoundError:
            raise InputUnavailable(f"artefact {ref.id} missing from store")
        if "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest() != ref.id:
            raise InputUnavailable(f"artefact {ref.id}: byte hash mismatch")
        return str(path)

    def _upload(self, job_id: str, result: JobResult) -> JobResult:
        hx = job_id.split(":", 1)[1]
        arts = []
        for a in result.artefacts:
            u = urlparse(a.uri)
            if u.scheme != "file":
                arts.append(a)
                continue
            src = Path(u.path)
            key = f"results/{hx}/{src.name}"
            self.results.put(key, src)
            arts.append(ArtefactRef(**{**a.model_dump(), "uri": self.results.uri(key)}))
        return result.model_copy(update={"artefacts": arts})


def main() -> None:
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(message)s")
    token = os.environ.get("ORCH_WORKER_TOKEN")
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    orch = httpx.Client(base_url=os.environ["ORCH_URL"], headers=headers, timeout=30)
    adapter = httpx.Client(base_url=os.environ["ADAPTER_URL"], timeout=60)
    geodata = httpx.Client(base_url=os.environ["GEODATA_URL"], timeout=120)
    for attempt in range(60):  # wait for the adapter to come up
        try:
            adapter.get("/health").raise_for_status()
            break
        except httpx.HTTPError:
            time.sleep(2)
    slots = os.environ.get("RUNNER_SLOTS")
    runner = Runner(
        orch, adapter, geodata,
        cache_dir=Path(os.environ.get("CACHE_DIR", "/cache")),
        results=store_from_spec(os.environ.get("RESULTS_STORE", "local:/data/results")),
        worker_id=os.environ.get("WORKER_ID", socket.gethostname()),
        slots=int(slots) if slots else None,
        poll_seconds=float(os.environ.get("RUNNER_POLL_SECONDS", "5")),
        heartbeat_seconds=float(os.environ.get("RUNNER_HEARTBEAT_SECONDS", "60")),
    )
    signal.signal(signal.SIGTERM, lambda *_: runner.stop.set())
    runner.run_forever()


if __name__ == "__main__":
    main()
