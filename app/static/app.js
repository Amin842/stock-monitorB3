const $=id=>document.getElementById(id);
let state=null, currentPage='monitor', incomeEvents=[];
let incomeSort={key:'ex_date',direction:'desc'};
let refreshing=false, pollingJobs=false, jobTimer=null;
const observedJobs=new Map();
const jobStates={queued:'Na fila',running:'Consultando',success:'Concluído',error:'Falhou'};

async function api(url,method='GET',body){
  const r=await fetch(url,{method,headers:{'Content-Type':'application/json'},body:body?JSON.stringify(body):undefined});
  let d={};try{d=await r.json()}catch{}
  if(!r.ok)throw Error(d.error||`Falha HTTP ${r.status}`);return d;
}
function toast(t){const e=$('toast');e.textContent=t;e.classList.add('show');setTimeout(()=>e.classList.remove('show'),3000)}
function esc(s){return String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}
function fmt(s){if(!s)return'—';try{return new Date(s).toLocaleString('pt-BR',{dateStyle:'short',timeStyle:'short'})}catch{return s}}
function dateFmt(s){if(!s)return'—';try{return new Date(`${s}T12:00:00`).toLocaleDateString('pt-BR')}catch{return s}}
function applyTheme(theme){document.documentElement.dataset.theme=theme;$('themeToggle').checked=theme==='dark';$('themeLabel').textContent=theme==='dark'?'Modo escuro':'Modo claro'}
function setTheme(theme){localStorage.setItem('stock-monitor-theme',theme);applyTheme(theme)}
function showPage(page){currentPage=page;const income=page==='income';$('monitorPage').classList.toggle('hidden',income);$('incomePage').classList.toggle('hidden',!income);$('tabMonitor').classList.toggle('active',!income);$('tabIncome').classList.toggle('active',income);if(income)loadIncome()}
function displayAssetType(v){return ({stock:'Ação',fii:'FII',etf:'ETF',bdr:'BDR',auto:'Automático'})[v]||'Ativo'}

function renderJob(kind,entry){
  const panel=$(kind==='quotes'?'quoteProgress':'incomeProgress');
  if(!entry){panel.classList.add('hidden');return}
  panel.classList.remove('hidden');
  const {job,items}=entry,done=items.filter(x=>x.status==='success'||x.status==='error').length;
  const errors=items.filter(x=>x.status==='error').length,active=job.status!=='finished';
  const summary=panel.querySelector('.job-summary');
  summary.textContent=`${done} de ${items.length} concluídos${errors?' · '+errors+' com falha':''}${active?' · em andamento':' · finalizado'}`;
  panel.querySelector('.job-bar').style.width=(items.length?done/items.length*100:100)+'%';
  panel.querySelector('.job-items').innerHTML=items.map(item=>`<div class="job-item ${esc(item.status)}"><span class="job-dot"></span><b>${esc(item.ticker)}</b><span class="job-state">${esc(jobStates[item.status]||item.status)}</span>${item.detail?`<small>${esc(item.detail)}</small>`:''}</div>`).join('')||'<p class="muted">Nenhum ativo para consultar.</p>';
  const button=$(kind==='quotes'?'quoteSyncButton':'incomeSyncButton');
  if(button)button.disabled=active&&job.scope==='all';
}
async function pollJobs(){
  if(pollingJobs)return;
  pollingJobs=true;clearTimeout(jobTimer);
  try{
    const data=await api('/api/jobs');
    let finished=false;
    for(const entry of data.jobs){
      const previous=observedJobs.get(entry.job.id);
      if(previous&&previous!=='finished'&&entry.job.status==='finished')finished=true;
      observedJobs.set(entry.job.id,entry.job.status);
    }
    renderJob('quotes',data.jobs.find(x=>x.job.kind==='quotes'));
    renderJob('dividends',data.jobs.find(x=>x.job.kind==='dividends'));
    const mute=$('telegramMuteStatus');
    if(mute){mute.classList.toggle('hidden',!data.telegram_muted_until);mute.textContent=data.telegram_muted_until?`Telegram silenciado até ${fmt(data.telegram_muted_until)}.`:''}
    if(finished)refresh();
    if(data.jobs.some(x=>x.job.status==='queued'||x.job.status==='running'))jobTimer=setTimeout(pollJobs,1200);
    else jobTimer=setTimeout(pollJobs,15000);
  }catch(e){jobTimer=setTimeout(pollJobs,5000)}
  finally{pollingJobs=false}
}

function updateIncomeKinds(){
  const select=$('incomeKindFilter');if(!select)return;
  const selected=select.value,kinds=[...new Set(incomeEvents.map(e=>String(e.kind||'Provento')))].sort((a,b)=>a.localeCompare(b,'pt-BR'));
  select.innerHTML='<option value="">Todos os tipos</option>'+kinds.map(k=>`<option value="${esc(k)}">${esc(k)}</option>`).join('');
  if(kinds.includes(selected))select.value=selected;
}
function sortIncome(key){
  if(incomeSort.key===key)incomeSort.direction=incomeSort.direction==='asc'?'desc':'asc';
  else incomeSort={key,direction:['amount','ex_date','payment_date'].includes(key)?'desc':'asc'};
  renderIncomeRows();
}
function renderIncomeRows(){
  if(!$('dividendRows'))return;
  const ticker=$('incomeTickerFilter').value.trim().toLocaleUpperCase('pt-BR'),kind=$('incomeKindFilter').value;
  const exFrom=$('incomeExFrom').value,exTo=$('incomeExTo').value,payFrom=$('incomePayFrom').value,payTo=$('incomePayTo').value,status=$('incomeStatusFilter').value;
  const rows=incomeEvents.filter(e=>{
    const ex=e.ex_date||'',payment=e.payment_date||'';
    return (!ticker||String(e.ticker||'').toLocaleUpperCase('pt-BR').includes(ticker))&&
      (!kind||String(e.kind||'Provento')===kind)&&(!status||e.status===status)&&
      (!exFrom||(ex&&ex>=exFrom))&&(!exTo||(ex&&ex<=exTo))&&
      (!payFrom||(payment&&payment>=payFrom))&&(!payTo||(payment&&payment<=payTo));
  });
  const key=incomeSort.key,direction=incomeSort.direction==='asc'?1:-1;
  rows.sort((a,b)=>{
    const av=a[key],bv=b[key];
    if(av==null||av==='')return bv==null||bv==''?0:1;
    if(bv==null||bv==='')return -1;
    const cmp=key==='amount'?Number(av)-Number(bv):String(av).localeCompare(String(bv),'pt-BR',{numeric:true,sensitivity:'base'});
    return cmp*direction;
  });
  const labels={ticker:'Ativo',kind:'Tipo',amount:'Valor por ação/cota',ex_date:'Data-com',payment_date:'Pagamento',status:'Estado'};
  for(const [sortKey,label] of Object.entries(labels)){
    const button=$(`sort-${sortKey}`);if(button){button.textContent=label+(key===sortKey?(direction===1?' ↑':' ↓'):'');button.parentElement.setAttribute('aria-sort',key===sortKey?(direction===1?'ascending':'descending'):'none')}
  }
  $('incomeResultCount').textContent=`Exibindo ${rows.length.toLocaleString('pt-BR')} de ${incomeEvents.length.toLocaleString('pt-BR')} rendimentos`;
  $('dividendRows').innerHTML=rows.map(e=>`<tr><td><b>${esc(e.ticker)}</b></td><td>${esc(e.kind)}</td><td>R$ ${Number(e.amount).toLocaleString('pt-BR',{minimumFractionDigits:2,maximumFractionDigits:6})}</td><td>${dateFmt(e.ex_date)}</td><td>${dateFmt(e.payment_date)}</td><td class="${e.status==='cancelled'?'bad':'ok'}">${e.status==='cancelled'?'Cancelado':'Ativo'}</td></tr>`).join('')||`<tr><td colspan="6" class="muted">${incomeEvents.length?'Nenhum rendimento corresponde aos filtros.':'Nenhum provento sincronizado. Sincronize os ativos; ETFs e BDRs precisam de chave Dados B3 válida.'}</td></tr>`;
}
function clearIncomeFilters(){
  for(const id of ['incomeTickerFilter','incomeKindFilter','incomeExFrom','incomeExTo','incomePayFrom','incomePayTo','incomeStatusFilter'])$(id).value='';
  renderIncomeRows();
}

async function refresh(){
  if(refreshing)return;
  refreshing=true;$('connectionStatus').textContent='Carregando painel…';$('connectionStatus').className='connection-status loading';
  try{
    state=await api('/api/dashboard');const u=state.usage,apis=state.api_usage;
    $('used').textContent=u.used.toLocaleString('pt-BR');$('limitText').textContent=`de ${u.limit.toLocaleString('pt-BR')} consultas brapi no mês`;
    $('remaining').textContent=u.remaining.toLocaleString('pt-BR');$('estimate').textContent=u.estimate.toLocaleString('pt-BR');
    $('percent').textContent=u.percent.toLocaleString('pt-BR')+'%';$('bar').style.width=Math.min(100,u.percent)+'%';
    $('bar').style.background=u.percent>=90?'#bd4438':u.percent>=80?'#d39326':'var(--green)';
    $('market').textContent=state.market_open?'● Mercado aberto':'● Mercado fechado';$('market').classList.toggle('closed',!state.market_open);
    $('mode').textContent=state.settings.simulated?'Modo simulado ativo':`Yahoo Finance principal · brapi alternativa${state.settings.yahoo_blocked_until?' · Yahoo em pausa até '+fmt(state.settings.yahoo_blocked_until):''}`;
    $('warning').classList.toggle('hidden',u.percent<80);$('warning').textContent=u.percent>=100?'Limite mensal da brapi atingido. Cotações Yahoo continuam ativas; fallback brapi suspenso.':`Consumo brapi próximo do limite: ${u.percent}% utilizado (${u.remaining} consultas disponíveis).`;
    $('assetList').innerHTML=state.assets.map(a=>{
      const quoteState=a.status==='stale'?`Cotação desatualizada · última consulta ${fmt(a.checked_at)}${a.error?' · '+esc(a.error):''}`:a.status==='error'?esc(a.error||'Erro na consulta'):a.status==='simulated'?'Cotação simulada':a.checked_at?'Atualizado '+fmt(a.checked_at):'Aguardando primeira consulta';
      return `<div class="asset"><div><div class="ticker">${esc(a.ticker)} <span class="type-tag">${displayAssetType(a.asset_type)}</span>${a.enabled?'':' <span class="chip paused">Pausado</span>'}</div><div class="assetstate"><i class="dot ${a.status==='error'||a.status==='stale'?'error':''}"></i>${quoteState}</div></div><div class="price">${a.price==null?'—':`R$ ${Number(a.price).toLocaleString('pt-BR',{minimumFractionDigits:2})}`}<small>${a.quote_source?'Fonte: '+esc(a.quote_source)+' · ':''}${a.quote_time?'Referência: '+esc(a.quote_time):'Sem cotação'}</small></div><div class="alertchips">${a.alerts.length?a.alerts.map(x=>`<span class="alertitem"><span class="chip ${!x.enabled?'paused':''} ${!x.armed?'triggered':''}" title="${x.enabled?(x.armed?'Armado':'Condição atingida'):'Alerta pausado'}">${x.condition==='above'?'↑ acima':'↓ abaixo'} R$ ${Number(x.target).toLocaleString('pt-BR',{minimumFractionDigits:2})}</span><button class="alertaction" title="Editar alerta" onclick="editAlert(${x.id},${x.target},'${x.condition}')">✎</button><button class="alertaction" title="${x.enabled?'Pausar':'Reativar'} alerta" onclick="toggleAlert(${x.id},${!x.enabled})">${x.enabled?'Ⅱ':'▶'}</button><button class="alertaction" title="Excluir alerta" onclick="deleteAlert(${x.id})">×</button></span>`).join(''):'<span class="muted">Sem alertas</span>'}</div><div class="assetbuttons"><button class="mini" onclick="openAlert(${a.id})">＋ Alerta</button><button class="mini" onclick="openAsset(${a.id})">Editar</button><button class="mini" onclick="toggleAsset(${a.id},${!a.enabled})">${a.enabled?'Pausar':'Reativar'}</button><button class="mini" onclick="deleteAsset(${a.id},'${esc(a.ticker)}')">Excluir</button></div></div>`;
    }).join('');
    $('empty').classList.toggle('hidden',state.assets.length>0);$('assetList').classList.toggle('hidden',state.assets.length===0);
    $('history').innerHTML=state.history.map(x=>`<tr><td><b>${esc(x.ticker)}</b></td><td>${esc(x.source||'brapi')}</td><td>${fmt(x.occurred_at)}</td><td class="${x.success?'ok':'bad'}">${x.success?'Sucesso':'Erro'+(x.status_code?' · '+x.status_code:'')}</td><td>${esc(x.detail||'—')}</td></tr>`).join('')||'<tr><td colspan="5" class="muted">Nenhuma cotação registrada.</td></tr>';
    if(currentPage==='income')await loadIncome();
    $('connectionStatus').textContent='Painel atualizado';$('connectionStatus').className='connection-status success';
  }catch(e){$('connectionStatus').textContent='Falha ao carregar painel';$('connectionStatus').className='connection-status failure';toast(e.message)}
  finally{refreshing=false}
}

async function loadIncome(){
  const panel=$('incomeLoadStatus');if(panel){panel.textContent='Carregando rendimentos…';panel.className='inline-status loading'}
  try{
    const d=await api('/api/dividends'),u=d.usage,apis=state?.api_usage;
    $('db3Used').textContent=`${u.used.toLocaleString('pt-BR')} / ${u.limit.toLocaleString('pt-BR')}`;
    $('db3Left').textContent=`${u.remaining.toLocaleString('pt-BR')} consultas restantes`;
    $('db3Percent').textContent=u.percent.toLocaleString('pt-BR')+'%';$('db3Bar').style.width=Math.min(100,u.percent)+'%';
    $('db3Bar').style.background=u.percent>=100?'#bd4438':u.percent>=80?'#d39326':'var(--green)';
    $('brapiToday').textContent=apis.brapi.today.toLocaleString('pt-BR');$('apiCombined').textContent=apis.combined_today.toLocaleString('pt-BR');
    $('brapiRemaining').textContent=apis.brapi.remaining_month.toLocaleString('pt-BR');$('brapiPercent').textContent=apis.brapi.percent_month.toLocaleString('pt-BR')+'%';
    $('brapiMonth').textContent=`${apis.brapi.month.toLocaleString('pt-BR')} / ${apis.brapi.limit_month.toLocaleString('pt-BR')} consultas`;
    $('brapiBar').style.width=Math.min(100,apis.brapi.percent_month)+'%';$('brapiBar').style.background=apis.brapi.percent_month>=100?'#bd4438':apis.brapi.percent_month>=80?'#d39326':'var(--green)';
    const warnDb3=u.percent>=80,warnBrapi=apis.brapi.percent_month>=80;
    $('apiWarning').classList.toggle('hidden',!warnDb3&&!warnBrapi);
    $('apiWarning').textContent=warnDb3&&u.percent>=100?'Limite diário Dados B3 atingido. Novas consultas foram interrompidas.':warnDb3&&warnBrapi?`Atenção: Dados B3 em ${u.percent}% do limite diário e brapi em ${apis.brapi.percent_month}% do limite mensal.`:warnDb3?`Atenção: ${u.percent}% do limite diário Dados B3 utilizado (${u.remaining} restantes).`:apis.brapi.percent_month>=100?'Limite mensal brapi atingido; fallback brapi suspenso.':`Atenção: ${apis.brapi.percent_month}% do limite mensal brapi utilizado.`;
    $('db3Reset').textContent=`Último reinício da contagem: ${fmt(u.reset_at)} · próxima reinicialização à meia-noite.`;
    incomeEvents=d.events;updateIncomeKinds();renderIncomeRows();
    const syncs=state?.dividend_syncs||[];const latest=syncs[0];$('syncStatus').textContent=latest?`${latest.success?'Última sincronização: ':'Falha em '}${fmt(latest.synced_at)}${latest.success?'':` · ${esc(latest.error||'')}`}`:'Aguardando sincronização';
    $('db3Syncs').textContent=syncs.length?`Ativos sincronizados recentemente: ${syncs.map(s=>`${s.ticker} (${s.success?'OK':'erro'})`).join(' · ')}`:'Nenhuma sincronização registrada.';
    if(panel){panel.textContent='Rendimentos carregados';panel.className='inline-status success'}
  }catch(e){if(panel){panel.textContent='Falha ao carregar rendimentos';panel.className='inline-status failure'}toast(e.message)}
}

function closeDialog(id){$(id).close()}
function openAsset(id=null){const a=id?state.assets.find(x=>x.id===id):null;$('assetId').value=a?.id||'';$('assetDialogTitle').textContent=a?'Editar ativo':'Adicionar ativo';$('assetTicker').value=a?.ticker||'';$('assetType').value=a?.asset_type||'auto';$('assetDialog').showModal();$('assetTicker').focus()}
function addAsset(){openAsset()}
async function saveAsset(){
  const id=$('assetId').value,ticker=$('assetTicker').value.trim().toUpperCase(),asset_type=$('assetType').value;
  try{if(id)await api('/api/assets/'+id,'PATCH',{ticker,asset_type});else await api('/api/assets','POST',{ticker,asset_type});closeDialog('assetDialog');toast(id?'Ativo atualizado':'Ativo adicionado; histórico de proventos será consultado');await refresh()}catch(e){toast(e.message)}
}
async function toggleAsset(id,enabled){try{await api('/api/assets/'+id,'PATCH',{enabled});toast(enabled?'Ativo reativado':'Ativo pausado');refresh()}catch(e){toast(e.message)}}
async function deleteAsset(id,ticker){if(!confirm(`Excluir ${ticker} e todos os seus alertas?`))return;try{await api('/api/assets/'+id,'DELETE');toast('Ativo excluído');refresh()}catch(e){toast(e.message)}}
function openAlert(assetId,alertId=null,target='',condition='above'){$('alertAssetId').value=assetId;$('alertId').value=alertId||'';$('alertDialogTitle').textContent=alertId?'Editar alerta':'Adicionar alerta';$('alertTarget').value=target||'';$('alertCondition').value=condition;$('alertDialog').showModal();$('alertTarget').focus()}
function editAlert(id,target,condition){const a=state.assets.find(asset=>asset.alerts.some(x=>x.id===id));openAlert(a?.id,id,target,condition)}
async function saveAlert(){
  const aid=$('alertAssetId').value,id=$('alertId').value,body={target:$('alertTarget').value,condition:$('alertCondition').value};
  try{if(id)await api('/api/alerts/'+id,'PATCH',body);else await api(`/api/assets/${aid}/alerts`,'POST',body);closeDialog('alertDialog');toast(id?'Alerta atualizado':'Alerta adicionado');refresh()}catch(e){toast(e.message)}
}
async function toggleAlert(id,enabled){try{await api('/api/alerts/'+id,'PATCH',{enabled});toast(enabled?'Alerta reativado':'Alerta pausado');refresh()}catch(e){toast(e.message)}}
async function deleteAlert(id){if(!confirm('Excluir este alerta?'))return;try{await api('/api/alerts/'+id,'DELETE');toast('Alerta excluído');refresh()}catch(e){toast(e.message)}}
async function runCycle(){try{await api('/api/run-cycle','POST',{});toast('Consulta iniciada');await pollJobs();setTimeout(refresh,1500)}catch(e){toast(e.message)}}
async function syncDividends(){try{const d=await api('/api/sync-dividends','POST',{});toast(d.message);await pollJobs();setTimeout(loadIncome,1500)}catch(e){toast(e.message)}}

function openSettings(){
  const s=state.settings;$('interval').value=s.interval_minutes;$('monthlyLimit').value=s.monthly_limit;$('dadosb3Limit').value=s.dadosb3_daily_limit;
  $('simulated').checked=s.simulated;$('apiKey').value='';$('dadosb3Key').value='';$('tgToken').value='';$('chatId').value='';$('testResult').textContent='';$('settingsDialog').showModal();
}
async function saveSettings(){
  try{await api('/api/settings','PUT',{interval_minutes:$('interval').value,monthly_limit:$('monthlyLimit').value,dadosb3_daily_limit:$('dadosb3Limit').value,simulated:$('simulated').checked,api_key:$('apiKey').value,dadosb3_key:$('dadosb3Key').value,telegram_token:$('tgToken').value,chat_id:$('chatId').value});closeDialog('settingsDialog');toast('Configurações salvas');refresh()}catch(e){toast(e.message)}
}
async function testBrapi(){const result=$('testResult');result.textContent='Testando…';try{const d=await api('/api/test/brapi','POST',{api_key:$('apiKey').value});result.textContent=d.message;result.style.color='var(--green)'}catch(e){result.textContent=e.message;result.style.color='#bd4438'}}
async function testDadosB3(){const result=$('testResult');result.textContent='Testando…';try{const d=await api('/api/test/dadosb3','POST',{dadosb3_key:$('dadosb3Key').value});result.textContent=d.message;result.style.color='var(--green)';refresh()}catch(e){result.textContent=e.message;result.style.color='#bd4438';refresh()}}
async function testTelegram(){const result=$('testResult');result.textContent='Enviando…';try{const d=await api('/api/test/telegram','POST',{telegram_token:$('tgToken').value,chat_id:$('chatId').value});result.textContent=d.message;result.style.color='var(--green)'}catch(e){result.textContent=e.message;result.style.color='#bd4438'}}

applyTheme(localStorage.getItem('stock-monitor-theme')||'light');
refresh();pollJobs();setInterval(refresh,15000);
