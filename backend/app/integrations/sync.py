"""The integrations background job (started in app.main), every TICK_SECS:
- imports from each connected Zoho CRM, HubSpot, Salesforce, Bitrix24 and Google Sheet every
  SYNC_INTERVAL_SECS (and HubSpot / Bitrix24 soon after one of their webhooks says something changed);
- runs due write-back jobs (call results to Zoho / HubSpot / Salesforce / Bitrix24 / the sheet) and Slack posts,
  retrying failures a few times;
- queues each Slack workspace's daily summary when its time comes.

enqueue_write_back() is called when a call's analysis is ready, and when a campaign gives up on a
lead. Jobs live in the database (SyncJob), so they survive restarts and provider outages.
"""

import asyncio
from datetime import timedelta

from loguru import logger
from sqlmodel import Session, select

from app.core import config
from app.core.db import CallSession, Integration, Lead, SyncJob, engine
from app.integrations import bitrix24, google, hubspot, salesforce, slack, zoho
from app.integrations.oauth import PROVIDERS, ReconnectNeeded
from app.outreach.leads import aware, display_name, now

TICK_SECS = 20
RETRY_DELAYS = (60, 300, 1800)  # then the job is marked failed
IMPORTERS = {
    "zoho_crm": zoho.import_leads,
    "hubspot": hubspot.import_contacts,
    "salesforce": salesforce.import_leads,
    "bitrix24": bitrix24.import_records,
    "google_sheets": google.import_rows,
}
# CRMs that also take leads from nowhere else (inbound callers, leads added here), if the client lets them.
ADDS_OTHER_LEADS = ("hubspot", "salesforce", "bitrix24")


def _destination(lead: Lead) -> str:
    """Where the lead's call results go: its CRM or sheet, or "" (maybe HubSpot, Salesforce or Bitrix24, see below)."""
    if lead.external_id.startswith("zoho:"):
        return "zoho_crm"
    if lead.external_id.startswith("hubspot:"):
        return "hubspot"
    if lead.external_id.startswith("salesforce:"):
        return "salesforce"
    if lead.external_id.startswith("bitrix24:"):
        return "bitrix24"
    if lead.source == "sheets":
        return "google_sheets"
    return ""


def enqueue_write_back(db: Session, lead: Lead, call_id: str, kind: str) -> None:
    """Queue the call result for the lead's CRM or sheet (if the client has one connected). Leads
    from nowhere else (inbound callers, leads added here) go to HubSpot, Salesforce or Bitrix24 if
    the client lets it add them (the one connected first, if several are). The caller commits."""
    provider = _destination(lead)
    other = not provider and not lead.external_id and lead.source not in ("crm", "sheets")
    if other and kind != "call_result":
        return  # never answered and not in a CRM: nothing worth adding a record for
    if other:
        crms = db.exec(
            select(Integration).where(Integration.client_id == lead.client_id, Integration.provider.in_(ADDS_OTHER_LEADS), Integration.status == "connected").order_by(Integration.created_at)
        ).all()
        integration = next((i for i in crms if (i.settings or {}).get("add_other_leads", True)), None)
    elif provider:
        integration = db.exec(select(Integration).where(Integration.client_id == lead.client_id, Integration.provider == provider)).first()
    else:
        return
    if integration is None:
        return
    db.add(SyncJob(client_id=lead.client_id, integration_id=integration.id, lead_id=lead.id, call_id=call_id, kind=kind))


def _fail_connection(db: Session, integration: Integration, message: str) -> None:
    integration.status = "error"
    integration.last_error = message[:500]
    db.add(integration)
    slack.notify_alert(db, integration.client_id, integration, message)
    db.commit()


async def sync_now(db: Session, integration: Integration) -> dict:
    """Import from one connection now. Records the result or the error on the integration."""
    importer = IMPORTERS.get(integration.provider)
    if importer is None:
        return {}
    try:
        result = await importer(db, integration)
    except ReconnectNeeded as e:
        db.rollback()
        db.refresh(integration)
        _fail_connection(db, integration, str(e))
        raise
    except Exception as e:
        db.rollback()
        db.refresh(integration)
        integration.last_sync_at = now()
        integration.last_error = str(e)[:500]
        db.add(integration)
        db.commit()
        raise
    db.refresh(integration)
    integration.last_sync_at = now()
    integration.last_sync_result = result
    integration.last_error = ""
    integration.status = "connected"
    db.add(integration)
    db.commit()
    if result.get("added"):
        logger.info(f"{integration.provider} sync for client {integration.client_id}: {result}")
    return result


async def run_job(db: Session, job: SyncJob) -> None:
    integration = db.get(Integration, job.integration_id)
    lead = db.get(Lead, job.lead_id)
    call = db.get(CallSession, job.call_id) if job.call_id else None
    job.attempts += 1
    job.updated_at = now()
    progress = dict(job.progress or {})
    try:
        if integration is not None and integration.provider == "slack":
            message = await slack.deliver(db, integration, job, progress)
        elif integration is None or lead is None:
            raise LookupError("The connection or the lead was removed.")
        elif integration.provider == "hubspot":
            message = await hubspot.write_back(db, integration, lead, call, job.kind, progress)
        elif integration.provider == "salesforce":
            message = await salesforce.write_back(db, integration, lead, call, job.kind, progress)
        elif integration.provider == "bitrix24":
            message = await bitrix24.write_back(db, integration, lead, call, job.kind, progress)
        else:
            writer = zoho.write_back if integration.provider == "zoho_crm" else google.write_back_row
            message = await writer(db, integration, lead, call, job.kind)
        job.message = message[:500]
        job.status = "done"
    except (ReconnectNeeded, LookupError) as e:
        job.status, job.message = "failed", str(e)[:500]
        if isinstance(e, ReconnectNeeded) and integration is not None:
            _fail_connection(db, integration, str(e))
    except Exception as e:
        job.message = str(e)[:500]
        if job.attempts > len(RETRY_DELAYS):
            job.status = "failed"
        else:
            job.next_at = now() + timedelta(seconds=RETRY_DELAYS[job.attempts - 1])
        logger.warning(f"Write-back {job.id} attempt {job.attempts} failed: {e}")
    job.progress = progress  # steps that succeeded aren't repeated on a retry
    db.add(job)
    if job.status == "failed" and integration is not None and integration.provider != "slack" and integration.status == "connected":
        name = PROVIDERS[integration.provider]["name"]
        who = display_name(lead) if lead is not None else "a lead"
        slack.notify_alert(db, integration.client_id, integration, f"A call result for {who} couldn't be sent to {name}: {job.message}")
    db.commit()


async def tick() -> None:
    stamp = now()
    with Session(engine) as db:
        for integration in db.exec(select(Integration).where(Integration.status == "connected", Integration.provider.in_(tuple(IMPORTERS)))).all():
            last = aware(integration.last_sync_at)
            if last is None or (stamp - last).total_seconds() >= config.SYNC_INTERVAL_SECS or hubspot.sync_due(integration, stamp) or bitrix24.sync_due(integration, stamp):
                try:
                    await sync_now(db, integration)
                except Exception as e:
                    logger.warning(f"{integration.provider} sync failed for client {integration.client_id}: {e}")
        slack.queue_digests(db)
        jobs = db.exec(select(SyncJob).where(SyncJob.status == "pending").order_by(SyncJob.next_at).limit(20)).all()
        for job in jobs:
            if aware(job.next_at) <= stamp:
                await run_job(db, job)


async def run_forever() -> None:
    logger.info(f"Integrations sync started (imports every {config.SYNC_INTERVAL_SECS}s)")
    while True:
        try:
            await tick()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Integrations sync tick failed")
        await asyncio.sleep(TICK_SECS)
