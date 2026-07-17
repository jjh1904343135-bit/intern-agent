from pathlib import Path


def test_business_code_does_not_call_provider_generation_directly() -> None:
    app_root = Path(__file__).resolve().parents[2] / "app"
    offenders: list[str] = []
    for path in app_root.rglob("*.py"):
        relative = path.relative_to(app_root).as_posix()
        if relative.startswith("core/providers/"):
            continue
        source = path.read_text(encoding="utf-8")
        if "provider.generate(" in source or "provider.stream_generate(" in source:
            offenders.append(relative)

    assert offenders == []
