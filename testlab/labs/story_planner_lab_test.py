from fastapi.testclient import TestClient
import pytest

from testlab.server import _story_planner_runs, app
from unittest.mock import MagicMock
from providers.text_response_provider import TextResponseRequest, TextResponseResult
from components.story.planner_batch import PlannerDecision
from components.story.recorder_batch import RecorderDecision
from components.story.story_session import StoryRole, StorySession

pytestmark = pytest.mark.usefixtures("offline_lab_text_providers")


def offline_planner(
    session: StorySession, role: StoryRole, prompt: str, *, timeout: float = 60.0, stage_id: str = "",
) -> str:
    if role == "planner":
        return "No planning changes."
    raise AssertionError("The responder is mocked separately in this test.")


def test_story_planner_lab_routes_create_isolated_session() -> None:
    client = TestClient(app)

    index = client.get("/")
    assert index.status_code == 200
    assert "Narratron Test Lab" in index.text
    assert 'href="/story-planner"' in index.text

    page = client.get("/story-planner")
    assert page.status_code == 200
    assert "Story Planner Lab" in page.text
    assert "Callback queue" in page.text

    created = client.post(
        "/api/story-planner/sessions",
        json={"planner_model": "gemini-3.8-flash", "nodes_ahead": 2},
    )
    assert created.status_code == 200
    payload = created.json()
    assert payload["events"] == []
    assert payload["state"]["characters"] == []

    fetched = client.get(f"/api/story-planner/sessions/{payload['id']}")
    assert fetched.status_code == 200
    assert fetched.json()["id"] == payload["id"]


def test_story_planner_lab_submits_action_and_records_event(offline_lab_text_providers: MagicMock) -> None:
    def generate(request: TextResponseRequest) -> TextResponseResult:
        if request.response_schema is PlannerDecision:
            return TextResponseResult(text='{"updates":[],"scratchpad":null}', provider="test", model="test")
        if request.response_schema is RecorderDecision:
            return TextResponseResult(text='{"updates":[],"reference_updates":[]}', provider="test", model="test")
        raise AssertionError(f"Unexpected response_schema: {request.response_schema}")

    offline_lab_text_providers.generate.side_effect = generate
    from unittest.mock import patch

    client = TestClient(app)
    created = client.post(
        "/api/story-planner/sessions",
        json={"planner_model": "gemini-3.8-flash", "nodes_ahead": 2},
    )
    assert created.status_code == 200
    session_id = created.json()["id"]

    mock_reaction = {
        "narration": "The shadows part as you step forward.",
        "dialogue": [],
        "manifested_characters": [],
        "planning_signals": [
            "A door may creak open ahead.",
            "Footsteps are approaching in the distance.",
        ],
    }

    with (
        patch(
            "components.story.story_response_module.StoryResponseModule._generate_response",
            return_value=mock_reaction,
        ) as mock_run,
        patch.object(StorySession, "run", offline_planner),
    ):
        submitted = client.post(
            f"/api/story-planner/sessions/{session_id}/actions",
            json={"action": "I step into the hallway.", "nudge": "An ominous chill fills the air"},
        )
        assert submitted.status_code == 200
        assert submitted.json()["acknowledgement"]["status"] == "processing"

        # Deterministically release the production collection window.
        tools = _story_planner_runs[session_id]["tools"]
        assert tools.wait_for_pending_events(3)
        res = client.get(f"/api/story-planner/sessions/{session_id}")
        assert res.status_code == 200
        data = res.json()

        assert len(data["events"]) == 1
        assert data["events"][0]["result"]["narration"] == mock_reaction["narration"]
        mock_run.assert_called_once_with("I step into the hallway.", nudge="An ominous chill fills the air")
        tools.close()
