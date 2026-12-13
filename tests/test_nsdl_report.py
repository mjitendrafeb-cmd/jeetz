"""Offline parser/logic tests for the NSDL issuance report pipeline.

NSDL reformats files without notice — these tests catch regressions in the
pure-parsing and analytics code without any network access.
Run: pytest -q tests/
"""

import datetime
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

import fetch_nsdl_debt_list as fdl               # noqa: E402
import fetch_nsdl_issuance_full as fni           # noqa: E402
import send_nsdl_issuance_report as rep          # noqa: E402


def _dl_rec(isin, issuer, date, coupon, amt, rating, tenure=5.0):
    return {"isin": isin, "issuer": issuer, "allotment_date": date,
            "redemption_date": None, "tenure_years": tenure, "coupon": coupon,
            "amount_cr": amt, "rating": rating,
            "rating_agency": "CRISIL LIMITED" if rating else None}


GSEC = {"curve": {1: 5.85, 3: 6.26, 5: 6.5, 10: 6.84}, "source": "test"}


# ---------------------------------------------------------------- debt list
def test_grade_regex():
    cases = {
        "BBB+ ICRA LIMITED DT 26-02-2026": "BBB+",
        "A CARE RATINGS LIMITED DT 23-12-2025": "A",
        "PROVISIONAL AAA CRISIL DT 01-01-2026": "AAA",
        "AA- CRISIL LIMITED DT 05-05-2026": "AA-",
        "AA+/STABLE CRISIL": "AA+",
        "D BRICKWORK": "D",
        "": None, "NA": None, "NOT RATED": None, "AAAX": None,
    }
    for raw, want in cases.items():
        m = fdl._GRADE_RE.match(raw.upper())
        assert (m.group(1) if m else None) == want, raw


def test_debt_list_date_and_num():
    assert fdl._parse_date("24 April 2026") == datetime.date(2026, 4, 24)
    assert fdl._parse_date("garbage") is None
    assert fdl._num("8.26") == 8.26
    assert fdl._num("1,17,900") == 117900
    assert fdl._num("SENSEX") is None


# ------------------------------------------------------------------- report
def test_rating_band_tokens():
    cases = {
        "CRISIL AA+": rep._BANDS[1],
        "CareEdge B+": rep._BANDS[4],
        "ICRA A1+": rep._BANDS[5],
        "CRISIL AAA": rep._BANDS[0],
        "IND-Ra BBB+ (STABLE)": rep._BANDS[3],
        "Acuité A-": rep._BANDS[2],
    }
    for r, want in cases.items():
        assert rep._rating_band({"ratings": [r]}) == want, r
    assert rep._rating_band({"ratings": []}) == rep._BANDS[6]


def test_segment():
    assert rep._segment({"issuer": "POWER FINANCE CORPORATION LIMITED"}) == "PSU"
    assert rep._segment({"issuer": "HDFC BANK LIMITED"}) == "Bank/FI"
    assert rep._segment({"issuer": "SARVAGRAM FINCARE PRIVATE LIMITED"}) == "NBFC/HFC"
    assert rep._segment({"issuer": "AWAAS HOUSING FINANCE LTD"}) == "NBFC/HFC"
    assert rep._segment({"issuer": "TATA MOTORS LIMITED"}) == "Corporate"
    assert rep._segment({"issuer": "X LTD", "ownership": "PSU"}) == "PSU"


def test_tenor_bucket():
    assert rep._tenor_bucket(0.5) == "≤1y"
    assert rep._tenor_bucket(2.0) == "1–3y"
    assert rep._tenor_bucket(4.9) == "3–5y"
    assert rep._tenor_bucket(7.0) == "5–10y"
    assert rep._tenor_bucket(19.2) == ">10y"
    assert rep._tenor_bucket(None) is None


def test_fy_quarters():
    assert rep._fy_quarter(datetime.date(2026, 7, 24)) == (2027, 2)
    assert rep._fy_quarter(datetime.date(2026, 3, 31)) == (2026, 4)
    assert rep._quarter_start(2027, 2) == datetime.date(2026, 7, 1)
    assert rep._quarter_start(2026, 4) == datetime.date(2026, 1, 1)
    assert rep._quarter_start(2026, 1) == datetime.date(2025, 4, 1)


def test_spread_and_gsec_match():
    i = {"coupon": 8.2, "tenure_years": 10.0}
    assert rep._spread_bps(i, GSEC) == (136, 10)
    assert rep._spread_bps({"coupon": None}, GSEC) is None


def test_curve_lookup_prefers_snapshot():
    hist = {"2026-05-02": {"5": 6.9}}
    lookup = rep._make_curve_lookup(hist, GSEC["curve"])
    assert lookup("2026-05-05") == {5: 6.9}          # within 10 days
    assert lookup("2026-07-20") == GSEC["curve"]     # too far -> fallback


def test_peer_pricing_and_verdict():
    base = datetime.date(2026, 7, 1)
    dl = {"records": [
        _dl_rec(f"P{k}", f"PEER {k} FINANCE LIMITED", base, 8.0 + k * 0.1, 100, "AA")
        for k in range(5)
    ]}
    hist = rep._debt_list_history(dl, GSEC)
    deal = {"isin": "NEW1", "issuer": "FRESH FINANCE LIMITED", "coupon": 9.5,
            "tenure_years": 5.0, "issue_size_cr": 50, "ratings": ["CRISIL AA"],
            "allotment_date": datetime.date(2026, 7, 21)}
    p = rep._peer_pricing(deal, hist, GSEC)
    assert p is not None and p[2] == 5
    assert p[1] == 170                                # median peer: 8.2% vs 6.5
    d, txt, _, n = rep._peer_verdict(deal, hist, GSEC)
    assert d == 130 and "over peers" in txt and n == 5
    cheap = dict(deal, coupon=7.5)
    d2, txt2, _, _ = rep._peer_verdict(cheap, hist, GSEC)
    assert d2 == -70 and "inside peers" in txt2


def test_debt_list_history_uses_issuer_meta():
    dl = {"records": [_dl_rec("I1", "MYSTERY ENTERPRISES LIMITED",
                              datetime.date(2026, 6, 1), 8.0, 100, "AA")]}
    plain = rep._debt_list_history(dl, GSEC)
    assert plain[0]["segment"] == "Corporate"
    meta = {rep._norm("MYSTERY ENTERPRISES LIMITED"): {"segment": "NBFC/HFC"}}
    cached = rep._debt_list_history(dl, GSEC, issuer_meta=meta)
    assert cached[0]["segment"] == "NBFC/HFC"


def test_prev_issuance_needs_earlier_deal():
    dl = {"records": [
        _dl_rec("OLD1", "REPEAT ISSUER LIMITED", datetime.date(2026, 2, 10), 8.55, 150, "AAA"),
        _dl_rec("NEW1", "REPEAT ISSUER LIMITED", datetime.date(2026, 7, 21), 8.20, 200, "AAA"),
    ]}
    hist = rep._debt_list_history(dl, GSEC)
    fresh = {"isin": "NEW1", "issuer": "REPEAT ISSUER LIMITED",
             "allotment_date": datetime.date(2026, 7, 21), "coupon": 8.20}
    prev = rep._prev_issuance(fresh, hist)
    assert prev and prev["isin"] == "OLD1" and prev["coupon"] == 8.55


def test_computed_commentary_rule_based():
    base = datetime.date(2026, 7, 1)
    dl = {"records": [
        _dl_rec(f"P{k}", f"PEER {k} FINANCE LIMITED", base, 8.0 + k * 0.1, 100, "AA")
        for k in range(5)
    ]}
    hist = rep._debt_list_history(dl, GSEC)
    issues = [
        {"isin": "NEW1", "issuer": "FRESH FINANCE LIMITED", "issue_size_cr": 200,
         "allotment_date": datetime.date(2026, 7, 21), "tenure_years": 5.0,
         "coupon": 7.90, "ratings": ["CRISIL AA"]},
        {"isin": "NEW2", "issuer": "STEEL WORKS LIMITED", "issue_size_cr": 100,
         "allotment_date": datetime.date(2026, 7, 21), "tenure_years": 3.0,
         "coupon": 12.0, "ratings": ["ICRA BBB"]},
    ]
    bullets = rep._computed_commentary(issues, ["Fresh Finance"], hist, GSEC)
    assert len(bullets) == 3
    assert "inside peers" in bullets[0]                  # 7.90 vs 8.20 median
    assert "Steel Works" in bullets[1] and "+574 bps" in bullets[1]
    assert "67%" in bullets[2] and "Fresh Finance" in bullets[2]


# ----------------------------------------------------- tenor sanity cap
def test_tenure_years_caps_garbage_maturity():
    allot = datetime.date(2026, 9, 1)
    assert fni._tenure_years(allot, datetime.date(9999, 12, 31)) is None
    assert fni._tenure_years(allot, datetime.date(2033, 9, 1)) == 7.0
    assert fni._tenure_years(allot, None) is None
    assert fni._tenure_years(None, datetime.date(2033, 9, 1)) is None


def test_debt_list_tenure_cap_matches_max_constant():
    assert fdl._MAX_SANE_TENURE_YEARS == 50
    allot = datetime.date(2026, 9, 1)

    def compute(red):
        t = round((red - allot).days / 365.25, 1) if red else None
        if t is not None and not 0 < t <= fdl._MAX_SANE_TENURE_YEARS:
            t = None
        return t

    assert compute(datetime.date(9999, 12, 31)) is None
    assert compute(datetime.date(2033, 9, 1)) == 7.0


# --------------------------------------------------------- split ratings
def test_split_rating_note():
    n = rep._split_rating_note({"ratings": ["CRISIL AA+", "ICRA AA"]})
    assert n and "CRISIL AA+" in n and "ICRA AA" in n
    # long/short-term from the SAME agency is not a split
    assert rep._split_rating_note({"ratings": ["CRISIL AAA", "CRISIL A1+"]}) is None
    # two agencies agreeing is not a split
    assert rep._split_rating_note({"ratings": ["CRISIL AA+", "ICRA AA+"]}) is None
    assert rep._split_rating_note({"ratings": ["CRISIL AAA"]}) is None
    assert rep._split_rating_note({"ratings": []}) is None


# ---------------------------------------------------------- g-sec trend
def test_gsec_trend_note():
    today = datetime.date(2026, 9, 3)
    gsec = {"curve": {1: 5.90, 5: 6.55, 10: 6.90}, "source": "te"}
    hist = {
        "2026-08-27": {"1": 5.85, "5": 6.50, "10": 6.84},
        "2026-09-03": {"1": 5.90, "5": 6.55, "10": 6.90},
    }
    note = rep._gsec_trend_note(gsec, hist, today, lookback_days=7)
    assert note and "27-Aug" in note
    assert "1Y +5bps" in note and "10Y +6bps" in note
    # nothing near the lookback target -> no note
    assert rep._gsec_trend_note(gsec, {"2026-09-03": {"1": 5.90}}, today) is None
    assert rep._gsec_trend_note(None, hist, today) is None
    assert rep._gsec_trend_note(gsec, None, today) is None


# ----------------------------------------------------- issuer concentration
def test_short_name_strips_suffix_not_midword():
    assert rep._short_name("power finance corporation limited") == "Power Finance Corporation"
    assert rep._short_name("rec limited") == "Rec"
    assert rep._short_name("sarvagram fincare private limited") == "Sarvagram Fincare"


def test_concentration_note():
    def rec(isin, issuer, amt, seg, date):
        return {"isin": isin, "issuer": issuer, "amount_cr": amt, "segment": seg,
                "allotment_date": date}

    hist = [
        rec("N1", "power finance corporation limited", 3000, "PSU", "2026-04-10"),
        rec("N2", "rec limited", 500, "PSU", "2026-05-10"),
        rec("N3", "small psu co", 100, "PSU", "2026-06-10"),
        rec("N4", "alpha finance limited", 200, "NBFC/HFC", "2026-04-15"),
        rec("N5", "beta finance limited", 150, "NBFC/HFC", "2026-05-15"),
        rec("N6", "gamma finance limited", 100, "NBFC/HFC", "2026-06-15"),
        rec("N7", "delta finance limited", 50, "NBFC/HFC", "2026-07-15"),
        rec("N8", "solo corp limited", 900, "Corporate", "2026-04-01"),
    ]
    note = rep._concentration_note(hist, datetime.date(2026, 9, 3))
    assert "PSU 100%" in note
    assert "NBFC/HFC 90%" in note
    assert "Corporate" not in note  # single-issuer segment excluded as not meaningful
    assert rep._concentration_note([], datetime.date(2026, 9, 3)) is None
    assert rep._concentration_note(None, datetime.date(2026, 9, 3)) is None


# --------------------------------------------------- quarterly coupon trend
def test_coupon_trend_html():
    gsec = {"curve": {5: 6.5}, "source": "test"}
    today = datetime.date(2026, 9, 3)
    # Q4 FY26 = Jan-Mar26, Q1 FY27 = Apr-Jun26, Q2 FY27 (QTD) = Jul-Sep26
    recs = [
        _dl_rec("N1", "ALPHA FINANCE LIMITED", datetime.date(2026, 2, 5), 8.70, 100, "AA"),
        _dl_rec("N2", "ALPHA FINANCE LIMITED", datetime.date(2026, 5, 5), 8.50, 100, "AA"),
        _dl_rec("N3", "ALPHA FINANCE LIMITED", datetime.date(2026, 8, 5), 8.00, 100, "AA"),
    ]
    hist = rep._debt_list_history({"records": recs}, gsec)
    html = rep._coupon_trend_html(hist, today=today)
    assert "COUPON RATE TREND — QUARTERLY (%)" in html
    assert "8.70%" in html and "8.50%" in html and "8.00%" in html
    assert "▼0.20" in html and "▼0.50" in html
    assert "Q4 FY26" in html and "Q1 FY27" in html and "Q2 FY27 (QTD)" in html
    assert "1 deal · ₹100cr" in html  # coupon table shows amount alongside deal count

    # a single quarter is no trend
    one = rep._debt_list_history(
        {"records": [_dl_rec("S1", "X FINANCE LIMITED", datetime.date(2026, 9, 1), 8.0, 100, "AA")]},
        gsec)
    assert rep._coupon_trend_html(one, today=today) == ""

    # the shared quarter-bucketing refactor must not change spread trend output;
    # the spread/G-sec table stays deal-count only, no amount
    html_spread = rep._spread_trend_html(hist, today=today)
    assert "+220" in html_spread  # Q4 FY26: 8.70 - 6.50 = 2.20 -> +220bps
    assert "· ₹" not in html_spread


def test_quarter_window_spans_six_quarters():
    # one deal per FY quarter from Q1 FY26 through Q2 FY27 (QTD) -- the
    # window should now reach back far enough to include Q1 FY26, not just
    # the previous 4 quarters + QTD.
    today = datetime.date(2026, 9, 11)
    dates = [datetime.date(2025, 5, 15), datetime.date(2025, 8, 15),
             datetime.date(2025, 11, 15), datetime.date(2026, 2, 15),
             datetime.date(2026, 5, 15), datetime.date(2026, 8, 15)]
    hist = [{"allotment_date": d.isoformat(), "coupon": 8.0, "amount_cr": 100,
             "band": rep._BANDS[1]} for d in dates]
    quarters, by_q, window = rep._quarter_window(hist, today, "coupon")
    assert quarters == [(2026, 1), (2026, 2), (2026, 3), (2026, 4), (2027, 1), (2027, 2)]
    assert len(window) == 6


# ------------------------------------------------------ quarter-end archive
def test_fy_quarter_end():
    assert rep._fy_quarter_end(2027, 1) == datetime.date(2026, 6, 30)
    assert rep._fy_quarter_end(2027, 2) == datetime.date(2026, 9, 30)
    assert rep._fy_quarter_end(2027, 3) == datetime.date(2026, 12, 31)
    assert rep._fy_quarter_end(2027, 4) == datetime.date(2027, 3, 31)


def test_archive_report_only_on_quarter_end(tmp_path, monkeypatch):
    monkeypatch.setattr(rep, "_ARCHIVE_DIR", str(tmp_path))

    rep._archive_report("<html>mid-quarter</html>", b"xlsx-bytes", datetime.date(2026, 9, 15))
    assert os.listdir(tmp_path) == []  # not the quarter's last day -> no-op

    rep._archive_report("<html>quarter-end</html>", b"xlsx-bytes", datetime.date(2026, 9, 30))
    assert sorted(os.listdir(tmp_path)) == ["FY2027_Q2.html", "FY2027_Q2.xlsx"]
    with open(os.path.join(tmp_path, "FY2027_Q2.html"), encoding="utf-8") as f:
        assert f.read() == "<html>quarter-end</html>"
    with open(os.path.join(tmp_path, "FY2027_Q2.xlsx"), "rb") as f:
        assert f.read() == b"xlsx-bytes"


# -------------------------------------------------------------- KPI strip
def test_kpi_strip_html():
    today = datetime.date(2026, 9, 3)
    gsec = {"curve": {1: 5.5, 10: 6.97}, "source": "test"}
    all_issues = [{"issue_size_cr": 300.0, "isin": "X1"}, {"issue_size_cr": 50.0, "isin": "X2"}]
    hist = [
        {"allotment_date": "2026-05-05", "coupon": 7.40, "amount_cr": 250,
         "band": rep._BANDS[0], "isin": "H1"},
        {"allotment_date": "2026-08-05", "coupon": 7.60, "amount_cr": 100,
         "band": rep._BANDS[0], "isin": "H2"},
        {"allotment_date": "2026-06-05", "coupon": 9.00, "amount_cr": 50,
         "band": rep._BANDS[1], "isin": "H3"},
    ]
    html = rep._kpi_strip_html(all_issues, hist, gsec, today)
    assert "₹350 cr" in html and "2 deals" in html     # today's volume: 300+50, 2 deals
    assert "₹400 cr" in html and "3 deals" in html     # FY-to-date: 250+100+50, 3 deals
    assert "7.46%" in html                              # AAA wac = (7.40*250+7.60*100)/350
    assert "6.97%" in html                              # 10Y g-sec

    # no AAA deals in the window -> graceful fallback, not a crash
    html_no_aaa = rep._kpi_strip_html(all_issues, hist[2:], gsec, today)
    assert "no AAA deals yet" in html_no_aaa


# -------------------------------------------------------------- heat shading
def test_band_shade_in_matrix_and_trend_tables():
    gsec = {"curve": {5: 6.5}, "source": "test"}
    today = datetime.date(2026, 9, 3)
    recs = [
        _dl_rec("N1", "ALPHA FINANCE LIMITED", datetime.date(2026, 2, 5), 8.70, 100, "AA"),
        _dl_rec("N2", "ALPHA FINANCE LIMITED", datetime.date(2026, 5, 5), 8.50, 100, "AA"),
        _dl_rec("N3", "ALPHA FINANCE LIMITED", datetime.date(2026, 8, 5), 8.00, 100, "AA"),
    ]
    hist = rep._debt_list_history({"records": recs}, gsec)
    aa_shade = rep._BAND_SHADE[rep._BANDS[1]]
    assert aa_shade in rep._cohort_matrix_html(hist)
    assert aa_shade in rep._coupon_trend_html(hist, today=today)
    assert aa_shade in rep._spread_trend_html(hist, today=today)


# ------------------------------------------------ issues-feed outage resilience
def test_fetch_new_issuances_degrades_when_newbondissues_fails(monkeypatch):
    """The live run that triggered this: NSDL's newbondissues endpoint hit a
    sustained TLS cert error, and because that call wasn't wrapped, the whole
    function (and therefore the whole report) crashed for 10 days straight --
    losing fy_total/quarters/gsec too, even though those come from other
    calls (gsec from a different host entirely) that still work fine."""
    def fake_get_json(session, url, params=None, timeout=None):
        if "newbondissues" in url:
            raise RuntimeError("SSL: CERTIFICATE_VERIFY_FAILED: unable to get local issuer certificate")
        if "currentissuance" in url:
            return {"issueSize": "123", "noOfIsin": 5}
        if "previousissuance" in url:
            return {}
        if "issuancedashboard" in url:
            return []
        raise AssertionError(f"unexpected url in test: {url}")

    monkeypatch.setattr(fni, "_get_json", fake_get_json)
    monkeypatch.setattr(fni, "_api_prefix", lambda session: "https://fake/api")
    monkeypatch.setattr(fni, "fetch_gsec_curve",
                        lambda session=None, debug=False: {"curve": {10: 6.9}, "source": "test"})

    data = fni.fetch_new_issuances(debug=False)
    assert data["issues"] == []
    assert data["issues_feed_error"] and "CERTIFICATE_VERIFY_FAILED" in data["issues_feed_error"]
    assert data["fy_total"] == {"issueSize": "123", "noOfIsin": 5}  # other NSDL feeds unaffected
    assert data["gsec"] == {"curve": {10: 6.9}, "source": "test"}   # different host, unaffected


def test_build_email_shows_feed_error_banner_not_quiet_day():
    today = datetime.date(2026, 9, 3)
    html = rep.build_email([], {}, [], [], today,
                           issues_feed_error="SSL: CERTIFICATE_VERIFY_FAILED")
    assert "Recent Issues" in html and "feed failed today" in html
    assert "SSL: CERTIFICATE_VERIFY_FAILED" in html
    assert "not a quiet market day" in html
    assert "feed unavailable" in html  # KPI tile also distinguishes outage from a real zero
    assert "issuance feed" not in rep.build_email([], {}, [], [], today).lower()


# ------------------------------------------------------- debt-list fallback
def test_issues_from_debt_list_picks_latest_date_only():
    recs = [
        _dl_rec("OLD1", "OLD ISSUER LIMITED", datetime.date(2026, 12, 5), 8.0, 100, "AA"),
        _dl_rec("NEW1", "NEW ISSUER LIMITED", datetime.date(2026, 12, 8), 7.5, 200, "AAA"),
        _dl_rec("NEW2", "ANOTHER NEW LIMITED", datetime.date(2026, 12, 8), 9.0, 50, "BBB"),
    ]
    out = rep._issues_from_debt_list(recs)
    assert {i["isin"] for i in out} == {"NEW1", "NEW2"}  # only the latest allotment date
    assert all(i["allotment_date"] == datetime.date(2026, 12, 8) for i in out)
    assert any(i["ratings"] == ["CRISIL LIMITED AAA"] for i in out)

    assert rep._issues_from_debt_list([]) == []
    assert rep._issues_from_debt_list(
        [_dl_rec("X", "NO DATE LIMITED", None, 8.0, 100, "AA")]) == []


def test_build_email_feed_error_with_fallback_shows_softer_banner():
    today = datetime.date(2026, 12, 13)
    fallback_issues = [{
        "isin": "F1", "issuer": "FALLBACK FINANCE LIMITED", "issue_size_cr": 300.0,
        "allotment_date": datetime.date(2026, 12, 8), "tenure_years": 3.0,
        "coupon": 9.0, "ratings": ["CRISIL AAA"],
    }]
    html = rep.build_email(fallback_issues, {}, [], [], today,
                           issues_feed_error="SSL: CERTIFICATE_VERIFY_FAILED",
                           fallback_source="NSDL debt-instruments list, as on 08.12.2026")
    assert "most recent issuances on record instead" in html
    assert "NSDL debt-instruments list, as on 08.12.2026" in html
    assert "LIVE FEED DOWN" in html           # header source label flips
    assert "Fallback Finance" in html         # the substitute issue actually renders
    assert "not a quiet market day" not in html  # softer banner, not the harsh empty-state one
