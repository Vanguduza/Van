from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
INSTALLER = ROOT / "tools/runtime/install_van_gateway_service.sh"


def test_gateway_runtime_stages_browser_policy_governance_and_certification():
    text = INSTALLER.read_text(encoding="utf-8")
    assert 'cp -a "$ROOT/config" "$STAGE/config"' in text
    assert 'cp -a "$ROOT/docs/decisions" "$STAGE/docs/decisions"' in text
    assert 'cp -a "$ROOT/tools/certification" "$STAGE/tools/certification"' in text


def test_gateway_runtime_keeps_decision_artifacts_in_runtime_root():
    text = INSTALLER.read_text(encoding="utf-8")
    assert 'install -d "$STAGE/docs" "$STAGE/tools"' in text
    assert '$STAGE/backend/docs' not in text


def test_browser_core_reference_staging():
    """Copy only the expected references, and fail closed if a source is absent."""
    import hashlib
    import os
    import subprocess
    import tempfile

    text = INSTALLER.read_text(encoding="utf-8")
    begin = text.index("# Stage the exact source references")
    end = text.index("\ndone\n", begin) + len("\ndone\n")
    block = text[begin:end]
    paths = (
        "deploy/van-browser-core/browser/harness_service.py",
        "deploy/van-browser-core/browser/egress_proxy.py",
        "deploy/van-browser-core/firewall/van-browser-core.nft",
    )
    with tempfile.TemporaryDirectory() as tmp:
        root, stage = Path(tmp) / "source", Path(tmp) / "stage"
        for name in paths:
            target = root / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(name.encode())
        unrelated = root / "deploy/van-browser-core/private-unrelated.txt"
        unrelated.write_text("not a release reference", encoding="utf-8")
        env = {"PATH": os.defpath, "ROOT": str(root), "STAGE": str(stage)}
        subprocess.run(["bash", "-eu", "-c", block], env=env, check=True)
        assert {str(p.relative_to(stage)) for p in stage.rglob("*") if p.is_file()} == set(paths)
        for name in paths:
            assert hashlib.sha256((stage / name).read_bytes()).digest() == hashlib.sha256((root / name).read_bytes()).digest()
        (root / paths[-1]).unlink()
        result = subprocess.run(["bash", "-eu", "-c", block], env=env, capture_output=True)
        assert result.returncode != 0
        assert paths[-1].encode() in result.stderr
    assert '"docs", "tools", "deploy")' in text
