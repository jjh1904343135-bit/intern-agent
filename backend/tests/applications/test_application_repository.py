from __future__ import annotations

from app.repositories.application_repository import ApplicationRepository


class _FakeSession:
    def __init__(self) -> None:
        self.added = []
        self.commit_calls = 0
        self.flush_calls = 0
        self.refresh_calls = 0

    def add(self, value):
        self.added.append(value)

    def commit(self):
        self.commit_calls += 1

    def flush(self):
        self.flush_calls += 1

    def refresh(self, value):
        self.refresh_calls += 1


def test_create_application_leaves_commit_to_service_layer() -> None:
    session = _FakeSession()
    repository = ApplicationRepository(session)  # type: ignore[arg-type]

    application = repository.create(
        user_id="00000000-0000-0000-0000-000000000001",
        job_id="00000000-0000-0000-0000-000000000002",
        resume_id=None,
    )

    assert application.resume_id is None
    assert application.applied_at is None
    assert session.flush_calls == 1
    assert session.refresh_calls == 1
    assert session.commit_calls == 0
