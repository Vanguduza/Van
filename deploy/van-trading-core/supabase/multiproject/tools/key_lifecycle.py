"""Offline, project-scoped API credential lifecycle verification.

This module verifies an independently prepared service-role renewal. It never
issues keys, writes credentials, mutates a deployment, or authorizes rollout.
The gateway and all dependent services must be switched coherently by their
existing native owners, followed by actual functional acceptance.
"""
from __future__ import annotations

import argparse
import base64
import hmac
import json
import pathlib
import time

import bootstrap as b
import shared_storage as storage
import recovery


def _claims(key: str) -> dict:
    # Signatures and project/role scope are checked first by the shared validator.
    part = key.split(".")[1]
    return json.loads(
        base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)),
        object_pairs_hook=b.render.unique_object,
    )


def _timestamps(claims: dict, now: int) -> tuple[int, int]:
    issued, expires = claims.get("iat"), claims.get("exp")
    if (
        type(issued) is not int
        or type(expires) is not int
        or not 0 <= issued <= now
        or not issued < expires <= 253402300799
        or expires <= now
    ):
        raise ValueError("API_KEY_LIFETIME_INVALID")
    return issued, expires


def verify_service_renewal(
    project: dict,
    previous: dict,
    replacement: dict,
    *,
    minimum_old_remaining_seconds: int,
    minimum_new_remaining_seconds: int,
) -> dict:
    """Return only non-secret lifecycle metadata for a staged replacement.

    The overlap budget is time available to complete coordinated maintenance,
    NOT evidence that the installed gateway accepts two keys simultaneously.
    Existing project signing material, public anon key and user JWT contract
    must remain unchanged. Live readiness and release authorization are false.
    """
    storage.tenant_id(project)
    for budget in (minimum_old_remaining_seconds, minimum_new_remaining_seconds):
        if type(budget) is not int or not 300 <= budget <= b.DEFAULT_API_KEY_DAYS * 86400:
            raise ValueError("API_KEY_RENEWAL_BUDGET_INVALID")

    required = {"project_uuid", "jwt_secret", "anon_key", "service_role_key"}
    if any(not isinstance(c, dict) or set(c) != required for c in (previous, replacement)):
        raise ValueError("API_KEY_RENEWAL_EXACT_CREDENTIAL_FIELDS_REQUIRED")
    ident = project["project_uuid"]
    if any(c["project_uuid"] != ident for c in (previous, replacement)):
        raise ValueError("API_KEY_RENEWAL_PROJECT_MISMATCH")

    storage.validate_credential_keys(project, previous)
    storage.validate_credential_keys(project, replacement)
    if not hmac.compare_digest(previous["jwt_secret"], replacement["jwt_secret"]):
        raise ValueError("API_KEY_RENEWAL_SIGNER_CHANGED")
    if not hmac.compare_digest(previous["anon_key"], replacement["anon_key"]):
        raise ValueError("API_KEY_RENEWAL_PUBLIC_KEY_CHANGED")
    if hmac.compare_digest(previous["service_role_key"], replacement["service_role_key"]):
        raise ValueError("API_KEY_RENEWAL_NOT_A_NEW_KEY")

    now = int(time.time())
    _, public_expires = _timestamps(_claims(previous["anon_key"]), now)
    old_iat, old_exp = _timestamps(_claims(previous["service_role_key"]), now)
    new_iat, new_exp = _timestamps(_claims(replacement["service_role_key"]), now)
    if not new_iat > old_iat or not new_exp > old_exp:
        raise ValueError("API_KEY_RENEWAL_NOT_FORWARD")
    if new_exp - new_iat > b.DEFAULT_API_KEY_DAYS * 86400:
        raise ValueError("API_KEY_RENEWAL_PRIVILEGED_LIFETIME_EXCEEDED")
    if min(old_exp, public_expires) - now < minimum_old_remaining_seconds:
        raise ValueError("API_KEY_RENEWAL_INSUFFICIENT_OLD_RUNWAY")
    if min(new_exp, public_expires) - now < minimum_new_remaining_seconds:
        raise ValueError("API_KEY_RENEWAL_INSUFFICIENT_NEW_RUNWAY")

    return {
        "schema_version": 1,
        "kind": "PROJECT_SERVICE_KEY_RENEWAL_CANDIDATE",
        "project_uuid": ident,
        "observed_at": now,
        "public_anon_expires_at": public_expires,
        "previous_service_expires_at": old_exp,
        "replacement_service_expires_at": new_exp,
        "previous_service_remaining_seconds": old_exp - now,
        "replacement_service_remaining_seconds": new_exp - now,
        "public_key_preserved": True,
        "signer_preserved": True,
        "coordinated_activation_required": True,
        "online_rotation_qualified": False,
        "production_deploy_authorized": False,
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", required=True, type=pathlib.Path)
    parser.add_argument("--project", required=True)
    parser.add_argument("--previous", required=True, type=pathlib.Path)
    parser.add_argument("--replacement", required=True, type=pathlib.Path)
    parser.add_argument("--minimum-old-remaining-seconds", required=True, type=int)
    parser.add_argument("--minimum-new-remaining-seconds", required=True, type=int)
    parser.add_argument("--out", required=True, type=pathlib.Path)
    args = parser.parse_args(argv)
    try:
        projects, _ = b.render.load_manifest(args.manifest)
        matched = [p for p in projects if p["slug"] == args.project]
        if len(matched) != 1:
            raise ValueError("EXACT_PROJECT_REQUIRED")
        previous = recovery.load_private_json(args.previous)
        replacement = recovery.load_private_json(args.replacement)
        result = verify_service_renewal(
            matched[0], previous, replacement,
            minimum_old_remaining_seconds=args.minimum_old_remaining_seconds,
            minimum_new_remaining_seconds=args.minimum_new_remaining_seconds,
        )
        b.render.write_bundle(args.out, {
            "service-key-renewal-candidate.json":
                json.dumps(result, sort_keys=True, indent=2, allow_nan=False) + "\n"
        })
        print("SERVICE_KEY_RENEWAL_CANDIDATE_VERIFIED_NOT_DEPLOYED")
        return 0
    except (ValueError, TypeError, KeyError, OSError, OverflowError, AttributeError):
        # Never disclose raw inputs, JWTs, signing material or exception messages.
        print("SERVICE_KEY_RENEWAL_CANDIDATE_REJECTED")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
