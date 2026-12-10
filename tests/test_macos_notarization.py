"""Release signing stops before recording an unverified download."""
import json
from pathlib import Path
import subprocess
import sys

import pytest

ROOT = Path(__file__).parents[1]
sys.path.insert(0, str(ROOT / "packaging"))
from macos import notarize

SUBMISSION = "35e5054f-8e74-4a64-8533-6069198f4034"
TEAM = "ABCDEF1234"


@pytest.mark.parametrize("missing", ["MACOS_SIGNING_IDENTITY", "MACOS_TEAM_ID", "MACOS_CERTIFICATE_P12",
                                     "MACOS_CERTIFICATE_PASSWORD", "MACOS_NOTARY_APPLE_ID",
                                     "MACOS_NOTARY_APP_PASSWORD"])
def test_release_build_requires_credentials_before_signing(missing):
    env = dict(RELEASE_TAG="v1.2.3", MACOS_TEAM_ID=TEAM,
               MACOS_SIGNING_IDENTITY=f"Developer ID Application: TuneConsole ({TEAM})",
               MACOS_CERTIFICATE_P12="test", MACOS_CERTIFICATE_PASSWORD="test",
               MACOS_NOTARY_APPLE_ID="test@example.com", MACOS_NOTARY_APP_PASSWORD="test")
    del env[missing]
    completed = subprocess.run(["bash", ROOT / "packaging/macos/build-release.sh"],
                               env=env, capture_output=True, text=True)
    assert completed.returncode != 0
    assert f"Set {missing}" in completed.stderr


@pytest.mark.parametrize("team,identity", [("invalid", "Developer ID Application: TuneConsole (invalid)"),
                                           (TEAM, "Developer ID Installer: TuneConsole (ABCDEF1234)"),
                                           (TEAM, "Developer ID Application: TuneConsole (OTHER12345)")])
def test_release_build_rejects_the_wrong_certificate_kind_or_team(team, identity):
    env = dict(RELEASE_TAG="v1.2.3", MACOS_TEAM_ID=team, MACOS_SIGNING_IDENTITY=identity,
               MACOS_CERTIFICATE_P12="test", MACOS_CERTIFICATE_PASSWORD="test",
               MACOS_NOTARY_APPLE_ID="test@example.com", MACOS_NOTARY_APP_PASSWORD="test")
    completed = subprocess.run(["bash", ROOT / "packaging/macos/build-release.sh"],
                               env=env, capture_output=True, text=True)
    assert completed.returncode != 0
    assert "must name a Developer ID Application certificate for MACOS_TEAM_ID" in completed.stderr
    assert "security:" not in completed.stderr


@pytest.mark.parametrize("arch", ["arm64", "x86_64"])
@pytest.mark.parametrize("failure", [None, "signature", "timestamp", "submission", "submission mismatch", "wait",
                                     "staple", "image assessment", "architecture", "runtime", "app assessment"])
def test_receipt_requires_accepted_notarization_and_verification(tmp_path, monkeypatch, arch, failure):
    dmg = tmp_path / f"TuneConsole-macos-{arch}.dmg"
    dmg.write_bytes(b"signed image before stapling")
    commands = []

    def execute(*args, timeout=None):
        commands.append((args, timeout))
        if args[:2] == ("codesign", "--verify") and failure == "signature":
            raise subprocess.CalledProcessError(1, args)
        if args[:2] == ("codesign", "--display"):
            if failure == "timestamp":
                return "CodeDirectory flags=0x10000(runtime)\n"
            if failure == "runtime" and str(args[-1]).endswith("TuneConsole.app"):
                return "CodeDirectory flags=0x0(none)\nTimestamp=Jan 1, 2026\n"
            return "CodeDirectory flags=0x10000(runtime)\nTimestamp=Jan 1, 2026\n"
        if args[:3] == ("xcrun", "notarytool", "submit"):
            return json.dumps({"id": SUBMISSION})
        if args[:3] == ("xcrun", "notarytool", "wait"):
            if failure == "wait":
                raise subprocess.TimeoutExpired(args, timeout)
            status = "Invalid" if failure == "submission" else "Accepted"
            submission = "45e5054f-8e74-4a64-8533-6069198f4034" if failure == "submission mismatch" else SUBMISSION
            return json.dumps({"id": submission, "status": status})
        if args[:3] == ("xcrun", "stapler", "staple"):
            dmg.write_bytes(dmg.read_bytes() + b" with notarization ticket")
        if args[:3] == ("xcrun", "stapler", "validate") and failure == "staple":
            raise subprocess.CalledProcessError(1, args)
        if args[:2] == ("spctl", "--assess"):
            rejected = failure == "app assessment" and "execute" in args or failure == "image assessment" and "open" in args
            return "source=Unnotarized Developer ID" if rejected else "source=Notarized Developer ID"
        if args[:2] == ("lipo", "-archs"):
            return "unexpected\n" if failure == "architecture" else arch + "\n"
        return ""

    monkeypatch.setattr(notarize, "execute", execute)
    receipt = tmp_path / notarize.receipt_name(arch)
    if failure:
        with pytest.raises((ValueError, subprocess.SubprocessError)):
            notarize.notarize(dmg, arch, TEAM, tmp_path / "signing.keychain")
        assert not receipt.exists()
        if failure in {"submission", "submission mismatch", "wait"}:
            assert any(c[:3] == ("xcrun", "notarytool", "log") for c, _ in commands)
            assert all(c[:2] != ("xcrun", "stapler") for c, _ in commands)
        if failure in {"architecture", "runtime", "app assessment"}:
            assert commands[-1][0][:2] == ("hdiutil", "detach")
        return

    notarize.notarize(dmg, arch, TEAM, tmp_path / "signing.keychain")
    assert notarize.verify_receipt(tmp_path, arch, notarize.image_digest(dmg)) == TEAM
    assert json.loads(receipt.read_text())["submission_id"] == SUBMISSION
    assert len([c for c, _ in commands if c[:2] == ("spctl", "--assess")]) == 2
    wait_cmd, wait_timeout = next((c, t) for c, t in commands if c[:3] == ("xcrun", "notarytool", "wait"))
    assert wait_cmd[wait_cmd.index("--timeout") + 1] == "25m"
    assert wait_timeout == 1560


def test_release_build_keychain_lock_timeout_exceeds_notarization_wait():
    script = (ROOT / "packaging/macos/build-release.sh").read_text(encoding="utf-8")
    assert "security set-keychain-settings -lut 3600" in script
