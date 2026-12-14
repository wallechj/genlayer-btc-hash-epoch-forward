from contextlib import contextmanager
import importlib.util
import json
import sys
import types
from pathlib import Path


@contextmanager
def raises(expected_exc):
    try:
        yield
    except expected_exc:
        return
    raise AssertionError(f"Expected {expected_exc.__name__} to be raised")


SAMPLE_HASH = "000000000000000000010b17283c3c400507969a9c2afd1dcf2082ec5cca2880"
SAMPLE_BITS = 386042977  # 110.451907 T


def load_env(
    tip_height=879900,
    bs_block=None,
    bc_block=None,
    chain_datetime="2026-12-14T06:00:00Z",
):
    genlayer_mod = types.ModuleType("genlayer")

    class _MockContract:
        pass

    class _MockTreeMap(dict):
        def __class_getitem__(cls, item):
            return cls

    class _MockDynArray(list):
        def __class_getitem__(cls, item):
            return cls

    class _MockAddress(str):
        pass

    class _MockU256(int):
        pass

    class _MockResponse:
        def __init__(self, status, body_str):
            self.status = status
            self.body = body_str.encode("utf-8")

    default_bs = bs_block or (
        200,
        json.dumps(
            {
                "id": SAMPLE_HASH,
                "height": 880000,
                "bits": SAMPLE_BITS,
                "timestamp": 1737337343,
                "size": 1991943,
                "tx_count": 562,
            }
        ),
    )
    default_bc = bc_block or (
        200,
        json.dumps(
            {
                "hash": SAMPLE_HASH,
                "height": 880000,
                "bits": SAMPLE_BITS,
                "time": "2025-01-20T01:42:23Z",
                "size": 1991943,
                "n_tx": 562,
            }
        ),
    )

    state = {
        "sender": "0x1111111111111111111111111111111111111111",
        "value": 0,
        "tip_height": tip_height,
        "bs_hash_resp": (200, SAMPLE_HASH),
        "bs_block": default_bs,
        "bc_block": default_bc,
        "contracts": {},
        "transfers": [],
        "datetime": chain_datetime,
    }

    def mock_get(url):
        if url.endswith("/blocks/tip/height"):
            return _MockResponse(200, str(state["tip_height"]))
        if "/block-height/" in url:
            return _MockResponse(*state["bs_hash_resp"])
        if "blockstream.info/api/block/" in url:
            return _MockResponse(*state["bs_block"])
        if "api.blockcypher.com" in url:
            return _MockResponse(*state["bc_block"])
        return _MockResponse(404, "{}")

    class _ContractProxy:
        def __init__(self, addr):
            self.addr = str(addr)

        def view(self):
            return state["contracts"][self.addr]

        def emit_transfer(self, value, on="finalized"):
            state["transfers"].append((self.addr, int(value), on))

    class _WriteDec:
        def __call__(self, fn):
            return fn

        def payable(self, fn):
            return fn

    class _PublicNs:
        def __init__(self):
            self.view = lambda fn: fn
            self.write = _WriteDec()

    class _Message:
        @property
        def sender_address(self):
            return _MockAddress(state["sender"])

        @property
        def value(self):
            return _MockU256(state["value"])

    class _GL:
        Contract = _MockContract
        public = _PublicNs()
        message = _Message()

        @property
        def message_raw(self):
            return {"datetime": state["datetime"]}

        class eq_principle:
            @staticmethod
            def strict_eq(fn):
                return fn()

        class nondet:
            class web:
                @staticmethod
                def get(url):
                    return mock_get(url)

        class evm:
            @staticmethod
            def contract_interface(cls):
                return lambda addr: _ContractProxy(addr)

        @staticmethod
        def get_contract_at(addr):
            return _ContractProxy(addr)

    genlayer_mod.gl = _GL()
    genlayer_mod.Address = _MockAddress
    genlayer_mod.u256 = _MockU256
    genlayer_mod.TreeMap = _MockTreeMap
    genlayer_mod.DynArray = _MockDynArray
    sys.modules["genlayer"] = genlayer_mod

    root = Path(__file__).resolve().parent.parent / "contracts"

    def load_mod(name, path):
        spec = importlib.util.spec_from_file_location(name, path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    o_mod = load_mod("btc_epoch_oracle", root / "btc_epoch_oracle.py")
    d_mod = load_mod("hashrate_collar_desk", root / "hashrate_collar_desk.py")

    def init_contract(cls, *args):
        inst = cls.__new__(cls)
        for field, ann in getattr(cls, "__annotations__", {}).items():
            if "TreeMap" in str(ann):
                setattr(inst, field, _MockTreeMap())
            elif "DynArray" in str(ann):
                setattr(inst, field, _MockDynArray())
        cls.__init__(inst, *args)
        return inst

    oracle = init_contract(o_mod.BTCEpochOracle)
    oracle_addr = "0x0000000000000000000000000000000000000b01"
    state["contracts"][oracle_addr] = oracle
    desk = init_contract(d_mod.HashrateCollarDesk, oracle_addr)
    return state, oracle, desk, o_mod


def test_1_exact_bits_difficulty_and_linear_long_win():
    """Realized 110.451907T on [90T, 100T, 120T] -> LONG wins (10.451907/20)*1.0 GEN linearly."""
    st, oracle, desk, o_mod = load_env(tip_height=879900)
    assert o_mod.bits_to_difficulty_t_e6(SAMPLE_BITS) == 110_451_907

    assert oracle.refresh_chain_tip() == 879900
    eid = oracle.register_epoch_target(880000, 6)

    maker = "0x1111111111111111111111111111111111111111"
    taker = "0x2222222222222222222222222222222222222222"

    # Maker goes LONG with 1.0 GEN collateral on [90T, 100T, 120T]
    st["sender"], st["value"] = maker, 10**18
    fid = desk.open_offer(eid, "LONG", 90_000_000, 100_000_000, 120_000_000)

    # Taker takes SHORT with matching 1.0 GEN
    st["sender"], st["value"] = taker, 10**18
    assert desk.accept_offer(fid) == "MATCHED"

    # Before 6 confirmations: oracle stays PENDING and settlement reverts
    st["tip_height"] = 880005
    assert oracle.seal_epoch_target(eid) == "PENDING"
    with raises(ValueError):
        desk.settle_forward(fid)

    # At 6 confirmations: dual-source verifies exact header & difficulty
    st["tip_height"] = 880006
    assert oracle.seal_epoch_target(eid) == "VERIFIED"
    t = oracle.get_target(eid)
    assert t["difficulty_t_e6"] == 110_451_907

    assert desk.settle_forward(fid) == "SETTLED"
    f = desk.get_forward(fid)
    expected_gain = (10**18 * (110_451_907 - 100_000_000)) // 20_000_000
    assert int(f["long_payout_wei"]) == 10**18 + expected_gain
    assert int(f["short_payout_wei"]) == 10**18 - expected_gain
    assert f["winner"] == "LONG"

    for acc in (maker, taker):
        st["sender"], st["value"] = acc, 0
        desk.withdraw()

    inv = desk.get_accounting_invariant()
    assert inv["invariant_balanced"] is True
    assert int(inv["total_active_locked_wei"]) == 0
    assert sum(a for _, a, _ in st["transfers"]) == 2 * 10**18


def test_2_short_wins_capped_at_floor():
    """Realized 110.451907T below floor [120T, 130T, 140T] -> SHORT captures full 2.0 GEN."""
    st, oracle, desk, _ = load_env(tip_height=879900)
    oracle.refresh_chain_tip()
    eid = oracle.register_epoch_target(880000, 6)

    maker = "0x1111111111111111111111111111111111111111"
    taker = "0x2222222222222222222222222222222222222222"
    st["sender"], st["value"] = maker, 10**18
    fid = desk.open_offer(eid, "SHORT", 120_000_000, 130_000_000, 140_000_000)
    st["sender"], st["value"] = taker, 10**18
    desk.accept_offer(fid)

    st["tip_height"] = 880010
    assert oracle.seal_epoch_target(eid) == "VERIFIED"
    assert desk.settle_forward(fid) == "SETTLED"
    f = desk.get_forward(fid)
    assert int(f["short_payout_wei"]) == 2 * 10**18
    assert int(f["long_payout_wei"]) == 0
    assert f["winner"] == "SHORT"
    assert desk.get_accounting_invariant()["invariant_balanced"] is True


def test_3_stale_tip_and_past_height_blocked():
    """Cannot open or accept offers when tip is stale (>3600s) or target_height < tip + 6."""
    st, oracle, desk, _ = load_env(tip_height=879996, chain_datetime="2026-12-14T06:00:00Z")
    oracle.refresh_chain_tip()
    eid_near = oracle.register_epoch_target(880000, 6)  # only +4 blocks ahead -> rejected!
    st["value"] = 10**18
    with raises(ValueError):
        desk.open_offer(eid_near, "LONG", 90_000_000, 100_000_000, 120_000_000)

    # Future height passes while tip is fresh, then fails once tip goes stale (>3600s)
    eid_far = oracle.register_epoch_target(880100, 6)
    fid = desk.open_offer(eid_far, "LONG", 90_000_000, 100_000_000, 120_000_000)
    st["datetime"] = "2026-12-14T07:05:00Z"  # 3900s later -> stale!
    st["sender"] = "0x2222222222222222222222222222222222222222"
    with raises(ValueError):
        desk.accept_offer(fid)


def test_4_source_disagreement_fails_closed_and_refunds_both():
    """If Blockstream and BlockCypher disagree on bits/hash -> SOURCE_DISAGREEMENT -> 100% refund both sides."""
    bad_bc = (
        200,
        json.dumps(
            {
                "hash": SAMPLE_HASH,
                "height": 880000,
                "bits": SAMPLE_BITS + 1,  # tampered bits!
                "time": "2025-01-20T01:42:23Z",
                "size": 1991943,
                "n_tx": 562,
            }
        ),
    )
    st, oracle, desk, _ = load_env(tip_height=879900, bc_block=bad_bc)
    oracle.refresh_chain_tip()
    eid = oracle.register_epoch_target(880000, 6)

    maker = "0x1111111111111111111111111111111111111111"
    taker = "0x2222222222222222222222222222222222222222"
    st["sender"], st["value"] = maker, 500_000_000_000_000_000
    fid = desk.open_offer(eid, "LONG", 90_000_000, 100_000_000, 120_000_000)
    st["sender"], st["value"] = taker, 500_000_000_000_000_000
    desk.accept_offer(fid)

    st["tip_height"] = 880010
    assert oracle.seal_epoch_target(eid) == "SOURCE_DISAGREEMENT"
    assert desk.settle_forward(fid) == "REFUNDED_ORACLE_FAULT"

    for acc in (maker, taker):
        st["sender"], st["value"] = acc, 0
        desk.withdraw()
    assert [(a, v) for a, v, _ in st["transfers"]] == [
        (maker, 500_000_000_000_000_000),
        (taker, 500_000_000_000_000_000),
    ]
    assert desk.get_accounting_invariant()["invariant_balanced"] is True


def test_5_self_match_blocked_and_cancel_offer_refunds():
    st, oracle, desk, _ = load_env(tip_height=879900)
    oracle.refresh_chain_tip()
    eid = oracle.register_epoch_target(880000, 6)
    maker = "0x1111111111111111111111111111111111111111"
    st["sender"], st["value"] = maker, 10**18
    fid = desk.open_offer(eid, "LONG", 90_000_000, 100_000_000, 120_000_000)

    with raises(ValueError):
        desk.accept_offer(fid)  # self-match rejected

    assert desk.cancel_offer(fid) == "CANCELLED"
    desk.withdraw()
    inv = desk.get_accounting_invariant()
    assert inv["invariant_balanced"] is True
    assert int(inv["total_active_locked_wei"]) == 0


def test_6_unmatched_offer_expires_cleanly_at_maturity():
    st, oracle, desk, _ = load_env(tip_height=879900)
    oracle.refresh_chain_tip()
    eid = oracle.register_epoch_target(880000, 6)
    maker = "0x1111111111111111111111111111111111111111"
    st["sender"], st["value"] = maker, 400_000_000_000_000_000
    fid = desk.open_offer(eid, "SHORT", 90_000_000, 100_000_000, 120_000_000)

    st["tip_height"] = 880010
    assert oracle.seal_epoch_target(eid) == "VERIFIED"
    assert desk.settle_forward(fid) == "EXPIRED_UNMATCHED"
    st["sender"], st["value"] = maker, 0
    desk.withdraw()
    assert st["transfers"][0][1] == 400_000_000_000_000_000
    assert desk.get_accounting_invariant()["invariant_balanced"] is True


if __name__ == "__main__":
    tests = [
        test_1_exact_bits_difficulty_and_linear_long_win,
        test_2_short_wins_capped_at_floor,
        test_3_stale_tip_and_past_height_blocked,
        test_4_source_disagreement_fails_closed_and_refunds_both,
        test_5_self_match_blocked_and_cancel_offer_refunds,
        test_6_unmatched_offer_expires_cleanly_at_maturity,
    ]
    for fn in tests:
        fn()
        print(f"PASS: {fn.__name__}")
    print(f"ALL {len(tests)}/{len(tests)} BTC HASH EPOCH FORWARD TESTS PASSED!")
