import uuid


async def test_create_project_returns_201_with_a_default_title(logged_in):
    response = await logged_in.post("/projects", json={})
    assert response.status_code == 201
    body = response.json()
    assert body["title"] == "Untitled Project"
    assert body["stage"] == "story"
    assert body["status"] == "draft"


async def test_create_project_accepts_a_title(logged_in):
    response = await logged_in.post("/projects", json={"title": "The Lighthouse"})
    assert response.status_code == 201
    assert response.json()["title"] == "The Lighthouse"


async def test_create_project_requires_authentication(client):
    response = await client.post("/projects", json={})
    assert response.status_code == 401


async def test_a_whitespace_only_title_is_rejected(logged_in):
    response = await logged_in.post("/projects", json={"title": "   "})
    assert response.status_code == 422


async def test_a_title_is_stored_stripped(logged_in):
    response = await logged_in.post("/projects", json={"title": "  My Film  "})
    assert response.json()["title"] == "My Film"


async def test_list_projects_returns_newest_first(logged_in):
    await logged_in.post("/projects", json={"title": "First"})
    await logged_in.post("/projects", json={"title": "Second"})

    response = await logged_in.get("/projects")
    assert response.status_code == 200
    assert [m["title"] for m in response.json()] == ["Second", "First"]


async def test_list_projects_requires_authentication(client):
    assert (await client.get("/projects")).status_code == 401


async def test_get_project_includes_the_story(logged_in, db):
    created = (await logged_in.post("/projects", json={"title": "With Story"})).json()

    # Expire the identity map so this GET reloads from Postgres instead of
    # returning the same in-memory objects the POST created — see
    # test_soft_delete_does_not_remove_the_row for why that distinction
    # matters with expire_on_commit=False and a shared test session.
    db.expire_all()
    response = await logged_in.get(f"/projects/{created['id']}")
    assert response.status_code == 200
    body = response.json()
    assert body["title"] == "With Story"
    assert body["story"]["text"] == ""
    assert len(body["story"]["content_hash"]) == 64


async def test_get_project_returns_404_for_an_unknown_id(logged_in):
    response = await logged_in.get(f"/projects/{uuid.uuid4()}")
    assert response.status_code == 404


async def test_get_project_returns_404_for_another_users_project(client):
    """404 rather than 403 — the response must not confirm that the Project
    exists at all."""
    alice_signup = await client.post(
        "/auth/signup", json={"email": "alice@example.com", "password": "hunter2hunter2"}
    )
    assert alice_signup.status_code == 201, alice_signup.text
    alice_login = await client.post(
        "/auth/login", json={"email": "alice@example.com", "password": "hunter2hunter2"}
    )
    assert alice_login.status_code == 200, alice_login.text

    created = await client.post("/projects", json={"title": "Alice's"})
    assert created.status_code == 201, created.text
    project_id = created.json()["id"]

    logout = await client.post("/auth/logout")
    assert logout.status_code == 204, logout.text

    bob_signup = await client.post(
        "/auth/signup", json={"email": "bob@example.com", "password": "hunter2hunter2"}
    )
    assert bob_signup.status_code == 201, bob_signup.text
    bob_login = await client.post(
        "/auth/login", json={"email": "bob@example.com", "password": "hunter2hunter2"}
    )
    assert bob_login.status_code == 200, bob_login.text

    response = await client.get(f"/projects/{project_id}")
    assert response.status_code == 404


async def test_rename_project(logged_in):
    created = (await logged_in.post("/projects", json={"title": "Old"})).json()

    response = await logged_in.patch(f"/projects/{created['id']}", json={"title": "New"})
    assert response.status_code == 200
    assert response.json()["title"] == "New"


async def test_rename_rejects_an_empty_title(logged_in):
    created = (await logged_in.post("/projects", json={"title": "Old"})).json()
    response = await logged_in.patch(f"/projects/{created['id']}", json={"title": ""})
    assert response.status_code == 422


async def test_delete_project_removes_it_from_the_list(logged_in):
    created = (await logged_in.post("/projects", json={"title": "Doomed"})).json()

    assert (await logged_in.delete(f"/projects/{created['id']}")).status_code == 204
    assert (await logged_in.get("/projects")).json() == []
    assert (await logged_in.get(f"/projects/{created['id']}")).status_code == 404


async def test_delete_project_returns_404_for_an_unknown_id(logged_in):
    assert (await logged_in.delete(f"/projects/{uuid.uuid4()}")).status_code == 404


async def test_save_story_persists_the_text(logged_in, db):
    created = (await logged_in.post("/projects", json={"title": "Writing"})).json()

    save = await logged_in.put(
        f"/projects/{created['id']}/story", json={"text": "It was a dark and stormy night."}
    )
    assert save.status_code == 200
    assert save.json()["text"] == "It was a dark and stormy night."

    # Without this, expire_on_commit=False means the GET below returns the
    # same in-memory Story object the PUT already mutated, so this would
    # pass even if the write never reached Postgres.
    db.expire_all()
    reloaded = await logged_in.get(f"/projects/{created['id']}")
    assert reloaded.json()["story"]["text"] == "It was a dark and stormy night."


async def test_save_story_changes_the_content_hash(logged_in):
    created = (await logged_in.post("/projects", json={"title": "Hashing"})).json()

    first = (await logged_in.put(f"/projects/{created['id']}/story", json={"text": "one"})).json()
    second = (await logged_in.put(f"/projects/{created['id']}/story", json={"text": "two"})).json()

    assert first["content_hash"] != second["content_hash"]


async def test_save_story_accepts_an_empty_string(logged_in):
    """Clearing the editor is a legitimate save, not a validation error."""
    created = (await logged_in.post("/projects", json={"title": "Emptying"})).json()
    await logged_in.put(f"/projects/{created['id']}/story", json={"text": "something"})

    response = await logged_in.put(f"/projects/{created['id']}/story", json={"text": ""})
    assert response.status_code == 200
    assert response.json()["text"] == ""


async def test_delete_project_returns_404_for_another_users_project(client):
    alice_signup = await client.post(
        "/auth/signup", json={"email": "alice7@example.com", "password": "hunter2hunter2"}
    )
    assert alice_signup.status_code == 201, alice_signup.text
    alice_login = await client.post(
        "/auth/login", json={"email": "alice7@example.com", "password": "hunter2hunter2"}
    )
    assert alice_login.status_code == 200, alice_login.text

    created = await client.post("/projects", json={"title": "Alice's"})
    assert created.status_code == 201, created.text
    project_id = created.json()["id"]

    logout = await client.post("/auth/logout")
    assert logout.status_code == 204, logout.text

    bob_signup = await client.post(
        "/auth/signup", json={"email": "bob7@example.com", "password": "hunter2hunter2"}
    )
    assert bob_signup.status_code == 201, bob_signup.text
    bob_login = await client.post(
        "/auth/login", json={"email": "bob7@example.com", "password": "hunter2hunter2"}
    )
    assert bob_login.status_code == 200, bob_login.text

    response = await client.delete(f"/projects/{project_id}")
    assert response.status_code == 404


async def test_save_story_returns_404_for_another_users_project(client):
    alice_signup = await client.post(
        "/auth/signup", json={"email": "alice5@example.com", "password": "hunter2hunter2"}
    )
    assert alice_signup.status_code == 201, alice_signup.text
    alice_login = await client.post(
        "/auth/login", json={"email": "alice5@example.com", "password": "hunter2hunter2"}
    )
    assert alice_login.status_code == 200, alice_login.text

    created = await client.post("/projects", json={"title": "Alice's"})
    assert created.status_code == 201, created.text
    project_id = created.json()["id"]

    logout = await client.post("/auth/logout")
    assert logout.status_code == 204, logout.text

    bob_signup = await client.post(
        "/auth/signup", json={"email": "bob5@example.com", "password": "hunter2hunter2"}
    )
    assert bob_signup.status_code == 201, bob_signup.text
    bob_login = await client.post(
        "/auth/login", json={"email": "bob5@example.com", "password": "hunter2hunter2"}
    )
    assert bob_login.status_code == 200, bob_login.text

    response = await client.put(f"/projects/{project_id}/story", json={"text": "intruder"})
    assert response.status_code == 404
