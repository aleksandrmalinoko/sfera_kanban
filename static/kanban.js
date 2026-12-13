'use strict';
const config = JSON.parse(el('config').textContent);
const states = new Map([
  ['Создано', ['Circle','#8791a8']], ['Анализ', ['CircleDot','#a775d6']],
  ['В очереди', ['CircleDashed','#808ba3']], ['В работе', ['CircleDot','#6257e8']],
  ['В ожидании', ['CirclePause','#d68a1f']], ['Выполнено', ['CircleCheck','#189874']],
  ['Закрыто', ['CircleCheck','#358077']]
]);
const form = el('load-form');
const fmt = new Intl.NumberFormat('ru-RU', {maximumFractionDigits:4});
const plural = new Intl.PluralRules('ru');
const filters = {};
const labels = new Map();
let rows = [], last = null, loading = false, issues = false, showEmpty = false;
let currentTask = null;
const limits = new Map();
const chunk = 24;
const sum = list => list.reduce((n,x) => n + Number(x.estimation),0);
const word = (n,one,few,many) => ({one,few})[plural.select(n)] || many;
function node(tag, cls, ...children) {
  const item = document.createElement(tag);
  item.className = cls;
  item.append(...children);
  return item;
}
function button(cls, click, ...children) {
  const b = node('button',cls,...children);
  b.onclick = click;
  return b;
}
function funding(f) {
  return f.code === '⏳' ? 'Загрузка проекта…' : [f.code, f.name].filter(Boolean).join(' · ') || 'Без источника';
}
function projects(task) {
  return task.fundings.map(funding).join(', ') || 'Без проекта';
}
function taskURL(x) {
  return config.base+'/tasks/area/'+encodeURIComponent(x.area)+'/task/'+encodeURIComponent(x.number);
}
function sorted(id) {
  const order = new Map(config.order[id].map((v,n) => [v,n]));
  const rank = v => order.get(v) ?? order.get(v.split(' · ')[0]) ?? Infinity;
  return [...choices[id]].sort((a,b) => rank(title(a))-rank(title(b)) || title(a).localeCompare(title(b),'ru'));
}
const title = value => labels.get(value) || value;
const choices = {source:new Set(),assignee:new Set(),systems:new Set()};
function ingest(batch, replace=false) {
  if (replace) {
    rows = [];
    labels.clear();
    Object.values(choices).forEach(s => s.clear());
  }
  for (const x of batch) {
    const source = x.fundings.map(f => {
      const key = 'project:'+(f.uuid || funding(f));
      labels.set(key, f.code === '⏳' && f.uuid ? 'Загрузка проекта · '+f.uuid.slice(-6) : funding(f));
      return key;
    });
    x.keys = {source:source.length ? source : ['Без проекта'], assignee:[x.assignee],
              systems:x.systems.length ? x.systems : ['Нет системы']};
    for (const [id,keys] of Object.entries(x.keys)) keys.forEach(v => choices[id].add(v));
    rows.push(x);
  }
  for (const [id,f] of Object.entries(filters)) {
    if (!loading) for (const v of f.choices) if (!choices[id].has(v)) f.choices.delete(v);
    f.summary();
    if (!f.panel.hidden && !f.panel.querySelector('.options:focus-within')) f.draw();
  }
  if (currentTask) {
    const updated = rows.find(x => x.number === currentTask.number && x.area === currentTask.area);
    if (!updated) el('detail').close();
    else if (currentTask !== updated) detail(updated);
  }
  paint();
}
function changed() {
  limits.clear();
  el("board").replaceChildren();
  paint();
}
for (const [id,text] of [['source','Все проекты'],['assignee','Все исполнители'],['systems','Все системы']]) {
  filters[id] = picker(id,()=>sorted(id),title,text,changed);
}
function clearFilters() {
  for (const f of Object.values(filters)) { f.choices.clear(); f.summary(); }
  issues = false;
  el('search').value = '';
  changed();
}
function chips() {
  const chips = el('chips');
  chips.replaceChildren();
  for (const f of Object.values(filters)) {
    for (const value of f.choices) {
      chips.append(button('',()=>{ f.choices.delete(value); f.summary(); changed(); }, title(value),icon('X',13)));
    }
  }
  if (issues) chips.append(button('',()=>{ issues=false; changed(); },'Только расхождения',icon('X',13)));
  if (chips.childElementCount || el('search').value) chips.append(button('link',clearFilters,'Сбросить всё'));
}
el('search').oninput = changed;
el('issues').onclick = () => { issues = !issues; changed(); };
el('show-empty').onclick = () => { showEmpty = !showEmpty; paint(); };

function person(name) {
  const words = name.split(/\s+/).filter(Boolean);
  if (!words.length || name === 'Без исполнителя') return 'Без исполнителя';
  const initials = words.slice(0,2).map(s=>s[0]).join('');
  const avatar = node('span','avatar',initials);
  const hue = [...name].reduce((n,c)=>n+c.charCodeAt(0),0)%360;
  avatar.style.background = 'hsl('+hue+' 72% 91%)';
  avatar.style.color = 'hsl('+hue+' 51% 30%)';
  const short = words[0]+' '+words.slice(1).map(s=>s[0]+'.').join('');
  const result = node('span','person',avatar,node('span','',short));
  result.title = name;
  return result;
}
function due(value) {
  if (!value) return 'Без срока';
  const day = new Date(String(value).slice(0,10)+'T12:00:00');
  return isNaN(day) ? value : day.toLocaleDateString('ru-RU',{day:'numeric', month:'short'}).replace('.','');
}
function card(x) {
  const codes = x.fundings.map(f=>f.code==='⏳'?'Загрузка…':f.code||f.name).join(', ');
  const project = node('span','project',codes||'Без проекта');
  project.title = projects(x);
  const task = button('task card',()=>detail(x),
    node('span','row code',String(x.number),project),node('strong','',x.name),
    node('span','row',...x.keys.systems.map(s=>node('span','tag',s))));
  if (x.mismatch) task.append(node('span','warn',icon('TriangleAlert',14),'Разные проекты'));
  task.append(node('span','row meta',person(x.assignee),
    node('span','due',icon('CalendarDays',14),' '+due(x.date)),node('b','',fmt.format(x.estimation)+' ч')));
  return task;
}
function lane(status,list) {
  const [symbol,color] = states.get(status) || ['Circle','#8894aa'];
  const heading = node('h2','row',icon(symbol),status,node('small','',list.length),node('span','',fmt.format(sum(list))+' ч'));
  const column = node('section','lane',heading);
  column.dataset.status = status;
  column.style.setProperty('--state',color);
  // Bound initial DOM size even for boards with thousands of tasks.
  const limit = limits.get(status) || chunk;
  for (const task of list.slice(0,limit)) column.append(card(task));
  if (list.length > limit) column.append(button('link',()=>{
    limits.set(status,limit+chunk);
    const next = lane(status,list), top = column.scrollTop;
    column.replaceWith(next);
    next.scrollTop = top;
    next.querySelectorAll('.task')[limit]?.focus({preventScroll:true});
  },'Ещё '+Math.min(chunk,list.length-limit)+' из '+(list.length-limit)));
  if (!list.length) column.append(node('p','','Нет задач'));
  return column;
}
function paint() {
  chips();
  const search = el('search').value.trim().toLowerCase();
  const active = Object.entries(filters).filter(([,f])=>f.choices.size);
  const visible = rows.filter(x => (!issues || x.mismatch) &&
    (!search || (x.number+' '+x.name).toLowerCase().includes(search)) &&
    active.every(([id,f])=>x.keys[id].some(v=>f.choices.has(v))));
  const n = visible.length, hours = sum(visible);
  el('total').textContent = n+' '+word(n,'задача','задачи','задач');
  el('hours').textContent = fmt.format(hours)+' ч';
  el('days').textContent = fmt.format(hours/8)+' чел.-дн.';
  el('issues').setAttribute('aria-pressed',issues);
  el('issues-count').textContent = loading ? '…' : visible.filter(x=>x.mismatch).length;
  el('issues').disabled = loading;
  el('exportBtn').disabled = loading || !rows.length;
  const groups = new Map([...states.keys()].map(status=>[status,[]]));
  for (const x of visible) {
    if (!groups.has(x.status)) groups.set(x.status,[]);
    groups.get(x.status).push(x);
  }
  const empty = [...groups.values()].filter(g=>!g.length).length;
  const columns = [];
  if (n) for (const [status,list] of groups) if (list.length || showEmpty) columns.push(lane(status,list));
  const board = el('board');
  const offsets = new Map([...board.children].map(c=>[c.dataset.status,c.scrollTop]));
  board.replaceChildren(...columns);
  for (const column of columns) column.scrollTop = offsets.get(column.dataset.status) || 0;
  el('show-empty').hidden = !empty || !n;
  el('show-empty').replaceChildren(icon(showEmpty?'EyeOff':'Eye',16),
    (showEmpty?'Скрыть':'Показать')+' пустые статусы ('+empty+')');
  el('empty').hidden = !!n;
  el('empty').textContent = loading ? (rows.length ? 'Пока нет совпадений. Загрузка продолжается.' : 'Получаем первые задачи…')
    : rows.length ? 'Нет задач по выбранным условиям.' : last ? 'За этот период задач нет.' : 'Выберите команды и период в шапке.';
}

function detail(x) {
  currentTask = x;
  const info = el('task-info');
  info.replaceChildren();
  el('number').replaceChildren(String(x.number)+' ',icon('ExternalLink',15));
  el('number').href = taskURL(x);
  el('task-name').textContent = x.name;
  if (x.description) {
    // Preserve line breaks and web links without attaching remote markup.
    const tpl = document.createElement('template');
    tpl.innerHTML = x.description;
    tpl.content.querySelectorAll('script,style').forEach(e=>e.remove());
    tpl.content.querySelectorAll('br,p,li,div').forEach(e=>e.after('\n'));
    const description = node('div','description');
    function appendText(fragment) {
      for (const child of fragment.childNodes) {
        if (child.nodeType === Node.TEXT_NODE) description.append(child.textContent);
        else if (child.nodeName === 'A' && /^https?:\/\//i.test(child.getAttribute('href') || '')) {
          const link = node('a','',child.textContent || child.href);
          link.href = child.getAttribute('href');
          link.target = '_blank';
          link.rel = 'noopener noreferrer';
          description.append(link);
        } else if (child.nodeType === Node.ELEMENT_NODE) appendText(child);
      }
    }
    appendText(tpl.content);
    info.append(description);
  }
  for (const [label,value] of [
    ['Статус',x.status],['Исполнитель',x.assignee],['Срок',x.date||'Без срока'],
    ['Оценка',fmt.format(x.estimation)+' ч'],['Системы',x.keys.systems.join(', ')],
    ['Команда',x.area],['Проект задачи',projects(x)],['Метки',x.label||'—']
  ]) info.append(node('div','pair',node('span','',label),node('b','',value)));
  if (!x.parents.length) info.append(node('p','warn','Нет родительской задачи'));
  for (const parent of x.parents) {
    const link = node('a','',parent.number+' · '+parent.name);
    link.href = taskURL(parent);
    link.target = '_blank';
    link.rel = 'noopener noreferrer';
    info.append(node('h3','','Родительская задача'),link,
      node('p','',loading?'Проверяем проекты…':projects(parent)));
    if (!loading && x.mismatch && parent.projects.length) {
      const apply = button('apply-parent-funding primary',async()=>{
        apply.disabled = true;
        const feedback = node('p','','Сохранение…');
        info.append(feedback);
        try {
          const result = await json('/tasks/'+encodeURIComponent(x.number)+'/apply-parent-funding',{
            method:'POST', headers:{'Content-Type':'application/json'},
            body:JSON.stringify({parent:parent.number,expected:x.projects,target:parent.projects})
          });
          await snapshot();
          if (result.warning) error(result.warning);
          info.append(node('p','','Проект обновлён'));
        } catch(e) { feedback.textContent = e.message; apply.disabled=false; }
      },'Применить к задаче · '+projects(parent));
      info.append(apply);
    }
  }
  if (!el('detail').open) el('detail').showModal();
}
el('detail').onclose = ()=>{ currentTask=null; };

function error(text) {
  el('error').hidden = !text;
  el('error').textContent = text;
}
async function json(url, options={}) {
  const controller = new AbortController();
  const timeout = setTimeout(()=>controller.abort(), options.method==='POST' && url.startsWith('/tasks/') ? 120000 : 30000);
  try {
    const response = await fetch(url,{cache:'no-store',signal:controller.signal,...options});
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || 'Ошибка загрузки');
    return data;
  } catch (e) {
    if (controller.signal.aborted) {
      throw new Error('Сервер не ответил вовремя. Обновите страницу, чтобы проверить состояние операции.');
    }
    throw e;
  } finally {
    clearTimeout(timeout);
  }
}
function toggleForm(open) {
  form.hidden = !open;
  el('scope').setAttribute('aria-expanded',open);
  if (!open) return;
  const today = new Date();
  const iso = d => [d.getFullYear(),String(d.getMonth()+1).padStart(2,'0'),String(d.getDate()).padStart(2,'0')].join('-');
  form.elements.start_date.value = last?.start_date || iso(new Date(today.getFullYear(),today.getMonth(),1));
  form.elements.end_date.value = last?.end_date || iso(new Date(today.getFullYear(),today.getMonth()+1,0));
  for (const box of form.querySelectorAll('[name=area]')) box.checked = last ? last.area.includes(box.value) : box.defaultChecked;
  el('validation').textContent = '';
}
el('scope').onclick = () => toggleForm(form.hidden);
document.addEventListener('pointerdown', e=>{
  if (!form.hidden && !form.contains(e.target) && !el('scope').contains(e.target)) toggleForm(false);
});
form.oninput = () => { el('validation').textContent=''; };
document.addEventListener('keydown', e=>{
  if (e.key==='Escape' && !form.hidden) { toggleForm(false); el('scope').focus(); }
});
function describe(params) {
  const n = params?.area.length;
  el('scope-count').textContent = n ? n+' '+word(n,'команда','команды','команд') : 'Команды';
  const date = s=>s.split('-').reverse().join('.');
  el('period').textContent = params?.mode==='dates' ? date(params.start_date)+' – '+date(params.end_date) : params?.label || 'Период';
  el('scope').title = params?.area.join(', ') || 'Выбрать команды и период';
}
function busy(value, initial=false) {
  loading = value;
  el('loading').hidden = !value && !el('events').textContent;
  el('phase').hidden = el('progress').hidden = !value;
  el('issues').disabled = value;
  el('scope').disabled = el('refresh').disabled = value;
  el('exportBtn').disabled = value || !rows.length;
  if (value) {
    el('log').hidden = initial;
    el('events').textContent = initial ? '' : 'Запрашиваем данные у локального сервера…';
    el('progress').removeAttribute('value');
    el('phase').textContent = rows.length ? 'Запрашиваем задачи. Пока показана предыдущая выборка.' : 'Запрашиваем задачи…';
    error('');
  }
}
async function follow(job,params) {
  busy(true);
  describe(params);
  const previous = rows;
  const previousFilters = Object.entries(filters).map(([id,f])=>[id,[...f.choices]]);
  let offset=0, revision=0;
  try {
    while (true) {
      const state = await json('/fetch-status/'+job+'?after='+offset+'&revision='+revision);
      const events = el('events');
      const followEnd = events.scrollHeight - events.clientHeight - events.scrollTop < 5;
      events.textContent = [...state.logs, state.error || state.message].filter((line,i,all)=>line && line!==all[i-1]).join('\n');
      if (followEnd) events.scrollTop = events.scrollHeight;
      if (state.status==='error') throw new Error(state.error);
      if (state.status==='done') {
        await snapshot();
        if (state.warning) error(state.warning);
        return;
      }
      const {progress_current:n,progress_total:total} = state;
      if (state.rows.length || state.reset) {
        ingest(state.rows,state.reset || !offset);
        offset = rows.length;
        revision = state.revision;
      }
      const count = total ? n+' из '+total : n;
      el('phase').textContent = (revision ? 'Сверяем родительские задачи' :
        total && n>=total ? 'Уточняем проекты' : 'Загружаем задачи')+' · '+count+
        (!offset && previous.length ? ' · Пока показана предыдущая выборка' : ' · Данные предварительные');
      if (total) { el('progress').max=total; el('progress').value=n; }
      await new Promise(resolve=>setTimeout(resolve,offset ? 550 : 280));
    }
  } catch(e) {
    el('events').textContent += '\n'+e.message;
    busy(false);
    describe(last);
    for (const [id,values] of previousFilters) {
      filters[id].choices.clear();
      values.forEach(v=>filters[id].choices.add(v));
    }
    ingest(previous,true);
    error(e.message+(previous.length?' Показана последняя полная выборка.':''));
  }
}
async function snapshot() {
  const data = await json('/api/v1/board');
  last = data.params;
  describe(last);
  loading = !!data.job_id;
  ingest(data.rows,true);
  const count = rows.filter(x=>x.mismatch).length;
  el('mismatch-count').hidden = !count;
  el('mismatch-count').textContent = count;
  if (data.job_id) return follow(data.job_id,data.pending);
  busy(false);
  if (!rows.length && !last) toggleForm(true);
}
async function start(params) {
  busy(true);
  const body = new FormData();
  for (const [key,value] of Object.entries(params)) {
    if (key==='area') value.forEach(area=>body.append(key,area));
    else body.append(key==='label' ? 'query_label' : key,value);
  }
  try {
    const data = await json('/start-fetch',{method:'POST',body});
    issues = false;
    await follow(data.job_id,params);
  } catch(e) {
    el('events').textContent += '\n'+e.message;
    busy(false);
    error(e.message);
  }
}
el('refresh').onclick = () => last ? start(last) : toggleForm(true);
form.onsubmit = e => {
  e.preventDefault();
  const body = new FormData(form), area = body.getAll('area');
  const start_date = body.get('start_date'), end_date = body.get('end_date');
  if (!area.length || start_date>end_date) {
    el('validation').textContent = !area.length ? 'Выберите хотя бы одну команду.' : 'Начальная дата позже конечной.';
    return;
  }
  toggleForm(false);
  start({mode:'dates',start_date,end_date,area});
};
busy(true,true);
snapshot().catch(e=>{ busy(false); error(e.message); });
window.addEventListener('pageshow', event=>{ if (event.persisted && !loading) snapshot().catch(e=>error(e.message)); });
