"""Import configured random staff API keys into MongoDB without printing credentials."""

from __future__ import annotations

import structlog

from app.core.config import get_agent_settings, get_settings
from app.core.logging import configure_logging
from app.database.staff_credentials import seed_staff_credentials


def main() -> None:
    """Keep the existing environment copy and provision only missing staff records."""
    settings = get_settings()
    principals = get_agent_settings().agent_principals
    if not principals:
        raise ValueError("Configure named staff credentials before importing")
    configure_logging(settings.log_level)
    inserted = seed_staff_credentials(settings, principals)
    structlog.get_logger().info(
        "staff_credentials_imported", configured=len(principals), inserted=inserted
    )


if __name__ == "__main__":
    main()
