"""Which other sites a browser lets read Sazed's answers."""

from app.config import Settings


def test_only_local_dev_servers_are_trusted_by_default():
    default = Settings.model_fields["allowed_origins"].default
    assert default == ["http://localhost:3000", "http://localhost:3001"]
