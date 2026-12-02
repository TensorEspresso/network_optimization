"""A stored network score is only valid for the definition it was computed under.

These are the pure helpers behind the "stored score is out of date" flag: membership,
radius rule and objective each invalidate the stored numbers independently.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from roster_optimizer.web_app import (_membership_hash, _objective_same,  # noqa: E402
                                      _objective_sig, _score_staleness,
                                      _stored_objective)

H1 = _membership_hash("10,20")
H2 = _membership_hash("10,20,30")
R10 = "10 mi — every cell"
R12 = "12 mi — every cell"
OBJ = {"objective": {"adequacy": 0.7}, "access_weight": 0.3}


def test_clean_score_has_no_reasons():
    assert _score_staleness(H1, H1, R10, R10, OBJ, OBJ) == []


def test_membership_change_is_detected():
    assert _score_staleness(H1, H2, R10, R10, OBJ, OBJ) == ["entities in this network changed"]


def test_radius_change_is_detected():
    assert _score_staleness(H1, H1, R10, R12, OBJ, OBJ) == ["the radius rule changed"]


def test_objective_change_is_detected():
    other = {"objective": {"adequacy": 0.5}, "access_weight": 0.3}
    assert _score_staleness(H1, H1, R10, R10, OBJ, other) == ["the objective changed"]
    access_only = {"objective": {"adequacy": 0.7}, "access_weight": 0.4}
    assert _score_staleness(H1, H1, R10, R10, OBJ, access_only) == ["the objective changed"]


def test_reasons_accumulate_in_order():
    got = _score_staleness(H1, H2, R10, R12, OBJ, {"objective": {}, "access_weight": 0.0})
    assert got == ["entities in this network changed", "the radius rule changed",
                   "the objective changed"]


def test_membership_hash_ignores_order_and_junk():
    assert _membership_hash("30,10,20") == _membership_hash("20,10,30")
    assert _membership_hash(None) == _membership_hash("")


def test_stored_objective_reads_the_legacy_adequacy_key():
    # _score_network writes the objective under "adequacy"; reading only the new
    # spelling made every stored score look stale.
    legacy = {"weights": {"adequacy": {"adequacy": 0.7}, "access_weight": 0.3}}
    new = {"weights": {"objective": {"adequacy": 0.7}, "access_weight": 0.3}}
    assert _stored_objective(legacy) == _stored_objective(new) == OBJ


def test_stored_objective_is_tolerant_of_bad_payloads():
    assert _stored_objective(None) is None
    assert _stored_objective({}) is None
    assert _stored_objective({"weights": "not a dict"}) is None
    assert _stored_objective({"weights": {}}) == {"objective": {}, "access_weight": 0.0}


def test_objective_sig_matches_how_scoring_derives_it():
    # network weights arrive normalised: adequacy + access, legacy distance folded in
    sig = _objective_sig({"adequacy": 0.7, "access": 0.3})
    assert sig == OBJ
    assert _objective_same(sig, _objective_sig({"adequacy": 0.7, "distance": 0.3}))
    assert not _objective_same(OBJ, _objective_sig({"adequacy": 0.7}))
    assert not _objective_same(None, OBJ)


if __name__ == "__main__":
    failed = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"  ok   {name}")
            except AssertionError as exc:
                failed += 1
                print(f"  FAIL {name}: {exc}")
    print("stale-score parity:", "PASS" if not failed else f"FAIL ({failed})")
    sys.exit(1 if failed else 0)
