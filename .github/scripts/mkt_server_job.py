#!/usr/bin/env python3
"""
Marketing page server job: runs date rules and reminders without anyone logged in.
Modes:
  --mode rules      evaluate due_soon / card_stale automation rules, apply actions, save
  --mode reminders  due-tomorrow + starting-soon pushes and in-app notifications
  --mode all        both
  --dry-run         compute and report, write nothing, push nothing
Dedupe for date rules lives in the shared blob (notifPrefs._auto.fired/touched),
so the in-app engine and this job cannot double-fire the same occasion.
Reminder dedupe lives in notifPrefs._auto.jobState (this job's own keys).
Exit 0 = ran fine. Prints a short report. Never prints secrets.
"""
import json, os, re, sys, time, uuid, math, urllib.request, urllib.error
import copy
from datetime import datetime, timedelta, timezone

GW_URL   = 'https://db.cabgcu.com/api/mkt/gateway'
PUSH_URL = 'https://db.cabgcu.com/api/mkt/send-push'
ORIGIN   = 'https://cabgcu.com'
KEY_URL  = 'https://raw.githubusercontent.com/cabgcudomain20170043/marketing/main/index.html'
CREDS_FILE = os.environ.get('MKT_JOB_CREDS', '/root/work/jobs/mkt_serverjob_creds.txt')
PHX_OFF = -7  # Phoenix never changes offset

def now_phx():
    return datetime.now(timezone(timedelta(hours=PHX_OFF)))

def parse_local(s):
    """Parse a stored due date as Phoenix local time (the app parses it as browser-local)."""
    s = (s or '').strip()
    if not s: return None
    try:
        if 'T' in s:
            dt = datetime.fromisoformat(s.replace('Z', ''))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone(timedelta(hours=PHX_OFF)))
            return dt
        d = datetime.fromisoformat(s)
        return d.replace(hour=0, minute=0, tzinfo=timezone(timedelta(hours=PHX_OFF)))
    except Exception:
        return None

def get_key():
    req = urllib.request.Request(KEY_URL, headers={'User-Agent': 'mkt-job'})
    html = urllib.request.urlopen(req, timeout=30).read().decode('utf-8', 'replace')
    m = re.search(r"SUPABASE_KEY\s*=\s*['\"]([A-Za-z0-9._\-]+)['\"]", html)
    if not m: raise SystemExit('could not find SUPABASE_KEY in page source')
    return m.group(1)

def http_json(url, body=None, headers=None, method=None):
    h = {'Content-Type': 'application/json', 'Origin': ORIGIN}
    if headers: h.update(headers)
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, headers=h, method=method or ('POST' if data else 'GET'))
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read().decode('utf-8', 'replace'))
    except urllib.error.HTTPError as e:
        try: return json.loads(e.read().decode('utf-8', 'replace'))
        except Exception: return {'error': 'HTTP %s' % e.code}

def gw(action, key, body=None, token=None):
    h = {'apikey': key}
    if token:
        h['Authorization'] = 'Bearer ' + token
        h['X-CAB-Session'] = token
    r = http_json(GW_URL, {'action': action, **(body or {})}, h)
    if isinstance(r, dict) and r.get('error'):
        raise SystemExit('gateway error on %s: %s' % (action, r['error']))
    return r

def gen_id():
    return uuid.uuid4().hex[:12]

def tid(task):
    return str(task.get('id') or '?')[:10]

def fmt_comment_time(dt):
    h = dt.hour % 12 or 12
    ampm = 'AM' if dt.hour < 12 else 'PM'
    return '%s %d, %d:%02d %s' % (dt.strftime('%b'), dt.day, h, dt.minute, ampm)

NOTIF_ICON = {'assign':'\U0001F464','comment':'\U0001F4AC','due':'\u23F0','move':'\U0001F4E6',
              'checklist':'\u2611\uFE0F','checklist_assign':'\U0001F4CB','label':'\U0001F3F7',
              'complete':'\u2705','create':'\u2728'}
NOTIF_ICON_BG = {'due':'rgba(255,149,0,0.15)'}
def icon_for(t): return NOTIF_ICON.get(t, '\U0001F514')
def icon_bg_for(t): return NOTIF_ICON_BG.get(t, 'rgba(255,255,255,0.08)')

def card_done(task, columns):
    if task.get('completed'): return True
    col = next((c for c in columns if c.get('id') == task.get('columnId')), None)
    return (col or {}).get('title', '').strip().lower() == 'completed'


# ---- 3-way merge (port of the live page's _merge3) ----
# save_app_state writes the WHOLE document (upserts every row, deletes rows missing
# from the payload), so the job must never save a stale copy. Before saving we reload
# the server state and merge: base = what we loaded at start, local = our changes,
# remote = what the server has now. Items are matched by id at every level; whatever
# only one side changed is kept; if both changed the same value ours wins (same rule
# the live page uses).
class _Missing:
    def __repr__(self): return '<missing>'
MISSING = _Missing()

def _deep_equal(a, b):
    if a is MISSING or b is MISSING:
        return a is MISSING and b is MISSING
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool) and a == b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return a == b
    if type(a) is not type(b):
        return False
    if isinstance(a, dict):
        return set(a) == set(b) and all(_deep_equal(a[k], b[k]) for k in a)
    if isinstance(a, list):
        return len(a) == len(b) and all(_deep_equal(x, y) for x, y in zip(a, b))
    return a == b

def _clone(x):
    return copy.deepcopy(x)

def _item_key(x):
    if not isinstance(x, dict): return None
    if x.get('id') not in (None, ''): return 'id:' + str(x['id'])
    if x.get('email'): return 'email:' + str(x['email']).lower()
    if x.get('token'): return 'token:' + str(x['token'])
    return None

def _is_keyed_array(arr):
    if not isinstance(arr, list): return False
    seen = set()
    for x in arr:
        k = _item_key(x)
        if not k or k in seen: return False
        seen.add(k)
    return True

def _merge_key_order(primary, secondary):
    result = list(primary); seen = set(result); prev = None
    for k in secondary:
        if k not in seen:
            at = 0 if prev is None else result.index(prev) + 1
            result.insert(at, k); seen.add(k)
        prev = k
    return result

def _merge_keyed_arrays(base, local, remote):
    def to_map(arr):
        m = {}
        for x in arr:
            k = _item_key(x)
            if k is not None: m[k] = x
        return m
    bm, lm, rm = to_map(base), to_map(local), to_map(remote)
    l_keys = [_item_key(x) for x in local]
    r_keys = [_item_key(x) for x in remote]
    b_keys = [_item_key(x) for x in base]
    local_shared = [k for k in l_keys if k in bm]
    base_shared = [k for k in b_keys if k in lm]
    local_reordered = not _deep_equal(local_shared, base_shared)
    order = _merge_key_order(l_keys, r_keys) if local_reordered else _merge_key_order(r_keys, l_keys)
    out = []
    for k in order:
        b = bm.get(k, MISSING); l = lm.get(k, MISSING); r = rm.get(k, MISSING)
        if l is not MISSING and r is not MISSING:
            out.append(_merge3(b, l, r)); continue
        if l is not MISSING:
            # missing on server: new here (keep) or deleted there (drop unless edited here)
            if b is MISSING or not _deep_equal(l, b): out.append(l)
            continue
        # missing here: added by someone else (keep) or deleted here (drop unless edited there)
        if b is MISSING or not _deep_equal(r, b):
            out.append(_clone(r))
    return out

def _merge3(base, local, remote):
    if _deep_equal(local, base): return _clone(remote)
    if _deep_equal(remote, base) or _deep_equal(remote, local): return local
    if _is_keyed_array(local) and _is_keyed_array(remote) and (base is MISSING or _is_keyed_array(base)):
        return _merge_keyed_arrays(base if base is not MISSING else [], local, remote)
    if isinstance(local, dict) and isinstance(remote, dict):
        b = base if isinstance(base, dict) else {}
        out = {}
        keys = list(local.keys()) + [k for k in remote.keys() if k not in local]
        for k in keys:
            lv = local.get(k, MISSING)
            rv = remote.get(k, MISSING)
            if rv is MISSING:
                out[k] = lv; continue
            if lv is MISSING and k not in b:
                out[k] = _clone(rv); continue
            v = _merge3(b.get(k, MISSING), lv, rv)
            if v is not MISSING: out[k] = v
        return out
    return local  # both changed the same value: our edit wins (same as the live page)

def rule_actions(rule, state):
    if isinstance(rule.get('actions'), list): return rule['actions']
    stored = (state.get('notifPrefs') or {}).get('_auto', {}).get('actions', {}).get(rule.get('id'))
    if isinstance(stored, list): return stored
    return [{'type': rule.get('action'), 'value': rule.get('actionValue')}]

def main():
    args = sys.argv[1:]
    mode = 'all'
    dry = '--dry-run' in args
    if '--mode' in args: mode = args[args.index('--mode') + 1]
    test = '--test' in args
    now = now_phx()
    now_iso = now.isoformat()
    today = now.date().isoformat()
    tomorrow = (now.date() + timedelta(days=1)).isoformat()

    email = os.environ.get('MKT_JOB_EMAIL')
    password = os.environ.get('MKT_JOB_PASSWORD')
    if not email or not password:
        with open(CREDS_FILE) as f:
            lines = f.read().splitlines()
        email, password = lines[0].strip(), lines[1].strip()

    key = get_key()
    login = gw('login', key, {'email': email, 'password': password}, )
    token = login.get('token')
    if not token: raise SystemExit('login failed')

    loaded = gw('loadFast', key, token=token)
    state = loaded.get('data')
    if not isinstance(state, dict): raise SystemExit('loadFast returned no data')
    base = copy.deepcopy(state)  # merge baseline: the server state exactly as we loaded it

    tasks = state.get('tasks') or []
    columns = state.get('columns') or []
    automations = state.get('automations') or []
    settings = state.get('settings') or {}
    users = [u.get('name') for u in (settings.get('users') or []) if u.get('name')]
    notif_prefs = state.setdefault('notifPrefs', {})
    auto_store = notif_prefs.setdefault('_auto', {})
    for k in ('actions', 'fired', 'touched'):
        if not isinstance(auto_store.get(k), dict): auto_store[k] = {}
    job_state = auto_store.setdefault('jobState', {'dueTomorrow': {}, 'startingSoon': {},
                                                   'checklistTomorrow': {}, 'checklistSoon': {},
                                                   'lastDateRun': 0})
    for k in ('dueTomorrow', 'startingSoon', 'checklistTomorrow', 'checklistSoon'):
        if not isinstance(job_state.get(k), dict): job_state[k] = {}

    global_due = (notif_prefs.get('_global') or {}).get('due') is not False
    report = []
    changed = False
    pushes = []   # (targets, notification)

    def user_wants(name, ntype):
        up = notif_prefs.get(name) or {}
        return up.get(ntype) is not False

    def add_inapp(name, ntype, title, body, task_id):
        if not global_due or not user_wants(name, ntype): return
        notif = {'id': gen_id(), 'type': ntype, 'title': title, 'body': body, 'taskId': task_id,
                 'icon': icon_for(ntype), 'iconBg': icon_bg_for(ntype), 'read': False,
                 'timestamp': now_iso}
        state.setdefault('notifications', {})
        arr = state['notifications'].setdefault(name, [])
        arr.insert(0, notif)
        state['notifications'][name] = arr[:100]

    def queue_push(targets, title, body, ntype, task_id, tag_id):
        targets = [t for t in targets if t]
        if not targets or not global_due: return
        pushes.append({'targets': targets, 'notification': {
            'title': title, 'body': body, 'icon': settings.get('appIconUrl') or '',
            'tag': 'cab-%s-%s' % (ntype, tag_id), 'data': {'taskId': task_id, 'type': ntype}}})

    if test:
        automations.append({'id': 'test_due_soon', 'enabled': True, 'trigger': 'due_soon',
                            'triggerValue': '3650', 'actions': [
                                {'type': 'add_label', 'value': 'TESTJOB|red'},
                                {'type': 'add_comment', 'value': 'job test on {card_title}'}]})
        automations.append({'id': 'test_stale', 'enabled': True, 'trigger': 'card_stale',
                            'triggerValue': '0', 'actions': [{'type': 'set_priority', 'value': 'low'}]})
        report.append('TEST MODE: synthetic rules injected (dry-run only)')
    # ---------- date rules ----------
    if mode in ('rules', 'all'):
        date_rules = [a for a in automations if a.get('enabled') and a.get('trigger') in ('due_soon', 'card_stale')]
        if date_rules:
            has_stale = any(r['trigger'] == 'card_stale' for r in date_rules)
            task_ids = {t.get('id') for t in tasks}
            rule_ids = {r.get('id') for r in automations}
            for touch_id in list(auto_store['touched']):
                if touch_id not in task_ids: del auto_store['touched'][touch_id]
            for k in list(auto_store['fired']):
                parts = k.split('|')
                if len(parts) != 2 or parts[0] not in rule_ids or parts[1] not in task_ids:
                    del auto_store['fired'][k]
            fired_now = 0
            for task in tasks:
                if card_done(task, columns): continue
                if has_stale and not auto_store['touched'].get(task.get('id')):
                    auto_store['touched'][task.get('id')] = int(now.timestamp() * 1000)
                    changed = True
                for rule in date_rules:
                    key_ = rule.get('id') + '|' + task.get('id')
                    if rule['trigger'] == 'due_soon':
                        due = parse_local(task.get('dueDate'))
                        if not due: continue
                        days = math.ceil((due - now).total_seconds() / 86400)
                        try: lim = int(str(rule.get('triggerValue')))
                        except Exception: continue
                        if not (0 <= days <= lim): continue
                        occasion = task.get('dueDate')
                    else:
                        touched = auto_store['touched'].get(task.get('id'))
                        if not touched: continue
                        try: lim = int(str(rule.get('triggerValue')))
                        except Exception: continue
                        if math.floor((now.timestamp() * 1000 - touched) / 86400000) < lim: continue
                        occasion = str(touched)  # the live page stores occasions as strings (String(touched)); match that or the rule fires twice
                    _fired_prev = auto_store['fired'].get(key_)
                    if _fired_prev is not None and str(_fired_prev) == str(occasion): continue
                    auto_store['fired'][key_] = occasion
                    fired_now += 1
                    rule['runCount'] = (rule.get('runCount') or 0) + 1
                    rule['lastRun'] = now_iso
                    changed = True
                    # apply actions
                    for act_idx, act in enumerate(rule_actions(rule, state)):
                        atype = act.get('type'); value = str(act.get('value') if act.get('value') is not None else '')
                        with_title = value.replace('{card_title}', task.get('title') or '')
                        comment_id = 'auto_%s_%s_%s' % (rule.get('id'), task.get('id'), occasion)
                        if act_idx: comment_id += '_%d' % act_idx
                        try:
                            if atype == 'add_label':
                                text, _, color = value.partition('|')
                                labels = task.setdefault('labels', [])
                                if not any(l.get('text', '').lower() == text.lower() for l in labels):
                                    labels.append({'text': text, 'color': color or 'blue'})
                                    report.append('rule %s: added a label to card %s' % (rule.get('id'), tid(task)))
                            elif atype == 'remove_label':
                                gone = [l for l in (task.get('labels') or []) if l.get('text', '').lower() == value.lower()]
                                if gone:
                                    task['labels'] = [l for l in task['labels'] if l not in gone]
                                    report.append('rule %s: removed a label from card %s' % (rule.get('id'), tid(task)))
                            elif atype == 'clear_labels':
                                if task.get('labels'):
                                    task['labels'] = []; report.append('rule %s: cleared labels on card %s' % (rule.get('id'), tid(task)))
                            elif atype == 'move_to_list':
                                if task.get('columnId') != value and any(c.get('id') == value for c in columns):
                                    task['columnId'] = value
                                    report.append('rule %s: moved card %s to list %s' % (rule.get('id'), tid(task), value))
                            elif atype in ('add_checklist', 'add_checklist_template'):
                                if atype == 'add_checklist_template':
                                    tpl = next((t for t in (settings.get('checklistTemplates') or []) if t.get('id') == value), None)
                                    items = (tpl or {}).get('items') or []
                                else:
                                    items = [i.strip() for i in value.split(',') if i.strip()]
                                cl = task.setdefault('checklist', [])
                                missing = [i for i in items if not any(c.get('text', '').lower() == i.lower() for c in cl)]
                                for text in missing:
                                    cl.append({'id': gen_id(), 'text': text, 'done': False, 'dueDate': ''})
                                if missing: report.append('rule %s: added %d checklist items to card %s' % (rule.get('id'), len(missing), tid(task)))
                            elif atype == 'set_priority':
                                if task.get('priority') != value:
                                    task['priority'] = value
                                    report.append('rule %s: set priority %s on card %s' % (rule.get('id'), value, tid(task)))
                            elif atype == 'mark_complete':
                                if not task.get('completed'):
                                    task['completed'] = True
                                    done_col = next((c for c in columns if c.get('boardId') == task.get('boardId') and c.get('title', '').lower() == 'completed'), None)
                                    if done_col: task['columnId'] = done_col['id']
                                    report.append('rule %s: marked card %s complete' % (rule.get('id'), tid(task)))
                            elif atype == 'set_due_offset':
                                try:
                                    days = int(value)
                                    d = now + timedelta(days=days)
                                    task['dueDate'] = d.replace(tzinfo=None).isoformat()[:16]
                                    report.append('rule %s: set due +%dd on card %s' % (rule.get('id'), days, tid(task)))
                                except ValueError: pass
                            elif atype == 'add_member':
                                name = value.strip()
                                members = task.setdefault('members', [])
                                if name and name not in members:
                                    members.append(name)
                                    report.append('rule %s: assigned a member to card %s' % (rule.get('id'), tid(task)))
                            elif atype == 'remove_member':
                                left = [m for m in (task.get('members') or []) if m.lower() != value.lower()]
                                if len(left) != len(task.get('members') or []):
                                    task['members'] = left
                                    report.append('rule %s: removed a member from card %s' % (rule.get('id'), tid(task)))
                            elif atype == 'notify':
                                report.append('rule %s: notify on card %s (no server-side effect)' % (rule.get('id'), tid(task)))
                            elif atype == 'send_push':
                                members = task.get('members') or []
                                if members:
                                    queue_push(members, '\U0001F916 Automation', with_title, 'automation-' + str(rule.get('id')), task.get('id'), gen_id())
                                    report.append('rule %s: push to %d members for card %s' % (rule.get('id'), len(members), tid(task)))
                            elif atype == 'add_comment':
                                # Never write an empty comment list over real comments: if the card's
                                # current comments cannot be loaded, skip this action entirely.
                                comments = task.get('comments')
                                if comments is None:
                                    try:
                                        r = gw('taskComments', key, {'cardId': task.get('id')}, token=token)
                                        comments = r.get('comments') if isinstance(r.get('comments'), list) else None
                                    except SystemExit:
                                        comments = None
                                if not isinstance(comments, list):
                                    report.append('rule %s: comment SKIPPED on card %s (existing comments could not be loaded)' % (rule.get('id'), tid(task)))
                                elif not any(c.get('id') == comment_id for c in comments):
                                    task['comments'] = comments
                                    comments.append({'id': comment_id, 'user': '\U0001F916 Automation',
                                                     'text': with_title, 'time': fmt_comment_time(now)})
                                    report.append('rule %s: commented on card %s' % (rule.get('id'), tid(task)))
                            elif atype == 'append_description':
                                task['description'] = task.get('description', '') + '<p>%s</p>' % with_title
                                task['text'] = task['description']
                                report.append('rule %s: appended description on card %s' % (rule.get('id'), tid(task)))
                            elif atype == 'lock_monday_sync':
                                if not task.get('_mondayAttachLocked'):
                                    task['_mondayAttachLocked'] = True
                                    report.append('rule %s: locked Monday sync on card %s' % (rule.get('id'), tid(task)))
                        except Exception as e:
                            report.append('rule %s action %s FAILED on card %s: %s' % (rule.get('id'), atype, tid(task), type(e).__name__))
            if changed: job_state['lastDateRun'] = int(now.timestamp() * 1000)
            report.insert(0, 'date rules evaluated: %d fired, %d enabled date rules' % (fired_now, len(date_rules)))
        else:
            report.append('date rules: none enabled (nothing to do)')

    # ---------- reminders ----------
    if mode in ('reminders', 'all'):
        if not global_due:
            report.append('reminders: admin has "due" notifications off, skipped')
        else:
            n_due_tomorrow = n_soon = n_cl = 0
            for task in tasks:
                if not task.get('dueDate') or task.get('completed'): continue
                due = parse_local(task.get('dueDate'))
                if not due: continue
                due_str = (task.get('dueDate') or '')[:10]
                has_time = 'T' in task['dueDate'] and len(task['dueDate']) > 10 and task['dueDate'][11:16] != '00:00'
                # due tomorrow -> members
                if due_str == tomorrow and job_state['dueTomorrow'].get(task.get('id')) != tomorrow:
                    job_state['dueTomorrow'][task.get('id')] = tomorrow
                    title = 'Due tomorrow: ' + (task.get('title') or 'Untitled')
                    members = task.get('members') or []
                    for m in members: add_inapp(m, 'due', title, 'This card is due tomorrow.', task.get('id'))
                    queue_push(members, title, 'This card is due tomorrow.', 'due', task.get('id'), task.get('id'))
                    n_due_tomorrow += 1
                    report.append('due tomorrow: card %s (%d members)' % (tid(task), len(members)))
                # starting soon -> everyone, 30 min window, small grace for cron lag
                if has_time:
                    diff_min = (due - now).total_seconds() / 60
                    soon_key = '%s@%s' % (task.get('id'), task['dueDate'])
                    if -5 < diff_min <= 30 and job_state['startingSoon'].get(task.get('id')) != soon_key:
                        job_state['startingSoon'][task.get('id')] = soon_key
                        tstr = due.strftime('%I').lstrip('0') + ':' + '%02d' % due.minute + (' AM' if due.hour < 12 else ' PM')
                        title = 'Starting soon: ' + (task.get('title') or 'Untitled')
                        body = 'Event starts at ' + tstr
                        for u in users: add_inapp(u, 'due', title, body, task.get('id'))
                        queue_push(users, title, body, 'due', task.get('id'), task.get('id'))
                        n_soon += 1
                        report.append('starting soon: card %s at %s -> %d users' % (tid(task), tstr, len(users)))
                # checklist items
                for item in (task.get('checklist') or []):
                    if not item.get('dueDate') or item.get('done'): continue
                    assignees = item.get('assignedTo') if isinstance(item.get('assignedTo'), list) else ([item['assignedTo']] if item.get('assignedTo') else [])
                    if not assignees: continue
                    iid = item.get('id')
                    if item['dueDate'] == tomorrow and job_state['checklistTomorrow'].get(iid) != tomorrow:
                        job_state['checklistTomorrow'][iid] = tomorrow
                        title = 'Due tomorrow: ' + item.get('text', '')
                        body = 'In: ' + (task.get('title') or 'Untitled')
                        for a in assignees: add_inapp(a, 'due', title, body, task.get('id'))
                        queue_push(assignees, title, body, 'due', task.get('id'), iid)
                        n_cl += 1
                        report.append('checklist due tomorrow: item %s in card %s' % (str(iid)[:10], tid(task)))
                    if item.get('dueTime'):
                        try:
                            hh, mm = [int(x) for x in item['dueTime'].split(':')[:2]]
                            item_dt = parse_local(item['dueDate']).replace(hour=hh, minute=mm)
                        except Exception:
                            item_dt = None
                        if item_dt:
                            diff_min = (item_dt - now).total_seconds() / 60
                            ckey = '%s@%s %s' % (iid, item['dueDate'], item.get('dueTime'))
                            if -5 < diff_min <= 30 and job_state['checklistSoon'].get(iid) != ckey:
                                job_state['checklistSoon'][iid] = ckey
                                tstr = item_dt.strftime('%I').lstrip('0') + ':' + '%02d' % item_dt.minute + (' AM' if item_dt.hour < 12 else ' PM')
                                title = 'Due soon: ' + item.get('text', '')
                                body = 'Due at ' + tstr + ' — In: ' + (task.get('title') or 'Untitled')
                                for a in assignees: add_inapp(a, 'due', title, body, task.get('id'))
                                queue_push(assignees, title, body, 'due', task.get('id'), iid)
                                n_cl += 1
                                report.append('checklist starting soon: item %s in card %s' % (str(iid)[:10], tid(task)))
            report.append('reminders: %d due-tomorrow, %d starting-soon, %d checklist' % (n_due_tomorrow, n_soon, n_cl))
            if n_due_tomorrow or n_soon or n_cl: changed = True

    # ---------- save ----------
    saved = False
    if dry:
        report.append('DRY RUN: nothing saved, nothing pushed')
    elif changed:
        # Whole-board save safety: reload the server's current state and three-way
        # merge our changes onto it before writing, so anything a teammate changed
        # while we ran survives. If the reload fails, do NOT write blindly.
        remote = None
        try:
            rd = gw('loadFast', key, token=token).get('data')
            if isinstance(rd, dict): remote = rd
        except SystemExit:
            remote = None
        if remote is None:
            report.append('SAVE SKIPPED: could not reload server state before saving; nothing written this run')
        else:
            merged = _merge3(base, state, remote)
            gw('save', key, {'payload': merged}, token=token)
            saved = True
            report.append('state saved (3-way merged with fresh server state)')
    else:
        report.append('nothing changed, no save')

    # ---------- send pushes ----------
    # Only after the save: the save is what remembers that a reminder went out. If it was
    # skipped, the next run tries again, so nobody gets the same push every few minutes.
    if pushes and not dry and not saved:
        report.append('pushes held back: the save did not happen, the next run tries again')
    elif pushes and not dry:
        ok = 0
        for p in pushes:
            r = http_json(PUSH_URL, p, {'apikey': key, 'Authorization': 'Bearer ' + token, 'X-CAB-Session': token})
            if isinstance(r, dict) and 'error' not in r:
                ok += 1
            else:
                report.append('push FAILED')  # the answer can name people, and these logs are public
        report.append('pushes sent: %d/%d' % (ok, len(pushes)))

    if len(report) > 40:
        report = report[:40] + ['... (%d more lines)' % (len(report) - 40)]
    print('\n'.join(report) if report else '[quiet] nothing to report')
    return 0

if __name__ == '__main__':
    sys.exit(main())
