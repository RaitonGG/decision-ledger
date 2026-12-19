"""Project-level permissions and tenant isolation."""
import pytest

from conftest import make_user
from decision_ledger import auth, core


def dec(db, actor, project, text="A decision"):
    return core.create_decision(db, actor, project, text, source={"label": "src"})


def test_role_matrix(db, team):
    owner, member, reviewer, pa = team["owner"], team["member"], team["reviewer"], team["pa"]
    viewer = make_user(db, "viewer@a.test", team["org_a"])
    core.set_project_member(db, owner, pa, viewer.user_id, "viewer")
    d = dec(db, member, pa)  # contributor can create
    with pytest.raises(core.Forbidden):
        dec(db, viewer, pa)
    with pytest.raises(core.Forbidden):
        core.review_decision(db, member, d, True)  # contributor cannot approve
    with pytest.raises(core.Forbidden):
        core.set_archived(db, member, d, True)
    core.review_decision(db, reviewer, d, True)
    with pytest.raises(core.Forbidden):
        core.delete_decision(db, reviewer, d)  # only maintainers delete
    with pytest.raises(core.Forbidden):
        core.update_project_settings(db, reviewer, pa, name="x")
    assert core.get_decision(db, viewer, d)["text"] == "A decision"
    core.delete_decision(db, owner, d)


def test_org_member_without_project_role_sees_nothing(db, team):
    stranger = make_user(db, "stranger@a.test", team["org_a"])
    d = dec(db, team["owner"], team["pa"])
    assert core.list_projects(db, stranger) == []
    with pytest.raises(core.NotFound):
        core.get_project(db, stranger, team["pa"]["slug"])
    with pytest.raises(core.NotFound):
        core.get_decision(db, stranger, d)


def test_only_org_admins_create_projects(db, team):
    with pytest.raises(core.Forbidden):
        core.create_project(db, team["member"], "Nope")


def test_tenant_isolation_by_id(db, team):
    a_dec = dec(db, team["owner"], team["pa"], "Org A secret")
    out = team["outsider"]
    for fn in (lambda: core.get_decision(db, out, a_dec),
               lambda: core.edit_decision(db, out, a_dec, text="pwned"),
               lambda: core.review_decision(db, out, a_dec, True),
               lambda: core.set_archived(db, out, a_dec, True),
               lambda: core.delete_decision(db, out, a_dec),
               lambda: core.get_project(db, out, team["pa"]["id"]),
               lambda: core.get_project(db, out, team["pa"]["slug"])):
        with pytest.raises(core.NotFound):
            fn()
    src = db.execute("SELECT id FROM decision_sources WHERE decision_id=?", (a_dec,)).fetchone()["id"]
    with pytest.raises(core.NotFound):
        core.verify_source(db, out, src)
    # Passing another tenant's project row directly is still refused.
    with pytest.raises(core.NotFound):
        core.list_decisions(db, out, team["pa"])
    with pytest.raises(core.NotFound):
        core.context_payload(db, out, team["pa"])
    assert db.execute("SELECT text,status FROM decisions WHERE id=?", (a_dec,)).fetchone()["text"] == "Org A secret"
    assert all(p["org_id"] == team["org_b"] for p in core.list_projects(db, out))


def test_api_tokens_scope_and_revocation(db, team):
    owner, pa = team["owner"], team["pa"]
    raw = core.create_api_token(db, owner, "hook", "read", pa)
    actor, tok = core.actor_from_token(db, raw)
    assert actor.org_id == team["org_a"] and tok["project_id"] == pa["id"] and tok["scope"] == "read"
    stored = db.execute("SELECT token_hash FROM api_tokens").fetchone()["token_hash"]
    assert raw not in stored  # only a hash is kept
    core.revoke_api_token(db, owner, tok["id"])
    with pytest.raises(core.Forbidden):
        core.actor_from_token(db, raw)
    with pytest.raises(core.NotFound):
        core.revoke_api_token(db, team["outsider"], tok["id"])


def test_removed_member_loses_token_and_access(db, team):
    raw = core.create_api_token(db, team["member"], "mine", "write", team["pa"])
    auth.set_org_role(db, team["owner"], team["member"].user_id, None)
    with pytest.raises(core.Forbidden):
        core.actor_from_token(db, raw)
    with pytest.raises(core.Forbidden):
        core.actor_for(db, team["member"].user_id, team["org_a"])


def test_owner_rules(db, team):
    owner = team["owner"]
    admin = make_user(db, "admin@a.test", team["org_a"], role="admin")
    with pytest.raises(core.Forbidden):
        auth.set_org_role(db, admin, owner.user_id, "member")  # admins cannot change owners
    with pytest.raises(core.Forbidden):
        auth.set_org_role(db, admin, team["member"].user_id, "owner")
    with pytest.raises(core.Invalid):
        auth.set_org_role(db, owner, owner.user_id, "member")  # last owner stays
    second = make_user(db, "owner2@a.test", team["org_a"], role="owner")
    auth.set_org_role(db, second, owner.user_id, "member")
    assert db.execute("SELECT role FROM memberships WHERE user_id=?", (owner.user_id,)).fetchone()["role"] == "member"


def test_invites(db, team):
    owner, member = team["owner"], team["member"]
    with pytest.raises(core.Forbidden):
        auth.create_invite(db, member, "member")
    raw = auth.create_invite(db, owner, "member", "new@a.test")
    uid = make_user(db, "wrong@a.test")
    with pytest.raises(core.Forbidden):
        auth.accept_invite(db, raw, uid)
    uid2 = make_user(db, "new@a.test")
    assert auth.accept_invite(db, raw, uid2) == team["org_a"]
    with pytest.raises(core.NotFound):
        auth.accept_invite(db, raw, uid2)  # single use
    db.execute("UPDATE invites SET expires_at=0")
    raw2 = auth.create_invite(db, owner, "member")
    db.execute("UPDATE invites SET expires_at=0")
    with pytest.raises(core.NotFound):
        auth.get_invite(db, raw2)


def test_passwords_hashed_and_checked(db):
    h = auth.hash_password("correct horse battery")
    assert h.startswith("scrypt$") and "correct" not in h
    assert auth.check_password("correct horse battery", h)
    assert not auth.check_password("wrong password!", h)
    assert not auth.check_password("x", None)
    with pytest.raises(core.Invalid):
        auth.hash_password("short")


def test_account_deletion_rules(db, team):
    with pytest.raises(core.Invalid):
        auth.delete_account(db, team["owner"].user_id)  # sole owner of an org with other members
    solo = team["outsider"]
    auth.delete_account(db, solo.user_id)
    assert db.execute("SELECT count(*) FROM orgs WHERE id=?", (team["org_b"],)).fetchone()[0] == 0
    assert db.execute("SELECT count(*) FROM projects WHERE id=?", (team["pb"]["id"],)).fetchone()[0] == 0


def test_org_export_and_delete(db, team):
    dec(db, team["owner"], team["pa"], "exported")
    with pytest.raises(core.Forbidden):
        core.export_org(db, team["member"])
    data = core.export_org(db, team["owner"])
    assert data["projects"][0]["decisions"][0]["text"] == "exported"
    assert all(p["org_id"] == team["org_a"] for p in data["projects"])
    with pytest.raises(core.Forbidden):
        core.delete_org(db, team["member"])
    core.delete_org(db, team["owner"])
    assert db.execute("SELECT count(*) FROM decisions WHERE org_id=?", (team["org_a"],)).fetchone()[0] == 0
    assert db.execute("SELECT count(*) FROM projects WHERE org_id=?", (team["org_b"],)).fetchone()[0] == 1


def test_throttle():
    t = auth.Throttle(limit=3, window=60)
    for _ in range(3):
        assert not t.blocked("ip:1")
        t.hit("ip:1")
    assert t.blocked("ip:1") and not t.blocked("ip:2")
