"""A slab whose certificate is also in another account's active stock (owner decision, 5 Dec 2026).

Duplicates are allowed: any seller can add any slab, card or product whatever
other accounts hold. Nothing is refused and the seller sees nothing extra. After
the slab is added, this check (as the system admin, who can see every account)
looks for the same grader and certificate in another account's active stock. If
it finds one, the new item gets the risk flag CERTIFICATE_ALSO_IN_OTHER_ACCOUNT in
its source record and the founders get an Action Required alert naming both
inventory codes. Best effort and never raises.
"""
from __future__ import annotations

import json
import logging
from typing import Any

from .channel_alerts import CERTIFICATE_ALSO_IN_OTHER_ACCOUNT, _actor, raise_channel_alert
from .db import user_connection

log = logging.getLogger(__name__)

ACTIVE_STATUSES = ("DRAFT", "INSPECTION", "APPROVED", "RESERVED")
OTHERS_SQL = """
select i.inventory_code
from tcg.inventory_items i
where i.id <> $1 and i.owner_id <> $2
  and i.status in ('DRAFT', 'INSPECTION', 'APPROVED', 'RESERVED')
  and i.grading_company is not null and i.certificate_number is not null
  and upper(btrim(i.grading_company)) = upper(btrim($3))
  and regexp_replace(btrim(i.certificate_number), '[[:space:]-]+', '', 'g')
      = regexp_replace(btrim($4), '[[:space:]-]+', '', 'g')
order by i.created_at
limit 5
"""
FLAG_SQL = """
update tcg.inventory_items
set source_record = coalesce(source_record, '{}'::jsonb)
    || jsonb_build_object('risk_flags', coalesce(source_record->'risk_flags', '[]'::jsonb) || $2::jsonb)
where id = $1 and not coalesce(source_record->'risk_flags', '[]'::jsonb) ? 'CERTIFICATE_ALSO_IN_OTHER_ACCOUNT'
"""


def alert_reference(label: str, new_code: str, others: list[str]) -> str:
    """"ACE 590532: INV-NEW also in INV-OLD"; both inventory codes, no account names."""
    return f"{label}: {new_code} also in {', '.join(others)}"


async def check_cross_account_certificate(pool: Any, *, inventory_id: Any, owner_id: Any, inventory_code: str,
                                          grading_company: str, certificate_number: str, label: str) -> bool:
    """Flag the new slab and alert the founders if another account holds the same certificate. Never raises."""
    try:
        actor = _actor()
        if actor is None:
            log.warning("SLAB_CERTIFICATE_CHECK_SKIPPED reason=no_system_admin")
            return False
        async with user_connection(pool, actor, f"slab-certificate:{inventory_id}") as connection:
            others = [str(row["inventory_code"]) for row in await connection.fetch(
                OTHERS_SQL, inventory_id, owner_id, grading_company, certificate_number)]
            if not others:
                return False
            await connection.execute(FLAG_SQL, inventory_id, json.dumps([CERTIFICATE_ALSO_IN_OTHER_ACCOUNT]))
        await raise_channel_alert(pool, CERTIFICATE_ALSO_IN_OTHER_ACCOUNT,
                                  alert_reference(label, inventory_code, others),
                                  metadata={"new_inventory_code": inventory_code, "other_inventory_codes": others})
        return True
    except Exception as exc:  # noqa: BLE001 - never affects the seller's add
        log.warning("SLAB_CERTIFICATE_CHECK_FAILED type=%s", type(exc).__name__)
        return False
