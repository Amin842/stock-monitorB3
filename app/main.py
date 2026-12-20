import os, sqlite3, threading, time, json, logging, calendar, re, math, hashlib, uuid
from contextlib import contextmanager
from datetime import datetime, date, time as dtime, timedelta
from zoneinfo import ZoneInfo
from pathlib import Path
from urllib.parse import quote
import requests
import yfinance as yf
from flask import Flask, jsonify, request, render_template
from cryptography.fernet import Fernet, InvalidToken
import holidays

logging.basicConfig(level=os.getenv('LOG_LEVEL','INFO'))
log=logging.getLogger('stock-monitor')
# HTTP debug logs can contain the Telegram bot token in the request URL.
logging.getLogger('urllib3').setLevel(logging.WARNING)
DATA=Path(os.getenv('DATA_DIR','/data')); DATA.mkdir(parents=True,exist_ok=True)
DB=DATA/'stock-monitor.sqlite3'; KEY_FILE=DATA/'secret.key'; TZ=ZoneInfo('America/Sao_Paulo')
if not KEY_FILE.exists():
    KEY_FILE.write_bytes(Fernet.generate_key()); os.chmod(KEY_FILE,0o600)
fernet=Fernet(KEY_FILE.read_bytes())
app=Flask(__name__)
SIMULATE=os.getenv('SIMULATION_MODE','false').lower() in ('1','true','yes')

@contextmanager
def db():
    c=sqlite3.connect(DB,timeout=20); c.row_factory=sqlite3.Row; c.execute('PRAGMA foreign_keys=ON')
    try:
        yield c; c.commit()
    except Exception:
        c.rollback(); raise
    finally:c.close()

def detect_asset_type(ticker):
    ticker=str(ticker or '').strip().upper()
    if ticker.endswith('11'):return 'fii'
    # BDRs use ticker suffixes 32–39; e.g. NVDC34 and NFLX34.
    if re.search(r'3[2-9]$',ticker):return 'bdr'
    return 'stock'

def init():
    with db() as c:
        c.executescript('''CREATE TABLE IF NOT EXISTS settings (id INTEGER PRIMARY KEY CHECK(id=1), api_key TEXT, telegram_token TEXT, chat_id TEXT, interval_minutes INTEGER NOT NULL DEFAULT 5, monthly_limit INTEGER NOT NULL DEFAULT 15000, simulated INTEGER NOT NULL DEFAULT 0);
        INSERT OR IGNORE INTO settings(id) VALUES(1);
        CREATE TABLE IF NOT EXISTS assets(id INTEGER PRIMARY KEY, ticker TEXT NOT NULL UNIQUE, enabled INTEGER NOT NULL DEFAULT 1, price REAL, quote_time TEXT, checked_at TEXT, status TEXT, error TEXT);
        CREATE TABLE IF NOT EXISTS alerts(id INTEGER PRIMARY KEY, asset_id INTEGER NOT NULL REFERENCES assets(id) ON DELETE CASCADE, target REAL NOT NULL, condition TEXT NOT NULL CHECK(condition IN ('above','below')), enabled INTEGER NOT NULL DEFAULT 1, armed INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS queries(id INTEGER PRIMARY KEY, ticker TEXT NOT NULL, occurred_at TEXT NOT NULL, success INTEGER NOT NULL, status_code INTEGER, detail TEXT, source TEXT NOT NULL DEFAULT 'brapi');
        CREATE INDEX IF NOT EXISTS idx_queries_time ON queries(occurred_at);
        CREATE TABLE IF NOT EXISTS api_requests(id INTEGER PRIMARY KEY, source TEXT NOT NULL, occurred_at TEXT NOT NULL, success INTEGER NOT NULL DEFAULT 0, status_code INTEGER, detail TEXT);
        CREATE INDEX IF NOT EXISTS idx_api_requests_time ON api_requests(occurred_at,source);
        CREATE TABLE IF NOT EXISTS dividends(id INTEGER PRIMARY KEY, ticker TEXT NOT NULL, event_key TEXT NOT NULL UNIQUE, kind TEXT NOT NULL, amount REAL NOT NULL, ex_date TEXT, payment_date TEXT, approved_on TEXT, description TEXT, status TEXT NOT NULL DEFAULT 'active', updated_at TEXT NOT NULL, seen_at TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS idx_dividends_ticker ON dividends(ticker,ex_date,payment_date);
        CREATE TABLE IF NOT EXISTS dividend_notifications(id INTEGER PRIMARY KEY, event_key TEXT NOT NULL, kind TEXT NOT NULL, fingerprint TEXT NOT NULL, sent_at TEXT, status TEXT NOT NULL DEFAULT 'pending', UNIQUE(event_key,kind,fingerprint));
        CREATE TABLE IF NOT EXISTS dividend_syncs(ticker TEXT PRIMARY KEY, synced_at TEXT NOT NULL, success INTEGER NOT NULL, error TEXT);
        CREATE TABLE IF NOT EXISTS monitor_jobs(id TEXT PRIMARY KEY, kind TEXT NOT NULL, scope TEXT NOT NULL DEFAULT 'all', status TEXT NOT NULL, created_at TEXT NOT NULL, finished_at TEXT);
        CREATE TABLE IF NOT EXISTS monitor_job_items(job_id TEXT NOT NULL REFERENCES monitor_jobs(id) ON DELETE CASCADE, ticker TEXT NOT NULL, position INTEGER NOT NULL, status TEXT NOT NULL, detail TEXT, force INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(job_id,ticker));
        CREATE TABLE IF NOT EXISTS worker_state(key TEXT PRIMARY KEY, value TEXT NOT NULL);''')
        columns={r['name'] for r in c.execute('PRAGMA table_info(settings)')}
        for name,decl in [('dadosb3_key','TEXT'),('dadosb3_daily_limit','INTEGER NOT NULL DEFAULT 200'),('yahoo_blocked_until','TEXT')]:
            if name not in columns:c.execute(f'ALTER TABLE settings ADD COLUMN {name} {decl}')
        asset_columns={r['name'] for r in c.execute('PRAGMA table_info(assets)')}
        for name,decl in [('quote_source','TEXT'),('asset_type',"TEXT NOT NULL DEFAULT 'auto'"),('dividend_baseline_pending','INTEGER NOT NULL DEFAULT 0'),('dividend_generation','TEXT'),('dividend_quiet_until','TEXT'),('dividend_import_attempt_at','TEXT')]:
            if name not in asset_columns:
                c.execute(f'ALTER TABLE assets ADD COLUMN {name} {decl}')
                if name=='quote_source':c.execute("UPDATE assets SET quote_source='brapi' WHERE price IS NOT NULL")
        # Existing BDRs were previously stored as regular stocks. Correct their
        # source type during startup without touching any asset or alert data.
        for row in c.execute("SELECT id,ticker FROM assets WHERE asset_type IN ('stock','auto')").fetchall():
            if detect_asset_type(row['ticker'])=='bdr':
                c.execute("UPDATE assets SET asset_type='bdr' WHERE id=?",(row['id'],))
        notification_columns={r['name'] for r in c.execute('PRAGMA table_info(dividend_notifications)')}
        if 'status' not in notification_columns:c.execute("ALTER TABLE dividend_notifications ADD COLUMN status TEXT NOT NULL DEFAULT 'sent'")
        if 'source_meta' not in {r['name'] for r in c.execute('PRAGMA table_info(dividends)')}:
            c.execute('ALTER TABLE dividends ADD COLUMN source_meta TEXT')
        # Rebuild the comparison baseline once for installations that used the
        # old event keys. Existing history and sent notifications are retained.
        if not c.execute("SELECT 1 FROM worker_state WHERE key='dividend_matching_version'").fetchone():
            for row in c.execute('SELECT id FROM assets').fetchall():
                c.execute('UPDATE assets SET dividend_baseline_pending=1,dividend_generation=? WHERE id=?',(uuid.uuid4().hex,row['id']))
            c.execute("UPDATE dividend_notifications SET status='suppressed' WHERE status='pending' AND event_key IN (SELECT event_key FROM dividends WHERE ticker IN (SELECT ticker FROM assets))")
            c.execute("INSERT INTO worker_state(key,value) VALUES('dividend_matching_version','2')")
        c.execute("UPDATE dividend_notifications SET status='suppressed' WHERE status='pending' AND kind IN ('changed','cancelled')")
        for row in c.execute('SELECT id FROM assets WHERE dividend_generation IS NULL').fetchall():
            c.execute('UPDATE assets SET dividend_generation=? WHERE id=?',(uuid.uuid4().hex,row['id']))
        c.execute("UPDATE monitor_job_items SET status='error',detail='Processamento interrompido pelo reinício.' WHERE status IN ('queued','running') AND job_id IN (SELECT id FROM monitor_jobs WHERE status IN ('queued','running'))")
        c.execute("UPDATE monitor_jobs SET status='finished',finished_at=? WHERE status IN ('queued','running')",(datetime.now(TZ).isoformat(),))
        query_columns={r['name'] for r in c.execute('PRAGMA table_info(queries)')}
        if 'source' not in query_columns:c.execute("ALTER TABLE queries ADD COLUMN source TEXT NOT NULL DEFAULT 'brapi'")
init()
def now(): return datetime.now(TZ)
def new_asset_quiet_until():
    return (now()+timedelta(days=1)).replace(hour=0,minute=0,second=0,microsecond=0).isoformat()
def encrypt(v): return fernet.encrypt(v.encode()).decode() if v else None
def decrypt(v):
    if not v:return ''
    try:return fernet.decrypt(v.encode()).decode()
    except (InvalidToken,ValueError): return ''
def redact_sensitive(value,*secrets):
    text=str(value)
    for secret in secrets:
        if secret:text=text.replace(str(secret),'[redigido]')
    return re.sub(r'\b\d{6,12}:[A-Za-z0-9_-]{25,}\b','[token redigido]',text)
def settings():
    with db() as c:return dict(c.execute('SELECT * FROM settings WHERE id=1').fetchone())
def is_market_open(dt=None):
    dt=dt or now()
    return dt.weekday()<5 and dt.date() not in holidays.country_holidays('BR', years=dt.year) and dtime(10,0)<=dt.time().replace(tzinfo=None)<dtime(17,0)
def monthly_usage(dt=None):
    dt=dt or now(); start=dt.replace(day=1,hour=0,minute=0,second=0,microsecond=0).isoformat()
    with db() as c:return c.execute("SELECT COUNT(*) FROM queries WHERE source='brapi' AND occurred_at>=?",(start,)).fetchone()[0]
def period_start(dt=None):
    dt=dt or now(); return dt.replace(hour=0,minute=0,second=0,microsecond=0).isoformat()
def api_daily_usage(source,dt=None):
    start=period_start(dt)
    with db() as c:
        if source=='brapi':return c.execute("SELECT COUNT(*) FROM queries WHERE source='brapi' AND occurred_at>=?",(start,)).fetchone()[0]
        return c.execute('SELECT COUNT(*) FROM api_requests WHERE source=? AND occurred_at>=?',(source,start)).fetchone()[0]
brapi_request_lock=threading.Lock()
def _brapi_quote_unlocked(ticker,cfg):
    token=decrypt(cfg['api_key'])
    if not token: raise RuntimeError('Configure a chave da API brapi ou ative o modo simulado.')
    if monthly_usage()>=int(cfg['monthly_limit']):raise ApiBudgetExceeded('Limite mensal local da brapi atingido.')
    try:r=requests.get('https://brapi.dev/api/v2/stocks/quote',params={'symbols':ticker},headers={'Authorization':f'Bearer {token}'},timeout=20)
    except requests.RequestException as e:
        detail=redact_sensitive(e,token)
        record_query(ticker,False,None,detail);raise RuntimeError(detail) from None
    payload={}
    try:payload=r.json()
    except ValueError:pass
    if not r.ok:
        msg=redact_sensitive(payload.get('message') or f'HTTP {r.status_code}',token)[:240];record_query(ticker,False,r.status_code,msg)
        raise requests.HTTPError(msg,response=r)
    results=payload.get('results') or []
    if not results:record_query(ticker,False,r.status_code,'A brapi não retornou cotação para este ativo.');raise RuntimeError('A brapi não retornou cotação para este ativo.')
    item=results[0].get('data') or results[0]; price=item.get('regularMarketPrice')
    try:price=float(price)
    except (TypeError,ValueError):record_query(ticker,False,r.status_code,'Resposta da brapi sem preço válido.');raise RuntimeError('Resposta da brapi sem preço válido.')
    if not math.isfinite(price) or price<=0:record_query(ticker,False,r.status_code,'Resposta da brapi com preço inválido.');raise RuntimeError('Resposta da brapi com preço inválido.')
    ref=item.get('regularMarketTime') or item.get('regularMarketTimeFormatted') or item.get('marketTime')
    record_query(ticker,True,r.status_code,'Cotação via brapi')
    return price,str(ref or 'não informado'),r.status_code
def brapi_quote(ticker,cfg):
    with brapi_request_lock:return _brapi_quote_unlocked(ticker,cfg)

class YahooRateLimited(RuntimeError):pass

def yahoo_symbol(ticker):
    ticker=ticker.strip().upper()
    return ticker if ticker.startswith('^') or ticker.endswith('.SA') else ticker+'.SA'
def yahoo_quote(ticker,cfg):
    blocked=cfg.get('yahoo_blocked_until')
    if blocked:
        try:
            if datetime.fromisoformat(blocked)>now():raise YahooRateLimited('Yahoo Finance temporariamente suspenso após bloqueio por excesso de consultas.')
        except ValueError:pass
    symbol=yahoo_symbol(ticker)
    try:
        frame=yf.Ticker(symbol).history(period='5d',interval='1m',auto_adjust=False,timeout=15)
        if frame is None or frame.empty or 'Close' not in frame:raise RuntimeError('Yahoo Finance não retornou cotações intradiárias.')
        closes=frame['Close']
        if getattr(closes,'ndim',1)>1:closes=closes.iloc[:,0]
        closes=closes.dropna()
        if closes.empty:raise RuntimeError('Yahoo Finance retornou uma série sem preços.')
        price=float(closes.iloc[-1]); stamp=closes.index[-1]
        if not math.isfinite(price) or price<=0:raise RuntimeError('Yahoo Finance retornou preço inválido.')
        if hasattr(stamp,'to_pydatetime'):stamp=stamp.to_pydatetime()
        if stamp.tzinfo is None: stamp=stamp.replace(tzinfo=TZ)
        else: stamp=stamp.astimezone(TZ)
        if is_market_open() and (now()-stamp)>timedelta(minutes=90):raise RuntimeError('A cotação intradiária do Yahoo está desatualizada.')
        return price,stamp.isoformat()
    except Exception as e:
        msg=str(e).lower()
        if any(x in msg for x in ('too many requests','rate limit','rate limited','429','yfratelimit')):
            until=now()+timedelta(minutes=30)
            with db() as c:c.execute('UPDATE settings SET yahoo_blocked_until=? WHERE id=1',(until.isoformat(),))
            raise YahooRateLimited(f'Yahoo Finance bloqueou consultas; nova tentativa após {until:%H:%M}.') from e
        raise
telegram_send_lock=threading.RLock()
class TelegramMuted(RuntimeError):pass

def telegram_muted_until():
    with db() as c:row=c.execute("SELECT value FROM worker_state WHERE key='telegram_muted_until'").fetchone()
    if row:
        try:
            until=datetime.fromisoformat(row['value'])
            if until>now():return until
        except ValueError:pass
    return None

def set_telegram_mute(hours=None):
    with telegram_send_lock:
        until=now()+timedelta(hours=hours) if hours is not None else None
        with db() as c:
            if until:
                c.execute("INSERT INTO worker_state(key,value) VALUES('telegram_muted_until',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",(until.isoformat(),))
                c.execute("UPDATE dividend_notifications SET status='suppressed' WHERE status='pending'")
            else:c.execute("DELETE FROM worker_state WHERE key='telegram_muted_until'")
        return until

def send_telegram(token,chat,text):
    with telegram_send_lock:
        if telegram_muted_until():raise TelegramMuted('Telegram silenciado.')
        r=requests.post(f'https://api.telegram.org/bot{token}/sendMessage',json={'chat_id':chat,'text':text},timeout=15); r.raise_for_status()
        data=r.json()
        if not data.get('ok'):raise RuntimeError(data.get('description','Telegram recusou a mensagem'))

def telegram_money(value):
    try:return f"R$ {float(value):,.2f}".replace(',','_').replace('.',',').replace('_','.')
    except (TypeError,ValueError):return 'sem cotação'

def telegram_date(value):
    return str(value).replace('T',' ')[:16] if value else 'não informado'

def telegram_send_lines(token,chat,title,lines):
    chunks=[]; current=title
    for line in lines:
        candidate=current+'\n'+line
        if len(candidate)>3700 and current!=title:
            chunks.append(current); current=title+' (continuação)'
            candidate=current+'\n'+line
        if len(candidate)>4000:line=line[:3900]+'…'
        current+='\n'+line
    if current:chunks.append(current)
    for message in chunks:send_telegram(token,chat,message)

def telegram_quotes_reply(token,chat):
    # Read only the last values already stored by the monitor; this path never
    # calls Yahoo Finance or brapi.
    with db() as c:
        rows=[dict(r) for r in c.execute('SELECT ticker,enabled,price,quote_time,checked_at,status,error,quote_source FROM assets ORDER BY ticker')]
    lines=[]
    for row in rows:
        price=telegram_money(row['price'])
        flags=[]
        if not row['enabled']:flags.append('pausado')
        if row['status']=='stale':flags.append('cotação desatualizada')
        elif row['status']=='error':flags.append('sem cotação válida')
        details=[]
        if row['price'] is not None:
            details.append(f"ref. {telegram_date(row['quote_time'])}")
            details.append(f"consulta {telegram_date(row['checked_at'])}")
            if row['quote_source']:details.append(row['quote_source'])
        elif row['checked_at']:
            details.append(f"última consulta {telegram_date(row['checked_at'])}")
        if flags:details.extend(flags)
        lines.append(f"{row['ticker']} — {price}"+(f" · {' · '.join(details)}" if details else ''))
    if not lines:lines=['Nenhum ativo cadastrado.']
    telegram_send_lines(token,chat,'📊 Últimas cotações salvas (sem consultar APIs)',lines)

def telegram_alerts_reply(token,chat):
    # An active alert must be enabled together with its asset. Price and status
    # are read from SQLite exactly as stored by the existing monitor.
    with db() as c:
        rows=[dict(r) for r in c.execute('''SELECT a.ticker,a.price,a.quote_time,a.checked_at,a.status,
          x.target,x.condition,x.armed FROM alerts x JOIN assets a ON a.id=x.asset_id
          WHERE x.enabled=1 AND a.enabled=1 ORDER BY a.ticker,x.target,x.id''')]
    lines=[]
    for row in rows:
        rule='acima' if row['condition']=='above' else 'abaixo'
        current=telegram_money(row['price']) if row['price'] is not None else 'sem cotação salva'
        state='armado' if row['armed'] else 'condição atingida; aguardando rearme'
        if row['status']=='stale':state+=' · cotação desatualizada'
        lines.append(f"{row['ticker']} — {rule} de {telegram_money(row['target'])} · atual {current} · {state}")
    if not lines:lines=['Nenhum alerta ativo em ativos monitorados.']
    telegram_send_lines(token,chat,'🔔 Alertas ativos (valores já salvos)',lines)

def telegram_handle_command(token,configured_chat,message):
    chat=message.get('chat') or {}
    if str(chat.get('id',''))!=str(configured_chat).strip():return
    text=str(message.get('text') or '').strip()
    if not text.startswith('/'):return
    parts=text.split();command=parts[0].split('@',1)[0].lower()
    if command=='/silenciar':
        try:
            hours=float(parts[1].replace(',','.')) if len(parts)==2 else 0
            if not math.isfinite(hours) or hours<=0:raise ValueError()
            now()+timedelta(hours=hours)
            with telegram_send_lock:
                # The confirmation is sent before the silence begins.
                if not telegram_muted_until():
                    try:send_telegram(token,configured_chat,f'Notificações suspensas por {hours:g} hora(s). Use /reativar para voltar antes.')
                    except Exception as e:log.warning('Confirmação de silêncio falhou (%s).',type(e).__name__)
                set_telegram_mute(hours)
        except (ValueError,OverflowError):
            if not telegram_muted_until():send_telegram(token,configured_chat,'Use /silenciar 2 para suspender por duas horas.')
        return
    if command in ('/reativar','/dessilenciar'):
        set_telegram_mute()
        send_telegram(token,configured_chat,'Notificações reativadas.')
        return
    if telegram_muted_until():return
    if command in ('/cotacoes','/cotacao','/precos'):
        telegram_quotes_reply(token,configured_chat)
    elif command=='/alertas':
        telegram_alerts_reply(token,configured_chat)
    elif command in ('/start','/ajuda','/help'):
        send_telegram(token,configured_chat,'Comandos do Stock Monitor:\n/cotacoes — últimas cotações salvas.\n/alertas — alertas ativos.\n/silenciar 2 — suspender por duas horas.\n/reativar — reativar imediatamente.')
    else:
        send_telegram(token,configured_chat,'Comando não reconhecido. Use /ajuda para ver os comandos.')

telegram_registered_bot=None
def register_telegram_commands(token,bot_id):
    global telegram_registered_bot
    if telegram_registered_bot==bot_id:return
    try:
        response=requests.post(f'https://api.telegram.org/bot{token}/setMyCommands',json={'commands':[
            {'command':'cotacoes','description':'Mostrar últimas cotações salvas'},
            {'command':'alertas','description':'Listar alertas ativos'},
            {'command':'silenciar','description':'Suspender mensagens por horas (ex.: /silenciar 2)'},
            {'command':'reativar','description':'Reativar mensagens imediatamente'},
            {'command':'ajuda','description':'Mostrar comandos'}]},timeout=15)
        response.raise_for_status()
        if not response.json().get('ok'):raise RuntimeError('Telegram recusou o registro dos comandos')
        telegram_registered_bot=bot_id
    except Exception as e:
        # Do not log exception text: requests errors can include the bot token URL.
        log.warning('Não foi possível registrar o menu de comandos Telegram (%s).',type(e).__name__)

def telegram_command_worker():
    while True:
        try:
            cfg=settings(); token=decrypt(cfg.get('telegram_token')); configured_chat=decrypt(cfg.get('chat_id')).strip()
            if not token or not configured_chat:
                time.sleep(10);continue
            bot_id=hashlib.sha256(token.encode()).hexdigest()[:16]
            register_telegram_commands(token,bot_id)
            offset_key='telegram_offset_'+bot_id
            with db() as c:
                row=c.execute('SELECT value FROM worker_state WHERE key=?',(offset_key,)).fetchone()
            params={'timeout':25,'allowed_updates':json.dumps(['message'])}
            if row:
                try:params['offset']=int(row['value'])
                except (TypeError,ValueError):pass
            try:
                response=requests.get(f'https://api.telegram.org/bot{token}/getUpdates',params=params,timeout=(5,35))
                if response.status_code==409:
                    log.warning('Telegram getUpdates está indisponível enquanto houver um webhook ativo.')
                    time.sleep(30);continue
                response.raise_for_status();payload=response.json()
                if not payload.get('ok'):raise RuntimeError('Telegram recusou getUpdates')
                for update in payload.get('result') or []:
                    try:
                        telegram_handle_command(token,configured_chat,update.get('message') or {})
                    except Exception as e:
                        # Keep the update unacknowledged so a transient send error can retry.
                        log.warning('Falha ao responder comando Telegram (%s).',type(e).__name__)
                        break
                    with db() as c:
                        c.execute('INSERT INTO worker_state(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                            (offset_key,str(int(update.get('update_id',0))+1)))
            except Exception as e:
                # The API URL contains the bot token, so log only the exception class.
                log.warning('Polling do Telegram falhou (%s).',type(e).__name__)
                time.sleep(10)
        except Exception as e:
            log.warning('Worker de comandos Telegram falhou (%s).',type(e).__name__)
            time.sleep(10)
def quote_asset(ticker, cfg):
    if cfg['simulated'] or SIMULATE:
        # deterministic, changing sample quote, useful for UI and rule testing
        import hashlib
        base=8+(int(hashlib.sha256(ticker.encode()).hexdigest()[:6],16)%9000)/100
        price=round(base+(int(time.time()//60)%9-4)*0.07,2)
        return price,now().strftime('%Y-%m-%d %H:%M:%S'),'SIMULADO','SIMULAÇÃO'
    try:
        price,ref=yahoo_quote(ticker,cfg)
        return price,ref,'Yahoo Finance',''
    except Exception as yahoo_error:
        log.info('Yahoo falhou para %s; usando brapi como alternativa: %s',ticker,yahoo_error)
        try:
            price,ref,status=brapi_quote(ticker,cfg)
            return price,ref,'brapi',''
        except Exception as e:
            raise RuntimeError(f'Yahoo: {yahoo_error}; brapi: {e}') from e
def record_query(ticker,ok,status,detail,source='brapi'):
    with db() as c:c.execute('INSERT INTO queries(ticker,occurred_at,success,status_code,detail,source) VALUES(?,?,?,?,?,?)',(ticker,now().isoformat(),int(ok),status,(detail or '')[:300],source))

class ApiBudgetExceeded(RuntimeError):pass
data_b3_request_lock=threading.Lock()

def _dadosb3_get_unlocked(path,api_key_override=None,use_api_key=True):
    cfg=settings(); token=api_key_override or decrypt(cfg.get('dadosb3_key'))
    if use_api_key and not token:raise RuntimeError('Configure a chave gratuita da Dados B3 nas configurações.')
    limit=int(cfg['dadosb3_daily_limit']); used=api_daily_usage('dadosb3')
    if used>=limit:raise ApiBudgetExceeded('Limite diário da Dados B3 atingido.')
    # Persist the attempt before sending so HTTP/network failures also consume a request.
    with db() as c:
        cur=c.execute('INSERT INTO api_requests(source,occurred_at,success,detail) VALUES(?,?,0,?)',('dadosb3',now().isoformat(),path))
        request_id=cur.lastrowid
    headers={'Accept':'application/json'}
    if use_api_key:headers['X-API-Key']=token
    try:
        response=requests.get('https://dadosb3.com'+path,headers=headers,timeout=25)
        status=response.status_code
        detail=''
        try:payload=response.json()
        except ValueError:payload={}
        ok=response.ok
        error_body=payload if isinstance(payload,dict) else {}
        if not ok:detail=redact_sensitive(error_body.get('erro') or error_body.get('error') or error_body.get('message') or error_body.get('detail') or f'HTTP {status}',token)[:300]
        with db() as c:c.execute('UPDATE api_requests SET success=?,status_code=?,detail=? WHERE id=?',(int(ok),status,detail,request_id))
        if not ok:raise requests.HTTPError(detail or f'HTTP {status}',response=response)
        if not isinstance(payload,dict):raise RuntimeError('A resposta da Dados B3 não é um objeto JSON.')
        return payload
    except Exception as e:
        detail=redact_sensitive(e,token)[:300]
        with db() as c:c.execute('UPDATE api_requests SET success=0,detail=? WHERE id=?',(detail,request_id))
        raise RuntimeError(detail) from None

def dadosb3_get(path,api_key_override=None,use_api_key=True):
    with data_b3_request_lock:return _dadosb3_get_unlocked(path,api_key_override,use_api_key)

def dividend_source_meta(item,asset_type):
    def value(key):return str(item.get(key) or '').strip().upper()
    # Dates and amounts can be corrected by the source. Keep the installment
    # number in the identity so separate payments cannot overwrite each other.
    identity=[value('tipo') or value('label'),value('tipo_acao'),value('acao_corporativa'),
              value('data_aprovacao') or value('relativo_a'),value('parcela')]
    return json.dumps(identity,ensure_ascii=False,separators=(',',':'))

def fingerprint_event(event):
    raw='|'.join(str(event.get(k) or '') for k in ('kind','amount','ex_date','payment_date','approved_on','description'))
    return hashlib.sha256(raw.encode()).hexdigest()[:24]

def event_message(event,action):
    return (f"{action} · Stock Monitor\n{event['ticker']} — {event['kind']}\n"
            f"Valor: R$ {event['amount']:.6f} por ação/cota\n"
            f"Data-com: {event.get('ex_date') or 'não informada'}\nPagamento: {event.get('payment_date') or 'não informado'}")

notify_lock=threading.Lock()
notification_retry_after={}
def send_dividend_notice(event,kind,fingerprint,action):
    if kind not in ('new','ex_date','payment_date'):return False
    cfg=settings(); token=decrypt(cfg['telegram_token']); chat=decrypt(cfg['chat_id'])
    retry_key=(event['event_key'],kind,fingerprint)
    if notification_retry_after.get(retry_key,datetime.min.replace(tzinfo=TZ))>now():return False
    with notify_lock:
        with db() as c:
            if not c.execute('''SELECT 1 FROM assets WHERE ticker=? AND enabled=1 AND dividend_baseline_pending=0
                AND (dividend_quiet_until IS NULL OR dividend_quiet_until<=?)''',(event['ticker'],now().isoformat())).fetchone():return False
            row=c.execute('SELECT status FROM dividend_notifications WHERE event_key=? AND kind=? AND fingerprint=?',(event['event_key'],kind,fingerprint)).fetchone()
            if row and row['status'] in ('sent','suppressed'):return True
            c.execute('INSERT OR IGNORE INTO dividend_notifications(event_key,kind,fingerprint,status) VALUES(?,?,?,?)',(event['event_key'],kind,fingerprint,'pending'))
        if telegram_muted_until():
            with db() as c:c.execute("UPDATE dividend_notifications SET status='suppressed' WHERE event_key=? AND kind=? AND fingerprint=?",(event['event_key'],kind,fingerprint))
            return False
        if not token or not chat:return False
        try:send_telegram(token,chat,event_message(event,action))
        except TelegramMuted:
            with db() as c:c.execute("UPDATE dividend_notifications SET status='suppressed' WHERE event_key=? AND kind=? AND fingerprint=?",(event['event_key'],kind,fingerprint))
            return False
        except Exception as e:
            notification_retry_after[retry_key]=now()+timedelta(minutes=15)
            log.warning('Telegram falhou para provento %s (%s).',event['ticker'],type(e).__name__);return False
        with db() as c:c.execute("UPDATE dividend_notifications SET status='sent',sent_at=? WHERE event_key=? AND kind=? AND fingerprint=?",(now().isoformat(),event['event_key'],kind,fingerprint))
    return True

def retry_pending_notifications():
    with db() as c:rows=[dict(x) for x in c.execute('''SELECT n.kind AS notice_kind,n.fingerprint AS notify_fingerprint,d.* FROM dividend_notifications n JOIN dividends d ON d.event_key=n.event_key JOIN assets a ON a.ticker=d.ticker AND a.enabled=1 AND a.dividend_baseline_pending=0 WHERE n.status='pending' AND n.kind IN ('new','ex_date','payment_date') LIMIT 100''')]
    labels={'new':'Novo provento identificado','changed':'Provento alterado','cancelled':'Provento cancelado','ex_date':'Amanhã é a data-com','payment_date':'Pagamento previsto para amanhã'}
    for row in rows:send_dividend_notice(row,row['notice_kind'],row['notify_fingerprint'],labels.get(row['notice_kind'],'Atualização de provento'))

def normalize_dividend(ticker,item,asset_type):
    try:amount=float(item.get('valor',item.get('rate',item.get('rawRate'))))
    except (TypeError,ValueError):return None
    if not math.isfinite(amount) or amount<=0:return None
    def iso(value):return str(value)[:10] if value else None
    return {'ticker':ticker,'source_meta':dividend_source_meta(item,asset_type),
        'kind':str(item.get('tipo') or item.get('label') or 'Provento').strip().upper(),
        'amount':amount,'ex_date':iso(item.get('data_com') or item.get('lastDatePrior') or item.get('exDate')),
        'payment_date':iso(item.get('data_pagamento') or item.get('paymentDate')),
        'approved_on':iso(item.get('data_aprovacao') or item.get('approvedOn')),
        'description':str(item.get('acao_corporativa') or item.get('relativo_a') or item.get('remarks') or '')[:250]}

def dividend_values(event):
    return tuple(event.get(k) for k in ('kind','amount','ex_date','payment_date','approved_on'))

def match_dividends(events,stored):
    # Match unchanged rows first. The API may reorder rows or return multiple
    # installments with the same approval date.
    remaining=set(range(len(stored))); matches={}; unmatched=[]
    for i,event in enumerate(events):
        candidates=[j for j in remaining if dividend_values(stored[j])==dividend_values(event) and
                    (not stored[j].get('source_meta') or stored[j]['source_meta']==event['source_meta'])]
        if len(candidates)>1:
            same=[j for j in candidates if stored[j].get('source_meta')==event['source_meta']]
            if same:candidates=same
        if candidates:
            j=min(candidates);matches[i]=j;remaining.remove(j)
        else:unmatched.append(i)
    # A correction is accepted only when the source identity or a date
    # identifies one unambiguous record in both directions.
    def compatible(event,old):
        if event['kind']!=old['kind']:return False
        def identity_parts(row):
            try:return json.loads(row.get('source_meta') or '[]')
            except (TypeError,ValueError):return []
        left,right=identity_parts(event),identity_parts(old)
        # Share class and installment distinguish payments with the same dates.
        if len(left)==len(right)==5 and any(left[k] and right[k] and left[k]!=right[k] for k in (1,4)):return False
        return bool((event.get('approved_on') and event['approved_on']==old.get('approved_on')) or
                    (event.get('ex_date') and event['ex_date']==old.get('ex_date')) or
                    (event.get('payment_date') and event['payment_date']==old.get('payment_date')) or
                    (event.get('source_meta') and event['source_meta']==old.get('source_meta') and len(left)==5 and bool(left[3])))
    for i in unmatched:
        candidates=[j for j in remaining if compatible(events[i],stored[j])]
        if len(candidates)!=1:continue
        j=candidates[0]
        if sum(compatible(events[k],stored[j]) for k in unmatched if k not in matches)!=1:continue
        matches[i]=j;remaining.remove(j)
    return matches,remaining

def suppress_next_day_notice(c,event):
    tomorrow=(now().date()+timedelta(days=1)).isoformat()
    for kind,field in (('ex_date','ex_date'),('payment_date','payment_date')):
        if event.get(field)==tomorrow:
            c.execute("INSERT OR IGNORE INTO dividend_notifications(event_key,kind,fingerprint,sent_at,status) VALUES(?,?,?,?, 'suppressed')",
                (event['event_key'],kind,tomorrow,now().isoformat()))

def suppress_pending_ticker_notices(c,ticker):
    c.execute("UPDATE dividend_notifications SET status='suppressed' WHERE status='pending' AND event_key IN (SELECT event_key FROM dividends WHERE ticker=?)",(ticker,))

def fetch_asset_dividends(ticker,asset_type):
    if asset_type=='auto':asset_type=detect_asset_type(ticker)
    # Older database rows may still say "stock" for a BDR.
    if asset_type=='stock' and detect_asset_type(ticker)=='bdr':asset_type='bdr'
    if asset_type=='fii':
        payload=dadosb3_get('/fiis/'+quote(ticker,safe=''),use_api_key=False)
        items=payload.get('proventos_recentes')
        if not isinstance(items,list):raise RuntimeError('Resposta da Dados B3 sem a lista de proventos do FII.')
        return items,bool(items)
    if asset_type=='etf':
        payload=dadosb3_get('/etfs/'+quote(ticker,safe=''))
        items=payload.get('proventos') or payload.get('proventos_recentes')
        return (items if isinstance(items,list) else []),isinstance(items,list)
    if asset_type=='bdr':
        payload=dadosb3_get('/bdrs/'+quote(ticker,safe=''))
        items=payload.get('proventos') or payload.get('proventos_recentes')
        if not isinstance(items,list):raise RuntimeError('Resposta da Dados B3 sem a lista de proventos do BDR.')
        return items,True
    # Fractions use an F suffix at some brokers (PETR4F), while Dados B3
    # publishes the parent share code (PETR4).
    source_ticker=re.sub(r'F$','',ticker) if re.fullmatch(r'[A-Z]{4}\d{1,2}F',ticker) else ticker
    payload=dadosb3_get('/empresas/'+quote(source_ticker,safe='')+'/dividendos',use_api_key=False)
    items=payload.get('proventos')
    if not isinstance(items,list):raise RuntimeError('Resposta da Dados B3 sem a lista de proventos da ação.')
    coverage=payload.get('cobertura') or {}
    if not items and isinstance(coverage,dict) and coverage.get('situacao') not in ('sem_proventos_confirmado','sem_proventos_confirmados','sem_proventos'):
        raise RuntimeError('A Dados B3 não confirmou a cobertura de proventos deste ativo.')
    return items,True

def _sync_ticker(ticker,asset_type):
    with db() as c:
        asset=c.execute('SELECT id,dividend_baseline_pending,dividend_generation,dividend_quiet_until FROM assets WHERE ticker=?',(ticker,)).fetchone()
        if asset and asset['dividend_baseline_pending']:
            c.execute('UPDATE assets SET dividend_import_attempt_at=? WHERE id=? AND dividend_generation=?',(now().isoformat(),asset['id'],asset['dividend_generation']))
    if not asset:return {'ticker':ticker,'ok':False,'skipped':True}
    generation=asset['dividend_generation']; initial_import=bool(asset['dividend_baseline_pending'])
    try:
        raw_items,complete=fetch_asset_dividends(ticker,asset_type)
        effective_type=asset_type if asset_type!='auto' else detect_asset_type(ticker)
        if effective_type=='stock' and detect_asset_type(ticker)=='bdr':effective_type='bdr'
        if effective_type=='stock':
            match=re.search(r'(3|4|11)F?$',ticker)
            share_class={'3':'ON','4':'PN','11':'UNT'}.get(match.group(1)) if match else None
            if share_class:
                raw_items=[item for item in raw_items if not isinstance(item,dict) or not item.get('tipo_acao') or str(item['tipo_acao']).upper()==share_class]
        # The FII endpoint returns a recent window, so absence cannot establish cancellation.
        if effective_type=='fii':complete=False
        events=[]; fingerprints=set();invalid=False
        for item in raw_items:
            event=normalize_dividend(ticker,item,effective_type) if isinstance(item,dict) else None
            if not event:
                invalid=True;continue
            identity=(event['source_meta'],dividend_values(event))
            if identity not in fingerprints:events.append(event);fingerprints.add(identity)
        if invalid:complete=False
        if not events and (invalid or raw_items):raise RuntimeError('A Dados B3 retornou proventos inválidos.')
        notices=[];stamp=now().isoformat();today=now().date().isoformat()
        with db() as c:
            current=c.execute('SELECT id,dividend_generation,dividend_baseline_pending FROM assets WHERE ticker=?',(ticker,)).fetchone()
            if not current or current['id']!=asset['id'] or current['dividend_generation']!=generation:
                return {'ticker':ticker,'ok':False,'skipped':True}
            initial_import=initial_import or bool(current['dividend_baseline_pending'])
            # Repeated manual refreshes on the day of an addition remain quiet,
            # even when the provider returns a different historical window.
            quiet=initial_import or bool(asset['dividend_quiet_until'] and asset['dividend_quiet_until']>now().isoformat())
            stored=[dict(x) for x in c.execute("SELECT * FROM dividends WHERE ticker=? AND status!='superseded'",(ticker,))]
            matches,remaining=match_dividends(events,stored)
            for i,event in enumerate(events):
                old=stored[matches[i]] if i in matches else None
                if old:
                    event['event_key']=old['event_key']
                    c.execute('''UPDATE dividends SET kind=?,amount=?,ex_date=?,payment_date=?,approved_on=?,description=?,source_meta=?,status='active',updated_at=?,seen_at=? WHERE event_key=?''',
                        (event['kind'],event['amount'],event['ex_date'],event['payment_date'],event['approved_on'],event['description'],event['source_meta'],stamp,stamp,event['event_key']))
                    # Corrections update the saved record without a new-provento notice.
                else:
                    event['event_key']=uuid.uuid4().hex
                    c.execute('''INSERT INTO dividends(ticker,event_key,kind,amount,ex_date,payment_date,approved_on,description,source_meta,status,updated_at,seen_at)
                        VALUES(?,?,?,?,?,?,?,?,?,'active',?,?)''',(ticker,event['event_key'],event['kind'],event['amount'],event['ex_date'],event['payment_date'],event['approved_on'],event['description'],event['source_meta'],stamp,stamp))
                    # An old distribution with a future payment can reappear
                    # when the provider expands its history. Require a current
                    # record date or approval before sending a new notice.
                    current_notice=(event.get('ex_date') or '')>=today or (
                        (event.get('approved_on') or '')>=today and (event.get('payment_date') or '')>=today)
                    if not quiet and current_notice:
                        notices.append((event,'new',fingerprint_event(event),'Novo provento identificado'))
                if initial_import:suppress_next_day_notice(c,event)
            # Missing upcoming payments can be cancelled only for complete responses.
            for j in remaining:
                old=stored[j]
                if initial_import and complete and not old.get('source_meta'):
                    c.execute("UPDATE dividends SET status='superseded',updated_at=? WHERE event_key=?",(stamp,old['event_key']))
                    continue
                if complete:
                    if old['status']=='active' and (old.get('payment_date') or '')>=today:
                        c.execute("UPDATE dividends SET status='cancelled',updated_at=? WHERE event_key=?",(stamp,old['event_key']))
            if initial_import:suppress_pending_ticker_notices(c,ticker)
            c.execute('INSERT INTO dividend_syncs(ticker,synced_at,success,error) VALUES(?,?,1,NULL) ON CONFLICT(ticker) DO UPDATE SET synced_at=excluded.synced_at,success=1,error=NULL',(ticker,stamp))
            if events or complete:
                c.execute('UPDATE assets SET dividend_baseline_pending=0 WHERE id=? AND dividend_generation=?',(asset['id'],generation))
                if initial_import and asset['dividend_quiet_until']:
                    c.execute('UPDATE assets SET dividend_quiet_until=? WHERE id=? AND dividend_generation=?',(new_asset_quiet_until(),asset['id'],generation))
        for event,notice_kind,fp,action in notices:
            with db() as c:active=c.execute('SELECT 1 FROM assets WHERE id=? AND ticker=? AND dividend_generation=? AND dividend_baseline_pending=0 AND enabled=1',(asset['id'],ticker,generation)).fetchone()
            if active:send_dividend_notice(event,notice_kind,fp,action)
        return {'ticker':ticker,'ok':True,'events':len(events)}
    except Exception as e:
        log.warning('Sincronização Dados B3 falhou para %s: %s',ticker,e)
        with db() as c:c.execute('INSERT INTO dividend_syncs(ticker,synced_at,success,error) VALUES(?,?,0,?) ON CONFLICT(ticker) DO UPDATE SET synced_at=excluded.synced_at,success=0,error=excluded.error',(ticker,now().isoformat(),str(e)[:300]))
        return {'ticker':ticker,'ok':False,'error':str(e)}

dividend_sync_lock=threading.Lock()
def notify_next_day_events():
    tomorrow=(now().date()+timedelta(days=1)).isoformat()
    with db() as c:rows=[dict(x) for x in c.execute("SELECT d.* FROM dividends d JOIN assets a ON a.ticker=d.ticker AND a.enabled=1 AND a.dividend_baseline_pending=0 WHERE d.status='active' AND (d.ex_date=? OR d.payment_date=?)",(tomorrow,tomorrow)).fetchall()]
    for event in rows:
        if event['ex_date']==tomorrow:
            send_dividend_notice(event,'ex_date',tomorrow,'Amanhã é a data-com')
        if event['payment_date']==tomorrow:
            send_dividend_notice(event,'payment_date',tomorrow,'Pagamento previsto para amanhã')
def notify_and_update(asset,price,cfg):
    with db() as c:alerts=c.execute('SELECT * FROM alerts WHERE asset_id=? AND enabled=1',(asset['id'],)).fetchall()
    for a in alerts:
        true=price>a['target'] if a['condition']=='above' else price<a['target']
        if not true and not a['armed']:
            with db() as c:c.execute('UPDATE alerts SET armed=1 WHERE id=?',(a['id'],))
        elif true and a['armed']:
            token,chat=decrypt(cfg['telegram_token']),decrypt(cfg['chat_id'])
            if token and chat:
                message=f"🔔 Stock Monitor\n{asset['ticker']}: R$ {price:.2f}\nAlvo: {'acima' if a['condition']=='above' else 'abaixo'} de R$ {a['target']:.2f}"
                try:send_telegram(token,chat,message)
                except TelegramMuted:pass
                except Exception as e:
                    log.warning('Telegram falhou para %s (%s).',asset['ticker'],type(e).__name__);continue
                with db() as c:c.execute('UPDATE alerts SET armed=0 WHERE id=?',(a['id'],))
            else:log.info('Alerta atingido para %s, mas Telegram não configurado.',asset['ticker'])
def update_quote(asset):
    cfg=settings()
    try:price,ref,source,detail=quote_asset(asset['ticker'],cfg)
    except Exception as e:
        with db() as c:c.execute('UPDATE assets SET checked_at=?,status=?,error=? WHERE id=? AND ticker=?',
            (now().isoformat(),'stale' if asset['price'] is not None else 'error',str(e)[:300],asset['id'],asset['ticker']))
        return False,str(e)
    if source=='Yahoo Finance':record_query(asset['ticker'],True,None,'Cotação via Yahoo Finance',source='Yahoo Finance')
    with db() as c:
        changed=c.execute('UPDATE assets SET price=?,quote_time=?,checked_at=?,status=?,error=NULL,quote_source=? WHERE id=? AND ticker=? AND enabled=1',
            (price,ref,now().isoformat(),'simulated' if detail else 'ok',source,asset['id'],asset['ticker'])).rowcount
    if not changed:return False,'Ativo alterado durante a consulta.'
    notify_and_update(asset,price,cfg)
    return True,source

job_start_lock=threading.Lock()
def job_item_status(job_id,ticker,status,detail=None):
    with db() as c:c.execute('UPDATE monitor_job_items SET status=?,detail=? WHERE job_id=? AND ticker=?',(status,detail,job_id,ticker))

def run_monitor_job(job_id,kind):
    try:
        with db() as c:
            c.execute("UPDATE monitor_jobs SET status='running' WHERE id=?",(job_id,))
            items=[dict(x) for x in c.execute('SELECT * FROM monitor_job_items WHERE job_id=? ORDER BY position',(job_id,))]
        for item in items:
            ticker=item['ticker'];job_item_status(job_id,ticker,'running')
            try:
                with db() as c:row=c.execute('SELECT * FROM assets WHERE ticker=?',(ticker,)).fetchone()
                if not row:ok,detail=False,'Ativo removido.'
                elif kind=='quotes':ok,detail=update_quote(dict(row)) if row['enabled'] else (False,'Ativo pausado.')
                else:
                    with dividend_sync_lock:
                        with db() as c:
                            last=c.execute('SELECT synced_at,success FROM dividend_syncs WHERE ticker=?',(ticker,)).fetchone()
                            current=c.execute('SELECT * FROM assets WHERE ticker=?',(ticker,)).fetchone()
                        if not current:ok,detail=False,'Ativo removido.'
                        elif not item['force'] and not current['dividend_baseline_pending'] and last and last['success'] and datetime.fromisoformat(last['synced_at']).date()==now().date():ok,detail=True,'Já sincronizado hoje.'
                        elif not item['force'] and last and not last['success'] and now()-datetime.fromisoformat(last['synced_at'])<timedelta(minutes=15):ok,detail=False,'Aguardando nova tentativa após falha.'
                        elif SIMULATE or settings()['simulated']:ok,detail=True,'Modo simulado.'
                        else:
                            result=_sync_ticker(ticker,current['asset_type']);ok=result.get('ok',False)
                            detail=result.get('error') or (f"{result.get('events',0)} proventos processados." if ok else 'Sincronização interrompida.')
                job_item_status(job_id,ticker,'success' if ok else 'error',str(detail)[:300])
            except Exception as e:
                log.warning('Falha no processamento de %s (%s).',ticker,type(e).__name__)
                job_item_status(job_id,ticker,'error',str(e)[:300])
    finally:
        with db() as c:
            c.execute("UPDATE monitor_job_items SET status='error',detail='Processamento interrompido.' WHERE job_id=? AND status IN ('queued','running')",(job_id,))
            c.execute("UPDATE monitor_jobs SET status='finished',finished_at=? WHERE id=?",(now().isoformat(),job_id))
            if kind=='dividends' and c.execute("SELECT 1 FROM monitor_jobs WHERE id=? AND scope='all'",(job_id,)).fetchone():
                c.execute("INSERT INTO worker_state(key,value) VALUES('daily_dividend_sync',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",(now().date().isoformat(),))
            # Keep recent progress available across page reloads.
            c.execute("DELETE FROM monitor_jobs WHERE status='finished' AND id NOT IN (SELECT id FROM monitor_jobs ORDER BY created_at DESC LIMIT 30)")

def start_monitor_job(kind,force=False,ticker=None,background=True):
    with job_start_lock:
        with db() as c:
            scope=ticker or 'all'
            active=c.execute("SELECT id FROM monitor_jobs WHERE kind=? AND scope=? AND status IN ('queued','running') ORDER BY created_at LIMIT 1",(kind,scope)).fetchone()
            if active:return active['id']
            if ticker:rows=c.execute('SELECT ticker FROM assets WHERE ticker=? ORDER BY ticker',(ticker,)).fetchall()
            elif kind=='quotes':rows=c.execute('SELECT ticker FROM assets WHERE enabled=1 ORDER BY ticker').fetchall()
            else:rows=c.execute('SELECT ticker FROM assets ORDER BY ticker').fetchall()
            job_id=uuid.uuid4().hex
            c.execute("INSERT INTO monitor_jobs(id,kind,scope,status,created_at) VALUES(?,?,?,'queued',?)",(job_id,kind,scope,now().isoformat()))
            c.executemany("INSERT INTO monitor_job_items(job_id,ticker,position,status,force) VALUES(?,?,?,'queued',?)",
                [(job_id,r['ticker'],i,int(force)) for i,r in enumerate(rows)])
    if background:threading.Thread(target=run_monitor_job,args=(job_id,kind),daemon=True).start()
    else:run_monitor_job(job_id,kind)
    return job_id

def cycle():return start_monitor_job('quotes',background=False)
def sync_all_dividends():return start_monitor_job('dividends',background=False)
def worker():
    while True:
        try:
            sync_day=None
            with db() as c:
                row=c.execute("SELECT value FROM worker_state WHERE key='daily_dividend_sync'").fetchone()
                if row:sync_day=row['value']
                pending_import=bool(c.execute('''SELECT 1 FROM assets a
                    WHERE a.dividend_baseline_pending=1 AND (a.dividend_import_attempt_at IS NULL OR a.dividend_import_attempt_at<?) LIMIT 1''',
                    ((now()-timedelta(minutes=15)).isoformat(),)).fetchone())
            cfg=settings()
            if not (SIMULATE or cfg['simulated']) and (sync_day!=now().date().isoformat() or pending_import):sync_all_dividends()
            retry_pending_notifications()
            notify_next_day_events()
            if is_market_open():
                with db() as c: due=c.execute("SELECT MAX(checked_at) FROM assets WHERE enabled=1").fetchone()[0]
                # run on start of each configured interval, based on last successful/error check
                elapsed=999999
                if due:
                    try:elapsed=(now()-datetime.fromisoformat(due)).total_seconds()/60
                    except ValueError:pass
                if elapsed>=max(1,int(cfg['interval_minutes'])):cycle()
        except Exception:log.exception('Falha no ciclo do monitor.')
        time.sleep(30)
threading.Thread(target=worker,name='price-monitor',daemon=True).start()
threading.Thread(target=telegram_command_worker,name='telegram-commands',daemon=True).start()

@app.get('/')
def index(): return render_template('index.html',simulation=SIMULATE)
@app.get('/health')
def health():return jsonify(status='ok',time=now().isoformat())
@app.get('/api/dashboard')
def dashboard():
    cfg=settings(); used=monthly_usage(); limit=int(cfg['monthly_limit']); rows=[]
    with db() as c:
        for a in c.execute('SELECT * FROM assets ORDER BY ticker'):
            d=dict(a); d['alerts']=[dict(x) for x in c.execute('SELECT id,target,condition,enabled,armed FROM alerts WHERE asset_id=? ORDER BY id',(a['id'],))]; rows.append(d)
        logs=[dict(x) for x in c.execute('SELECT * FROM queries ORDER BY id DESC LIMIT 30')]
    estimate=monthly_estimate(len([a for a in rows if a['enabled']]),int(cfg['interval_minutes']))
    dados_used=api_daily_usage('dadosb3'); brapi_today=api_daily_usage('brapi'); daily_limit=int(cfg['dadosb3_daily_limit'])
    blocked=cfg.get('yahoo_blocked_until')
    if blocked:
        try:
            if datetime.fromisoformat(blocked)<=now():blocked=None
        except ValueError:blocked=None
    with db() as c:syncs=[dict(x) for x in c.execute('SELECT * FROM dividend_syncs ORDER BY synced_at DESC LIMIT 20')]
    return jsonify(assets=rows,settings={'interval_minutes':cfg['interval_minutes'],'monthly_limit':limit,'dadosb3_daily_limit':daily_limit,'api_configured':bool(cfg['api_key']),'dadosb3_configured':bool(cfg.get('dadosb3_key')),'telegram_configured':bool(cfg['telegram_token'] and cfg['chat_id']),'simulated':bool(cfg['simulated'] or SIMULATE),'yahoo_blocked_until':blocked},usage={'used':used,'limit':limit,'remaining':max(0,limit-used),'percent':round(used/limit*100,1) if limit else 0,'estimate':estimate},api_usage={'dadosb3':{'today':dados_used,'limit':daily_limit,'remaining':max(0,daily_limit-dados_used),'percent':round(dados_used/daily_limit*100,1) if daily_limit else 0,'reset_at':period_start()},'brapi':{'today':brapi_today,'month':used,'limit_month':limit,'remaining_month':max(0,limit-used),'percent_month':round(used/limit*100,1) if limit else 0},'combined_today':dados_used+brapi_today},market_open=is_market_open(),history=logs,dividend_syncs=syncs)
def monthly_estimate(n,interval):
    dt=now(); total=0
    days=calendar.monthrange(dt.year,dt.month)[1]
    h=holidays.country_holidays('BR',years=dt.year)
    for day in range(1,days+1):
        d=date(dt.year,dt.month,day)
        if d.weekday()<5 and d not in h:total+=max(0,math.ceil((7*60)/max(1,interval)))
    return n*total
@app.post('/api/assets')
def add_asset():
    data=request.get_json(force=True); ticker=str(data.get('ticker','')).strip().upper()
    asset_type=str(data.get('asset_type','auto')).lower()
    if not re.fullmatch(r'[A-Z0-9.-]{1,20}',ticker):return jsonify(error='Informe um código de ativo válido (letras, números, ponto ou hífen).'),400
    if asset_type not in ('auto','stock','fii','etf','bdr'):return jsonify(error='Tipo de ativo inválido.'),400
    if asset_type=='auto':asset_type=detect_asset_type(ticker)
    try:
        with db() as c:c.execute('INSERT INTO assets(ticker,enabled,asset_type,dividend_baseline_pending,dividend_generation,dividend_quiet_until) VALUES(?,1,?,1,?,?)',(ticker,asset_type,uuid.uuid4().hex,new_asset_quiet_until()))
        start_monitor_job('dividends',ticker=ticker)
        return jsonify(ok=True)
    except sqlite3.IntegrityError:return jsonify(error='Este ativo já está cadastrado.'),409
@app.patch('/api/assets/<int:asset_id>')
def edit_asset(asset_id):
    data=request.get_json(force=True); sync_after=None
    with db() as c:
        current=c.execute('SELECT ticker,asset_type,enabled FROM assets WHERE id=?',(asset_id,)).fetchone()
        if not current:return jsonify(error='Ativo não encontrado.'),404
        ticker=current['ticker'];asset_type=current['asset_type']
        if 'ticker' in data:
            new_ticker=str(data['ticker']).strip().upper()
            if not re.fullmatch(r'[A-Z0-9.-]{1,20}',new_ticker):return jsonify(error='Código inválido.'),400
            if new_ticker!=ticker:
                try:c.execute('UPDATE assets SET ticker=?,dividend_baseline_pending=1,dividend_generation=?,dividend_quiet_until=? WHERE id=?',(new_ticker,uuid.uuid4().hex,new_asset_quiet_until(),asset_id))
                except sqlite3.IntegrityError:return jsonify(error='Código já cadastrado.'),409
                ticker=new_ticker;sync_after=(ticker,asset_type)
        if 'asset_type' in data:
            new_type=str(data['asset_type']).lower()
            if new_type not in ('auto','stock','fii','etf','bdr'):return jsonify(error='Tipo de ativo inválido.'),400
            if new_type=='auto':new_type=detect_asset_type(ticker)
            if new_type!=asset_type:
                c.execute('UPDATE assets SET asset_type=?,dividend_baseline_pending=1,dividend_generation=?,dividend_quiet_until=? WHERE id=?',(new_type,uuid.uuid4().hex,new_asset_quiet_until(),asset_id))
                asset_type=new_type;sync_after=(ticker,asset_type)
        if 'enabled' in data:
            enabled=int(bool(data['enabled']))
            if enabled!=current['enabled']:c.execute('UPDATE assets SET enabled=? WHERE id=?',(enabled,asset_id))
    if sync_after:start_monitor_job('dividends',ticker=sync_after[0])
    return jsonify(ok=True)
@app.delete('/api/assets/<int:asset_id>')
def delete_asset(asset_id):
    with db() as c:c.execute('DELETE FROM assets WHERE id=?',(asset_id,)); changed=c.total_changes
    return (jsonify(ok=True) if changed else (jsonify(error='Ativo não encontrado.'),404))
@app.post('/api/assets/<int:asset_id>/alerts')
def add_alert(asset_id):
    d=request.get_json(force=True)
    try:target=float(d['target']); condition=d['condition']
    except (KeyError,TypeError,ValueError):return jsonify(error='Informe preço-alvo e condição.'),400
    if target<=0 or condition not in ('above','below'):return jsonify(error='Preço ou condição inválida.'),400
    with db() as c:
        if not c.execute('SELECT 1 FROM assets WHERE id=?',(asset_id,)).fetchone():return jsonify(error='Ativo não encontrado.'),404
        c.execute('INSERT INTO alerts(asset_id,target,condition,created_at) VALUES(?,?,?,?)',(asset_id,target,condition,now().isoformat()))
    return jsonify(ok=True)
@app.patch('/api/alerts/<int:alert_id>')
def edit_alert(alert_id):
    d=request.get_json(force=True)
    with db() as c:
        row=c.execute('SELECT * FROM alerts WHERE id=?',(alert_id,)).fetchone()
        if not row:return jsonify(error='Alerta não encontrado.'),404
        target=float(d.get('target',row['target'])); condition=d.get('condition',row['condition'])
        if target<=0 or condition not in ('above','below'):return jsonify(error='Alerta inválido.'),400
        enabled=int(bool(d.get('enabled',row['enabled'])))
        c.execute('UPDATE alerts SET target=?,condition=?,enabled=?,armed=1 WHERE id=?',(target,condition,enabled,alert_id))
    return jsonify(ok=True)
@app.delete('/api/alerts/<int:alert_id>')
def delete_alert(alert_id):
    with db() as c:c.execute('DELETE FROM alerts WHERE id=?',(alert_id,)); changed=c.total_changes
    return (jsonify(ok=True) if changed else (jsonify(error='Alerta não encontrado.'),404))
@app.put('/api/settings')
def save_settings():
    d=request.get_json(force=True); cfg=settings()
    try:interval=int(d.get('interval_minutes',cfg['interval_minutes'])); limit=int(d.get('monthly_limit',cfg['monthly_limit']))
    except (ValueError,TypeError):return jsonify(error='Intervalo e limite devem ser números inteiros.'),400
    if interval<1 or interval>1440 or limit<1:return jsonify(error='Intervalo mínimo 1 minuto; limite deve ser maior que zero.'),400
    try:dados_limit=int(d.get('dadosb3_daily_limit',cfg['dadosb3_daily_limit']))
    except (ValueError,TypeError):return jsonify(error='O limite diário da Dados B3 deve ser inteiro.'),400
    if dados_limit<1:return jsonify(error='O limite diário da Dados B3 deve ser maior que zero.'),400
    new_simulated=int(bool(d.get('simulated',cfg['simulated'])))
    sync_after_save=bool((str(d.get('dadosb3_key') or '').strip()) or (cfg['simulated'] and not new_simulated))
    with db() as c:
        c.execute('UPDATE settings SET interval_minutes=?,monthly_limit=?,dadosb3_daily_limit=?,simulated=? WHERE id=1',(interval,limit,dados_limit,int(bool(d.get('simulated',cfg['simulated'])))))
        for key in ('api_key','dadosb3_key','telegram_token','chat_id'):
            if key in d and d[key] is not None and str(d[key]).strip():c.execute(f'UPDATE settings SET {key}=? WHERE id=1',(encrypt(str(d[key]).strip()),))
    if sync_after_save:start_monitor_job('dividends',force=True)
    return jsonify(ok=True)
@app.post('/api/test/brapi')
def test_brapi():
    d=request.get_json(silent=True) or {}; cfg=settings()
    if d.get('api_key'):cfg['api_key']=encrypt(d['api_key'])
    try:
        price,ref,status=brapi_quote('PETR4',cfg)
        return jsonify(ok=True,message=f'Conexão brapi OK · PETR4 R$ {price:.2f} · referência {ref}')
    except Exception as e:return jsonify(ok=False,error=str(e)),502
@app.post('/api/test/dadosb3')
def test_dadosb3():
    d=request.get_json(silent=True) or {}; key=str(d.get('dadosb3_key') or '').strip()
    try:
        # A BDR route requires an API key, so this verifies the credential and
        # not merely the public, no-key sample endpoint for WEGE3.
        payload=dadosb3_get('/bdrs/NVDC34',key or None,use_api_key=True)
        n=len(payload.get('proventos') or [])
        return jsonify(ok=True,message=f'Dados B3 OK · NVDC34 · {n} proventos encontrados. Esta chamada entrou na cota diária.')
    except Exception as e:return jsonify(ok=False,error=str(e)),502
@app.post('/api/test/telegram')
def test_telegram():
    d=request.get_json(silent=True) or {}; cfg=settings(); token=d.get('telegram_token') or decrypt(cfg['telegram_token']); chat=d.get('chat_id') or decrypt(cfg['chat_id'])
    if not token or not chat:return jsonify(ok=False,error='Informe o token e o Chat ID. Salve ou preencha os campos.'),400
    try:send_telegram(token,chat,'✅ Teste de conexão do Stock Monitor.');return jsonify(ok=True,message='Mensagem de teste enviada. Confira o Telegram.')
    except TelegramMuted:return jsonify(ok=False,error='Telegram silenciado. Use /reativar para voltar.'),409
    except Exception as e:return jsonify(ok=False,error=f'Falha no Telegram ({type(e).__name__}).'),502
@app.post('/api/run-cycle')
def run_cycle():
    return jsonify(ok=True,job_id=start_monitor_job('quotes'),message='Consulta iniciada em segundo plano.')

@app.get('/api/dividends')
def list_dividends():
    with db() as c:
        events=[dict(x) for x in c.execute('''SELECT d.* FROM dividends d JOIN assets a ON a.ticker=d.ticker WHERE d.status!='superseded' ORDER BY COALESCE(d.payment_date,d.ex_date) DESC,d.ticker LIMIT 1000''')]
    cfg=settings(); used=api_daily_usage('dadosb3'); limit=int(cfg['dadosb3_daily_limit'])
    return jsonify(events=events,usage={'used':used,'limit':limit,'remaining':max(0,limit-used),'percent':round(used/limit*100,1),'reset_at':period_start()})

@app.post('/api/sync-dividends')
def sync_dividends():
    return jsonify(ok=True,job_id=start_monitor_job('dividends',force=True),message='Sincronização de rendimentos iniciada.')

@app.get('/api/jobs/<job_id>')
def get_monitor_job(job_id):
    with db() as c:
        row=c.execute('SELECT * FROM monitor_jobs WHERE id=?',(job_id,)).fetchone()
        if not row:return jsonify(error='Consulta não encontrada.'),404
        items=[dict(x) for x in c.execute('SELECT ticker,status,detail FROM monitor_job_items WHERE job_id=? ORDER BY position',(job_id,))]
    return jsonify(job=dict(row),items=items)

@app.get('/api/jobs')
def recent_monitor_jobs():
    with db() as c:
        candidates=c.execute('''SELECT * FROM monitor_jobs ORDER BY
            CASE WHEN status IN ('queued','running') AND scope='all' THEN 0
                 WHEN status IN ('queued','running') THEN 1 ELSE 2 END, created_at DESC''').fetchall()
        jobs=[];seen=set()
        for row in candidates:
            if row['kind'] not in seen:jobs.append(dict(row));seen.add(row['kind'])
        for job in jobs:job['items']=[dict(x) for x in c.execute('SELECT ticker,status,detail FROM monitor_job_items WHERE job_id=? ORDER BY position',(job['id'],))]
    return jsonify(jobs=jobs,telegram_muted_until=telegram_muted_until().isoformat() if telegram_muted_until() else None)
