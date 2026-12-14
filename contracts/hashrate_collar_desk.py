# { "Depends": "py-genlayer:1jb45aa8ynh2a9c9xn3b7qqh8sm5q93hwfp7jqmwsfhh8jpz09h6" }

from genlayer import *
from datetime import datetime, timezone
import json
import typing

MAX_TIP_STALENESS_SECS = 3600
MIN_FUTURE_BLOCK_BUFFER = 6


@gl.evm.contract_interface
class _Wallet:
    class View:
        pass

    class Write:
        pass


def canonical_json(data: typing.Any) -> str:
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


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


def compute_collar_settlement(
    realized_diff_t_e6: int,
    floor_diff_t_e6: int,
    strike_diff_t_e6: int,
    cap_diff_t_e6: int,
    collateral_wei: int,
) -> dict:
    """
    Pure integer bilateral linear collar payoff:
      - realized == strike -> both receive exact collateral_wei (0 transfer)
      - realized > strike  -> LONG gains linearly up to +collateral_wei at cap
      - realized < strike  -> SHORT gains linearly up to +collateral_wei at floor
    Always conserves long_payout_wei + short_payout_wei == 2 * collateral_wei.
    """
    if realized_diff_t_e6 == strike_diff_t_e6:
        return {
            "long_payout_wei": collateral_wei,
            "short_payout_wei": collateral_wei,
            "net_transfer_wei": 0,
            "winner": "FLAT",
        }
    if realized_diff_t_e6 > strike_diff_t_e6:
        if realized_diff_t_e6 >= cap_diff_t_e6:
            gain = collateral_wei
        else:
            gain = (collateral_wei * (realized_diff_t_e6 - strike_diff_t_e6)) // (cap_diff_t_e6 - strike_diff_t_e6)
        return {
            "long_payout_wei": collateral_wei + gain,
            "short_payout_wei": collateral_wei - gain,
            "net_transfer_wei": gain,
            "winner": "LONG" if gain > 0 else "FLAT",
        }
    # realized < strike -> SHORT wins
    if realized_diff_t_e6 <= floor_diff_t_e6:
        gain = collateral_wei
    else:
        gain = (collateral_wei * (strike_diff_t_e6 - realized_diff_t_e6)) // (strike_diff_t_e6 - floor_diff_t_e6)
    return {
        "long_payout_wei": collateral_wei - gain,
        "short_payout_wei": collateral_wei + gain,
        "net_transfer_wei": gain,
        "winner": "SHORT" if gain > 0 else "FLAT",
    }


class HashrateCollarDesk(gl.Contract):
    """
    Bilateral Cash-Settled Bitcoin Mining Difficulty Linear Collar Forward Desk.

    - Miners (SHORT difficulty) and hashpower hedgers (LONG difficulty) post and accept
      symmetric-collateral linear collar offers over [floor, strike, cap] difficulty targets
      tied to a future Bitcoin L1 block height.
    - Fresh-Tip Anti-Retroactive Guard: both open_offer() and accept_offer() verify that
      BTCEpochOracle has a fresh Bitcoin tip snapshot (<= 3600s old under trusted chain time)
      and that target_height >= tip_height + 6 blocks, preventing retroactive or near-tip sniping.
    - Deterministic Settlement via BTCEpochOracle:
        * VERIFIED -> continuous linear payoff between LONG and SHORT conserving 2*collateral_wei.
        * ORACLE_UNAVAILABLE / SOURCE_DISAGREEMENT -> safe no-fault 100% collateral refund.
        * Unmatched offers at maturity -> 100% refund to Maker.
    - Pull-payment withdrawals via _Wallet.emit_transfer with strict accounting invariant.
    """

    owner: Address
    oracle: Address
    forward_counter: u256
    forwards: TreeMap[str, str]
    forward_ids: DynArray[str]
    withdrawable: TreeMap[Address, u256]
    total_deposited_wei: u256
    total_withdrawn_wei: u256
    total_withdrawable_wei: u256
    total_active_locked_wei: u256

    def __init__(self, oracle_address: str):
        self.owner = gl.message.sender_address
        self.oracle = Address(oracle_address)
        self.forward_counter = u256(0)
        self.total_deposited_wei = u256(0)
        self.total_withdrawn_wei = u256(0)
        self.total_withdrawable_wei = u256(0)
        self.total_active_locked_wei = u256(0)

    def _read_target(self, epoch_id: str) -> dict:
        raw = gl.get_contract_at(self.oracle).view().get_target_json(epoch_id)
        if not raw:
            raise ValueError(f"BTCEpochOracle target not found: {epoch_id}")
        return json.loads(raw)

    def _read_tip_state(self) -> dict:
        raw = gl.get_contract_at(self.oracle).view().get_tip_state_json()
        return json.loads(raw)

    def _enforce_future_target_guard(self, target: dict) -> None:
        if target["status"] != "PENDING":
            raise ValueError(f"Target epoch already finalized (status={target['status']})")
        chain_now = parse_chain_datetime_epoch(gl.message_raw.get("datetime", ""))
        tip = self._read_tip_state()
        tip_height = int(tip["tip_height"])
        tip_updated = int(tip["updated_at_epoch"])
        if tip_height <= 0 or tip_updated <= 0:
            raise ValueError("BTCEpochOracle tip height has never been refreshed")
        if chain_now - tip_updated > MAX_TIP_STALENESS_SECS:
            raise ValueError(
                f"BTCEpochOracle tip snapshot stale ({chain_now - tip_updated}s > {MAX_TIP_STALENESS_SECS}s); call refresh_chain_tip()"
            )
        min_height = tip_height + MIN_FUTURE_BLOCK_BUFFER
        if int(target["target_height"]) < min_height:
            raise ValueError(
                f"Target height {target['target_height']} must be >= tip+{MIN_FUTURE_BLOCK_BUFFER} ({min_height})"
            )

    def _credit(self, recipient: Address, amount_wei: int) -> None:
        if amount_wei <= 0:
            return
        cur = int(self.withdrawable.get(recipient, u256(0)))
        self.withdrawable[recipient] = u256(cur + amount_wei)
        self.total_withdrawable_wei = u256(int(self.total_withdrawable_wei) + amount_wei)

    @gl.public.write.payable
    def open_offer(
        self,
        epoch_id: str,
        maker_side: str,
        floor_diff_t_e6: int,
        strike_diff_t_e6: int,
        cap_diff_t_e6: int,
    ) -> str:
        side = str(maker_side or "").strip().upper()
        if side not in ("LONG", "SHORT"):
            raise ValueError("maker_side must be LONG or SHORT")
        collateral_wei = int(gl.message.value)
        if collateral_wei <= 0:
            raise ValueError("Must attach positive native GEN collateral")
        if not (0 < floor_diff_t_e6 < strike_diff_t_e6 < cap_diff_t_e6):
            raise ValueError("Require 0 < floor_diff_t_e6 < strike_diff_t_e6 < cap_diff_t_e6")

        target = self._read_target(epoch_id)
        self._enforce_future_target_guard(target)

        self.forward_counter = u256(int(self.forward_counter) + 1)
        fid = f"FWD-{int(self.forward_counter):04d}"
        maker = str(gl.message.sender_address)

        rec = {
            "forward_id": fid,
            "epoch_id": epoch_id,
            "target_height": int(target["target_height"]),
            "maker": maker,
            "maker_side": side,
            "long_party": maker if side == "LONG" else "",
            "short_party": maker if side == "SHORT" else "",
            "collateral_wei": str(collateral_wei),
            "floor_diff_t_e6": int(floor_diff_t_e6),
            "strike_diff_t_e6": int(strike_diff_t_e6),
            "cap_diff_t_e6": int(cap_diff_t_e6),
            "realized_diff_t_e6": 0,
            "long_payout_wei": "0",
            "short_payout_wei": "0",
            "winner": "",
            "status": "OPEN_OFFER",
        }
        self.forwards[fid] = canonical_json(rec)
        self.forward_ids.append(fid)
        self.total_deposited_wei = u256(int(self.total_deposited_wei) + collateral_wei)
        self.total_active_locked_wei = u256(int(self.total_active_locked_wei) + collateral_wei)
        return fid

    @gl.public.write
    def cancel_offer(self, forward_id: str) -> str:
        raw = self.forwards.get(forward_id)
        if not raw:
            raise ValueError(f"Forward not found: {forward_id}")
        rec = json.loads(raw)
        if rec["status"] != "OPEN_OFFER":
            raise ValueError(f"Cannot cancel forward in status {rec['status']}")
        if str(gl.message.sender_address) != rec["maker"]:
            raise ValueError("Only maker can cancel an unmatched offer")

        col = int(rec["collateral_wei"])
        rec["status"] = "CANCELLED"
        self.forwards[forward_id] = canonical_json(rec)
        self.total_active_locked_wei = u256(int(self.total_active_locked_wei) - col)
        self._credit(Address(rec["maker"]), col)
        return "CANCELLED"

    @gl.public.write.payable
    def accept_offer(self, forward_id: str) -> str:
        raw = self.forwards.get(forward_id)
        if not raw:
            raise ValueError(f"Forward not found: {forward_id}")
        rec = json.loads(raw)
        if rec["status"] != "OPEN_OFFER":
            raise ValueError(f"Offer is not open (status={rec['status']})")

        taker = str(gl.message.sender_address)
        if taker == rec["maker"]:
            raise ValueError("Maker cannot self-match own forward offer")
        expected_col = int(rec["collateral_wei"])
        sent_col = int(gl.message.value)
        if sent_col != expected_col:
            raise ValueError(f"Taker must post exact matching collateral ({expected_col} wei)")

        target = self._read_target(rec["epoch_id"])
        self._enforce_future_target_guard(target)

        if rec["maker_side"] == "LONG":
            rec["short_party"] = taker
        else:
            rec["long_party"] = taker
        rec["status"] = "MATCHED"
        self.forwards[forward_id] = canonical_json(rec)
        self.total_deposited_wei = u256(int(self.total_deposited_wei) + sent_col)
        self.total_active_locked_wei = u256(int(self.total_active_locked_wei) + sent_col)
        return "MATCHED"

    @gl.public.write
    def settle_forward(self, forward_id: str) -> str:
        raw = self.forwards.get(forward_id)
        if not raw:
            raise ValueError(f"Forward not found: {forward_id}")
        rec = json.loads(raw)
        if rec["status"] not in ("OPEN_OFFER", "MATCHED"):
            raise ValueError(f"Forward already finalized (status={rec['status']})")

        target = self._read_target(rec["epoch_id"])
        t_status = target["status"]
        if t_status == "PENDING":
            raise ValueError("BTCEpochOracle target is still PENDING")

        col = int(rec["collateral_wei"])

        if rec["status"] == "OPEN_OFFER":
            rec["status"] = "EXPIRED_UNMATCHED"
            self.forwards[forward_id] = canonical_json(rec)
            self.total_active_locked_wei = u256(int(self.total_active_locked_wei) - col)
            self._credit(Address(rec["maker"]), col)
            return "EXPIRED_UNMATCHED"

        if t_status in ("ORACLE_UNAVAILABLE", "SOURCE_DISAGREEMENT"):
            rec["status"] = "REFUNDED_ORACLE_FAULT"
            rec["long_payout_wei"] = str(col)
            rec["short_payout_wei"] = str(col)
            rec["winner"] = "REFUND"
            self.forwards[forward_id] = canonical_json(rec)
            self.total_active_locked_wei = u256(int(self.total_active_locked_wei) - (2 * col))
            self._credit(Address(rec["long_party"]), col)
            self._credit(Address(rec["short_party"]), col)
            return "REFUNDED_ORACLE_FAULT"

        if t_status != "VERIFIED":
            raise ValueError(f"Unexpected BTCEpochOracle status: {t_status}")

        realized = int(target["difficulty_t_e6"])
        res = compute_collar_settlement(
            realized_diff_t_e6=realized,
            floor_diff_t_e6=int(rec["floor_diff_t_e6"]),
            strike_diff_t_e6=int(rec["strike_diff_t_e6"]),
            cap_diff_t_e6=int(rec["cap_diff_t_e6"]),
            collateral_wei=col,
        )
        long_pay = int(res["long_payout_wei"])
        short_pay = int(res["short_payout_wei"])

        rec["realized_diff_t_e6"] = realized
        rec["long_payout_wei"] = str(long_pay)
        rec["short_payout_wei"] = str(short_pay)
        rec["winner"] = str(res["winner"])
        rec["status"] = "SETTLED"
        self.forwards[forward_id] = canonical_json(rec)

        self.total_active_locked_wei = u256(int(self.total_active_locked_wei) - (2 * col))
        self._credit(Address(rec["long_party"]), long_pay)
        self._credit(Address(rec["short_party"]), short_pay)
        return "SETTLED"

    @gl.public.write
    def withdraw(self) -> str:
        caller = gl.message.sender_address
        amount = int(self.withdrawable.get(caller, u256(0)))
        if amount <= 0:
            raise ValueError("Nothing withdrawable for caller")
        self.withdrawable[caller] = u256(0)
        self.total_withdrawable_wei = u256(int(self.total_withdrawable_wei) - amount)
        self.total_withdrawn_wei = u256(int(self.total_withdrawn_wei) + amount)
        _Wallet(caller).emit_transfer(value=u256(amount), on="finalized")
        return f"WITHDRAWN:{amount}"

    @gl.public.view
    def get_forward(self, forward_id: str) -> dict:
        raw = self.forwards.get(forward_id)
        if not raw:
            raise ValueError(f"Forward not found: {forward_id}")
        return json.loads(raw)

    @gl.public.view
    def get_withdrawable_wei(self, account: str) -> str:
        return str(int(self.withdrawable.get(Address(account), u256(0))))

    @gl.public.view
    def get_accounting_invariant(self) -> dict:
        dep = int(self.total_deposited_wei)
        wdr = int(self.total_withdrawn_wei)
        wbl = int(self.total_withdrawable_wei)
        lck = int(self.total_active_locked_wei)
        return {
            "total_deposited_wei": str(dep),
            "total_withdrawn_wei": str(wdr),
            "total_withdrawable_wei": str(wbl),
            "total_active_locked_wei": str(lck),
            "invariant_balanced": dep == (wdr + wbl + lck),
        }
