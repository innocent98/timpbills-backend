"""Parsing Dojah's verification result for a step-up check (N18)."""

from app.integrations.dojah.step_up import parse_step_up


def _payload(selfie, *, status="Completed", vt="BVN", ref="STEPUP-1", bvn=None):
    gov = {"status": True, "data": {"bvn": {"entity": {"bvn": bvn}}}} if bvn else {}
    return {
        "entity": {
            "reference_id": ref,
            "verification_status": status,
            "verification_type": vt,
            "data": {"selfie": selfie, "government_data": gov},
        }
    }


def _bvn() -> str:
    return str(10**10 + 77)  # built at runtime, a placeholder


def test_pass_with_a_numeric_match_score():
    r = parse_step_up(_payload({"status": True, "match_score": 88.5}, bvn=_bvn()))
    assert (r.status, r.reference_id, r.verification_type) == ("success", "STEPUP-1", "bvn")
    assert r.liveness_passed is True
    assert r.match_score == 88.5
    assert r.id_number.get_secret_value() == _bvn()


def test_confidence_value_is_read_when_match_score_is_absent():
    r = parse_step_up(_payload({"status": True, "confidence_value": "71"}, bvn=_bvn()))
    assert r.match_score == 71.0


def test_null_scores_stay_none():
    r = parse_step_up(_payload({"status": True, "match_score": None}, bvn=_bvn()))
    assert r.match_score is None


def test_selfie_status_false_is_a_liveness_failure():
    r = parse_step_up(_payload({"status": False, "match_score": 95}, bvn=_bvn()))
    assert r.liveness_passed is False


def test_unknown_status_is_pending_and_missing_blocks_are_safe():
    r = parse_step_up({"entity": {"verification_status": "Weird"}})
    assert r.status == "pending"
    assert r.liveness_passed is False and r.match_score is None and r.id_number is None
    assert r.reference_id == ""


def test_repr_never_shows_the_bvn():
    r = parse_step_up(_payload({"status": True, "match_score": 90}, bvn=_bvn()))
    assert _bvn() not in repr(r)
