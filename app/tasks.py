"""Administrator operational buttons. Credentials stay outside job payloads and HTML."""
import json

from . import accounts, db, jobs, registry, s5verify, settings
from .i18n import t

KINDS = {'check': 'Run check', 'loadrun': 'Load run', 'inflow': 'Inflow run',
         'benchmark': 'Measure local models', 'modelreview': 'Review the catalogue'}
# the two that load the site: one page of System shows both
LOADTESTS = ('loadrun', 'inflow')


def kind_say(kind: str) -> str:
    """KINDS[kind] in the request's language; KINDS keeps its English for the API."""
    return t(f"task.kind.{kind}") if kind in KINDS else kind


def start(con, actor, kind, body):
    if not isinstance(body, dict):
        raise ValueError('Expected an operation payload.')
    if kind == 'check':
        payload = body
        subject = payload.get('person')
    elif kind == 'loadrun':
        from . import loadrun
        payload = {'when': 'now', **body}
        subject = accounts.norm(str(payload.pop('person', '') or jobs.secret_person(con) or loadrun.PERSON))
        passphrase = payload.pop('passphrase', '')
    elif kind == 'inflow':
        payload, subject = body, 'household'
    elif kind == 'benchmark':
        payload, subject = {}, 'ollama'
    elif kind == 'modelreview':
        payload, subject = {}, 'catalogue'
    else:
        raise ValueError('Unknown operation.')
    jobs.validate(kind, subject, payload)
    if kind == 'check':
        s5verify.eligible(con, payload)
        if s5verify.cleanup_pending(con):
            raise ValueError('Review leftover check items and retry cleanup before a new check.')
    elif kind == 'loadrun':
        loadrun.account(con, subject)
        if jobs.busy(con, kind):      # a waiting run still needs the passphrase this would replace
            raise ValueError('This operation is already queued or running.')
        if passphrase:
            jobs.secret_save(con, actor, subject, passphrase)
        elif not jobs.secret_get(con, subject):
            raise ValueError('Enter the passphrase of this account.')
    return jobs.enqueue(con, kind, subject, actor, payload)


def retry(con, actor, jid):
    job = jobs.get(con, jid)
    if not job or job['kind'] not in KINDS or job['state'] not in ('failed','cancelled'):
        raise ValueError('Only a failed or cancelled operation can be retried.')
    return again(con, actor, job)


def again(con, actor, job):
    who = {'person': job['subject']} if job['kind'] == 'loadrun' else {}
    return start(con, actor, job['kind'], job['payload'] | who)


def history(con, kind):
    return [jobs.view(r) for r in con.execute('SELECT * FROM jobs WHERE kind=? ORDER BY created DESC, rowid DESC LIMIT 20', (kind,))]


def state(con, kind):
    """The task page as data (HMC#554): its last jobs and what its Start form chooses from."""
    out = {'kind': kind, 'label': KINDS[kind], 'jobs': history(con, kind)}
    if kind == 'check':
        out['people'] = [r['handle'] for r in accounts.all_users(con) if not r['disabled'] and not r['is_admin']]
        out['apps'] = [r['app'] for r in registry.all_apps(con) if routing_capable(r)]
    elif kind == 'loadrun':
        from . import loadrun
        out['person'] = jobs.secret_person(con) or loadrun.PERSON
        out['secret_set'] = bool(jobs.secret_person(con))
    return out


def page(kind) -> str:
    """The page that shows this kind's jobs. Load run and Inflow run share System, Load tests."""
    if kind in LOADTESTS:
        return '/_hmc/system/loadtests'
    return '/_hmc/routing' if kind in ('measure', 'backfill') else '/_hmc/admin/tasks/'+kind


def when_fields(kind, start):
    """Start now or at a time, the time the page offers first."""
    from . import pages
    e = pages.e
    return ('<div class="field"><label for="f-'+kind+'-when">'+e(t('task.when'))+'</label><select id="f-'+kind+'-when" name="when">'
            '<option value="at">'+e(t('task.when_at'))+'</option><option value="now">'+e(t('task.when_now'))+'</option></select></div>'
            + pages.field(t('task.at'), 'at', start, 'time', id_='f-'+kind+'-at', required='required'))


def render(con, user, kind, error=''):
    from . import pages
    back = {'check': '/_hmc/routing', 'benchmark': '/_hmc/settings/models', 'modelreview': '/_hmc/settings/models'}[kind]
    return pages.layout(kind_say(kind), '<div class="hmc-node">'+body(con, kind, error)+'</div>', user, here='system', back=back)


def loadtests(con, errors=None):
    """System › Load tests: the two runs, each its form and its last jobs."""
    from . import pages
    return pages.fold(pages.e(t('task.loadtests')), ''.join(
        pages.part(pages.e(kind_say(k)), body(con, k, (errors or {}).get(k, '')), k) for k in LOADTESTS))


def body(con, kind, error=''):
    """A task's form and jobs."""
    from . import pages
    e = pages.e
    action = '/_hmc/admin/tasks/'+kind
    body = '<p class="hmc-error" role="alert">'+e(error)+'</p>' if error else ''
    rows = history(con, kind)
    active = any(r['state'] in jobs.ACTIVE for r in rows)
    if kind == 'check':
        people = [r['handle'] for r in accounts.all_users(con) if not r['disabled'] and not r['is_admin']]
        apps = [r['app'] for r in registry.all_apps(con) if routing_capable(r)]
        def select(label, name, values):
            return '<div class="field"><label for="f-'+name+'">'+e(label)+'</label><select id="f-'+name+'" name="'+name+'" required><option value="">'+e(t('task.choose'))+'</option>'+''.join(
                '<option value="'+e(v)+'">'+e(v)+'</option>' for v in values)+'</select></div>'
        fields = select(t('task.person'), 'person', people)
        fields += ''.join(select(label, key, apps) for key,label in [('photos', t('task.photos')), ('art', t('task.art')), ('docs', t('task.docs'))])
        body += '<p class="hmc-hint">'+e(t('task.check_lead'))+'</p>'
    elif kind == 'loadrun':
        from . import loadrun
        kept = jobs.secret_person(con)
        fields = (when_fields(kind, loadrun.START)
                  + pages.field(t('task.user'), 'person', kept or loadrun.PERSON, required='required', maxlength='64',
                                autocomplete='off', autocapitalize='off', spellcheck='false')
                  + pages.field(t('task.pp'), 'passphrase', '', 'password', reveal=True, autocomplete='new-password', maxlength='1024',
                                **({'placeholder': t('task.pp_kept', person=kept)} if kept else {'required': 'required'}))
                  + pages.field(t('task.minutes'), 'minutes', '20', 'number', min='1', max='30', required='required')
                  + pages.field(t('task.clients'), 'clients', '3', 'number', min='1', max='4', required='required'))
        body += '<p class="hmc-hint">'+e(t('task.loadrun_lead'))+'</p>'
    elif kind == 'inflow':
        from . import inflow
        fields = (when_fields(kind, inflow.START) +
                  '<div class="field"><label for="f-scale">'+e(t('task.scale'))+'</label><select id="f-scale" name="scale">'+''.join(
                      '<option value="'+k+'">'+e(t(f'task.scale_{k}'))+'</option>' for k in inflow.SCALES)+'</select></div>')
        body += '<p class="hmc-hint">'+e(t('task.inflow_lead'))+'</p>'
    elif kind == 'benchmark':
        # docs/architecture.md: Ollama rows only; the image and OCR models run inside the apps.
        fields = '<input type="hidden" name="go" value="1">'
        watts = settings.get('ai.host_watts', con)
        body += ('<p class="hmc-hint">'+e(t('task.bench_lead'))+'</p>'
                 '<form method="post" action="'+action+'/watts" class="hmc-form">'+pages.field(t('set.ai.host_watts'), 'ai.host_watts', watts, 'number', min='1', max='2000', hint=t('task.watts_hint'))+
                 '<button type="submit">'+e(t('form.save'))+'</button></form>')
    elif kind == 'modelreview':
        # docs/architecture.md: the model proposes, Apply writes.
        from . import modelreview
        fields = '<input type="hidden" name="go" value="1">'
        body += ('<p>'+e(t('task.review_lead', who=modelreview.reviewer_name(con)))+'</p>')
        body += review_proposal(con, action)
    else:
        fields = ''
    if not active and fields:
        body += '<form method="post" action="'+action+'/start" class="hmc-form hmc-gap">'+fields+'<button class="btn-primary" type="submit">'+e(kind_say(kind))+'</button></form>'
    if rows:
        body += job_card(con, kind, rows[0])
    if len(rows) > 1:
        body += pages.fold(e(t('task.older')), ''.join(job_card(con, kind, job) for job in rows[1:]))
    return body


def job_card(con, kind, job):
    from . import pages
    e = pages.e
    action = '/_hmc/admin/tasks/'+kind
    body = ''
    jid = e(job['id'])
    body += '<section class="subsec">'+pages._job_html(job)
    result = job.get('result')
    if result:
        body += inflow_results(result) if kind == 'inflow' else ''
        body += check_results(result) if kind == 'check' else pages.fold(
            e(t('task.detailed')), '<pre class="hmc-scroll">'+e(json.dumps(result, indent=2))+'</pre>')
    if job['state'] in ('failed','cancelled'):
        body += '<form method="post" action="'+action+'/retry"><input type="hidden" name="job" value="'+jid+'"><button type="submit">'+e(t('task.retry'))+'</button></form>'
    if kind == 'check':
        pending = [r for r in s5verify.cleanup_pending(con) if r['job_id'] == job['id']]
        if pending and job['state'] not in jobs.ACTIVE:
            body += ('<p class="hmc-error">'+e(t('task.cleanup_needed', ids=', '.join(str(r['id']) for r in pending)))+'</p>'
                     '<form method="post" action="'+action+'/cleanup"><input type="hidden" name="job" value="'+jid+'"><button type="submit">'+e(t('task.cleanup_retry'))+'</button></form>')
    if job['state'] == 'failed':
        command = {'check': 'python3 -m app.s5verify --failed-job '+job['id'],
                   'loadrun': 'python3 tests/load/loadrun.py --failed-job '+job['id'],
                   'inflow': t('task.inflow_retry'),
                   'benchmark': 'curl -s <ollama>/api/generate (one call per model; nothing to clean up)',
                   'modelreview': t('task.review_retry')}[kind]
        body += pages.fold(e(t('task.fallback')), '<p>'+e(job['error'] or t('task.failed'))+'</p>'
                           '<p>'+e(t('task.recovery'))+'</p><code>'+e(command)+'</code>')
    body += '</section>'
    return body


def review_proposal(con, action):
    """The open proposal of the newest review: one line per model, Apply and Discard."""
    from . import modelreview, pages
    e = pages.e
    job = modelreview.pending(con)
    if not job:
        last = modelreview.newest(con)
        rec = recommendations((last or {}).get('result') or {})
        return ('<section class="subsec"><h2>'+e(t('task.rec_of', at=last['result']['at']))+'</h2>'+rec+'</section>'
                if rec else '')
    res = job['result']
    fns = lambda ps: ', '.join(pages.title_say(p) for p in ps)
    lines = ''
    for c in res['changes']:
        what = t('task.new', fns=fns(c['purposes'])) if c['new'] else '; '.join(
            x for x in (t('task.adds', fns=fns(c['add'])) if c['add'] else '',
                        t('task.removes', fns=fns(c['remove'])) if c['remove'] else '',
                        t('task.keeps', fns=fns(c['kept'])) if c['kept'] else '') if x)
        if c.get('price'):          # the reviewer's estimate, for a row without a price
            what = '; '.join(x for x in (what, t('task.price', pin=f"{c['price'][0]:g}", pout=f"{c['price'][1]:g}")) if x)
        lines += ('<li><strong>'+e(c['model'])+'</strong> ('+e(c['backend'])+'): '+e(what)
                  +('<br><span class="hmc-muted">'+e(c['reason'])+'</span>' if c['reason'] else '')+'</li>')
    dropped = ''.join('<li>'+e(d['model'])+' ('+e(d['backend'])+'): '+e(d['why'])+'</li>' for d in res.get('dropped', []))
    jid = e(job['id'])
    rec = recommendations(res)
    out = ('<section class="subsec"><h2>'+e(t('task.proposal', at=res['at']))+'</h2><ul class="hmc-report">'+lines+'</ul>'
           +('<h3>'+e(t('mdl.recommended'))+'</h3>'+rec if rec else '')
           +(pages.fold(e(t('task.left_out')), '<ul class="hmc-report">'+dropped+'</ul>', sub=str(len(res['dropped']))) if dropped else '')
           # one row with a gap: stacked forms touched at phone width (HMC#542)
           +'<div class="hmc-actions"><form method="post" action="'+action+'/apply"><input type="hidden" name="job" value="'+jid+'">'
           '<button class="btn-primary" type="submit">'+e(t('ops.apply'))+'</button></form>'
           '<form method="post" action="'+action+'/discard"><input type="hidden" name="job" value="'+jid+'">'
           '<button type="submit">'+e(t('task.discard'))+'</button></form></div></section>')
    return out


def recommendations(res):
    """Per function the reviewer's pick on price against performance, and one cheaper and one
    stronger model, each with its reason (docs/architecture.md 3). Shown, never applied:
    a person chooses in Settings, Models, By purpose."""
    from . import pages
    e = pages.e
    lines = ''
    for p, rec in (res.get('recommend') or {}).items():
        parts = []
        for slot, label in (('pick', t('mdl.recommended')), ('cheaper', t('task.cheaper')), ('stronger', t('task.stronger'))):
            r = rec.get(slot)
            if r:
                parts.append(e(label)+': <strong>'+e(r['model'])+'</strong> ('+e(r['backend'])+')'
                             +(' <span class="hmc-muted">'+e(r['reason'])+'</span>' if r['reason'] else ''))
        lines += '<li>'+e(pages.title_say(p))+'<br>'+'<br>'.join(parts)+'</li>'
    return ('<ul class="hmc-report">'+lines+'</ul><p class="hmc-hint">'
            + pages.th('task.yours', link='<a href="/_hmc/settings/models">', end='</a>') + '</p>') if lines else ''


def check_results(result):
    from . import pages
    e = pages.e
    stages = ''.join('<li>'+e(check['stage'])+': <strong>'+e(t('task.pass') if check['pass'] else t('task.fail'))
                     +'</strong></li>' for check in result.get('checks', []))
    cleanup = ''.join('<li>'+e(t('task.receipt', n=row['receipt']))+': '+e(row['state'])+'</li>'
                      for row in result.get('cleanup', []))
    return ('<h3>'+e(t('task.stages'))+'</h3><ol class="hmc-report">'+stages+'</ol>'
            '<h3>'+e(t('task.cleanup'))+'</h3><ul class="hmc-report">'+cleanup+'</ul>')


def inflow_results(result):
    """The verdict in words: what broke first, then every budget with its value."""
    from . import pages
    e = pages.e
    v = result['verdict']
    head = t('task.inflow_held') if v['pass'] else t('task.inflow_bottleneck', what=v['bottleneck'])
    say = {'pass': t('task.pass'), 'fail': t('task.fail'), 'n/a': t('task.not_measured')}
    lines = ''.join('<li>'+e(c['check'])+': <strong>'+e(say[c['result']])+'</strong>'
                    + (' '+e(c['value'])+' <span class="hmc-muted">('+e(c['limit'])+')</span>' if c['value'] is not None else '')
                    + '</li>' for c in v['checks'])
    left = ('<p class="hmc-error">'+e(t('task.inflow_left', apps=', '.join(result['left'])))+'</p>') if result.get('left') else ''
    skipped = ''.join('<li>'+e(a)+': '+e(why)+'</li>' for a, why in result.get('skipped', {}).items())
    return ('<p><strong>'+e(head)+'</strong></p>'+left+'<ul class="hmc-report">'+lines+'</ul>'
            + ('<h3>'+e(t('task.left_out'))+'</h3><ul class="hmc-report">'+skipped+'</ul>' if skipped else ''))


def routing_capable(row):
    from . import routing
    return bool(routing.route(row, 'ingest') and routing.route(row, 'resolve'))
