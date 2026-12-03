# Copyright 2025-2026 Thestill
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Spec #121 A3 — Report a mistake: ``POST /api/reports`` and the CLI."""

from __future__ import annotations

import json

import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient

from thestill.models.user import User
from thestill.web.app import create_app
from thestill.web.dependencies import AUTH_COOKIE_NAME

from .test_public_api import GALLOWAY_LINE, _fresh_buckets, _seed_edition_corpus, app_config  # noqa: F401

BODY = {
    "category": "wrong_speaker",
    "podcast_slug": "public-show",
    "episode_slug": "summarised",
    "start_seconds": 120,
    "text": GALLOWAY_LINE,
    "surface": "episode",
    "speaker_name": "Scott Galloway",
    "comment": "That is Ed Elson.",
}


@pytest.fixture
def client(app_config, app_state) -> TestClient:
    app = create_app(app_config)
    app.state.app_state = app_state
    return TestClient(app)


def _sign_in(client: TestClient, app_state, email: str = "reader@example.com") -> User:
    repo = app_state.auth_service.user_repository
    repo.save(User(email=email))
    user = repo.get_by_email(email)
    client.cookies.set(AUTH_COOKIE_NAME, app_state.auth_service.create_jwt(user))
    return user


def test_signed_out_reports_are_refused(client, app_state):
    _seed_edition_corpus(app_state)
    assert client.post("/api/reports", json=BODY).status_code == 401


def test_a_report_is_stored_once_with_the_servers_snapshot(client, app_state, monkeypatch):
    _seed_edition_corpus(app_state)
    sent = []
    monkeypatch.setattr(app_state.report_service, "_alerts", type("A", (), {"send": lambda self, m: sent.append(m)})())
    user = _sign_in(client, app_state)

    response = client.post("/api/reports", json=BODY)
    assert response.status_code == 200, response.text
    first = response.json()
    assert first["duplicate"] is False

    stored = app_state.report_service.list("open")
    assert len(stored) == 1
    row = stored[0]
    assert row["user_id"] == str(user.id)
    assert row["target_kind"] == "public_quote" and row["category"] == "wrong_speaker"
    assert row["anchor"]["start_ms"] == 120_000 and row["anchor"]["surface"] == "episode"
    assert row["context"]["episode_title"] == "Episode 1"
    assert row["context"]["episode_path"] == "/podcasts/public-show/episodes/summarised"
    assert row["comment"] == "That is Ed Elson."
    assert [m.kind for m in sent] == ["quote_report"]
    assert "thestill reports list" in sent[0].text

    # The same quote and reason again is the same report.
    again = client.post("/api/reports", json=BODY).json()
    assert (again["id"], again["duplicate"]) == (first["id"], True)
    # Another reason is another report.
    other = client.post("/api/reports", json={**BODY, "category": "relayed"}).json()
    assert other["id"] != first["id"]


@pytest.mark.parametrize(
    "change, status",
    [
        ({"category": "rude"}, 422),
        ({"surface": "inbox"}, 422),
        ({"text": ""}, 422),
        ({"episode_slug": "no-summary"}, 404),
        ({"podcast_slug": "hidden-show", "episode_slug": "hidden-episode"}, 404),
        ({"episode_slug": "nope"}, 404),
    ],
)
def test_bad_reports_are_refused(client, app_state, change, status):
    _seed_edition_corpus(app_state)
    _sign_in(client, app_state)
    assert client.post("/api/reports", json={**BODY, **change}).status_code == status
    assert app_state.report_service.list() == []


def test_reports_per_day_limit(client, app_state, monkeypatch):
    _seed_edition_corpus(app_state)
    _sign_in(client, app_state)
    monkeypatch.setattr(app_state.report_service, "_per_day", 2)
    for second in (120, 121):
        assert client.post("/api/reports", json={**BODY, "start_seconds": second}).status_code == 200
    refused = client.post("/api/reports", json={**BODY, "start_seconds": 122})
    assert refused.status_code == 429
    assert "2 reports today" in refused.json()["error"]
    assert refused.headers["Retry-After"] == "3600"


def test_cli_lists_and_resolves_reports(client, app_state, monkeypatch):
    from thestill import cli as cli_module

    _seed_edition_corpus(app_state)
    _sign_in(client, app_state)
    report_id = client.post("/api/reports", json=BODY).json()["id"]
    monkeypatch.setattr(cli_module, "_report_service", lambda ctx: app_state.report_service)
    monkeypatch.setenv("STORAGE_PATH", str(app_state.config.storage_path))
    monkeypatch.setenv("DATABASE_URL", "")

    runner = CliRunner()
    listed = runner.invoke(cli_module.main, ["reports", "list", "--status", "open", "--json"])
    assert listed.exit_code == 0, listed.output
    # Loading the config prints its own lines first; the JSON is the last.
    (row,) = json.loads(listed.stdout.strip().splitlines()[-1])
    assert (row["id"], row["category"], row["speaker"]) == (report_id, "wrong_speaker", "Scott Galloway")
    assert row["where"].endswith("/podcasts/public-show/episodes/summarised#t=120")

    done = runner.invoke(cli_module.main, ["reports", "resolve", report_id, "--status", "fixed", "--note", "Renamed"])
    assert done.exit_code == 0, done.output
    again = runner.invoke(cli_module.main, ["reports", "resolve", report_id, "--status", "fixed"])
    assert again.exit_code == 1
    assert app_state.report_service.list("open") == []
