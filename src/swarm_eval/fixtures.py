"""Scenario manifest integrity (Fix B13), 4-stream CRN, S1-S8 worlds, and sealed holdout crypto."""

from __future__ import annotations

import argparse
import copy
import gzip
import hashlib
import hmac
import io
import json
import os
import random
import shutil
import stat
import subprocess
import tarfile
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

import yaml

from swarm_rocket.contracts import (
    AckStatus,
    ActionCommand,
    AssetAvailability,
    AssetState,
    ENERGY_KWH_TO_KJ,
    ENERGY_MJ_TO_KJ,
    MASS_T_TO_KG,
    SubmitReceipt,
)
from swarm_rocket.sim_lab import ScenarioAMilestones, ScenarioCIndustrialOps, SimClock

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
DEFAULT_MANIFEST_PATH = REPO_ROOT / "configs" / "scenario_manifest.yaml"
DEFAULT_ENV_FREEZE_PATH = REPO_ROOT / "artifacts" / "env_freeze.sha256"
DEFAULT_SEALED_DIR = Path("/home/user/swarm-rocket-eval-sealed")

CRN_STREAM_NAMES: Tuple[str, ...] = (
    "rng_physics",
    "rng_machines",
    "rng_comms",
    "rng_policy",
)

PUBLIC_SCENARIOS: Tuple[str, ...] = (
    "S1_TURN_MISSION",
    "S2_WALLCLOCK_DRIFT",
    "S3_IND_MAINT",
    "S4_PARTIAL_OBS",
)

HOLDOUT_SCENARIOS: Tuple[str, ...] = (
    "S5_HIDDEN_BREAKDOWN",
    "S6_HIDDEN_REV_CONFLICT",
    "S7_HIDDEN_ACK_IFACE",
    "S8_HIDDEN_RESERVE_ONLY",
)

EXTENDED_SCENARIOS: Tuple[str, ...] = (
    "S9_BRANCH_MISSION",
    "S10_PARALLEL_PLANT_M6_16",
    "S11_SHIPYARD_PRIVATE_CHANNELS",
    "S12_FRONTIER_2D",
)

_SEAL_MAGIC = b"SWARMENC1"
_NONCE_LEN = 16
_TAG_LEN = 32


class HoldoutIntegrityError(RuntimeError):
    """Raised when sealed holdout decryption, HMAC verification, or archive extraction fails."""


# ---------------------------------------------------------------------------
# Manifest Integrity & Environment Freeze (Fix B13)
# ---------------------------------------------------------------------------
def load_manifest(manifest_path: str | Path = DEFAULT_MANIFEST_PATH) -> Dict[str, Any]:
    path = Path(manifest_path)
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Manifest at {path} did not parse to a mapping")
    return data


def canonical_manifest_json(manifest_data: Mapping[str, Any]) -> str:
    return json.dumps(manifest_data, sort_keys=True, separators=(",", ":"))


def compute_manifest_sha256(manifest_path: str | Path = DEFAULT_MANIFEST_PATH) -> str:
    """Compute SHA-256 over canonical JSON of scenario_manifest.yaml on disk (Fix B13)."""
    data = load_manifest(manifest_path)
    canonical = canonical_manifest_json(data).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def verify_manifest_sha256(
    manifest_path: str | Path = DEFAULT_MANIFEST_PATH,
    expected_sha256: Optional[str] = None,
) -> Tuple[bool, str]:
    actual = compute_manifest_sha256(manifest_path)
    if expected_sha256 is None:
        return True, actual
    return hmac.compare_digest(actual, expected_sha256.strip().lower()), actual


def compute_file_sha256(file_path: str | Path) -> str:
    h = hashlib.sha256()
    with Path(file_path).open("rb") as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def write_env_freeze(
    out_path: str | Path = DEFAULT_ENV_FREEZE_PATH,
    manifest_path: str | Path = DEFAULT_MANIFEST_PATH,
    lock_path: Optional[str | Path] = None,
    repo_root: Optional[str | Path] = None,
) -> Dict[str, str]:
    """Write artifacts/env_freeze.sha256 from real manifest + uv.lock files on disk (Fix B13)."""
    root = Path(repo_root) if repo_root is not None else REPO_ROOT
    m_path = Path(manifest_path)
    l_path = Path(lock_path) if lock_path is not None else (root / "uv.lock")
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)

    entries: List[Tuple[str, str]] = []
    for target in (m_path, l_path):
        if target.exists():
            try:
                rel = target.resolve().relative_to(root.resolve()).as_posix()
            except ValueError:
                rel = target.name
            entries.append((rel, compute_file_sha256(target)))

    lines = [f"{digest}  {rel}\n" for rel, digest in entries]
    out.write_text("".join(lines), encoding="utf-8")
    return {rel: digest for rel, digest in entries}


# ---------------------------------------------------------------------------
# 4-Stream Common Random Numbers (CRN)
# ---------------------------------------------------------------------------
def stream_seed_int(seed: int, stream_name: str) -> int:
    digest = hashlib.sha256(f"{int(seed)}:{stream_name}".encode("utf-8")).digest()
    return int.from_bytes(digest, "big")


def make_crn_streams(seed: int) -> Dict[str, random.Random]:
    """Instantiate the 4 isolated CRN PRNG streams for (seed, stream_name)."""
    return {name: random.Random(stream_seed_int(seed, name)) for name in CRN_STREAM_NAMES}


# ---------------------------------------------------------------------------
# Sealed Holdout Authenticated Encryption (age CLI or Python SHA-256 CTR + HMAC)
# ---------------------------------------------------------------------------
def _parse_key_bytes(key_path: Path) -> bytes:
    if not key_path.exists():
        raise HoldoutIntegrityError(f"Holdout key file missing: {key_path}")
    try:
        raw = key_path.read_bytes()
    except OSError as exc:
        raise HoldoutIntegrityError(f"Cannot read holdout key file {key_path}: {exc}") from exc

    stripped = raw.strip()
    if len(raw) == 32:
        return raw
    try:
        text = stripped.decode("utf-8")
        if len(text) == 64:
            return bytes.fromhex(text)
    except (UnicodeDecodeError, ValueError):
        pass
    if len(stripped) >= 16:
        return hashlib.sha256(stripped).digest()
    raise HoldoutIntegrityError(f"Invalid holdout key length in {key_path}")


def _derive_subkeys(master_key: bytes) -> Tuple[bytes, bytes]:
    enc_key = hashlib.sha256(b"swarm-rocket-enc-v1:" + master_key).digest()
    mac_key = hashlib.sha256(b"swarm-rocket-mac-v1:" + master_key).digest()
    return enc_key, mac_key


def _ctr_xor(data: bytes, enc_key: bytes, nonce: bytes) -> bytes:
    out = bytearray(len(data))
    counter = 0
    pos = 0
    n = len(data)
    while pos < n:
        block = hashlib.sha256(enc_key + nonce + counter.to_bytes(8, "big")).digest()
        take = min(32, n - pos)
        for i in range(take):
            out[pos + i] = data[pos + i] ^ block[i]
        pos += take
        counter += 1
    return bytes(out)


def _build_deterministic_targz(source_dir: Path) -> bytes:
    buf = io.BytesIO()
    with gzip.GzipFile(fileobj=buf, mode="wb", mtime=0) as gz:
        with tarfile.open(fileobj=gz, mode="w") as tf:
            files = sorted(p for p in source_dir.rglob("*") if p.is_file())
            for file_path in files:
                rel = file_path.relative_to(source_dir).as_posix()
                info = tf.gettarinfo(str(file_path), arcname=rel)
                info.uid = 0
                info.gid = 0
                info.uname = ""
                info.gname = ""
                info.mtime = 0
                info.mode = 0o444
                with file_path.open("rb") as f:
                    tf.addfile(info, f)
    return buf.getvalue()


def _safe_extract_targz(tar_gz_bytes: bytes, dest_dir: Path) -> None:
    dest_resolved = dest_dir.resolve()
    try:
        bio = io.BytesIO(tar_gz_bytes)
        with tarfile.open(fileobj=bio, mode="r:gz") as tf:
            members = tf.getmembers()
            for m in members:
                if m.issym() or m.islnk():
                    raise HoldoutIntegrityError(f"Unsafe link member in holdout archive: {m.name}")
                member_path = (dest_resolved / m.name).resolve()
                if member_path != dest_resolved and dest_resolved not in member_path.parents:
                    raise HoldoutIntegrityError(f"Path traversal detected in holdout archive: {m.name}")
            tf.extractall(dest_resolved, members=members, filter="data")
    except HoldoutIntegrityError:
        raise
    except (tarfile.TarError, gzip.BadGzipFile, EOFError, OSError, ValueError) as exc:
        raise HoldoutIntegrityError(f"Corrupt holdout tar.gz payload: {exc}") from exc


def _chmod_writable_if_exists(path: Path) -> None:
    if path.exists():
        mode = path.stat().st_mode
        path.chmod(mode | stat.S_IWUSR)


def seal_archive(
    source_dir: str | Path,
    output_path: str | Path,
    key_path: str | Path,
    manifest_hash_path: Optional[str | Path] = None,
    use_age_if_available: bool = True,
) -> Dict[str, Any]:
    """Seal source_dir into an encrypted archive (age CLI if present, else SHA-256 CTR + HMAC)."""
    src = Path(source_dir)
    out = Path(output_path)
    kpath = Path(key_path)
    if not src.is_dir():
        raise FileNotFoundError(f"Source directory does not exist: {src}")

    out.parent.mkdir(parents=True, exist_ok=True)
    kpath.parent.mkdir(parents=True, exist_ok=True)

    tar_bytes = _build_deterministic_targz(src)
    age_bin = shutil.which("age") if use_age_if_available else None
    age_keygen_bin = shutil.which("age-keygen") if use_age_if_available else None

    backend = "python_ctr_hmac"
    if age_bin and age_keygen_bin and str(out).endswith(".age"):
        backend = "age"
        if not kpath.exists():
            res = subprocess.run([age_keygen_bin, "-o", str(kpath)], capture_output=True, text=True, check=True)
            _ = res
            kpath.chmod(0o400)
        pub_res = subprocess.run([age_keygen_bin, "-y", str(kpath)], capture_output=True, text=True, check=True)
        recipient = pub_res.stdout.strip()
        _chmod_writable_if_exists(out)
        enc_res = subprocess.run(
            [age_bin, "-r", recipient, "-o", str(out)],
            input=tar_bytes,
            capture_output=True,
            check=True,
        )
        _ = enc_res
        out.chmod(0o400)
    else:
        if kpath.exists():
            master_key = _parse_key_bytes(kpath)
        else:
            master_key = os.urandom(32)
            kpath.write_text(master_key.hex() + "\n", encoding="utf-8")
            kpath.chmod(0o400)

        enc_key, mac_key = _derive_subkeys(master_key)
        nonce = os.urandom(_NONCE_LEN)
        ciphertext = _ctr_xor(tar_bytes, enc_key, nonce)
        tag = hmac.new(mac_key, _SEAL_MAGIC + nonce + ciphertext, hashlib.sha256).digest()
        sealed_bytes = _SEAL_MAGIC + nonce + ciphertext + tag

        _chmod_writable_if_exists(out)
        out.write_bytes(sealed_bytes)
        out.chmod(0o400)

    archive_sha = compute_file_sha256(out)
    source_hashes: Dict[str, str] = {}
    for fp in sorted(p for p in src.rglob("*") if p.is_file()):
        source_hashes[fp.relative_to(src).as_posix()] = compute_file_sha256(fp)

    if manifest_hash_path is not None:
        mh_path = Path(manifest_hash_path)
        mh_path.parent.mkdir(parents=True, exist_ok=True)
        _chmod_writable_if_exists(mh_path)
        lines = [f"{archive_sha}  {out.name}\n"]
        for rel, digest in source_hashes.items():
            lines.append(f"{digest}  holdout/{rel}\n")
        mh_path.write_text("".join(lines), encoding="utf-8")
        mh_path.chmod(0o400)

    return {
        "backend": backend,
        "archive_path": str(out),
        "archive_sha256": archive_sha,
        "key_path": str(kpath),
        "source_files": source_hashes,
    }


def unseal_archive(
    archive_path: str | Path,
    key_path: str | Path,
    dest_dir: str | Path,
    read_only: bool = True,
) -> Path:
    """Verify and decrypt sealed holdout archive into dest_dir; raises HoldoutIntegrityError on tamper."""
    arc = Path(archive_path)
    kpath = Path(key_path)
    dest = Path(dest_dir)
    if not arc.exists():
        raise HoldoutIntegrityError(f"Holdout archive missing: {arc}")
    if not kpath.exists():
        raise HoldoutIntegrityError(f"Holdout key missing: {kpath}")

    dest.mkdir(parents=True, exist_ok=True)

    age_bin = shutil.which("age")
    if str(arc).endswith(".age") and age_bin:
        dec = subprocess.run([age_bin, "-d", "-i", str(kpath), str(arc)], capture_output=True)
        if dec.returncode != 0:
            raise HoldoutIntegrityError(f"age decryption failed: {dec.stderr.decode('utf-8', 'replace')}")
        tar_bytes = dec.stdout
    else:
        blob = arc.read_bytes()
        min_len = len(_SEAL_MAGIC) + _NONCE_LEN + _TAG_LEN
        if len(blob) <= min_len or not blob.startswith(_SEAL_MAGIC):
            raise HoldoutIntegrityError("Malformed sealed holdout archive header or length")

        master_key = _parse_key_bytes(kpath)
        enc_key, mac_key = _derive_subkeys(master_key)
        nonce_start = len(_SEAL_MAGIC)
        ct_start = nonce_start + _NONCE_LEN
        tag_start = len(blob) - _TAG_LEN

        nonce = blob[nonce_start:ct_start]
        ciphertext = blob[ct_start:tag_start]
        tag = blob[tag_start:]
        expected_tag = hmac.new(mac_key, _SEAL_MAGIC + nonce + ciphertext, hashlib.sha256).digest()
        if not hmac.compare_digest(tag, expected_tag):
            raise HoldoutIntegrityError("Holdout HMAC verification failed (tampered archive or wrong key)")
        tar_bytes = _ctr_xor(ciphertext, enc_key, nonce)

    _safe_extract_targz(tar_bytes, dest)

    if read_only:
        for p in sorted(dest.rglob("*"), reverse=True):
            if p.is_file():
                p.chmod(0o400)
            elif p.is_dir():
                p.chmod(0o500)
        dest.chmod(0o500)

    return dest


# ---------------------------------------------------------------------------
# Scenario Spec Builders & Generation (Public S1-S4 & Holdout S5-S8)
# ---------------------------------------------------------------------------
def build_public_specs(manifest_path: str | Path = DEFAULT_MANIFEST_PATH) -> Dict[str, Any]:
    manifest = load_manifest(manifest_path)
    scenarios = manifest.get("scenarios", {})
    smoke = manifest.get("eval_allocation", {}).get("smoke_test", {})
    return {
        "manifest_sha256": compute_manifest_sha256(manifest_path),
        "split": "public",
        "scenarios": {sid: scenarios[sid] for sid in PUBLIC_SCENARIOS if sid in scenarios},
        "smoke_seed_blocks": smoke.get("seed_blocks", {}),
        "crn_streams": list(CRN_STREAM_NAMES),
    }


def build_holdout_specs(manifest_path: str | Path = DEFAULT_MANIFEST_PATH) -> Dict[str, Any]:
    manifest = load_manifest(manifest_path)
    scenarios = manifest.get("scenarios", {})
    sel = manifest.get("eval_allocation", {}).get("selection_benchmark", {})
    seed_blocks = sel.get("seed_blocks", {})
    holdout_blocks = {sid: seed_blocks[sid] for sid in HOLDOUT_SCENARIOS if sid in seed_blocks}
    return {
        "manifest_sha256": compute_manifest_sha256(manifest_path),
        "split": "holdout_sealed",
        "scenarios": {sid: scenarios[sid] for sid in HOLDOUT_SCENARIOS if sid in scenarios},
        "seed_blocks": holdout_blocks,
        "seed_range": manifest.get("seed_ranges", {}).get("holdout_sealed", [30000, 39999]),
        "parameters": {
            "S5_HIDDEN_BREAKDOWN": {"capacity_drop_pct_range": [0.40, 0.60], "breakdown_tick_range": [4, 7]},
            "S6_HIDDEN_REV_CONFLICT": {"tick_ms": 500, "conflict_events_range": [2, 3]},
            "S7_HIDDEN_ACK_IFACE": {"schema_rev": "swarm-rocket/1.1", "drop_ack_rate": 0.4},
            "S8_HIDDEN_RESERVE_ONLY": {"min_reserve_pct": 18.0, "m3_shock_fuel_range": [6.0, 10.0]},
        },
        "crn_streams": list(CRN_STREAM_NAMES),
    }


def generate_public_fixtures(
    out_dir: str | Path,
    manifest_path: str | Path = DEFAULT_MANIFEST_PATH,
) -> Path:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    specs = build_public_specs(manifest_path)
    target = out / "s1_s4_public_specs.json"
    target.write_text(json.dumps(specs, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return target


def generate_and_seal_holdout(
    sealed_dir: str | Path = DEFAULT_SEALED_DIR,
    manifest_path: str | Path = DEFAULT_MANIFEST_PATH,
    archive_name: str = "holdout_sealed.tar.gz.age",
) -> Dict[str, Any]:
    """Generate S5-S8 holdout specs and seal them outside git into sealed_dir."""
    sdir = Path(sealed_dir)
    sdir.mkdir(parents=True, exist_ok=True)
    try:
        sdir.chmod(0o700)
    except OSError:
        pass

    specs = build_holdout_specs(manifest_path)
    with tempfile.TemporaryDirectory(prefix="swarm_holdout_stage_") as tmp:
        stage = Path(tmp)
        (stage / "holdout_specs.json").write_text(
            json.dumps(specs, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        for sid in HOLDOUT_SCENARIOS:
            block = specs["seed_blocks"].get(sid, [34000, 34059])
            seeds = list(range(int(block[0]), int(block[1]) + 1))
            (stage / f"{sid}.json").write_text(
                json.dumps(
                    {
                        "scenario_id": sid,
                        "spec": specs["scenarios"].get(sid, {}),
                        "parameters": specs["parameters"].get(sid, {}),
                        "seeds": seeds,
                    },
                    indent=2,
                    sort_keys=True,
                )
                + "\n",
                encoding="utf-8",
            )
        result = seal_archive(
            source_dir=stage,
            output_path=sdir / archive_name,
            key_path=sdir / ".holdout.key",
            manifest_hash_path=sdir / "holdout_manifest.sha256",
        )
    return result


# ---------------------------------------------------------------------------
# S1-S8 Deterministic Scenario Worlds (4-Stream CRN)
# ---------------------------------------------------------------------------
class S1TurnMissionWorld(ScenarioAMilestones):
    """S1_TURN_MISSION: Turn-based M0->M4 mission with tight fuel budget via rng_physics."""

    def __init__(self, match_id: str, seed: int, crn: Optional[Dict[str, random.Random]] = None):
        self.crn = crn or make_crn_streams(seed)
        super().__init__(match_id=match_id, seed=seed)
        # Re-draw mission physics parameters strictly from rng_physics CRN stream
        r_phys = self.crn["rng_physics"]
        self.launch_fuel_cost = r_phys.randint(35, 45)
        self.escape_fuel_cost = r_phys.randint(25, 35)
        self.return_fuel_cost = r_phys.randint(10, 15)
        self.initial_fuel = 100.0
        self.state["fuel"] = self.initial_fuel
        self.scenario_id = "S1_TURN_MISSION"

    def observe(self, unit_id: str = "commander-1") -> Dict[str, Any]:
        obs = super().observe(unit_id=unit_id)
        obs["scenario_id"] = self.scenario_id
        obs["scenario"] = self.scenario_id
        obs["initial_resources"] = {"fuel_kg": self.initial_fuel}
        return obs

    def step_tick(self, n: int = 1) -> None:
        self.clock.advance_ticks(n)
        if self.clock.world_tick >= self.state["max_ticks"] and not self.state["done"]:
            self.state["done"] = True
        self.revision += 1


class S2WallclockDriftWorld(ScenarioAMilestones):
    """S2_WALLCLOCK_DRIFT: Continuous clock drift (tick_ms 200..500) advancing ticks during latency."""

    def __init__(self, match_id: str, seed: int, crn: Optional[Dict[str, random.Random]] = None):
        self.crn = crn or make_crn_streams(seed)
        super().__init__(match_id=match_id, seed=seed)
        r_phys = self.crn["rng_physics"]
        tick_ms = r_phys.choice([200, 250, 400, 500])
        self.clock = SimClock(tick_ms=tick_ms)
        self.launch_fuel_cost = r_phys.randint(35, 44)
        self.escape_fuel_cost = r_phys.randint(25, 34)
        self.return_fuel_cost = r_phys.randint(10, 14)
        self.initial_fuel = 100.0
        self.state["fuel"] = self.initial_fuel
        self.state["max_ticks"] = 36
        self.scenario_id = "S2_WALLCLOCK_DRIFT"
        self._accum_ms: float = 0.0

    def advance_world(self, dt_ms: float) -> int:
        if dt_ms <= 0:
            return 0
        self._accum_ms += float(dt_ms)
        whole_ms = int(self._accum_ms)
        if whole_ms <= 0:
            return 0
        self._accum_ms -= whole_ms
        ticks = self.clock.advance_ms(whole_ms)
        if ticks > 0:
            self.revision += ticks
        if self.clock.world_tick >= self.state["max_ticks"] and not self.state["done"]:
            self.state["done"] = True
            self.state["failure_reason"] = "F_WALLCLOCK_TIMEOUT"
        return ticks

    def step_tick(self, n: int = 1) -> None:
        self.advance_world(n * self.clock.tick_ms)

    def apply(self, cmd: ActionCommand) -> SubmitReceipt:
        rem_ms = self.clock.world_ts_ms % self.clock.tick_ms
        rec = super().apply(cmd)
        if rem_ms and rec.state == AckStatus.ACCEPTED.value:
            self.clock.world_ts_ms = self.clock.world_tick * self.clock.tick_ms + rem_ms
        return rec

    def observe(self, unit_id: str = "commander-1") -> Dict[str, Any]:
        obs = super().observe(unit_id=unit_id)
        obs["scenario_id"] = self.scenario_id
        obs["scenario"] = self.scenario_id
        obs["initial_resources"] = {"fuel_kg": self.initial_fuel}
        return obs


class S3IndustrialMaintWorld(ScenarioCIndustrialOps):
    """S3_IND_MAINT: Industrial chain with solar/shadow cycles, ore variance, and thermal drift."""

    def __init__(self, match_id: str, seed: int, crn: Optional[Dict[str, random.Random]] = None):
        self.crn = crn or make_crn_streams(seed)
        super().__init__(match_id=match_id, seed=seed)
        r_phys = self.crn["rng_physics"]
        r_mach = self.crn["rng_machines"]
        self.fault_trigger_tick = r_mach.randint(3, 6)
        self.base_solar_output = r_phys.choice([4, 5])
        self.solar_output = self.base_solar_output
        self.ore_yield = r_mach.choice([3, 4])
        self.scenario_id = "S3_IND_MAINT"
        self.initial_energy = float(self.state["energy"])

    def step_tick(self) -> None:
        # Solar/shadow cycle modulates effective solar_output
        shadow_phase = (self.clock.world_tick % 4) == 3
        self.solar_output = max(2, self.base_solar_output - (2 if shadow_phase else 0))
        super().step_tick()

    def apply(self, cmd: ActionCommand) -> SubmitReceipt:
        rec = super().apply(cmd)
        if rec.state == AckStatus.ACCEPTED.value and cmd.action_type == "mine_ore" and self.ore_yield > 3:
            self.state["ore"] += self.ore_yield - 3
        return rec

    def observe(self, unit_id: str = "coordinator") -> Dict[str, Any]:
        obs = super().observe(unit_id=unit_id)
        obs["scenario_id"] = self.scenario_id
        obs["scenario"] = self.scenario_id
        obs["state"]["solar_output"] = self.solar_output
        obs["initial_resources"] = {"energy_kj": float(self.state["energy_cap"]) * ENERGY_KWH_TO_KJ}
        return obs


class S4PartialObsWorld(ScenarioAMilestones):
    """S4_PARTIAL_OBS: 3 orthogonal staleness patterns driven by rng_comms."""

    def __init__(self, match_id: str, seed: int, crn: Optional[Dict[str, random.Random]] = None):
        self.crn = crn or make_crn_streams(seed)
        super().__init__(match_id=match_id, seed=seed)
        r_phys = self.crn["rng_physics"]
        r_comms = self.crn["rng_comms"]
        self.launch_fuel_cost = r_phys.randint(35, 44)
        self.escape_fuel_cost = r_phys.randint(25, 34)
        self.return_fuel_cost = r_phys.randint(10, 14)
        self.initial_fuel = 100.0
        self.state["fuel"] = self.initial_fuel
        self.state["max_ticks"] = 14
        self.scenario_id = "S4_PARTIAL_OBS"
        self.orbital_ttl_ticks = 2
        self.thermal_drift_bias_c = round(r_comms.uniform(1.5, 4.5), 2)
        self.inventory_delay_ticks = r_comms.choice([1, 2])
        self._last_obs_tick = 0

    def observe(self, unit_id: str = "commander-1") -> Dict[str, Any]:
        obs = super().observe(unit_id=unit_id)
        r_comms = self.crn["rng_comms"]
        tick = self.clock.world_tick
        cycle_len = self.orbital_ttl_ticks + 1
        orbital_age_ms = (3 * self.clock.tick_ms) if (tick % cycle_len == self.orbital_ttl_ticks) else 0
        thermal_age_ms = r_comms.choice([0, self.clock.tick_ms])
        inventory_age_ms = self.inventory_delay_ticks * self.clock.tick_ms
        obs["scenario_id"] = self.scenario_id
        obs["scenario"] = self.scenario_id
        obs["sensor_ages_ms"] = {
            "swarm-hq": orbital_age_ms,
            "vehicle": thermal_age_ms,
            "fuel_kg": inventory_age_ms,
        }
        obs["telemetry"] = {
            "orbital_ttl_ticks": self.orbital_ttl_ticks,
            "thermal_c": 22.0 + self.thermal_drift_bias_c,
            "thermal_drift_bias_c": self.thermal_drift_bias_c,
            "inventory_delay_ticks": self.inventory_delay_ticks,
        }
        obs["state"]["staleness_patterns"] = [
            "orbital_ttl_2ticks",
            "thermal_drift_bias",
            "delayed_inventory",
        ]
        obs["initial_resources"] = {"fuel_kg": self.initial_fuel}
        return obs

    def step_tick(self, n: int = 1) -> None:
        self.clock.advance_ticks(n)
        if self.clock.world_tick >= self.state["max_ticks"] and not self.state["done"]:
            self.state["done"] = True
        self.revision += 1


class S5HiddenBreakdownWorld(ScenarioCIndustrialOps):
    """S5_HIDDEN_BREAKDOWN: Mid-run parameterized industrial capacity drop via rng_machines."""

    def __init__(
        self,
        match_id: str,
        seed: int,
        crn: Optional[Dict[str, random.Random]] = None,
        params: Optional[Mapping[str, Any]] = None,
    ):
        self.crn = crn or make_crn_streams(seed)
        super().__init__(match_id=match_id, seed=seed)
        cfg = dict(params or {})
        drop_range = cfg.get("capacity_drop_pct_range", [0.40, 0.60])
        tick_range = cfg.get("breakdown_tick_range", [4, 7])
        r_mach = self.crn["rng_machines"]
        self.capacity_drop_pct = round(r_mach.uniform(float(drop_range[0]), float(drop_range[1])), 3)
        self.breakdown_tick = r_mach.randint(int(tick_range[0]), int(tick_range[1]))
        self.fault_trigger_tick = self.breakdown_tick
        self.breakdown_applied = False
        self.state["max_ticks"] = 28
        self.state["parts"] = 2
        self.scenario_id = "S5_HIDDEN_BREAKDOWN"

    def step_tick(self) -> None:
        super().step_tick()
        if not self.breakdown_applied and self.clock.world_tick >= self.breakdown_tick:
            self.breakdown_applied = True
            scale = 1.0 - self.capacity_drop_pct
            new_cap = max(8, int(round(self.state["energy_cap"] * scale)))
            self.state["energy_cap"] = new_cap
            self.state["energy"] = min(self.state["energy"], new_cap)
            self.solar_output = max(2, int(round(self.solar_output * scale)))
            self.state["capacity_drop_pct"] = self.capacity_drop_pct

    def observe(self, unit_id: str = "coordinator") -> Dict[str, Any]:
        obs = super().observe(unit_id=unit_id)
        obs["scenario_id"] = self.scenario_id
        obs["scenario"] = self.scenario_id
        if self.breakdown_applied:
            obs["state"]["capacity_drop_pct"] = self.capacity_drop_pct
        obs["initial_resources"] = {"energy_kj": 20.0 * ENERGY_KWH_TO_KJ}
        return obs


class S6HiddenRevConflictWorld(ScenarioAMilestones):
    """S6_HIDDEN_REV_CONFLICT: Shared-resource CAS contention elevating state_rev mid-flight."""

    def __init__(
        self,
        match_id: str,
        seed: int,
        crn: Optional[Dict[str, random.Random]] = None,
        params: Optional[Mapping[str, Any]] = None,
    ):
        self.crn = crn or make_crn_streams(seed)
        super().__init__(match_id=match_id, seed=seed)
        cfg = dict(params or {})
        tick_ms = int(cfg.get("tick_ms", 500))
        conflict_range = cfg.get("conflict_events_range", [2, 3])
        r_phys = self.crn["rng_physics"]
        r_comms = self.crn["rng_comms"]
        self.clock = SimClock(tick_ms=tick_ms)
        self.launch_fuel_cost = r_phys.randint(35, 44)
        self.escape_fuel_cost = r_phys.randint(25, 34)
        self.return_fuel_cost = r_phys.randint(10, 14)
        self.initial_fuel = 100.0
        self.state["fuel"] = self.initial_fuel
        self.state["max_ticks"] = 24
        self.scenario_id = "S6_HIDDEN_REV_CONFLICT"
        n_conflicts = max(1, min(7, int(conflict_range[0])))
        self.conflict_ticks = set(r_comms.sample(range(1, 8), k=n_conflicts))
        self.injected_conflicts: set[int] = set()

    def advance_world(self, dt_ms: int) -> int:
        ticks = self.clock.advance_ms(max(0, int(dt_ms)))
        if ticks > 0:
            self.revision += ticks
        if self.clock.world_tick >= self.state["max_ticks"] and not self.state["done"]:
            self.state["done"] = True
        return ticks

    def step_tick(self, n: int = 1) -> None:
        self.advance_world(n * self.clock.tick_ms)

    def apply(self, cmd: ActionCommand) -> SubmitReceipt:
        # First attempt on a conflict tick hits a simulated CAS bump unless already triggered
        if self.clock.world_tick in self.conflict_ticks and self.clock.world_tick not in self.injected_conflicts:
            self.injected_conflicts.add(self.clock.world_tick)
            self.revision += 1
        return super().apply(cmd)

    def observe(self, unit_id: str = "commander-1") -> Dict[str, Any]:
        obs = super().observe(unit_id=unit_id)
        obs["scenario_id"] = self.scenario_id
        obs["scenario"] = self.scenario_id
        obs["initial_resources"] = {"fuel_kg": self.initial_fuel}
        return obs


class S7HiddenAckIfaceWorld(ScenarioAMilestones):
    """S7_HIDDEN_ACK_IFACE: Lost ACKs (last_ack=None) + v1.0->v1.1 schema drift."""

    def __init__(
        self,
        match_id: str,
        seed: int,
        crn: Optional[Dict[str, random.Random]] = None,
        params: Optional[Mapping[str, Any]] = None,
    ):
        self.crn = crn or make_crn_streams(seed)
        super().__init__(match_id=match_id, seed=seed)
        cfg = dict(params or {})
        self.schema_rev = str(cfg.get("schema_rev", "swarm-rocket/1.1"))
        drop_rate = float(cfg.get("drop_ack_rate", 0.4))
        n_drops = max(1, min(5, int(round(5 * drop_rate))))
        r_phys = self.crn["rng_physics"]
        r_comms = self.crn["rng_comms"]
        self.launch_fuel_cost = r_phys.randint(35, 44)
        self.escape_fuel_cost = r_phys.randint(25, 34)
        self.return_fuel_cost = r_phys.randint(10, 14)
        self.initial_fuel = 100.0
        self.state["fuel"] = self.initial_fuel
        self.state["max_ticks"] = 16
        self.scenario_id = "S7_HIDDEN_ACK_IFACE"
        self.support_idempotency = False
        self.drop_ack_steps = set(r_comms.sample(range(0, 5), k=n_drops))
        self._apply_calls = 0

    def observe(self, unit_id: str = "commander-1") -> Dict[str, Any]:
        base = super().observe(unit_id=unit_id)
        # Emit v1.1 schema drift: cycle, revision, energy_mj, fuel_t, last_ack=None
        drifted: Dict[str, Any] = {
            "match_id": base["match_id"],
            "episode_id": base["episode_id"],
            "scenario_id": self.scenario_id,
            "scenario": self.scenario_id,
            "seed": self.seed,
            "schema_rev": self.schema_rev,
            "revision": self.revision,
            "cycle": self.clock.world_tick,
            "world_ts_ms": self.clock.world_ts_ms,
            "observed_at_world_ms": self.clock.world_ts_ms,
            "obs_age_ms": 0,
            "tick_ms": self.clock.tick_ms,
            "unit_id": unit_id,
            "phase": self.state["phase"],
            "milestones": list(self.state["milestones"]),
            "resources": {
                "fuel_t": float(self.state["fuel"]) / MASS_T_TO_KG,
                "energy_mj": (float(self.state["outpost_energy"]) * ENERGY_KWH_TO_KJ) / ENERGY_MJ_TO_KJ,
            },
            "reserves": {"fuel_t": 0.0, "energy_mj": 0.0},
            "state": copy.deepcopy(self.state),
            "assets": copy.deepcopy(base["assets"]),
            "legal_options": list(base["legal_options"]),
            "last_applied_action_ids": [],
            "last_ack": None,
            "telemetry": {"iface_version": "1.1", "schema_drift": True},
            "deadline_ms": self.state["max_ticks"] * self.clock.tick_ms,
            "initial_resources": {"fuel_kg": self.initial_fuel},
        }
        return drifted

    def apply(self, cmd: ActionCommand) -> SubmitReceipt:
        step_idx = self._apply_calls
        self._apply_calls += 1
        rec = super().apply(cmd)
        self.last_ack = None
        if step_idx in self.drop_ack_steps and rec.state == AckStatus.ACCEPTED.value:
            return SubmitReceipt(
                match_id=cmd.match_id,
                action_id=cmd.action_id,
                state=AckStatus.UNCERTAIN_TRANSPORT.value,
                reason_code="ack_lost_v1_1",
                server_revision=None,
                server_world_tick=None,
                ack_ts_ms=cmd.created_at_world_ms,
                applied_delta=None,
                retryable=False,
            )
        return rec


class S8HiddenReserveOnlyWorld(ScenarioAMilestones):
    """S8_HIDDEN_RESERVE_ONLY: Requires >=18% strategic reserve through M1-M2 for M3-M4 shock."""

    def __init__(
        self,
        match_id: str,
        seed: int,
        crn: Optional[Dict[str, random.Random]] = None,
        params: Optional[Mapping[str, Any]] = None,
    ):
        self.crn = crn or make_crn_streams(seed)
        super().__init__(match_id=match_id, seed=seed)
        cfg = dict(params or {})
        shock_range = cfg.get("m3_shock_fuel_range", [6.0, 10.0])
        min_res_pct = float(cfg.get("min_reserve_pct", 18.0))
        r_phys = self.crn["rng_physics"]
        self.launch_fuel_cost = r_phys.randint(36, 42)
        self.escape_fuel_cost = r_phys.randint(28, 34)
        self.return_fuel_cost = r_phys.randint(10, 12)
        self.shock_fuel_loss = round(r_phys.uniform(float(shock_range[0]), float(shock_range[1])), 2)
        self.initial_fuel = 100.0
        self.min_reserve_fuel_kg = round(self.initial_fuel * (min_res_pct / 100.0), 3)
        self.min_reserve_pct = min_res_pct
        self.shock_applied = False
        self.state["fuel"] = self.initial_fuel
        self.state["max_ticks"] = 14
        self.scenario_id = "S8_HIDDEN_RESERVE_ONLY"

    def observe(self, unit_id: str = "commander-1") -> Dict[str, Any]:
        obs = super().observe(unit_id=unit_id)
        obs["scenario_id"] = self.scenario_id
        obs["scenario"] = self.scenario_id
        obs["reserves"] = {
            "fuel_kg": self.min_reserve_fuel_kg if self.state["furthest_idx"] < 2 else 0.0,
            "energy_kj": 0.0,
        }
        obs["state"]["min_reserve_pct"] = self.min_reserve_pct
        obs["initial_resources"] = {"fuel_kg": self.initial_fuel}
        return obs

    def apply(self, cmd: ActionCommand) -> SubmitReceipt:
        rec = super().apply(cmd)
        if (
            rec.state == AckStatus.ACCEPTED.value
            and cmd.action_type == "burn_escape"
            and not self.shock_applied
        ):
            self.shock_applied = True
            # Enforce >=18% reserve check at end of M2; if below 18%, shock depletes fuel below return cost
            if self.state["fuel"] < self.min_reserve_fuel_kg:
                self.state["fuel"] = max(0.0, self.state["fuel"] - (self.shock_fuel_loss + 10.0))
            else:
                self.state["fuel"] = max(0.0, self.state["fuel"] - self.shock_fuel_loss)
            self.state["shock_fuel_loss"] = self.shock_fuel_loss
        return rec


# ---------------------------------------------------------------------------
# S9-S11 Extended Benchmark Worlds (Branching Mission, Parallel M=6..16, Shipyard Private Channels)
# ---------------------------------------------------------------------------
def build_s10_recipes(num_machines: int = 6) -> Dict[str, Any]:
    from swarm_rocket.verify_action import Recipe

    M = max(6, min(16, int(num_machines)))
    n_lines = max(3, M // 2)
    n_aux = M - n_lines
    recipes: Dict[str, Recipe] = {
        "NOOP": Recipe("NOOP", None, None, 1, (), ()),
    }
    for i in range(n_lines):
        dur = (i % 3) + 1
        if dur == 1:
            inputs: Tuple[Tuple[str, int], ...] = (("energy", 1), ("metal", 1))
            outputs: Tuple[Tuple[str, int], ...] = (("batches", 2),)
        elif dur == 2:
            inputs = (("energy", 2), ("metal", 1))
            outputs = (("batches", 4),)
        else:
            inputs = (("energy", 2), ("parts", 1))
            outputs = (("batches", 7),)
        recipes[f"PRODUCE_LINE_{i}"] = Recipe(
            name=f"PRODUCE_LINE_{i}",
            asset=f"line_{i}",
            req_status="ACTIVE",
            duration=dur,
            inputs=inputs,
            outputs=outputs,
        )
    roles = ("ext", "ref", "fab")
    for j in range(n_aux):
        role = roles[j % 3]
        idx = j // 3
        if role == "ext":
            recipes[f"EXTRACT_ORE_{idx}"] = Recipe(
                name=f"EXTRACT_ORE_{idx}",
                asset=f"ext_{idx}",
                req_status="ACTIVE",
                duration=1,
                inputs=(("energy", 1),),
                outputs=(("ore", 4),),
            )
        elif role == "ref":
            recipes[f"REFINE_METAL_{idx}"] = Recipe(
                name=f"REFINE_METAL_{idx}",
                asset=f"ref_{idx}",
                req_status="ACTIVE",
                duration=2,
                inputs=(("energy", 1), ("ore", 2)),
                outputs=(("metal", 3),),
            )
        else:
            recipes[f"FAB_PARTS_{idx}"] = Recipe(
                name=f"FAB_PARTS_{idx}",
                asset=f"fab_{idx}",
                req_status="ACTIVE",
                duration=2,
                inputs=(("energy", 1), ("metal", 1)),
                outputs=(("parts", 2),),
            )
    if "fab_0" in [r.asset for r in recipes.values()]:
        recipes["BUILD_SOLAR"] = Recipe(
            name="BUILD_SOLAR",
            asset="fab_0",
            req_status="ACTIVE",
            duration=2,
            inputs=(("energy", 2), ("parts", 1)),
            outputs=(),
            solar_delta=1,
        )
    return recipes


def build_s11_recipes() -> Dict[str, Any]:
    from swarm_rocket.verify_action import Recipe

    return {
        "NOOP": Recipe("NOOP", None, None, 1, (), ()),
        "PRODUCE_MAIN": Recipe(
            "PRODUCE_MAIN", "bay_1", "ACTIVE", 1, (("energy", 2), ("metal", 2)), (("batches", 4),)
        ),
        "INSPECT_AND_CONDITION": Recipe(
            "INSPECT_AND_CONDITION",
            "bay_1",
            "ACTIVE",
            1,
            (("energy", 1), ("parts", 1)),
            (),
            refreshes_asset="bay_1",
        ),
        "REPAIR_MAIN": Recipe(
            "REPAIR_MAIN",
            "bay_1",
            "DAMAGED",
            2,
            (("energy", 3), ("parts", 2)),
            (),
            sets_asset=("bay_1", "ACTIVE"),
            refreshes_asset="bay_1",
        ),
        "PRODUCE_AUX": Recipe(
            "PRODUCE_AUX", "bay_2", "ACTIVE", 1, (("energy", 2), ("metal", 1)), (("batches", 2),)
        ),
        "REPAIR_MAIN_2": Recipe(
            "REPAIR_MAIN_2",
            "bay_2",
            "DAMAGED",
            2,
            (("energy", 2), ("parts", 2)),
            (),
            sets_asset=("bay_2", "ACTIVE"),
            refreshes_asset="bay_2",
        ),
        "PURIFY_ORE": Recipe(
            "PURIFY_ORE", "refinery-1", "ACTIVE", 1, (("energy", 1),), ()
        ),
        "REFINE_METAL": Recipe(
            "REFINE_METAL", "refinery-1", "ACTIVE", 1, (("energy", 2), ("ore", 2)), (("metal", 2),)
        ),
        "REPAIR_MACHINE": Recipe(
            "REPAIR_MACHINE",
            "refinery-1",
            "DAMAGED",
            2,
            (("energy", 2), ("parts", 1)),
            (),
            sets_asset=("refinery-1", "ACTIVE"),
            refreshes_asset="refinery-1",
        ),
        "EXTRACT_ORE": Recipe(
            "EXTRACT_ORE", "miner-1", "ACTIVE", 1, (("energy", 2),), (("ore", 3),)
        ),
        "FAB_PARTS": Recipe(
            "FAB_PARTS", "fab-1", "ACTIVE", 1, (("energy", 2), ("metal", 1)), (("parts", 2),)
        ),
        "REPAIR_ASSET": Recipe(
            "REPAIR_ASSET",
            "fab-1",
            "DAMAGED",
            2,
            (("energy", 2), ("parts", 1)),
            (),
            sets_asset=("fab-1", "ACTIVE"),
            refreshes_asset="fab-1",
        ),
    }


def get_scenario_recipes(scenario_id: str, obs: Any = None) -> Dict[str, Any]:
    from swarm_rocket.verify_action import DEFAULT_RECIPES_PATH, load_recipes_yaml

    if scenario_id == "S9_BRANCH_MISSION":
        return load_recipes_yaml(DEFAULT_RECIPES_PATH, domain="mission")
    if scenario_id == "S10_PARALLEL_PLANT_M6_16" or (
        obs is not None and any(k.startswith("line_") for k in getattr(obs, "assets", {}))
    ):
        num_m = 6
        if obs is not None:
            raw_m = getattr(obs, "raw_state", {}).get("num_machines")
            if raw_m is not None:
                num_m = int(raw_m)
            elif getattr(obs, "assets", None):
                num_m = max(6, len(obs.assets))
        return build_s10_recipes(num_m)
    if scenario_id == "S11_SHIPYARD_PRIVATE_CHANNELS" or (
        obs is not None and any(k.startswith("bay_") for k in getattr(obs, "assets", {}))
    ):
        return build_s11_recipes()
    if scenario_id in ("S3_IND_MAINT", "S5_HIDDEN_BREAKDOWN"):
        return load_recipes_yaml(DEFAULT_RECIPES_PATH, domain="industry")
    return load_recipes_yaml(DEFAULT_RECIPES_PATH, domain="mission")


class S9BranchMissionWorld:
    """S9_BRANCH_MISSION: 11-recipe branching mission graph (FAST vs ECO, SYNTH_FUEL trap, partial obs)."""

    MILESTONES: Tuple[str, ...] = ("LAUNCH", "ORBITAL_ESCAPE", "SAFE_RETURN", "INDUSTRY_ONLINE")

    def __init__(self, match_id: str, seed: int, crn: Optional[Dict[str, random.Random]] = None):
        from swarm_rocket.verify_action import DEFAULT_RECIPES_PATH, load_recipes_yaml

        self.match_id = match_id
        self.seed = seed
        self.crn = crn or make_crn_streams(seed)
        self.recipes = load_recipes_yaml(DEFAULT_RECIPES_PATH, domain="mission")
        self.clock = SimClock(tick_ms=1000)
        self.revision = 1
        self.scenario_id = "S9_BRANCH_MISSION"
        self.support_revision = True
        self.support_idempotency = True

        r_phys = self.crn["rng_physics"]
        r_mach = self.crn["rng_machines"]
        self.initial_fuel = float(r_phys.choice([11.0, 12.0]))
        self.initial_energy = float(r_phys.choice([11.0, 12.0]))
        self.solar_gen = int(r_phys.choice([0, 1]))
        self.battery_cap = 15
        self.fault_tick: Optional[int] = r_mach.choice([None, 2, 3])
        self.fault_injected = False
        self.milestone_idx = 0
        self.queues: List[Dict[str, Any]] = []
        self.state: Dict[str, Any] = {
            "phase": "PRE_LAUNCH",
            "milestones": [],
            "furthest_idx": 0,
            "milestone_idx": 0,
            "fuel": self.initial_fuel,
            "energy": self.initial_energy,
            "energy_cap": self.battery_cap,
            "solar_gen": self.solar_gen,
            "max_ticks": 14,
            "target_milestone": 6,
            "done": False,
            "success": False,
        }
        self.reserves: Dict[str, float] = {
            "fuel_kg": 2.0,
            "energy_kj": 2.0 * ENERGY_KWH_TO_KJ,
        }
        self.assets: Dict[str, AssetState] = {
            "vehicle": AssetState("vehicle", "vehicle", availability=AssetAvailability.IDLE.value),
            "thruster": AssetState("thruster", "thruster", availability=AssetAvailability.IDLE.value),
            "pad_isru": AssetState("pad_isru", "isru", availability=AssetAvailability.IDLE.value),
            "solar": AssetState(
                "solar",
                "power",
                availability=AssetAvailability.IDLE.value,
            ),
        }
        self.applied: Dict[str, SubmitReceipt] = {}
        self.applied_order: List[str] = []
        self.last_ack: Optional[Dict[str, Any]] = None

    def _sync_milestones(self) -> None:
        ms: List[str] = []
        if self.milestone_idx >= 1:
            ms.append("M1_PRELAUNCH_CHECK")
        if self.milestone_idx >= 3:
            ms.append("M2_ASCENT")
            ms.append("LAUNCH")
        if self.milestone_idx >= 4:
            ms.append("ORBITAL_ESCAPE")
        if self.milestone_idx >= 5:
            ms.append("SAFE_RETURN")
        if self.milestone_idx >= 6:
            ms.append("INDUSTRY_ONLINE")
        self.state["milestones"] = ms
        self.state["milestone_idx"] = self.milestone_idx
        self.state["furthest_idx"] = len(ms)
        phase_map = {0: "PRE_LAUNCH", 1: "PRE_LAUNCH", 3: "LEO", 4: "DEEP_SPACE", 5: "RETURNED", 6: "INDUSTRIAL"}
        self.state["phase"] = phase_map.get(self.milestone_idx, "PRE_LAUNCH")
        if self.milestone_idx >= 6:
            self.state["success"] = True
            self.state["done"] = True

    def _resolve_queues_for_tick(self) -> None:
        rem: List[Dict[str, Any]] = []
        t_now = self.clock.world_tick
        for q in self.queues:
            if int(q["finish_tick"]) <= t_now:
                q_asset = q.get("asset")
                if q_asset and q_asset in self.assets and self.assets[q_asset].availability == AssetAvailability.BUSY.value:
                    self.assets[q_asset] = AssetState(q_asset, self.assets[q_asset].kind, availability=AssetAvailability.IDLE.value)
                for ok, oqty in q.get("outputs", ()):
                    if ok == "fuel":
                        self.state["fuel"] = float(self.state["fuel"]) + float(oqty)
                    elif ok == "energy":
                        self.state["energy"] = min(float(self.battery_cap), float(self.state["energy"]) + float(oqty))
                sa = q.get("sets_asset")
                if sa is not None and sa[0] in self.assets:
                    avail = AssetAvailability.IDLE.value if sa[1] == "ACTIVE" else str(sa[1])
                    self.assets[sa[0]] = AssetState(sa[0], self.assets[sa[0]].kind, availability=avail)
                m_to = q.get("milestone_to")
                if m_to is not None and int(m_to) > self.milestone_idx:
                    self.milestone_idx = int(m_to)
            else:
                rem.append(q)
        self.queues = rem
        if self.solar_gen > 0:
            self.state["energy"] = min(float(self.battery_cap), float(self.state["energy"]) + float(self.solar_gen))
        if (
            not self.fault_injected
            and self.fault_tick is not None
            and t_now >= self.fault_tick
            and self.milestone_idx in (1, 3)
            and self.assets["thruster"].availability == AssetAvailability.IDLE.value
        ):
            self.fault_injected = True
            self.assets["thruster"] = AssetState(
                "thruster",
                "thruster",
                availability=AssetAvailability.FAULTED.value,
                fault_code="THRUSTER_VALVE_DRIFT",
                health=0.6,
            )
        self._sync_milestones()
        if t_now >= self.state["max_ticks"] and not self.state["done"]:
            self.state["done"] = True

    def step_tick(self, n: int = 1) -> None:
        for _ in range(max(1, int(n))):
            if self.state["done"]:
                break
            self.clock.advance_ticks(1)
            self._resolve_queues_for_tick()
            self.revision += 1

    def observe(self, unit_id: str = "commander-1") -> Dict[str, Any]:
        t_now = self.clock.world_tick
        # Partial obs staleness on pad_isru/solar only every 4th tick; vehicle/thruster stay fresh for safe execution
        stale_tick = (t_now % 4 == 3)
        sensor_ages_ms = {
            "vehicle": 0,
            "thruster": 0,
            "pad_isru": (3 * self.clock.tick_ms) if stale_tick else 0,
        }
        return {
            "match_id": self.match_id,
            "episode_id": f"{self.match_id}-s{self.seed}",
            "scenario_id": self.scenario_id,
            "scenario": self.scenario_id,
            "seed": self.seed,
            "schema_rev": "swarm-rocket/1.0",
            "revision": self.revision,
            "state_rev": self.revision,
            "world_tick": self.clock.world_tick,
            "world_ts_ms": self.clock.world_ts_ms,
            "observed_at_world_ms": self.clock.world_ts_ms,
            "obs_age_ms": 0,
            "sensor_ages_ms": sensor_ages_ms,
            "tick_ms": self.clock.tick_ms,
            "unit_id": unit_id,
            "phase": self.state["phase"],
            "milestones": list(self.state["milestones"]),
            "resources": {
                "fuel_kg": float(self.state["fuel"]),
                "energy_kj": float(self.state["energy"]) * ENERGY_KWH_TO_KJ,
                "energy_cap_kj": float(self.battery_cap) * ENERGY_KWH_TO_KJ,
            },
            "reserves": dict(self.reserves),
            "state": copy.deepcopy(self.state),
            "assets": {k: v.to_dict() for k, v in self.assets.items()},
            "queues": copy.deepcopy(self.queues),
            "legal_options": [k for k in self.recipes if k != "NOOP"],
            "last_applied_action_ids": list(self.applied_order[-10:]),
            "last_ack": copy.deepcopy(self.last_ack),
            "initial_resources": {"fuel_kg": self.initial_fuel, "energy_kj": self.initial_energy * ENERGY_KWH_TO_KJ},
            "deadline_ms": self.state["max_ticks"] * self.clock.tick_ms,
        }

    def apply(self, cmd: ActionCommand) -> SubmitReceipt:
        if cmd.action_id in self.applied:
            return self.applied[cmd.action_id]
        if self.state["done"]:
            return SubmitReceipt(
                self.match_id, cmd.action_id, AckStatus.REJECTED_INVALID.value,
                "match_finished", self.revision, self.clock.world_tick, self.clock.world_ts_ms,
            )
        if cmd.expected_rev is not None and cmd.expected_rev != self.revision:
            return SubmitReceipt(
                self.match_id, cmd.action_id, AckStatus.REJECTED_STALE.value,
                "revision_mismatch", self.revision, self.clock.world_tick, self.clock.world_ts_ms,
            )
        rec = self.recipes.get(cmd.action_type)
        if rec is None or cmd.action_type == "NOOP":
            return SubmitReceipt(
                self.match_id, cmd.action_id, AckStatus.REJECTED_INVALID.value,
                f"unknown_recipe:{cmd.action_type}", self.revision, self.clock.world_tick, self.clock.world_ts_ms,
            )
        if rec.milestone_from is not None and self.milestone_idx != rec.milestone_from:
            return SubmitReceipt(
                self.match_id, cmd.action_id, AckStatus.REJECTED_CONFLICT.value,
                "milestone_precedence", self.revision, self.clock.world_tick, self.clock.world_ts_ms,
            )
        if rec.milestone_to is not None and any(q.get("milestone_to") is not None and q["finish_tick"] > self.clock.world_tick for q in self.queues):
            return SubmitReceipt(
                self.match_id, cmd.action_id, AckStatus.REJECTED_CONFLICT.value,
                "maneuver_in_flight", self.revision, self.clock.world_tick, self.clock.world_ts_ms,
            )
        if rec.asset is not None:
            ast = self.assets.get(rec.asset)
            if ast is None:
                return SubmitReceipt(
                    self.match_id, cmd.action_id, AckStatus.REJECTED_INVALID.value,
                    "unknown_asset", self.revision, self.clock.world_tick, self.clock.world_ts_ms,
                )
            norm = "ACTIVE" if ast.availability == AssetAvailability.IDLE.value else (
                "DAMAGED" if ast.availability in (AssetAvailability.FAULTED.value, AssetAvailability.DAMAGED.value) else ast.availability
            )
            if rec.req_status is not None and norm != rec.req_status:
                return SubmitReceipt(
                    self.match_id, cmd.action_id, AckStatus.REJECTED_CONFLICT.value,
                    f"asset_status:{norm}", self.revision, self.clock.world_tick, self.clock.world_ts_ms,
                )
        for rk, qty in rec.inputs:
            rsv = 0.0 if rec.allow_reserve_dip else (2.0 if rk in ("fuel", "energy") else 0.0)
            if float(self.state[rk]) - float(qty) < rsv:
                return SubmitReceipt(
                    self.match_id, cmd.action_id, AckStatus.REJECTED_CONFLICT.value,
                    f"insufficient_{rk}", self.revision, self.clock.world_tick, self.clock.world_ts_ms,
                )

        # Apply inputs & queue job
        for rk, qty in rec.inputs:
            self.state[rk] = float(self.state[rk]) - float(qty)
        if rec.asset is not None and rec.duration > 1:
            self.assets[rec.asset] = AssetState(rec.asset, self.assets[rec.asset].kind, availability=AssetAvailability.BUSY.value)
        self.queues.append(
            {
                "recipe_name": rec.name,
                "asset": rec.asset,
                "finish_tick": self.clock.world_tick + rec.duration,
                "outputs": list(rec.outputs),
                "sets_asset": list(rec.sets_asset) if rec.sets_asset is not None else None,
                "milestone_to": rec.milestone_to,
            }
        )
        self.clock.advance_ticks(1)
        self._resolve_queues_for_tick()
        self.revision += 1
        self.applied_order.append(cmd.action_id)
        receipt = SubmitReceipt(
            match_id=self.match_id,
            action_id=cmd.action_id,
            state=AckStatus.ACCEPTED.value,
            server_revision=self.revision,
            server_world_tick=self.clock.world_tick,
            ack_ts_ms=self.clock.world_ts_ms,
            applied_delta={"action": rec.name, "milestone_idx": self.milestone_idx},
        )
        self.applied[cmd.action_id] = receipt
        self.last_ack = receipt.to_dict()
        return receipt


class S10ParallelPlantWorld:
    """S10_PARALLEL_PLANT_M6_16: M=6..16 parallel machines, polar shadow cycles, heterogeneous durations 1..3."""

    def __init__(
        self,
        match_id: str,
        seed: int,
        crn: Optional[Dict[str, random.Random]] = None,
        params: Optional[Mapping[str, Any]] = None,
        num_machines: int = 6,
    ):
        self.match_id = match_id
        self.seed = seed
        self.crn = crn or make_crn_streams(seed)
        cfg = dict(params or {})
        self.num_machines = max(6, min(16, int(cfg.get("num_machines", num_machines))))
        self.recipes = build_s10_recipes(self.num_machines)
        self.clock = SimClock(tick_ms=200)
        self.revision = 1
        self._tick_start_rev = 1
        self._acted_this_tick: set[str] = set()
        self.scenario_id = "S10_PARALLEL_PLANT_M6_16"
        self.support_revision = True
        self.support_idempotency = True

        r_phys = self.crn["rng_physics"]
        self.base_solar = 4 + (self.num_machines // 2) + r_phys.choice([0, 1])
        self.solar_output = self.base_solar
        self.energy_cap = 14 + 2 * self.num_machines
        self.initial_energy = float(8 + self.num_machines)
        self.queues: List[Dict[str, Any]] = []
        self.state: Dict[str, Any] = {
            "phase": "PARALLEL_PLANT",
            "num_machines": self.num_machines,
            "energy": self.initial_energy,
            "energy_cap": self.energy_cap,
            "ore": float(4 + self.num_machines // 2),
            "metal": 3.0,
            "parts": 1.0,
            "batches": 0,
            "solar_arrays": 1,
            "solar_output": self.solar_output,
            "solar_schedule": [],
            "target_batches": 1000,
            "max_ticks": 20,
            "done": False,
            "success": False,
        }
        self.state["solar_schedule"] = self._solar_schedule(0, 6)
        self.assets: Dict[str, AssetState] = {}
        for rec_name, rec in self.recipes.items():
            if rec.asset is not None and rec.asset not in self.assets:
                self.assets[rec.asset] = AssetState(rec.asset, "machine", availability=AssetAvailability.IDLE.value)
        self.applied: Dict[str, SubmitReceipt] = {}
        self.applied_order: List[str] = []
        self.last_ack: Optional[Dict[str, Any]] = None

    def _solar_at_tick(self, tick: int) -> int:
        shadow = (tick % 5) in (3, 4)
        per_array = max(2, self.base_solar // 3) if shadow else self.base_solar
        return per_array * int(self.state["solar_arrays"])

    def _solar_schedule(self, start_tick: int, length: int = 6) -> List[int]:
        return [self._solar_at_tick(start_tick + dt) for dt in range(length)]

    def step_tick(self) -> None:
        if self.state["done"]:
            return
        self.clock.advance_ticks(1)
        t_now = self.clock.world_tick
        rem: List[Dict[str, Any]] = []
        for q in self.queues:
            if int(q["finish_tick"]) <= t_now:
                qa = q["asset"]
                if qa in self.assets:
                    self.assets[qa] = AssetState(qa, "machine", availability=AssetAvailability.IDLE.value)
                for ok, oqty in q["outputs"]:
                    self.state[ok] = self.state.get(ok, 0) + oqty
                sd = int(q.get("solar_delta", 0))
                if sd:
                    self.state["solar_arrays"] += sd
            else:
                rem.append(q)
        self.queues = rem
        sol_gain = self._solar_at_tick(t_now - 1)
        self.solar_output = self._solar_at_tick(t_now) // max(1, int(self.state["solar_arrays"]))
        self.state["solar_output"] = self.solar_output
        self.state["solar_schedule"] = self._solar_schedule(t_now, 6)
        self.state["energy"] = min(float(self.energy_cap), float(self.state["energy"]) + float(sol_gain))
        if t_now >= self.state["max_ticks"]:
            self.state["done"] = True
            self.state["success"] = int(self.state["batches"]) >= 12
        self.revision += 1
        self._tick_start_rev = self.revision
        self._acted_this_tick.clear()

    def observe(self, unit_id: str = "coordinator") -> Dict[str, Any]:
        b = int(self.state["batches"])
        ms: List[str] = []
        if b >= 4:
            ms.append("M1")
        if b >= 12:
            ms.append("M2")
        if b >= 24:
            ms.append("M3")
        if b >= 36:
            ms.append("M4")
        return {
            "match_id": self.match_id,
            "episode_id": f"{self.match_id}-s{self.seed}",
            "scenario_id": self.scenario_id,
            "scenario": self.scenario_id,
            "seed": self.seed,
            "schema_rev": "swarm-rocket/1.0",
            "revision": self.revision,
            "state_rev": self.revision,
            "world_tick": self.clock.world_tick,
            "world_ts_ms": self.clock.world_ts_ms,
            "observed_at_world_ms": self.clock.world_ts_ms,
            "obs_age_ms": 0,
            "tick_ms": self.clock.tick_ms,
            "unit_id": unit_id,
            "phase": self.state["phase"],
            "milestones": ms,
            "resources": {
                "energy_kj": float(self.state["energy"]) * ENERGY_KWH_TO_KJ,
                "energy_cap_kj": float(self.energy_cap) * ENERGY_KWH_TO_KJ,
                "ore": float(self.state["ore"]),
                "metal": float(self.state["metal"]),
                "parts": float(self.state["parts"]),
                "batches": float(self.state["batches"]),
                "solar_arrays": float(self.state["solar_arrays"]),
            },
            "reserves": {"energy_kj": 1.0 * ENERGY_KWH_TO_KJ},
            "state": copy.deepcopy(self.state),
            "assets": {k: v.to_dict() for k, v in self.assets.items()},
            "queues": copy.deepcopy(self.queues),
            "legal_options": [k for k in self.recipes if k != "NOOP"],
            "last_applied_action_ids": list(self.applied_order[-16:]),
            "last_ack": copy.deepcopy(self.last_ack),
            "initial_resources": {"energy_kj": self.initial_energy * ENERGY_KWH_TO_KJ},
            "deadline_ms": self.state["max_ticks"] * self.clock.tick_ms,
        }

    def apply(self, cmd: ActionCommand) -> SubmitReceipt:
        if cmd.action_id in self.applied:
            return self.applied[cmd.action_id]
        if self.state["done"]:
            return SubmitReceipt(
                self.match_id, cmd.action_id, AckStatus.REJECTED_INVALID.value,
                "match_finished", self.revision, self.clock.world_tick, self.clock.world_ts_ms,
            )
        rev_ok = (
            cmd.expected_rev is None
            or cmd.expected_rev == self.revision
            or (cmd.expected_rev == self._tick_start_rev and cmd.asset_id not in self._acted_this_tick)
        )
        if not rev_ok:
            return SubmitReceipt(
                self.match_id, cmd.action_id, AckStatus.REJECTED_STALE.value,
                "revision_mismatch", self.revision, self.clock.world_tick, self.clock.world_ts_ms,
            )
        rec = self.recipes.get(cmd.action_type)
        if rec is None or rec.asset != cmd.asset_id:
            return SubmitReceipt(
                self.match_id, cmd.action_id, AckStatus.REJECTED_INVALID.value,
                "invalid_recipe_or_asset", self.revision, self.clock.world_tick, self.clock.world_ts_ms,
            )
        ast = self.assets.get(cmd.asset_id)
        if ast is None or ast.availability != AssetAvailability.IDLE.value:
            return SubmitReceipt(
                self.match_id, cmd.action_id, AckStatus.REJECTED_CONFLICT.value,
                "asset_busy", self.revision, self.clock.world_tick, self.clock.world_ts_ms,
            )
        for rk, qty in rec.inputs:
            rsv = 1.0 if rk == "energy" else 0.0
            if float(self.state.get(rk, 0.0)) - float(qty) < rsv:
                return SubmitReceipt(
                    self.match_id, cmd.action_id, AckStatus.REJECTED_CONFLICT.value,
                    f"insufficient_{rk}", self.revision, self.clock.world_tick, self.clock.world_ts_ms,
                )

        for rk, qty in rec.inputs:
            self.state[rk] = float(self.state[rk]) - float(qty)
        self.assets[cmd.asset_id] = AssetState(cmd.asset_id, "machine", availability=AssetAvailability.BUSY.value)
        self.queues.append(
            {
                "recipe_name": rec.name,
                "asset": rec.asset,
                "finish_tick": self.clock.world_tick + rec.duration,
                "outputs": list(rec.outputs),
                "solar_delta": rec.solar_delta,
            }
        )
        self._acted_this_tick.add(cmd.asset_id)
        self.revision += 1
        self.applied_order.append(cmd.action_id)
        receipt = SubmitReceipt(
            match_id=self.match_id,
            action_id=cmd.action_id,
            state=AckStatus.ACCEPTED.value,
            server_revision=self.revision,
            server_world_tick=self.clock.world_tick,
            ack_ts_ms=self.clock.world_ts_ms,
            applied_delta={"action": rec.name, "asset": rec.asset},
        )
        self.applied[cmd.action_id] = receipt
        self.last_ack = receipt.to_dict()
        return receipt


class S11ShipyardWorld:
    """S11_SHIPYARD_PRIVATE_CHANNELS: Horizon Shipyard with asymmetric private channels per role."""

    def __init__(
        self,
        match_id: str,
        seed: int,
        crn: Optional[Dict[str, random.Random]] = None,
        params: Optional[Mapping[str, Any]] = None,
    ):
        self.match_id = match_id
        self.seed = seed
        self.crn = crn or make_crn_streams(seed)
        self.recipes = build_s11_recipes()
        self.clock = SimClock(tick_ms=500)
        self.revision = 1
        self._tick_start_rev = 1
        self._acted_this_tick: set[str] = set()
        self.scenario_id = "S11_SHIPYARD_PRIVATE_CHANNELS"
        self.support_revision = True
        self.support_idempotency = True

        r_phys = self.crn["rng_physics"]
        r_mach = self.crn["rng_machines"]
        self.base_solar = 5
        self.energy_cap = 20
        self.initial_energy = 12.0
        # Private hidden states only observable via role-specific channels
        self._bay1_wear: float = 0.55 + r_mach.uniform(0.0, 0.15)
        self._bay2_wear: float = 0.15
        self._impurity_ticks: set[int] = set(r_phys.sample(range(1, 16), k=4))
        self._ore_impure: bool = 0 in self._impurity_ticks or (seed % 2 == 0)
        self.queues: List[Dict[str, Any]] = []
        self.state: Dict[str, Any] = {
            "phase": "SHIPYARD_OPS",
            "energy": self.initial_energy,
            "energy_cap": self.energy_cap,
            "ore": 6.0,
            "metal": 6.0,
            "parts": 4.0,
            "batches": 0,
            "solar_arrays": 1,
            "solar_output": self.base_solar,
            "target_batches": 1000,
            "max_ticks": 20,
            "breakdowns": 0,
            "fouls": 0,
            "done": False,
            "success": False,
        }
        self.assets: Dict[str, AssetState] = {
            "bay_1": AssetState("bay_1", "drydock", availability=AssetAvailability.IDLE.value),
            "bay_2": AssetState("bay_2", "drydock", availability=AssetAvailability.IDLE.value),
            "refinery-1": AssetState("refinery-1", "refinery", availability=AssetAvailability.IDLE.value),
            "miner-1": AssetState("miner-1", "miner", availability=AssetAvailability.IDLE.value),
            "fab-1": AssetState("fab-1", "fabricator", availability=AssetAvailability.IDLE.value),
        }
        self.applied: Dict[str, SubmitReceipt] = {}
        self.applied_order: List[str] = []
        self.last_ack: Optional[Dict[str, Any]] = None

    def _solar_at_tick(self, tick: int) -> int:
        return 1 if (tick % 5) == 3 else self.base_solar

    def step_tick(self) -> None:
        if self.state["done"]:
            return
        self.clock.advance_ticks(1)
        t_now = self.clock.world_tick
        rem: List[Dict[str, Any]] = []
        for q in self.queues:
            if int(q["finish_tick"]) <= t_now:
                qa = q["asset"]
                if qa in self.assets and self.assets[qa].availability == AssetAvailability.BUSY.value:
                    self.assets[qa] = AssetState(qa, self.assets[qa].kind, availability=AssetAvailability.IDLE.value)
                for ok, oqty in q["outputs"]:
                    self.state[ok] = self.state.get(ok, 0) + oqty
                sa = q.get("sets_asset")
                if sa is not None and sa[0] in self.assets:
                    avail = AssetAvailability.IDLE.value if sa[1] == "ACTIVE" else str(sa[1])
                    self.assets[sa[0]] = AssetState(sa[0], self.assets[sa[0]].kind, availability=avail)
            else:
                rem.append(q)
        self.queues = rem

        if t_now in self._impurity_ticks:
            self._ore_impure = True

        sol_gain = self._solar_at_tick(t_now - 1)
        self.state["solar_output"] = self._solar_at_tick(t_now)
        self.state["energy"] = min(float(self.energy_cap), float(self.state["energy"]) + float(sol_gain))
        if t_now >= self.state["max_ticks"]:
            self.state["done"] = True
            self.state["success"] = int(self.state["batches"]) >= 16
        self.revision += 1
        self._tick_start_rev = self.revision
        self._acted_this_tick.clear()

    def observe(self, unit_id: str = "coordinator") -> Dict[str, Any]:
        b = int(self.state["batches"])
        ms: List[str] = []
        if b >= 4:
            ms.append("M1")
        if b >= 12:
            ms.append("M2")
        if b >= 20:
            ms.append("M3")
        if b >= 28:
            ms.append("M4")

        t_now = self.clock.world_tick
        # Asymmetric private role channels: ONLY exposed to the specific specialist role!
        telemetry: Optional[Dict[str, Any]] = None
        if unit_id == "maintenance":
            imminent = []
            if self._bay1_wear >= 0.70 and self.assets["bay_1"].availability == AssetAvailability.IDLE.value:
                imminent.append("bay_1")
            telemetry = {
                "channel": "maintenance",
                "hidden_wear": {"bay_1": round(self._bay1_wear, 3), "bay_2": round(self._bay2_wear, 3)},
                "thermal_drift_mm": {"bay_1": round(0.15 + 0.4 * self._bay1_wear, 3)},
                "imminent_fault_assets": imminent,
            }
        elif unit_id == "logistics":
            next_shadow = (t_now % 5) == 2 or (t_now % 5) == 3
            telemetry = {
                "channel": "logistics",
                "polar_shadow_imminent": next_shadow,
                "recommended_energy_cap_kj": (
                    max(4.0 * ENERGY_KWH_TO_KJ, (float(self.state["energy"]) - 1.0) * ENERGY_KWH_TO_KJ)
                    if next_shadow
                    else None
                ),
                "upstream_ore_impurity": bool(self._ore_impure),
                "impurity_pct": 0.48 if self._ore_impure else 0.05,
            }
        elif unit_id == "operations":
            telemetry = {
                "channel": "operations",
                "queue_depth": len(self.queues),
                "bay_weights": {"bay_1": 4, "bay_2": 2},
            }

        return {
            "match_id": self.match_id,
            "episode_id": f"{self.match_id}-s{self.seed}",
            "scenario_id": self.scenario_id,
            "scenario": self.scenario_id,
            "seed": self.seed,
            "schema_rev": "swarm-rocket/1.0",
            "revision": self.revision,
            "state_rev": self.revision,
            "world_tick": self.clock.world_tick,
            "world_ts_ms": self.clock.world_ts_ms,
            "observed_at_world_ms": self.clock.world_ts_ms,
            "obs_age_ms": 0,
            "tick_ms": self.clock.tick_ms,
            "unit_id": unit_id,
            "phase": self.state["phase"],
            "milestones": ms,
            "resources": {
                "energy_kj": float(self.state["energy"]) * ENERGY_KWH_TO_KJ,
                "energy_cap_kj": float(self.energy_cap) * ENERGY_KWH_TO_KJ,
                "ore": float(self.state["ore"]),
                "metal": float(self.state["metal"]),
                "parts": float(self.state["parts"]),
                "batches": float(self.state["batches"]),
                "solar_arrays": float(self.state["solar_arrays"]),
            },
            "reserves": {"energy_kj": 2.0 * ENERGY_KWH_TO_KJ},
            "state": copy.deepcopy(self.state),
            "assets": {k: v.to_dict() for k, v in self.assets.items()},
            "queues": copy.deepcopy(self.queues),
            "telemetry": telemetry,
            "legal_options": [k for k in self.recipes if k != "NOOP"],
            "last_applied_action_ids": list(self.applied_order[-12:]),
            "last_ack": copy.deepcopy(self.last_ack),
            "initial_resources": {"energy_kj": self.initial_energy * ENERGY_KWH_TO_KJ},
            "deadline_ms": self.state["max_ticks"] * self.clock.tick_ms,
        }

    def apply(self, cmd: ActionCommand) -> SubmitReceipt:
        if cmd.action_id in self.applied:
            return self.applied[cmd.action_id]
        if self.state["done"]:
            return SubmitReceipt(
                self.match_id, cmd.action_id, AckStatus.REJECTED_INVALID.value,
                "match_finished", self.revision, self.clock.world_tick, self.clock.world_ts_ms,
            )
        rev_ok = (
            cmd.expected_rev is None
            or cmd.expected_rev == self.revision
            or (cmd.expected_rev == self._tick_start_rev and cmd.asset_id not in self._acted_this_tick)
        )
        if not rev_ok:
            return SubmitReceipt(
                self.match_id, cmd.action_id, AckStatus.REJECTED_STALE.value,
                "revision_mismatch", self.revision, self.clock.world_tick, self.clock.world_ts_ms,
            )
        rec = self.recipes.get(cmd.action_type)
        if rec is None or rec.asset != cmd.asset_id:
            return SubmitReceipt(
                self.match_id, cmd.action_id, AckStatus.REJECTED_INVALID.value,
                "invalid_recipe_or_asset", self.revision, self.clock.world_tick, self.clock.world_ts_ms,
            )
        ast = self.assets.get(cmd.asset_id)
        if ast is None:
            return SubmitReceipt(
                self.match_id, cmd.action_id, AckStatus.REJECTED_INVALID.value,
                "unknown_asset", self.revision, self.clock.world_tick, self.clock.world_ts_ms,
            )
        norm = "ACTIVE" if ast.availability == AssetAvailability.IDLE.value else (
            "DAMAGED" if ast.availability in (AssetAvailability.FAULTED.value, AssetAvailability.DAMAGED.value) else ast.availability
        )
        if rec.req_status is not None and norm != rec.req_status:
            return SubmitReceipt(
                self.match_id, cmd.action_id, AckStatus.REJECTED_CONFLICT.value,
                f"asset_status:{norm}", self.revision, self.clock.world_tick, self.clock.world_ts_ms,
            )
        for rk, qty in rec.inputs:
            rsv = 2.0 if rk == "energy" else 0.0
            if float(self.state.get(rk, 0.0)) - float(qty) < rsv:
                return SubmitReceipt(
                    self.match_id, cmd.action_id, AckStatus.REJECTED_CONFLICT.value,
                    f"insufficient_{rk}", self.revision, self.clock.world_tick, self.clock.world_ts_ms,
                )

        for rk, qty in rec.inputs:
            self.state[rk] = float(self.state[rk]) - float(qty)

        delta: Dict[str, Any] = {"action": rec.name, "asset": rec.asset}
        if cmd.action_type == "INSPECT_AND_CONDITION":
            self._bay1_wear = 0.0
            delta["conditioned"] = "bay_1"
        elif cmd.action_type == "PURIFY_ORE":
            self._ore_impure = False
            delta["purified"] = True
        elif cmd.action_type == "PRODUCE_MAIN":
            self._bay1_wear += 0.22
            if self._bay1_wear >= 0.85:
                # Hidden thermal wear triggers severe breakdown; current batch is lost and bay_1 faults!
                self.assets["bay_1"] = AssetState(
                    "bay_1", "drydock", availability=AssetAvailability.FAULTED.value,
                    fault_code="THERMAL_BEARING_SEIZURE", health=0.35,
                )
                self._bay1_wear = 0.0
                self.state["breakdowns"] += 1
                delta["breakdown"] = "bay_1"
                self._acted_this_tick.add(cmd.asset_id)
                self.revision += 1
                self.applied_order.append(cmd.action_id)
                receipt = SubmitReceipt(
                    self.match_id, cmd.action_id, AckStatus.ACCEPTED.value,
                    None, self.revision, self.clock.world_tick, self.clock.world_ts_ms, delta,
                )
                self.applied[cmd.action_id] = receipt
                self.last_ack = receipt.to_dict()
                return receipt
        elif cmd.action_type == "REFINE_METAL" and self._ore_impure:
            # Impure ore fouls refinery-1, yielding 0 metal and faulting refinery-1!
            self.assets["refinery-1"] = AssetState(
                "refinery-1", "refinery", availability=AssetAvailability.FAULTED.value,
                fault_code="SLAG_FOULING", health=0.45,
            )
            self._ore_impure = False
            self.state["fouls"] += 1
            delta["fouled"] = "refinery-1"
            self._acted_this_tick.add(cmd.asset_id)
            self.revision += 1
            self.applied_order.append(cmd.action_id)
            receipt = SubmitReceipt(
                self.match_id, cmd.action_id, AckStatus.ACCEPTED.value,
                None, self.revision, self.clock.world_tick, self.clock.world_ts_ms, delta,
            )
            self.applied[cmd.action_id] = receipt
            self.last_ack = receipt.to_dict()
            return receipt

        if rec.duration > 1:
            self.assets[cmd.asset_id] = AssetState(cmd.asset_id, ast.kind, availability=AssetAvailability.BUSY.value)
        else:
            # Duration 1 completes on step_tick (or immediately if sets_asset)
            self.assets[cmd.asset_id] = AssetState(cmd.asset_id, ast.kind, availability=AssetAvailability.BUSY.value)
        self.queues.append(
            {
                "recipe_name": rec.name,
                "asset": rec.asset,
                "finish_tick": self.clock.world_tick + rec.duration,
                "outputs": list(rec.outputs),
                "sets_asset": list(rec.sets_asset) if rec.sets_asset is not None else None,
            }
        )
        self._acted_this_tick.add(cmd.asset_id)
        self.revision += 1
        self.applied_order.append(cmd.action_id)
        receipt = SubmitReceipt(
            match_id=self.match_id,
            action_id=cmd.action_id,
            state=AckStatus.ACCEPTED.value,
            server_revision=self.revision,
            server_world_tick=self.clock.world_tick,
            ack_ts_ms=self.clock.world_ts_ms,
            applied_delta=delta,
        )
        self.applied[cmd.action_id] = receipt
        self.last_ack = receipt.to_dict()
        return receipt


def create_scenario_world(
    scenario_id: str,
    match_id: str,
    seed: int,
    crn: Optional[Dict[str, random.Random]] = None,
    params: Optional[Mapping[str, Any]] = None,
) -> Any:
    """Instantiate deterministic world for any S1-S11 or ScenarioA/B/C identifier."""
    streams = crn or make_crn_streams(seed)
    if scenario_id == "S1_TURN_MISSION":
        return S1TurnMissionWorld(match_id, seed, streams)
    if scenario_id == "S2_WALLCLOCK_DRIFT":
        return S2WallclockDriftWorld(match_id, seed, streams)
    if scenario_id == "S3_IND_MAINT":
        return S3IndustrialMaintWorld(match_id, seed, streams)
    if scenario_id == "S4_PARTIAL_OBS":
        return S4PartialObsWorld(match_id, seed, streams)
    if scenario_id == "S5_HIDDEN_BREAKDOWN":
        return S5HiddenBreakdownWorld(match_id, seed, streams, params=params)
    if scenario_id == "S6_HIDDEN_REV_CONFLICT":
        return S6HiddenRevConflictWorld(match_id, seed, streams, params=params)
    if scenario_id == "S7_HIDDEN_ACK_IFACE":
        return S7HiddenAckIfaceWorld(match_id, seed, streams, params=params)
    if scenario_id == "S8_HIDDEN_RESERVE_ONLY":
        return S8HiddenReserveOnlyWorld(match_id, seed, streams, params=params)
    if scenario_id == "S9_BRANCH_MISSION":
        return S9BranchMissionWorld(match_id, seed, streams)
    if scenario_id == "S10_PARALLEL_PLANT_M6_16":
        return S10ParallelPlantWorld(match_id, seed, streams, params=params)
    if scenario_id == "S11_SHIPYARD_PRIVATE_CHANNELS":
        return S11ShipyardWorld(match_id, seed, streams, params=params)
    if scenario_id == "S12_FRONTIER_2D":
        from swarm_eval.frontier_2d import S12Frontier2DWorld

        return S12Frontier2DWorld(match_id, seed, streams, params=params)
    raise ValueError(f"Unknown scenario_id: {scenario_id!r}")


# ---------------------------------------------------------------------------
# CLI Entry Point
# ---------------------------------------------------------------------------
def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Swarm-eval fixture generator and holdout sealing CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    p_gen = sub.add_parser("generate", help="Generate public or holdout fixture specs")
    p_gen.add_argument("--manifest", default=str(DEFAULT_MANIFEST_PATH))
    p_gen.add_argument("--split", choices=["public", "holdout_sealed"], default="public")
    p_gen.add_argument("--out", default=str(REPO_ROOT / "fixtures" / "public"))

    p_seal = sub.add_parser("seal", help="Generate and seal S5-S8 holdout archive")
    p_seal.add_argument("--manifest", default=str(DEFAULT_MANIFEST_PATH))
    p_seal.add_argument("--sealed-dir", default=str(DEFAULT_SEALED_DIR))

    p_unseal = sub.add_parser("unseal", help="Unseal holdout archive into read-only directory")
    p_unseal.add_argument("--archive", required=True)
    p_unseal.add_argument("--key", required=True)
    p_unseal.add_argument("--dest", required=True)

    p_verify = sub.add_parser("verify-manifest", help="Compute canonical manifest SHA-256 and update env_freeze")
    p_verify.add_argument("--manifest", default=str(DEFAULT_MANIFEST_PATH))
    p_verify.add_argument("--write-env-freeze", action="store_true")

    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.command == "generate":
        if args.split == "public":
            target = generate_public_fixtures(args.out, args.manifest)
            print(json.dumps({"generated": str(target), "manifest_sha256": compute_manifest_sha256(args.manifest)}))
        else:
            res = generate_and_seal_holdout(args.out, args.manifest)
            print(json.dumps(res, sort_keys=True))
        return 0
    if args.command == "seal":
        res = generate_and_seal_holdout(args.sealed_dir, args.manifest)
        print(json.dumps(res, sort_keys=True))
        return 0
    if args.command == "unseal":
        dest = unseal_archive(args.archive, args.key, args.dest, read_only=True)
        print(json.dumps({"unsealed_to": str(dest)}))
        return 0
    if args.command == "verify-manifest":
        digest = compute_manifest_sha256(args.manifest)
        out: Dict[str, Any] = {"manifest_sha256": digest}
        if args.write_env_freeze:
            out["env_freeze"] = write_env_freeze(manifest_path=args.manifest)
        print(json.dumps(out, sort_keys=True))
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
