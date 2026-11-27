"""Meta uploader with a fake HTTP session; never calls the real Graph API."""
import json

import pytest

import meta_upload as mu

CSV = """name,type,bubble,radius_km,cluster_id
Set A,inclusion,"(51.500000, -0.150000) +1km",1,a
Set A,exclusion,"(51.510000, -0.150000) +1km",1,a
Set B,inclusion,"(52.200000, 0.120000) +3km",3,b
"""


class FakeResponse:
    def __init__(self, status, body):
        self.status_code, self._body, self.text = status, body, json.dumps(body)

    def json(self):
        return self._body


class FakeSession:
    def __init__(self, fail_names=()):
        self.calls, self.fail_names, self.count = [], set(fail_names), 0

    def post(self, url, data, timeout):
        self.calls.append(("POST", url, data))
        self.count += 1
        if url.endswith("/adsets") and data["name"] in self.fail_names:
            return FakeResponse(400, {"error": {"message": "Invalid parameter", "code": 100}})
        return FakeResponse(200, {"id": str(self.count)})

    def get(self, url, params, timeout):
        self.calls.append(("GET", url, params))
        return FakeResponse(200, {"data": [{"estimate_mau_lower_bound": 1200,
                                            "estimate_mau_upper_bound": 1500}]})


@pytest.fixture
def bubbles(tmp_path):
    path = tmp_path / "bubbles.csv"
    path.write_text(CSV)
    return path


def args_for(bubbles, tmp_path, *extra):
    return mu.parse_args(["--file", str(bubbles), "--out-dir", str(tmp_path / "out"), *extra])


def factory_for(session):
    return lambda token, account, version: mu.GraphClient(token, account, version, session=session)


def test_targeting_spec_matches_meta_shape():
    spec = mu.build_targeting([(51.5, -0.15, 1.0)], [(51.51, -0.15, 1.0)])
    assert spec["geo_locations"]["custom_locations"] == [
        {"latitude": 51.5, "longitude": -0.15, "radius": 1.0, "distance_unit": "kilometer"}]
    assert spec["geo_locations"]["location_types"] == ["home", "recent"]
    assert "location_types" not in spec["excluded_geo_locations"]
    assert spec["targeting_automation"] == {"advantage_audience": 0}


def test_parse_validates_limits(tmp_path):
    rows = "\n".join('X,inclusion,"(51.5, -0.1) +1km",1,a' for _ in range(201))
    path = tmp_path / "big.csv"
    path.write_text("name,type,bubble,radius_km,cluster_id\n" + rows)
    with pytest.raises(ValueError, match="200-location"):
        mu.parse_bubbles(path)
    path.write_text('name,type,bubble\nX,inclusion,"(51.5, -0.1) +0.5km"\n')
    with pytest.raises(ValueError, match="1-80 km"):
        mu.parse_bubbles(path)


def test_dry_run_writes_payloads_and_calls_nothing(bubbles, tmp_path):
    session = FakeSession()
    args = args_for(bubbles, tmp_path, "--prefix", "T: ")
    result = mu.run(args, client_factory=factory_for(session))
    assert session.calls == []
    assert set(result["ad_sets"]) == {"Set A", "Set B"}
    payload = json.loads((tmp_path / "out" / "adsets" / "set-a.json").read_text())
    assert payload["status"] == "PAUSED" and payload["name"] == "T: Set A"
    assert result["campaign"]["special_ad_categories"] == []


def test_restricted_categories_are_refused(bubbles, tmp_path):
    args = args_for(bubbles, tmp_path, "--special-ad-category", "HOUSING")
    with pytest.raises(ValueError, match="15-mile"):
        mu.run(args)


def test_execute_creates_paused_objects_and_resumes(bubbles, tmp_path, monkeypatch):
    monkeypatch.setenv("META_ACCESS_TOKEN", "secret-token")
    monkeypatch.setenv("META_AD_ACCOUNT_ID", "123")
    session = FakeSession(fail_names={"Set B"})
    args = args_for(bubbles, tmp_path, "--execute")
    with pytest.raises(mu.MetaApiError, match="--campaign-id 1"):
        mu.run(args, client_factory=factory_for(session))
    method, url, data = session.calls[0]
    assert url.endswith("/act_123/campaigns") and data["status"] == "PAUSED"
    assert json.loads(data["special_ad_categories"]) == []
    adset = session.calls[1][2]
    assert json.loads(adset["targeting"])["excluded_geo_locations"]["custom_locations"]
    manifest = json.loads((tmp_path / "out" / "uploads.json").read_text())
    assert [m.get("ad_set_id") for m in manifest] == ["2", None]
    assert "secret-token" not in json.dumps(manifest)

    retry = FakeSession()
    args = args_for(bubbles, tmp_path, "--execute", "--campaign-id", "1")
    mu.run(args, client_factory=factory_for(retry))
    assert [c[2]["name"] for c in retry.calls] == ["Set B"]  # Set A skipped, no new campaign


def test_estimate_records_reach(bubbles, tmp_path, monkeypatch):
    monkeypatch.setenv("META_ACCESS_TOKEN", "t")
    monkeypatch.setenv("META_AD_ACCOUNT_ID", "act_9")
    session = FakeSession()
    mu.run(args_for(bubbles, tmp_path, "--estimate"), client_factory=factory_for(session))
    assert all(c[0] == "GET" and c[1].endswith("/act_9/delivery_estimate") for c in session.calls)
    assert "1200" in (tmp_path / "out" / "estimates.csv").read_text()


def test_cli_errors_exit_cleanly(bubbles, tmp_path):
    with pytest.raises(SystemExit, match="15-mile"):
        mu.main(["--file", str(bubbles), "--out-dir", str(tmp_path), "--special-ad-category", "HOUSING"])
