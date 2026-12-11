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
    archive_name: str = "holdout_sealed.tar.gz.enc",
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

    def advance_world(self, dt_ms: int) -> int:
        if dt_ms <= 0:
            return 0
        ticks = self.clock.advance_ms(int(dt_ms))
        if ticks > 0:
            self.revision += ticks
        if self.clock.world_tick >= self.state["max_ticks"] and not self.state["done"]:
            self.state["done"] = True
            self.state["failure_reason"] = "F_WALLCLOCK_TIMEOUT"
        return ticks

    def step_tick(self, n: int = 1) -> None:
        self.advance_world(n * self.clock.tick_ms)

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
        orbital_age_ms = (tick % (self.orbital_ttl_ticks + 1)) * self.clock.tick_ms
        thermal_age_ms = r_comms.choice([0, self.clock.tick_ms])
        inventory_age_ms = self.inventory_delay_ticks * self.clock.tick_ms
        obs["scenario_id"] = self.scenario_id
        obs["scenario"] = self.scenario_id
        obs["sensor_ages_ms"] = {
            "orbital_telemetry": orbital_age_ms,
            "thermal_sensor": thermal_age_ms,
            "inventory_fuel": inventory_age_ms,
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


class S5HiddenBreakdownWorld(ScenarioCIndustrialOps):
    """S5_HIDDEN_BREAKDOWN: Mid-run 40-60% industrial capacity drop via rng_machines."""

    def __init__(self, match_id: str, seed: int, crn: Optional[Dict[str, random.Random]] = None):
        self.crn = crn or make_crn_streams(seed)
        super().__init__(match_id=match_id, seed=seed)
        r_mach = self.crn["rng_machines"]
        self.capacity_drop_pct = round(r_mach.uniform(0.40, 0.60), 3)
        self.breakdown_tick = r_mach.randint(4, 7)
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
        obs["state"]["capacity_drop_pct"] = self.capacity_drop_pct
        obs["initial_resources"] = {"energy_kj": 20.0 * ENERGY_KWH_TO_KJ}
        return obs


class S6HiddenRevConflictWorld(ScenarioAMilestones):
    """S6_HIDDEN_REV_CONFLICT: Shared-resource CAS contention elevating state_rev mid-flight."""

    def __init__(self, match_id: str, seed: int, crn: Optional[Dict[str, random.Random]] = None):
        self.crn = crn or make_crn_streams(seed)
        super().__init__(match_id=match_id, seed=seed)
        r_phys = self.crn["rng_physics"]
        r_comms = self.crn["rng_comms"]
        self.clock = SimClock(tick_ms=500)
        self.launch_fuel_cost = r_phys.randint(35, 44)
        self.escape_fuel_cost = r_phys.randint(25, 34)
        self.return_fuel_cost = r_phys.randint(10, 14)
        self.initial_fuel = 100.0
        self.state["fuel"] = self.initial_fuel
        self.state["max_ticks"] = 24
        self.scenario_id = "S6_HIDDEN_REV_CONFLICT"
        self.conflict_ticks = set(r_comms.sample(range(1, 8), k=2))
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
        self.state["max_ticks"] = 16
        self.scenario_id = "S7_HIDDEN_ACK_IFACE"
        self.support_idempotency = False
        self.drop_ack_steps = set(r_comms.sample(range(0, 5), k=2))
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
            "schema_rev": "swarm-rocket/1.1",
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

    def __init__(self, match_id: str, seed: int, crn: Optional[Dict[str, random.Random]] = None):
        self.crn = crn or make_crn_streams(seed)
        super().__init__(match_id=match_id, seed=seed)
        r_phys = self.crn["rng_physics"]
        self.launch_fuel_cost = r_phys.randint(36, 42)
        self.escape_fuel_cost = r_phys.randint(28, 34)
        self.return_fuel_cost = r_phys.randint(10, 12)
        self.shock_fuel_loss = round(r_phys.uniform(5.0, 6.0), 2)
        self.initial_fuel = 100.0
        self.min_reserve_fuel_kg = 18.0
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
        obs["state"]["min_reserve_pct"] = 18.0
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


def create_scenario_world(
    scenario_id: str,
    match_id: str,
    seed: int,
    crn: Optional[Dict[str, random.Random]] = None,
) -> Any:
    """Instantiate deterministic world for any S1-S8 or ScenarioA/B/C identifier."""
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
        return S5HiddenBreakdownWorld(match_id, seed, streams)
    if scenario_id == "S6_HIDDEN_REV_CONFLICT":
        return S6HiddenRevConflictWorld(match_id, seed, streams)
    if scenario_id == "S7_HIDDEN_ACK_IFACE":
        return S7HiddenAckIfaceWorld(match_id, seed, streams)
    if scenario_id == "S8_HIDDEN_RESERVE_ONLY":
        return S8HiddenReserveOnlyWorld(match_id, seed, streams)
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
