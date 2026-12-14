# { "Depends": "py-genlayer:1jb45aa8ynh2a9c9xn3b7qqh8sm5q93hwfp7jqmwsfhh8jpz09h6" }

from genlayer import *
from datetime import datetime, timezone
import hashlib
import json
import re
import typing

BLOCKSTREAM_API = "https://blockstream.info/api"
BLOCKCYPHER_API = "https://api.blockcypher.com/v1/btc/main"
# Bitcoin genesis max target: 0x00000000FFFF << 208
BTC_MAX_TARGET = 0x00000000FFFF << 208
TRILLION = 1_000_000_000_000


def canonical_json(data: typing.Any) -> str:
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def parse_chain_datetime_epoch(raw_dt: str) -> int:
    s = str(raw_dt or "").strip()
    if not s:
        raise ValueError("Missing trusted chain timestamp in gl.message_raw['datetime']")
    if s.endswith("Z") or s.endswith("z"):
        s = s[:-1] + "+00:00"
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return int(dt.timestamp())


def parse_iso_utc_epoch(raw_dt: str) -> typing.Optional[int]:
    try:
        s = str(raw_dt or "").strip()
        if not s:
            return None
        if s.endswith("Z") or s.endswith("z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        else:
            dt = dt.astimezone(timezone.utc)
        return int(dt.timestamp())
    except Exception:
        return None


def bits_to_difficulty_t_e6(bits: int) -> int:
    """
    Pure integer conversion from Bitcoin compact target 'bits' (nBits) to mining difficulty
    in Trillions scaled by 1e6 (e.g., 110.451907 T -> 110_451_907).
    Zero floating-point math for bit-identical consensus across all validators.
    """
    if isinstance(bits, bool) or not isinstance(bits, int) or bits <= 0:
        raise ValueError(f"Invalid Bitcoin compact bits: {bits}")
    exponent = bits >> 24
    mantissa = bits & 0x007FFFFF
    if mantissa == 0 or (bits & 0x00800000) != 0:
        raise ValueError(f"Invalid negative or zero compact target mantissa: {bits}")
    if exponent >= 3:
        target = mantissa << (8 * (exponent - 3))
    else:
        target = mantissa >> (8 * (3 - exponent))
    if target <= 0:
        raise ValueError("Computed zero target")
    return (BTC_MAX_TARGET * 1_000_000) // (target * TRILLION)


def parse_blockstream_block(raw_json: str) -> dict:
    try:
        data = json.loads(raw_json)
    except Exception:
        return {"ok": False, "error": "bs_malformed_json"}
    if not isinstance(data, dict):
        return {"ok": False, "error": "bs_unexpected_type"}
    block_hash = str(data.get("id", "")).strip().lower()
    if not re.match(r"^[0-9a-f]{64}$", block_hash):
        return {"ok": False, "error": "bs_invalid_hash"}
    try:
        height = int(data["height"])
        bits = int(data["bits"])
        ts = int(data["timestamp"])
        size = int(data["size"])
        tx_count = int(data["tx_count"])
    except Exception:
        return {"ok": False, "error": "bs_missing_fields"}
    if height < 0 or bits <= 0 or ts <= 0 or size <= 0 or tx_count < 1:
        return {"ok": False, "error": "bs_invalid_field_values"}
    return {
        "ok": True,
        "hash": block_hash,
        "height": height,
        "bits": bits,
        "timestamp": ts,
        "size": size,
        "tx_count": tx_count,
    }


def parse_blockcypher_block(raw_json: str) -> dict:
    try:
        data = json.loads(raw_json)
    except Exception:
        return {"ok": False, "error": "bc_malformed_json"}
    if not isinstance(data, dict) or "error" in data:
        return {"ok": False, "error": "bc_api_error"}
    block_hash = str(data.get("hash", "")).strip().lower()
    if not re.match(r"^[0-9a-f]{64}$", block_hash):
        return {"ok": False, "error": "bc_invalid_hash"}
    ts = parse_iso_utc_epoch(data.get("time", ""))
    if ts is None or ts <= 0:
        return {"ok": False, "error": "bc_invalid_time"}
    try:
        height = int(data["height"])
        bits = int(data["bits"])
        size = int(data["size"])
        tx_count = int(data["n_tx"])
    except Exception:
        return {"ok": False, "error": "bc_missing_fields"}
    if height < 0 or bits <= 0 or size <= 0 or tx_count < 1:
        return {"ok": False, "error": "bc_invalid_field_values"}
    return {
        "ok": True,
        "hash": block_hash,
        "height": height,
        "bits": bits,
        "timestamp": ts,
        "size": size,
        "tx_count": tx_count,
    }


def cross_verify_btc_block(bs: dict, bc: dict, target_height: int, tip_height: int) -> dict:
    """
    Pure deterministic dual-source verification of a confirmed Bitcoin L1 block header.
    Requires exact equality between Blockstream Esplora and BlockCypher on hash, height,
    compact difficulty bits, block timestamp, and byte size.
    """
    if not bs.get("ok"):
        return {"status": "ORACLE_UNAVAILABLE", "reason": bs.get("error", "bs_error")}
    if not bc.get("ok"):
        return {"status": "ORACLE_UNAVAILABLE", "reason": bc.get("error", "bc_error")}

    mismatches = []
    if bs["hash"] != bc["hash"]:
        mismatches.append("hash")
    if bs["height"] != target_height or bc["height"] != target_height:
        mismatches.append("height")
    if bs["bits"] != bc["bits"]:
        mismatches.append("bits")
    if bs["timestamp"] != bc["timestamp"]:
        mismatches.append("timestamp")
    if bs["size"] != bc["size"]:
        mismatches.append("size")

    if mismatches:
        return {
            "status": "SOURCE_DISAGREEMENT",
            "reason": "mismatch:" + ",".join(mismatches),
        }

    try:
        diff_t_e6 = bits_to_difficulty_t_e6(bs["bits"])
    except Exception as exc:
        return {"status": "ORACLE_UNAVAILABLE", "reason": f"bits_decode_error:{exc}"}

    return {
        "status": "VERIFIED",
        "reason": "dual_source_exact_header_match",
        "block_hash": bs["hash"],
        "bits": bs["bits"],
        "difficulty_t_e6": diff_t_e6,
        "block_timestamp": bs["timestamp"],
        "block_size": bs["size"],
        "tx_count": bs["tx_count"],
        "tip_height_at_seal": tip_height,
    }


class BTCEpochOracle(gl.Contract):
    """
    Dual-Source Bitcoin L1 Difficulty & Block Header Consensus Oracle on GenLayer.

    Cross-verifies confirmed Bitcoin blocks across two independent infrastructure providers
    (Blockstream Esplora + BlockCypher Mainnet API) under gl.eq_principle.strict_eq, deriving
    exact integer-scaled mining difficulty directly from compact nBits with confirmation-depth
    finality and fresh tip-height tracking for anti-retroactive derivative guards.
    """

    owner: Address
    target_counter: u256
    last_verified_tip_height: u256
    last_tip_updated_at_epoch: u256
    targets: TreeMap[str, str]
    target_ids: DynArray[str]

    def __init__(self):
        self.owner = gl.message.sender_address
        self.target_counter = u256(0)
        self.last_verified_tip_height = u256(0)
        self.last_tip_updated_at_epoch = u256(0)

    @gl.public.write
    def refresh_chain_tip(self) -> int:
        """Fetch live Bitcoin tip height from Blockstream Esplora and record monotonic trusted freshness."""
        chain_now = parse_chain_datetime_epoch(gl.message_raw.get("datetime", ""))

        def fetch_tip() -> str:
            resp = gl.nondet.web.get(f"{BLOCKSTREAM_API}/blocks/tip/height")
            if resp.status != 200:
                raise ValueError(f"Blockstream tip HTTP {resp.status}")
            txt = resp.body.decode("utf-8", errors="replace").strip()
            if not re.match(r"^\d+$", txt):
                raise ValueError(f"Invalid tip height payload: {txt}")
            return txt

        tip_str = gl.eq_principle.strict_eq(fetch_tip)
        tip_height = int(tip_str)
        prev_tip = int(self.last_verified_tip_height)
        if tip_height < prev_tip:
            raise ValueError(f"Non-monotonic Bitcoin tip height ({tip_height} < {prev_tip})")
        self.last_verified_tip_height = u256(tip_height)
        self.last_tip_updated_at_epoch = u256(chain_now)
        return tip_height

    @gl.public.write
    def register_epoch_target(self, target_height: int, min_confirmations: int) -> str:
        if target_height < 1:
            raise ValueError("target_height must be >= 1")
        if not (1 <= min_confirmations <= 144):
            raise ValueError("min_confirmations must be in 1..144")

        self.target_counter = u256(int(self.target_counter) + 1)
        epoch_id = f"BTC-{int(self.target_counter):04d}"
        rec = {
            "epoch_id": epoch_id,
            "target_height": int(target_height),
            "min_confirmations": int(min_confirmations),
            "status": "PENDING",
            "reason": "",
            "block_hash": "",
            "bits": 0,
            "difficulty_t_e6": 0,
            "block_timestamp": 0,
            "block_size": 0,
            "tx_count": 0,
            "tip_height_at_seal": 0,
            "sealed_at_epoch": 0,
            "evidence_hash": "",
        }
        self.targets[epoch_id] = canonical_json(rec)
        self.target_ids.append(epoch_id)
        return epoch_id

    @gl.public.write
    def seal_epoch_target(self, epoch_id: str) -> str:
        raw = self.targets.get(epoch_id)
        if not raw:
            raise ValueError(f"Epoch target not found: {epoch_id}")
        rec = json.loads(raw)
        if rec["status"] != "PENDING":
            raise ValueError(f"Epoch target already finalized with status {rec['status']}")

        chain_now = parse_chain_datetime_epoch(gl.message_raw.get("datetime", ""))
        target_height = int(rec["target_height"])
        min_confs = int(rec["min_confirmations"])

        def fetch_and_verify() -> str:
            tip_resp = gl.nondet.web.get(f"{BLOCKSTREAM_API}/blocks/tip/height")
            if tip_resp.status != 200:
                return canonical_json({"status": "ORACLE_UNAVAILABLE", "reason": f"bs_tip_http_{tip_resp.status}"})
            tip_txt = tip_resp.body.decode("utf-8", errors="replace").strip()
            if not re.match(r"^\d+$", tip_txt):
                return canonical_json({"status": "ORACLE_UNAVAILABLE", "reason": "bs_tip_invalid"})
            tip_h = int(tip_txt)

            if tip_h < target_height + min_confs:
                return canonical_json(
                    {
                        "status": "PENDING",
                        "reason": f"awaiting_confirmations:tip={tip_h}<required={target_height + min_confs}",
                        "tip_height_at_seal": tip_h,
                    }
                )

            hash_resp = gl.nondet.web.get(f"{BLOCKSTREAM_API}/block-height/{target_height}")
            if hash_resp.status != 200:
                return canonical_json({"status": "ORACLE_UNAVAILABLE", "reason": f"bs_height_http_{hash_resp.status}"})
            bs_hash = hash_resp.body.decode("utf-8", errors="replace").strip().lower()
            if not re.match(r"^[0-9a-f]{64}$", bs_hash):
                return canonical_json({"status": "ORACLE_UNAVAILABLE", "reason": "bs_height_invalid_hash"})

            bs_blk_resp = gl.nondet.web.get(f"{BLOCKSTREAM_API}/block/{bs_hash}")
            if bs_blk_resp.status != 200:
                bs_parsed = {"ok": False, "error": f"bs_block_http_{bs_blk_resp.status}"}
            else:
                bs_parsed = parse_blockstream_block(bs_blk_resp.body.decode("utf-8", errors="replace"))

            bc_blk_resp = gl.nondet.web.get(f"{BLOCKCYPHER_API}/blocks/{target_height}?txstart=1&limit=1")
            if bc_blk_resp.status != 200:
                bc_parsed = {"ok": False, "error": f"bc_block_http_{bc_blk_resp.status}"}
            else:
                bc_parsed = parse_blockcypher_block(bc_blk_resp.body.decode("utf-8", errors="replace"))

            out = cross_verify_btc_block(bs_parsed, bc_parsed, target_height, tip_h)
            return canonical_json(out)

        res_raw = gl.eq_principle.strict_eq(fetch_and_verify)
        res = json.loads(res_raw)

        # Update monotonic tip if reported
        reported_tip = int(res.get("tip_height_at_seal", 0))
        if reported_tip > int(self.last_verified_tip_height):
            self.last_verified_tip_height = u256(reported_tip)
            self.last_tip_updated_at_epoch = u256(chain_now)

        rec["status"] = str(res["status"])
        rec["reason"] = str(res.get("reason", ""))
        rec["tip_height_at_seal"] = reported_tip

        if rec["status"] == "VERIFIED":
            rec["block_hash"] = str(res["block_hash"])
            rec["bits"] = int(res["bits"])
            rec["difficulty_t_e6"] = int(res["difficulty_t_e6"])
            rec["block_timestamp"] = int(res["block_timestamp"])
            rec["block_size"] = int(res["block_size"])
            rec["tx_count"] = int(res["tx_count"])
            rec["sealed_at_epoch"] = chain_now
            rec["evidence_hash"] = sha256_hex(
                canonical_json(
                    {
                        "epoch_id": epoch_id,
                        "target_height": target_height,
                        "block_hash": rec["block_hash"],
                        "bits": rec["bits"],
                        "difficulty_t_e6": rec["difficulty_t_e6"],
                        "block_timestamp": rec["block_timestamp"],
                    }
                )
            )
        elif rec["status"] != "PENDING":
            rec["sealed_at_epoch"] = chain_now
            rec["evidence_hash"] = sha256_hex(
                canonical_json(
                    {
                        "epoch_id": epoch_id,
                        "target_height": target_height,
                        "status": rec["status"],
                        "reason": rec["reason"],
                    }
                )
            )

        self.targets[epoch_id] = canonical_json(rec)
        return rec["status"]

    @gl.public.view
    def get_tip_state_json(self) -> str:
        return canonical_json(
            {
                "tip_height": int(self.last_verified_tip_height),
                "updated_at_epoch": int(self.last_tip_updated_at_epoch),
            }
        )

    @gl.public.view
    def get_target_json(self, epoch_id: str) -> str:
        return self.targets.get(epoch_id, "")

    @gl.public.view
    def get_target(self, epoch_id: str) -> dict:
        raw = self.targets.get(epoch_id)
        if not raw:
            raise ValueError(f"Epoch target not found: {epoch_id}")
        return json.loads(raw)

    @gl.public.view
    def list_targets(self) -> list:
        return [json.loads(self.targets[eid]) for eid in self.target_ids]
