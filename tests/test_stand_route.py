"""`stand.on_unknown`: where a lease the stand cannot confirm is routed. `owner` opens an owner item of the run with
the lease evidence and closes it when the stand confirms the release."""
from singlepane.core import stand_route
from singlepane.core.items import Store
from singlepane.settings.config import Project
from singlepane.settings.workflow import build

LEASE = {"idempotency_key": "harness:run-1:before:" + "a" * 40 + ":0", "state": "unconfirmed", "lease_id": "s-1",
         "head": "a" * 40, "release": "unconfirmed"}
RUN = {"id": "run-1", "ref": "T-1", "title": "Check"}


def route_of(tmp_path, on_unknown="owner"):
    project = Project(name="p", repo="/r", key="acme", workflow=build({}, {"stand": {"on_unknown": on_unknown}}, "p"))
    return stand_route.route_for(project, tmp_path, RUN)


def test_the_owner_target_opens_one_item_of_the_run_with_the_lease_evidence(tmp_path):
    route = route_of(tmp_path)
    route.open(LEASE, "release", "lease s-1, key k, head aaaaaaaaa, state unconfirmed")
    route.open(LEASE, "release", "lease s-1, key k, head aaaaaaaaa, state unconfirmed")      # the same lease: one item
    (item,) = Store(tmp_path).read("run:run-1")["items"]
    assert (item["status"], item["source"], item["id"]) == ("open", "stand", f"stand:{LEASE['idempotency_key']}")
    assert "lease s-1" in item["text"] and "T-1" in item["text"]


def test_a_status_the_stand_cannot_tell_has_its_own_text(tmp_path):
    route = route_of(tmp_path)
    route.open(LEASE, "status", "lease s-1")
    route.open({**LEASE, "idempotency_key": "other"}, "release", "lease s-2")
    first, second = Store(tmp_path).read("run:run-1")["items"]
    assert first["text"] != second["text"]


def test_the_item_closes_with_the_stands_confirmation(tmp_path):
    route = route_of(tmp_path)
    route.open(LEASE, "release", "lease s-1")
    route.close(LEASE, "lease s-1, state released")
    (item,) = Store(tmp_path).read("run:run-1")["items"]
    assert (item["status"], item["by"]) == ("done", "action:stand")
    assert "s-1" in item["evidence"]
    route.close(LEASE, "again")             # a closed item stays as it is


def test_closing_without_an_item_is_a_no_op(tmp_path):
    route_of(tmp_path).close(LEASE, "lease s-1")

