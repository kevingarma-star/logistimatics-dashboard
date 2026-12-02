#!/usr/bin/env python3
"""
enrich_churn_insights.py

For each team-initiated (GPX admin) cancellation in subscription_cancellations
that has no row yet in cancellation_conversation_insights:

  1. Search Intercom for the customer contact by email
  2. Find the conversation closest to the cancellation date (within 90 days before)
  3. Send conversation text to Claude Haiku to extract structured insights
  4. Insert into cancellation_conversation_insights

Usage:
    python enrich_churn_insights.py
    python enrich_churn_insights.py --limit 50     # process only N records (dry-run / test)
    python enrich_churn_insights.py --dry-run       # print what would happen, no writes

Prerequisites (Supabase SQL editor):
    ALTER TABLE cancellation_conversation_insights
      ADD CONSTRAINT uq_insights_cancellation UNIQUE (cancellation_id);
"""

import json
import re
import time
import sys
import argparse
import urllib.request
import urllib.error
from datetime import datetime, timezone

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
with open('server_config.json') as f:
    _srv = json.load(f)
with open('supabase_config.json') as f:
    _sb = json.load(f)

ANTHROPIC_KEY   = _srv['ANTHROPIC_API_KEY']
INTERCOM_TOKEN  = _srv['INTERCOM_TOKEN']
SB_URL          = _sb['url']
SB_ANON_KEY     = _sb['key']
# Service role key bypasses RLS — required for writes (cancellation_conversation_insights
# has RLS enabled; anon key is read-only).  Add "SUPABASE_SERVICE_KEY" to server_config.json.
SB_SERVICE_KEY  = _srv.get('SUPABASE_SERVICE_KEY') or _sb.get('service_key') or SB_ANON_KEY

INTERCOM_HEADERS = {
    'Authorization': f'Bearer {INTERCOM_TOKEN}',
    'Accept': 'application/json',
    'Content-Type': 'application/json',
}

SB_READ_HEADERS = {
    'apikey': SB_ANON_KEY,
    'Authorization': f'Bearer {SB_ANON_KEY}',
}

SB_WRITE_HEADERS = {
    'apikey': SB_SERVICE_KEY,
    'Authorization': f'Bearer {SB_SERVICE_KEY}',
    'Content-Type': 'application/json',
    'Prefer': 'resolution=ignore-duplicates',
}

# Intercom workspace slug — used to build conversation URLs
INTERCOM_WORKSPACE = 'py5j5uyx'

# Reason categories — must match the CHECK constraint on reason_category
REASON_CATEGORIES = [
    'No longer needed',
    'Price / cost',
    'Device issue / not working',
    'Coverage / accuracy',
    'Switched competitor',
    'Vehicle / asset sold',
    'Business closed',
    'Billing problem',
    'Moving to different plan/device',
    'Other',
]

# ---------------------------------------------------------------------------
# Utilities
# ---------------------------------------------------------------------------

def strip_html(text):
    if not text:
        return ''
    text = re.sub(r'<br\s*/?>', '\n', text, flags=re.IGNORECASE)
    text = re.sub(r'<[^>]+>', ' ', text)
    text = re.sub(r'[ \t]+', ' ', text)
    return text.strip()


def _request(method, url, headers, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            content = r.read()
            return json.loads(content) if content else {}
    except urllib.error.HTTPError as e:
        if e.code == 409:  # duplicate key — conversation already linked, skip
            return {}
        err_body = e.read().decode(errors='replace')
        raise RuntimeError(f'HTTP {e.code} from {url}: {err_body[:300]}')


def sb_get(path, params=''):
    url = f'{SB_URL}/rest/v1/{path}{"?" + params if params else ""}'
    return _request('GET', url, SB_READ_HEADERS)


def sb_insert(table, row):
    return _request('POST', f'{SB_URL}/rest/v1/{table}', SB_WRITE_HEADERS, row)


def intercom_post(path, payload):
    return _request('POST', f'https://api.intercom.io/{path}', INTERCOM_HEADERS, payload)


def intercom_get(path):
    req = urllib.request.Request(
        f'https://api.intercom.io/{path}',
        headers={k: v for k, v in INTERCOM_HEADERS.items() if k != 'Content-Type'},
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        err_body = e.read().decode(errors='replace')
        raise RuntimeError(f'HTTP {e.code}: {err_body[:300]}')

# ---------------------------------------------------------------------------
# Intercom helpers
# ---------------------------------------------------------------------------

# Cache contact lookups to avoid repeated API calls for the same email
_contact_cache = {}

def find_contact_id(email, subscription_id):
    """Return best-match Intercom contact ID for the email, or None."""
    cache_key = email.lower()
    if cache_key in _contact_cache:
        return _contact_cache[cache_key]

    result = intercom_post('contacts/search', {
        'query': {'field': 'email', 'operator': '=', 'value': email},
    })
    contacts = result.get('data', [])
    if not contacts:
        _contact_cache[cache_key] = None
        return None

    # Prefer the contact whose external_id matches the subscription_id
    for c in contacts:
        if str(c.get('external_id', '')) == str(subscription_id):
            _contact_cache[cache_key] = c['id']
            return c['id']

    # Fall back: pick the contact that was most recently active
    best = max(contacts, key=lambda c: c.get('updated_at', 0))
    _contact_cache[cache_key] = best['id']
    return best['id']


def find_best_conversation(contact_id, initiated_ts):
    """
    Search for a conversation linked to contact_id that was created within
    90 days before (or up to 7 days after) the cancellation date.
    Returns the conversation summary dict closest in time, or None.
    """
    window_start = int(initiated_ts) - 90 * 86400
    window_end   = int(initiated_ts) + 7  * 86400

    result = intercom_post('conversations/search', {
        'query': {
            'operator': 'AND',
            'value': [
                {'field': 'contact_ids',  'operator': '=', 'value': contact_id},
                {'field': 'created_at',   'operator': '>',  'value': window_start},
                {'field': 'created_at',   'operator': '<',  'value': window_end},
            ],
        },
        'pagination': {'per_page': 15},
    })

    convs = result.get('conversations', [])
    if not convs:
        return None

    # Prefer conversations tagged with 'Churn', otherwise closest in time
    tagged_churn = [
        c for c in convs
        if any(t.get('name', '').lower() == 'churn'
               for t in c.get('topics', {}).get('topics', []))
    ]
    pool = tagged_churn if tagged_churn else convs
    return min(pool, key=lambda c: abs(c['created_at'] - int(initiated_ts)))


def get_conversation_assignee(full_conv):
    """
    Return (name, email) of the admin assigned to the conversation, or (None, None).
    Skips team assignees and 'nobody' — only returns individual admins.
    """
    assignee = full_conv.get('assignee') or {}
    if assignee.get('type') != 'admin':
        return None, None
    name  = assignee.get('name') or None
    email = assignee.get('email') or None
    return name, email


def build_conversation_text(full_conv):
    """
    Flatten the conversation source + parts into a readable plain-text string.
    Skips bot messages and system events.
    """
    lines = []
    src = full_conv.get('source', {})
    subj = strip_html(src.get('subject', ''))
    body = strip_html(src.get('body', ''))
    if subj:
        lines.append(f'Subject: {subj}')
    if body:
        lines.append(f'[Customer initial message]: {body}')

    for part in full_conv.get('conversation_parts', {}).get('conversation_parts', []):
        # Skip pure system events
        if part.get('part_type') in (
            'default_assignment', 'conversation_sla_applied_by_rule',
            'away_mode_assignment', 'assignment', 'open', 'close',
        ):
            continue
        author = part.get('author', {})
        if author.get('type') == 'bot':
            continue
        body_text = strip_html(part.get('body') or '')
        if not body_text:
            continue
        name = author.get('name') or author.get('type', 'staff')
        lines.append(f'[{name}]: {body_text}')

    return '\n'.join(lines)

# ---------------------------------------------------------------------------
# Claude analysis
# ---------------------------------------------------------------------------

def claude_analyze(conv_text, cancellation_date):
    categories = ', '.join(f'"{r}"' for r in REASON_CATEGORIES)
    prompt = (
        f'You are analyzing a Logistimatics (GPS tracker subscription company) '
        f'customer support conversation. The subscription was cancelled on {cancellation_date}.\n\n'
        f'Conversation:\n---\n{conv_text[:7000]}\n---\n\n'
        f'Extract the following. Respond with ONLY a valid JSON object, no markdown, no explanation.\n'
        f'{{\n'
        f'  "reason_category": <one of: {categories}>,\n'
        f'  "reason_detail": <brief quote or paraphrase of the actual reason from the text, or null>,\n'
        f'  "save_attempted": <true or false>,\n'
        f'  "save_offer": <string describing any discount/offer made, or null>,\n'
        f'  "saved": <true or false — did the customer agree to stay?>,\n'
        f'  "sentiment": <one of: "Positive", "Neutral", "Negative">,\n'
        f'  "staff_member_name": <name of the support staff who handled it, or null>,\n'
        f'  "ai_confidence": <float 0.0-1.0 — how confident you are in the reason_category>\n'
        f'}}'
    )

    payload = {
        'model': 'claude-haiku-4-5-20251001',
        'max_tokens': 400,
        'messages': [{'role': 'user', 'content': prompt}],
    }
    data = json.dumps(payload).encode()
    req = urllib.request.Request(
        'https://api.anthropic.com/v1/messages',
        data=data,
        headers={
            'x-api-key': ANTHROPIC_KEY,
            'anthropic-version': '2023-06-01',
            'content-type': 'application/json',
        },
        method='POST',
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        resp = json.loads(r.read())

    raw = resp['content'][0]['text'].strip()
    # Strip any accidental markdown fences
    raw = re.sub(r'^```json?\s*', '', raw)
    raw = re.sub(r'\s*```$', '', raw)
    return json.loads(raw)

# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--limit',   type=int, default=0, help='Max records to process (0 = all)')
    parser.add_argument('--dry-run', action='store_true', help='Print plan, no writes')
    args = parser.parse_args()

    print('=== Churn Insights Enrichment ===')
    print(f'Mode: {"DRY RUN" if args.dry_run else "LIVE"}')
    if args.limit:
        print(f'Limit: {args.limit}')
    if SB_SERVICE_KEY == SB_ANON_KEY:
        print('WARNING: SUPABASE_SERVICE_KEY not found in server_config.json — falling back to anon key.')
        print('         Writes will be blocked by RLS. Add SUPABASE_SERVICE_KEY to server_config.json.')
        print()
    print()

    # 1. Fetch all GPX admin cancellations
    print('Fetching team-initiated cancellations from Supabase...')
    all_cancellations = []
    page_size = 1000
    offset = 0
    while True:
        rows = sb_get(
            'subscription_cancellations',
            (
                'cancel_mode=ilike.gpx+admin+cancellation'
                '&select=cancellation_id,subscription_id,primary_contact_email,initiated_at'
                ',initiated_by_name,initiated_by_email'
                '&order=initiated_at.desc'
                f'&limit={page_size}&offset={offset}'
            ),
        )
        all_cancellations.extend(rows)
        if len(rows) < page_size:
            break
        offset += page_size
    print(f'  Total GPX admin cancellations: {len(all_cancellations)}')

    # 2. Fetch existing insight IDs to skip already-processed rows
    existing = sb_get('cancellation_conversation_insights', 'select=cancellation_id&limit=10000')
    existing_ids = {r['cancellation_id'] for r in existing}
    print(f'  Already enriched: {len(existing_ids)}')

    to_process = [c for c in all_cancellations if c['cancellation_id'] not in existing_ids]
    if args.limit:
        to_process = to_process[:args.limit]
    print(f'  To process now:   {len(to_process)}\n')

    if not to_process:
        print('Nothing to do.')
        return

    stats = {'inserted': 0, 'no_contact': 0, 'no_conv': 0, 'errors': 0}

    for i, canc in enumerate(to_process):
        cid       = canc['cancellation_id']
        email     = (canc.get('primary_contact_email') or '').strip()
        sub_id    = canc.get('subscription_id', '')
        initiated = canc['initiated_at']
        # Sheet-sourced initiator — used as fallback when Intercom has no assignee
        sheet_handled_name  = canc.get('initiated_by_name') or None
        sheet_handled_email = canc.get('initiated_by_email') or None

        dt = datetime.fromisoformat(initiated.replace('Z', '+00:00'))
        initiated_ts = dt.timestamp()
        date_str = initiated[:10]

        prefix = f'[{i+1}/{len(to_process)}] {cid} ({email})'

        try:
            # Rate-limit: ~3 req/s across Intercom + Anthropic
            time.sleep(0.4)

            # --- No email ---
            if not email:
                print(f'{prefix} -> SKIP: no email')
                row = {
                    'cancellation_id': cid,
                    'subscription_id': sub_id or None,
                    'reason_category': 'Other',
                    'reason_detail':   'No primary contact email on this cancellation record.',
                    'save_attempted':  False,
                }
                if not args.dry_run:
                    sb_insert('cancellation_conversation_insights', row)
                stats['no_contact'] += 1
                continue

            # --- Find contact ---
            contact_id = find_contact_id(email, sub_id)
            if not contact_id:
                print(f'{prefix} -> no Intercom contact | handled_by={sheet_handled_name or "unknown"}')
                row = {
                    'cancellation_id':  cid,
                    'subscription_id':  sub_id or None,
                    'customer_email':   email,
                    'reason_category':  'Other',
                    'reason_detail':    'No Intercom contact found for this email address.',
                    'save_attempted':   False,
                    'handled_by_name':  sheet_handled_name,
                    'handled_by_email': sheet_handled_email,
                }
                if not args.dry_run:
                    sb_insert('cancellation_conversation_insights', row)
                stats['no_contact'] += 1
                continue

            # --- Find conversation ---
            time.sleep(0.2)
            conv_summary = find_best_conversation(contact_id, initiated_ts)
            if not conv_summary:
                print(f'{prefix} -> no conversation near {date_str} | handled_by={sheet_handled_name or "unknown"}')
                row = {
                    'cancellation_id':  cid,
                    'subscription_id':  sub_id or None,
                    'customer_email':   email,
                    'reason_category':  'Other',
                    'reason_detail':    f'No Intercom conversation found within 90 days of {date_str}.',
                    'save_attempted':   False,
                    'handled_by_name':  sheet_handled_name,
                    'handled_by_email': sheet_handled_email,
                }
                if not args.dry_run:
                    sb_insert('cancellation_conversation_insights', row)
                stats['no_conv'] += 1
                continue

            conv_id  = conv_summary['id']
            conv_url = f'https://app.intercom.com/a/inbox/{INTERCOM_WORKSPACE}/conversations/{conv_id}'
            conv_created_at = datetime.fromtimestamp(
                conv_summary['created_at'], tz=timezone.utc
            ).isoformat()

            # --- Fetch full conversation ---
            time.sleep(0.2)
            full_conv  = intercom_get(f'conversations/{conv_id}')
            conv_text  = build_conversation_text(full_conv)
            assignee_name, assignee_email = get_conversation_assignee(full_conv)
            # Fall back to spreadsheet initiator when Intercom has no individual assignee
            handled_by_name  = assignee_name  or sheet_handled_name
            handled_by_email = assignee_email or sheet_handled_email

            if not conv_text.strip():
                print(f'{prefix} -> conversation {conv_id} has no readable text | handled_by={handled_by_name or "unknown"}')
                row = {
                    'cancellation_id':          cid,
                    'subscription_id':          sub_id or None,
                    'customer_email':           email,
                    'intercom_conversation_id': conv_id,
                    'conversation_url':         conv_url,
                    'conversation_created_at':  conv_created_at,
                    'reason_category':          'Other',
                    'reason_detail':            'Intercom conversation found but contained no readable messages.',
                    'save_attempted':           False,
                    'initiated_by_staff':       True,
                    'handled_by_name':          handled_by_name,
                    'handled_by_email':         handled_by_email,
                }
                if not args.dry_run:
                    sb_insert('cancellation_conversation_insights', row)
                stats['no_conv'] += 1
                continue

            # --- Claude analysis ---
            insights = claude_analyze(conv_text, date_str)

            # Validate reason_category against allowed values
            rc = insights.get('reason_category', 'Other')
            if rc not in REASON_CATEGORIES:
                rc = 'Other'

            row = {
                'cancellation_id':          cid,
                'subscription_id':          sub_id or None,
                'customer_email':           email,
                'intercom_conversation_id': conv_id,
                'conversation_url':         conv_url,
                'conversation_created_at':  conv_created_at,
                'initiated_by_staff':       True,
                'reason_category':          rc,
                'reason_detail':            insights.get('reason_detail') or None,
                'save_attempted':           bool(insights.get('save_attempted', False)),
                'save_offer':               insights.get('save_offer') or None,
                'saved':                    bool(insights.get('saved', False)),
                'sentiment':                insights.get('sentiment') or 'Neutral',
                'staff_member_name':        insights.get('staff_member_name') or None,
                'ai_confidence':            float(insights.get('ai_confidence', 0.5)),
                'handled_by_name':          handled_by_name,
                'handled_by_email':         handled_by_email,
            }

            print(
                f'{prefix} -> {rc} | '
                f'save={row["save_attempted"]} | '
                f'handled_by={handled_by_name or "unassigned"}'
            )

            if not args.dry_run:
                sb_insert('cancellation_conversation_insights', row)
            stats['inserted'] += 1

        except Exception as e:
            print(f'{prefix} -> ERROR: {e}')
            stats['errors'] += 1
            # Brief pause after an error before continuing
            time.sleep(1)
            continue

    print('\n=== Done ===')
    print(f'  Enriched with conversation: {stats["inserted"]}')
    print(f'  No contact found:           {stats["no_contact"]}')
    print(f'  No conversation found:      {stats["no_conv"]}')
    print(f'  Errors:                     {stats["errors"]}')


if __name__ == '__main__':
    main()
