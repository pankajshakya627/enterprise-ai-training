"""Store one-way verifiers for high-entropy staff API keys and current grants."""

from __future__ import annotations

from hashlib import sha256

from pymongo import timeout
from pymongo.read_concern import ReadConcern
from pymongo.write_concern import WriteConcern

from app.core.config import Settings
from app.database.mongo import _database
from app.models.validation import AgentPrincipal, ValidationAccess


def _load_access(settings: Settings, selector: dict[str, str]) -> ValidationAccess | None:
    """Resolve only enabled staff records in the configured institution."""
    with timeout(5):
        collection = _database(settings)[
            settings.mongodb_staff_credentials_collection
        ].with_options(read_concern=ReadConcern("majority"))
        record = collection.find_one(
            {
                "institution": settings.institution,
                **selector,
                "enabled": True,
            }
        )
    if record is None:
        return None
    return ValidationAccess.model_validate(
        {
            "principal_id": record.get("principal_id"),
            "customer_ids": record.get("customer_ids"),
            "can_approve": record.get("can_approve", False),
        }
    )


def load_staff_access(settings: Settings, credential: str) -> ValidationAccess | None:
    """Authenticate a random API key against current grants without environment fallback."""
    return _load_access(settings, {"token_sha256": sha256(credential.encode()).hexdigest()})


def load_staff_principal(settings: Settings, principal_id: str) -> ValidationAccess | None:
    """Recheck the stable owner or reviewer identity before a saved action executes."""
    return _load_access(settings, {"_id": settings.institution + ":" + principal_id})


def seed_staff_credentials(settings: Settings, principals: list[AgentPrincipal]) -> int:
    """Import existing random API keys without rotating identities or restoring revoked grants."""
    with timeout(5):
        collection = _database(settings)[
            settings.mongodb_staff_credentials_collection
        ].with_options(write_concern=WriteConcern(w="majority", j=True))
        collection.create_index([("institution", 1), ("token_sha256", 1)], unique=True)
        inserted = 0
        for principal in principals:
            digest = sha256(principal.token.get_secret_value().encode()).hexdigest()
            key = settings.institution + ":" + principal.principal_id
            previous = collection.find_one({"_id": key})
            if previous is not None and previous["token_sha256"] != digest:
                raise ValueError(
                    "Existing staff identity has a different credential; explicit rotation is required"
                )
            result = collection.update_one(
                {"_id": key},
                {
                    "$setOnInsert": {
                        "institution": settings.institution,
                        "principal_id": principal.principal_id,
                        "token_sha256": digest,
                        "customer_ids": sorted(principal.customer_ids),
                        "can_approve": principal.can_approve,
                        "enabled": True,
                    }
                },
                upsert=True,
            )
            inserted += int(result.upserted_id is not None)
        return inserted
