"""Read-only OpenCodex adapter and configurable sidebar item registry."""
import datetime as dt
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import re
import copy

ROOT = Path(__file__).resolve().parent
CONFIG = ROOT / 'sidebar-config.json'
COMPOSER_STYLES = (('classic','中文经典'),('english','英文简洁'),('compact','紧凑中文'),('pill','轻底胶囊'))
COMPOSER_WEIGHTS = (('normal','常规'),('bold','加重'))
GAP_MIN,GAP_MAX=-10,30
MAX_ITEMS=16


def composer_enabled(config):
    value=config.get('composerDisplayEnabled')
    if isinstance(value,bool):return value
    items=config.get('items')
    return isinstance(items,list) and any(isinstance(i,dict) and i.get('type')=='session_usage'
                                          and i.get('enabled',True) is True for i in items)


def compact_tokens(value):
    if value is None:
        return '—'
    value = max(0, int(value))
    # Round half up; promote a rounded 1000K to 1M, etc.
    for unit, suffix in ((10**9,'B'),(10**6,'M'),(1000,'K')):
        if value >= unit or value >= unit - unit//2000:
            return f'{(value+unit//2)//unit}{suffix}'
    return str(value)


def load_config():
    config = json.loads(CONFIG.read_text(encoding='utf-8-sig'))
    return validate_config(config)


def validate_config(config):
    if config.get('version') != 1 or not isinstance(config.get('items'),list):
        raise ValueError('Invalid sidebar configuration')
    ids = set()
    for item in config['items']:
        if not isinstance(item,dict) or not isinstance(item.get('id'),str) or item['id'] in ids:
            raise ValueError('Item ids must be unique strings')
        ids.add(item['id'])
        if item.get('type') not in ('opencodex_today','weekly_quota','tasks_pending','tasks_running','tasks_done','services','shortcuts','session_usage'):
            raise ValueError('Unsupported item type')
        if not isinstance(item.get('label'),str) or not 1 <= len(item['label']) <= 14:
            raise ValueError('Item labels must have 1-14 characters')
        if item['type']=='opencodex_today' and not isinstance(item.get('provider'),str):
            raise ValueError('Daily token items require a provider')
        if not isinstance(item.get('enabled',True),bool):
            raise ValueError('enabled must be a boolean')
    if not 1 <= len(config['items']) <= MAX_ITEMS:
        raise ValueError('Keep 1-16 registered items (all may be hidden)')
    config.setdefault('services',[]);config.setdefault('shortcuts',[])
    from urllib.parse import urlparse
    for service in config['services']:
        parsed=urlparse(service.get('url',''))
        if parsed.scheme not in ('http','https') or parsed.hostname not in ('localhost','127.0.0.1','::1') or parsed.username or parsed.password:raise ValueError('Services must use local HTTP URLs without credentials')
        if not 1<=len(service.get('label',''))<=30:raise ValueError('Invalid service label')
    if len(config['services'])>8 or len(config['shortcuts'])>12:raise ValueError('Too many services or shortcuts')
    for shortcut in config['shortcuts']:
        target=shortcut.get('target','')
        if shortcut.get('kind') not in ('manager','opencodex','usage','folder'):raise ValueError('Unknown shortcut kind')
        if shortcut['kind']=='folder' and not Path(target).is_absolute():raise ValueError('Folder must be absolute')
        if not 1<=len(shortcut.get('label',''))<=30:raise ValueError('Invalid shortcut label')
    for key in ('compactMode','quotaAlertEnabled'):
        config.setdefault(key,False)
        if not isinstance(config[key],bool):raise ValueError('Invalid '+key)
    config.setdefault('quotaAccount','auto')
    if not isinstance(config['quotaAccount'],str) or config['quotaAccount'] not in ('auto','main','secondary'):
        raise ValueError('额度显示账号请选择自动跟随、登录账号或号池当前账号')
    config.setdefault('quotaAlertThreshold',20)
    if type(config['quotaAlertThreshold']) is not int or not 1<=config['quotaAlertThreshold']<=100:
        raise ValueError('额度提醒阈值请输入 1–100 的整数')
    for key in ('activityEnabled','realtimeMetricsEnabled'):
        config.setdefault(key,True)
        if not isinstance(config[key],bool):raise ValueError('Invalid '+key)
    if 'composerDisplayEnabled' in config and not isinstance(config['composerDisplayEnabled'],bool):
        raise ValueError('Invalid composerDisplayEnabled')
    config.setdefault('quotaStyle','01')
    if config['quotaStyle'] not in [f'{i:02}' for i in range(1,18)]:raise ValueError('Unknown quota style')
    config.setdefault('style','10')
    if config['style'] not in [f'{i:02}' for i in range(1,11)]:
        raise ValueError('Unknown style')
    if config.get('composerWeight')=='original':config['composerWeight']='normal'
    for key,catalog in (('composerStyle',COMPOSER_STYLES),('composerWeight',COMPOSER_WEIGHTS)):
        config.setdefault(key,catalog[0][0])
        if config[key] not in tuple(code for code,_ in catalog):raise ValueError('无效的底栏样式或字重')
    for key,default,low,high in [('gap',0,GAP_MIN,GAP_MAX),('bottomOffset',87,45,180),
                                 ('topOffset',3,0,6),('horizontalOffset',0,-40,40)]:
        config[key]=int(config.get(key,default))
        if not low<=config[key]<=high: raise ValueError('Invalid '+key)
    for item in config['items']:
        item['gapAfter']=int(item.get('gapAfter',config['gap']))
        if not GAP_MIN<=item['gapAfter']<=GAP_MAX: raise ValueError('模块间距请输入 -10–30 的整数')
    config['refreshSeconds'] = max(30,min(3600,int(config.get('refreshSeconds',60))))
    return config


def save_config(config):
    validate_config(config)
    import tempfile,time
    temporary=None
    try:
        with tempfile.NamedTemporaryFile(mode='w',encoding='utf-8',dir=CONFIG.parent,prefix=CONFIG.name+'.',suffix='.tmp',delete=False) as stream:
            temporary=Path(stream.name)
            stream.write(json.dumps(config,ensure_ascii=False,indent=2)+'\n')
            stream.flush();os.fsync(stream.fileno())
        # Windows readers/parallel writers may hold a brief sharing lock.
        for attempt in range(5):
            try:
                temporary.replace(CONFIG)
                break
            except PermissionError:
                if attempt==4:raise
                time.sleep(.02*(attempt+1))
    finally:
        if temporary is not None:temporary.unlink(missing_ok=True)


def _usage_count(value):
    if value is None:return None
    if type(value) is float and value.is_integer():value=int(value)
    if type(value) is not int or value<0:raise ValueError('Invalid usage count')
    return value


def _reported_requests(row):
    reported=row.get('reportedRequests')
    return row.get('measuredRequests') if reported is None else reported


def known_total(row) -> bool:
    """A legacy positive total needs no count. Zero needs evidence of idle or metered use."""
    if not isinstance(row,dict):return False
    try:
        total=_usage_count(row.get('totalTokens'))
        requests=_usage_count(row.get('requests'))
        reported=_usage_count(_reported_requests(row))
    except ValueError:
        return False
    if total==0:return requests==0 or bool(reported)
    return total is not None and reported!=0


def parse_usage(report,period="today"):
    if (not isinstance(report,dict) or period not in ('today','7d','30d')
            or report.get('range') != period or not isinstance(report.get('providers'),list)):
        raise ValueError('Unexpected OpenCodex usage response')
    try:
        generated = float(report.get('generatedAt'))/1000
        today = dt.datetime.fromtimestamp(generated).date().isoformat()
    except (TypeError,ValueError,OverflowError,OSError) as exc:
        raise ValueError('Invalid usage timestamp') from exc
    partial = any(report.get(k,False) for k in ('historyTruncated','entriesTruncated'))
    providers={}
    for p in report['providers']:
        name=p.get('provider') if isinstance(p,dict) else None
        if not isinstance(name,str) or not name.strip():raise ValueError('Invalid provider name')
        name=name.strip()
        if name in providers:raise ValueError('Duplicate provider in usage report')
        row={key:_usage_count(p.get(key)) for key in
             ('totalTokens','requests','inputTokens','outputTokens','cachedInputTokens')}
        if row['totalTokens'] is None:raise ValueError('Invalid token total')
        row['reportedRequests']=_usage_count(_reported_requests(p))
        if not known_total(row):row['totalTokens']=None
        providers[name]=row
    return {'range':period,'date':today,'updatedAt':generated,'providers':providers,'partial':partial,
            'source':f'OpenCodex usage --range {period} --surface all',
            'scope':'本机 OpenCodex 记录；按 provider 汇总，非账号全设备或公司账单'}


def find_usage_executable() -> str:
    names=('ocx','opencodex')
    for name in names:
        executable=shutil.which(name)
        if executable:return executable
    if sys.platform=='darwin':
        home=os.environ.get('OPENCODEX_HOME')
        folders=[Path(home).expanduser()/'bin'] if home else []
        folders.extend((Path.home()/'.opencodex/bin',Path('/opt/homebrew/bin'),Path('/usr/local/bin')))
        candidates=(folder/name for folder in folders for name in names)
    elif sys.platform=='win32':
        candidates=(Path(r'C:\Program Files\OpenCodex\ocx.exe'),)
    else:
        candidates=(Path.home()/'.opencodex/bin/ocx',Path('/usr/local/bin/ocx'),Path('/opt/homebrew/bin/ocx'))
    for path in candidates:
        if path.is_file() and os.access(path,os.X_OK):return str(path)
    raise FileNotFoundError('未找到 OpenCodex 用量命令 ocx 或 opencodex，请确认 OpenCodex 已安装并加入 PATH')


def fetch_usage(period="today"):
    if period not in ("today","7d","30d"):raise ValueError("Unsupported usage period")
    executable=find_usage_executable()
    proc=subprocess.run([executable,'usage','--range',period,'--surface','all','--json'],
        capture_output=True,text=True,encoding='utf-8',timeout=25,
        creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0),check=True)
    usage=parse_usage(json.loads(proc.stdout),period)
    # Usage contains only providers that produced requests in the selected
    # period. Read the non-secret configured-provider list separately so an
    # idle provider remains visible as zero instead of disappearing.
    try:
        listed=subprocess.run([executable,'provider','list','--json'],capture_output=True,text=True,encoding='utf-8',timeout=15,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0),check=True)
        document=json.loads(listed.stdout)
        configured=document.get('configured') if isinstance(document,dict) else None
        if isinstance(configured,list):
            names=_provider_names(row.get('name') for row in configured if isinstance(row,dict))
            if names:usage['configuredProviders']=names
    except (OSError,ValueError,TypeError,subprocess.SubprocessError):pass
    return usage

def provider_item_id(provider):
    safe=re.sub(r'[^A-Za-z0-9_-]+','_',str(provider)).strip('_') or 'provider'
    return 'provider_'+safe.lower()

def provider_label(provider):
    return 'GPT' if provider=='openai' else str(provider)

def _provider_names(names):
    return list(dict.fromkeys(name.strip() for name in names if isinstance(name,str) and name.strip()))

def sync_provider_items(config,report):
    """Sync provider names while preserving the order chosen in management UI."""
    if not isinstance(report,dict):return config
    providers=report.get('providers',{})
    if not isinstance(providers,dict):return config
    config=copy.deepcopy(config)
    configured=report.get('configuredProviders')
    authoritative=_provider_names(configured) if isinstance(configured,list) else []
    # Only a nonempty configured list can remove providers. Same-name rows
    # have independent IDs and settings, so deduplicate discoveries only.
    items=[]
    present=set()
    insert_at=None
    for item in config.get('items',[]):
        if item['type']=='opencodex_today':
            insert_at=len(items)
            item['provider']=item['provider'].strip()
            if authoritative and item['provider'] not in authoritative:continue
            present.add(item['provider'])
            insert_at+=1
        elif item['type']=='weekly_quota' and insert_at is None:
            insert_at=len(items)
        items.append(item)
    if insert_at is None:insert_at=len(items)
    used={item['id'] for item in items}
    for provider in authoritative or _provider_names(providers):
        if len(items)>=MAX_ITEMS:break
        if provider in present:continue
        base=key=provider_item_id(provider)
        suffix=2
        while key in used:
            key=f'{base}_{suffix}'
            suffix+=1
        used.add(key)
        items.insert(insert_at,{'id':key,'type':'opencodex_today','provider':provider,'enabled':True,
                                'gapAfter':config.get('gap',3),'autoProvider':True,'label':provider_label(provider)[:14]})
        insert_at+=1
    if not items:return config
    config['items']=items
    return validate_config(config)


def item_usage(snapshot, provider, now=None, max_age=180):
    now = now or dt.datetime.now().astimezone()
    if not isinstance(snapshot,dict) or snapshot.get('date')!=now.date().isoformat():return None
    stamp=snapshot.get('updatedAt')
    providers=snapshot.get('providers')
    if not isinstance(providers,dict) or type(stamp) not in (int,float) or not 0<=now.timestamp()-stamp<=max_age:
        return None
    if provider not in providers:
        if snapshot.get('partial') is not False:return None
        return {'totalTokens':0,'requests':0,'reportedRequests':0,'inputTokens':0,'outputTokens':0,'cachedInputTokens':0}
    row=providers[provider]
    return row if known_total(row) else None
