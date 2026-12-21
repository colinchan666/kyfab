#!/usr/bin/env python3
"""Seed the development enterprise used by the M1 Keycloak smoke login.

Run with the control-plane environment and the ignored .env.m1 loaded:

    cd apps/control-plane
    set -a && source .env.m1 && set +a
    uv run python ../../deploy/vm/keycloak/seed-dev-enterprise.py

The enterprise slug and allowed email domain come from the M1 settings.
"""

from __future__ import annotations

import asyncio
import os

from sqlalchemy import select

from kyfab.core.config import Settings
from kyfab.core.database import create_database
from kyfab.core.ids import new_id
from kyfab.modules.iam.models import Enterprise


async def main() -> None:
    slug = os.getenv("KYFAB_M1_ENTERPRISE_SLUG", "kyfab-dev")
    email = os.getenv("KYFAB_M1_USER_EMAIL", "ada@example.com")
    name = os.getenv("KYFAB_M1_ENTERPRISE_NAME", "Kyfab M1 Dev")
    if "@" not in email:
        raise RuntimeError("KYFAB_M1_USER_EMAIL must contain an email domain")
    domain = email.rsplit("@", 1)[1].strip().lower()
    if not domain:
        raise RuntimeError("KYFAB_M1_USER_EMAIL has an empty domain")

    settings = Settings(environment=os.getenv("KYFAB_ENVIRONMENT", "local"), _env_file=None)
    database = create_database(settings)
    try:
        async with database.session_factory() as session:
            enterprise = await session.scalar(select(Enterprise).where(Enterprise.slug == slug))
            if enterprise is None:
                enterprise = Enterprise(id=new_id(), name=name, slug=slug)
                session.add(enterprise)
            enterprise.name = name
            enterprise.status = "active"
            current = dict(enterprise.settings or {})
            current["sso"] = {"allowed_email_domains": [domain], "auto_provision": True}
            enterprise.settings = current
            await session.commit()
            print(f"seeded enterprise {enterprise.slug} for verified {domain} accounts")
    finally:
        await database.dispose()


if __name__ == "__main__":
    asyncio.run(main())
