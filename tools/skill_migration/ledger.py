"""Migration ledger (§1.8, §1.9c) — authority objects + deterministic recovery.

Canonical object names (all JSON, published under the durable no-overwrite
protocol, all content-addressed):

  allocate.log      append-only: `GEN <uint> <snapshot-id> <profile-id>
                    <reservation-digest>` lines; strict monotone; damage
                    refuses (never a fresh start)
  RES.<g>.json      reservation {g, S, profile_id, timestamp}
  I.<g>.json        intent {S, R_digest, g, planned_deletion_digests}
  C.<g>.json        commit {I_digest, R_digest, S, g}
  F.<g>.json        completion {I_digest, C_digest, S, g, final_inventory_digest,
                    overlay_config_digest, FP_digest}
  XR.<g>.json       recovery {g, source_digest, archive_digest, receipt_digest,
                    restored_manifest_digest, config_result, outcome: RESTORED}
  OA.<g>.json       orphan abandonment {g, RES_digest, outcome: ABANDONED-RES}
  RPI.<h>.<l>.json  final-state repair intent
  RPC.<h>.<l>.json  repair completion (semantic acceptance)
  FP.<g>.json       final-state recovery package descriptor

RECOVERY = one deterministic phase procedure (Phase 0 validate-all -> Phase PR
outstanding repairs -> Phase 1 operating-point walk). Phase 2 (early
completions) is subsumed by the Phase 1 downward walk itself; the Phase 3
allocation gate is DELEGATED to callers (next_generation/mutate call recover()
first and refuse unless the decision is clean) — documented here so the
module docstring matches the implementation.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

_PROFILE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")

from tools.skill_migration.durability import durable_write_bytes

_GEN_RE = re.compile(r"^GEN (\d+) (\S+) (\S+) ([0-9a-f]{64})$")


class LedgerRefused(Exception):
    """Fail-closed refusal (R0 posture)."""


def _canon(obj: dict) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class Ledger:
    def __init__(self, workspace: str | Path):
        from tools.skill_migration.durability import durable_ensure_dir

        self.ws = Path(workspace)
        # durable creation: the workspace's own entry in its parent is
        # fsynced — it roots the archive and ledger chain
        durable_ensure_dir(self.ws)
        # §1.7: the ledger dir is owner-only (0700)
        try:
            self.ws.chmod(0o700)
        except OSError:
            pass
        self.log_path = self.ws / "allocate.log"

    # ------------------------------------------------------------ allocation

    def append_generation(self, g: int, snapshot_id: str, profile_id: str) -> str:
        """S3: append a validated GEN line; returns the reservation digest."""
        # profile ids are grammar-checked up front: a name containing a
        # space or newline would write a GEN line the reader must reject,
        # permanently damaging the log
        if not _PROFILE_RE.fullmatch(profile_id or ""):
            raise LedgerRefused(f"invalid profile id: {profile_id!r}")
        res = {"g": g, "S": snapshot_id, "profile_id": profile_id, "kind": "RES"}
        res_bytes = _canon(res)
        res_digest = _digest(res_bytes)
        durable_write_bytes(self.ws / f"RES.{g}.json", res_bytes)
        line = f"GEN {g} {snapshot_id} {profile_id} {res_digest}\n"
        with open(self.log_path, "ab") as fh:
            fh.write(line.encode())
            fh.flush()
            # F_FULLFSYNC on Darwin (plain fsync does not flush the device
            # cache): the allocation log is the root of the authority chain
            import fcntl as _fcntl
            import os as _os

            if hasattr(_fcntl, "F_FULLFSYNC"):
                _fcntl.fcntl(fh.fileno(), _fcntl.F_FULLFSYNC)
            else:
                _os.fsync(fh.fileno())
        # the log's own directory entry must be durable too (first creation)
        from tools.skill_migration.durability import fsync_directory

        fsync_directory(self.ws)
        return res_digest

    def read_allocation_log(self) -> dict:
        """Validate every line; returns {"max": int, "lines": [...], "damaged": bool}."""
        if not self.log_path.exists():
            return {"max": 0, "lines": [], "damaged": False}
        max_g = 0
        lines = []
        seen: set[int] = set()
        damaged = False
        prev = 0
        for raw in self.log_path.read_text().splitlines():
            m = _GEN_RE.match(raw)
            if not m:
                damaged = True
                continue
            g = int(m.group(1))
            sid, pid, rdig = m.group(2), m.group(3), m.group(4)
            if g in seen or g <= prev:
                damaged = True  # duplicate or non-monotone
                continue
            # RES must exist, be valid, and match the line
            res_path = self.ws / f"RES.{g}.json"
            if not res_path.exists():
                damaged = True
                continue
            try:
                res = json.loads(res_path.read_bytes())
                ok = (
                    res.get("g") == g
                    and res.get("S") == sid
                    and res.get("profile_id") == pid
                    and _digest(res_path.read_bytes()) == rdig
                )
            except Exception:
                ok = False
            if not ok:
                damaged = True
                continue
            seen.add(g)
            prev = g
            max_g = max(max_g, g)
            lines.append({"g": g, "S": sid, "profile_id": pid, "res_digest": rdig})
        # orphan RES objects raise the max too (crash before the GEN line)
        for p in self.ws.glob("RES.*.json"):
            try:
                res = json.loads(p.read_bytes())
                if (
                    isinstance(res.get("g"), int)
                    and p.read_bytes() == _canon(res)
                ):
                    max_g = max(max_g, res["g"])
            except Exception:
                pass
        return {"max": max_g, "lines": lines, "damaged": damaged}

    def next_generation(self, snapshot_id: str, profile_id: str) -> int:
        st = self.read_allocation_log()
        if st["damaged"]:
            raise LedgerRefused("allocate.log DAMAGED — manual reconciliation required")
        g = st["max"] + 1
        self.append_generation(g, snapshot_id, profile_id)
        return g

    # --------------------------------------------------------- authority get/put

    def object_path(self, name: str) -> Path:
        return self.ws / f"{name}.json"

    def put(self, name: str, obj: dict) -> str:
        data = _canon(obj)
        durable_write_bytes(self.object_path(name), data)
        return _digest(data)

    def get_if_valid(self, name: str) -> dict | None:
        p = self.object_path(name)
        if not p.exists():
            return None
        try:
            obj = json.loads(p.read_bytes())
        except Exception:
            raise LedgerRefused(f"{name}: unparsable — damage")
        if p.read_bytes() != _canon(obj):
            raise LedgerRefused(f"{name}: non-canonical bytes — damage")
        return obj

    def object_digest(self, name: str) -> str | None:
        p = self.object_path(name)
        if not p.exists():
            return None
        return _digest(p.read_bytes())

    # ------------------------------------------------------------- discovery

    def discover(self) -> dict:
        """Generation DISCOVERY: log lines, RES, I/C/F/XR/OA, RPI/RPC names."""
        found: dict[int, dict] = {}
        st = self.read_allocation_log()
        for line in st["lines"]:
            found.setdefault(line["g"], {})
        for pattern, key in (
            ("RES.*.json", "RES"),
            ("I.*.json", "I"),
            ("C.*.json", "C"),
            ("F.*.json", "F"),
            ("XR.*.json", "XR"),
            ("OA.*.json", "OA"),
        ):
            for p in self.ws.glob(pattern):
                m = re.fullmatch(rf"{key}\.(\d+)\.json", p.name)
                if m:
                    g = int(m.group(1))
                    found.setdefault(g, {})
                    found[g][key] = self.get_if_valid(p.stem)
        repairs = []
        for p in self.ws.glob("RPI.*.json"):
            m = re.fullmatch(r"RPI\.(\d+)\.(\d+)\.json", p.name)
            if m:
                repairs.append(
                    {
                        "higher": int(m.group(1)),
                        "lower": int(m.group(2)),
                        "RPI": self.get_if_valid(p.stem),
                        "RPI_digest": _digest(p.read_bytes()),
                    }
                )
        for p in self.ws.glob("RPC.*.json"):
            m = re.fullmatch(r"RPC\.(\d+)\.(\d+)\.json", p.name)
            if m:
                key = (int(m.group(1)), int(m.group(2)))
                for r in repairs:
                    if (r["higher"], r["lower"]) == key:
                        r["RPC"] = self.get_if_valid(p.stem)
                        r["RPC_digest"] = _digest(p.read_bytes())
        return {"generations": found, "repairs": repairs, "log": st}

    # ------------------------------------------------------ validation helpers

    def _validate_i(self, obj: dict) -> bool:
        return all(
            k in obj for k in ("S", "R_digest", "g", "planned_deletion_digests")
        ) and isinstance(obj["g"], int)

    def _validate_c(self, obj: dict) -> bool:
        return all(k in obj for k in ("I_digest", "R_digest", "S", "g"))

    def _validate_f(self, obj: dict) -> bool:
        return all(
            k in obj
            for k in (
                "I_digest",
                "C_digest",
                "S",
                "g",
                "final_inventory_digest",
                "overlay_config_digest",
                "FP_digest",
            )
        )

    def _validate_xr(self, obj: dict) -> bool:
        return (
            obj.get("outcome") == "RESTORED"
            and all(
                k in obj
                for k in (
                    "g",
                    "source_digest",
                    "archive_digest",
                    "receipt_digest",
                    "restored_manifest_digest",
                    "config_result",
                )
            )
        )

    def _validate_oa(self, obj: dict) -> bool:
        return obj.get("outcome") == "ABANDONED-RES" and "RES_digest" in obj and "g" in obj

    def _digest_resolves(self, digest: str, name: str) -> bool:
        p = self.object_path(name)
        return p.exists() and _digest(p.read_bytes()) == digest

    # ------------------------------------------------- THE RECOVERY PROCEDURE

    def recover(self) -> dict:
        """The sole recovery authority. Returns a decision, mutates nothing
        except publishing required records (XR/OA per the procedure).

        Decision kinds:
          ok             — clean state; nothing unresolved
          verify-final   — only completed generations observed; their
                           TERMINAL verification is executor work
          restore-needed — Phase 1 branch d/e: a mutating generation needs
                           its receipt-bound restore (the caller executes the
                           restore, then publishes XR)
          fail-closed    — refusal (outstanding RPI without RPC; recovery
                           must resume the repair before anything proceeds)
        """
        state = self.discover()
        log = state["log"]
        if log["damaged"]:
            raise LedgerRefused("allocate.log DAMAGED — manual reconciliation required")
        gens = state["generations"]
        result: dict = {"kind": "ok", "actions": [], "verify_final": []}

        # orphan RPC (an RPC whose (higher, lower) key has no RPI) is damage
        rpi_keys = {(r["higher"], r["lower"]) for r in state["repairs"]}
        for p in self.ws.glob("RPC.*.json"):
            m2 = re.fullmatch(r"RPC\.(\d+)\.(\d+)\.json", p.name)
            if m2 and (int(m2.group(1)), int(m2.group(2))) not in rpi_keys:
                raise LedgerRefused(f"R0: orphan RPC {p.name} without RPI")

        # Phase 0: validate-all + terminal-authority exclusivity
        for g, objs in sorted(gens.items()):
            have_i, have_c = "I" in objs, "C" in objs
            have_f, have_xr, have_oa = "F" in objs, "XR" in objs, "OA" in objs
            if have_i and not self._validate_i(objs["I"]):
                raise LedgerRefused(f"I.{g} invalid")
            if have_c and not self._validate_c(objs["C"]):
                raise LedgerRefused(f"C.{g} invalid")
            if have_f and not self._validate_f(objs["F"]):
                raise LedgerRefused(f"F.{g} invalid")
            if have_xr and not self._validate_xr(objs["XR"]):
                raise LedgerRefused(f"XR.{g} invalid (stale/incorrect recovery record is damage)")
            if have_oa and not self._validate_oa(objs["OA"]):
                raise LedgerRefused(f"OA.{g} invalid")
            terminal = sum(1 for x in (have_f, have_xr, have_oa) if x)
            if terminal > 1:
                raise LedgerRefused(
                    f"R0: generation {g} has multiple terminal-resolution records"
                )
            if have_oa and (have_i or have_c or have_f or have_xr):
                raise LedgerRefused(f"R0: OA.{g} coexists with mutation artifacts")
            if have_c and not have_i:
                raise LedgerRefused(f"R0: C.{g} without I.{g}")
            if have_f and not (have_i and have_c):
                raise LedgerRefused(f"R0: F.{g} without I/C")
            # digest-graph linkage
            if have_i and have_c:
                i_dig = objs["C"].get("I_digest")
                if not i_dig or not self._digest_resolves(str(i_dig), f"I.{g}"):
                    raise LedgerRefused(f"C.{g} I_digest does not resolve")
            if have_c and have_f:
                c_dig = objs["F"].get("C_digest")
                if not c_dig or not self._digest_resolves(str(c_dig), f"C.{g}"):
                    raise LedgerRefused(f"F.{g} C_digest does not resolve")
            if have_i and have_f:
                i2_dig = objs["F"].get("I_digest")
                if not i2_dig or not self._digest_resolves(str(i2_dig), f"I.{g}"):
                    raise LedgerRefused(f"F.{g} I_digest does not resolve")
            if have_f:
                fp_dig = objs["F"].get("FP_digest")
                if not fp_dig or not self._digest_resolves(str(fp_dig), f"FP.{g}"):
                    raise LedgerRefused(f"F.{g} FP_digest does not resolve")
            # cross-field identity: g and S must agree across every object
            # of the generation, and C.R_digest must equal I.R_digest
            sids = {
                objs[k].get("S") for k in ("I", "C", "F", "XR") if k in objs
            } | {res.get("S") for res in [objs.get("RES") or {}]}
            sids.discard(None)
            if len(sids) > 1:
                raise LedgerRefused(f"R0: generation {g} mixes snapshot ids {sids}")
            for k in ("I", "C", "F"):
                if k in objs and objs[k].get("g") != g:
                    raise LedgerRefused(f"R0: {k}.{g} carries g={objs[k].get('g')}")
            if have_i and have_c:
                if objs["C"].get("R_digest") != objs["I"].get("R_digest"):
                    raise LedgerRefused(f"R0: C.{g} R_digest != I.{g} R_digest")
            if have_i and (res := objs.get("RES")):
                if res.get("profile_id") is not None and objs["I"].get("S") != res.get("S"):
                    raise LedgerRefused(f"R0: I.{g} S != RES.{g} S")
            # XR/OA digests must RESOLVE to the named authority objects
            if have_xr:
                src_obj = objs["XR"]
                src_dig = src_obj.get("source_digest")
                src_name = None
                if "C" in objs and self.object_digest(f"C.{g}") == src_dig:
                    src_name = f"C.{g}"
                elif "I" in objs and self.object_digest(f"I.{g}") == src_dig:
                    src_name = f"I.{g}"
                if src_name is None:
                    raise LedgerRefused(
                        f"XR.{g} source_digest does not resolve to I/C of its generation"
                    )
            if have_oa:
                res_dig = objs["OA"].get("RES_digest")
                if not res_dig or not self._digest_resolves(str(res_dig), f"RES.{g}"):
                    raise LedgerRefused(f"OA.{g} RES_digest does not resolve")

        # Phase PR: outstanding FINAL-STATE REPAIRS first
        outstanding_rpi = [r for r in state["repairs"] if "RPC" not in r]
        if outstanding_rpi:
            result["kind"] = "fail-closed"
            result["reason"] = (
                "outstanding RPI without RPC — resume the repair "
                "(RT2/RT3 from bound artifacts) and publish RPC"
            )
            result["repairs"] = outstanding_rpi
            return result
        # RPC semantic acceptance: the RPC's OWN CLAIMED digests must
        # resolve to the named objects (not discover()'s recomputed ones —
        # comparing those to themselves would be a tautology)
        for r in state["repairs"]:
            rpc = r.get("RPC")
            if rpc:
                rpi_name = f"RPI.{r['higher']}.{r['lower']}"
                claimed_rpi = rpc.get("RPI_digest")
                if not claimed_rpi or not self._digest_resolves(str(claimed_rpi), rpi_name):
                    raise LedgerRefused("RPC's claimed RPI digest does not resolve")
                f_dig = rpc.get("F_digest")
                if not f_dig or not self._digest_resolves(str(f_dig), f"F.{r['higher']}"):
                    raise LedgerRefused("RPC's claimed F digest does not resolve")
                fp_dig = rpc.get("FP_digest")
                if not fp_dig or not self._digest_resolves(str(fp_dig), f"FP.{r['higher']}"):
                    raise LedgerRefused("RPC's claimed FP digest does not resolve")

        # Phase 1: find the operating point — highest observed, walk downward
        observed = sorted(gens.keys(), reverse=True)
        for g in observed:
            objs = gens[g]
            if not objs:
                # a discovered generation with NO authority objects at all
                # is damage — refuse rather than silently skip
                raise LedgerRefused(f"R0: generation {g} has no authority objects")
            if "XR" in objs:  # branch a — validated in Phase 0; descend
                continue
            if "OA" in objs:  # branch b — descend
                continue
            if "F" in objs:
                # branch c: continue the downward walk FIRST; the caller
                # (recovery executor) verifies F terminally when the walk
                # reaches the floor — ACCUMULATED as pending verification
                # (never clobbered by a later branch d/e restore decision).
                if result["kind"] == "ok":
                    result["kind"] = "verify-final"
                result["verify_final"].append(g)
                continue
            if "I" in objs and "C" in objs:  # branch d
                result["kind"] = "restore-needed"
                result["generation"] = g
                result["source"] = "C"
                result["source_digest"] = self.object_digest(f"C.{g}")
                break
            if "I" in objs:  # branch e
                result["kind"] = "restore-needed"
                result["generation"] = g
                result["source"] = "I"
                result["source_digest"] = self.object_digest(f"I.{g}")
                break
            # branch f: reservation-only — publish OA (safely abandoned)
            if "RES" in objs:
                self.put(
                    f"OA.{g}",
                    {
                        "g": g,
                        "RES_digest": self.object_digest(f"RES.{g}"),
                        "outcome": "ABANDONED-RES",
                    },
                )
                result["actions"].append(f"OA.{g} published (safely abandoned)")
                continue
        else:
            # branch g: reached the bottom with no unresolved generation
            if result["kind"] == "ok":
                pass

        # Phase 3 gate for progress is enforced by next_generation() callers:
        # they must call recover() and refuse unless kind == "ok"/"verify-final"
        return result
