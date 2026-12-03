"""Clients' connections to outside tools: Zoho CRM and HubSpot (leads in, call results back), Google
Sheets (leads in, call results back), and Google Calendar or Calendly (agents check availability and
book).

oauth     connect / refresh / disconnect (N3X's own OAuth apps; clients just sign in)
zoho      Zoho CRM API: import leads, write back status, notes and fields
hubspot   HubSpot API: import contacts (all or one list), log calls, Lead status, fields, tasks, deals
google    Google Sheets and Calendar APIs
calendly  Calendly API: event types, free times, booking
sync      the background job: imports every few minutes, and the write-back queue
"""
