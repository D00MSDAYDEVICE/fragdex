"""End-to-end test of the web app: login, import, search, detail, export, roles."""
import os
import re
import tempfile
import time

import pytest

_tmp = tempfile.mkdtemp(prefix="fragdex-test-")
os.environ.update(DATA_DIR=_tmp, WATCH_DIR=os.path.join(_tmp, "watch"), TLS_MODE="off",
                  ADMIN_USERNAME="admin", ADMIN_PASSWORD="test-password-123", WATCH_INTERVAL="10",
                  UPDATE_CHECK="0")   # no requests to GitHub from the tests

from fastapi.testclient import TestClient  # noqa: E402

from fragdex import db  # noqa: E402
from fragdex.main import app  # noqa: E402

CHATLOG = (
    "[2026-10-29 19:27:35] Railgun:76561197960287930:203.0.113.45 connected.\n"
    "[2026-10-29 19:30:00] ^1Alt^7Guy:76561198000000001:203.0.113.45 connected.\n"
    "[2026-10-29 19:31:00] Railgun: gg\n"
)


def csrf_of(html):
    return re.search(r'name="csrf" value="([^"]+)"', html).group(1)


def wait_imports(timeout=60):
    end = time.time() + timeout
    while time.time() < end:
        with db.get_db() as conn:
            n = conn.execute("SELECT COUNT(*) FROM imports WHERE status IN ('queued','running')").fetchone()[0]
        if n == 0:
            time.sleep(0.5)  # let the worker recompute linked accounts
            return
        time.sleep(0.2)
    raise AssertionError("imports did not finish")


@pytest.fixture(scope="module")
def client():
    with TestClient(app, base_url="http://testserver") as c:
        yield c


def login(c, user="admin", pw="test-password-123"):
    r = c.get("/login")
    return c.post("/login", data={"csrf": csrf_of(r.text), "username": user, "password": pw, "next": "/"},
                  follow_redirects=False)


def test_requires_login(client):
    r = client.get("/", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/login")


def test_bad_login(client):
    r = login(client, pw="wrong")
    assert r.status_code == 401


def test_csrf_enforced(client):
    r = client.post("/login", data={"csrf": "nope", "username": "admin", "password": "test-password-123"})
    assert r.status_code == 403


def test_full_flow(client):
    assert login(client).status_code == 303
    page = client.get("/import")
    assert page.status_code == 200
    token = csrf_of(page.text)

    files = [("files", ("chat.log", CHATLOG.encode(), "text/plain"))]
    xlsx = os.environ.get("PLAYERS_XLSX", "")
    if xlsx and os.path.exists(xlsx):
        with open(xlsx, "rb") as f:
            files.append(("files", ("Players.xlsx", f.read(), "application/octet-stream")))
    r = client.post("/import", data={"csrf": token}, files=files)
    assert r.status_code == 200
    wait_imports()

    with db.get_db() as conn:
        jobs = [dict(j) for j in conn.execute("SELECT * FROM imports ORDER BY id")]
    assert all(j["status"] == "done" for j in jobs), jobs

    # list + search by name, alias, IP and CIDR
    r = client.get("/?q=railgun")
    assert "76561197960287930" in r.text
    r = client.get("/?q=203.0.113.0/24")
    assert "76561197960287930" in r.text and "76561198000000001" in r.text
    r = client.get("/?q=altguy")
    assert "76561198000000001" in r.text and "qc1" in r.text  # colour-coded name rendered
    r = client.get("/?has_alts=1")
    assert "76561197960287930" in r.text

    # player detail shows linked account
    r = client.get("/player/76561197960287930")
    assert r.status_code == 200
    assert "steamcommunity.com/profiles/76561197960287930" in r.text
    assert "76561198000000001" in r.text  # linked via shared IP

    # notes + tags
    token = csrf_of(r.text)
    client.post("/player/76561197960287930/notes", data={"csrf": token, "notes": "test note"})
    client.post("/player/76561197960287930/tags", data={"csrf": token, "new_tag": "admin"})
    r = client.get("/player/76561197960287930")
    assert "test note" in r.text and ">admin</span>" in r.text

    # manual add with STEAM_X id
    r = client.post("/add", data={"csrf": token, "steam_id": "STEAM_0:1:1", "name": "Manual", "ip": "9.9.9.9"},
                    follow_redirects=False)
    assert r.headers["location"] == "/player/76561197960265731"

    # csv export
    r = client.get("/export.csv?q=railgun")
    assert r.status_code == 200 and "76561197960287930" in r.text and "test note" in r.text

    if os.path.exists(xlsx):
        with db.get_db() as conn:
            n = conn.execute("SELECT COUNT(*) FROM players").fetchone()[0]
        assert n >= 861


def test_fdx_import_and_dedupe(client, tmp_path):
    from fragdex.scanner import run
    from test_importers import _demo_bytes

    demos = tmp_path / "demos"
    demos.mkdir()
    (demos / "match.dm_91").write_bytes(_demo_bytes())
    out = tmp_path / "scan.fdx"
    summary = run([str(demos)], str(out), jobs=1, quiet=True)
    assert summary["players"] == 2

    token = csrf_of(client.get("/import").text)
    client.post("/import", data={"csrf": token}, files=[("files", ("scan.fdx", out.read_bytes(), "application/gzip"))])
    wait_imports()
    with db.get_db() as conn:
        job = dict(conn.execute("SELECT * FROM imports WHERE kind='export' ORDER BY id DESC").fetchone())
        assert job["status"] == "done", job
        assert "1 imported" in job["message"]
        assert conn.execute("SELECT COUNT(*) FROM sightings WHERE source_ref='match.dm_91'").fetchone()[0] == 3

    # the same demo uploaded directly is recognised as already imported
    client.post("/import", data={"csrf": token},
                files=[("files", ("renamed.dm_91", _demo_bytes(), "application/octet-stream"))])
    wait_imports()
    with db.get_db() as conn:
        job = dict(conn.execute("SELECT * FROM imports ORDER BY id DESC").fetchone())
    assert job["status"] == "duplicate" and "Already imported" in job["message"]

    # scanner downloads
    r = client.get("/download/fragdex-scan.py")
    assert r.status_code == 200 and "def main(" in r.text and "from ." not in r.text
    assert "Desktop scanner" in client.get("/import").text


def test_fdx_database_export_roundtrip(client, tmp_path):
    from fragdex.importers.export import read_export

    sid = "76561197960287930"
    r = client.get("/export.fdx")
    assert r.status_code == 200 and r.headers["content-type"] == "application/gzip"
    backup = tmp_path / "backup.fdx"
    backup.write_bytes(r.content)
    entries = list(read_export(str(backup)))
    assert any(e["kind"] == "log" and any(s.ip == "203.0.113.45" for s in e["sightings"]) for e in entries)
    assert {"kind": "player", "steam_id": sid, "notes": "test note", "tags": [("admin", "#e8562a")],
            "discord_id": ""} in entries

    # filters apply to the export too
    only = tmp_path / "only.fdx"
    only.write_bytes(client.get("/export.fdx?q=altguy").content)
    assert {s.steam_id for e in read_export(str(only)) if e["kind"] != "player" for s in e["sightings"]} \
        == {"76561198000000001"}

    with db.get_db() as conn:
        before = conn.execute("SELECT COUNT(*) FROM sightings WHERE steam_id=?", (sid,)).fetchone()[0]
    token = csrf_of(client.get(f"/player/{sid}").text)
    client.post(f"/player/{sid}/delete", data={"csrf": token})
    with db.get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM players WHERE steam_id=?", (sid,)).fetchone()[0] == 0

    client.post("/import", data={"csrf": token}, files=[("files", ("backup.fdx", r.content, "application/gzip"))])
    wait_imports()
    with db.get_db() as conn:
        job = dict(conn.execute("SELECT * FROM imports ORDER BY id DESC").fetchone())
        assert job["status"] == "done" and "notes/tags" in job["message"], job
        assert conn.execute("SELECT COUNT(*) FROM sightings WHERE steam_id=?", (sid,)).fetchone()[0] == before
        p = conn.execute("SELECT * FROM players WHERE steam_id=?", (sid,)).fetchone()
        assert p["notes"] == "test note" and p["last_ip"] == "203.0.113.45"
        assert conn.execute("SELECT COUNT(*) FROM player_tags pt JOIN tags t ON t.id=pt.tag_id "
                            "WHERE pt.steam_id=? AND t.name='admin'", (sid,)).fetchone()[0] == 1


def test_alias_sort_and_steam_status(client):
    r = client.get("/")
    assert 'class="th-toggle"' in r.text and 'aria-pressed="false"' in r.text
    r = client.get("/?sort=aliases&dir=desc")
    assert r.status_code == 200 and 'aria-pressed="true"' in r.text
    s = client.get("/admin/settings/steam.json").json()
    assert s["state"] == "nokey" and s["total"] > 0 and s["done"] + s["pending"] == s["total"]
    assert "data-steam-progress" in client.get("/admin/settings").text


def test_discord_id(client, tmp_path):
    from fragdex.importers.export import read_export

    sid = "76561198000000042"
    r = client.get("/add")
    token = csrf_of(r.text)
    assert 'name="discord_id"' in r.text
    r = client.post("/add", data={"csrf": token, "steam_id": sid, "name": "^2Dc^7Guy",
                                  "discord_id": "<@80351110224678912>"}, follow_redirects=True)
    assert "Record added; Discord ID saved." in r.text
    with db.get_db() as conn:
        assert conn.execute("SELECT discord_id FROM players WHERE steam_id=?", (sid,)).fetchone()[0] \
            == "80351110224678912"
    # column between Steam ID and IP Address, linked to the Discord profile; searchable
    r = client.get("/")
    heads = re.findall(r"<th[^>]*>(?:<a[^>]*>)?([A-Za-z ]+)", r.text)
    assert heads[heads.index("Steam ID") + 1] == "Discord" and heads[heads.index("Discord") + 1] == "IP Address"
    assert "https://discord.com/users/80351110224678912" in r.text
    assert sid in client.get("/?q=80351110224678912").text
    # a Discord ID alone updates an existing player; bad values are refused
    client.post("/add", data={"csrf": token, "steam_id": sid, "discord_id": "@Frost.Bite"})
    r = client.post(f"/player/{sid}/discord", data={"csrf": token, "discord_id": "not valid!"}, follow_redirects=True)
    assert "is not a Discord user ID" in r.text
    with db.get_db() as conn:
        assert conn.execute("SELECT discord_id FROM players WHERE steam_id=?", (sid,)).fetchone()[0] == "frost.bite"
    # exports keep it
    assert "discord_id" in client.get("/export.csv").text.splitlines()[0]
    fdx = tmp_path / "d.fdx"
    fdx.write_bytes(client.get(f"/export.fdx?q={sid}").content)
    assert any(e.get("discord_id") == "frost.bite" for e in read_export(str(fdx)) if e["kind"] == "player")
    client.post(f"/player/{sid}/discord", data={"csrf": token, "discord_id": ""})
    with db.get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM players WHERE discord_id != ''").fetchone()[0] == 0


def test_local_ips_and_cleanup(client):
    token = csrf_of(client.get("/add").text)
    sid, other = "76561198000000043", "76561198000000044"
    r = client.post("/add", data={"csrf": token, "steam_id": sid, "name": "Lh", "ip": "127.0.0.1"},
                    follow_redirects=True)
    assert "is a local address" in r.text
    # new imports never record 127.x / ::1; the name and date are kept
    log = (f"[2026-10-30 10:00:00] Lh:{sid}:127.0.0.1 connected.\n"
           f"[2026-10-30 10:05:00] Other:{other}:127.0.0.1 connected.\n")
    client.post("/import", data={"csrf": token}, files=[("files", ("local.log", log.encode(), "text/plain"))])
    wait_imports()
    with db.get_db() as conn:
        rows = conn.execute("SELECT steam_id, name, ip FROM sightings WHERE steam_id IN (?,?)", (sid, other))
        assert sorted(tuple(r) for r in rows) == [(sid, "Lh", ""), (other, "Other", "")]
        # records imported before the filter existed
        ts = db.now()
        conn.executemany(
            "INSERT INTO sightings(steam_id, name, name_clean, ip, seen_at, source, created_at) VALUES(?,?,?,?,?,?,?)",
            [(sid, "Lh", "lh", "127.0.0.1", "2026-10-30 10:00:00", "log", ts),     # twin of an existing record
             (sid, "Lh", "lh", "127.0.0.1", "2026-10-29 09:00:00", "log", ts),     # keeps its name and date
             (sid, "", "", "::1", "2026-10-28 09:00:00", "log", ts),               # nothing left: deleted
             (other, "Other", "other", "127.0.0.1", "2026-10-29 09:00:00", "log", ts)])
        db.refresh_players(conn, [sid, other])
        db.recompute_alts(conn)
        assert conn.execute("SELECT alt_count FROM players WHERE steam_id=?", (sid,)).fetchone()[0] == 1
    r = client.get("/import")
    assert "Database cleanup" in r.text and "4 records" in r.text and "Sample CSV" in r.text
    r = client.post("/import/cleanup/local-ips", data={"csrf": token}, follow_redirects=True)
    assert "fixed 4 records of 2 players" in r.text and "Clean" in r.text
    with db.get_db() as conn:
        assert db.count_local_ips(conn) == 0
        assert conn.execute("SELECT COUNT(*) FROM sightings WHERE steam_id=?", (sid,)).fetchone()[0] == 2
        p = conn.execute("SELECT last_ip, ip_count, alt_count FROM players WHERE steam_id=?", (sid,)).fetchone()
        assert tuple(p) == ("", 0, 0)
    assert client.post("/import/cleanup/nope", data={"csrf": token}).status_code == 404


def test_discord_links_import_and_usernames(client, monkeypatch):
    import httpx

    from fragdex import discord_users
    from fragdex.importers.common import Sighting

    known, other, unknown = "76561198000000701", "76561198000000702", "76561198000000703"
    id1, id2 = "80351110224670701", "80351110224670702"
    with db.get_db() as conn:
        db.add_sightings(conn, [Sighting(steam_id=known, name="Linked", ip="203.0.113.70"),
                                Sighting(steam_id=other, name="HasOne", ip="203.0.113.71")], "manual")
        db.refresh_players(conn, [known, other])
        conn.execute("UPDATE players SET discord_id='frost.bite' WHERE steam_id=?", (other,))
        before = conn.execute("SELECT COUNT(*) FROM sightings").fetchone()[0]
    token = csrf_of(client.get("/import").text)
    body = f"steamid,discordid,discord_name\n{known},{id1},\n{other},{id2},\n{unknown},{id2},\n"
    client.post("/import", data={"csrf": token}, files=[("files", ("links.csv", body.encode(), "text/csv"))])
    wait_imports()
    with db.get_db() as conn:
        job = conn.execute("SELECT * FROM imports ORDER BY id DESC LIMIT 1").fetchone()
        assert conn.execute("SELECT COUNT(*) FROM sightings").fetchone()[0] == before
        assert conn.execute("SELECT 1 FROM players WHERE steam_id=?", (unknown,)).fetchone() is None
        assert conn.execute("SELECT discord_id FROM players WHERE steam_id=?", (known,)).fetchone()[0] == id1
        assert conn.execute("SELECT discord_id FROM players WHERE steam_id=?", (other,)).fetchone()[0] == "frost.bite"
    assert "1 Discord IDs added" in job["message"] and "1 players already had" in job["message"]
    assert "1 Steam IDs not in the database" in job["message"] and job["players"] == 2 and job["status"] == "done"

    # without a username the ID is shown, and clicking copies it
    assert f'data-copy="{id1}" title="Click to copy"><code>{id1}</code>' in client.get("/?q=Linked").text

    calls = []

    def discord_api(request):
        calls.append(request)
        did = request.url.path.rsplit("/", 1)[1]
        if did == id1:
            return httpx.Response(200, json={"id": did, "username": "railgod", "discriminator": "0"})
        return httpx.Response(404, json={"message": "Unknown User", "code": 10013})

    monkeypatch.setattr(discord_users, "PAUSE", 0)
    monkeypatch.setattr(discord_users, "_client", lambda: httpx.Client(
        transport=httpx.MockTransport(discord_api), headers={"User-Agent": discord_users.USER_AGENT}))
    with db.get_db() as conn:
        ids = discord_users.due(conn)
        assert id1 in ids and "frost.bite" not in ids       # usernames can't be looked up
        discord_users.refresh(conn, "t" * 60, [id1, "80351110224670799"])
        assert conn.execute("SELECT discord_name FROM players WHERE steam_id=?", (known,)).fetchone()[0] == "railgod"
        assert id1 not in discord_users.due(conn)
    assert calls[0].headers["Authorization"] == "Bot " + "t" * 60
    assert calls[0].headers["User-Agent"].startswith("DiscordBot (https://")

    # the list shows the username; hovering shows the ID and clicking copies it; both are searchable
    page = client.get("/?q=railgod").text
    assert ">railgod</span>" in page and f'data-copy="{id1}" title="Discord ID {id1}: click to copy"' in page
    assert client.get(f"/player/{known}").text.count(id1) >= 2

    # a different ID forgets the old username, the same ID keeps it
    token = csrf_of(client.get(f"/player/{known}").text)
    client.post(f"/player/{known}/discord", data={"csrf": token, "discord_id": id1})
    with db.get_db() as conn:
        assert conn.execute("SELECT discord_name FROM players WHERE steam_id=?", (known,)).fetchone()[0] == "railgod"
    client.post(f"/player/{known}/discord", data={"csrf": token, "discord_id": id2})
    with db.get_db() as conn:
        row = conn.execute("SELECT discord_name, discord_checked_at FROM players WHERE steam_id=?", (known,)).fetchone()
    assert row["discord_name"] == "" and row["discord_checked_at"] is None


def test_partial_steam_id_search(client):
    from fragdex.importers.common import Sighting

    ends, middle, other = "76561198000083147", "76561198031470001", "76561198000083200"
    with db.get_db() as conn:
        db.add_sightings(conn, [Sighting(steam_id=s, name=f"PartId{i}", ip="") for i, s in
                                enumerate((ends, middle, other))], "manual")
        db.refresh_players(conn, [ends, middle, other])
    assert login(client).status_code == 303

    def found(q):
        return sorted(set(re.findall(r"<code>(765611980\d{8})</code>", client.get(f"/?q={q}&per=250").text)))

    assert found("3147") == [ends, middle]          # the end or the middle of an ID, not only the start
    assert found("83200") == [other]
    assert found("765611980000832") == [other]      # a prefix still works
    key, _ = _create_key(client)
    assert [p["steam_id"] for p in _api(client, key, "/players?q=83147").json()["players"]] == [ends]


def test_tags_only_filter(client):
    from fragdex.importers.common import Sighting

    one, two, plain = (f"7656119800000082{i}" for i in range(3))
    with db.get_db() as conn:
        db.add_sightings(conn, [Sighting(steam_id=s, name=f"TagOnly{i}", ip="") for i, s in
                                enumerate((one, two, plain))], "manual")
        db.refresh_players(conn, [one, two, plain])
        conn.execute("INSERT OR IGNORE INTO tags(name, color) VALUES('tagonly-a', '#e8562a'), ('tagonly-b', '#2fd47f')")
        conn.execute("INSERT INTO player_tags SELECT ?, id FROM tags WHERE name='tagonly-a'", (one,))
        conn.execute("INSERT INTO player_tags SELECT ?, id FROM tags WHERE name IN ('tagonly-a', 'tagonly-b')", (two,))
    assert login(client).status_code == 303

    def listed(qs):
        return sorted(set(re.findall(r"<code>(7656119800000082\d)</code>", client.get(f"/?q=TagOnly&per=250&{qs}").text)))

    assert listed("") == [one, two, plain]
    assert listed("tagged=1") == [one, two]               # a player with two tags is listed once
    page = client.get("/?q=TagOnly&tagged=1").text
    assert 'name="tagged" value="1" data-autosubmit checked' in page and ">Tags only<" in page
    assert "tagged=1" in re.search(r'href="\?([^"]*sort=discord[^"]*)"', page).group(1)   # sorting keeps it
    key, _ = _create_key(client)
    got = _api(client, key, "/players?q=TagOnly&tagged=1").json()
    assert sorted(p["steam_id"] for p in got["players"]) == [one, two]


def test_discord_sort_and_filter(client):
    from fragdex.importers.common import Sighting

    alpha, bravo, charlie, id_only, none = (f"7656119800000081{i}" for i in range(5))
    with db.get_db() as conn:
        db.add_sightings(conn, [Sighting(steam_id=s, name=f"DcSort{i}", ip="") for i, s in
                                enumerate((alpha, bravo, charlie, id_only, none))], "manual")
        db.refresh_players(conn, [alpha, bravo, charlie, id_only, none])
        for sid, did, name in ((alpha, "80351110224670811", "alpha.sort"), (bravo, "bravo.sort", ""),
                               (charlie, "80351110224670813", "Charlie.Sort"), (id_only, "80351110224670814", "")):
            conn.execute("UPDATE players SET discord_id=?, discord_name=? WHERE steam_id=?", (did, name, sid))

    def order(qs):
        page = client.get(f"/?q=DcSort&per=250&{qs}").text
        return re.findall(r"<code>(7656119800000081\d)</code>", page)

    assert order("sort=discord&dir=asc") == [alpha, bravo, charlie, id_only, none]
    assert order("sort=discord&dir=desc") == [charlie, bravo, alpha, id_only, none]
    assert order("sort=discord&dir=asc&has_discord=1") == [alpha, bravo, charlie, id_only]

    page = client.get("/?q=DcSort&has_discord=1").text
    assert 'name="has_discord" value="1" data-autosubmit checked' in page
    assert "has_discord=1" in re.search(r'href="\?([^"]*sort=discord[^"]*)"', page).group(1)   # the sort link keeps it
    # a first click on the heading sorts A to Z
    assert "dir=asc" in re.search(r'href="\?([^"]*sort=discord[^"]*)"', client.get("/?q=DcSort").text).group(1)


def test_discord_rate_limit_and_bad_token(monkeypatch):
    import httpx

    from fragdex import discord_users

    def run(response):
        monkeypatch.setattr(discord_users, "_client", lambda: httpx.Client(transport=httpx.MockTransport(response)))
        with db.get_db() as conn:
            discord_users.refresh(conn, "t" * 60, ["80351110224670800"])

    with pytest.raises(discord_users.RateLimited) as e:
        run(lambda r: httpx.Response(429, headers={"Retry-After": "65"}, json={"retry_after": 64.5}))
    assert e.value.retry_after == 65
    with pytest.raises(RuntimeError, match="check the Discord bot token") as e:
        run(lambda r: httpx.Response(401, json={"message": "401: Unauthorized"}))
    assert "t" * 20 not in str(e.value)


def test_discord_bot_token_setting(client):
    page = client.get("/admin/settings").text
    assert 'id="discord"' in page and "Add a token to start" in page
    token = csrf_of(page)
    r = client.post("/admin/settings", data={"csrf": token, "action": "discord_token", "discord_bot_token": "short"},
                    follow_redirects=True)
    assert "look like a Discord bot token" in r.text
    secret = "not-a-real-discord-token-" + "x" * 30 + "6789"   # built up so secret scanners don't flag it
    r = client.post("/admin/settings", data={"csrf": token, "action": "discord_token", "discord_bot_token": secret},
                    follow_redirects=True)
    assert "Discord bot token saved." in r.text and secret not in r.text and "…6789" in r.text
    client.post("/admin/settings", data={"csrf": token, "action": "discord_token", "discord_bot_token": ""})
    with db.get_db() as conn:
        assert db.discord_bot_token(conn) == ""


def test_sample_csv_imports_every_column(client, tmp_path):
    from fragdex.importers.spreadsheet import parse_csv

    r = client.get("/download/sample-import.csv")
    assert r.status_code == 200 and r.content.startswith(b"\xef\xbb\xbf")
    assert r.content.decode("utf-8-sig").splitlines()[0] == "Player Name,Steam ID,Discord ID,Aliases,IP Address,Date"
    p = tmp_path / "sample.csv"
    p.write_bytes(r.content)
    out, stats = parse_csv(str(p))
    assert stats["rows"] == 4 and stats["skipped_bad_id"] == stats["skipped_no_id"] == stats["bad_discord"] == 0
    assert len(stats["discord"]) == 2 and {s.steam_id for s in out} == {
        "76561198000000001", "76561198000000003", "76561198000000007", "76561198000000017"}
    assert {s.name for s in out if s.steam_id == "76561198000000017"} == {"Wraith", "wr4ith", "^4wraith^7.cfg"}


def test_discord_column_added_to_old_database(tmp_path, monkeypatch):
    import sqlite3

    from fragdex import config
    path = tmp_path / "old.sqlite3"
    old = sqlite3.connect(path)
    # the players table as released before Discord IDs existed
    create = re.search(r"CREATE TABLE IF NOT EXISTS players\(.*?\);", db.SCHEMA, re.S).group(0)
    old.execute(create.replace("    discord_id TEXT NOT NULL DEFAULT '',\n", "")
                .replace("    discord_name TEXT NOT NULL DEFAULT '',\n", "")
                .replace("    discord_checked_at TEXT,\n", "")
                .replace("    discord_source TEXT NOT NULL DEFAULT '',  -- manual, import or fragq; '' = set before this was recorded\n", "")
                .replace("    discord_status TEXT NOT NULL DEFAULT '',  -- from FragQ: claimed or verified\n", "")
                .replace("    steam_verified INTEGER NOT NULL DEFAULT 0,\n", ""))
    assert "discord_id" not in [r[1] for r in old.execute("PRAGMA table_info(players)")]
    old.execute("INSERT INTO players(steam_id, last_name, notes, created_at, updated_at)"
                " VALUES('76561198000000001', 'Keep', 'my note', 'x', 'y')")
    old.commit()
    old.close()
    monkeypatch.setattr(config, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(config, "UPLOAD_DIR", str(tmp_path / "uploads"))
    monkeypatch.setattr(config, "DB_PATH", str(path))
    db.init_db()
    db.init_db()   # idempotent
    with db.get_db() as conn:
        row = dict(conn.execute("SELECT * FROM players").fetchone())
    assert row["discord_id"] == "" and row["last_name"] == "Keep" and row["notes"] == "my note"
    assert row["discord_name"] == "" and row["discord_checked_at"] is None
    assert row["discord_source"] == row["discord_status"] == "" and row["steam_verified"] == 0


def test_steam_verified_filled_in_for_an_old_database(tmp_path, monkeypatch):
    import sqlite3
    from fragdex import config
    path = tmp_path / "old.sqlite3"
    old = sqlite3.connect(path)
    # tables as released before verified Steam IDs existed
    for table in ("players", "sightings"):
        create = re.search(rf"CREATE TABLE IF NOT EXISTS {table}\(.*?\n\);", db.SCHEMA, re.S).group(0)
        old.execute(re.sub(r"\n    (steam_verified|verified) INTEGER[^\n]*", "", create))
    for sid in ("76561198000000001", "76561198000000002"):
        old.execute("INSERT INTO players(steam_id, created_at, updated_at) VALUES(?, 'x', 'y')", (sid,))
    old.execute("INSERT INTO sightings(steam_id, name, source, created_at) VALUES('76561198000000001', 'A', 'demo', 'x')")
    old.execute("INSERT INTO sightings(steam_id, name, source, created_at) VALUES('76561198000000002', 'B', 'csv', 'x')")
    old.commit()
    old.close()
    monkeypatch.setattr(config, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(config, "UPLOAD_DIR", str(tmp_path / "uploads"))
    monkeypatch.setattr(config, "DB_PATH", str(path))
    db.init_db()
    db.init_db()   # idempotent
    with db.get_db() as conn:
        rows = dict(conn.execute("SELECT steam_id, steam_verified FROM players").fetchall())
    assert rows == {"76561198000000001": 1, "76561198000000002": 0}


def test_steam_errors_never_show_the_key():
    from fragdex import steam

    class Forbidden:
        status_code = 403

    class Client:
        def get(self, url, params):
            return Forbidden()

    with pytest.raises(RuntimeError) as err:
        steam._get(Client(), "ISteamUser/GetPlayerSummaries/v2/", {"key": "s3cr3tkey", "steamids": "1"})
    assert "s3cr3tkey" not in str(err.value) and "HTTP 403" in str(err.value)


# ---------------------------------------------------------------- API

def _key_settings(**over):
    form = {"name": "bot", "rate_limit": "120", "expires_at": "", "allowed_ips": ""}
    form.update(over)
    return form


def _create_key(client, **over):
    page = client.get("/admin/settings")
    r = client.post("/admin/api-keys", data={"csrf": csrf_of(page.text), **_key_settings(**over)})
    assert r.status_code == 200
    key = max(re.findall(r"fdx_[A-Za-z0-9_-]+", r.text), key=len)
    with db.get_db() as conn:
        kid = conn.execute("SELECT id FROM api_keys WHERE key_hash=?", (apikeys_hash(key),)).fetchone()[0]
    return key, kid


def apikeys_hash(key):
    from fragdex import apikeys
    return apikeys.hash_key(key)


def _edit_key(client, kid, **over):
    page = client.get("/admin/settings")
    r = client.post(f"/admin/api-keys/{kid}", data={"csrf": csrf_of(page.text), **_key_settings(**over)})
    assert r.status_code == 200 and "Saved the settings" in r.text


def _api(client, key, path, method="GET", **kw):
    return client.request(method, "/api/v1" + path, headers={"Authorization": f"Bearer {key}"}, **kw)


def test_api_keys_and_permissions(client):
    assert login(client).status_code == 303
    page = client.get("/admin/settings")
    assert "Base URL" in page.text and "http://testserver/api/v1" in page.text
    key, kid = _create_key(client, name="Discord bot")
    with db.get_db() as conn:
        row = dict(conn.execute("SELECT * FROM api_keys WHERE id=?", (kid,)).fetchone())
    assert key not in str(row.values()) and row["key_hash"] == apikeys_hash(key)
    assert key not in client.get("/admin/settings").text      # shown once only

    assert client.get("/api/v1/status").status_code == 401
    assert _api(client, "fdx_wrong", "/status").status_code == 401
    r = client.get("/api/v1/status", headers={"X-API-Key": key})
    assert r.status_code == 200 and r.json()["key"] == {"name": "Discord bot", "ips": False, "notes": False, "write": False,
                                                        "game_server": False, "rate_limit": 120, "expires": None}
    assert r.headers["x-ratelimit-limit"] == "120"

    # read-only key: no writes, no IP addresses anywhere, IP search doesn't match
    rec = {"records": [{"steam_id": "76561198000000555", "name": "^2Api^7Guy", "ip": "192.0.2.55"}]}
    assert _api(client, key, "/records", "POST", json=rec).status_code == 403
    _edit_key(client, kid, name="Discord bot", can_write="1")
    r = _api(client, key, "/records", "POST", json={"server": "^1CA ^7#1", "records": rec["records"] + [
        {"steam_id": "76561198000000555", "name": "Local", "ip": "127.0.0.1", "seen_at": "2026-10-30 10:00:00"},
        {"steam_id": "nope", "name": "x"}, {"steam_id": "76561198000000555"}]})
    assert r.status_code == 200
    assert r.json() == {"added": 2, "skipped": 0, "players": 1, "rejected": [
        {"index": 2, "error": "invalid steam_id"}, {"index": 3, "error": "needs a name or an ip"}]}
    with db.get_db() as conn:
        rows = conn.execute("SELECT name, ip, source, server FROM sightings WHERE steam_id='76561198000000555'"
                            " ORDER BY name").fetchall()
    assert [tuple(r) for r in rows] == [("Local", "", "api", "CA #1"), ("^2Api^7Guy", "192.0.2.55", "api", "CA #1")]

    p = _api(client, key, "/players/76561198000000555").json()
    assert p["name"] == "ApiGuy" and "ips" not in p and "last_ip" not in p and "notes" not in p
    assert _api(client, key, "/players?q=192.0.2.55").json()["total"] == 0
    assert _api(client, key, "/ips/192.0.2.55").status_code == 403

    _edit_key(client, kid, name="Discord bot", can_write="1", can_ips="1")
    p = _api(client, key, "/players/76561198000000555").json()
    assert p["last_ip"] == "192.0.2.55" and p["ips"][0]["ip"] == "192.0.2.55"
    assert _api(client, key, "/players?q=192.0.2.55").json()["players"][0]["steam_id"] == "76561198000000555"
    r = _api(client, key, "/ips/192.0.2.0/24").json()
    assert r["query"] == "192.0.2.0/24" and r["players"][0]["ips"] == ["192.0.2.55"]

    # lookup: known / unknown / invalid, linked accounts with their tags
    with db.get_db() as conn:
        conn.execute("UPDATE players SET discord_id='80351110224678912' WHERE steam_id='76561198000000555'")
    r = _api(client, key, "/players/lookup", "POST",
             json={"steam_ids": ["76561198000000555", "[U:1:123456789]", "bad"]}).json()
    assert [p["known"] for p in r["players"]] == [True, False] and r["invalid"] == ["bad"]
    assert r["players"][0]["discord_id"] == "80351110224678912"
    assert _api(client, key, "/discord/<@80351110224678912>").json()["players"][0]["steam_id"] == "76561198000000555"
    linked = _api(client, key, "/players/76561197960287930/linked").json()["linked"]
    assert linked and all("shared_ips" in a for a in linked)
    assert _api(client, key, "/players/76561198999999999").status_code == 404
    assert _api(client, key, "/players?bans=nonsense").status_code == 400

    # usage reaches the Settings page
    page = client.get("/admin/settings").text
    assert "Discord bot" in page and "Never" not in page.split("Discord bot", 1)[1].split("Last used", 1)[1][:80]


def test_api_discord_lookup(client):
    from fragdex.importers.common import Sighting

    looked_up, old_style, sheet, typed = (f"7656119800000092{i}" for i in range(4))
    sids = [looked_up, old_style, sheet, typed]
    with db.get_db() as conn:
        db.add_sightings(conn, [Sighting(steam_id=s, name=f"ApiDc{i}", ip="") for i, s in enumerate(sids)], "manual")
        db.refresh_players(conn, sids)
        for sid, did, name in ((looked_up, "80351110224670921", "apigod"), (old_style, "80351110224670922", "Old.Style#1234"),
                               (sheet, "80351110224670923", "Mixed.Case"), (typed, "typed.username", "")):
            conn.execute("UPDATE players SET discord_id=?, discord_name=? WHERE steam_id=?", (did, name, sid))
    assert login(client).status_code == 303
    key, _ = _create_key(client, name="Discord lookup")

    def lookup(q):
        return _api(client, key, f"/discord/{q}").json()

    r = lookup("80351110224670921")
    assert r["query"] == r["discord_id"] == "80351110224670921"
    assert (r["players"][0]["discord_id"], r["players"][0]["discord_name"]) == ("80351110224670921", "apigod")

    # a username search doesn't report the username as an ID; the player still has both
    r = lookup("ApiGod")
    assert r["query"] == "apigod" and r["discord_id"] is None
    assert (r["players"][0]["discord_id"], r["players"][0]["discord_name"]) == ("80351110224670921", "apigod")

    # usernames match whatever their case
    for q, sid in (("old.style%231234", old_style), ("OLD.STYLE%231234", old_style), ("Old.Style%231234", old_style),
                   ("mixed.case", sheet), ("Mixed.Case", sheet), ("TYPED.username", typed)):
        assert [p["steam_id"] for p in lookup(q)["players"]] == [sid], q
    p = lookup("typed.username")["players"][0]
    assert p["discord_id"] == "typed.username" and p["discord_name"] is None


def test_api_logs_route(client):
    assert login(client).status_code == 303
    game, _ = _create_key(client, name="Log sender", can_write="1", game_server="1")
    plain, _ = _create_key(client, name="Plain writer", can_write="1")
    reader, _ = _create_key(client, name="Reader")
    sid, fake = "76561198000000890", "76561198000000891"
    line = f"[2026-03-01 12:00:00] LogRoute:{sid}:203.0.113.8 connected."
    body = {"server": "^1CA ^7#2", "lines": [line]}
    assert _api(client, reader, "/logs", "POST", json=body).status_code == 403
    assert "Game server" in _api(client, plain, "/logs", "POST", json=body).json()["error"]
    assert _api(client, game, "/logs", "POST", json={"lines": []}).status_code == 400
    assert _api(client, game, "/logs", "POST", json={"lines": [1]}).status_code == 400
    assert _api(client, game, "/logs", "POST", json={"lines": ["x"] * 5001}).status_code == 400

    forged = f"[2026-03-01 12:00:01] <Bob:{sid}> x:{fake}:198.51.100.9 connected."
    undated = f"LogRoute:{sid}:203.0.113.9 connected."
    r = _api(client, game, "/logs", "POST", json={**body, "lines": [line, forged, undated, "junk"]}).json()
    assert r == {"lines": 4, "added": 1, "skipped": 0, "ignored": 3, "players": 1}
    assert _api(client, game, "/logs", "POST", json=body).json()["added"] == 0
    with db.get_db() as conn:
        row = conn.execute("SELECT source, source_ref, server, verified FROM sightings WHERE steam_id=?", (sid,)).fetchone()
        assert tuple(row) == ("log", "qlsm: CA #2", "CA #2", 1)
        assert conn.execute("SELECT COUNT(*) FROM players WHERE steam_id=?", (fake,)).fetchone()[0] == 0


def test_verified_steam_ids(client, tmp_path):
    from fragdex.importers.common import Sighting
    from fragdex.importers.export import ExportWriter, read_export

    demo, log, sheet, manual, plugin, script = (f"7656119800000093{i}" for i in range(6))
    with db.get_db() as conn, db.transaction(conn):
        for sid, source in ((demo, "demo"), (log, "log"), (sheet, "csv"), (manual, "manual")):
            db.add_sightings(conn, [Sighting(steam_id=sid, name=f"VerTest{source}")], source)
        db.refresh_players(conn, [demo, log, sheet, manual])

    def verified():
        with db.get_db() as conn:
            return {r[0] for r in conn.execute(
                "SELECT steam_id FROM players WHERE steam_id LIKE '7656119800000093%' AND steam_verified=1")}

    assert verified() == {demo, log}

    # records from a game server's key count; another key with Add records can't vouch for a Steam ID
    assert login(client).status_code == 303
    game, game_id = _create_key(client, name="CA 1", can_write="1")
    other, _ = _create_key(client, name="Script", can_write="1")
    body = lambda sid: {"records": [{"steam_id": sid, "name": "VerTestapi"}]}
    assert _api(client, game, "/records", "POST", json=body(plugin)).json()["added"] == 1
    assert _api(client, other, "/records", "POST", json=body(script)).json()["added"] == 1
    assert verified() == {demo, log}
    _edit_key(client, game_id, name="CA 1", can_write="1", game_server="1")      # earlier records count too
    assert verified() == {demo, log, plugin}
    page = client.get("/admin/settings").text
    assert 'name="game_server" value="1"  checked' in page or 'name="game_server" value="1" checked' in page
    _edit_key(client, game_id, name="CA 1", can_write="1")
    assert verified() == {demo, log}
    _edit_key(client, game_id, name="CA 1", can_write="1", game_server="1")
    assert verified() == {demo, log, plugin}

    # shown, filtered and in the API
    page = client.get("/?q=VerTest&verified=1&per=250").text
    assert demo in page and plugin in page and sheet not in page and script not in page
    assert 'name="verified" value="1" data-autosubmit checked' in page and "verified-mark" in page
    assert "Verified Steam ID" in client.get(f"/player/{demo}").text
    assert "Verified Steam ID" not in client.get(f"/player/{sheet}").text.replace('>Verified Steam ID</label>', '')
    r = _api(client, other, "/players?q=VerTest&verified=1").json()
    assert r["total"] == 3 and all(p["steam_verified"] for p in r["players"])
    assert _api(client, other, f"/players/{sheet}").json()["steam_verified"] is False

    # a .fdx keeps the status of a game server's records, and nobody else's
    from fragdex import worker
    export = tmp_path / "restore.fdx"
    export.write_bytes(client.get("/export.fdx?q=VerTest").content)
    groups = {e["file"]: e["verified"] for e in read_export(str(export)) if e["kind"] == "api"}
    assert groups == {"api: CA 1": True, "api: Script": False}
    with db.get_db() as conn:
        conn.execute("DELETE FROM players WHERE steam_id IN (?, ?)", (plugin, script))
        assert verified() == {demo, log}
        worker.process_export(conn, {"stored_path": str(export), "id": None, "origin": "watch"})
    assert verified() == {demo, log, plugin}
    with db.get_db() as conn:
        assert {r[0] for r in conn.execute("SELECT DISTINCT source FROM sightings WHERE steam_id=?", (plugin,))} == {"api"}

    # only what a .fdx says is a demo or log counts; other sources keep their type when read back
    path = tmp_path / "kinds.fdx"
    w = ExportWriter(str(path), "test", "2026-01-01", version=2)
    row = [[demo, "A", "", "2026-01-01 00:00:00"]]
    w.add_rows("a.dm_91", "demo", "", 0, row)
    w._write({"file": "no-type", "s": row})
    w.add_rows("x", "api", "", 0, row)
    w._write({"file": "only-api-can-claim-this", "kind": "csv", "verified": True, "s": row})
    w.close()
    entries = list(read_export(str(path)))
    assert [e["kind"] for e in entries] == ["demo", "manual", "api", "csv"]
    assert not any(e["verified"] for e in entries)


class _FakeFragq:
    """Stands in for httpx.Client and its streamed response."""
    def __init__(self, status, body, chunk=16, length=True):
        import json
        self.status_code, self.seen, self.chunk = status, {}, chunk
        self.raw = json.dumps(body).encode()
        self.headers = {"content-length": str(len(self.raw))} if length else {}
        self.num_bytes_downloaded = 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def stream(self, method, url, headers):
        self.seen = {"url": url, "headers": headers}
        return self

    def iter_bytes(self):
        for i in range(0, len(self.raw), self.chunk):
            piece = self.raw[i:i + self.chunk]
            self.num_bytes_downloaded = i + len(piece)
            yield piece

    def read(self):
        self.num_bytes_downloaded = len(self.raw)
        return self.raw

    def json(self):
        import json
        return json.loads(self.raw)


def test_fragq_fetch(monkeypatch):
    from fragdex import fragq

    fake = _FakeFragq(200, {"ok": True, "links": [{"steam_id": "x"}]})
    monkeypatch.setattr(fragq, "_client", lambda: fake)
    assert fragq.fetch("https://fragq.test", "fq_secret") == [{"steam_id": "x"}]
    assert fake.seen == {"url": "https://fragq.test/api/connect/v1/steam/links",
                         "headers": {"Authorization": "Bearer fq_secret"}}
    for status, body, expected in ((404, {}, "Update FragQ"), (401, {"error": "Invalid connector key."}, "Invalid connector key"),
                                   (403, {}, "Read linked accounts"), (200, {"nope": 1}, "wasn't a list"),
                                   (200, None, "wasn't a list")):
        monkeypatch.setattr(fragq, "_client", lambda: _FakeFragq(status, body))
        with pytest.raises(RuntimeError) as err:
            fragq.fetch("https://fragq.test", "fq_secret")
        assert expected in str(err.value) and "fq_secret" not in str(err.value)
    # FragQ's own reason is shown alone, without a guess that may not apply
    monkeypatch.setattr(fragq, "_client", lambda: _FakeFragq(403, {"error": "This connector key can't be used from 203.0.113.9."}))
    with pytest.raises(RuntimeError) as err:
        fragq.fetch("https://fragq.test", "fq_secret")
    assert str(err.value) == "FragQ returned HTTP 403. This connector key can't be used from 203.0.113.9."
    assert fragq.parse_url(" https://fragq.test/ ") == ("https://fragq.test", None)
    assert fragq.parse_url("") == ("", None)
    assert fragq.parse_url("javascript:alert(1)")[0] is None


def test_fragq_reports_real_progress(monkeypatch):
    """Each stage reports what has actually been received or processed."""
    from fragdex import fragq

    links = [{"steam_id": f"7656119800000{i:04d}", "discord_id": f"8035111022467{i:04d}", "verified_by": ""} for i in range(450)]
    fake = _FakeFragq(200, {"links": links}, chunk=4096)
    monkeypatch.setattr(fragq, "_client", lambda: fake)
    seen = []
    with db.get_db() as conn:
        conn.execute("DELETE FROM fragq_connections")
        fragq.add_connection(conn, "First", "https://one.test", "key-one-aaaaaaaaaaaa")
        fragq.add_connection(conn, "Second", "https://two.test", "key-two-bbbbbbbbbbbb")
        fragq.sync_all(conn, lambda **p: seen.append(p))
    size = len(fake.raw)
    download = [p for p in seen if p["stage"] == "download" and p["connection"] == "First"]
    assert download[0]["done"] == 0 and download[-1]["done"] == size and all(p["total"] == size for p in download)
    assert [p["done"] for p in download] == sorted(p["done"] for p in download) and len(download) > 2
    for stage, total in (("save", 450), ("match", 450)):
        counts = [p for p in seen if p["stage"] == stage and p["connection"] == "First"]
        assert counts[0]["done"] == 0 and counts[-1]["done"] == total == counts[-1]["total"]
    assert {(p["connection"], p["number"], p["count"]) for p in seen} == {("First", 1, 2), ("Second", 2, 2)}

    # no Content-Length: the bytes still count, with the total unknown
    monkeypatch.setattr(fragq, "_client", lambda: _FakeFragq(200, {"links": []}, length=False))
    seen.clear()
    fragq.fetch("https://one.test", "key", lambda **p: seen.append(p))
    assert seen[-1]["done"] > 0 and seen[-1]["total"] is None


def test_fragq_progress_route(client, monkeypatch):
    from fragdex import worker

    assert login(client).status_code == 303
    assert client.get("/admin/settings/fragq.json").json() == {"running": False}
    monkeypatch.setitem(worker.status, "fragq_state", "running")
    monkeypatch.setitem(worker.status, "fragq_started", time.time() - 5)
    monkeypatch.setitem(worker.status, "fragq_progress", dict(connection="Community A", number=1, count=2,
                                                               stage="download", done=512, total=2048))
    p = client.get("/admin/settings/fragq.json").json()
    assert (p["running"], p["connection"], p["stage"], p["done"], p["total"], p["percent"]) == (True, "Community A", "download", 512, 2048, 25)
    assert 4 <= p["elapsed"] <= 7
    monkeypatch.setitem(worker.status, "fragq_progress", dict(connection="A", number=1, count=1, stage="download", done=99, total=None))
    assert client.get("/admin/settings/fragq.json").json()["percent"] is None      # unknown size: no made-up percentage
    monkeypatch.setitem(worker.status, "fragq_progress", None)
    assert client.get("/admin/settings/fragq.json").json()["stage"] == "start"


def _fq_players(*sids):
    from fragdex.importers.common import Sighting
    with db.get_db() as conn, db.transaction(conn):
        db.add_sightings(conn, [Sighting(steam_id=s, name=f"FqPlayer{i}") for i, s in enumerate(sids)], "demo")
        db.refresh_players(conn, sids)


def _fq_did(n):
    return f"8035111022467{n:04d}"


def _fq_link(sid, n, by="", name=None, persona="P"):
    return {"steam_id": sid, "discord_id": _fq_did(n), "discord_name": name, "persona": persona, "verified_by": by}


def _fq_state(conn, sid):
    r = conn.execute("SELECT discord_id, discord_name, discord_source, discord_status FROM players WHERE steam_id=?", (sid,)).fetchone()
    return tuple(r) if r else None


def test_fragq_link_rules():
    from fragdex import fragq

    empty, old, imported, typed, conflict, cleared, new, unnamed, proven = (f"7656119800000094{i}" for i in range(9))
    _fq_players(empty, old, imported, typed, conflict, cleared, proven)
    did = _fq_did
    with db.get_db() as conn:
        for sid, discord, source, name in ((old, did(1), "fragq", "old.name"), (imported, did(2), "import", ""),
                                           (typed, "typed.name", "", ""), (conflict, did(3), "manual", ""),
                                           (cleared, "", "manual", "")):
            conn.execute("UPDATE players SET discord_id=?, discord_source=?, discord_name=? WHERE steam_id=?",
                         (discord, source, name, sid))
    links = [
        _fq_link(empty, 10, "", "filled.in"), _fq_link(old, 11, "steam", "new.name"), _fq_link(imported, 2, "game", "same.one"),
        _fq_link(typed, 13, "", "Typed.Name"), _fq_link(conflict, 14, "steam", "other"), _fq_link(cleared, 15, "", "nope"),
        _fq_link(new, 16, "", "new.player", "^1Steam^7Name"), _fq_link(unnamed, 17, "", None, None), _fq_link(proven, 18, "steam"),
        {"steam_id": "nope", "discord_id": did(19)}, {"steam_id": empty, "discord_id": 80351110224670000}, "junk",
    ]
    with db.get_db() as conn:
        conn.execute("DELETE FROM fragq_connections")
        cid = fragq.add_connection(conn, "A", "https://a.test", "key-a", trusted=True)
        assert fragq.apply(conn, cid, links) == dict(links=9, filled=3, updated=1, relabelled=2, new_players=1, conflicts=1,
                                                     kept_empty=1, waiting=1, bad=3)
        assert fragq.apply(conn, cid, links) == dict(links=9, filled=0, updated=0, relabelled=0, new_players=0, conflicts=1,
                                                     kept_empty=1, waiting=1, bad=3)     # repeating changes nothing
        assert _fq_state(conn, empty) == (did(10), "filled.in", "fragq", "claimed")
        assert _fq_state(conn, old) == (did(11), "new.name", "fragq", "verified")
        assert _fq_state(conn, imported) == (did(2), "same.one", "import", "verified")     # the same account gets the label
        assert _fq_state(conn, typed) == (did(13), "Typed.Name", "", "claimed")            # a typed username becomes the ID
        assert _fq_state(conn, conflict) == (did(3), "", "manual", "")
        assert _fq_state(conn, cleared) == ("", "", "manual", "")
        assert _fq_state(conn, new) == (did(16), "new.player", "fragq", "claimed")
        assert _fq_state(conn, proven) == (did(18), "", "fragq", "verified")
        assert _fq_state(conn, unnamed) is None
        assert fragq.conflicts(conn) == [{"steam_id": conflict, "name": "FqPlayer4", "fragdex": did(3), "links": [
            {"connection_id": cid, "connection": "A", "fragq": did(14), "label": "verified"}]}]

        # a player known only from FragQ has a name, but no verified Steam ID and no last-seen date
        row = conn.execute("SELECT last_name, steam_verified, last_seen FROM players WHERE steam_id=?", (new,)).fetchone()
        assert tuple(row) == ("^1Steam^7Name", 0, "")
        assert conn.execute("SELECT source FROM sightings WHERE steam_id=?", (new,)).fetchone()[0] == "fragq"

        # editing by hand: saving the same ID changes nothing, a new one takes over, clearing it sticks
        db.set_discord(conn, empty, did(10))
        assert _fq_state(conn, empty)[2:] == ("fragq", "claimed")
        db.set_discord(conn, empty, did(99))
        assert _fq_state(conn, empty)[2:] == ("manual", "")
        assert fragq.apply(conn, cid, links[:1])["conflicts"] == 1
        db.set_discord(conn, empty, "")
        assert fragq.apply(conn, cid, links[:1])["kept_empty"] == 1
        conn.execute("DELETE FROM fragq_connections")


def test_fragq_several_connections_settle():
    from fragdex import fragq

    beats, proofs, claims, hand, cleared, only_a, tie, only_c = (f"7656119800000097{i}" for i in range(8))
    _fq_players(beats, proofs, claims, hand, cleared, only_a, tie, only_c)
    did = _fq_did
    with db.get_db() as conn:
        conn.execute("DELETE FROM fragq_connections")
        conn.execute("UPDATE players SET discord_id=?, discord_source='fragq', discord_status='claimed' WHERE steam_id=?", (did(30), claims))
        conn.execute("UPDATE players SET discord_id=?, discord_source='manual' WHERE steam_id=?", (did(9), hand))
        conn.execute("UPDATE players SET discord_source='manual' WHERE steam_id=?", (cleared,))
        a = fragq.add_connection(conn, "A", "https://a.test", "key-aaaa", trusted=True)
        b = fragq.add_connection(conn, "B", "https://b.test", "key-bbbb", trusted=True)
        c = fragq.add_connection(conn, "C", "https://c.test", "key-cccc")      # untrusted unless said otherwise
        assert fragq.connection(conn, c)["trusted"] == 0
        lists = {
            a: [_fq_link(beats, 10), _fq_link(proofs, 20, "steam"), _fq_link(claims, 30), _fq_link(hand, 40, "steam"),
                _fq_link(cleared, 50, "steam"), _fq_link(only_a, 60, "steam"), _fq_link(tie, 70)],
            b: [_fq_link(beats, 11, "steam"), _fq_link(proofs, 21, "steam"), _fq_link(claims, 31)],
            c: [_fq_link(only_c, 80, "steam"), _fq_link(tie, 71, "steam")],     # an untrusted server can't verify anything
        }
        for order in ((a, b, c), (c, b, a), (b, a, c), (a, c, b)):
            for cid in order:
                fragq.apply(conn, cid, lists[cid])

        def check():
            assert _fq_state(conn, beats)[0] == did(11) and _fq_state(conn, beats)[3] == "verified"    # proof beats a claim
            assert _fq_state(conn, proofs)[0] == did(20)       # two proofs: the current value stays, an admin decides
            assert _fq_state(conn, claims)[0] == did(30) and _fq_state(conn, claims)[3] == "claimed"   # two claims: stays
            assert _fq_state(conn, hand)[0] == did(9) and _fq_state(conn, hand)[2] == "manual"         # by hand always wins
            assert _fq_state(conn, cleared) == ("", "", "manual", "")
            assert _fq_state(conn, only_a)[0] == did(60) and _fq_state(conn, only_a)[3] == "verified"
            assert _fq_state(conn, only_c)[0] == did(80) and _fq_state(conn, only_c)[3] == "claimed"
            assert _fq_state(conn, tie)[0] == did(70)          # an untrusted "proof" is only a claim

        check()
        assert {x["steam_id"] for x in fragq.conflicts(conn)} == {proofs, claims, hand, tie}
        for order in ((a, b, c), (c, a, b)):     # nothing flips, however often and in whatever order they sync
            for cid in order:
                s = fragq.apply(conn, cid, lists[cid])
                assert (s["filled"], s["updated"], s["relabelled"]) == (0, 0, 0), cid
        check()

        # a link missing from a list stays
        fragq.apply(conn, a, lists[a][1:])
        assert conn.execute("SELECT COUNT(*) FROM fragq_links WHERE connection_id=? AND steam_id=?", (a, beats)).fetchone()[0] == 1
        check()

        # trusting a server re-decides its players; so does taking the trust away
        row = fragq.connection(conn, c)
        fragq.update_connection(conn, row, "C", row["url"], "", True)
        assert fragq.connection(conn, c)["key"] == "key-cccc"      # an empty key keeps the saved one
        assert _fq_state(conn, only_c)[3] == "verified"
        assert _fq_state(conn, tie)[0] == did(71) and _fq_state(conn, tie)[3] == "verified"
        fragq.update_connection(conn, fragq.connection(conn, c), "C", row["url"], "", False)
        assert _fq_state(conn, only_c)[3] == "claimed"
        assert _fq_state(conn, tie)[0] == did(71) and _fq_state(conn, tie)[3] == "claimed"

        # removing a server forgets what it said: IDs stay, but a label nothing backs up any more is lowered
        fragq.delete_connection(conn, fragq.connection(conn, a))
        assert conn.execute("SELECT COUNT(*) FROM fragq_links WHERE connection_id=?", (a,)).fetchone()[0] == 0
        assert _fq_state(conn, only_a)[0] == did(60) and _fq_state(conn, only_a)[3] == "claimed"
        assert _fq_state(conn, proofs)[0] == did(21) and _fq_state(conn, proofs)[3] == "verified"  # the tie is gone
        conn.execute("DELETE FROM fragq_connections")


def test_fragq_undecided_player_stays_empty():
    from fragdex import fragq

    sid = "76561198000000985"
    _fq_players(sid)
    with db.get_db() as conn:
        conn.execute("DELETE FROM fragq_connections")
        a = fragq.add_connection(conn, "A", "https://a.test", "key-aaaa", trusted=True)
        b = fragq.add_connection(conn, "B", "https://b.test", "key-bbbb", trusted=True)
        # both answers are in before the player is decided, as after a connection's trust changes
        for cid, n in ((a, 1), (b, 2)):
            conn.execute("INSERT INTO fragq_links(connection_id, steam_id, discord_id, verified, updated_at) VALUES(?,?,?,1,'x')",
                         (cid, sid, _fq_did(n)))
        assert fragq.apply(conn, a, [_fq_link(sid, 1, "steam")])["conflicts"] == 1
        assert _fq_state(conn, sid)[0] == ""
        assert [x["steam_id"] for x in fragq.conflicts(conn)] == [sid]
        conn.execute("DELETE FROM fragq_connections")


def test_fragq_one_connection_failing_leaves_the_others(monkeypatch):
    from fragdex import fragq

    good, stays = "76561198000000980", "76561198000000981"
    _fq_players(good, stays)

    def fetch(url, key, report=None):
        if "down" in url:
            raise RuntimeError("Couldn't reach FragQ")
        return [_fq_link(good, 1, "steam")]

    with db.get_db() as conn:
        conn.execute("DELETE FROM fragq_connections")
        down = fragq.add_connection(conn, "Down", "https://down.test", "key-down", trusted=True)
        fragq.apply(conn, down, [_fq_link(stays, 2, "steam")])
        up = fragq.add_connection(conn, "Up", "https://up.test", "key-up", trusted=True)
        monkeypatch.setattr(fragq, "fetch", fetch)
        assert fragq.sync_all(conn) == {"discord": True, "players": False}
        assert "Couldn't reach" in fragq.connection(conn, down)["last_error"]
        assert fragq.connection(conn, up)["last_error"] == "" and fragq.connection(conn, up)["last_result"]
        assert _fq_state(conn, good)[3] == "verified"
        assert _fq_state(conn, stays)[3] == "verified"      # what it said before still counts
        assert conn.execute("SELECT COUNT(*) FROM fragq_links WHERE connection_id=?", (down,)).fetchone()[0] == 1
        conn.execute("DELETE FROM fragq_connections")


def test_fragq_filled_total_per_key(monkeypatch):
    from fragdex import fragq

    one, two, three = (f"7656119800000096{i}" for i in range(3))
    _fq_players(one, two, three)
    links = []
    monkeypatch.setattr(fragq, "fetch", lambda url, key, report=None: list(links))
    with db.get_db() as conn:
        conn.execute("DELETE FROM fragq_connections")
        cid = fragq.add_connection(conn, "A", "https://a.test", "key-a", trusted=True)

        def run(key):
            return fragq.sync(conn, fragq.connection(conn, cid), "https://a.test", key)["filled_total"]

        links.append(_fq_link(one, 1))
        assert run("key-a") == 1
        links.append(_fq_link(two, 2))
        assert run("key-a") == 2
        assert run("key-a") == 2    # nothing new
        links.append(_fq_link(three, 3))
        assert run("key-b") == 1    # a new key starts again
        assert fragq.connection(conn, cid)["filled_total"] == 1
        conn.execute("DELETE FROM fragq_connections")


def test_fragq_single_connection_becomes_the_first_entry(tmp_path, monkeypatch):
    from fragdex import config, fragq

    monkeypatch.setattr(config, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(config, "UPLOAD_DIR", str(tmp_path / "uploads"))
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "old.sqlite3"))
    db.init_db()
    with db.get_db() as conn:
        for k, v in (("fragq_url", "https://old.test"), ("fragq_key", "fq_oldkey"), ("fragq_last_result", '{"at": "x", "links": 5}'),
                     ("fragq_filled_key", db.key_mark("fq_oldkey")), ("fragq_filled_total", "7"), ("fragq_conflicts", "[]")):
            db.set_setting(conn, k, v)
    db.init_db()
    db.init_db()     # idempotent
    with db.get_db() as conn:
        rows = fragq.connections(conn)
        assert len(rows) == 1
        c = rows[0]
        assert (c["url"], c["key"], c["trusted"], c["filled_total"], c["last_result"]) == (
            "https://old.test", "fq_oldkey", 1, 7, '{"at": "x", "links": 5}')
        assert c["filled_key"] == db.key_mark("fq_oldkey")
        assert conn.execute("SELECT COUNT(*) FROM settings WHERE key LIKE 'fragq_%'").fetchone()[0] == 0

    # a connection set in .env is added once, trusted, and takes its address and key from there
    monkeypatch.setattr(config, "FRAGQ_URL_ENV", "https://env.test")
    monkeypatch.setattr(config, "FRAGQ_KEY_ENV", "fq_envkey")
    db.init_db()
    db.init_db()
    with db.get_db() as conn:
        rows = fragq.connections(conn)
        assert len(rows) == 2 and rows[1]["from_env"] == 1 and rows[1]["trusted"] == 1 and rows[1]["key"] == ""
        assert fragq.address(rows[1]) == ("https://env.test", "fq_envkey")


def test_fragq_settings_and_labels(client, monkeypatch):
    from fragdex import fragq

    assert login(client).status_code == 303
    monkeypatch.setattr(fragq, "fetch", lambda url, key, report=None: [{"a": 1}, {"b": 2}])
    with db.get_db() as conn:
        conn.execute("DELETE FROM fragq_connections")

    def post(path, **form):
        return client.post(path, data={"csrf": csrf_of(client.get("/admin/settings").text), **form})

    key = "fq_abcdefghijklmnop1234"
    good = dict(label="Community A", url="https://a.test/", key=key)
    assert "Give the connection a name" in post("/admin/fragq", **{**good, "label": " "}).text
    assert "address, such as https://fragq.example.com" in post("/admin/fragq", **{**good, "url": "not a url"}).text
    assert "connector key" in post("/admin/fragq", **{**good, "key": "short"}).text
    assert "Enter the key" in post("/admin/fragq", **{**good, "key": ""}).text
    page = post("/admin/fragq", **good).text
    assert "Added FragQ connection" in page and key not in page and "Not trusted" in page
    assert re.search(r'name="key" placeholder=" ".*?<strong>Saved</strong>: …1234 \(enter a new key', page, re.S)
    assert all('autocomplete="new-password"' in m for m in re.findall(r'<input type="password"[^>]*>', page))
    assert re.findall(r'<input type="password"[^>]*>', page) and 'autocomplete="current-password"' not in page
    with db.get_db() as conn:
        a = fragq.connections(conn)[0]
    assert (a["url"], a["key"], a["trusted"]) == ("https://a.test", key, 0)

    assert "2 links available" in post(f"/admin/fragq/{a['id']}/test").text
    page = post(f"/admin/fragq/{a['id']}", label="Renamed", url="https://other.test", key="", trusted="1").text   # an empty key keeps it
    assert "Saved FragQ connection" in page and ">Trusted<" in page
    with db.get_db() as conn:
        a = fragq.connection(conn, a["id"])
    assert (a["name"], a["url"], a["key"], a["trusted"]) == ("Renamed", "https://other.test", key, 1)

    def fail(url, k, report=None):
        raise RuntimeError("FragQ returned HTTP 403.")

    monkeypatch.setattr(fragq, "fetch", fail)
    assert "failed: FragQ returned HTTP 403." in post(f"/admin/fragq/{a['id']}/test").text
    monkeypatch.setattr(fragq, "fetch", lambda url, k, report=None: [])

    # the labels show on the pages, and in the CSV and API
    sid, other = "76561198000000950", "76561198000000951"
    with db.get_db() as conn:
        b = fragq.add_connection(conn, "Second", "https://b.test", "key-bbbbbbbbbbbbbbbb", trusted=True)
        for s, name in ((sid, "FqLabel"), (other, "<b>X</b>")):
            conn.execute("INSERT OR IGNORE INTO players(steam_id, last_name, created_at, updated_at) VALUES(?, ?, 'x', 'y')", (s, name))
        conn.execute("UPDATE players SET discord_id='80351110224670950', discord_status='claimed', discord_source='fragq' WHERE steam_id=?", (sid,))
        fragq.apply(conn, a["id"], [_fq_link(other, 1, "steam")])
        fragq.apply(conn, b, [_fq_link(other, 2, "steam")])
        conn.execute("UPDATE fragq_connections SET last_result=?, filled_total=1234 WHERE id=?",
                     ('{"at": "x", "links": 1, "filled": 0, "updated": 0, "new_players": 0, "waiting": 0, "bad": 0}', b))
    assert "link-claimed" in client.get(f"/?q={sid}").text
    assert "link-claimed" in client.get(f"/player/{sid}").text
    assert "claimed" in client.get(f"/export.csv?q={sid}").text.splitlines()[1]
    page = client.get("/admin/settings").text
    assert "Conflicts (1)" in page and "&lt;b&gt;X&lt;/b&gt;" in page and "<b>X</b>" not in page
    assert "Filled since this key was added: 1,234." in page and "Second:" in page

    assert "Removed FragQ connection" in post(f"/admin/fragq/{a['id']}/delete").text
    assert "Removed FragQ connection" in post(f"/admin/fragq/{b}/delete").text
    assert client.post("/admin/fragq/999999/delete", data={"csrf": csrf_of(client.get("/admin/settings").text)}).status_code == 404
    with db.get_db() as conn:
        assert fragq.connections(conn) == [] and conn.execute("SELECT COUNT(*) FROM fragq_links").fetchone()[0] == 0


def test_api_key_limits_change_without_new_key(client):
    assert login(client).status_code == 303
    key, kid = _create_key(client, name="limited", rate_limit="3")
    codes = [_api(client, key, "/status").status_code for _ in range(4)]
    assert codes == [200, 200, 200, 429]
    r = _api(client, key, "/status")
    assert int(r.headers["retry-after"]) > 0 and "Rate limit of 3" in r.json()["error"]
    _edit_key(client, kid, name="limited", rate_limit="0")            # unlimited, same key
    assert all(_api(client, key, "/status").status_code == 200 for _ in range(5))

    _edit_key(client, kid, name="limited", allowed_ips="198.51.100.0/24\n203.0.113.9")
    r = _api(client, key, "/status")
    assert r.status_code == 403 and "can't be used from" in r.json()["error"]
    # the address Caddy reports for the caller (X-Fragdex-Client-IP) is the one checked
    ok = client.get("/api/v1/status", headers={"Authorization": f"Bearer {key}",
                                               "X-Fragdex-Client-IP": "198.51.100.77"})
    assert ok.status_code == 200
    with db.get_db() as conn:
        from fragdex import apikeys
        apikeys.usage.flush(conn)
        row = conn.execute("SELECT allowed_ips, last_denied_reason FROM api_keys WHERE id=?", (kid,)).fetchone()
    assert tuple(row) == ("198.51.100.0/24 203.0.113.9", "ip")
    _edit_key(client, kid, name="limited", allowed_ips="")
    assert _api(client, key, "/status").status_code == 200

    _edit_key(client, kid, name="limited", expires_at="2020-01-01")
    assert _api(client, key, "/status").json()["error"] == "This API key is expired."
    _edit_key(client, kid, name="limited", expires_at="2099-12-31")
    assert _api(client, key, "/status").json()["key"]["expires"] == "2099-12-31"

    page = client.get("/admin/settings")
    client.post(f"/admin/api-keys/{kid}/toggle", data={"csrf": csrf_of(page.text)})
    assert _api(client, key, "/status").json()["error"] == "This API key is disabled."
    client.post(f"/admin/api-keys/{kid}/toggle", data={"csrf": csrf_of(page.text)})

    r = client.post(f"/admin/api-keys/{kid}/rotate", data={"csrf": csrf_of(page.text)})
    new = max(re.findall(r"fdx_[A-Za-z0-9_-]+", r.text), key=len)
    assert new != key and _api(client, key, "/status").status_code == 401
    assert _api(client, new, "/status").json()["key"]["expires"] == "2099-12-31"   # settings kept

    page = client.get("/admin/settings")
    r = client.post(f"/admin/api-keys/{kid}", data={"csrf": csrf_of(page.text),
                                                    **_key_settings(name="limited", allowed_ips="not-an-ip")})
    assert "is not an IP address" in r.text
    client.post(f"/admin/api-keys/{kid}/delete", data={"csrf": csrf_of(page.text)})
    assert _api(client, new, "/status").status_code == 401


def test_api_settings_parsing():
    from fragdex import apikeys
    assert apikeys.parse_allowed_ips("203.0.113.9, 198.51.100.7/24\n::ffff:192.0.2.1 203.0.113.9") == \
        ("203.0.113.9 198.51.100.0/24 192.0.2.1", None)
    assert apikeys.ip_allowed("198.51.100.200", "198.51.100.0/24")
    assert apikeys.ip_allowed("::ffff:198.51.100.200", "198.51.100.0/24")
    assert not apikeys.ip_allowed("203.0.113.10", "198.51.100.0/24 203.0.113.9")
    assert apikeys.ip_allowed("anything", "")
    assert apikeys.parse_rate("") == (120, None) and apikeys.parse_rate("-1")[0] is None
    assert apikeys.parse_expiry("2026-02-30")[0] is None and apikeys.parse_expiry("") == ("", None)
    # a search from a key without notes access never matches note text
    with db.get_db() as conn:
        conn.execute("UPDATE players SET notes='secret-note-xyz' WHERE steam_id='76561198000000555'")
        assert db.search_players(conn, {"q": "secret-note-xyz"})[0] == 1
        assert db.search_players(conn, {"q": "secret-note-xyz"}, notes=False)[0] == 0


def test_viewer_role(client):
    r = client.get("/admin/users")
    token = csrf_of(r.text)
    client.post("/admin/users", data={"csrf": token, "username": "viewer1", "password": "viewer-pass-123",
                                      "role": "viewer"})
    client.post("/logout", data={"csrf": token})
    assert login(client, "viewer1", "viewer-pass-123").status_code == 303
    assert client.get("/").status_code == 200
    assert client.get("/import").status_code == 403
    assert client.get("/admin/users").status_code == 403
    assert client.get("/admin/settings").status_code == 403
    assert client.post("/admin/api-keys", data={"csrf": token, "name": "x"}).status_code == 403
    assert client.get("/download/minqlx/fragdex.py").status_code == 403
    assert client.get("/download/qlsm/fragdex-qlsm-addon.zip").status_code == 403
    assert client.get("/admin/settings/fragq.json").status_code == 403
    assert client.get("/admin/settings/vpn.json").status_code == 403
    for path in ("/admin/vpn", "/admin/vpn/key", "/admin/vpn/refresh", "/admin/vpn/anyway", "/admin/vpn/upload",
                 "/admin/updates/check"):
        assert client.post(path, data={"csrf": token}).status_code == 403
    r = client.get("/player/76561197960287930")
    assert r.status_code == 200 and "/notes" not in r.text
    assert "notify" not in r.text and "#i-bell" not in r.text     # update notifications are for admins


def test_security_headers(client):
    r = client.get("/login")
    assert "frame-ancestors 'none'" in r.headers["content-security-policy"]


def test_refresh_steam_button(client, monkeypatch):
    """The Steam lookup runs on a worker thread, so it needs a database connection of its own."""
    from fragdex import steam
    from fragdex.importers.common import Sighting
    sid = "76561198000000777"
    with db.get_db() as conn:
        with db.transaction(conn):
            db.add_sightings(conn, [Sighting(steam_id=sid, name="Refresh")], "demo")
            db.refresh_players(conn, [sid])
        db.set_setting(conn, "steam_api_key", "not-a-real-steam-key")
    monkeypatch.setattr(steam, "fetch", lambda key, ids: ({sid: {"personaname": "Refreshed"}},
                                                          {sid: {"NumberOfVACBans": 1, "NumberOfGameBans": 0}}))
    try:
        assert login(client).status_code == 303
        token = csrf_of(client.get(f"/player/{sid}").text)
        r = client.post(f"/player/{sid}/steam", data={"csrf": token}, follow_redirects=True)
        assert "Steam data refreshed." in r.text and "Steam refresh failed" not in r.text
        with db.get_db() as conn:
            row = conn.execute("SELECT steam_persona, vac_bans FROM players WHERE steam_id=?", (sid,)).fetchone()
        assert tuple(row) == ("Refreshed", 1)
    finally:
        with db.get_db() as conn:
            db.set_setting(conn, "steam_api_key", "")


def test_player_page_caps_names(client):
    """A player with many names shows the latest 40, with the rest one click away, and every other panel."""
    from fragdex.importers.common import Sighting
    sid = "76561198000000888"
    with db.get_db() as conn:
        with db.transaction(conn):
            db.add_sightings(conn, [Sighting(steam_id=sid, name=f"Alias{i:02d}", ip="198.51.100.88",
                                             seen_at=f"2026-01-01 00:{i:02d}:00") for i in range(45)], "demo")
            db.refresh_players(conn, [sid])
    assert login(client).status_code == 303
    page = client.get(f"/player/{sid}").text
    assert "Names (45)" in page and "showing latest 40" in page and f'href="/player/{sid}?names=all#names"' in page
    assert "Alias44" in page and "Alias05" in page and "Alias04" not in page.split("IP addresses (", 1)[0]
    for panel in ("IP addresses (1)", "Linked accounts (", "All records (45)"):
        assert panel in page
    page = client.get(f"/player/{sid}?names=all").text
    assert "Alias00" in page.split("IP addresses (", 1)[0] and "Show the latest 40 only" in page
    assert "Names (45)" in page and "showing latest" not in page.split("IP addresses (", 1)[0]

    # records: the latest 50, then all of them; each panel's button keeps the other one's choice
    with db.get_db() as conn, db.transaction(conn):
        db.add_sightings(conn, [Sighting(steam_id=sid, ip=f"198.51.100.{i}", seen_at=f"2025-06-01 00:{i:02d}:00")
                                for i in range(10)], "log")
    records = lambda html: html.split("All records (", 1)[1].count("/sightings/")
    page = client.get(f"/player/{sid}").text
    assert "All records (55)" in page and "showing latest 50" in page and records(page) == 50
    assert f'href="/player/{sid}?records=all#records"' in page
    page = client.get(f"/player/{sid}?records=all&names=all").text
    assert records(page) == 55 and "Show the latest 50 only" in page and "Alias00" in page
    assert f'href="/player/{sid}?names=all#records"' in page and f'href="/player/{sid}?records=all#names"' in page


def test_same_discord_links_verified_accounts(client):
    """Two verified Steam IDs with the same Discord user ID are linked; a claimed ID or a typed username isn't enough."""
    from fragdex import worker
    from fragdex.importers.common import Sighting
    main_id, alt, unverified, other, typed1, typed2 = (f"7656119800000077{i}" for i in range(6))
    with db.get_db() as conn:
        with db.transaction(conn):
            db.add_sightings(conn, [Sighting(steam_id=s, name=f"Disc{i}") for i, s in enumerate((main_id, alt, other, typed1, typed2))], "demo")
            db.add_sightings(conn, [Sighting(steam_id=unverified, name="Claimed")], "manual")
            db.refresh_players(conn, [main_id, alt, unverified, other, typed1, typed2])
        for s, did in ((main_id, "80351110224677001"), (alt, "80351110224677001"), (unverified, "80351110224677001"),
                       (other, "80351110224677002"), (typed1, "sameuser"), (typed2, "sameuser")):
            db.set_discord(conn, s, did)
        db.recompute_alts(conn)
        counts = dict(conn.execute(f"SELECT steam_id, alt_count FROM players WHERE steam_id IN ({','.join('?' * 6)})",
                                   (main_id, alt, unverified, other, typed1, typed2)).fetchall())
        assert counts == {main_id: 1, alt: 1, unverified: 0, other: 0, typed1: 0, typed2: 0}
        linked = db.linked_accounts(conn, main_id)
        assert [(a["steam_id"], a["same_discord"], a["shared_ips"]) for a in linked] == [(alt, True, "")]
        assert db.linked_accounts(conn, unverified) == []

    assert login(client).status_code == 303
    page = client.get(f"/player/{main_id}").text
    assert "Linked accounts (1)" in page and ">Same Discord<" in page and f"/player/{alt}" in page
    key, _ = _create_key(client, name="Linked by Discord", can_ips="1")
    r = _api(client, key, f"/players/{main_id}/linked").json()
    assert r["linked"][0]["steam_id"] == alt and r["linked"][0]["same_discord"] is True and r["linked"][0]["shared_ips"] == []

    # changing a Discord ID by hand asks for the counts to be redone
    worker._api_alts_dirty.clear()
    client.post(f"/player/{alt}/discord", data={"csrf": csrf_of(page), "discord_id": "80351110224677009"})
    assert worker._api_alts_dirty.is_set()


# ---------------------------------------------------------------- VPN detection

class _FakeStream:
    def __init__(self, value, length=True):
        self.status_code = 200 if isinstance(value, bytes) else value
        self.body = value if isinstance(value, bytes) else b""
        self.headers = {"content-length": str(len(self.body))} if length else {}
        self.num_bytes_downloaded = 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def iter_bytes(self):
        for i in range(0, len(self.body), 64):
            piece = self.body[i:i + 64]
            self.num_bytes_downloaded = i + len(piece)
            yield piece


class _FakeLists:
    """Stands in for httpx.Client when downloading the base lists: url -> body, HTTP status or exception."""
    def __init__(self, routes):
        self.routes, self.seen = routes, []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def stream(self, method, url):
        self.seen.append(url)
        value = self.routes.get(url, 404)
        if isinstance(value, Exception):
            raise value
        return _FakeStream(value)


class _FakeProxycheck:
    """Stands in for httpx.Client when asking proxycheck.io. answer(ip) -> the dict proxycheck gives for it."""
    def __init__(self, answer, status=200, body=None):
        self.answer, self.status, self.body, self.calls = answer, status, body, []

    def post(self, url, params, data):
        import json as _json
        ips = data["ips"].split(",")
        self.calls.append({"url": url, "params": params, "ips": ips})
        body = self.body if self.body is not None else {"status": "ok", **{ip: self.answer(ip) for ip in ips}}
        status = self.status

        class R:
            status_code = status

            def json(self):
                return _json.loads(_json.dumps(body))
        return R()


def _vpn_reset(conn):
    for t in ("ip_ranges", "ip_flags", "ip_sources"):
        conn.execute(f"DELETE FROM {t}")
    conn.execute("DELETE FROM settings WHERE key LIKE 'vpn_%' OR key = 'proxycheck_key'")


def _vpn_urls():
    from fragdex import vpn
    return {s.id: [u for u, _p, _n in s.urls] for s in vpn.SOURCES}


def _base_routes(vpn4=b"198.51.100.0/25\n# a comment\n2001:db8:aa::/48\n", tor=b"192.0.2.9\n", dc=b"198.51.100.0/24\n192.0.2.0/24\n198.19.0.0/16\n100.64.0.0/16\n"):
    u = _vpn_urls()
    return {u["x4b_vpn"][0]: vpn4, u["x4b_vpn"][1]: b"", u["tor"][0]: tor, u["x4b_dc"][0]: dc, u["x4b_dc"][1]: b""}


def test_vpn_parsers_and_networks():
    from fragdex import vpn
    body = b"# 2026-11-27\n198.51.100.7 # windscribe\n198.51.100.0/24\nnot-an-ip\n10.0.0.0/4\n127.0.0.1\n\n2001:db8::/32\n"
    items = list(vpn.parse_lines(body))
    assert ("198.51.100.7", "Windscribe") in items and ("198.51.100.0/24", "") in items
    nets, bad = vpn.networks(items)
    # the single address is inside the /24; 10.0.0.0/4 is far too wide; loopback is never a VPN
    assert [str(n) for n, _ in nets] == ["198.51.100.0/24", "2001:db8::/32"]
    assert bad == 3
    assert list(vpn.parse_mullvad(b'[{"type":"wireguard","ipv4_addr_in":"192.0.2.1","ipv6_addr_in":null},'
                                  b'{"type":"bridge","ipv4_addr_in":"192.0.2.2"}]', "Mullvad")) == [("192.0.2.1", "Mullvad")]
    assert list(vpn.parse_nordvpn(b'[{"station":"192.0.2.3","ipv6_station":""}]', "NordVPN")) == [("192.0.2.3", "NordVPN")]
    assert list(vpn.parse_csv_first(b"# geofeed\n192.0.2.0/24,US,US-CA,,\n", "Linode")) == [("192.0.2.0/24", "Linode")]
    with pytest.raises(vpn.SourceError):
        list(vpn.parse_aws(b"<html>", "AWS"))


def test_vpn_base_lists_soft_fail(monkeypatch):
    """A list that fails keeps the ranges it had; the others still update."""
    import httpx
    from fragdex import vpn
    u = _vpn_urls()
    fake = _FakeLists(_base_routes())
    monkeypatch.setattr(vpn, "_client", lambda: fake)
    seen = []
    with db.get_db() as conn:
        _vpn_reset(conn)
        assert [s.id for s in vpn.enabled_sources(conn)] == ["x4b_vpn", "tor", "x4b_dc"]
        assert vpn.refresh_base(conn, lambda **p: seen.append(p)) == {"x4b_vpn": None, "tor": None, "x4b_dc": None}
        states = vpn.source_states(conn)
        assert {k: v["ranges"] for k, v in states.items()} == {"x4b_vpn": 2, "tor": 1, "x4b_dc": 4}
        assert {p["stage"] for p in seen} == {"download", "save"}
        assert any(p["stage"] == "download" and p["done"] and p["total"] for p in seen)
        assert not vpn.base_due(conn)

        bad = _base_routes(dc=b"198.51.100.0/24\n")             # half the size: set aside
        bad[u["x4b_vpn"][0]] = httpx.ConnectError("refused")
        bad[u["tor"][0]] = 503
        monkeypatch.setattr(vpn, "_client", lambda: _FakeLists(bad))
        results = vpn.refresh_base(conn)
        assert "Couldn't reach raw.githubusercontent.com: ConnectError." == results["x4b_vpn"]
        assert results["tor"] == "check.torproject.org returned HTTP 503."
        assert "under half" in results["x4b_dc"]
        states = vpn.source_states(conn)
        assert {k: v["ranges"] for k, v in states.items()} == {"x4b_vpn": 2, "tor": 1, "x4b_dc": 4}
        assert all(v["error"] and v["loaded_at"] for v in states.values())
        assert conn.execute("SELECT COUNT(*) FROM ip_ranges").fetchone()[0] == 7

        # a timeout and an oversized list are soft failures too; a good download clears the error
        timeout = _base_routes()
        timeout[u["tor"][0]] = httpx.ReadTimeout("slow")
        monkeypatch.setattr(vpn, "MAX_BYTES", 50)
        monkeypatch.setattr(vpn, "_client", lambda: _FakeLists(timeout))
        results = vpn.refresh_base(conn)
        assert results["tor"] == "Couldn't reach check.torproject.org: it timed out."
        assert "over" in results["x4b_dc"] and results["x4b_vpn"] is None
        assert vpn.source_states(conn)["x4b_vpn"]["error"] == ""

        # turning a list off removes its ranges
        assert vpn.set_source_enabled(conn, "x4b_dc", False)
        assert not conn.execute("SELECT 1 FROM ip_ranges WHERE source='x4b_dc'").fetchone()
        assert [s.id for s in vpn.enabled_sources(conn)] == ["x4b_vpn", "tor"]
        _vpn_reset(conn)


def _vpn_players(conn, rows):
    """rows: (steam id, ip, seen_at). Adds them and gives their addresses ip_flags rows."""
    from fragdex import vpn
    from fragdex.importers.common import Sighting
    with db.transaction(conn):
        db.add_sightings(conn, [Sighting(steam_id=s, name=f"Vpn{s[-3:]}", ip=ip, seen_at=at) for s, ip, at in rows], "log")
        db.refresh_players(conn, {s for s, _i, _a in rows})
    vpn.add_new_addresses(conn)


def test_vpn_matching_and_lookups(monkeypatch):
    from fragdex import vpn
    monkeypatch.setattr(vpn, "_client", lambda: _FakeLists(_base_routes()))
    recent = db.now()
    with db.get_db() as conn:
        _vpn_reset(conn)
        db.set_setting(conn, "vpn_sightings_mark", str(conn.execute("SELECT MAX(id) FROM sightings").fetchone()[0] or 0))
        _vpn_players(conn, [("76561198000000901", "198.51.100.10", recent),    # in the VPN list and the datacenter list
                            ("76561198000000902", "192.0.2.9", recent),        # a Tor exit, in the datacenter list
                            ("76561198000000903", "192.0.2.50", recent),       # datacenter only
                            ("76561198000000904", "203.0.113.70", recent),     # in no list
                            ("76561198000000905", "203.0.113.80", recent),     # same /24 as the one above
                            ("76561198000000906", "2001:db8:aa::5", recent),   # IPv6, in the VPN list
                            ("76561198000000907", "198.18.0.1", "2020-01-01 00:00:00")])
        vpn.refresh_base(conn)
        assert vpn.match(conn) >= 3
        kinds = dict(conn.execute("SELECT ip, kind FROM ip_flags WHERE ip IN ('198.51.100.10','192.0.2.9','192.0.2.50',"
                                  "'203.0.113.70','2001:db8:aa::5')").fetchall())
        assert kinds == {"198.51.100.10": "vpn", "192.0.2.9": "tor", "192.0.2.50": "host", "203.0.113.70": "",
                         "2001:db8:aa::5": "vpn"}

        p = vpn.panel(conn)     # hosting addresses are counted apart, since they're looked up last
        assert (p["total"], p["anon"], p["host"], p["left_other"], p["left_host"], p["left"]) == (7, 3, 1, 3, 1, 4)

        # no key: nothing is asked
        assert vpn.lookup(conn) == (0, "nokey")
        db.set_setting(conn, "proxycheck_key", "pc-test-key-0001")
        # one address per /24, list-settled addresses are skipped, hosting ones and old ones last
        assert vpn.queue(conn, 10) == ["203.0.113.70", "198.18.0.1", "192.0.2.50"]
        db.set_setting(conn, "vpn_skip_host", "1")
        assert vpn.queue(conn, 10) == ["203.0.113.70", "198.18.0.1"]
        assert (vpn.panel(conn)["left_host"], vpn.panel(conn)["left"]) == (0, 3)

        def answer(ip):
            if ip == "203.0.113.70":
                return {"risk": 50, "network": {"range": "203.0.113.0/24", "provider": "Example Hosting", "type": "Hosting"},
                        "detections": {"vpn": True, "hosting": True}, "operator": {"name": "TestVPN"}}
            return {"risk": 0, "network": {"range": "198.18.0.0/15", "type": "Residential"}, "detections": {}}
        fake = _FakeProxycheck(answer)
        db.set_setting(conn, "vpn_budget", "1")
        assert vpn.lookup(conn, fake) == (1, "ok")
        assert fake.calls[0]["params"] == {"key": "pc-test-key-0001", "tag": "0"} and fake.calls[0]["ips"] == ["203.0.113.70"]
        assert vpn.lookup(conn, fake) == (0, "budget") and vpn.used_today(conn) == 1
        vpn.match(conn)
        # the VPN's network range labels the other address in it without asking
        row = conn.execute("SELECT kind, provider, via FROM ip_flags WHERE ip='203.0.113.80'").fetchone()
        assert tuple(row) == ("vpn", "TestVPN", "proxycheck")
        row = conn.execute("SELECT kind, via, pc_risk FROM ip_flags WHERE ip='203.0.113.70'").fetchone()
        assert tuple(row) == ("vpn", "proxycheck", 50)
        db.set_setting(conn, "vpn_budget", "100")
        assert vpn.queue(conn, 10) == ["198.18.0.1"]
        assert vpn.lookup(conn, fake) == (1, "ok")
        vpn.match(conn)
        assert conn.execute("SELECT kind, pc_kind FROM ip_flags WHERE ip='198.18.0.1'").fetchone()[:] == ("", "")
        assert vpn.lookup(conn, fake) == (0, "done")
        # a residential range is never applied to other addresses
        assert conn.execute("SELECT COUNT(*) FROM ip_ranges WHERE source='proxycheck'").fetchone()[0] == 1

        # refused: the reason is proxycheck's, never the key, and a used-up limit waits for proxycheck's new day
        conn.execute("UPDATE ip_flags SET pc_at='2000-01-01 00:00:00' WHERE ip='198.18.0.1'")
        refused = _FakeProxycheck(None, 429, {"status": "denied", "message": "Your daily query limit has been exceeded."})
        with pytest.raises(vpn.LookupFailed) as err:
            vpn.lookup(conn, refused)
        assert "exceeded" in str(err.value) and "pc-test-key" not in str(err.value)
        assert err.value.retry > 3600 or err.value.retry == vpn.seconds_to_reset()
        with pytest.raises(vpn.LookupFailed) as err:
            vpn.lookup(conn, _FakeProxycheck(None, 500, {"status": "error", "message": "Down for maintenance."}))
        assert err.value.retry == 3600

        # attach: the latest IP's label, and other addresses that are VPNs
        players = vpn.attach(conn, [dict(conn.execute("SELECT * FROM players WHERE steam_id='76561198000000902'").fetchone())])
        assert players[0]["vpn"] is None          # only shown while VPN detection is on
        db.set_setting(conn, "vpn_enabled", "1")
        players = vpn.attach(conn, [dict(conn.execute("SELECT * FROM players WHERE steam_id=?", (s,)).fetchone())
                                    for s in ("76561198000000902", "76561198000000903", "76561198000000904")])
        assert players[0]["vpn"]["label"] == "Tor" and players[0]["vpn"]["source"] == "Tor exit list"
        assert players[1]["vpn"]["kind"] == "host" and players[2]["vpn"]["title"] == "VPN: TestVPN · proxycheck.io, risk 50"
        db.set_setting(conn, "vpn_enabled", "")
        _vpn_reset(conn)


def test_vpn_lookups_wait_for_the_lists(monkeypatch):
    from fragdex import vpn
    with db.get_db() as conn:
        _vpn_reset(conn)
        db.set_setting(conn, "proxycheck_key", "pc-test-key-0001")
        assert vpn.lookup_paused(conn) == "waiting"
        assert vpn.lookup(conn, _FakeProxycheck(lambda ip: {})) == (0, "paused")
        u = _vpn_urls()
        import httpx
        monkeypatch.setattr(vpn, "_client", lambda: _FakeLists({url: httpx.ConnectError("down") for urls in u.values() for url in urls}))
        vpn.refresh_base(conn)
        assert vpn.lookup_paused(conn) == "no_lists"
        p = vpn.panel(conn)
        assert p["paused"] == "no_lists" and all(s["error"] for s in p["sources"] if s["on"])
        db.set_setting(conn, "vpn_lookup_anyway", "1")
        assert vpn.lookup_paused(conn) == ""
        db.set_setting(conn, "vpn_lookup_anyway", "")
        for s in ("x4b_vpn", "tor", "x4b_dc"):
            vpn.set_source_enabled(conn, s, False)
        assert vpn.lookup_paused(conn) == ""      # no lists chosen: nothing to wait for
        _vpn_reset(conn)


def test_vpn_pages_api_and_links(client):
    from fragdex import vpn, worker
    assert login(client).status_code == 303
    a, b = "76561198000000931", "76561198000000932"
    with db.get_db() as conn:
        _vpn_reset(conn)
        db.set_setting(conn, "vpn_sightings_mark", str(conn.execute("SELECT MAX(id) FROM sightings").fetchone()[0] or 0))
        for s in ("x4b_vpn", "tor", "x4b_dc"):
            vpn.set_source_enabled(conn, s, False)     # so the worker downloads nothing
        _vpn_players(conn, [(a, "198.51.100.200", "2026-11-01 10:00:00"), (b, "198.51.100.200", "2026-11-01 11:00:00"),
                            (a, "203.0.113.201", "2026-11-02 10:00:00")])
        db.recompute_alts(conn)
        assert conn.execute("SELECT alt_count FROM players WHERE steam_id=?", (a,)).fetchone()[0] == 1

    page = client.get("/admin/settings")
    assert 'id="vpn"' in page.text and "Turn on VPN detection" in page.text and "X4BNet VPN list" in page.text
    assert client.get("/").text.count('class="c-vpn"') == 0      # off: no column
    token = csrf_of(page.text)
    r = client.post("/admin/vpn", data={"csrf": token, "enabled": "1", "no_links": "1", "budget": "500"})
    assert r.status_code == 200 and "VPN detection is on" in r.text
    assert client.post("/admin/vpn", data={"csrf": token, "enabled": "1", "budget": "lots"}).text.count("Enter the number") == 1
    r = client.post("/admin/vpn/upload", data={"csrf": token, "kind": "vpn"},
                    files={"file": ("vpns.txt", b"198.51.100.200\nnonsense\n", "text/plain")})
    assert "Added 1 ranges as VPN. 1 lines weren" in r.text
    with db.get_db() as conn:
        db.set_setting(conn, "vpn_no_links", "1")
        vpn.match(conn)
        assert conn.execute("SELECT kind, via FROM ip_flags WHERE ip='198.51.100.200'").fetchone()[:] == ("vpn", "upload:vpn")
        db.recompute_alts(conn)         # a VPN address no longer links the two
        assert conn.execute("SELECT alt_count FROM players WHERE steam_id=?", (a,)).fetchone()[0] == 0
        assert vpn.budget(conn) == 500

    players = client.get("/?q=Vpn93").text
    assert players.count('<th class="c-vpn">VPN</th>') == 1 and "Uses VPN" in players
    # b's latest address is the VPN, so only b's row has a label; a's earlier VPN address isn't shown in the list
    assert players.count('class="vpn-label vpn-vpn" title="VPN · Uploaded VPN list">VPN</span>') == 1
    rows = {sid: row for sid, row in re.findall(r'href="/player/(\d+)".*?(<td class="c-vpn[^"]*">.*?</td>)', players, re.S)}
    assert "vpn-label" in rows[b] and "vpn-label" not in rows[a] and 'class="c-vpn empty"' in rows[a]
    assert "Vpn931" in client.get("/?vpn=1&q=Vpn93").text
    profile = client.get(f"/player/{a}").text
    assert "<th>VPN</th>" in profile and "A VPN address, ignored for linking" in profile
    csv_text = client.get("/export.csv?q=Vpn932").text
    assert csv_text.splitlines()[0].endswith(",vpn") and csv_text.splitlines()[1].endswith(",VPN")

    key, _ = _create_key(client, name="VPN reader", can_ips="1")
    d = _api(client, key, f"/players/{a}").json()
    assert d["vpn"] is None and d["uses_vpn"] is True
    assert [x["vpn"]["label"] if x["vpn"] else None for x in d["ips"]] == [None, "VPN"]
    d = _api(client, key, "/players?vpn=1&q=Vpn93").json()
    assert {p["steam_id"] for p in d["players"]} == {a, b}
    assert next(p for p in d["players"] if p["steam_id"] == b)["vpn"] == {
        "kind": "vpn", "label": "VPN", "provider": None, "source": "Uploaded VPN list"}

    j = client.get("/admin/settings/vpn.json").json()
    assert set(j) >= {"running", "state"}
    page = client.get("/admin/settings").text
    assert "Uploaded VPN list" in page and "Lookups a day" in page
    r = client.post("/admin/vpn/upload/vpn/delete", data={"csrf": csrf_of(page)})
    assert "Removed the uploaded VPN list" in r.text
    r = client.post("/admin/vpn/key", data={"csrf": csrf_of(page), "proxycheck_key": "bad key!"})
    assert "look like a proxycheck.io key" in r.text
    worker._api_alts_dirty.clear()
    r = client.post("/admin/vpn", data={"csrf": csrf_of(page), "budget": "900"})
    assert "VPN detection is off" in r.text and worker._api_alts_dirty.is_set()
    assert '<th class="c-vpn">' not in client.get("/").text
    with db.get_db() as conn:
        _vpn_reset(conn)


# ---------------------------------------------------------------- update check

class _FakeGithub:
    """Stands in for httpx.Client when asking GitHub for the latest release: a (status, body) or an exception."""
    def __init__(self, answer):
        self.answer, self.urls = answer, []

    def get(self, url):
        self.urls.append(url)
        if isinstance(self.answer, Exception):
            raise self.answer
        status, body = self.answer

        class R:
            status_code = status

            def json(self):
                if body is None:
                    raise ValueError("not JSON")
                return body
        return R()

    def close(self):
        pass


def test_update_versions():
    from fragdex import updates
    assert updates.parse_version("v1.5.0") == (1, 5, 0) and updates.parse_version("1.10.2") == (1, 10, 2)
    assert updates.parse_version("latest") is None
    assert updates.is_newer("v1.10.0", "1.9.9") and not updates.is_newer("1.5.0", "1.5.0")
    assert not updates.is_newer("1.4.9", "1.5.0") and not updates.is_newer("", "1.5.0")


def test_update_check(monkeypatch):
    import httpx
    from fragdex import updates
    saved = dict(updates.state)
    try:
        with db.get_db() as conn:
            fake = _FakeGithub((200, {"tag_name": "v9.0.0", "html_url": "https://github.com/D00MSDAYDEVICE/fragdex/releases/tag/v9.0.0"}))
            assert updates.check(conn, fake) == ""
            assert fake.urls == [updates.LATEST_URL]
            assert updates.state["latest"] == "9.0.0" and updates.status()["available"]
            assert updates.status()["url"].endswith("/releases/tag/v9.0.0")
            assert 4 * 3600 - 60 < updates.due() <= 4 * 3600
            # a failed check keeps what the last good one found
            assert updates.check(conn, _FakeGithub((503, {}))) == "GitHub answered HTTP 503."
            assert updates.state["latest"] == "9.0.0" and updates.status()["error"]
            assert updates.check(conn, _FakeGithub(httpx.ConnectTimeout("slow"))) == "Couldn't reach GitHub: it timed out."
            assert "didn't name" in updates.check(conn, _FakeGithub((200, None)))
            # a link elsewhere is replaced by the releases page, and it all survives a restart
            assert updates.check(conn, _FakeGithub((200, {"tag_name": "v9.1.0", "html_url": "https://example.com/x"}))) == ""
            assert updates.state["url"] == updates.RELEASES_PAGE
            updates.state.update(latest="", url="", checked_at="", error="")
            updates.load(conn)
            assert updates.state["latest"] == "9.1.0" and updates.state["error"] == ""
            # no release published: nothing to offer
            assert updates.check(conn, _FakeGithub((404, {"message": "Not Found"}))) == ""
            assert updates.state["latest"] == "" and not updates.status()["available"]
            assert not updates.status(enabled=False)["available"]
    finally:
        updates.state.update(saved)


def test_update_bell(client, monkeypatch):
    from fragdex import config, updates
    saved = dict(updates.state)
    monkeypatch.setattr(config, "UPDATE_CHECK", True)
    try:
        assert login(client).status_code == 303
        updates.state.update(latest="1.0.0", url="", checked_at="2026-12-03 08:00:00", error="")
        page = client.get("/").text
        assert 'class="pop notify"' in page and "up to date" in page and "Check now" in page
        updates.state.update(latest="99.0.0", url="https://github.com/D00MSDAYDEVICE/fragdex/releases/tag/v99.0.0")
        page = client.get("/tags").text
        assert 'class="pop notify has-update"' in page and "Fragdex 99.0.0 is available" in page
        assert 'href="https://github.com/D00MSDAYDEVICE/fragdex/releases/tag/v99.0.0"' in page

        fake = _FakeGithub((200, {"tag_name": "v99.1.0", "html_url": "https://github.com/D00MSDAYDEVICE/fragdex/releases/tag/v99.1.0"}))
        monkeypatch.setattr(updates, "_client", lambda: fake)
        r = client.post("/admin/updates/check", data={"csrf": csrf_of(page), "next": "/tags"}, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/tags"
        assert "Fragdex 99.1.0 is available" in client.get("/tags").text
        for bad in ("//evil.example", "https://evil.example", "/\\evil"):
            r = client.post("/admin/updates/check", data={"csrf": csrf_of(page), "next": bad}, follow_redirects=False)
            assert r.headers["location"] == "/"

        monkeypatch.setattr(config, "UPDATE_CHECK", False)
        page = client.get("/").text
        assert "has-update" not in page and "Update checks are off" in page
    finally:
        updates.state.update(saved)
