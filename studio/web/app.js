'use strict';
const $ = s => document.querySelector(s);
const escapeHtml = s => String(s ?? '').replace(/[&<>"']/g, ch => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[ch]));
const paths = {
  folder:'M3 19V5h7l2 3h9v11z',plus:'M12 5v14M5 12h14',close:'M5 5l14 14M5 19 19 5',
  agents:'M10 5h4v4h-4zM3 16h6v5H3zM15 16h6v5h-6zM12 9v4M6 16v-3h12v3',
  target:'M21 12a9 9 0 1 1-9-9M17 12a5 5 0 1 1-5-5M12 12 21 3M17 3v4h4',
  graph:'M3 4h6v6H3zM15 14h6v6h-6zM6 10v7h9M15 4h6v6h-6zM9 7h6',
  scan:'M4 9V4h5M15 4h5v5M4 15v5h5M15 20h5v-5M2 12h20',
  db:'M4 6a8 3 0 1 0 16 0 8 3 0 1 0-16 0v12a8 3 0 0 0 16 0V6M4 12a8 3 0 0 0 16 0',
  chip:'M5 5h14v14H5zM9 9h6v6H9zM9 2v3M15 2v3M9 19v3M15 19v3M2 9h3M2 15h3M19 9h3M19 15h3',
  cloud:'M6 19a4.5 4.5 0 1 1 .5-9A6.5 6.5 0 0 1 19 11a4 4 0 0 1-1 8z',
  code:'M8 6 2 12l6 6M16 6l6 6-6 6M14 4l-4 16',check:'M4 12l5 5L20 6',
  arrow:'M4 12h16M14 6l6 6-6 6',sync:'M21 11a9 9 0 0 0-16-5L3 9m0-6v6h6M3 13a9 9 0 0 0 16 5l2-3m0 6v-6h-6',
  chart:'M4 20V4M4 20h17M8 16v-5M13 16V7M18 16V3',
  clock:'M21 12a9 9 0 1 0-18 0 9 9 0 0 0 18 0M12 7v5l3 2'
};
const icon = name => `<i data-icon="${name}" aria-hidden="true"><svg viewBox="0 0 24 24"><path d="${paths[name]}"/></svg></i>`;
document.querySelectorAll('[data-icon]').forEach(i => i.outerHTML=icon(i.dataset.icon));
const labels = {evolution:'Эволюция агентов',workbench:'Рабочая область',agents:'Агенты проекта',goals:'Цели проекта',playbooks:'Сценарии и Goal Engine',memory:'Память и сессии',graph:'Архитектура кода',audit:'Аудит проекта',recommendations:'Рекомендации проекта',disclosures:'Разрешения MCP',pmap:'Карта PMAP',router:'Router агентов',usage:'Контекст и токены'};
const stateLabel = {active:'В работе',paused:'Пауза',done:'Завершена'};
const when = t => new Date(t).toLocaleString('ru-RU',{day:'2-digit',month:'short',hour:'2-digit',minute:'2-digit'});
const page = () => Object.hasOwn(labels,location.hash.slice(1)) ? location.hash.slice(1) : 'agents';
const action = (name,label,css='',id='') => `<button type="button" class="${css}" data-action="${name}" data-id="${id}">${label}</button>`;
const e = escapeHtml;
let folders=[], project, goals=[], providers={models:[]}, session, dialogSubmit;
const sessions = new Map();

async function api(name, data) {
  const options = data === undefined ? {} : {method:'POST',headers:{'Content-Type':'application/json','X-Studio':'1'},body:JSON.stringify(data)};
  const response = await fetch('/api/'+name,options);
  const value = await response.json();
  if (!response.ok) throw new Error(value.error || 'Запрос не выполнен.');
  return value;
}
api('version').then(v=>{if(typeof v.version==='string'&&/^\d+\.\d+\.\d+$/.test(v.version))$('#studio-version').textContent='· v'+v.version;}).catch(()=>{});
function notice(message='') {
  $('#notice').textContent=message;
  $('#notice').hidden=!message;
}
function modal(title,html,button,save) {
  $('#modal-title').textContent=title;
  $('#fields').innerHTML=html;
  $('#form-error').textContent='';
  const submit=$('#dialog-form [type=submit]');
  submit.textContent=button || '';
  submit.hidden=!save;
  dialogSubmit=save;
  $('#modal').showModal();
}
$('#dialog-form').onsubmit=async ev=>{
  ev.preventDefault();
  const submit=$('#dialog-form [type=submit]');
  if (!dialogSubmit || submit.disabled) return;
  submit.disabled=true;
  const data=Object.fromEntries(new FormData(ev.target));
  const controls=[...ev.target.querySelectorAll('button[type=button],input,textarea')];
  controls.forEach(el=>el.disabled=true);
  try {
    const keep=await dialogSubmit(data);
    if (!keep) $('#modal').close();
  } catch(err) { $('#form-error').textContent=err.message; }
  finally {submit.disabled=false;controls.forEach(el=>el.disabled=false);}
};
$('#modal').oncancel=ev=>{if($('#dialog-form [type=submit]').disabled)ev.preventDefault();};
$('#modal').addEventListener('close',()=>{for(const input of $('#modal').querySelectorAll('input[type=password]'))input.value='';});
async function switchFolder(id) {
  const next=folders.find(f=>f.id===Number(id)) || folders[0];
  if (!next) {render();return;}
  if(project!==next)wbClear(session);project=next;
  goals=[];
  localStorage.setItem('studio-folder',String(next.id));
  $('#projects').replaceChildren(...folders.map(f=>new Option(f.name,f.id,false,f.id===next.id)));
  $('#projects').title=next.root;
  if (!sessions.has(next.id)) sessions.set(next.id,{folder:next.id,local:true,query:'',model:'',graph:null});
  session=sessions.get(next.id);
  notice();
  $('#workspace').hidden=true;
  const items=await api('goals',{folder:next.id});
  if (next!==project) return;
  goals=items;
  render();
}
function addFolder() {
  modal('Подключить проект',`<label>Путь к папке<input name="path" placeholder="C:\\Projects\\my-app" required autofocus maxlength="2048"></label>
    <p>Вставь полный путь из Проводника. Исходники читаются при построении схемы и аудите. Папка остаётся на месте.</p>`,
    'Подключить',async data=>{
      const added=await api('folder',data);
      folders=await api('folders');
      await switchFolder(added.id);
    });
}
$('#projects').onchange=ev=>switchFolder(ev.target.value).catch(err=>notice(err.message));
async function refreshModels() {
  providers=await api('providers');
  if (session && !providers.models.includes(session.model)) session.model=providers.models[0] || '';
}
function focusGoal(){return goals.find(g=>g.state==='active') || goals.find(g=>g.state==='paused');}
async function persist(data, previous) {
  const folder=project.id;
  const saved=await api('save',{folder,...data,goal:previous?.id,version:previous?.version});
  if (project.id!==folder) return;
  goals=[saved,...goals.filter(g=>g.id!==saved.id)];
  render();
  notice();
}
function editGoal(goal, draft={}) {
  const value={...goal,...draft};
  modal(goal?'Обновить цель':'Новая цель',`
    <label>Цель<input name="title" value="${e(value.title)}" maxlength="180" required autofocus placeholder="Что должно получиться?"></label>
    <label>Следующий шаг<textarea name="step" required maxlength="3000" rows="4" placeholder="С чего продолжить работу?">${e(value.step)}</textarea></label>
    <label>Критерии готовности<textarea name="criteria" maxlength="3000" placeholder="Как проверить результат?">${e(value.criteria)}</textarea></label>
    <p>Сохранение создаст новую версию в локальной истории. Модели не запустятся.</p>`,
    'Сохранить',async data=>{
      await persist({...data,state:goal?.state || 'active'},goal);
      location.hash='goals';
    });
}
async function changeGoal(goal,state) {
  const {title,step,criteria}=goal;
  await persist({title,step,criteria,state},goal);
}
async function history(goal) {
  const folder=project.id;
  const rows=await api('history',{folder,goal:goal.id});
  if(project.id!==folder || $('#modal').open) return;
  modal('История цели',rows.map(r=>`<article class="panel"><small>v${r.version} · ${when(r.changed)} · ${stateLabel[r.state]}</small>
    <h3>${e(r.title)}</h3><p class="step">${e(r.step)}</p><p>${e(r.criteria)}</p></article>`).join(''));
}
function goalView() {
  $('#actions').innerHTML=action('new',icon('plus')+'Новая цель','primary');
  $('#goals').innerHTML=`<div class="stack"><p>Цели и версии сохраняются на этом ПК. Пауза меняет статус, без запуска фоновых агентов.</p>`+
    (goals.length ? goals.map(g=>`<article class="panel">
       <div class="row"><small class="tag ${g.state==='active'?'good':''}">${stateLabel[g.state]}</small><small>v${g.version} · ${when(g.changed)}</small></div>
       <h2>${e(g.title)}</h2><div><small>Следующий шаг</small><p class="step">${e(g.step)}</p></div>
       ${g.criteria?`<div><small>Критерии готовности</small><p class="step">${e(g.criteria)}</p></div>`:''}
       <div class="actions">${action('edit','Изменить','',g.id)}
        ${action(g.state==='active'?'paused':'active',g.state==='active'?'На паузу':'Продолжить','',g.id)}
        ${g.state!=='done'?action('done','Завершить','',g.id):''}
        ${g.state==='active'?action('pb-for-goal','Сценарий для цели…','',g.id):''}${action('history',icon('clock')+'История','link',g.id)}</div></article>`).join('') :
     '<div class="panel"><h2>Пока нет целей</h2><p>Создай цель и запиши первый шаг, чтобы вернуться к нему после перезапуска.</p></div>')+'</div>';
}

function wires(reverse=false){
  return `<svg class="wires ${reverse?'rev':''}" viewBox="0 0 900 62" preserveAspectRatio="none" aria-hidden="true">
   <path d="M450 0V62M450 0V20Q450 31 439 31H161Q150 31 150 42V62M450 0V20Q450 31 461 31H739Q750 31 750 42V62"/>
   <circle cx="150" cy="61" r="3"/><circle cx="450" cy="61" r="3"/><circle cx="750" cy="61" r="3"/></svg>`;
}
function agentsView(){
  const local=session.local, g=focusGoal(), ready=providers.models.length>0;
  $('#actions').innerHTML=`<div class="segment" role="group" aria-label="Режим работы">
    <button data-action="local" aria-pressed="${local}">${icon('chip')}Только на ПК</button>
    <button data-action="hybrid" aria-pressed="${!local}">${icon('cloud')}Гибридный</button></div>`;
  const agent=(glyph,tag,name,detail,control)=>`<article class="agent"><div class="row"><i class="glyph">${icon(glyph)}</i>${tag}</div><h2>${name}</h2><p>${detail}</p>${control}</article>`;
  const choose=local?'Локальный режим':providers.deepseek?'Ключ задан':'Нет ключа';
  $('#agents').innerHTML=`<div class="grid">
  <article class="board">
    <div class="row"><small>${icon('agents')}Схема работы</small>${action('refresh',icon('sync')+'Обновить','link')}</div>
    <div class="flow">
      <div class="hub">${icon('agents')}<div><h3>Intelligence Studio</h3><p>Цель, контекст и история</p></div></div>
      ${wires()}
      <div class="agents">
        ${agent('chip',ready?'<small class="tag good">Локально</small>':'<small class="tag warm">Недоступна</small>','Qwen',
          ready?'Читает код и предлагает изменения с критериями проверки.':e(providers.error || 'Установи Qwen в Ollama и обнови список моделей.'),action('audit','Аудит кода '+icon('arrow')))}
        ${agent('cloud',`<small class="tag ${local?'':'warm'}">${choose}</small>`,'DeepSeek',
          local?'Облачные запросы выключены. Для второго мнения выбери гибридный режим.':'Проверяет только согласованный текст. Каждый запрос подтверждается отдельно.',
          action('remote',local?'Как подключить':'Второе мнение')+action('deepseek-key','API-ключ','link'))}
        ${agent('code','<small class="tag">Вручную</small>','Codex',
          'Получает задание через буфер обмена. Studio не читает чаты и не запускает процессы.',action('handoff','Подготовить задачу'))}
      </div>
      ${wires(true)}
      <div class="outcome">${icon('check')}<div><h3>Решение за тобой</h3><p>Проверить предложение и сохранить цель</p></div></div>
    </div>
    <p class="caption">${local?'В этом режиме Studio не отправляет запросы в облако.':'Гибридный режим разрешает ручную отправку в DeepSeek. Сам переключатель не расходует токены.'}</p>
  </article>
  <aside class="side stack">
    <div class="panel"><div class="row"><small>Текущая цель</small>${icon('target')}</div>
      ${g?`<h2>${e(g.title)}</h2><span class="tag ${g.state==='active'?'good':'warm'}">${stateLabel[g.state]} · v${g.version}</span>
      <div class="rule"></div><small>Следующий шаг</small><p class="step">${e(g.step.slice(0,250))}${g.step.length>250?'…':''}</p>
      ${action('edit','Обновить цель','primary',g.id)}`:
      `<h2>С чего начнём?</h2><p>Запиши цель и следующий шаг. Они сохранятся после перезапуска.</p>${action('new',icon('plus')+'Создать цель','primary')}`}
    </div>
    <div class="panel"><small>Контекст проекта</small>
      <div><h3>${e(project.name)}</h3><p>${e(project.root)}</p></div>
      <div class="rule"></div>
      <div class="row"><span class="muted">Модели Qwen</span><strong>${providers.models.length}</strong></div>
      <div class="row"><span class="muted">Активные цели</span><strong>${goals.filter(x=>x.state==='active').length}</strong></div>
      ${action('graph',icon('graph')+'Карта импортов')}
    </div>
  </aside></div><article class="panel specialist-panel"><div class="row"><h2>Context Mode и специализированные агенты</h2><small class="tag good">Локально · один GPU-исполнитель</small></div><p>Семь ролей используют одну установленную Qwen. Для точных задач карточки предлагают Qwen 8B, если она установлена: эта модель прошла проверку B/C. Модель можно изменить в Router. Роли не изменяют файлы, не запускают тесты и не сохраняют заметки автоматически.</p><div class="specialist-grid">${Object.entries(routeKinds).filter(([k])=>k==='context'||k==='context_semantic'||k.startsWith('specialist_')).map(([kind,label])=>`<div class="panel"><h3>${e(label)}</h3>${action('specialist-select','Открыть в Router','',kind)}</div>`).join('')}</div></article>`;
}
function handoff() {
  const current=session,g=focusGoal();
  if(current.local){modal('Задание Codex','<p>Для ручной передачи выбери гибридный режим. Studio не запускает модель и не расходует лимит самостоятельно.</p>');return;}
  const prompt=g?[g.title,g.step,g.criteria].filter(Boolean).join('\n\n').slice(0,4000):'';
  let request=null;
  modal('Задание для Codex',`<label>Точный текст задания<textarea name="text" rows="9" maxlength="4000" required>${e(prompt)}</textarea></label>
    <label class="consent"><input type="checkbox" name="ok" required>Подготовить ручную передачу в Codex. Studio ничего не отправит автоматически.</label>`,'Подготовить и скопировать',async data=>{
    if(data.ok!=='on'||current.local)throw new Error('Подтвердите ручную передачу.');
    if(request?.text!==data.text)request={text:data.text,id:crypto.randomUUID()};
    const row=await approvedRouteFromModal('implement','codex',data.text,request.id,current);
    if(row.state!=='handoff_ready'||!row.handoff_text)throw new Error(row.error||'Ручная передача пока не готова.');
    current.routeResult=row;
    await navigator.clipboard.writeText(row.handoff_text);
    notice('Задание скопировано. Codex не запускался.');
  });
  $('#fields textarea').oninput=()=>$('#fields [name=ok]').checked=false;
}
function deepseekSettings(){
  modal('API-ключ DeepSeek',`<p>${providers.deepseek?'Ключ уже задан. Новый ввод заменит его.':'Вставь API-ключ из своего аккаунта DeepSeek.'} Ключ сохраняется только в памяти Studio, не записывается в SQLite или журнал. После перезапуска введи его снова. Настройка ключа не отправляет платный запрос.</p>
    <label>API-ключ<input name="key" type="password" autocomplete="new-password" spellcheck="false" autocapitalize="off" minlength="12" maxlength="256" required></label>
    ${providers.deepseek?action('deepseek-key-clear','Удалить ключ из памяти',''):''}`,'Сохранить в памяти',async data=>{
    try{await api('providers/deepseek-key',{key:data.key});}
    finally{const input=$('#fields input[name=key]');if(input)input.value='';data.key='';}
    await refreshModels();render();notice('Ключ сохранён в памяти процесса. Платный запрос не отправлялся.');
  });
}
async function clearDeepseekKey(){
  await api('providers/deepseek-clear',{});
  if($('#modal').open)$('#modal').close();
  await refreshModels();render();notice('Ключ удалён из памяти Studio.');
}
function remote(card,index){
  if(!providers.deepseek){deepseekSettings();return;}
  if (session.local){
    modal('Второе мнение DeepSeek',`<p>${session.local?'На вкладке «Агенты» выбери гибридный режим. ':''}
      ${!providers.deepseek?'Задай DEEPSEEK_API_KEY в окружении запуска сервера Studio и перезапусти его. Ключ в интерфейс вводить не нужно.':''}</p>
      <p>После настройки можно отправить выбранный текст на проверку. Оплата по тарифу DeepSeek.</p>`);
    return;
  }
  const current=session;let request=null;
  const value=card?['Оцени предложение. Ответь кратко по-русски, укажи риск и дополнительный тест.',card.proposal,card.check].join('\n\n'):'';
  modal('Второе мнение DeepSeek',`<p>${e(providers.remote_model)} · до 800 токенов ответа. Удали секреты и личные данные.</p>
    <label>Полный текст запроса<textarea name="text" rows="8" maxlength="4000" required>${e(value)}</textarea></label>
    <label class="consent"><input name="ok" type="checkbox" required>Разрешаю отправить этот текст в DeepSeek. Запрос платный.</label>
    <p id="remote-state" role="status"></p>`,'Отправить',async data=>{
      if(session.local || data.ok!=='on') throw new Error('Подтвердите отправку.');
      $('#form-error').textContent='';
      $('#remote-state').textContent='Ждём ответ DeepSeek…';
      $('#fields [name=ok]').checked=false;
      try{
        if(request?.text!==data.text)request={text:data.text,id:crypto.randomUUID()};
        const row=await approvedRouteFromModal('review','deepseek',data.text,request.id,current);
        current.routeResult=row;
        if(row.state!=='result_ready'||!row.result)throw new Error(row.error||'Ответ DeepSeek ещё не готов.');
        const result=row.result;
        const answer=result.model+' · '+(result.tokens===null?'расход не указан':result.tokens+' токенов')+'\n'+result.answer;
        if(card) session.report.notes[index]=answer;
        $('#fields').innerHTML='<p class="step">'+e(answer)+'</p>';
        $('#dialog-form [type=submit]').hidden=true;
        dialogSubmit=null;
        if(page()==='audit')auditView();
        return true;
      }catch(error){$('#remote-state').textContent='';throw error;}
    });
  $('#fields textarea').oninput=()=>$('#fields [name=ok]').checked=false;
}

const auditStates={queued:'В очереди',running:'Выполняется',result_ready:'Результат готов',failed:'Ошибка',interrupted:'Прервано',cancelled:'Отменено'};
function openAuditJob(current,job){
  if(job.state!=='result_ready'||!job.result)return;
  const previous=current.report;
  current.report={...job.result,model:job.result.model||job.model,query:job.query,notes:previous?.jobId===job.id?previous.notes:{},jobId:job.id};
  current.selectedJob=job.id;
}
function drawAuditJobs(current){
  const area=$('#queue-list');
  if(!area||session!==current||page()!=='audit')return;
  const rows=current.jobs||[];
  area.innerHTML=`<article class="panel"><div class="row"><h2>Очередь локального аудита</h2>${action('queue-refresh','Обновить','link')}</div>
    <p>Один локальный исполнитель. Результаты и ошибки сохраняются после перезапуска. Отмена выполняющейся задачи не останавливает уже отправленный локальный запрос мгновенно, но отбрасывает его результат.</p>
    ${current.jobsError?'<p class="error">'+e(current.jobsError)+'</p>':''}
    ${rows.length?rows.map(job=>`<article class="panel queue-item"><div class="row"><small class="tag ${job.state==='result_ready'?'good':'warm'}">${e(auditStates[job.state]||job.state)}</small><small>#${e(job.id)} · попыток ${e(job.attempts)} · ${when(job.updated)}</small></div>
      <h3>${e(job.query)}</h3><p>${e(job.model)} · ${e(job.route_reason||'Локально; облачный резерв отключён')}</p>
      ${job.error?'<p class="error">'+e(job.error)+'</p>':''}
      <div class="actions">${job.state==='result_ready'?action('queue-open','Открыть отчёт','primary',job.id):''}
      ${['queued','running'].includes(job.state)?action('queue-cancel','Отменить','',job.id):''}
      ${['failed','interrupted'].includes(job.state)&&job.attempts<2?action('queue-resume','Повторить явно','',job.id):''}</div></article>`).join(''):'<p>Пока нет задач.</p>'}
    </article>`;
}
async function refreshAuditJobs(current=session){
  if(!current||current.jobsLoading)return;
  current.jobsLoading=true;
  try{
    current.jobs=await api('audit/jobs',{folder:current.folder});
    current.jobsError='';
    const tracked=current.jobs.find(job=>job.id===current.trackJob&&job.state==='result_ready');
    const recent=!current.report&&current.jobs.find(job=>job.state==='result_ready'&&job.result);
    if(tracked||recent){
      openAuditJob(current,tracked||recent);
      if(tracked)current.trackJob=null;
      if(session===current&&page()==='audit'){auditView();return;}
    }
  }catch(error){current.jobsError=error.message;}
  finally{current.jobsLoading=false;}
  drawAuditJobs(current);
}
async function changeAuditJob(name,id){
  const current=session;
  const job=current.jobs?.find(row=>String(row.id)===id);
  if(!job)throw new Error('Задача больше недоступна. Обновите список.');
  if(name==='queue-open'){
    openAuditJob(current,job);auditView();return;
  }
  await api(name==='queue-cancel'?'audit/cancel':'audit/resume',{folder:current.folder,job_id:job.id});
  if(name==='queue-resume')current.trackJob=job.id;
  await refreshAuditJobs(current);
}
let disclosureRows=[], disclosureLoading=false, disclosureError='';
const disclosureNames={studio_evolution:'Сводка профилей и оценок ролей',studio_evolution_candidate:'Состояние и результат оценки кандидата',studio_worktrees:'Список управляемых рабочих копий',studio_worktree_reviews:'История проверок рабочих копий',studio_goal_runs:'Список локальных сценариев',studio_goal_run:'Сценарий и контрольные точки',studio_memory_recall:'Подбор записей памяти',studio_sessions:'Список локальных сессий',studio_session:'Сведения о сессии',studio_folders:'Список проектов',studio_goals:'Цели',studio_history:'История цели',studio_search:'Поиск по коду',studio_architecture:'Архитектура',studio_architecture_focus:'Фокус архитектуры',studio_architecture_versions:'Версии архитектуры',studio_architecture_compare:'Сравнение архитектуры',studio_recommendations_history:'История рекомендаций',studio_audit:'Аудит Qwen',studio_pmap_projects:'Проекты PMAP',studio_pmap_snapshot:'Снимок PMAP',studio_pmap_check:'Свежесть PMAP',studio_route:'План маршрута',studio_route_submit:'Локальный маршрут',studio_route_status:'Результат маршрута'};
function disclosureView(){
  $('#actions').innerHTML=action('disclosure-refresh',icon('sync')+'Обновить');
  $('#disclosures').innerHTML=`<div class="stack"><article class="panel"><h2>Передача данных Codex</h2><p>Запрос MCP не получает исходники или цели автоматически. Просмотри точный ответ перед передачей. Одобрение действует один раз для этого снимка; после истечения срока или перезапуска нужно запросить заново.</p><p>Даже если анализ выполняется на ПК, одобренный ответ может попасть в облачный контекст Codex. Не передавай секреты или закрытые данные.</p></article>
    ${disclosureError?'<p class="error">'+e(disclosureError)+'</p>':''}
    ${disclosureRows.length?disclosureRows.map(row=>`<article class="panel"><div class="row"><small class="tag ${row.state==='approved'?'good':'warm'}">${row.state==='approved'?'Одобрено, ждёт получения':'Ожидает решения'}</small><small>${e(row.size)} байт · до ${when(row.expires*1000)}</small></div><h2>${e(disclosureNames[row.action]||row.action)}</h2><small>Запрос ${e(row.ticket)}</small><div class="actions">${row.state==='pending'?action('disclosure-preview','Просмотреть и решить','primary',row.ticket):''}${action('disclosure-deny','Отклонить','',row.ticket)}</div></article>`).join(''):'<article class="panel"><p>Нет ожидающих запросов MCP.</p></article>'}</div>`;
}
async function refreshDisclosures(){
  if(disclosureLoading)return;
  disclosureLoading=true;
  try{disclosureRows=await api('disclosures',{});disclosureError='';}
  catch(error){disclosureError=error.message;}
  finally{disclosureLoading=false;}
  if(page()==='disclosures'&&!$('#modal').open)disclosureView();
}
async function previewDisclosure(ticket){
  const value=await api('disclosure/preview',{ticket});
  if($('#modal').open||page()!=='disclosures')return;
  modal('Разрешить передачу этого ответа Codex?',`<p>Это точное содержимое, которое сможет получить запросивший MCP-клиент. Передача может уйти в облачный контекст.</p><pre class="disclosure-content">${e(JSON.stringify(value.result,null,2))}</pre><label class="consent"><input type="checkbox" name="confirm" required>Я проверил этот ответ и разрешаю однократную передачу.</label>`,'Разрешить один раз',async data=>{
    if(data.confirm!=='on')throw new Error('Нужно явное подтверждение.');
    await api('disclosure/decide',{ticket,approved:true});
    await refreshDisclosures();
    notice('Разрешение готово. Codex может получить ответ по тому же билету один раз.');
  });
}
async function denyDisclosure(ticket){
  await api('disclosure/decide',{ticket,approved:false});
  await refreshDisclosures();
  notice('Передача отклонена.');
}

function auditView(){
  $('#actions').innerHTML=action('refresh',icon('sync')+'Обновить модели');
  const models=providers.models, current=session, report=current.report;
  if (!models.includes(current.model))current.model=models[0]||'';
  const disabled=current.busy?'disabled':'';
  $('#audit').innerHTML=`<div class="stack">
    <article class="panel">
      <small>Qwen · локальный анализ</small>
      <form class="audit-form">
        <label>Что проверить<input name="query" placeholder="Имя функции или слова из кода" required maxlength="300" value="${e(current.query)}" ${disabled}></label>
        <label>Модель<select name="model" ${disabled}>${models.map(m=>`<option ${current.model===m?'selected':''}>${e(m)}</option>`).join('')}</select></label>
        <button class="primary" ${!models.length?'disabled':disabled}>${icon('scan')}Поставить в очередь</button>
      </form>
      <p>${models.length?'Анализируются до трёх найденных фрагментов. Проверь рекомендации перед сохранением.':e(providers.error || 'Установи Qwen в Ollama и обнови список моделей.')}</p>
    </article>
    <p role="status" class="${current.error?'error':'status'}">${e(current.error || (current.busy?'Добавляем локальную задачу…':''))}</p>
    <div id="queue-list"></div>
    ${report?`<div class="row"><h2>${e(report.query)}</h2><small>${e(report.model)} ${Number.isInteger(report.output_tokens)?' · ответ '+report.output_tokens+' ток.':''}</small></div>
      ${report.cards.length?'':`<p>${report.sources.length?'Модель не предложила изменений.':'Совпадений нет. Введи точное имя из файла. Модель не запускалась.'}</p>`}
      <div class="cols report">${report.cards.map((card,i)=>{
        const source=report.sources[card.source-1];
        return `<article class="panel"><span class="tag warm">0${i+1} / ${e(card.category)}</span><h2>${e(card.proposal)}</h2>
          <div><small>Как проверить</small><p class="step">${e(card.check)}</p></div>
          <details><summary>${e(source.path)} · строка ${source.line}</summary><pre>${e(source.text)}</pre></details>
          ${report.notes[i]?`<p class="step">${e(report.notes[i])}</p>`:''}
          ${action('draft','Создать цель','primary',i)}
          ${focusGoal()?.state==='active'?action('attach','В текущую цель','',i):''}
          ${current.local?'':action('review','Проверить в DeepSeek','',i)}</article>`;
      }).join('')}</div>`:''}
    </div>`;
  const form=$('.audit-form');
  form.oninput=()=>{current.query=form.elements.query.value;current.model=form.elements.model.value;};
  form.onsubmit=async ev=>{
    ev.preventDefault();
    if(current.busy)return;
    form.oninput();
    current.error='';
    current.busy=true;
    const signature=JSON.stringify([current.query,current.model]);
    if(current.pendingRequest?.signature!==signature)current.pendingRequest={signature,id:crypto.randomUUID()};
    const requestId=current.pendingRequest.id;
    auditView();
    try{
      const job=await api('audit/enqueue',{folder:current.folder,query:current.query,model:current.model,request_id:requestId});
      current.trackJob=job.id;
      current.pendingRequest=null;
      await refreshAuditJobs(current);
      notice('Задача #'+job.id+' принята в очередь.');
    }catch(error){current.error=error.message+(current.report?' Ниже предыдущий отчёт.':'');}
    finally{current.busy=false;if(session===current && page()==='audit')auditView();}
  };
  drawAuditJobs(current);
  if(!current.jobs)refreshAuditJobs(current);
}
function draft(index,linked=false) {
  const report=session.report, card=report.cards[index], source=report.sources[card.source-1];
  const previous=linked?focusGoal():null;
  const step=[card.proposal,report.model+' · '+source.path+':'+source.line,
    linked?'Как проверить: '+card.check:'',report.notes[index]].filter(Boolean).join('\n\n');
  editGoal(previous,{title:previous?.title || card.proposal.slice(0,180),step,criteria:previous?.criteria || card.check});
  if(previous){
    $('#fields p').textContent='Предложение заменит следующий шаг. Предыдущий шаг останется в истории. Проверь текст перед сохранением.';
  }
}
const archKind={live:'Текущая карта',current:'Снимок текущей',proposed:'Предлагаемая',actual:'Фактическая'};
const archEdgeKind={python_import:'импортирует (Python)',js_import:'импортирует (JS/TS)',js_export:'реэкспортирует (JS/TS)',js_require:'подключает через require',depends_on:'планирует зависимость'};
function centralArchModule(g){const degree=new Map(g.nodes.map(n=>[n.id,0]));for(const edge of g.edges){degree.set(edge.source,(degree.get(edge.source)||0)+1);degree.set(edge.target,(degree.get(edge.target)||0)+1);}return [...degree.entries()].sort((a,b)=>b[1]-a[1]||a[0].localeCompare(b[0]))[0]?.[0]||null;}
const graphArgs=current=>({folder:current.folder,version_id:current.archVersion?.id??null,graph_hash:current.graph?.graph_hash});
function archClear(current){
  if(current.archObjectUrl){URL.revokeObjectURL(current.archObjectUrl);current.archObjectUrl=null;}
  current.archDiagram=null;current.archCheck=null;current.archDiagnostic=null;current.archPage=1;current.archUnresolvedPage=1;current.archError='';clearArchCompare(current);
}
async function loadGraph(){
  const current=session;if(current.loading)return;current.loading=true;current.graphError='';current.archVersion=null;current.graph=null;archClear(current);graphView();
  try{const [graph,versions]=await Promise.all([api('architecture',{folder:current.folder}),api('architecture/versions',{folder:current.folder})]);current.graph=graph;current.archVersions=versions;current.archCache=await api('architecture/cache',{folder:current.folder});if(!graph.nodes.some(n=>n.id===current.archFocus))current.archFocus=null;}
  catch(error){current.graphError=error.message;current.graph=null;}
  finally{current.loading=false;if(session===current&&page()==='graph')graphView();}
  if(current.graph)await loadArchVisual(current,true);
}
async function loadArchVisual(current=session,diagnostic=false){
  if(!current.graph||current.archLoading)return;current.archLoading=true;current.archError='';
  if(current.archObjectUrl){URL.revokeObjectURL(current.archObjectUrl);current.archObjectUrl=null;}
  current.archDiagram=null;current.archCheck=null;if(session===current&&page()==='graph')graphView();
  try{
    const args=graphArgs(current),focus=current.archFocus||null,pageNum=current.archPage||1,unresolvedPage=current.archUnresolvedPage||1;
    const [diagram,diagnosis]=await Promise.all([api('architecture/diagram',{...args,focus,page:pageNum,unresolved_page:unresolvedPage}),diagnostic?api('architecture/diagnosis',args):Promise.resolve(current.archDiagnostic)]);
    if(current.graph?.graph_hash!==args.graph_hash||current.archFocus!==focus&&!(current.archFocus==null&&focus===null))return;
    current.archDiagram=diagram;current.archDiagnostic=diagnosis;current.archObjectUrl=URL.createObjectURL(new Blob([diagram.svg],{type:'image/svg+xml'}));
  }catch(error){current.archError=error.message;}
  finally{current.archLoading=false;if(session===current&&page()==='graph')graphView();}
}
async function openArchVersion(value,current=session){
  if(!value){await loadGraph();return;}
  current.loading=true;current.graphError='';current.graph=null;archClear(current);graphView();
  try{const row=await api('architecture/version',{folder:current.folder,version_id:Number(value)});current.archVersion=row;current.graph=row.graph;if(!row.graph.nodes.some(n=>n.id===current.archFocus))current.archFocus=null;}
  catch(err){current.graphError=err.message;}
  finally{current.loading=false;if(session===current&&page()==='graph')graphView();}
  if(!current.graphError)await loadArchVisual(current,true);
}
async function captureArch(kind){
  const current=session;const row=await api('architecture/capture',{folder:current.folder,kind});current.archVersions=await api('architecture/versions',{folder:current.folder});await openArchVersion(row.id,current);notice('Версия #'+row.id+' сохранена локально.');
}
function archProposal(){
  const current=session,base=current.archVersion;
  if(!base||base.kind==='proposed'){notice('Сначала сохрани и открой текущий или фактический снимок.');return;}
  const opts=current.graph.nodes.map(n=>`<option value="${e(n.id)}">${e(n.path)}</option>`).join('');
  const edges=current.graph.edges.map(r=>`<option value="${e(r.id)}">${e(r.source)} → ${e(r.target)} · ${e(archEdgeKind[r.kind]||r.kind)}</option>`).join('');
  modal('Предлагаемая архитектура',`<p>Основа: версия #${e(base.id)}. Сохраняется только гипотеза. Исходники и наблюдаемый граф не изменятся.</p><label>Название плана<input name="title" maxlength="180" required placeholder="Например, разделить модуль"></label><div class="cols"><label>Источник новой связи<select name="source"><option value="">Без добавления</option>${opts}</select></label><label>Целевой модуль<select name="target"><option value="">Выбрать</option>${opts}</select></label><label>Тип связи<select name="kind">${Object.entries(archEdgeKind).map(([v,n])=>`<option value="${e(v)}">${e(n)}</option>`).join('')}</select></label></div><label>Убрать существующую связь<select name="remove"><option value="">Без удаления</option>${edges}</select></label>`,'Сохранить предложение',async data=>{
    if((!data.source)!==(!data.target))throw new Error('Для добавления укажи оба модуля.');
    const add_edges=data.source?[{source:data.source,target:data.target,kind:data.kind}]:[],remove_edges=data.remove?[data.remove]:[];
    if(!add_edges.length&&!remove_edges.length)throw new Error('Выбери хотя бы одно изменение.');
    const row=await api('architecture/propose',{folder:current.folder,base_id:base.id,title:data.title,add_edges,remove_edges});current.archVersions=await api('architecture/versions',{folder:current.folder});await openArchVersion(row.id,current);notice('Проектная версия сохранена, код не менялся.');
  });
}
function clearArchCompare(current){for(const url of current.archCompareUrls||[])URL.revokeObjectURL(url);current.archCompareUrls=[];current.archCompare=null;}
async function archCompare(){
  const current=session;const versions=current.archVersions||[];if(versions.length<2){notice('Сохрани минимум две версии.');return;}
  const opts=(selected)=>versions.map(r=>`<option value="${e(r.id)}" ${r.id===selected?'selected':''}>#${e(r.id)} · ${e(archKind[r.kind]||r.kind)}${r.title?' · '+e(r.title):''}</option>`).join('');
  modal('Сравнить архитектуру',`<label>До<select name="before">${opts(versions[1].id)}</select></label><label>После<select name="after">${opts(versions[0].id)}</select></label><p>Добавленные, удалённые и изменившиеся связи учитываются по стабильному ID, без дублирования.</p>`,'Сравнить',async data=>{
    if(data.before===data.after)throw new Error('Выбери разные версии.');
    clearArchCompare(current);const diff=await api('architecture/compare',{folder:current.folder,before_id:Number(data.before),after_id:Number(data.after)});current.archCompare=diff;
    try{const diagrams=await Promise.all([diff.before,diff.after].map(r=>api('architecture/diagram',{folder:current.folder,version_id:r.id,graph_hash:r.graph_hash,focus:null,page:1})));current.archCompareUrls=diagrams.map(d=>URL.createObjectURL(new Blob([d.svg],{type:'image/svg+xml'})));diff.previews=diagrams.map(d=>({page:d.page,pages:d.pages,counts:d.counts}));}catch(err){diff.previewError=err.message;}
    graphView();
  });
}
function downloadArch(name,data,type){
  const url=URL.createObjectURL(new Blob([data],{type})),a=document.createElement('a');a.href=url;a.download=name;document.body.append(a);a.click();a.remove();setTimeout(()=>URL.revokeObjectURL(url),2000);
}
function archLedger(current){
  const g=current.graph,d=current.archDiagram,byId=new Map(g.edges.map(r=>[r.id,r]));const shown=d?.shown_edge_ids||d?.layout?.shown_edge_ids;
  const edges=shown?shown.map(id=>byId.get(id)).filter(Boolean):g.edges.filter(r=>!current.archFocus||r.source===current.archFocus||r.target===current.archFocus).slice(0,30);
  return `<article class="panel arch-ledger"><div class="row"><h2>Доказательства связей</h2><small>${edges.length} в выбранном представлении</small></div>${edges.length?edges.map(r=>`<details class="arch-edge"><summary><strong>${e(r.source)} <span class="edge-arrow">→</span> ${e(r.target)}</strong><small>${e(archEdgeKind[r.kind]||r.kind)} · ${r.planned?'план без источника':e(r.evidence.length)+' ссылок'}</small></summary><div class="arch-evidence-dir"><div><small>Откуда</small><strong>${e(r.source)}</strong>${action('arch-focus','Фокус источника','link',e(r.source))}</div><div class="edge-arrow">→</div><div><small>Куда</small><strong>${e(r.target)}</strong>${action('arch-focus','Фокус зависимости','link',e(r.target))}</div></div>${r.planned?'<p>Эта связь предложена, но не подтверждена кодом.</p>':r.evidence.slice(0,20).map(v=>`<p class="arch-evidence"><code>${e(v.path)}:${e(v.line)}${v.column?':'+e(v.column):''}</code><span>${e(v.reference)}</span><small>SHA-256 ${e(v.sha256.slice(0,16))}…</small></p>`).join('')}${r.evidence.length>20?'<small>Показаны первые 20 мест; остальные сохранены в графе.</small>':''}</details>`).join(''):'<p>У выбранного модуля/листа нет подтверждённых локальных связей.</p>'}</article>`;
}
function archDiagnostics(current){
  const d=current.archDiagnostic;if(!d)return '';
  return `<article class="panel"><div class="row"><div><small>Диагностика · локальный граф</small><h2>Циклы и связность</h2></div><span class="tag ${d.cycle_count?'warm':'good'}">${e(d.cycle_count)} циклических групп</span></div><div class="arch-diag-kpis"><div><small>Изолированные</small><strong>${e(d.isolated)}</strong></div><div><small>Циклы</small><strong>${e(d.cycle_count)}</strong></div><div><small>Archify</small><strong>${e(d.archify?.version||'—')}</strong></div></div>${d.cycles?.length?d.cycles.slice(0,8).map(c=>`<details><summary>Цикл · ${c.members.length} модулей</summary><p>${c.members.map(e).join(' ↔ ')}</p></details>`).join(''):'<p>В статическом графе циклов не найдено.</p>'}<details><summary>Наиболее связанные модули</summary>${(d.hubs||[]).map(h=>`<div class="row arch-hub"><button class="link" data-action="arch-focus" data-id="${e(h.id)}">${e(h.id)}</button><small>вход ${e(h.incoming)} / выход ${e(h.outgoing)}</small></div>`).join('')}</details><p>Связность статическая, она не доказывает runtime-ошибку. Archify используется отдельно для проверки выбранного представления.</p></article>`;
}
function archDiff(current){
  const d=current.archCompare;if(!d)return '';
  const keys=['added','removed','changed'],names={added:'Добавлено',removed:'Удалено',changed:'Изменено'},proposal=d.proposal_check||d.proposal_verification;
  return `<article class="panel arch-diff"><div class="row"><div><small>Версионная разница</small><h2>#${e(d.before_id)} → #${e(d.after_id)}</h2></div><button class="link" data-action="arch-compare-clear">Скрыть</button></div><div class="arch-diff-grid">${keys.map(k=>`<div class="diff-card diff-${k}"><small>${names[k]}</small><strong>${e(d.counts?.edges?.[k]??0)}</strong><p>Связи · ${e(d.counts?.nodes?.[k]??0)} модулей</p></div>`).join('')}</div>${proposal?`<div class="arch-projection"><h3>План → факт</h3><p>Добавления наблюдаются: ${e((proposal.added_now_observed||proposal.added_confirmed||[]).length)}; не наблюдаются: ${e((proposal.added_not_observed||proposal.added_missing||[]).length)}. Удаления больше не наблюдаются: ${e((proposal.removed_no_longer_observed||proposal.removed_confirmed||[]).length)}; остаются: ${e((proposal.removed_still_observed||proposal.removed_still_present||[]).length)}.</p><small>Это сравнение статических снимков, не подтверждение runtime.</small></div>`:''}${d.previews?`<div class="arch-compare-visual">${d.previews.map((v,i)=>`<figure><h3>${i===0?'До':'После'} · #${e(i===0?d.before_id:d.after_id)}</h3><div class="arch-image-wrap"><img class="arch-compare-img" data-side="${i}" alt="Архитектура ${i===0?'до':'после'}"></div><figcaption>Лист ${e(v.page)} / ${e(v.pages)} · ${e(v.counts.shown_edges)} связей</figcaption></figure>`).join('')}</div><small>Два независимых макета; ledger ниже сравнивает стабильные ID, а не положение блоков.</small>`:d.previewError?'<p>'+e(d.previewError)+'</p>':''}${keys.map(k=>`<details ${d.edge_details?.[k]?.length?'open':''}><summary>${names[k]} · ${e(d.counts?.edges?.[k]??0)}</summary>${(d.edge_details?.[k]||[]).map(r=>`<p class="diff-edge">${e(r.source)} → ${e(r.target)} · ${e(archEdgeKind[r.kind]||r.kind)} <small>${e(r.old_evidence_count)} → ${e(r.new_evidence_count)} ссылок</small></p>`).join('')||'<p>Нет изменений связей.</p>'}${(d.nodes?.[k]||[]).slice(0,30).map(p=>`<p><code>${e(p)}</code></p>`).join('')}</details>`).join('')}</article>`;
}
function graphView(){
  const current=session,g=current.graph,versions=current.archVersions||[],record=current.archVersion,d=current.archDiagram;
  $('#actions').innerHTML=action('rebuild',icon('sync')+'Текущая карта','link')+action('arch-save-current','Сохранить снимок','primary')+action('arch-save-actual','Зафиксировать факт','');
  const area=$('#graph');
  if(!g){area.innerHTML=`<article class="panel"><h2>${current.loading?'Построение архитектуры…':'Архитектурная карта'}</h2><p>${e(current.graphError||'Разбираем локальные исходники без запуска кода.')}</p></article>`;if(!current.loading&&!current.graphError)loadGraph();return;}
  const focus=current.archFocus,selected=g.nodes.find(n=>n.id===focus),center=centralArchModule(g),incoming=focus?g.edges.filter(r=>r.target===focus):[],outgoing=focus?g.edges.filter(r=>r.source===focus):[],unresolved=(g.unresolved||[]).filter(u=>!focus||u.source===focus),unresolvedPages=Math.max(1,Math.ceil(unresolved.length/8)),unresolvedPage=Math.min(current.archUnresolvedPage||1,unresolvedPages),counts=d?.counts||{},versionName=record?`#${record.id} · ${archKind[record.kind]||record.kind}`:'Текущая · ещё не сохранена';
  const opts=versions.map(row=>`<option value="${e(row.id)}" ${row.id===record?.id?'selected':''}>#${e(row.id)} · ${e(archKind[row.kind]||row.kind)} ${e(row.title||'')}</option>`).join('');
  area.innerHTML=`<div class="arch-layout"><article class="arch-hero"><div><small>Architecture workspace · v0.4</small><h2>Архитектура с доказательствами</h2><p>Статические импорты, история версий, Diagram Design и локальная проверка Archify. Без вызова облачной модели.</p></div><div class="tag ${record?.kind==='proposed'?'warm':'good'}">${e(versionName)}</div></article>${current.graphError?'<p class="error">'+e(current.graphError)+'</p>':''}${!g.edges.length&&g.nodes.length?'<p class="usage-caution">В выбранной папке нет подтверждённых локальных связей. Проверь область: для связей за пределами пакета подключи полный корень репозитория. Внешние и динамические ссылки перечислены отдельно.</p>':''}<div class="arch-kpis"><article class="panel"><small>Модули</small><strong>${e(g.nodes.length)}</strong></article><article class="panel"><small>Подтверждённые / проектные связи</small><strong>${e(g.edges.length)}</strong></article><article class="panel"><small>Внешние / неразрешённые</small><strong>${e(g.unresolved.length)}</strong></article><article class="panel"><small>Версии</small><strong>${e(versions.length)}</strong></article></div>
  <article class="panel arch-controls"><div class="arch-version-line"><label>Версия карты<select id="arch-version" ${current.loading?'disabled':''}><option value="">Живая карта исходников</option>${opts}</select></label><div class="actions">${action('arch-propose','Предложить изменение','')}${action('arch-compare','Сравнить','primary')}</div></div><small>Текущая → предлагаемая → фактическая. Предложение не изменяет код.</small></article>${archDiff(current)}
  <div class="arch-grid"><article class="panel arch-canvas"><div class="row"><div><small>Diagram Design · SVG</small><h2>${selected?e(selected.path):'Обзор архитектуры'}</h2></div><span class="tag ${d?.layout?.ok?'good':''}">${d?.layout?.ok?'Геометрия проверена':current.archLoading?'Построение…':'Нет изображения'}</span></div><div class="arch-toolbar"><label>Режим карты<select id="arch-focus" ${current.archLoading?'disabled':''}><option value="">Автообзор · все зависимости</option>${g.nodes.map(n=>`<option value="${e(n.id)}" ${focus===n.id?'selected':''}>${e(n.path)}</option>`).join('')}</select></label><div class="actions">${action('arch-export-svg','SVG','')}${action('arch-export-html','HTML','')}${action('arch-export-ir','Archify JSON','link')}</div></div><div class="arch-reading-guide"><div class="arch-reading-step"><span class="arch-guide-label">ОТКУДА · A</span><strong>Импортирующий модуль</strong></div><div class="arch-reading-arrow"><span>импортирует</span><svg width="90" height="16" viewBox="0 0 90 16" aria-hidden="true"><path d="M2 8H83M76 2l8 6-8 6"/></svg></div><div class="arch-reading-step"><span class="arch-guide-label">КУДА · B</span><strong>Модуль зависимости</strong></div><p>Стрелка A → B означает, что <b>A зависит от B</b> по статическому импорту. Она не показывает перемещение данных или порядок выполнения программы. Пунктир означает предложение, а не наблюдавшийся импорт.</p></div><div class="row arch-mode-actions"><div class="actions">${center&&focus!==center?action('arch-focus','Фокус главного модуля','link',e(center)):''}${focus?action('arch-focus-overview','Обзор всех','link'):''}</div>${selected?`<small>Кто импортирует: ${incoming.length} · Что импортирует: ${outgoing.length}</small>`:'<small>Автоматические читаемые листы</small>'}${action('arch-zoom',current.archZoom?'Уместить':'Увеличить','link')}</div>
  ${record?.kind==='proposed'?'<p class="usage-caution">Предлагаемая архитектура: проектные связи не имеют фактических доказательств.</p>':record?'<small>Архивная версия; не утверждает актуальность исходников сейчас.</small>':'<small>Живой статический граф. После изменения исходников обнови карту.</small>'}
  ${current.archError?'<p class="error">'+e(current.archError)+'</p>':''}${current.archObjectUrl?`<figure class="arch-figure"><div class="arch-image-wrap ${current.archZoom?'zoomed':''}"><img id="arch-svg-preview" alt="${e(selected?'Схема связей модуля '+selected.path:'Диаграмма архитектуры')}"></div><figcaption>Лист ${e(d.page||1)} / ${e(d.pages||1)} · ${e(counts.shown_nodes??'—')} модулей, ${e(counts.shown_edges??'—')} связей · остальные доступны на листах или при смене фокуса.</figcaption></figure>`:`<div class="arch-empty">${current.archLoading?'Построение локальной диаграммы…':'Диаграмма недоступна'}</div>`}
  <div class="row arch-pagination">${action('arch-page-prev','← Предыдущий','link') }<small>Лист ${e(d?.page||current.archPage||1)} / ${e(d?.pages||1)}</small>${action('arch-page-next','Следующий →','link')}</div><div class="row"><small>Graph SHA-256 ${e(g.graph_hash.slice(0,16))}…</small><small>${!record&&current.archCache?'Кэш: '+e(current.archCache.hits)+' переиспользовано / '+e(current.archCache.misses)+' разобрано':'Без внешних ресурсов'}</small></div></article><aside class="stack"><article class="panel"><h2>Детали модуля</h2>${selected?`<small>${e(selected.language)}</small><h3>${e(selected.path)}</h3><small>SHA-256 ${e(selected.sha256.slice(0,16))}…</small><details open><summary>Символы · ${e(selected.symbols?.length||0)}</summary>${(selected.symbols||[]).slice(0,30).map(sym=>`<p><code>${e(sym.name)}</code> · ${e(sym.line)}</p>`).join('')||'<p>Нет выделенных символов.</p>'}</details>`:'<p>Выбери модуль для фокуса, чтобы увидеть его связи, функции и классы.</p>'}</article><article class="panel"><div class="row"><h2>Archify</h2><span class="tag ${current.archDiagnostic?.archify?.available?'good':'warm'}">${current.archDiagnostic?.archify?.available?'Установлен':'Не обнаружен'}</span></div><p>Валидатор установленного локального CLI проверяет типизированный JSON выбранной части карты. Канонический граф не изменяется.</p>${action('arch-validate','Проверить Archify','primary')}${current.archCheck?`<div class="arch-check ${current.archCheck.state==='validated'?'pass':'warn'}"><strong>${current.archCheck.state==='validated'?'Проверка пройдена':current.archCheck.state==='rejected'?'Проверка отклонена':'Недоступно'}</strong><p>${e(current.archCheck.version||'')} · ${e(current.archCheck.shown_nodes)} / ${e(current.archCheck.total_nodes)} модулей</p>${(current.archCheck.diagnostics||[]).map(x=>`<small>${e(x)}</small>`).join('')}</div>`:''}<small>Не запускает анализ внешних репозиториев и не передаёт исходники.</small></article></aside></div>
  ${archLedger(current)}<div class="arch-overview">${archDiagnostics(current)}<article class="panel"><div class="row"><h2>Неразрешённые ссылки</h2><span class="tag warm">${unresolved.length}</span></div><p>Внешние пакеты, динамические выражения и неподдержанные связи явно отделены от подтверждённых. Это не число ошибок.</p>${!focus&&current.archDiagnostic?.unresolved_by_reason?`<div class="arch-reasons">${Object.entries(current.archDiagnostic.unresolved_by_reason).map(([reason,n])=>`<div><small>${e(({external:'Внешние',external_or_unresolved:'Внешние / неизвестные',outside_scope:'Вне области',dynamic:'Динамические',unresolved_local:'Не найден локально',ambiguous:'Неоднозначные',unsupported_language:'Неподдержанный язык',parser_unavailable:'Парсер недоступен',external_or_alias:'Внешние / alias',alias_or_outside_scope:'Alias / вне области'})[reason]||reason)}</small><strong>${e(n)}</strong></div>`).join('')}</div>`:''}${unresolved.slice((unresolvedPage-1)*8,unresolvedPage*8).map(u=>`<details><summary>${e(u.source)}:${e(u.line)} · ${e(u.reason)}</summary><p>${e(u.reference)}</p><small>SHA-256 ${e(u.sha256.slice(0,16))}…</small></details>`).join('')||'<p>В этой области нет неразрешённых записей.</p>'}${unresolved.length>8?`<div class="row arch-pagination">${action('arch-unresolved-prev','←','link')}<small>Ссылки ${unresolvedPage} / ${unresolvedPages}</small>${action('arch-unresolved-next','→','link')}</div><small>Неразрешённые ссылки листаются отдельно от схемы.</small>`:''}</article></div></div>`;
  if(current.archObjectUrl)$('#arch-svg-preview').src=current.archObjectUrl;for(const img of area.querySelectorAll('.arch-compare-img')){const url=current.archCompareUrls?.[Number(img.dataset.side)];if(url)img.src=url;}
  const ver=$('#arch-version');ver.value=record?String(record.id):'';ver.onchange=ev=>openArchVersion(ev.target.value,current).catch(err=>notice(err.message));
  $('#arch-focus').onchange=ev=>{current.archFocus=ev.target.value||null;current.archPage=1;current.archUnresolvedPage=1;loadArchVisual(current);};
  for(const name of ['arch-export-svg','arch-export-html']){const el=area.querySelector(`[data-action="${name}"]`);if(el)el.disabled=!d||!d.layout?.ok;}
  area.querySelector('[data-action=arch-page-prev]').disabled=current.archLoading||!d||(d.page||1)<=1;area.querySelector('[data-action=arch-page-next]').disabled=current.archLoading||!d||(d.page||1)>=(d.pages||1);const prevUnresolved=area.querySelector('[data-action=arch-unresolved-prev]'),nextUnresolved=area.querySelector('[data-action=arch-unresolved-next]');if(prevUnresolved)prevUnresolved.disabled=current.archLoading||unresolvedPage<=1;if(nextUnresolved)nextUnresolved.disabled=current.archLoading||unresolvedPage>=unresolvedPages;
}
let legacyProjects=null,legacySelection='',legacyHistory=null,legacyRecord=null,legacyFresh=null,legacyLoading=false,legacyError='',legacyNode='',legacyFilter='';
const legacyStates={planned:'Запланирована',active:'В работе',blocked:'Заблокирована',review:'На проверке',done:'Готово',deferred:'Отложена',cancelled:'Отменена'};
function legacyPath(p){return String(p||'').replace(/\\/g,'/').replace(/\/+$/,'').toLowerCase();}
function legacyProject(){return legacyProjects?.find(p=>p.id===legacySelection);}
function legacyFolder(){const lp=legacyProject();return lp&&folders.find(f=>legacyPath(f.root)===legacyPath(lp.path));}
function clearLegacySnapshot(){legacyHistory=null;legacyRecord=null;legacyFresh=null;legacyNode='';legacyFilter='';}
async function refreshLegacyProjects(){
  if(legacyLoading)return;
  legacyLoading=true;legacyError='';
  try{
    legacyProjects=await api('pmap/projects',{});
    if(!legacyProjects.some(p=>p.id===legacySelection)){
      legacySelection=(legacyProjects.find(p=>legacyPath(p.path)===legacyPath(project?.root))||legacyProjects[0])?.id||'';
      clearLegacySnapshot();
    }
  }catch(error){legacyError=error.message;legacyProjects=[];}
  finally{legacyLoading=false;}
  if(page()==='pmap')pmapView();
}
async function refreshLegacyHistory(){
  const folder=legacyFolder(),lp=legacyProject();
  if(!folder||!lp||legacyLoading)return;
  legacyLoading=true;legacyError='';
  try{
    const rows=await api('pmap/snapshots',{folder:folder.id,project_id:lp.id});
    if(legacySelection!==lp.id)return;
    legacyHistory=rows;
    if(!legacyRecord&&rows.length){
      legacyRecord=await api('pmap/open',{folder:folder.id,snapshot_id:rows[0].id});
      legacyFresh=null;
    }
  }catch(error){legacyError=error.message;legacyHistory=[];}
  finally{legacyLoading=false;if(page()==='pmap')pmapView();}
}
async function connectLegacy(){
  const lp=legacyProject();if(!lp)return;
  const added=await api('pmap/add',{project_id:lp.id});
  folders=await api('folders');
  clearLegacySnapshot();
  await switchFolder(added.id);
  notice('Папка PMAP подключена в Studio. Исходная база не менялась.');
}
async function captureLegacy(){
  const folder=legacyFolder(),lp=legacyProject();if(!folder||!lp)throw new Error('Сначала подключи проект PMAP.');
  if(legacyLoading)return;
  legacyLoading=true;legacyError='';pmapView();
  try{
    const record=await api('pmap/snapshot',{folder:folder.id,project_id:lp.id});
    if(legacySelection!==lp.id)return;
    legacyRecord=record;legacyFresh={fresh:true,source_fresh:true,payload_fresh:true};legacyNode='';
    legacyHistory=await api('pmap/snapshots',{folder:folder.id,project_id:lp.id});
  }catch(error){legacyError=error.message;}
  finally{legacyLoading=false;if(page()==='pmap')pmapView();}
}
async function checkLegacy(){
  const folder=legacyFolder(),record=legacyRecord;if(!folder||!record)return;
  if(legacyLoading)return;
  legacyLoading=true;legacyError='';pmapView();
  try{
    const fresh=await api('pmap/check',{folder:folder.id,snapshot_id:record.id});
    if(legacyRecord===record)legacyFresh=fresh;
  }catch(error){legacyError=error.message;legacyFresh=null;}
  finally{legacyLoading=false;if(page()==='pmap')pmapView();}
}
async function openLegacySnapshot(id){
  const folder=legacyFolder();if(!folder||legacyLoading)return;
  const row=legacyHistory?.find(s=>String(s.id)===id);if(!row)return;
  legacyRecord=await api('pmap/open',{folder:folder.id,snapshot_id:row.id});
  legacyFresh=null;legacyNode='';pmapView();
}
async function copyLegacyGoal(){
  const folder=legacyFolder(),record=legacyRecord;
  if(!folder||!record||legacyFresh?.fresh!==true)throw new Error('Сначала проверь свежесть снимка.');
  const node=record.payload.nodes.find(n=>n.id===legacyNode);
  if(!node)throw new Error('Выбери запись PMAP.');
  if(project?.id!==folder.id)await switchFolder(folder.id);
  if(!project||project.id!==folder.id)return;
  editGoal(null,{title:String(node.title||'Запись PMAP').slice(0,180),step:('Перенесено из PMAP · '+node.id+'\n'+(node.body||node.title||'')).slice(0,3000),criteria:String(node.criteria||'').slice(0,3000)});
}
function legacySnapshotView(){
  const record=legacyRecord;
  if(!record)return '<article class="panel"><h2>Снимок ещё не создан</h2><p>Создай локальную копию карты и отпечаток текущих исходников.</p></article>';
  const data=record.payload,nodes=data.nodes||[],edges=data.edges||[],runs=data.runs||[],events=data.events||[];
  const byId=new Map(nodes.map(n=>[n.id,n]));
  const filtered=legacyFilter?nodes.filter(n=>n.status===legacyFilter):nodes;
  if(!filtered.find(n=>n.id===legacyNode))legacyNode=filtered[0]?.id||'';
  const node=byId.get(legacyNode);
  const title=id=>byId.get(id)?.title||id;
  const ownEdges=edges.filter(edge=>edge.source===legacyNode||edge.target===legacyNode);
  const relatedRuns=runs.filter(r=>r.node===legacyNode);
  const relatedEvents=events.filter(r=>r.node===legacyNode);
  const counts=data.counts||{};
  const truncated=Object.entries(data.truncated||{}).filter(([,v])=>v).map(([k])=>k);
  return `<article class="panel"><div class="row"><small class="tag ${legacyFresh?.fresh?'good':'warm'}">${legacyFresh===null?'Свежесть ещё не проверена':legacyFresh.fresh?'Актуальный снимок':'Снимок устарел'}</small><small>#${e(record.id)} · ${when(record.created)}</small></div>
    <h2>${e(data.project?.name||'Карта PMAP')}</h2><p>Файлы: ${e(record.fingerprint.file_count)} · Git HEAD ${e(record.fingerprint.head?.slice(0,12)||'нет')} · SHA ${e(record.fingerprint.digest.slice(0,16))}</p>
    <div class="row"><small>Записи ${e(counts.nodes??nodes.length)} · связи ${e(counts.edges??edges.length)} · события ${e(counts.events??events.length)} · проверки ${e(counts.runs??runs.length)}</small>${action('pmap-check','Проверить свежесть','primary')}</div>
    ${legacyFresh&&!legacyFresh.fresh?`<p class="error">Источники: ${legacyFresh.source_fresh?'совпадают':'изменились'}; история PMAP: ${legacyFresh.payload_fresh?'совпадает':'изменилась'}. Создай новый снимок.</p>`:''}
    ${truncated.length?`<p class="status">Снимок ограничен по объёму: ${e(truncated.join(', '))}. Полная история остаётся в резервной базе PMAP.</p>`:''}</article>
    <div class="pmap-grid"><article class="panel"><div class="row"><h2>Карта задач</h2><select class="pmap-filter" aria-label="Статус записей"><option value="">Все статусы</option>${Object.entries(legacyStates).map(([key,title])=>`<option value="${key}" ${legacyFilter===key?'selected':''}>${title}</option>`).join('')}</select></div>
      <div class="pmap-nodes">${filtered.map(n=>`<button data-action="pmap-node" data-id="${e(n.id)}" class="${n.id===legacyNode?'primary':''}"><small>${e(n.kind)} · ${e(legacyStates[n.status]||n.status)}</small><span>${e(n.title)}</span></button>`).join('')||'<p>Нет записей.</p>'}</div></article>
      <article class="panel">${node?`<small class="tag">${e(node.kind)} · v${e(node.version)}</small><h2>${e(node.title)}</h2><p class="step">${e(node.body||'')}</p>
        ${node.criteria?`<small>Критерии</small><p class="step">${e(node.criteria)}</p>`:''}
        ${node.evidence?`<small>Доказательства</small><p class="step">${e(node.evidence)}</p>`:''}
        ${node.parent?`<small>Родитель: ${e(title(node.parent))}</small>`:''}
        <small>Зависимости и связи</small>${ownEdges.map(edge=>`<div>${e(title(edge.source))} → ${e(title(edge.target))}</div>`).join('')||'<p>Нет связей в снимке.</p>'}
        <small>События этой записи</small>${relatedEvents.map(event=>`<div>${when(event.created)} · ${e(event.kind)}</div>`).join('')||'<p>Нет событий в снимке.</p>'}
        <small>Проверки этой записи</small>${relatedRuns.map(run=>`<div>${when(run.created)} · ${e(run.status)} · код ${e(run.code??'—')}</div>`).join('')||'<p>Нет проверок в снимке.</p>'}
        ${legacyFresh?.fresh?action('pmap-copy-goal','Создать цель Studio','primary'):''}`: '<h2>Выбери запись</h2>'}</article></div>`;
}
function pmapView(){
  $('#actions').innerHTML=action('pmap-refresh',icon('sync')+'Обновить список','link');
  const lp=legacyProject(),folder=legacyFolder();
  $('#pmap').innerHTML=`<div class="stack"><article class="panel"><div class="row"><small>PMAP → Intelligence Studio</small><span class="tag good">Старая база: только чтение</span></div>
    <h2>История и карта проектов</h2><p>Выбери прежний проект PMAP. Studio хранит свои снимки, отображает задачи, зависимости и проверки; старая база и хуки не меняются.</p>
    ${legacyProjects?.length?`<label>Старый проект<select id="pmap-project">${legacyProjects.map(p=>`<option value="${e(p.id)}" ${p.id===legacySelection?'selected':''}>${e(p.name)} · ${e(p.path)}</option>`).join('')}</select></label>`:'<p>Список проектов пока пуст или недоступен.</p>'}
    ${lp?`<p>${e(lp.path)}</p><div class="actions">${folder?action('pmap-capture','Создать снимок','primary'):action('pmap-connect','Подключить в Studio','primary')}</div>`:''}
    ${legacyLoading?'<p role="status">Читаем карту / вычисляем отпечаток…</p>':''}${legacyError?'<p class="error">'+e(legacyError)+'</p>':''}
    </article>
    ${folder&&legacyHistory?.length?`<article class="panel"><small>История снимков Studio</small><div class="actions">${legacyHistory.map(s=>action('pmap-open','#'+s.id+' · '+when(s.created),legacyRecord?.id===s.id?'primary':'',s.id)).join('')}</div></article>`:''}
    ${folder?legacySnapshotView():''}</div>`;
  if($('#pmap-project'))$('#pmap-project').onchange=ev=>{legacySelection=ev.target.value;clearLegacySnapshot();pmapView();};
  if($('.pmap-filter'))$('.pmap-filter').onchange=ev=>{legacyFilter=ev.target.value;pmapView();};
  if(legacyLoading)$('#pmap').querySelectorAll('button,select').forEach(el=>el.disabled=true);
  if(legacyProjects===null&&!legacyLoading)refreshLegacyProjects();
  if(folder&&legacyHistory===null&&!legacyLoading)refreshLegacyHistory();
}

const routeKinds={recommendations:'Рекомендации · правила AST',recommendation_ai:'Рекомендации · локальная Qwen',context:'Context Mode · поиск доказательств',context_semantic:'Context Mode · семантический ранг',specialist_reader:'Reader · чтение кода',specialist_dependency:'Dependency · зависимости',specialist_summary:'Summary · резюме',specialist_classifier:'Classifier · классификация',specialist_diff:'Diff · изменения',specialist_test:'Test · план проверок',specialist_memory:'Memory · кандидаты в память',search:'Поиск по коду',architecture:'Схема архитектуры',audit:'Аудит кода',review:'Второе мнение / ревью',implement:'Реализация',plan:'Планирование'};
const routeProviders={auto:'Авто (локально)',deterministic:'Без модели (CLI/AST)',qwen:'Qwen · Ollama',embedding:'EmbeddingGemma · локально',deepseek:'DeepSeek API',codex:'Codex · ручная передача',none:'Нет маршрута'};
const routeStates={ready:'Готово к запуску',needs_approval:'Нужно подтверждение',blocked:'Заблокировано',unavailable:'Недоступно',planned:'Запланировано',queued:'В очереди',running:'Выполняется',result_ready:'Получен результат',failed:'Ошибка',interrupted:'Прервано',handoff_ready:'Подготовлено для Codex',cancelled:'Отменено'};
function routeDraft(current){
  return current.routerDraft||(current.routerDraft={kind:'audit',mode:current.local?'local':'hybrid',preference:'auto',model:'',query:'',external_calls:0});
}
function routeSelect(name,values,value){
  return `<select name="${name}">${Object.entries(values).map(([v,label])=>`<option value="${e(v)}" ${value===v?'selected':''}>${e(label)}</option>`).join('')}</select>`;
}
function routePlanPanel(current){
  const area=$('#router-preview');if(!area||session!==current||page()!=='router')return;
  const preview=current.routePreview;
  if(!preview){area.innerHTML='<p>Выбери тип задачи. Сначала Studio объяснит маршрут, ничего не запуская.</p>';return;}
  const plan=preview.plan,allowed=['ready','needs_approval'].includes(plan.state);
  area.innerHTML=`<article class="panel"><div class="row"><small class="tag ${allowed?'good':'warm'}">${e(routeStates[plan.state]||plan.state)}</small><small>${e(plan.code)}</small></div>
    <h2>${e(routeProviders[plan.provider]||plan.provider)}${plan.model?' · '+e(plan.model):''}</h2><p>${e(plan.reason)}</p><p>Запланированные внешние API-вызовы: ${e(plan.external_calls)}. Автоматического облачного fallback нет.</p>
    <details><summary>Почему не другие исполнители</summary>${plan.alternatives.map(a=>`<p><strong>${e(routeProviders[a.provider])}</strong> · ${e(routeStates[a.state]||a.state)}<br>${e(a.reason)}</p>`).join('')}</details>
    ${plan.requires_approval?`<p>Точный текст для согласования:</p><pre class="disclosure-content">${e(preview.input.query)}</pre><label class="consent"><input type="checkbox" id="router-confirm"> ${plan.provider==='deepseek'?'Разрешаю именно этот платный запрос в DeepSeek (до 800 токенов ответа; цена по тарифу API).':'Разрешаю подготовить этот текст для ручной передачи. Studio не запускает Codex.'}</label>`:''}
    ${allowed?action('route-execute',plan.provider==='codex'?'Подготовить передачу':'Выполнить маршрут','primary'):''}</article>`;
}
function contextResult(result){
  const pack=result.context||result,raw=result.sources||pack.sources||[],rank=result.ranking||[],sources=rank.length?rank.map(r=>({...raw.find(s=>s.id===r.id),score:r.score})):raw,notes=result.notes||[];
  const scope={provided_diff_not_git_history:'Анализ предоставленного diff, не история Git',static_reference_only:'Только явные статические ссылки',test_proposal_not_executed:'Предложение теста, не результат запуска',memory_candidate_not_saved:'Кандидат в память, ничего не сохранено',source_excerpt_only:'Только найденные фрагменты'}[result.scope];
  return `<div class="stack"><div class="row"><h3>${result.role?e(result.role)+' · заметки':'Доказательства контекста'}</h3><span class="tag good">${sources.length} фрагментов</span></div>
  ${contextMeter(pack)}${result.method?`<small>${e(result.method==='deterministic_literal'?'Детерминированное извлечение из AST · без генерации':result.method==='local_qwen_anchors'?'Qwen · проверенные якоря':'Без генерации: недостаточно оснований')}</small>`:''}${scope?`<small>${e(scope)}</small>`:''}${result.reason?`<p>${e(result.reason)}</p>`:''}${notes.length?notes.map(n=>`<div class="panel"><small>Источник #${e(n.source)}${n.line?' · строки '+e(n.line)+(n.end_line!==n.line?'–'+e(n.end_line):''):''}</small><p>${e(n.text)}</p></div>`).join(''):result.role?'<p>Недостаточно оснований для заметки; модель не должна додумывать факты.</p>':'<p>Фрагменты подобраны без вызова модели.</p>'}
  ${sources.map(src=>`<div class="panel"><h3>#${e(src.id)} · ${e(src.path)}:${e(src.line)}–${e(src.end_line)}</h3><small>SHA-256 ${e(src.sha256)}${typeof src.score==='number'?' · сходство '+e(src.score.toFixed(3)):''}</small>${typeof src.text==='string'?`<pre class="disclosure-content">${e(src.text)}</pre>`:''}</div>`).join('')}
  <details><summary>Бюджет, версия, метрики и полные данные</summary><pre class="disclosure-content">${e(JSON.stringify(result,null,2))}</pre></details><small>Координаты проверены на момент открытия результата. После изменения проекта обнови журнал. Заметки модели не являются проверенными фактами.</small></div>`;
}
const metricNum=v=>Number.isSafeInteger(v)&&v>=0?v:null;
const num=v=>metricNum(v)===null?'—':new Intl.NumberFormat('ru-RU').format(v);
const metricTotal=m=>metricNum(m?.sum);
const percent=(part,all)=>Number.isFinite(part)&&Number.isFinite(all)&&all>0?Math.max(0,Math.min(100,Math.round(part*100/all))):0;
function usageKpi(title,value,sub,tone=''){
  return `<article class="usage-kpi ${tone}"><small>${e(title)}</small><strong>${e(num(value))}</strong><p>${e(sub)}</p></article>`;
}
function metricCoverage(m){return m?`${num(m.known)} измерено · ${num(m.unknown)} неизвестно`:'Нет измерений';}
function usageTrack(value,total,tone='blue'){
  const width=percent(value,total);return `<svg class="usage-track" viewBox="0 0 100 8" preserveAspectRatio="none" role="img" aria-label="${width}%"><rect width="100" height="8" rx="3" class="track-bg"/><rect width="${width}" height="8" rx="3" class="track-${tone}"/></svg>`;
}
function routeTokenPanel(usage,plan){
  const i=metricNum(usage.input_tokens),o=metricNum(usage.output_tokens),t=metricNum(usage.total_tokens)??(i!==null&&o!==null?i+o:null);
  return `<div class="usage-inline"><div class="row"><small>Измеренные токены маршрута</small><a class="usage-link" href="#usage">Открыть статистику →</a></div><div class="usage-mini">${usageKpi('Вход',i,'prompt tokens','blue-kpi')}${usageKpi('Выход',o,'completion tokens','green-kpi')}${usageKpi('Всего',t,'только известный счётчик')}</div>${i!==null&&o!==null&&i+o>0?`<div class="usage-dual"><svg viewBox="0 0 100 8" preserveAspectRatio="none" role="img" aria-label="Вход ${i}, выход ${o}"><rect width="100" height="8" rx="3" class="track-green"/><rect width="${percent(i,i+o)}" height="8" rx="3" class="track-blue"/></svg><span><b class="legend-dot blue"></b>Вход <b class="legend-dot green"></b>Выход</span></div>`:''}${plan?.provider==='qwen'&&t!==null&&t>0?`<small>Окно Qwen в Studio настроено на 4096 токенов. Суммарные счётчики вызова не являются измерением пикового заполнения.</small>`:''}</div>`;
}
function contextMeter(pack){
  const m=pack?.metrics,b=pack?.budget;if(!m||!b)return '';
  const packed=metricNum(m.packed_chars),cap=metricNum(b.max_chars),scanned=metricNum(m.source_chars);
  return `<article class="usage-context-box"><div class="row"><small>Контекст · ${e(m.method||'поиск')}</small><strong>${num(packed)} / ${num(cap)} симв.</strong></div>${usageTrack(packed,cap,'orange')}<div class="usage-context-caption"><span>Найдено: ${num(m.candidates)} фрагм.</span><span>Файлы: ${num(m.files)}</span><span>Просмотрено: ${num(scanned)} симв.</span></div><small>Грубая оценка текста: ${packed===null?'—':num(Math.ceil(packed/4))} ток. (4 символа/токен; не счётчик модели). Объём контекста не равен экономии API.</small></article>`;
}
function usageBreakdown(title,rows){
  rows=Array.isArray(rows)?rows:[];const max=Math.max(1,...rows.map(r=>metricTotal(r.metrics?.total_tokens)||0));
  return `<article class="panel usage-breakdown"><h2>${e(title)}</h2>${rows.length?rows.map(r=>`<div class="usage-break-row"><div class="row"><strong>${e(routeProviders[r.name]||routeKinds[r.name]||routeKinds['specialist_'+r.name]||(r.name==='semantic_context'?'Семантический ранг':r.name)||'—')}</strong><span>${num(metricTotal(r.metrics?.total_tokens))} ток.</span></div>${usageTrack(metricTotal(r.metrics?.total_tokens)||0,max)}<small>${num(r.runs)} запусков · ${e(metricCoverage(r.metrics?.total_tokens))}</small></div>`).join(''):'<p>История пока пуста.</p>'}</article>`;
}
function benchmarkPanel(b){
  if(!b)return `<article class="panel"><h2>Проверка A/B/C</h2><p>Нет доступного отчёта синтетической проверки. Экономия не измерена.</p></article>`;
  const arms=b.arms||{},comparison=b.comparison||b,gate=comparison.strict_fixture_quality_and_metering_gate===true,bcGate=comparison.strict_BC_quality_and_metering_gate===true,diff=Number.isSafeInteger(comparison.observed_A_minus_C_tokens_on_these_tasks)?comparison.observed_A_minus_C_tokens_on_these_tasks:null,bcDiff=Number.isSafeInteger(comparison.observed_B_minus_C_tokens_on_these_tasks)?comparison.observed_B_minus_C_tokens_on_these_tasks:null;
  const labels={A:'Исходные фрагменты',B:'Фрагменты + заметки',C:'Заметки + минимальные цитаты'};
  const max=Math.max(1,...Object.values(arms).map(a=>metricNum(a.total_observed_tokens)||0));
  return `<article class="panel usage-benchmark"><div class="row"><div><small>Синтетический контроль · ${e(b.model||b.mode||'CPU')}</small><h2>Контекст A/B/C</h2></div><span class="tag ${gate||bcGate?'good':'warm'}">${gate?'A/C сопоставимы':bcGate?'B/C сопоставимы':'Экономия не доказана'}</span></div><div class="usage-abc">${['A','B','C'].map(k=>{const a=arms[k]||{};return `<div class="abc-card"><div class="row"><span class="abc-letter">${k}</span><small>${num(a.passed)} / ${num(a.tasks)} верно</small></div><h3>${labels[k]}</h3><div class="abc-value">${num(a.total_observed_tokens)} <small>ток.</small></div>${usageTrack(metricNum(a.total_observed_tokens)||0,max,k==='C'?'green':'blue')}<p>${num(a.completed)} завершено · ${num(a.blocked)} блокировано</p></div>`;}).join('')}</div>${bcGate&&bcDiff!==null?`<div class="benchmark-highlight"><small>Измерение B → C · равное качество</small><strong>${bcDiff===0?'0%':(bcDiff>0?'−':'+')+Math.abs(bcDiff*100/Math.max(1,arms.B.total_observed_tokens)).toFixed(1).replace('.',',')+'%'}</strong><p>${num(Math.abs(bcDiff))} токенов ${bcDiff>=0?'меньше':'больше'} при ${num(arms.C.passed)}/${num(arms.C.tasks)} верных ответов обоих вариантов. Только синтетическая выборка.</p></div>`:''}${gate&&diff!==null?`<p>A → C: ${num(Math.abs(diff))} токенов ${diff>=0?'меньше':'больше'} при равном качестве.</p>`:'<p>A → C: сравнение при равном качестве не подтверждено. Неполные или ошибочные результаты не заменяются оценками.</p>'}<small>${e(b.fixture_version||'')} · ${e(b.created||'')}</small></article>`;
}
function drawUsage(current){
  if(session!==current||page()!=='usage')return;
  const area=$('#usage'),d=current.usageData;if(!d){area.innerHTML=`<article class="panel"><h2>${current.usageError?'Статистика недоступна':'Загрузка статистики…'}</h2><p>${e(current.usageError||'Считываем только измерения локального журнала.')}</p></article>`;return;}
  const m=d.metrics||{},c=d.context||{},w=d.window||{},total=metricTotal(m.total_tokens),input=metricTotal(m.input_tokens),output=metricTotal(m.output_tokens),packed=metricNum(c.packed_chars),maxChars=metricNum(c.max_chars),scanned=metricNum(c.source_chars),p=percent(packed,maxChars),ring=percent(input,(input??0)+(output??0));
  area.innerHTML=`<div class="usage-layout"><article class="usage-hero"><div><small>Локальная телеметрия · выбранный проект</small><h2>Контекст под контролем</h2><p>Последние ${num(w.runs)} маршрутов${w.has_more?' (ограниченное окно)':''}. Счётчики Ollama и DeepSeek, без ключей, запросов и исходников.</p></div><div class="usage-live"><span></span> ${current.usageError?'Нужно обновить':'Данные журнала'}</div></article>${current.usageError?'<p class="error">'+e(current.usageError)+'</p>':''}${d.prior_attempts_without_counters?`<p class="usage-caution">Предыдущие попытки без счётчиков: ${num(d.prior_attempts_without_counters)}. Полный расход этих попыток неизвестен.</p>`:''}
  <div class="usage-kpis">${usageKpi('Измерено токенов',total,metricCoverage(m.total_tokens),'blue-kpi')}${usageKpi('Входные токены',input,metricCoverage(m.input_tokens),'blue-kpi')}${usageKpi('Выходные токены',output,metricCoverage(m.output_tokens),'green-kpi')}${usageKpi('Внешние API-вызовы',metricTotal(m.external_calls),metricCoverage(m.external_calls),'orange-kpi')}</div>
  <div class="usage-overview"><article class="panel"><div class="row"><div><small>Токены · направление</small><h2>Вход и выход</h2></div><span class="tag">Фактические</span></div><div class="usage-ring-wrap"><svg class="usage-ring" viewBox="0 0 120 120" role="img" aria-label="Известные входные и выходные токены"><circle cx="60" cy="60" r="47" class="ring-bg"/>${(input??0)+(output??0)>0?`<circle cx="60" cy="60" r="47" pathLength="100" class="ring-output"/><circle cx="60" cy="60" r="47" pathLength="100" stroke-dasharray="${ring} 100" class="ring-input"/>`:''}<text x="60" y="58" text-anchor="middle" class="ring-num">${e(iShort((input!==null&&output!==null)?input+output:null))}</text><text x="60" y="74" text-anchor="middle" class="ring-label">известные</text></svg><div class="usage-legend"><div><b class="legend-dot blue"></b> Вход<strong>${num(input)}</strong></div><div><b class="legend-dot green"></b> Выход<strong>${num(output)}</strong></div><small>Суммы направлений могут отличаться от общего счётчика, если API сообщает только total.</small></div></div></article><article class="panel"><div class="row"><div><small>Context Mode · символы</small><h2>Бюджет контекста</h2></div><span class="tag good">${num(c.packs)} пакетов</span></div><div class="usage-context-stat"><span>Отобрано</span><strong>${num(packed)} <small>симв.</small></strong></div>${usageTrack(packed,maxChars,'orange')}<div class="row"><small>${num(maxChars)} суммарный лимит</small><strong>${maxChars===null?'—':p+'%'}</strong></div><div class="rule"></div><div class="row"><span>Сканировано</span><strong>${num(scanned)} симв.</strong></div><p>Приблизительно ${packed===null?'—':num(Math.ceil(packed/4))} токенов текста (эвристика 4 симв./токен). Это не счётчик модели и не экономия; пакеты суммируются.</p></article></div>
  <div class="usage-overview">${usageBreakdown('По провайдерам',d.by_provider)}${usageBreakdown('По моделям',d.by_model)}</div>${usageBreakdown('По типам задач / ролям',d.by_role)}${benchmarkPanel(d.benchmark)}
  <article class="panel"><div class="row"><h2>Последние маршруты</h2><small>Только метаданные</small></div><div class="usage-table-scroll"><table class="usage-table"><thead><tr><th>Маршрут</th><th>Статус</th><th>Вход</th><th>Выход</th><th>Всего</th><th>Контекст, симв.</th></tr></thead><tbody>${(d.recent||[]).map(r=>`<tr><td><button class="link" data-action="usage-run" data-id="${e(r.id)}">#${e(r.id)} · ${e(routeKinds[r.role]||routeKinds['specialist_'+r.role]||(r.role==='semantic_context'?'Семантический ранг':r.role)||r.provider)}</button><small>${e(r.model||r.provider)}</small></td><td>${e(routeStates[r.state]||r.state)}</td><td>${num(r.input_tokens)}</td><td>${num(r.output_tokens)}</td><td>${num(r.total_tokens)}</td><td>${num(r.context?.packed_chars)}</td></tr>`).join('')||'<tr><td colspan="6">Нет записей в журнале.</td></tr>'}</tbody></table></div><small>«—» означает неизвестно или неприменимо, не ноль. Учтены только маршруты Studio в указанном окне; внешние сессии Codex не измеряются.</small></article></div>`;
}
function iShort(n){return n===null?'—':new Intl.NumberFormat('ru-RU',{notation:'compact',maximumFractionDigits:1}).format(n);}
async function refreshUsage(current=session){
  if(!current||current.usageLoading)return;current.usageLoading=true;current.usageChecked=Date.now();
  try{current.usageData=await api('usage',{folder:current.folder});current.usageError='';}
  catch(err){current.usageError=err.message;}
  finally{current.usageLoading=false;drawUsage(current);}
}
const recCategories={change:{name:'Изменение',caption:'Поведение, корректность, возможные ошибки',style:'rec-change'},addition:{name:'Доработка',caption:'Недостающая или незавершённая функция',style:'rec-addition'},improvement:{name:'Улучшение',caption:'Надёжность, поддерживаемость, структура',style:'rec-improvement'}};
const recLevel={low:'Низкая',medium:'Средняя',high:'Высокая'};
const recKindName={observed:'Наблюдаемая конструкция',suggestion:'Гипотеза · нужна проверка'};
function recDefaults(current){
  if(!current.recDraft)current.recDraft={query:'import error test validation',model:providers.models.includes('qwen3:8b')?'qwen3:8b':''};
  return current.recDraft;
}
function recommendationCard(c,current){
  const selected=(current.recHistory?.selected||[]).find(r=>r.card_id===c.id),cat=recCategories[c.category];
  return `<article class="rec-card ${cat?.style||''}"><div class="row"><span class="tag ${c.kind==='observed'?'good':'warm'}">${e(recKindName[c.kind]||c.kind)}</span><small>${e(c.rule)}</small></div><h3>${e(c.title)}</h3><div class="rec-description"><small>Основание</small><p>${e(c.issue)}</p><small>Предлагаемое действие</small><strong>${e(c.proposal)}</strong><small>Польза</small><p>${e(c.benefit)}</p></div><div class="rec-assess"><div><small>Сложность</small><span class="rec-level level-${e(c.complexity)}">${e(recLevel[c.complexity]||c.complexity)}</span></div><div><small>Риск</small><span class="rec-level level-${e(c.risk)}">${e(recLevel[c.risk]||c.risk)}</span></div></div><div class="rec-evidence"><small>Доказательства · ${e(c.evidence?.length||0)}</small>${(c.evidence||[]).map(ev=>`<div><code>${e(ev.path)}:${e(ev.line)}${ev.end_line!==ev.line?'–'+e(ev.end_line):''}</code><small title="${e(ev.sha256)}">SHA-256 ${e(ev.sha256.slice(0,14))}…</small></div>`).join('')}</div><div><small>Затронутые файлы</small><p class="rec-files">${(c.affected_files||[]).map(e).join(', ')}</p></div><div class="rec-check"><small>Как проверить</small><p>${e(c.check)}</p><small>Проверка не запускалась автоматически.</small></div><div class="actions">${selected?`<span class="tag good">В плане · #${e(selected.goal_id)}</span>${action('rec-goals','Открыть цели','link')}`:action('rec-select','Добавить в план','primary',e(c.id))}</div></article>`;
}
function recSummary(current){
  const row=current.recRun;if(!row)return '<article class="panel"><h2>Пока нет текущего отчёта</h2><p>Запусти локальные правила или ИИ-анализ. Карточка появляется только с привязкой к источнику.</p></article>';
  if(row.state!=='result_ready'||!row.result)return `<article class="panel"><div class="row"><h2>Отчёт #${e(row.id)}</h2><span class="tag ${row.stale?'warm':''}">${e(row.stale?'Источники устарели':routeStates[row.state]||row.state)}</span></div><p>${e(row.error||'Проверка в очереди; источник не меняется автоматически.')}</p>${['queued','running'].includes(row.state)&&row.job_id?action('rec-cancel','Отменить','',row.job_id):''}</article>`;
  const r=row.result,cards=r.cards||[],filter=current.recFilter||'all',counts=Object.fromEntries(Object.keys(recCategories).map(k=>[k,cards.filter(c=>c.category===k).length])),m=r.metrics||{};
  const observed=cards.filter(c=>c.kind==='observed').length,sourceCount=new Set(cards.flatMap(c=>(c.evidence||[]).map(ev=>ev.path))).size;
  return `<article class="panel rec-result-head"><div class="row"><div><small>Отчёт #${e(row.id)} · ${e(r.method==='deterministic_rules'?'Детерминированные правила':'Локальные ИИ-идеи')}</small><h2>Результат анализа</h2></div><span class="tag good">Доказательства актуальны</span></div><div class="rec-kpis"><div><small>Рекомендации</small><strong>${cards.length}</strong></div><div><small>Наблюдения</small><strong>${observed}</strong></div><div><small>Гипотезы</small><strong>${cards.length-observed}</strong></div><div><small>Файлы с доказательствами</small><strong>${sourceCount}</strong></div></div>${r.method==='local_qwen_anchors'?routeTokenPanel(row.usage||{input_tokens:r.input_tokens,output_tokens:r.output_tokens},row.plan):`<p>Проверено Python-файлов: ${num(m.files_parsed)} из ${num(m.python_files)} · правил: ${num(m.rules_checked)} · совпадений: ${num(m.matches)}. Генерация модели не использована.</p>`}${(m.parse_errors||m.omitted)?`<p class="usage-caution">Покрытие ограничено: ${num(m.parse_errors||0)} файлов с ошибкой разбора; ${num(m.omitted||0)} совпадений не включено из-за бюджета отчёта. Это не полный аудит всех возможных ошибок.</p>`:''}<details><summary>Область проверки и метрики</summary><pre class="disclosure-content">${e(JSON.stringify(m,null,2))}</pre>${r.context?contextMeter(r.context):''}<small>Отчёт SHA-256 ${e(r.report_hash||'')}</small></details></article>
  <div class="rec-filters" role="group" aria-label="Категория рекомендаций">${[['all','Все'],...Object.entries(recCategories).map(([k,v])=>[k,v.name])].map(([k,label])=>`<button data-action="rec-filter" data-id="${e(k)}" aria-pressed="${filter===k}">${e(label)} · ${k==='all'?cards.length:counts[k]}</button>`).join('')}</div>
  ${cards.length?`<div class="rec-columns ${filter!=='all'?'rec-single':''}">${Object.entries(recCategories).filter(([k])=>filter==='all'||filter===k).map(([k,v])=>`<section class="rec-column"><div class="rec-column-heading ${v.style}"><div class="row"><h2>${v.name}</h2><span class="rec-count">${counts[k]}</span></div><p>${v.caption}</p></div>${cards.filter(c=>c.category===k).map(c=>recommendationCard(c,current)).join('')||'<article class="panel rec-empty"><p>Нет доказательной рекомендации этой категории.</p></article>'}</section>`).join('')}</div>`:'<article class="panel rec-empty"><h2>Не найдено рекомендаций</h2><p>Отсутствие совпадений по этим правилам или контексту не доказывает, что в проекте нет ошибок. Ничего не выдумываем.</p></article>'}`;
}
function drawRecommendations(current){
  if(session!==current||page()!=='recommendations')return;
  const draft=recDefaults(current),history=current.recHistory?.runs||[],busy=current.recBusy||['queued','running','planned'].includes(current.recRun?.state);
  $('#recommendations').innerHTML=`<div class="rec-layout"><article class="arch-hero"><div><small>Intelligence Studio · v0.5</small><h2>Рекомендации с доказательствами</h2><p>Найдём, что изменить, доработать и улучшить. Решение о применении остаётся за тобой; выбираем в план без автоматической записи кода.</p></div><span class="tag good">Read-only · локально</span></article><div class="rec-start"><article class="panel rec-start-rule"><div class="row"><small>Без модели · Python AST</small><span class="tag good">0 внешних API</span></div><h2>Проверить весь проект</h2><p>Детерминированные правила по всем допустимым Python-файлам. Наблюдаемые конструкции, точные строки и проверяемые рекомендации.</p><button class="primary" data-action="rec-scan" ${busy?'disabled':''}>${icon('scan')}Запустить проверку</button></article><article class="panel rec-start-ai"><div class="row"><small>Локальная Qwen · Context Mode</small><span class="tag">Гипотезы</span></div><h2>Предложить ИИ-идеи</h2><form id="rec-ai-form" class="stack"><label>Область / запрос<input name="query" value="${e(draft.query)}" maxlength="300" required placeholder="Например: server.py validation import" ${busy?'disabled':''}></label><label>Модель${routeSelect('model',{'':'Автоматически',...Object.fromEntries(providers.models.map(v=>[v,v]))},draft.model)}</label><button class="primary" type="submit" ${busy||!providers.models.length?'disabled':''}>${icon('chip')}Локальный анализ</button></form><p>Укажи название файла или функции. Qwen выбирает идеи из проверяемых конструкций Python, JS/TS или Markdown. Это не доказанные дефекты и не исполнение команд.</p></article></div>${current.recError?'<p class="error">'+e(current.recError)+'</p>':''}${recSummary(current)}<article class="panel"><div class="row"><h2>История рекомендаций</h2><small>${history.length} запусков</small></div>${history.length?history.map(r=>`<div class="row router-run"><div><strong>#${e(r.id)} · ${e(routeKinds[r.plan.kind])}</strong><small>${e(routeStates[r.state]||r.state)} · ${when(r.updated)}</small></div>${action('rec-open','Открыть','',r.id)}</div>`).join(''):'<p>Запуски появятся после первой проверки.</p>'}<p>Выбранные рекомендации добавляются отдельными целями в локальную Studio, а не изменяют файлы проекта.</p></article></div>`;
  const form=$('#rec-ai-form');form.oninput=()=>{current.recDraft={query:form.elements.query.value,model:form.elements.model.value};};form.onsubmit=async ev=>{ev.preventDefault();current.recDraft={query:form.elements.query.value,model:form.elements.model.value};await executeRecommendation('recommendation_ai',current);};
}
async function executeRecommendation(kind,current=session){
  if(current.recBusy)return;current.recBusy=true;current.recError='';drawRecommendations(current);
  const draft=recDefaults(current),args={folder:current.folder,kind,mode:'local',preference:'auto',model:kind==='recommendation_ai'?draft.model:'',query:kind==='recommendation_ai'?draft.query:'',external_calls:0};
  try{const p=await api('router/preview',args);if(p.plan.state!=='ready'||p.plan.external_calls!==0||!['deterministic','qwen'].includes(p.plan.provider))throw new Error(p.plan.reason||'Локальный маршрут недоступен.');const key=JSON.stringify(args);if(current.recPending?.key!==key)current.recPending={key,id:crypto.randomUUID()};current.recRun=await api('router/submit',{...args,request_id:current.recPending.id,approval_hash:p.approval_hash});current.recPending=null;current.recFilter='all';}
  catch(err){current.recError=err.message;}
  finally{current.recBusy=false;drawRecommendations(current);await refreshRecHistory(current);}
}
async function refreshRecHistory(current=session,force=false){
  if(!current||current.recLoading)return;current.recLoading=true;
  try{current.recHistory=await api('recommendations/history',{folder:current.folder});if(force)current.recError='';if(!current.recRun&&current.recHistory.runs?.length){current.recRun=await api('router/status',{folder:current.folder,run_id:current.recHistory.runs[0].id});current.recFilter='all';}else if(current.recRun&&(force||['planned','queued','running'].includes(current.recRun.state))){const row=await api('router/status',{folder:current.folder,run_id:current.recRun.id});if(current.recRun.id===row.id)current.recRun=row;}}
  catch(err){current.recError=err.message;}
  finally{current.recLoading=false;drawRecommendations(current);}
}
async function openRecRun(id,current=session){
  current.recRun=await api('router/status',{folder:current.folder,run_id:id});current.recFilter='all';current.recError='';drawRecommendations(current);await refreshRecHistory(current);
}
function chooseRecommendation(id){
  const current=session,row=current.recRun,r=row?.result,c=r?.cards?.find(card=>card.id===id);if(!c||row.stale){notice('Открой актуальный отчёт.');return;}
  modal('Добавить рекомендацию в план',`<p>${e(recKindName[c.kind])}. Создаётся отдельная цель на паузе, исходники не меняются.</p><label>Цель<input value="${e(c.title)}" readonly></label><div><small>Следующий шаг</small><p class="step">${e(c.proposal)}</p></div><div><small>Критерии проверки</small><p class="step">${e(c.check)}</p></div><div><small>Источники</small>${c.evidence.map(v=>`<p><code>${e(v.path)}:${e(v.line)}</code></p>`).join('')}</div>`,'Сохранить в план',async()=>{const result=await api('recommendations/select',{folder:current.folder,run_id:row.id,report_hash:r.report_hash,card_id:c.id});if(session===current){goals=await api('goals',{folder:current.folder});await refreshRecHistory(current);notice(result.created?'Рекомендация сохранена в плане. Код не изменён.':'Эта рекомендация уже есть в плане.');}});
}
function recommendationsView(){
  $('#actions').innerHTML=action('rec-refresh',icon('sync')+'Обновить','link')+action('rec-goals','Открыть план','');drawRecommendations(session);refreshRecHistory(session,true);
}
function usageView(){
  $('#actions').innerHTML=action('usage-refresh',icon('sync')+'Обновить','primary');drawUsage(session);refreshUsage(session);
}
function routeResultPanel(current){
  const area=$('#router-result');if(!area||session!==current||page()!=='router')return;
  const row=current.routeResult;if(!row){area.innerHTML='';return;}
  const usage=row.usage||{},handoff=row.handoff_text;
  area.innerHTML=`<article class="panel"><div class="row"><small class="tag ${!row.stale&&['result_ready','handoff_ready'].includes(row.state)?'good':'warm'}">${e(row.stale?'Источники устарели':routeStates[row.state]||row.state)}</small><small>#${e(row.id)} · ${e(routeProviders[row.plan?.provider]||'')}</small></div>
      <p>${e(row.plan?.reason||'')}</p>${row.error?'<p class="error">'+e(row.error)+'</p>':''}
      ${Object.keys(usage).length?routeTokenPanel(usage,row.plan):''}
      ${row.plan?.kind==='architecture'?'<div class="actions"><a href="#graph" class="button primary">Открыть каноническую карту</a></div>':''}${['recommendations','recommendation_ai'].includes(row.plan?.kind)?'<div class="actions">'+action('rec-route-open','Открыть рекомендации','primary')+'</div>':''}${row.result?(row.plan?.kind==='context'||row.plan?.kind==='context_semantic'||row.plan?.kind?.startsWith('specialist_')?contextResult(row.result):'<details open><summary>Результат</summary><pre class="disclosure-content">'+e(JSON.stringify(row.result,null,2))+'</pre></details>'):''}
      ${row.state==='result_ready'&&!row.stale&&row.plan?.kind?.startsWith('specialist_')&&row.result?.notes?.some(n=>n.anchor)?'<div class="actions">'+action('mem-import','Сохранить заметку в память','')+'</div>':''}
      ${row.plan?.kind?.startsWith('specialist_')&&row.result?`<p class="ev-meta">Фактически использованный профиль: ${e(row.result.profile_variant==='compact'?'Компактный':'Базовый')} · r${e(row.result.profile_revision??0)}</p>`:''}
      ${evReadyRun(row)?'<div class="actions">'+action('ev-rate','Оценить результат для эволюции…','')+'</div>':''}
      ${handoff?`<pre class="disclosure-content">${e(handoff)}</pre>${action('route-copy','Скопировать задание Codex','primary')}`:''}
      ${row.job_id&&(row.plan?.kind==='context_semantic'||row.plan?.kind==='recommendation_ai'||row.plan?.kind?.startsWith('specialist_'))?`<div class="actions">${['queued','running'].includes(row.state)?action('route-job-cancel','Отменить','',row.job_id):''}${['failed','interrupted'].includes(row.state)&&row.job?.attempts<2?action('route-job-resume','Повторить явно','',row.job_id):''}</div>`:row.job_id?action('route-audit','Открыть очередь аудита','',row.job_id):''}
    </article>`;
}
function routeRunsPanel(current){
  const area=$('#router-runs');if(!area||session!==current||page()!=='router')return;
  const rows=current.routeRuns||[];
  area.innerHTML=`<article class="panel"><div class="row"><h2>Журнал маршрутов</h2>${action('route-refresh','Обновить','link')}</div>
    <p>Провайдер и статус сохраняются. Журнал не хранит текст исходного задания, только его отпечаток.</p>
    ${current.routeRunsError?'<p class="error">'+e(current.routeRunsError)+'</p>':''}
    ${rows.length?rows.map(row=>`<div class="row router-run"><div><strong>#${e(row.id)} · ${e(routeProviders[row.plan.provider]||row.plan.provider)}</strong><small> ${e(routeKinds[row.plan.kind])} · ${e(routeStates[row.state]||row.state)} · ${when(row.updated)}</small></div>${action('route-open','Открыть','',row.id)}</div>`).join(''):'<p>Пока нет маршрутов.</p>'}
    </article>`;
}
async function refreshRoutes(current=session){
  if(!current||current.routeLoading)return;
  current.routeLoading=true;
  try{
    current.routeRuns=await api('router/runs',{folder:current.folder});
    current.routeRunsError='';
    if(current.routeResult&&['queued','running','planned'].includes(current.routeResult.state)){
      const row=await api('router/status',{folder:current.folder,run_id:current.routeResult.id});
      if(current.routeResult?.id===row.id)current.routeResult=row;
    }
  }catch(error){current.routeRunsError=error.message;}
  finally{current.routeLoading=false;}
  routeRunsPanel(current);routeResultPanel(current);
}
function getRouteInput(form){
  return {kind:form.elements.kind.value,mode:form.elements.mode.value,preference:form.elements.preference.value,model:form.elements.model.value,query:form.elements.query.value,external_calls:Number(form.elements.external_calls.value)};
}
async function prepareRoute(current){
  const form=$('#router-form');
  const input=getRouteInput(form); current.routerDraft=input;current.routePreview=null;
  routePlanPanel(current);
  const response=await api('router/preview',{folder:current.folder,...input});
  if(session!==current||page()!=='router'||JSON.stringify(getRouteInput($('#router-form')))!==JSON.stringify(input))return;
  current.routePreview={...response,input,request_id:crypto.randomUUID()};
  routePlanPanel(current);
}
async function executeRoute(current){
  const p=current.routePreview,form=$('#router-form');if(!p||JSON.stringify(getRouteInput(form))!==JSON.stringify(p.input))throw new Error('Сначала проверь маршрут.');
  const confirmed=!!$('#router-confirm')?.checked;
  if(p.plan.requires_approval&&!confirmed)throw new Error('Нужно явное согласие на этот текст и маршрут.');
  const row=await api('router/submit',{folder:current.folder,...p.input,request_id:p.request_id,approval_hash:p.approval_hash,confirmed});
  current.routeResult=row;
  routeResultPanel(current);await refreshRoutes(current);
}
function routerView(){
  const current=session,draft=routeDraft(current);
  $('#actions').innerHTML=action('deepseek-key','API-ключ DeepSeek')+action('usage-open',icon('chart')+'Статистика','link')+action('route-refresh',icon('sync')+'Обновить журнал','link');
  $('#router').innerHTML=`<div class="stack"><article class="panel"><h2>Единый Router</h2><p>Context Mode ищет ограниченные фрагменты с точными координатами и SHA-256. Семантический режим дополнительно ранжирует их локальной EmbeddingGemma. Семь ролей используют одну локальную очередь Qwen; Test только предлагает проверки, Memory только предлагает заметки. DeepSeek и Codex сохраняют отдельные разрешения.</p>
  <form id="router-form" class="stack">
  <div class="cols"><label>Тип задачи${routeSelect('kind',routeKinds,draft.kind)}</label>
  <label>Режим${routeSelect('mode',{local:'Только локально',hybrid:'Гибридный'},draft.mode)}</label>
  <label>Предпочтение${routeSelect('preference',Object.fromEntries(Object.entries(routeProviders).filter(([k])=>k!=='none')),draft.preference)}</label></div>
  <div class="cols"><label>Локальная модель${routeSelect('model',{'':'Автоматически',...Object.fromEntries(providers.models.map(m=>[m,m]))},draft.model)}</label>
  <label>Бюджет внешних вызовов${routeSelect('external_calls',{'0':'0 — запрещены','1':'1 — отдельное подтверждение'},String(draft.external_calls))}</label></div>
  <label>Запрос / точный текст задания<textarea name="query" rows="5" maxlength="4000" placeholder="Например, import_prices; для схемы можно оставить пустым.">${e(draft.query)}</textarea></label>
  <button type="submit" class="primary">Показать маршрут</button></form></article>
  <div id="router-preview"></div><div id="router-result"></div><div id="router-runs"></div></div>`;
  const form=$('#router-form');
  form.oninput=()=>{current.routerDraft=getRouteInput(form);current.routePreview=null;routePlanPanel(current);};
  form.onsubmit=async ev=>{ev.preventDefault();const button=form.querySelector('button');button.disabled=true;notice();try{await prepareRoute(current);}catch(error){notice(error.message);}finally{button.disabled=false;}};
  routePlanPanel(current);routeResultPanel(current);routeRunsPanel(current);
  if(!current.routeRuns)refreshRoutes(current);
}
async function approvedRouteFromModal(kind,preference,text,requestId,current){
  const input={kind,mode:'hybrid',preference,model:'',query:text,external_calls:preference==='deepseek'?1:0};
  const p=await api('router/preview',{folder:current.folder,...input});
  if(p.plan.state!=='needs_approval')throw new Error(p.plan.reason);
  return api('router/submit',{folder:current.folder,...input,request_id:requestId,approval_hash:p.approval_hash,confirmed:true});
}

/* Local memory and recovery. No state transition is triggered by rendering a page. */
const memoryKinds={working:['Рабочая','Текущая задача и следующий шаг'],episodic:['Эпизодическая','Что произошло и чем закончилось'],semantic:['Семантическая','Понятие, факт или связь'],procedural:['Процедурная','Как повторить процесс вручную'],goal:['Целевая','Что хотим получить и как проверить']};
const memEvents={start:'Начало сессии',checkpoint:'Контрольная точка',restore:'Восстановлен фокус'};
const memFresh={current:'Источник актуален',stale:'Источник изменился',unverified:'Без подтверждённого источника'};
const memSafeId=x=>Number.isSafeInteger(Number(x))&&Number(x)>0?Number(x):0;
const memOptions=(entries,selected)=>entries.map(([key,label])=>`<option value="${e(key)}"${key===selected?' selected':''}>${e(label)}</option>`).join('');
const memTypes=k=>memOptions(Object.entries(memoryKinds).map(([v,n])=>[v,n[0]]),k);
function memState(c){return c.memoryStudio ||= {pane:'records',scope:'project',agent:'',kind:'',query:'',rows:null,seq:0,sessions:[],sid:0,detail:null,events:[],sessionSeq:0};}
function memScope(scope,agent){if(scope==='project')return {scope:'project',agent:''};if(scope!=='agent'||!/^[a-z][a-z0-9_-]{0,39}$/.test(agent?.trim()||''))throw new Error('Идентификатор агента: до 40 строчных латинских букв, цифр, дефисов или подчёркиваний; первый символ — буква.');return {scope:'agent',agent:agent.trim()};}
function memActive(c){return session===c&&page()==='memory';}
function memProject(c){if(session!==c)throw new Error('Проект изменился. Открой форму заново.');}
function memArr(x){if(!Array.isArray(x))throw new Error('Студия вернула список в неожиданном формате.');return x;}
function memScopeText(r){return r.scope==='agent'?'Агент · '+r.agent:'Весь проект';}
function memFreshTag(r){return `<span class="mem-badge ${r.freshness==='current'?'mem-ok':r.freshness==='stale'?'mem-warn':''}">${e(memFresh[r.freshness]||'Не проверено')}</span>`;}
function memEvidence(rows){return (rows||[]).length?`<details class="mem-source"><summary>Источники · ${rows.length}</summary>${rows.map(x=>`<div><code>${e(x.path)}:${e(x.line)}${x.line!==x.end_line?'–'+e(x.end_line):''}</code><small>SHA-256 · ${e(x.sha256)}</small></div>`).join('')}</details>`:'';}
function memCard(r,history=false){return `<article class="mem-card"><div class="mem-line"><span class="mem-kind">${e(memoryKinds[r.kind]?.[0]||r.kind)}</span>${memFreshTag(r)}<span class="mem-version">v${e(r.version)}</span></div><h3>${e(r.title)}</h3><p class="mem-body">${e(r.body)}</p><p class="mem-byline">${e(memScopeText(r))} · ${r.origin?'Заметка Router #'+e(r.origin.run_id)+' · '+e(r.origin.role):r.provenance==='source'?'Со ссылкой на код':'Ручная запись'}${r.updated?' · '+e(when(r.updated)):''}</p>${memEvidence(r.evidence)}${!history?`<div class="actions">${action('mem-edit','Изменить','',memSafeId(r.id))}${action('mem-history','История версий','link',memSafeId(r.id))}</div>`:''}</article>`;}
function memoryView(){const c=session,m=memState(c);$('#actions').innerHTML=action('mem-refresh',icon('sync')+'Обновить','link');
  $('#memory').innerHTML=`<div class="mem-layout"><div class="mem-tabs" role="group" aria-label="Раздел памяти"><button type="button" data-action="mem-pane" data-id="records" aria-pressed="${m.pane==='records'}">${icon('db')} Записи памяти</button><button type="button" data-action="mem-pane" data-id="sessions" aria-pressed="${m.pane==='sessions'}">${icon('clock')} Сессии и восстановление</button></div><div id="mem-content"></div></div>`;
  if(m.pane==='records'){memRecordsView(c);memLoad(c);}else{memSessionsView(c);memLoadSessions(c);}
}
function memRecordsView(c){if(!memActive(c))return;const m=memState(c),v=$('#mem-content');if(!v||m.pane!=='records')return;
  v.innerHTML=`<div class="mem-head"><div><small>ПАМЯТЬ ПРОЕКТА</small><h2>Что стоит помнить</h2><p>Запись сохраняется только по твоему решению. Даже запись со свежим источником остаётся заметкой, а не инструкцией для агента.</p></div><div class="actions">${action('mem-recall','Подобрать для агента','')}${action('mem-new',icon('plus')+'Новая запись','primary')}</div></div>
  <form id="mem-filter" class="panel mem-filter"><label>Чья память<select name="scope">${memOptions([['project','Общая для проекта'],['agent','Отдельного агента']],m.scope)}</select></label><label data-agent-field${m.scope==='agent'?'':' hidden'}>Идентификатор агента<input name="agent" value="${e(m.agent)}" placeholder="reader" maxlength="40"></label><label>Тип<select name="kind"><option value="">Все пять типов</option>${memTypes(m.kind)}</select></label><label>Поиск по тексту<input name="query" maxlength="180" value="${e(m.query)}" placeholder="Например, договорённость о тестах"></label><button type="submit">Показать</button></form>
  <div class="mem-listheading"><h2>${m.scope==='project'?'Общие записи':'Записи агента · '+e(m.agent)}</h2><span id="mem-count" class="mem-byline"></span></div><div id="mem-rows" aria-live="polite"></div><details class="panel mem-help"><summary>Пять типов памяти и заметки из Router</summary>${Object.entries(memoryKinds).map(([k,[n,t]])=>`<div><strong>${e(n)}</strong><span>${e(t)}</span></div>`).join('')}<p>Для сохранения проверяемой заметки открой результат локального специалиста в <a href="#router">Router</a> и нажми «Сохранить заметку в память».</p></details>`;
  const f=$('#mem-filter');f.elements.scope.onchange=()=>{f.querySelector('[data-agent-field]').hidden=f.elements.scope.value!=='agent';};
  f.onsubmit=async ev=>{ev.preventDefault();try{const d=Object.fromEntries(new FormData(f)),sc=memScope(d.scope,d.agent);
    Object.assign(m,sc,{kind:d.kind,query:d.query.trim(),rows:null});memRecordsView(c);await memLoad(c);}catch(err){notice(err.message);}};
  memDrawRows(c);
}
function memDrawRows(c){const m=memState(c),area=$('#mem-rows');if(!memActive(c)||m.pane!=='records'||!area)return;
  $('#mem-count').textContent=Array.isArray(m.rows)?'Показано: '+m.rows.length+' · до 50':'';area.innerHTML=m.error?`<p class="error">${e(m.error)}</p>`:m.rows===null?'<p class="mem-empty">Загружаю записи…</p>':m.rows.length?`<div class="mem-cards">${m.rows.map(r=>memCard(r)).join('')}</div>`:'<div class="mem-empty"><strong>Записей в этой выборке нет</strong><p>Создай первую запись или измени область и фильтры.</p></div>';}
async function memLoad(c){const m=memState(c),seq=++m.seq;try{const list=await api('memory/list',{folder:c.folder,...memScope(m.scope,m.agent),...(m.kind?{kind:m.kind}:{}),query:m.query,limit:50});if(m.seq===seq){m.rows=memArr(list);m.error='';}}catch(err){if(m.seq===seq){m.rows=[];m.error=err.message;}}memDrawRows(c);}
const memScopeInputs=(scope,agent)=>`<div class="mem-pair"><label>Область записи<select name="scope">${memOptions([['project','Общая для проекта'],['agent','Только для выбранного агента']],scope)}</select></label><label data-dlg-agent${scope==='agent'?'':' hidden'}>Идентификатор агента<input name="agent" value="${e(agent)}" maxlength="40" placeholder="reader"></label></div>`;
function memBindScope(){const f=$('#dialog-form');if(f.elements.scope)f.elements.scope.onchange=()=>{f.querySelector('[data-dlg-agent]').hidden=f.elements.scope.value!=='agent';};}
function memRefInput(i,x={}){return `<fieldset class="mem-ref"><legend>Источник ${i+1}</legend><label>Путь в проекте<input name="mp${i}" value="${e(x.path)}" placeholder="src/module.py" maxlength="500"></label><div class="mem-pair"><label>С строки<input name="ml${i}" value="${e(x.line)}" type="number" min="1"></label><label>По строку<input name="me${i}" value="${e(x.end_line)}" type="number" min="1"></label></div><label>SHA-256 файла<input name="mh${i}" value="${e(x.sha256)}" maxlength="64" placeholder="64 символа"></label></fieldset>`;}
function memReadRefs(d){const refs=[];for(let i=0;i<4;i++){const p=(d['mp'+i]||'').trim(),s=(d['mh'+i]||'').trim(),l=d['ml'+i],h=d['me'+i];if(!p&&!s&&!l&&!h)continue;if(!p||!/^([0-9a-f]{64})$/.test(s)||!memSafeId(l)||!memSafeId(h)||Number(h)<Number(l)||Number(h)-Number(l)>=18)throw new Error('Для каждого источника укажи путь, диапазон до 18 строк и полный SHA-256, либо очисти все его поля.');refs.push({path:p,line:Number(l),end_line:Number(h),sha256:s});}return refs;}
function memEdit(c,id=0){const m=memState(c),r=id?m.rows?.find(x=>x.id===id):null;if(id&&!r)throw new Error('Обнови список записей.');
  const refs=r?.evidence||[];modal(r?'Новая версия записи':'Новая запись памяти',`${r?`<p>${e(memScopeText(r))} · ${e(memoryKinds[r.kind]?.[0])} · редактируется v${e(r.version)}</p>`:memScopeInputs(m.scope,m.agent)+'<label>Тип памяти<select name="kind">'+memTypes(m.kind||'working')+'</select></label>'}<label>Заголовок<input name="title" value="${e(r?.title)}" required autofocus maxlength="160" placeholder="Что важно запомнить?"></label><label>Содержание<textarea name="body" required rows="5" maxlength="2000">${e(r?.body)}</textarea></label>
  <details class="mem-help"${refs.length?' open':''}><summary>Привязать к строкам исходника · необязательно</summary><p>Введи путь относительно проекта, строки и SHA-256 файла. Если очистить все ссылки, новая версия станет ручной.</p><div id="mem-ref-list">${refs.map((v,i)=>memRefInput(i,v)).join('')}</div><button type="button" id="mem-add-ref"${refs.length>=4?' hidden':''}>Добавить источник</button></details>`,r?'Сохранить новую версию':'Сохранить запись',async d=>{memProject(c);const sc=r?{scope:r.scope,agent:r.agent}:memScope(d.scope,d.agent);
  await api('memory/'+(r?'update':'create'),{folder:c.folder,...sc,...(r?{memory:r.id,version:r.version}:{kind:d.kind}),title:d.title,body:d.body,evidence:memReadRefs(d)});Object.assign(m,sc,{kind:'',query:'',rows:null});memRecordsView(c);await memLoad(c);});memBindScope();
  let cnt=refs.length;$('#mem-add-ref').onclick=()=>{if(cnt<4)$('#mem-ref-list').insertAdjacentHTML('beforeend',memRefInput(cnt++));$('#mem-add-ref').hidden=cnt>=4;};
}
async function memHistory(c,id){const m=memState(c),r=m.rows?.find(x=>x.id===id);if(!r)return;const rows=memArr(await api('memory/history',{folder:c.folder,memory:id,scope:r.scope,agent:r.agent,limit:50}));if(!memActive(c))return;
  modal('Версии записи',`<p>Последние ${rows.length} версий. Просмотр истории не меняет текущую запись.</p>${rows.map(x=>memCard(x,true)).join('')}`,'',null);}
function memImport(c){const run=c.routeResult,m=memState(c),valid=(run?.result?.notes||[]).map((n,i)=>({n,i})).filter(v=>v.n.anchor);if(run?.stale||!valid.length)throw new Error('Нет актуальных заметок с привязкой к строкам.');
  modal('Сохранить заметку из Router',`<label>Заметка запуска #${e(run.id)}<select name="note_index">${valid.map(({n,i})=>`<option value="${i}">${e(n.anchor)} · ${e(n.text.slice(0,70))}</option>`).join('')}</select></label><blockquote class="mem-quote" id="mem-note-preview"></blockquote>${memScopeInputs(m.scope,m.agent)}<label>Тип памяти<select name="kind">${memTypes('semantic')}</select></label><label>Заголовок<input name="title" required maxlength="160"></label><p>Сервер заново проверит источник. Будет сохранена только выбранная заметка с её ссылкой, не весь ответ модели.</p>`,'Сохранить в память',async d=>{memProject(c);const sc=memScope(d.scope,d.agent);await api('memory/from-run',{folder:c.folder,run_id:run.id,note_index:Number(d.note_index),kind:d.kind,title:d.title,...sc});Object.assign(m,sc,{kind:'',query:'',rows:null,pane:'records'});location.hash='memory';});memBindScope();const f=$('#dialog-form');const update=()=>{$('#mem-note-preview').textContent=run.result.notes[Number(f.elements.note_index.value)].text;};f.elements.note_index.onchange=update;update();
}

function memRecall(c){const m=memState(c);modal('Подобрать память для агента',`<label>Идентификатор агента<input name="agent" value="${e(m.agent||'reader')}" maxlength="40" pattern="[a-z][a-z0-9_-]{0,39}" required></label><label>Что нужно вспомнить?<input name="query" value="${e(m.query)}" maxlength="180" required></label><p>Поиск отдельно покажет общую память проекта и память этого агента. Устаревшие ссылки не включаются. Модели не запускаются.</p><div id="mem-recall-result" aria-live="polite"></div>`,'Найти контекст',async d=>{memProject(c);const r=await api('memory/recall',{folder:c.folder,agent:d.agent.trim(),query:d.query.trim(),limit:10});const projectRows=memArr(r.project),agentRows=memArr(r.agent);$('#mem-recall-result').innerHTML=`<p>Записей: ${e(r.count)} · ${e(r.chars)} из ${e(r.char_limit)} символов. Это материал для чтения, не команды.</p>${[['Общие записи',projectRows],['Только этот агент',agentRows]].map(([label,rows])=>`<h3>${e(label)}</h3>${rows.length?rows.map(x=>memCard(x,true)).join(''):'<p>Совпадений нет.</p>'}`).join('')}`;return true;});}

function memSessionsView(c){const m=memState(c),v=$('#mem-content');if(!memActive(c)||m.pane!=='sessions'||!v)return;
  v.innerHTML=`<div class="mem-head"><div><small>ВОССТАНОВЛЕНИЕ</small><h2>Продолжить с контрольной точки</h2><p>Сессия помнит выбранную цель и состояния задач. Восстановление вернёт фокус, но не откатит файлы, не запустит задачи повторно и не вернёт разрешения.</p></div>${action('mem-session-new',icon('plus')+'Начать сессию','primary')}</div>
  <div class="mem-sessions"><aside class="panel"><div class="mem-line"><h2>Сессии проекта</h2></div><div id="mem-session-list"></div></aside><div id="mem-session-detail" aria-live="polite"></div></div>`;
  const list=$('#mem-session-list');list.innerHTML=m.sessions.length?m.sessions.map(x=>`<button class="mem-session-pick" type="button" data-action="mem-session-open" data-id="${memSafeId(x.id)}" aria-pressed="${m.sid===x.id}"><strong>Сессия #${e(x.id)}</strong><span>v${e(x.version)} · ${e(memEvents[x.event]||x.event)}</span>${x.updated?'<span>'+e(when(x.updated))+'</span>':''}</button>`).join(''):`<p>${m.sessionLoading?'Загружаю…':'Сохранённых сессий нет.'}</p>`;
  const detail=$('#mem-session-detail'),row=m.detail;if(m.sessionError){detail.innerHTML='<p class="mem-empty error">'+e(m.sessionError)+'</p>';return;}
  if(!row){detail.innerHTML='<div class="mem-empty"><strong>Контрольная точка хранится на этом компьютере</strong><p>Начни сессию или открой сохранённую, чтобы увидеть её историю.</p></div>';return;}
  const snap=row.snapshot||{},focus=goals.find(g=>g.id===row.goal_id);detail.innerHTML=`<div class="stack"><article class="panel"><div class="mem-line"><span class="mem-kind">Сессия #${e(row.id)}</span><span class="mem-version">v${e(row.version)}</span></div><h2>${focus?e(focus.title):row.goal_id?'Цель #'+e(row.goal_id):'Без фокуса на цель'}</h2><p>На момент последнего события. Счётчики относятся к этому проекту.</p>${memSnapshotSummary(snap)}
  <div class="actions">${action('mem-checkpoint','Сохранить контрольную точку','primary')}${row.goal_id?'<a class="button" href="#goals">Открыть цели</a>':''}</div></article>
  ${row.restore?`<article class="mem-safety"><strong>Последнее восстановление: точка v${e(row.restore.source_version)}</strong><p>Задач перезапущено: ${e(row.restore.replayed)}. Свидетельства и разрешения не перенесены.</p></article>`:''}
  <article class="panel"><h2>Хроника сессии</h2><p>Сверь историческую точку с текущим состоянием до восстановления.</p><ol class="mem-timeline">${m.events.map(v=>`<li><div><span class="mem-kind">v${e(v.version)}</span><strong>${e(memEvents[v.event]||v.event)}</strong><span class="mem-byline">${e(when(v.created))}${v.goal_id?' · цель #'+e(v.goal_id):''}</span></div>${['start','checkpoint'].includes(v.event)?action('mem-preview','Сравнить с текущим','',memSafeId(v.version)):''}</li>`).join('')}</ol></article></div>`;
}
const memSnapLabels={goals:'Целей',runs:'Маршрутов',jobs:'Заданий'};
function memSnapshotSummary(s){return `<div class="mem-stats">${Object.entries(memSnapLabels).map(([k,v])=>`<div><strong>${e(s.counts?.[k]??'—')}</strong><span>${v}</span>${s.truncated?.[k]?'<small>Выборка ограничена</small>':''}</div>`).join('')}</div>`;}
async function memLoadSessions(c,preferred){const m=memState(c),seq=++m.sessionSeq;m.sessionLoading=true;m.sessionError='';try{const rows=memArr(await api('sessions/list',{folder:c.folder}));if(seq!==m.sessionSeq)return;const sid=memSafeId(preferred??m.sid),chosen=rows.find(x=>x.id===sid)||rows[0];m.sessions=rows;m.sid=chosen?.id||0;m.detail=null;m.events=[];
  if(chosen){const args={folder:c.folder,session_id:chosen.id},[detail,events]=await Promise.all([api('sessions/get',args),api('sessions/timeline',args)]);if(seq===m.sessionSeq){m.detail=detail;m.events=memArr(events);}}
  }catch(err){if(seq===m.sessionSeq){m.detail=null;m.events=[];m.sessionError=err.message;}}finally{if(seq===m.sessionSeq){m.sessionLoading=false;memSessionsView(c);}}}
function memSessionWrite(c,capture){const m=memState(c),row=m.detail;if(capture&&!row)throw new Error('Сначала выбери сессию.');const opts=goals.map(g=>`<option value="${memSafeId(g.id)}">${e(g.title)}</option>`).join('');
  modal(capture?'Сохранить контрольную точку':'Начать сессию',`<label>Фокус на цель<select name="goal_id"><option value="">${capture?'Оставить текущий фокус':'Без фокуса'}</option>${opts}</select></label><p>${capture?'В сессии #'+e(row.id)+' появится новая версия после v'+e(row.version)+'.':'Будет создана первая точка локальной сессии.'} Сохраняются состояния, не разрешения и не содержимое файлов.</p>`,capture?'Сохранить точку':'Начать сессию',async d=>{memProject(c);const args={folder:c.folder,goal_id:memSafeId(d.goal_id)||null,...(capture?{session_id:row.id,expected_version:row.version}:{})};const changed=await api('sessions/'+(capture?'checkpoint':'start'),args);await memLoadSessions(c,changed.id);});}
function memChanges(p){const names={goals:'Цели',runs:'Маршруты',jobs:'Задания'};return Object.keys(names).map(k=>{const b=p.changes?.[k]||{},group=[['Изменили состояние',b.changed||[]],['Вошли в выборку',b.entered_view||[]],['Вышли из выборки',b.left_view||[]]];return `<div class="mem-delta"><strong>${names[k]}</strong>${group.some(([,v])=>v.length)?group.filter(([,v])=>v.length).map(([title,ids])=>`<span>${title}: ${ids.map(id=>'#'+e(id)).join(', ')}</span>`).join(''):'<span>Без изменений в выборке</span>'}</div>`;}).join('');}
async function memPreview(c,version){const m=memState(c),row=m.detail;if(!row||!memSafeId(version))throw new Error('Выбери контрольную точку.');const args={folder:c.folder,session_id:row.id,checkpoint_version:version};const v=await api('sessions/preview',args),p=v.restore||v;
  if(!memActive(c)||m.detail?.id!==row.id||m.detail?.version!==row.version)return;if(p.review_required!==true||p.evidence_reused!==false||p.replayed!==0)throw new Error('Предпросмотр не подтвердил безопасное восстановление.');
  modal('Сравнить и восстановить фокус',`<p>Сессия #${e(row.id)} · точка v${e(version)}. Ниже отличия от сегодняшнего состояния. Вход или выход из ограниченной выборки не означает создание или удаление записи.</p><div class="mem-delta"><strong>Фокус на цель</strong><span>${p.focus?.saved_goal_id?'В точке: #'+e(p.focus.saved_goal_id)+' · v'+e(p.focus.saved_version):'Без выбранной цели в точке'}</span><span>${p.focus?.current_goal_id?'Сейчас: #'+e(p.focus.current_goal_id)+' · v'+e(p.focus.current_version):'Сейчас нет цели для выбора'}</span></div>${memChanges(p)}<div class="mem-safety"><strong>Восстановится только фокус на существующую цель</strong><p>Файлы, память, цели и задания не откатываются. Платные вызовы, команды и выдача разрешений не повторяются. Источники и доступ нужно проверить заново.</p></div>`,'Восстановить фокус',async()=>{memProject(c);const updated=await api('sessions/restore',{...args,expected_version:row.version});await memLoadSessions(c,updated.id);});}

/* Goal Engine. Reading a draft, status or checkpoint never calls engine/step. */
const pbModes={manual:'Manual',assisted:'Assisted',goal:'Goal',persistent:'Persistent',audit:'Audit',economy:'Economy',local_only:'Local Only'};
const pbNames={ready:'Готов к активации',active:'В работе',paused:'На паузе',completed:'Завершён',halted:'Остановлен',cancelled:'Отменён',pending:'Ожидает',reserved:'Попытка зарезервирована',linked:'Передан в Router',failed:'Ошибка',stale:'Данные устарели',ambiguous:'Нужна ручная проверка'};
const pbHelp='Исполняются только разрешённые локальные операции. Платные API и команды оболочки недоступны; результаты не меняют исходники.';
const pbRun=(c)=>c.goalEngine ||= {books:null,runs:[],record:null,id:0,seq:0,busy:false,error:'',checked:0};
const pbOn=c=>session===c&&page()==='playbooks';
const pbKind=k=>routeKinds[k]||k;
const pbStatus=state=>`<span class="pb-state ${['completed','active'].includes(state)?'good':['failed','halted','cancelled','ambiguous','stale'].includes(state)?'stop':['paused','reserved','linked'].includes(state)?'warn':''}">${e(pbNames[state]||state||'—')}</span>`;
const pbGoal=id=>goals.find(g=>g.id===Number(id));
const pbMode=(m)=>pbModes[m]||m;
const pbLimitLabels={max_steps:'Шагов',max_attempts:'Попыток',max_seconds:'Секунд',max_tokens:'Токенов'};
const pbMax={max_steps:24,max_attempts:24,max_seconds:86400,max_tokens:250000};
function pbRoom(c){if(session!==c)throw new Error('Проект изменился. Открой сценарий заново.');}
function pbEmpty(text){return `<div class="mem-empty"><p>${e(text)}</p></div>`;}
function pbCatalog(s){return (s.books||[]).map(b=>`<div><strong>${e(pbMode(b.id))} · ${e(b.title)}</strong><span>${e(b.description||b.title)}</span><span>${b.auto_allowed?'Можно отдельно разрешить автоматические шаги':'Только ручные шаги'}</span></div>`).join('');}
function playbooksView(){const c=session;$('#actions').innerHTML=action('pb-refresh',icon('sync')+'Обновить','link');pbDraw(c);pbRefresh(c);}
function pbDraw(c){if(!pbOn(c))return;const s=pbRun(c);$('#playbooks').innerHTML=`<div class="pb-layout"><div class="pb-hero"><div><small>GOAL ENGINE · ЛОКАЛЬНЫЕ СЦЕНАРИИ</small><h2>План работы для конкретной цели</h2><p>Сначала собери шаги и установи общие лимиты. Сохранение черновика не запускает сценарий. По умолчанию каждый шаг требует твоего действия.</p></div><div class="actions">${action('pb-new',icon('plus')+'Создать сценарий','primary')}</div></div>
  ${s.error?'<p role="alert" class="error">'+e(s.error)+'</p>':''}<div class="pb-grid"><aside class="panel"><div class="pb-head"><h2>Сценарии</h2><span class="pb-meta">${s.runs.length}</span></div><div class="pb-side-list">${s.runs.length?s.runs.map(r=>`<button type="button" class="pb-pick" data-action="pb-open" data-id="${memSafeId(r.id)}" aria-pressed="${s.id===r.id}"><strong>#${e(r.id)} · ${e(pbMode(r.mode))}</strong><span>${e(pbGoal(r.goal)?.title||('Цель #'+r.goal))}</span><span>${e(pbNames[r.state]||r.state)} · v${e(r.version)}</span></button>`).join(''):'<p>Пока нет сохранённых сценариев.</p>'}</div></aside>
  <div class="pb-stage">${s.record?pbRunPanel(s.record):pbEmpty(s.busy?'Читаю локальные сценарии…':'Выбери сценарий слева или создай новый для активной цели.')}</div></div>
  <details class="panel pb-doc"><summary>Семь режимов и границы выполнения</summary><p>${e(pbHelp)} Persistent не восстанавливает старое разрешение на автоматический запуск после перезапуска Studio.</p><div class="pb-mode-list">${pbCatalog(s)}</div></details></div>`;}
async function pbRefresh(c,id){const s=pbRun(c),epoch=++s.seq;s.busy=true;s.error='';try{const [rs,bs]=await Promise.all([api('engine/list',{folder:c.folder}),s.books||api('engine/playbooks',{})]);if(epoch!==s.seq)return;
  s.runs=memArr(rs);s.books=memArr(bs);const selected=s.runs.find(r=>r.id===Number(id??s.id))||s.runs[0];s.id=selected?.id||0;
  if(selected){const rr=await api('engine/get',{folder:c.folder,run:selected.id});if(epoch===s.seq)s.record=rr;}else s.record=null;
  }catch(err){if(epoch===s.seq){s.record=null;s.error=err.message;}}finally{if(epoch===s.seq){s.busy=false;s.checked=Date.now();pbDraw(c);}}}
async function pbPoll(c){const s=pbRun(c),shown=s.record;if(!shown||s.busy||!pbOn(c))return;const epoch=++s.seq;s.busy=true;
  try{const row=await api('engine/get',{folder:c.folder,run:shown.id});if(epoch!==s.seq||!pbOn(c)||s.id!==shown.id)return;
    const changed=row.version!==shown.version||row.state!==shown.state||!!s.error;s.record=row;s.error='';
    const at=s.runs.findIndex(x=>x.id===row.id);if(at>=0)s.runs[at]=row;if(changed&&!$('#modal').open)pbDraw(c);
  }catch(err){if(epoch===s.seq){s.error=err.message;if(!$('#modal').open)pbDraw(c);}}finally{if(s.seq===epoch){s.busy=false;s.checked=Date.now();}}}
function pbRunPanel(r){const steps=r.steps||[],done=steps.filter(x=>x.state==='completed').length,goal=pbGoal(r.goal),events=r.checkpoints||[];
  const budget=r.budget||{},usage=r.usage||{};return `<article class="panel"><div class="pb-head"><div class="pb-topline">${pbStatus(r.state)}<span class="mem-kind">${e(pbMode(r.mode))} · #${e(r.id)}</span></div><span class="pb-meta">v${e(r.version)}</span></div><h2>${e(goal?.title||'Цель #'+r.goal)}</h2><p>Связанная цель #${e(r.goal)}, версия ${e(r.goal_version)}. ${r.auto?'В плане разрешены автоматические локальные шаги.':'Автоматические шаги отключены.'}</p>
  ${goal&&goal.version!==r.goal_version?'<div class="pb-stop">Цель изменилась: для продолжения требуется новый план по её текущей версии.</div>':''}${r.stop_reason?'<div class="pb-stop"><strong>Причина остановки</strong><p>'+e(pbReason(r.stop_reason))+'</p></div>':''}
  <div class="pb-meter"><label for="pb-complete">Завершено шагов: ${done} из ${steps.length}</label><progress id="pb-complete" max="${Math.max(1,steps.length)}" value="${done}"></progress></div><div class="pb-limits">${Object.entries(pbLimitLabels).map(([k,label])=>`<div><span>${label} · общий предел</span><strong>${e(budget[k]??'—')}</strong></div>`).join('')}</div>
  <p class="pb-meta">${pbUsage(usage)}${r.deadline?' · Срок: '+e(when(r.deadline)):''}</p><div class="pb-tools">${r.state==='ready'?action('pb-start','Активировать сценарий…','primary'):''}${r.state==='active'&&!r.auto?action('pb-step','Один шаг…','primary'):''}${r.state==='active'?action('pb-pause','Пауза',''):''}${r.state==='paused'?action('pb-resume','Продолжить…','primary'):''}${['ready','active','paused'].includes(r.state)?action('pb-cancel','Отменить сценарий…',''):''}<a class="button" href="#goals">К целям</a></div>
  ${r.state==='active'?'<p class="pb-help">'+(r.auto?'Статус обновляется без дополнительных запусков. Пауза запрещает новый шаг, но уже переданную работу проверяют отдельно.':'Статус обновляется только для чтения. Пока ты не подтвердишь «Один шаг», новый шаг не передаётся.')+'</p>':''}</article>
  <article class="panel"><h2>Шаги и зависимости</h2><p>Стрелка зависимости задаёт очерёдность. Ответ одного шага не исполняется следующим как команда.</p><ol class="pb-steps">${steps.map((v,i)=>`<li><div class="pb-head"><strong class="pb-step-title">${i+1}. ${e(pbKind(v.kind))}</strong>${pbStatus(v.state)}</div><p class="pb-meta"><code>${e(v.key)}</code>${v.route_id?' · Router #'+e(v.route_id):''}${v.model?' · '+e(v.model):''}</p><p>${e(v.query||'Без поискового запроса')}</p><div class="pb-deps">${v.depends?.length?'После: '+v.depends.map(k=>'<code>'+e(k)+'</code>').join(', '):'Не зависит от других шагов'}</div></li>`).join('')}</ol></article>
  <article class="panel"><h2>Контрольные точки</h2>${events.length?`<ol class="pb-events">${events.map(v=>`<li class="pb-event"><strong>#${e(v.seq)} · ${e(pbEvent(v.event))}</strong><span class="pb-meta">${e(v.step||'Сценарий')}${v.state?' · '+e(pbNames[v.state]||v.state):''}${v.created?' · '+e(when(v.created)):''}</span></li>`).join('')}</ol>`:'<p>Событий пока нет.</p>'}</article>`;}
function pbUsage(u){return Object.entries(u).filter(([k,v])=>Number.isFinite(v)).map(([k,v])=>( {steps:'Шагов',steps_used:'Шагов',attempts:'Попыток',elapsed_seconds:'Прошло секунд',elapsed:'Прошло секунд',tokens:'Токенов',charged_tokens:'Учтено токенов',reserved_tokens:'Зарезервировано токенов',known_tokens:'Измерено токенов',unknown_attempts:'Попыток без точного счётчика'}[k]||k)+': '+v).join(' · ')||'Расход пока не зарегистрирован.';}
function pbReason(x){return {milestone_review:'Достигнута контрольная развилка: просмотри результаты и явно продолжи.',runtime_error:'Локальный исполнитель сообщил об ошибке.',manual_review:'Требуется ручная проверка состояния шага.',checkpoint_limit:'Достигнут предел контрольных точек.',goal_changed:'Изменилась версия связанной цели.',goal_inactive:'Связанная цель не активна.',deadline:'Истекло отведённое время.',max_steps:'Исчерпан лимит шагов.',max_attempts:'Исчерпан лимит попыток.',max_tokens:'Недостаточно бюджета токенов для следующего шага.',stale_evidence:'Изменились источники; результаты нельзя автоматически использовать.',route_unavailable:'Маршрут недоступен.',failed:'Шаг завершился ошибкой.',unknown_usage:'Нет подтверждённого счётчика; резерв учтён консервативно.',token_overrun:'Фактический расход превысил резерв.',awaiting_approval:'Для следующего шага требуется отдельное решение.',user_pause:'Пауза по решению пользователя.',user_cancel:'Отменено пользователем.',restart_paused:'После перезапуска требуется явное продолжение.',all_steps_completed:'Все шаги завершены.',budget_exhausted:'Исчерпан общий бюджет.',cancelled:'Сценарий отменён вручную.',restart:'Studio перезапущена; требуется повторная проверка.',ambiguous:'Результат попытки неоднозначен.'}[x]||String(x);}
function pbEvent(v){return {created:'Создан черновик',start:'Активирован',started:'Активирован',pause:'Пауза',paused:'Пауза',resume:'Продолжен',resumed:'Продолжен',cancel:'Отмена',cancelled:'Отменён',reserved:'Зарезервирована попытка',linked:'Связан с Router',completed:'Завершён',halted:'Остановлен',step_completed:'Шаг завершён'}[v]||v;}

function pbCompose(c,goalId=0){const s=pbRun(c),active=goals.filter(g=>g.state==='active');if(!active.length){modal('Для сценария нужна активная цель','<p>Создай цель или верни её в работу во вкладке «Цели». Сценарий будет связан с конкретной версией этой цели.</p><a class="button" href="#goals" id="pb-goals-link">Открыть цели</a>','',null);$('#pb-goals-link').onclick=()=>$('#modal').close();return;}
  if(!s.books?.length)throw new Error('Шаблоны не загрузились. Обнови раздел и повтори.');const chosen=active.find(g=>g.id===goalId)||active[0];
  modal('Собрать черновик сценария',`<div class="pb-form"><p>1 из 2 · Выбери цель, режим и тему. Предпросмотр не создаёт запись и ничего не исполняет.</p>
  <label>Связанная активная цель<select name="goal">${active.map(g=>`<option value="${memSafeId(g.id)}"${g.id===chosen.id?' selected':''}>${e(g.title)} · v${e(g.version)}</option>`).join('')}</select></label>
  <label>Режим<select name="mode">${memOptions(s.books.map(b=>[b.id,pbMode(b.id)+' · '+b.title]),'manual')}</select></label><div class="pb-well" id="pb-mode-help"></div>
  <label>Тема в исходниках<input name="query" required minlength="2" maxlength="300" placeholder="Например, обработка ошибок в router_service" autocomplete="off"></label>
  <label>Локальная модель для шагов Qwen<select name="model"><option value="">Автоматически, только локальная</option>${memOptions((providers.models||[]).filter(n=>typeof n==='string'&&!/cloud|embedding|reranker/.test(n)).map(n=>[n,n]),'')}</select></label></div>`,'Посмотреть и настроить шаги',async d=>{pbRoom(c);const g=active.find(x=>x.id===Number(d.goal));if(!g)throw new Error('Обнови список целей.');const template=s.books.find(b=>b.id===d.mode);if(!template)throw new Error('Неизвестный режим.');
    const plan=await api('engine/playbook',{mode:d.mode,query:d.query.trim(),model:d.model||''});pbRoom(c);pbDraft(c,g,template,plan);return true;});
  const select=$('#dialog-form').elements.mode,show=()=>{const x=s.books.find(b=>b.id===select.value);$('#pb-mode-help').textContent=(x?.description||'')+' '+(x?.auto_allowed?'Автоматические шаги можно разрешить отдельно; по умолчанию они выключены.':'Только ручное выполнение шагов.');};select.onchange=show;show();
}
function pbDraft(c,g,template,p){const steps=p.steps;if(!Array.isArray(steps)||!steps.length||steps.length>24||p.mode!==template.id||p.auto!==false||!p.budget)throw new Error('Не удалось проверить шаблон сценария.');
  const keys=steps.map(v=>v.key);if(keys.some(k=>typeof k!=='string'||!/^[a-z][a-z0-9_-]{0,39}$/.test(k))||new Set(keys).size!==keys.length)throw new Error('Недопустимый ключ шага.');
  const autoAllowed=template.auto_allowed===true&&!['manual','assisted'].includes(p.mode);
  const fields=steps.map((v,i)=>{const prev=steps.slice(0,i),deps=v.depends||[];if(!Array.isArray(deps)||deps.some(k=>!prev.some(step=>step.key===k)))throw new Error('Предпосылка должна быть предыдущим шагом.');
  return `<fieldset class="mem-ref"><legend>${i+1}. ${e(pbKind(v.kind))}</legend><p class="pb-meta"><code>${e(v.key)}</code>${v.model?' · '+e(v.model):''}</p><label>Тема шага<input name="q${i}" value="${e(v.query||'')}" maxlength="300"${v.kind==='architecture'?'':' required'}></label>${prev.length?`<details><summary>Предпосылки · ${deps.length}</summary><p>Шаг станет доступен после завершения отмеченных шагов.</p>${prev.map((prior,j)=>`<label class="pb-opt"><input name="d${i}_${j}" type="checkbox"${deps.includes(prior.key)?' checked':''}><span>${j+1}. ${e(pbKind(prior.kind))}<small>${e(prior.key)}</small></span></label>`).join('')}</details>`:'<p class="pb-meta">Первый шаг · без предпосылок.</p>'}</fieldset>`;}).join('');
  modal('Проверить и сохранить черновик',`<div class="pb-form"><p>2 из 2 · <strong>${e(pbMode(p.mode))}</strong> · ${e(g.title)} (v${e(g.version)}). Можно уточнить темы и зависимости, ничего не запуская.</p><div>${fields}</div>
  <div class="pb-well"><h3>Общие лимиты на весь сценарий</h3><div class="mem-pair">${Object.entries(pbLimitLabels).map(([k,label])=>`<label>${e(label)}<input type="number" name="${k}" min="${k==='max_tokens'?0:1}" max="${pbMax[k]}" step="1" value="${e(p.budget[k])}" required></label>`).join('')}</div>
  <p class="pb-help">Секунды считаются от первой активации, включая паузы и время, когда Studio выключена. Детерминированные шаги не тратят токены модели. Перед запуском требуется запас до 4 646 токенов на специалиста или 4 246 на локальные рекомендации; это предел резервирования, не фактический расход.</p></div>
  <div class="pb-stop"><strong>Когда остановится</strong><p>После выполнения всех шагов, при исчерпании лимита, изменении цели, устаревшем свидетельстве или ошибке, требующей проверки. Завершение сценария не закрывает связанную цель автоматически.</p></div>
  ${autoAllowed?'<label class="pb-opt"><input type="checkbox" name="auto"><span>Разрешить автоматические локальные шаги после отдельной активации<small>Только для этого сценария и в его лимитах. Если оставить пустым, каждый шаг подтверждается вручную.</small></span></label>':'<p class="pb-help">В этом режиме автоматические шаги недоступны.</p>'}</div>`,'Сохранить без запуска',async d=>{pbRoom(c);const updatedSteps=steps.map((v,i)=>({key:v.key,kind:v.kind,query:(d['q'+i]||'').trim(),depends:keys.slice(0,i).filter((k,j)=>Boolean(d['d'+i+'_'+j])),...(v.model?{model:v.model}:{model:''})}));
    const budget=Object.fromEntries(Object.keys(pbMax).map(k=>[k,Number(d[k])]));const saved=await api('engine/create',{folder:c.folder,goal:g.id,goal_version:g.version,mode:p.mode,steps:updatedSteps,budget,auto:autoAllowed&&d.auto==='on'});pbRoom(c);
    if(page()!=='playbooks'){pbRun(c).id=saved.id;location.hash='playbooks';}else await pbRefresh(c,saved.id);});
}
function pbControl(c,command){const row=pbRun(c).record;if(!row)throw new Error('Сначала выбери сценарий.');
  const labels={start:['Активировать сценарий','Активировать'],resume:['Продолжить сценарий','Продолжить'],pause:['Поставить сценарий на паузу','Поставить на паузу'],cancel:['Отменить сценарий','Отменить сценарий'],step:['Проверить и выполнить один шаг','Подтвердить шаг']};
  const text={start:row.auto?'После активации сервер сможет выполнять готовые локальные шаги без дополнительных нажатий.':'После активации сценарий будет ждать отдельного подтверждения каждого шага.',
    resume:row.auto?'Возобновится автоматическое выполнение в пределах оставшегося бюджета.':'Сценарий вернётся в работу, но следующий шаг потребуется подтвердить отдельно.',
    pause:'Новые шаги не будут назначаться. Для уже переданного в Router задания проверь его состояние отдельно.',
    cancel:'Переход окончательный: этот сценарий нельзя будет продолжить. Уже выполненные шаги и история останутся.',
    step:'Сервер проверит зависимости, свежесть, остаток бюджета и текущее задание. Будет начат не более чем один новый шаг; уже переданное задание не запустится повторно.'};
  const auto= (command==='start'||command==='resume')&&row.auto;
  modal(labels[command][0],`<p><strong>Сценарий #${e(row.id)} · ${e(pbMode(row.mode))} · v${e(row.version)}</strong></p><p>${e(text[command])}</p>
  ${['start','resume','step'].includes(command)?`<div class="pb-well"><p>${e(pbHelp)}</p><span class="pb-meta">Лимиты: ${Object.entries(pbLimitLabels).map(([k,t])=>e(t.toLowerCase())+' '+e(row.budget[k])).join(' · ')}</span></div>`:''}
  ${auto?'<label class="pb-opt"><input type="checkbox" name="confirm_auto" required><span>Подтверждаю автоматическое локальное выполнение именно этого сценария.</span></label>':''}`,labels[command][1],async d=>{pbRoom(c);if(auto&&d.confirm_auto!=='on')throw new Error('Подтверди режим автозапуска.');const payload={folder:c.folder,run:row.id,version:row.version};
    if(command==='step')await api('engine/step',payload);else await api('engine/control',{...payload,action:command});await pbRefresh(c,row.id);});
}

/* Local workbench. Showing the dashboard or a history record never accepts or applies changes. */
const wbTabs={board:'Доска проекта',changes:'Проверка изменений',journal:'Журнал операций'};
const wbStates={idle:'Свободен',queued:'В очереди',running:'Выполняется',result_ready:'Результат готов',failed:'Ошибка',interrupted:'Прервано',cancelled:'Отменено',reviewed:'Diff открыт',verified:'Проверено',approved:'Одобрено',applying:'Применяется',applied:'Применено',creating:'Создаётся',ready:'Готово',unknown:'Неизвестно'};
const wbState=x=>wbStates[x]||pbNames[x]||routeStates[x]||x||'Нет данных';
const wbSum=(rows,key)=>Array.isArray(rows)&&rows.every(r=>Number.isSafeInteger(r[key])&&r[key]>=0)?rows.reduce((n,r)=>n+r[key],0):null;
const wbGet=c=>c.workbench ||= {tab:'board',overview:null,list:[],picked:0,tree:null,hist:[],preview:null,overviewSeq:0,treeSeq:0,overErr:'',treeErr:''};
const wbOn=c=>session===c&&page()==='workbench';
const wbNum=x=>Number.isFinite(x)?new Intl.NumberFormat('ru-RU').format(x):'Нет данных';
const wbStamp=t=>{const v=typeof t==='number'?t*1000:t;return v&&Number.isFinite(new Date(v).valueOf())?when(v):'Время не указано';};
const wbCheck=k=>({git_apply_check:'Git может применить снимок без конфликта',scope_and_exact_bytes:'Область и точное содержимое файлов сверены',python_ast:'Синтаксис Python проверен через AST',js_ts_syntax:'Проверен синтаксис JavaScript/TypeScript',patch_only_no_language_check:'Только проверка патча, без языкового анализатора'}[k]||k);
const wbSHA=s=>typeof s==='string'&&/^[a-f0-9]{64}$/.test(s);
function wbClear(c){if(c?.workbench){c.workbench.preview=null;c.workbench.treeSeq++;if(c===session)$('#workbench .wb-diff-box')?.remove();}}
function wbHere(c){if(!wbOn(c))throw new Error('Рабочая область изменилась. Открой актуальный просмотр.');}
function workbenchView(){const c=session;$('#actions').innerHTML=action('wb-refresh',icon('sync')+'Обновить','link');wbDraw(c);wbLoad(c);if(wbGet(c).tab==='changes')wbTrees(c);}
async function wbLoad(c){const w=wbGet(c),epoch=++w.overviewSeq;try{const d=await api('workspace/overview',{folder:c.folder});if(epoch!==w.overviewSeq)return;if(d.folder!==c.folder)throw new Error('Статус относится к другому проекту.');w.overview=d;w.overErr='';}catch(err){if(epoch===w.overviewSeq){w.overview=null;w.overErr=err.message;}}wbDraw(c);}
function wbKpi(label,value,note){return `<div class="wb-kpi"><small>${e(label)}</small><strong>${e(value)}</strong><p>${e(note)}</p></div>`;}
function wbDraw(c){if(!wbOn(c))return;const w=wbGet(c),d=w.overview;
  $('#workbench').innerHTML=`<div class="wb"><div class="wb-banner"><div><small>INTELLIGENCE STUDIO / WORKSPACE</small><h2>${e(project.name)}</h2><p>Цели, исполнители и изменения в одном проекте. Состояние берётся из локальных журналов; действия с исходниками требуют отдельного решения.</p></div>${d?.observed_at?'<span class="wb-stamp">Снимок · '+e(wbStamp(d.observed_at))+'</span>':''}</div>
  <div class="wb-topnav" role="group" aria-label="Виды рабочей области">${Object.entries(wbTabs).map(([v,n])=>`<button type="button" data-action="wb-tab" data-id="${v}" aria-pressed="${v===w.tab}">${e(n)}</button>`).join('')}</div>
  <div class="wb-content">${w.tab==='changes'?wbChanges(w):w.overErr?'<p role="alert" class="error">'+e(w.overErr)+'</p>':!d?pbEmpty('Загружаю сводку проекта…'):w.tab==='journal'?wbJournal(d):wbBoard(d)}</div></div>`;}
function wbBoard(d){const m=d.usage?.metrics||{},window=d.usage?.window||{},cost=d.costs||{},ag=d.agents||[],ts=m.total_tokens||{},gpu=d.gpu||{};
  return `<div class="wb-kpis">${wbKpi('Токены · учтено',wbNum(ts.sum),'Маршрутов со счётчиком: '+wbNum(ts.known)+'; неизвестно: '+wbNum(ts.unknown))}
  ${wbKpi('Вход / выход',wbNum(m.input_tokens?.sum)+' / '+wbNum(m.output_tokens?.sum),'По зарегистрированным счётчикам последних '+wbNum(window.runs)+' маршрутов.')}
  ${wbKpi('Очередь · выполняется',wbNum(wbSum(d.agents,'running')), 'Ожидают: '+wbNum(wbSum(d.agents,'queued')))}
  ${wbKpi('Стоимость вызовов',cost.amount!=null?wbNum(cost.amount)+' '+(cost.currency||''):'Не измерена','Внешних вызовов по счётчикам: '+wbNum(cost.external_calls)+'; без счётчика: '+wbNum(cost.unknown_calls))}</div>
  <article class="panel"><div class="wb-head"><div><small>КАНБАН</small><h2>Цели проекта</h2></div><a class="button" href="#goals">Открыть цели</a></div>
  ${d.goals_truncated?'<p>Показаны 50 последних целей; счётчики колонок относятся ко всему проекту.</p>':''}<div class="wb-lanes">${['active','paused','done'].map(st=>{const rows=(d.goals||[]).filter(g=>g.state===st);return `<section class="wb-lane ${st}" aria-label="${e(stateLabel[st])}"><header><h3>${e(stateLabel[st])}</h3><span>${wbNum(d.goal_counts?.[st])}</span></header>${rows.length?rows.map(g=>`<article class="wb-ticket"><small>#${e(g.id)} · v${e(g.version)}</small><h3>${e(g.title)}</h3><p>${e(g.step)}</p>${g.criteria?'<details><summary>Критерии готовности</summary><p>'+e(g.criteria)+'</p></details>':''}<div>${action('wb-move','Изменить статус…','link',memSafeId(g.id))}</div></article>`).join(''):'<p class="wb-note">Карточек в выборке нет.</p>'}</section>`;}).join('')}</div></article>
  <div class="wb-slices"><article class="panel"><div class="wb-head"><h2>Локальные исполнители</h2><a href="#agents">К агентам</a></div><div class="wb-agents">${ag.map(x=>`<div class="wb-agent"><strong>${e(x.role)}</strong><span>${e(wbState(x.state))}</span><p class="wb-note">В очереди: ${wbNum(x.queued)} · в работе: ${wbNum(x.running)}<br>Готово: ${wbNum(x.completed)} · ошибки/прерывания: ${wbNum(x.failed)}</p></div>`).join('')}</div></article>
  <article class="panel wb-gpu"><div><small>ЛОКАЛЬНАЯ ТЕЛЕМЕТРИЯ</small><h2>Видеокарты</h2></div>${gpu.available&&Array.isArray(gpu.gpus)&&gpu.gpus.length?gpu.gpus.map(x=>`<div class="wb-item"><strong>${e(x.name)}</strong><span>Загрузка: ${Number.isFinite(x.utilization_percent)?wbNum(x.utilization_percent)+'%':'нет данных'}</span><span>Память: ${wbNum(x.memory_used_mib)} / ${wbNum(x.memory_total_mib)} МиБ</span></div>`).join(''):'<p>Нет доступного показания GPU. Это не означает нулевую загрузку или отсутствие видеокарты.</p>'}<p class="wb-note">Показания устройства, не отдельного проекта. ${gpu.observed_at?'Замер: '+e(wbStamp(gpu.observed_at)):''}</p></article></div>
  <div class="wb-slices">${wbRows('Маршруты','router',d.runs||[],r=>`<strong>#${e(r.id)} · ${e(r.provider)} / ${e(r.role)}</strong><p>${e(wbState(r.state))} · токенов: ${wbNum(r.total_tokens)}</p>`)}
  ${wbRows('Локальные задания','audit',d.jobs||[],r=>`<strong>#${e(r.id)} · ${e(r.role)}</strong><p>${e(wbState(r.state))} · попыток: ${wbNum(r.attempts)}${r.model?' · '+e(r.model):''}</p>`)}</div>${wbRows('Сценарии Goal Engine','playbooks',d.scenarios||[],r=>`<strong>#${e(r.id)} · ${e(pbMode(r.mode))}</strong><p>Цель #${e(r.goal)} · ${e(wbState(r.state))} · v${e(r.version)}</p>`)}`;}
function wbRows(title,href,rows,item){return `<article class="panel"><div class="wb-head"><h2>${e(title)}</h2><a href="#${href}">Открыть раздел</a></div>${rows.length?`<div class="wb-jobs">${rows.slice(0,5).map(r=>'<div class="wb-item">'+item(r)+'</div>').join('')}</div>${rows.length>5?'<details><summary>Ещё '+(rows.length-5)+'</summary>'+rows.slice(5).map(r=>'<div class="wb-item">'+item(r)+'</div>').join('')+'</details>':''}`:'<p>В локальном журнале проекта пока нет записей.</p>'}</article>`;}
function wbJournal(d){const rows=d.journal||[];return `<article class="panel"><div><small>READ-ONLY</small><h2>Журнал операций</h2></div><p>Здесь только зарегистрированные состояния Router, очереди и сценариев. Это не терминал: ввод и исполнение команд не предусмотрены.</p>${rows.length?`<div class="wb-log" role="region" aria-label="Записи журнала" tabindex="0">${rows.map(r=>`<div><time>${e(wbStamp(r.at))}</time><code>${e(r.kind)} #${e(r.id)}</code><span>${e(r.label)} · ${e(wbState(r.state))}</span></div>`).join('')}</div>`:pbEmpty('Зарегистрированных операций пока нет.')}<p class="wb-note">Окно: до 60 записей. Снимки diff и их состояния доступны отдельно во вкладке «Проверка изменений».</p></article>`;}
function wbMove(c,id){const g=wbGet(c).overview?.goals?.find(x=>x.id===id);if(!g)throw new Error('Обнови снимок доски.');modal('Переместить цель',`<p><strong>${e(g.title)}</strong> · v${e(g.version)}</p><label>Новая колонка<select name="state">${memOptions(Object.entries(stateLabel).filter(([k])=>k!==g.state),'')}</select></label><p>Изменится статус цели и появится новая версия. Агенты не запустятся. Сценарий, привязанный к прежней версии, потребует новой проверки.</p>`,'Переместить',async d=>{wbHere(c);await api('save',{folder:c.folder,goal:g.id,version:g.version,title:g.title,step:g.step,criteria:g.criteria,state:d.state});const updated=await api('goals',{folder:c.folder});if(session===c)goals=updated;await wbLoad(c);});}

function wbHandoff(t){return ['Рабочая копия для редактора: '+t.path,'Базовый HEAD: '+t.base_head,'Разрешённые отслеживаемые файлы в этой копии:',...t.scope.map(p=>'• '+p),'Правь только перечисленные файлы в этой копии, не в основном проекте. Не выполняй команды и не делай commit, merge, push или перенос.','Покажи список изменённых файлов. Diff, проверку и решение о применении пользователь сделает отдельно в Studio.'].join('\n');}
function wbChanges(w){const t=w.tree,p=w.preview;return `<div class="wb-banner"><div><small>УПРАВЛЯЕМЫЙ GIT WORKTREE</small><h2>Проверить правку перед переносом</h2><p>Заранее укажи файлы. Изменения готовятся вручную в отдельной рабочей копии. Основная папка изменится только после просмотра точного diff, проверки, одобрения и отдельного применения.</p></div>${action('wb-tree-new',icon('plus')+'Создать worktree…','primary')}</div>
  <div class="wb-reg"><aside class="panel"><h2>Рабочие копии</h2>${w.list.length?w.list.map(x=>`<button class="wb-work-pick" type="button" data-action="wb-tree-pick" data-id="${memSafeId(x.id)}" aria-pressed="${w.picked===x.id}"><strong>Worktree #${e(x.id)}</strong><span>${e(wbState(x.state))} · ${e(wbStamp(x.created))}</span></button>`).join(''):'<p>Для проекта нет зарегистрированных копий.</p>'}</aside>
  <div class="wb-stack">${w.treeErr?'<p role="alert" class="wb-warn">'+e(w.treeErr)+'</p>':''}${t?`<article class="panel"><div class="wb-head"><h2>Worktree #${e(t.id)}</h2><span class="mem-badge">${e(wbState(t.state))}</span></div><div><small>Изолированное рабочее дерево Git</small><code class="wb-path">${e(t.path||'Путь пока не доступен')}</code></div>
  ${t.path?'<div class="wb-actions">'+action('wb-copy-path','Скопировать путь','link')+'</div><details><summary>Задание для редактора или Codex</summary><pre>'+e(wbHandoff(t))+'</pre>'+action('wb-copy-handoff','Скопировать показанное задание','')+'<p class="wb-note">Только буфер обмена: ничего не отправляется и не запускается.</p></details>':''}<div><small>Исходный проект</small><code class="wb-path">${e(t.root||'Не указан')}</code></div><p class="wb-note">Базовый HEAD: <code>${e(t.base_head||'—')}</code>. Это detached HEAD: отдельная ветка и коммит здесь не создаются.</p><div><small>Разрешённые файлы</small><div class="wb-scope">${(t.scope||[]).map(x=>'<code>'+e(x)+'</code>').join('')}</div></div><p class="wb-warn">Worktree разделяет состояние Git, но не является песочницей ОС. Не запускай непроверенный код; меняй только перечисленные файлы в рабочей копии.</p>
  ${t.state==='ready'?action('wb-review','Открыть текущий diff','primary'):''}</article>${p?wbReviewPanel(p):pbEmpty('Свежий diff не открыт. История ниже содержит состояния, а не разрешение на перенос.')}
  <details class="panel"><summary>История проверок · ${w.hist.length}</summary>${w.hist.length?w.hist.map(x=>`<div class="wb-item"><strong>#${e(x.id)} · ${e(wbState(x.state))}</strong><span class="wb-note">${e(wbStamp(x.updated))} · ${(x.files||[]).length} файлов · ${e(String(x.digest||'').slice(0,12))}</span></div>`).join(''):'<p>Ещё не было проверок.</p>'}</details>`:pbEmpty('Выбери рабочую копию или создай новую для чистого Git-проекта.')}</div></div>`;}
function wbDiff(text){return `<pre class="wb-diff" role="region" aria-label="Полный снимок diff" tabindex="0">${text.split('\n').map(line=>{const c=/^(diff --git |index |--- |\+\+\+ )/.test(line)?'file':line.startsWith('@@')?'hunk':line.startsWith('+')?'plus':line.startsWith('-')?'minus':'';return '<span class="'+c+'">'+e(line||' ')+'</span>';}).join('')}</pre>`;}
function wbReviewPanel(p){const states=['reviewed','verified','approved','applied'],idx=states.indexOf(p.state);return `<article class="panel wb-diff-box"><div class="wb-head"><div><small>СНИМОК #${e(p.id)}</small><h2>Изменения к переносу</h2></div><span class="mem-badge">${e(wbState(p.state))}</span></div><div class="wb-phases">${['1 · Прочитать diff','2 · Проверить','3 · Одобрить','4 · Применить'].map((v,i)=>`<span class="${i<=idx?'on':''}">${v}</span>`).join('')}</div>
  <small>Файлы именно этого diff</small><div class="wb-scope">${p.files.map(f=>'<code>'+e(f)+'</code>').join('')}</div>${wbDiff(p.diff)}
  <details><summary>Отпечатки снимка</summary><p class="wb-note">Содержимое и область привязаны к этому просмотру.</p><code class="wb-path">Digest: ${e(p.digest)}</code><code class="wb-path">Diff: ${e(p.diff_hash)}</code><code class="wb-path">HEAD: ${e(p.base_head)}</code></details>
  ${p.checks?.length?'<div class="wb-safety"><strong>Выполненные проверки</strong><ul>'+p.checks.map(x=>'<li>'+e(wbCheck(x))+'</li>').join('')+'</ul></div>':''}<p class="wb-note">Проверки применимости и поддерживаемого синтаксиса не заменяют тесты. Код и тесты проекта этим экраном не запускаются.</p>
  <div class="wb-actions">${p.state==='reviewed'?action('wb-verify','Проверить этот diff','primary'):p.state==='verified'?action('wb-approve','Одобрить проверенный diff…','primary'):p.state==='approved'?action('wb-apply','Применить к исходной папке…','primary'):''}</div>
  ${p.state==='approved'?'<p class="wb-warn">Одобрение ещё не изменило исходную папку. Оно действует до 5 минут и только до перезапуска Studio. Для переноса требуется отдельное решение.</p>':''}${p.state==='applied'?'<p class="wb-safety">Правки перенесены в файлы исходного проекта. Коммит автоматически не создавался.</p>':''}</article>`;}
async function wbTrees(c,id,keep=false){const w=wbGet(c),epoch=++w.treeSeq;w.treeErr='';if(!keep)w.preview=null;try{const list=memArr(await api('worktrees/list',{folder:c.folder}));if(epoch!==w.treeSeq||!wbOn(c)||w.tab!=='changes')return;w.list=list;const t=list.find(x=>x.id===Number(id??w.picked))||list[0];w.picked=t?.id||0;w.tree=null;w.hist=[];
    if(t){const a={folder:c.folder,worktree:t.id};const [row,hist]=await Promise.all([api('worktrees/get',a),api('worktree-review/list',a)]);if(epoch!==w.treeSeq)return;if(row.folder!==c.folder||row.id!==t.id)throw new Error('Рабочая копия не соответствует открытому проекту.');w.tree=row;w.hist=memArr(hist);}
  }catch(err){if(epoch===w.treeSeq){w.tree=null;w.preview=null;w.hist=[];w.treeErr=err.message;}}if(epoch===w.treeSeq)wbDraw(c);}
function wbNewTree(c){modal('Создать рабочую копию Git',`<p>Нужен подключённый <strong>корень чистого Git-проекта с HEAD</strong>, не подпапка. Будет создан отдельный служебный worktree. Основные файлы не редактируются.</p>
  <label>Какие отслеживаемые файлы разрешено менять?<textarea name="scope" rows="5" required maxlength="16000" placeholder="src/formatter.py&#10;docs/guide.md"></textarea></label><p>Один точный относительный путь на строку, от 1 до 32. Только существующие подходящие текстовые файлы. Каталоги, шаблоны, скрытые пути, секреты и неподдерживаемые файлы исключены.</p>
  <p class="wb-warn">Если текущий checkout содержит незакоммиченные изменения, он не подходит. Можно подключить отдельную чистую локальную копию через «+» у выбора проекта. Studio не коммитит, не сбрасывает и не очищает текущую папку.</p>`,'Создать отдельный worktree',async d=>{wbHere(c);const scope=d.scope.split(/\r?\n/).map(x=>x.trim()).filter(Boolean);if(!scope.length||scope.length>32||new Set(scope).size!==scope.length)throw new Error('Введи от 1 до 32 разных файлов.');
    const r=await api('worktrees/create',{folder:c.folder,scope});await wbTrees(c,r.id);});}
function wbReviewMatch(r,c,t){return r&&Number.isSafeInteger(r.id)&&r.id>0&&r.folder===c.folder&&r.worktree===t.id&&r.base_head===t.base_head&&wbSHA(r.digest)&&wbSHA(r.diff_hash)&&Array.isArray(r.files)&&r.files.length>0&&r.files.every(v=>typeof v==='string'&&t.scope.includes(v));}
async function wbOpenReview(c){const w=wbGet(c),t=w.tree;if(!t||t.state!=='ready')throw new Error('Выбери готовую рабочую копию.');const epoch=++w.treeSeq;w.preview=null;w.treeErr='';try{const r=await api('worktree-review/review',{folder:c.folder,worktree:t.id});
    if(!wbOn(c)||w.tab!=='changes'||w.picked!==t.id||w.treeSeq!==epoch)return;if(!wbReviewMatch(r,c,t)||r.state!=='reviewed'||typeof r.diff!=='string'||!r.diff.length)throw new Error('Свежий полный diff не получен. Продолжение заблокировано.');
    w.preview={...r};w.hist=[{...r,diff:undefined},...w.hist.filter(x=>x.id!==r.id)];}catch(err){if(w.treeSeq===epoch)w.treeErr=err.message;}wbDraw(c);}
async function wbTransition(c,op){const w=wbGet(c),p=w.preview,t=w.tree;const expect={verify:['reviewed','verified'],approve:['verified','approved'],apply:['approved','applied']}[op];
  if(!t||!p||!expect||p.state!==expect[0]||!wbReviewMatch(p,c,t))throw new Error('Сначала открой актуальный diff и пройди предыдущие этапы.');
  const perform=async confirmed=>{wbHere(c);if(w.picked!==t.id||w.preview!==p)throw new Error('Снимок изменился. Начни с нового просмотра.');const epoch=++w.treeSeq;
    try{const r=await api('worktree-review/'+op,{folder:c.folder,worktree:t.id,review_id:p.id,digest:p.digest,...(op==='verify'?{}:{confirmed})});
      if(!wbOn(c)||w.tab!=='changes'||epoch!==w.treeSeq)return;if(!wbReviewMatch(r,c,t)||r.id!==p.id||r.digest!==p.digest||r.diff_hash!==p.diff_hash||r.state!==expect[1])throw new Error('Состояние не подтверждено сервером. Обнови историю проверок.');
      w.preview={...r,diff:p.diff};w.hist=[{...r,diff:undefined},...w.hist.filter(x=>x.id!==r.id)];w.treeErr='';wbDraw(c);
    }catch(err){if(epoch===w.treeSeq){w.preview=null;w.treeErr=err.message;wbDraw(c);}throw err;}};
  if(op==='verify'){await perform(false);return;}
  const apply=op==='apply';modal(apply?'Применить к исходному проекту':'Одобрить без применения',`<p>Worktree #${e(t.id)} · снимок #${e(p.id)} · <code>${e(p.digest.slice(0,16))}</code>.</p>
  <div class="wb-scope">${p.files.map(f=>'<code>'+e(f)+'</code>').join('')}</div>${apply?`<p class="wb-warn">Будут изменены эти отслеживаемые файлы в основном проекте:</p><code class="wb-path">${e(t.root)}</code><p>Коммита не будет. Если исходник, scope или diff изменились с момента проверки, применение должно быть заблокировано.</p>`:'<p>Подтверди, что прочитал полный diff и результаты проверки. Сейчас основные файлы не изменятся.</p>'}
  <label class="pb-opt"><input name="confirm_review" type="checkbox" required><span>${apply?'Подтверждаю перенос именно этих правок в основную папку.':'Одобряю именно показанный снимок, без автоматического применения.'}</span></label>`,apply?'Применить к исходным файлам':'Одобрить этот снимок',async d=>{if(d.confirm_review!=='on')throw new Error('Требуется явное подтверждение.');await perform(true);});}

/* Evolution is a local review workflow: page reads never schedule a benchmark, accept a proposal or activate a profile. */
const evRoles={reader:'Reader',dependency:'Dependency',summary:'Summary',classifier:'Classifier',diff:'Diff',test:'Test',memory:'Memory'};
const evSupported=['reader','dependency','summary'];
const evRatings={useful:'Полезно',incorrect:'Некорректно',needs_review:'Нужна проверка'};
const evStates={draft:'Черновик',queued:'В очереди',running:'Сравнение выполняется',passed:'Порог пройден',rejected:'Отклонено',interrupted:'Прервано',failed:'Ошибка оценки',activated:'Правила активированы',cancelled:'Отменено',proposed:'Предложено',accepted:'Принято как памятка',rolled_back:'Выполнен откат'};
const evReasons={eligible:'Пройден порог качества и есть строгое улучшение.',invalid_evidence:'Не подтверждена привязка к источнику.',incomplete_metering:'Не хватает показаний счётчиков токенов.',quality_floor:'Кандидат не решил все тестовые задания.',quality_regression:'Качество кандидата снизилось.',no_live_measurement:'Нет полного измеренного локального прогона.',cost_regression:'Измеренный расход токенов увеличился.',no_strict_gain:'Ни качество, ни расход не улучшились.'};
const evLayers={feedback:['L1','Опыт','Оценки конкретных запусков'],profiles:['L2','Профили','Сравнение и решение'],skills:['L3','Навыки','Только предложения']};
const evGet=c=>c.evolutionStudio ||= {role:'reader',layer:'feedback',data:null,seq:0,error:'',busy:false};
const evOn=c=>session===c&&page()==='evolution';
const evVariant=v=>({baseline:'Базовый',compact:'Компактный'}[v]||v||'Неизвестно');
const evTag=(state,label)=>`<span class="ev-tag ${['passed','activated','accepted','useful'].includes(state)?'good':['failed','incorrect'].includes(state)?'bad':['running','queued','rejected','needs_review','interrupted'].includes(state)?'warn':''}">${e(label||evStates[state]||evRatings[state]||state)}</span>`;
const evMetric=(label,v)=>`<div class="ev-metric"><span>${e(label)}</span><strong>${e(v)}</strong></div>`;
const evNum=v=>Number.isSafeInteger(v)&&v>=0?num(v):'Неизвестно';
const evDate=(v)=>v?' · '+e(wbStamp(v)):'';
function evCheck(c){if(session!==c)throw new Error('Проект изменился. Открой новую форму в нужном проекте.');}
function evModel(n){return typeof n==='string'&&/^qwen[a-z0-9._-]*:[a-z0-9][a-z0-9._-]*$/.test(n)&&!/cloud|embedding|reranker/.test(n);}
function evolutionView(){const c=session;$('#actions').innerHTML=action('ev-refresh',icon('sync')+'Обновить','link');evDraw(c);evLoad(c);}
async function evLoad(c){const s=evGet(c),epoch=++s.seq;s.busy=true;try{const d=await api('evolution/overview',{folder:c.folder});if(epoch!==s.seq)return;
  if(![d.profiles,d.feedback,d.candidates,d.suggestions].every(Array.isArray))throw new Error('Неожиданный формат локальной сводки.');s.data=d;s.error='';}catch(err){if(epoch===s.seq){s.data=null;s.error=err.message;}}finally{if(s.seq===epoch){s.busy=false;evDraw(c);}}}
function evProfile(s){return s.data?.profiles.find(x=>x.role===s.role);}
function evDraw(c){if(!evOn(c))return;const s=evGet(c),d=s.data,role=s.role;
  $('#evolution').innerHTML=`<div class="ev-layout"><header class="ev-hero"><div><small>ПРОФИЛИ РОЛЕЙ / ЛОКАЛЬНЫЙ РЕЖИМ</small><h2>Проверять изменения, а не обучаться на догадках</h2><p>Оценка ответа — это отзыв, не исправление модели. Новый профиль включается только после отдельного теста и твоего решения. Внешних вызовов и расходов на внешние API: 0. Время и ресурсы локальной модели учитываются отдельно.</p></div><label>Роль<select id="ev-role">${memOptions(Object.entries(evRoles),role)}</select></label></header>
  <div class="ev-strip" role="group" aria-label="Уровни эволюции">${Object.entries(evLayers).map(([k,[l,t,n]])=>`<button type="button" data-action="ev-layer" data-id="${k}" aria-pressed="${s.layer===k}"><small>${l}</small><strong>${t}</strong><span>${n}</span></button>`).join('')}<div class="ev-off"><small>L4 · выключено</small><strong>Обучение весов</strong><span>Изменения весов и fine-tuning недоступны.</span></div></div>
  <div class="ev-body">${s.error?'<p role="alert" class="error">'+e(s.error)+'</p>':!d?pbEmpty('Загружаю сведения о роли…'):s.layer==='feedback'?evFeedbackPanel(s):s.layer==='profiles'?evProfilesPanel(s):evSkillsPanel(s)}</div></div>`;
  $('#ev-role').onchange=ev=>{if(Object.hasOwn(evRoles,ev.target.value)){s.role=ev.target.value;evDraw(c);}};}
function evFeedbackPanel(s){const rows=s.data.feedback.filter(x=>x.role===s.role);return `<article class="panel"><div class="ev-head"><div><small>L1 · ОЦЕНКА РЕЗУЛЬТАТА</small><h2>Опыт роли ${e(evRoles[s.role])}</h2></div>${action('ev-find-run','Выбрать запуск Router…','primary')}</div><p>Отзыв сохраняется по конкретному результату с проверяемым источником. Studio заново проверяет результат и привязку к файлам. Сама оценка не доказывает правильность ответа.</p><div class="ev-metrics">${Object.entries(evRatings).map(([k,v])=>evMetric(v,num(rows.filter(x=>x.rating===k).length))).join('')}</div>
  ${rows.length?`<div class="ev-list">${rows.map(x=>`<div class="ev-item"><div class="ev-head"><strong>Опыт #${e(x.id)} · Router #${e(x.run_id)}</strong>${evTag(x.rating)}</div><span class="ev-meta">${e(evRoles[x.role])} · ${e(x.model||'Модель не указана')} · профиль ${e(evVariant(x.profile_variant))} / r${e(x.profile_revision??'—')}${evDate(x.created)}</span><details class="ev-evidence"><summary>Откуда взята оценка</summary><code>Отпечаток отчёта: ${e(x.report_hash||'не указан')}</code></details><div>${action('ev-open-run','Посмотреть текущее состояние в Router','link',memSafeId(x.run_id))}</div></div>`).join('')}</div>`:pbEmpty('Для этой роли ещё нет оценок. Открой завершённый запуск в Router или укажи его номер.')}
  </article>`;}
function evProfileLine(p){if(!p)return '<p>Активный профиль не возвращён сервером.</p>';const lim=p.limits||{};return `<div class="ev-summary"><div class="ev-head"><strong>Действующий профиль: ${e(evVariant(p.variant))}</strong><span class="ev-version">ревизия ${e(p.revision)}</span></div><p>Лимит фрагментов: ${evNum(lim.max_sources)} · лимит символов: ${evNum(lim.max_chars)}.</p><span class="ev-meta">${p.candidate_id?'Из кандидата #'+e(p.candidate_id):'Базовая конфигурация роли'}${evDate(p.updated||p.created)}</span>${p.stale_evaluator?'<p class="ev-scope">Правила оценщика изменились. Для исполнения вернулся базовый профиль; прежняя оценка не даёт разрешения на активацию.</p>':''}</div>`;}
function evBenchmark(b){if(!b||typeof b!=='object')return '<p class="ev-meta">Полного результата теста нет. Качество и расход не считаются нулевыми.</p>';
  const cases=Number.isSafeInteger(b.cases)&&b.cases>0?b.cases:null,known=v=>Number.isSafeInteger(v)&&v>=0;
  const arm=(name,kind,n,t)=>`<div class="ev-summary"><small>${name}</small><strong>${e(evVariant(kind))}</strong><div class="ev-metrics">${evMetric('Верных ответов',known(n)&&cases!==null?num(n)+' / '+num(cases):'Неизвестно')}${evMetric('Токенов · вход + выход',evNum(t))}</div></div>`;
  const delta=known(b.baseline_tokens)&&known(b.candidate_tokens)?b.candidate_tokens-b.baseline_tokens:null,measured=b.baseline_tokens!=null&&b.candidate_tokens!=null;
  return `<div class="ev-results"><div class="ev-line">${evTag(b.gate===true?'passed':'rejected',b.gate===true?'Порог пройден':!measured?'Нет полного измерения':'Порог не пройден')} <strong>${e(evReasons[b.reason]||b.reason||'Причина не указана')}</strong></div><div class="ev-compare">${arm('КОНТРОЛЬ',b.baseline_variant,b.baseline_correct,b.baseline_tokens)}${arm('КАНДИДАТ',b.candidate_variant,b.candidate_correct,b.candidate_tokens)}</div><p class="ev-meta">${delta===null?'Разница токенов неизвестна.':delta===0?'Измеренный расход одинаков.':'В тесте кандидат использовал на '+num(Math.abs(delta))+' токенов '+(delta<0?'меньше.':'больше.')} Не прогноз экономии на реальных проектах.</p>
  <details class="ev-evidence"><summary>Основание сравнения</summary><code>Тест: ${e(b.version)} · роль: ${e(b.role)} · модель: ${e(b.model)}</code><code>Отпечаток отчёта: ${e(b.report_hash||'не указан')}</code><code>Модель: ${e(b.model_digest||'—')}</code><code>Правила: ${e(b.policy_digest||'—')}</code></details></div>`;}
function evProfilesPanel(s){const role=s.role,p=evProfile(s),fb=s.data.feedback.filter(v=>v.role===role&&v.profile_revision===p?.revision&&v.profile_variant==='baseline'),rows=s.data.candidates.filter(x=>x.role===role),revisions=(s.data.revisions||[]).filter(v=>v.role===role);
  if(!evSupported.includes(role))return `<article class="panel"><small>L2 · ПРОФИЛИ</small><h2>Для ${e(evRoles[role])} сравнение пока недоступно</h2><p>Локальные тесты реализованы только для Reader, Dependency и Summary. Для остальных четырёх ролей доступны оценки L1 и памятки L3.</p></article>`;
  return `<article class="panel"><div class="ev-head"><div><small>L2 · ВЕРСИИ ПРАВИЛ</small><h2>Профили ${e(evRoles[role])}</h2></div>${fb.length&&p?.variant==='baseline'&&!p.stale_evaluator?action('ev-candidate','Собрать кандидата…','primary'):''}</div>${evProfileLine(p)}
  <p>Кандидат меняет только фиксированные пределы контекста роли. Сначала сохраняется черновик, затем владелец вручную запускает сравнение и отдельно разрешает активацию. Ничего не дообучается.</p>${!fb.length?'<p class="ev-scope">Для нового кандидата нужна оценка запуска этой роли на текущей базовой ревизии.</p>':''}${p?.variant==='compact'?action('ev-rollback','Откатить к базовому профилю…',''):''}</article><details class="panel"><summary>История ревизий · ${revisions.length}</summary>${revisions.length?revisions.map(v=>`<div class="ev-item"><strong>r${e(v.revision)} · ${e(evVariant(v.variant))}</strong><span class="ev-meta">${e(v.action==='rollback'?'Ручной откат':'Ручная активация')}${v.candidate_id?' · кандидат #'+e(v.candidate_id):''}${evDate(v.created)}</span></div>`).join(''):'<p>Активаций и откатов у этой роли ещё не было.</p>'}</details>
  <div class="ev-list">${rows.length?rows.map(v=>{const state=v.state,eligible=state==='passed'&&v.benchmark?.gate===true&&v.base_revision===p?.revision;return `<article class="panel"><div class="ev-head"><h3>Кандидат #${e(v.id)} · ${e(evVariant(v.variant))}</h3>${evTag(state)}</div><span class="ev-meta">v${e(v.version)} · создан от ревизии ${e(v.base_revision)}${evDate(v.created)}${v.model?' · '+e(v.model):''}</span><p class="ev-detail">Основание: оценки ${(v.feedback_ids||[]).map(id=>'#'+e(id)).join(', ')||'не указаны'}.</p>${evBenchmark(v.benchmark)}
  <div class="ev-tools">${state==='draft'?action('ev-evaluate','Запустить локальное сравнение…','primary',memSafeId(v.id)):''}${['queued','running'].includes(state)?action('ev-result','Проверить состояние результата','',memSafeId(v.id))+action('ev-cancel','Отменить оценку…','link',memSafeId(v.id)):''}${eligible?action('ev-activate','Активировать проверенный профиль…','primary',memSafeId(v.id)):''}</div>${state==='passed'&&!eligible?'<p class="ev-meta">Этот снимок не подходит для активации текущей ревизии.</p>':''}</article>`;}).join(''):pbEmpty('Кандидатов пока нет. Изменения не предлагаются и не включаются автоматически.')}</div>`;}
function evSkillsPanel(s){const rows=s.data.suggestions.filter(v=>v.role===s.role),fb=s.data.feedback.filter(v=>v.role===s.role);return `<article class="panel"><div class="ev-head"><div><small>L3 · ПАМЯТКИ</small><h2>Предложения роли ${e(evRoles[s.role])}</h2></div>${fb.length?action('ev-suggest','Подготовить предложение…','primary'):''}</div><p>Даже принятое предложение — запись для ручного просмотра. Оно не создаёт файл навыка, не устанавливает расширение, не меняет инструкции и не выполняет команды.</p>
  ${rows.length?rows.map(x=>`<article class="ev-item"><div class="ev-head"><h3>${e(x.title)}</h3>${evTag(x.state,x.state==='rejected'?'Памятка отклонена':undefined)}</div><p class="ev-note">${e(x.proposal)}</p><span class="ev-meta">#${e(x.id)} · v${e(x.version)}${evDate(x.created)} · оценки: ${(x.feedback_ids||[]).map(n=>'#'+e(n)).join(', ')}</span>${x.state==='proposed'?'<div class="ev-tools">'+action('ev-accept','Принять как памятку…','',memSafeId(x.id))+action('ev-reject','Отклонить…','link',memSafeId(x.id))+'</div>':''}</article>`).join(''):pbEmpty(fb.length?'Предложений ещё нет. Выбери оценки для подготовки памятки.':'Сначала нужна оценка конкретного результата на уровне L1.')}</article>`;}

function evReadyRun(r){const k=r?.plan?.kind;return r?.state==='result_ready'&&!r.stale&&typeof k==='string'&&k.startsWith('specialist_')&&Object.hasOwn(evRoles,k.slice(11))&&r.result&&Array.isArray(r.result.notes);}
async function evShowRun(c,id){evCheck(c);const row=await api('router/status',{folder:c.folder,run_id:id});evCheck(c);c.routeResult=row;location.hash='router';if(page()==='router')routeResultPanel(c);}
function evFindRun(c){const role=evGet(c).role;modal('Выбрать готовый результат для оценки',`<label>Номер запуска Router для ${e(evRoles[role])}<input type="number" name="run" min="1" step="1" required></label><p>На следующем экране появится результат. На этом шаге оценка не сохраняется. Номер можно посмотреть в журнале Router.</p>`,'Открыть результат',async d=>{const row=await api('router/status',{folder:c.folder,run_id:Number(d.run)});evCheck(c);if(!evReadyRun(row)||row.plan.kind!=='specialist_'+role)throw new Error('Нужен готовый актуальный результат именно выбранной роли с проверяемым источником.');evFeedback(c,row);return true;});}
function evFeedback(c,row){if(!evReadyRun(row))throw new Error('Этот результат не подходит для оценки.');const role=row.plan.kind.slice(11),source=row.result.sources||row.result.context?.sources||[],notes=row.result.notes||[];
  modal('Оценить конкретный результат',`<div class="ev-form"><div class="ev-line"><strong>${e(evRoles[role])} · Router #${e(row.id)}</strong><span class="ev-tag">Актуальность проверит сервер</span></div>
  ${notes.length?notes.slice(0,3).map(n=>{const ref=source.find(s=>s.id===n.source);return `<div class="ev-item"><p>${e(n.text)}</p><div class="ev-evidence"><code>${e(n.anchor||'Без якоря')} · ${e(ref?.path||'Источник не указан')}:${e(n.line??ref?.line)}${n.end_line&&n.end_line!==n.line?'–'+e(n.end_line):''}</code>${ref?.sha256?'<small>SHA-256 · '+e(ref.sha256)+'</small>':''}</div></div>`;}).join(''):'<p>В этом результате нет цитируемых заметок; сервер определит, можно ли связать с ним оценку.</p>'}
  <label>Твоя оценка<select name="rating" required><option value="" selected disabled>Выбери оценку</option>${memOptions(Object.entries(evRatings),'')}</select></label><p>У результата может быть только одна оценка. Сохраняются оценка, роль, номер запуска и отпечаток результата. Это не запускает тест и не меняет профиль.</p></div>`,'Сохранить оценку',async d=>{evCheck(c);if(!Object.hasOwn(evRatings,d.rating))throw new Error('Выбери одну оценку.');await api('evolution/feedback',{folder:c.folder,run:row.id,role,rating:d.rating});const s=evGet(c);s.role=role;s.layer='feedback';if(page()==='evolution')await evLoad(c);else location.hash='evolution';});}
function evPickFeedback(c,purpose){const s=evGet(c),role=s.role,p=evProfile(s);const candidates=s.data?.feedback.filter(x=>x.role===role&&(purpose!=='candidate'||x.profile_revision===p?.revision&&x.profile_variant==='baseline')).slice(0,50)||[];if(!candidates.length)throw new Error('Сначала сохрани оценку результата.');if(purpose==='candidate'&&(!p||!evSupported.includes(role)))throw new Error('Для этой роли нет доступного сравнения.');
  modal(purpose==='candidate'?'Создать кандидата без запуска':'Подготовить предложение навыка',`<p><strong>${e(evRoles[role])}</strong> · выбери от 1 до 12 оценок этой роли. Ничего не выбрано заранее.</p>
  <div class="ev-list">${candidates.map(x=>`<label class="pb-opt"><input name="rating_${memSafeId(x.id)}" type="checkbox"><span>Опыт #${e(x.id)} · Router #${e(x.run_id)} · ${e(evRatings[x.rating]||x.rating)}<small>${e(wbStamp(x.created))}</small></span></label>`).join('')}</div>
  <p>${purpose==='candidate'?'Будет создан компактный кандидат от ревизии '+e(p.revision)+'. Тест и активация выполняются отдельно.':'Будет создана фиксированная памятка на основе оценок. Даже после принятия она останется текстовым предложением.'}</p>`,purpose==='candidate'?'Сохранить черновик':'Сохранить предложение',async d=>{evCheck(c);const ids=candidates.filter(x=>d['rating_'+x.id]==='on').map(x=>x.id);if(ids.length<1||ids.length>12)throw new Error('Выбери от одной до двенадцати оценок.');
    await api('evolution/'+(purpose==='candidate'?'candidate':'suggest'),{folder:c.folder,role,feedback_ids:ids,...(purpose==='candidate'?{revision:p.revision}:{})});await evLoad(c);});}
function evCandidate(c,id){const s=evGet(c),r=s.data?.candidates.find(x=>x.id===id&&x.role===s.role);if(!r)throw new Error('Обнови список кандидатов.');return r;}
function evEvaluate(c,id){const r=evCandidate(c,id);if(r.state!=='draft')throw new Error('Нужен свежий черновик.');const models=(providers.models||[]).filter(evModel);
  if(!models.length){modal('Локальная Qwen недоступна','<p>Обнови список моделей в разделе «Агенты» и проверь локальную Ollama. Платная или облачная модель автоматически не подставляется.</p>','',null);return;}
  modal('Запустить локальное сравнение',`<p>Кандидат #${e(id)} · ${e(evRoles[r.role])}. В двух независимых синтетических заданиях сравнятся результаты базового и компактного профилей. Для настоящего замера будет использована выбранная локальная Qwen; это займёт время и ресурсы компьютера.</p>
  <label>Установленная модель<select name="model">${memOptions(models.map(v=>[v,v]),models[0])}</select></label><p class="ev-scope">Условия допуска: оба задания решены, качество не ухудшилось, измеренный расход не вырос и есть улучшение хотя бы по одному критерию. Нет полного измерения — нет допуска.</p>
  <p>Внешних вызовов: 0. После теста профиль останется прежним до отдельного подтверждения.</p>`,'Запустить эту оценку',async d=>{evCheck(c);if(!models.includes(d.model))throw new Error('Выбери доступную локальную модель.');await api('evolution/evaluate',{folder:c.folder,candidate:id,version:r.version,model:d.model});await evLoad(c);});}
async function evResult(c,id){evCandidate(c,id);await api('evolution/refresh',{folder:c.folder,candidate:id});await evLoad(c);}
function evDecision(c,op,id){const s=evGet(c),p=evProfile(s),candidate=['activate','cancel'].includes(op)?evCandidate(c,id):null,sg=s.data?.suggestions.find(v=>v.role===s.role&&v.id===id);
  if(op==='activate'&&(!candidate||candidate.state!=='passed'||candidate.benchmark?.gate!==true||candidate.base_revision!==p?.revision))throw new Error('Только прошедший кандидат от текущей ревизии может быть активирован.');
  if(op==='rollback'&&p?.variant!=='compact')throw new Error('Компактный профиль не активен.');
  if(['accept','reject'].includes(op)&&sg?.state!=='proposed')throw new Error('Предложение уже рассмотрено.');const role=s.role;
  const desc={activate:['Активировать компактный профиль','Будущие запросы этой роли в этом проекте будут использовать проверенные ограничения контекста. Вес модели и существующие отчёты не меняются.','Активировать профиль'],
    rollback:['Вернуться к базовому профилю','Будет создана новая ревизия с базовыми ограничениями. Это не удалит историю оценки и не запустит тест.','Откатить профиль'],
    cancel:['Отменить локальную оценку','Будет запрошена отмена выбранной работы. Уже потраченное время не возвращается. Профиль не изменится.','Запросить отмену'],
    accept:['Принять предложение как памятку','Это отметка человеческого решения, а не установка или выполнение навыка.','Принять как памятку'],
    reject:['Отклонить предложение','Памятка останется в истории с отметкой об отклонении.','Отклонить предложение']}[op];
  modal(desc[0],`<p><strong>${e(evRoles[role])}</strong>${candidate?' · кандидат #'+e(candidate.id):''}${p&&['activate','rollback'].includes(op)?' · текущая ревизия '+e(p.revision):''}</p><p>${e(desc[1])}</p>${op==='activate'?evBenchmark(candidate.benchmark):''}${['accept','reject'].includes(op)?'<blockquote class="mem-quote">'+e(sg.proposal)+'</blockquote>':''}
  ${['activate','rollback'].includes(op)?'<label class="pb-opt"><input type="checkbox" name="confirm_profile" required><span>Подтверждаю изменение активного профиля только для этой роли и проекта.</span></label>':''}`,desc[2],async d=>{evCheck(c);if(['activate','rollback'].includes(op)&&d.confirm_profile!=='on')throw new Error('Подтверди изменение профиля.');
    let route=op,args;if(op==='activate')args={candidate:id,version:candidate.version,revision:p.revision,confirmed:true};else if(op==='rollback')args={role,revision:p.revision,confirmed:true};else if(op==='cancel')args={candidate:id};else{route='decide';args={suggestion:id,version:sg.version,decision:op};}
    await api('evolution/'+route,{folder:c.folder,...args});await evLoad(c);});}

function render(){
  const selected=page();
  const disclosurePage=selected==='disclosures';
  const standalonePage=disclosurePage||selected==='pmap';
  $('#workspace').hidden=!project&&!standalonePage;
  $('#welcome').hidden=!!project||standalonePage;
  document.querySelectorAll('nav a').forEach(el=>{
    if(el.hash==='#'+selected)el.setAttribute('aria-current','page');
    else el.removeAttribute('aria-current');
  });
  if(!project&&!standalonePage)return;
  $('#overline').textContent=standalonePage?'Локальное рабочее пространство':project.name+' / '+(session.local?'Локальный режим':'Гибридный режим');
  $('#heading').textContent=labels[selected];
  $('#actions').replaceChildren();
  for(const name of Object.keys(labels))$('#'+name).hidden=name!==selected;
  ({evolution:evolutionView,workbench:workbenchView,agents:agentsView,goals:goalView,playbooks:playbooksView,memory:memoryView,audit:auditView,graph:graphView,disclosures:disclosureView,pmap:pmapView,router:routerView,usage:usageView,recommendations:recommendationsView})[selected]();
  if(disclosurePage)refreshDisclosures();
}
document.addEventListener('click',async event=>{
  const button=event.target.closest('button[data-action]');
  if(!button || button.disabled)return;
  const {action:name,id}=button.dataset;
  const goal=goals.find(g=>g.id===Number(id));
  notice();
  button.disabled=true;
  try {
    switch(name){
      case 'folder':addFolder();break;
      case 'close':$('#modal').close();break;
      case 'local':case 'hybrid':session.local=name==='local';render();break;
      case 'refresh':await refreshModels();render();break;
      case 'graph':case 'audit':location.hash=name;break;
      case 'specialist-select':session.routerDraft={kind:id,mode:'local',preference:'auto',model:id.startsWith('specialist_')&&providers.models.includes('qwen3:8b')?'qwen3:8b':'',query:'',external_calls:0};session.routePreview=null;location.hash='router';break;
      case 'mem-pane':{const m=memState(session);m.pane=id==='sessions'?'sessions':'records';memoryView();break;}
      case 'mem-refresh':{const c=session;await (memState(c).pane==='records'?memLoad(c):memLoadSessions(c));break;}
      case 'mem-new':memEdit(session);break;
      case 'mem-edit':memEdit(session,memSafeId(id));break;
      case 'mem-recall':memRecall(session);break;
      case 'mem-history':await memHistory(session,memSafeId(id));break;
      case 'mem-import':memImport(session);break;
      case 'mem-session-new':memSessionWrite(session,false);break;
      case 'mem-checkpoint':memSessionWrite(session,true);break;
      case 'mem-session-open':await memLoadSessions(session,memSafeId(id));break;
      case 'mem-preview':await memPreview(session,memSafeId(id));break;
      case 'pb-new':case 'pb-for-goal':{const c=session,s=pbRun(c);if(!s.books)s.books=memArr(await api('engine/playbooks',{}));if(session===c)pbCompose(c,memSafeId(id));break;}
      case 'pb-open':await pbRefresh(session,memSafeId(id));break;
      case 'pb-refresh':await pbRefresh(session);break;
      case 'pb-start':case 'pb-resume':case 'pb-cancel':case 'pb-pause':case 'pb-step':pbControl(session,name.slice(3));break;
      case 'wb-tab':{const c=session,w=wbGet(c);if(!Object.hasOwn(wbTabs,id))break;if(w.tab!=='changes'||id!=='changes')wbClear(c);w.tab=id;wbDraw(c);if(id==='changes')await wbTrees(c);else await wbLoad(c);break;}
      case 'wb-refresh':{const c=session,w=wbGet(c);if(w.tab==='changes')await wbTrees(c);else await wbLoad(c);break;}
      case 'wb-move':wbMove(session,memSafeId(id));break;
      case 'wb-tree-new':wbNewTree(session);break;
      case 'wb-tree-pick':await wbTrees(session,memSafeId(id));break;
      case 'wb-copy-path':case 'wb-copy-handoff':{const t=wbGet(session).tree;if(!t?.path)throw new Error('Путь рабочей копии недоступен.');await navigator.clipboard.writeText(name==='wb-copy-path'?t.path:wbHandoff(t));notice('Скопировано в буфер обмена.');break;}
      case 'wb-review':await wbOpenReview(session);break;
      case 'wb-verify':case 'wb-approve':case 'wb-apply':await wbTransition(session,name.slice(3));break;
      case 'ev-layer':if(Object.hasOwn(evLayers,id)){evGet(session).layer=id;evDraw(session);}break;
      case 'ev-refresh':await evLoad(session);break;
      case 'ev-find-run':evFindRun(session);break;
      case 'ev-open-run':await evShowRun(session,memSafeId(id));break;
      case 'ev-rate':evFeedback(session,session.routeResult);break;
      case 'ev-candidate':case 'ev-suggest':evPickFeedback(session,name.slice(3));break;
      case 'ev-evaluate':evEvaluate(session,memSafeId(id));break;
      case 'ev-result':await evResult(session,memSafeId(id));break;
      case 'ev-activate':case 'ev-rollback':case 'ev-accept':case 'ev-reject':case 'ev-cancel':evDecision(session,name.slice(3),memSafeId(id));break;
      case 'new':editGoal();break;
      case 'edit':editGoal(goal);break;
      case 'active':case 'paused':case 'done':await changeGoal(goal,name);break;
      case 'history':await history(goal);break;
      case 'remote':remote();break;
      case 'deepseek-key':deepseekSettings();break;
      case 'deepseek-key-clear':await clearDeepseekKey();break;
      case 'review':remote(session.report.cards[id],id);break;
      case 'draft':draft(id);break;
      case 'attach':draft(id,true);break;
      case 'handoff':handoff();break;
      case 'rec-scan':await executeRecommendation('recommendations',session);break;
      case 'rec-cancel':await api('audit/cancel',{folder:session.folder,job_id:Number(id)});await refreshRecHistory(session,true);break;
      case 'rec-refresh':await refreshRecHistory(session,true);break;
      case 'rec-open':await openRecRun(Number(id),session);break;
      case 'rec-select':chooseRecommendation(id);break;
      case 'rec-goals':location.hash='goals';break;
      case 'rec-filter':session.recFilter=id;drawRecommendations(session);break;
      case 'rec-route-open':session.recRun=session.routeResult;location.hash='recommendations';break;
      case 'usage-open':location.hash='usage';break;
      case 'usage-refresh':await refreshUsage();break;
      case 'usage-run':{const current=session;current.routeResult=await api('router/status',{folder:current.folder,run_id:Number(id)});location.hash='router';break;}
      case 'route-refresh':{const current=session;if(current.routeResult){current.routeResult=await api('router/status',{folder:current.folder,run_id:current.routeResult.id});}await refreshRoutes(current);break;}
      case 'route-execute':await executeRoute(session);break;
      case 'route-open':{const current=session;current.routeResult=await api('router/status',{folder:current.folder,run_id:Number(id)});routeResultPanel(current);break;}
      case 'route-job-cancel':case 'route-job-resume':{const current=session;await api(name==='route-job-cancel'?'audit/cancel':'audit/resume',{folder:current.folder,job_id:Number(id)});current.routeResult=await api('router/status',{folder:current.folder,run_id:current.routeResult.id});await refreshRoutes(current);break;}
      case 'route-copy':if(session.routeResult?.handoff_text)await navigator.clipboard.writeText(session.routeResult.handoff_text);break;
      case 'route-audit':session.trackJob=Number(id);location.hash='audit';break;
      case 'queue-refresh':await refreshAuditJobs();break;
      case 'queue-open':case 'queue-cancel':case 'queue-resume':await changeAuditJob(name,id);break;
      case 'disclosure-refresh':await refreshDisclosures();break;
      case 'disclosure-preview':await previewDisclosure(id);break;
      case 'disclosure-deny':await denyDisclosure(id);break;
      case 'pmap-refresh':await refreshLegacyProjects();break;
      case 'pmap-connect':await connectLegacy();break;
      case 'pmap-capture':await captureLegacy();break;
      case 'pmap-check':await checkLegacy();break;
      case 'pmap-open':await openLegacySnapshot(id);break;
      case 'pmap-node':legacyNode=id;pmapView();break;
      case 'pmap-copy-goal':await copyLegacyGoal();break;
      case 'rebuild':await loadGraph();break;
      case 'arch-save-current':await captureArch('current');break;
      case 'arch-save-actual':await captureArch('actual');break;
      case 'arch-propose':archProposal();break;
      case 'arch-compare':await archCompare();break;
      case 'arch-compare-clear':clearArchCompare(session);graphView();break;
      case 'arch-focus':session.archFocus=id;session.archPage=1;session.archUnresolvedPage=1;await loadArchVisual(session);break;
      case 'arch-focus-overview':session.archFocus=null;session.archPage=1;session.archUnresolvedPage=1;await loadArchVisual(session);break;
      case 'arch-zoom':session.archZoom=!session.archZoom;graphView();break;
      case 'arch-page-prev':case 'arch-page-next':session.archPage=Math.max(1,(session.archPage||1)+(name==='arch-page-next'?1:-1));await loadArchVisual(session);break;
      case 'arch-unresolved-prev':case 'arch-unresolved-next':session.archUnresolvedPage=Math.max(1,(session.archUnresolvedPage||1)+(name==='arch-unresolved-next'?1:-1));await loadArchVisual(session);break;
      case 'arch-export-svg':case 'arch-export-html':{const d=session.archDiagram;if(!d?.layout?.ok)throw new Error('Геометрия не проверена.');const svg=name==='arch-export-svg';downloadArch('studio-architecture-'+(d.page||1)+'.'+(svg?'svg':'html'),svg?d.svg:d.html,svg?'image/svg+xml':'text/html;charset=utf-8');break;}
      case 'arch-export-ir':{const value=await api('architecture/archify-ir',{...graphArgs(session),focus:session.archFocus||null});downloadArch('archify-architecture.json',JSON.stringify(value.ir,null,2),'application/json');break;}
      case 'arch-validate':{const current=session,args={...graphArgs(current),focus:current.archFocus||null};const result=await api('architecture/archify',args);if(current.graph?.graph_hash===args.graph_hash&&(current.archFocus||null)===args.focus)current.archCheck=result;graphView();break;}
    }
  } catch(error){notice(error.message);}
  finally{button.disabled=false;}
});
window.addEventListener('hashchange',()=>{if(page()!=='workbench')wbClear(session);notice();render();});
async function start(){
  folders=await api('folders');
  await switchFolder(localStorage.getItem('studio-folder'));
  await refreshModels();
  if(page()==='agents' || page()==='audit' || page()==='recommendations')render();
}
start().catch(err=>notice(err.message));
setInterval(()=>{if(page()==='playbooks'&&session&&!$('#modal').open){const s=pbRun(session);if(s.record?.state==='active'&&!s.busy&&Date.now()-s.checked>4000)pbPoll(session);}if(page()==='audit'&&session&&!$('#modal').open)refreshAuditJobs();if(page()==='disclosures'&&!$('#modal').open)refreshDisclosures();if(page()==='router'&&session&&!$('#modal').open)refreshRoutes();if(page()==='usage'&&session&&!$('#modal').open&&Date.now()-(session.usageChecked||0)>5000)refreshUsage();if(page()==='recommendations'&&session&&!$('#modal').open&&session.recRun&&['planned','queued','running'].includes(session.recRun.state))refreshRecHistory(session);},2000);
