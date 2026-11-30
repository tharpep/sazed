import pytest

from app.notes import projects
from app.notes.projects import as_topic, project_topics


@pytest.mark.parametrize(
    "title, topic",
    [
        ("Agent config (ai-context)", "Agent config"),
        ("Homelab services", "Homelab services"),
        ("Notes / journal", None),
        ("x" * 41, None),
    ],
)
def test_as_topic(title, topic):
    assert as_topic(title) == topic


async def test_project_topics_cleans_and_dedupes(monkeypatch):
    class Pool:
        async def fetch(self, sql):
            assert "state = 'active'" in sql
            return [{"title": "Finance"}, {"title": "Finance (old)"}, {"title": "A/B"}]

    monkeypatch.setattr(projects, "get_pool", lambda: Pool())
    assert await project_topics() == ["Finance"]


async def test_project_topics_without_a_database_is_empty(monkeypatch):
    def no_pool():
        raise RuntimeError("Database pool not initialized")

    monkeypatch.setattr(projects, "get_pool", no_pool)
    assert await project_topics() == []
