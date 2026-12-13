'use strict';
const {rows, projects} = JSON.parse(document.getElementById('model').textContent);
const projectName = id => projects[id] || id;
const sorted = values => [...new Set(values)].sort((a,b) => a.localeCompare(b,'ru'));
const selected = new Set();
let visible = [], pending = null, busy = false;

function filterChanged() {
  selected.clear();
  render();
}
const personFilter = picker('assignee',()=>sorted(rows.map(r=>r.assignee || '')),v=>v || 'Без исполнителя','Все исполнители',filterChanged);
const sourceFilter = picker('source',()=>['-', ...[...new Set(rows.flatMap(r=>r.projects))].sort((a,b)=>projectName(a).localeCompare(projectName(b),'ru'))],v=>v==='-'?'Без проекта':projectName(v),'Все проекты',filterChanged);
const systemFilter = picker('systems',()=>sorted(rows.flatMap(r=>r.systems)),v=>v,'Все системы',filterChanged);
const target = picker('target',()=>Object.keys(projects).sort((a,b)=>projectName(a).localeCompare(projectName(b),'ru')),projectName,'Выберите проект',counts,true).choices;
const filters = [personFilter,sourceFilter,systemFilter];
const [people,sources,systems] = filters.map(filter => filter.choices);
el('reset').onclick = () => {
  for (const filter of filters) { filter.choices.clear(); filter.summary(); }
  el('search').value = '';
  filterChanged();
};
const daysFormat = new Intl.NumberFormat('ru-RU', {maximumFractionDigits: 4});
const secondsPerDay = 28800;
const effort = row => Math.max(0, Math.round(Number(row.seconds) || 0));
const formatDays = seconds => daysFormat.format(seconds / secondsPerDay);
function goalSeconds() {
  return Number(el('day-goal').value.trim().replace(',', '.')) * secondsPerDay;
}

// Keep one predecessor for each reachable sum below the goal. A sum above
// the goal can only get farther away when another positive estimate is added.
function closestTasks(candidates, goal) {
  const rated = candidates.filter(row => effort(row) > 0);
  if (rated.reduce((total,row) => total + effort(row), 0) <= goal) return rated;
  const paths = new Map([[0, null]]);
  let best = 0, bestPath = null;
  for (const row of rated) {
    const seconds = effort(row);
    for (const [sum, path] of Array.from(paths)) {
      const next = sum + seconds;
      if (paths.has(next)) continue;
      const distance = Math.abs(next - goal);
      const bestDistance = Math.abs(best - goal);
      if (distance < bestDistance || (distance === bestDistance && next < best)) {
        best = next;
        bestPath = {row, path};
      }
      if (next < goal) paths.set(next, {row, path});
      if (best === goal) break;
    }
    if (best === goal) break;
  }
  const picked = [];
  for (let node = bestPath; node; node = node.path) picked.push(node.row);
  return picked;
}
function counts() {
  const total = visible.reduce((sum,row) => sum + effort(row), 0);
  const seconds = visible.reduce((sum,row) => sum + (selected.has(row.number) ? effort(row) : 0), 0);
  el('found').textContent = 'Найдено задач: '+visible.length+' · '+formatDays(total)+' ч.д.';
  const goal = goalSeconds();
  const valid = el('day-goal').validity.valid && Number.isFinite(goal) && goal > 0;
  let result = 'Выбрано задач: '+selected.size+' · '+formatDays(seconds)+' ч.д.';
  if (valid) {
    const delta = seconds - goal;
    result += Math.abs(delta) < 1e-8 ? ' · точно по цели' :
      (delta > 0 ? ' · сверх цели ' : ' · до цели ') + formatDays(Math.abs(delta))+' ч.д.';
  }
  el('found').classList.toggle('has-selection', selected.size > 0);

  el('day-result').textContent = valid ? result.split(' · ').at(-1) : '';
  el('pick-days').disabled = busy || !valid || !visible.length;
  el('count').textContent = 'Выбрано задач · '+selected.size+'　'+formatDays(seconds)+' чел.-дн.';
  document.querySelector('.actions').hidden = !selected.size;
  el('all').checked = visible.length > 0 && selected.size === visible.length;
  el('all').indeterminate = selected.size > 0 && selected.size < visible.length;
  el('all').disabled = busy || !visible.length;
  el('move').disabled = busy || !selected.size || !target.size;
}
function render() {
  const term = el('search').value.trim().toLowerCase();
  el('reset').hidden = !term && !filters.some(f=>f.choices.size);
  visible = rows.filter(r => (!people.size || people.has(r.assignee || ''))
    && (!systems.size || r.systems.some(v=>systems.has(v)))
    && (!sources.size || (r.projects.length ? r.projects.some(v=>sources.has(v)) : sources.has('-')))
    && (r.name || '').toLowerCase().includes(term));
  const body = document.querySelector('tbody');
  body.replaceChildren();
  for (const row of visible) {
    const tr = body.insertRow(), box = document.createElement('input');
    box.type='checkbox'; box.checked=selected.has(row.number); box.disabled=busy;
    box.setAttribute('aria-label','Выбрать '+row.number);
    box.onchange=()=>{ if (box.checked) selected.add(row.number); else selected.delete(row.number); counts(); };
    tr.insertCell().append(box);
    const link = document.createElement('a');
    link.href = row.url;
    link.textContent = row.number;
    link.target = '_blank';
    link.rel = 'noopener noreferrer';
    tr.insertCell().append(link);
    for (const value of [row.name,row.assignee,row.systems.join(', '),row.projects.map(projectName).join(', ') || 'Без проекта',effort(row) ? formatDays(effort(row)) : '—']) tr.insertCell().textContent=value;
  }
  el('empty').hidden=!!visible.length; counts();
}
el('day-goal').oninput = counts;
el('day-picker').onsubmit = event => {
  event.preventDefault();
  if (el('pick-days').disabled) return;
  const picked = closestTasks(visible, goalSeconds());
  selected.clear();
  picked.forEach(row => selected.add(row.number));
  render();
};
el('search').oninput=()=>{ selected.clear(); render(); };
el('all').onchange=()=>{ selected.clear(); if (el('all').checked) visible.forEach(r=>selected.add(r.number)); render(); };
function lock(value) {
  busy=value;
  el('day-picker').inert=value;
  el('reset').disabled=value;
  document.querySelector('.filters').inert=value;
  document.querySelector('.actions').inert=value;
  render();
}
async function post(path,payload) {
  const response=await fetch(path,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});
  const data=await response.json();
  if (!response.ok) throw new Error(data.error || 'Ошибка запроса');
  return data;
}
el('move').onclick=async()=>{
  if (busy) return;
  const [project]=target, batch=visible.filter(r=>selected.has(r.number));
  const payload={project,selected:Object.fromEntries(batch.map(r=>[r.number,r.projects]))};
  lock(true);
  try {
    const data=await post(location.pathname+'/preview',payload);
    if (!data.requests.length) {
      el('outcome').textContent='У всех выбранных задач уже установлен этот проект.'; lock(false); return;
    }
    pending={payload,batch};
    el('heading').textContent='Перенести задачи в «'+projectName(project)+'»?';
    el('description').textContent='Текущие проекты: '+sorted(batch.flatMap(r=>r.projects.length?r.projects.map(projectName):['Без проекта'])).join(', ')+'. Список проектов будет заменён. Задач к изменению: '+data.requests.length+'.';
    el('requests').textContent=data.requests.map(r=>r.method+' '+r.url+'\nContent-Type: '+r.headers['Content-Type']+'\n\n'+JSON.stringify(r.json,null,2)).join('\n\n');
    el('confirm').textContent='Перенести ('+data.requests.length+')';
    el('dialog').showModal();
  } catch(error) { pending=null; el('outcome').textContent=error.message; lock(false); }
};
el('cancel').onclick=()=>el('dialog').close();
el('dialog').onclose=()=>{ if (pending) {pending=null; lock(false); el('move').focus();} };
el('confirm').onclick=async()=>{
  if (!pending) return;
  const {payload,batch}=pending; pending=null; el('dialog').close();
  const byNumber = new Map(batch.map(row => [row.number,row]));
  const events = el('events');
  events.replaceChildren();
  el('journal').open = false;
  el('progress').hidden = false;
  el('last-error').hidden = true;
  el('outcome').textContent = '';
  el('phase').textContent = 'Подготовка переноса…';
  el('progress').scrollIntoView({block:'nearest'});
  let processed = 0, failed = 0, unchanged = 0, ended = false;
  function totals() {
    el('totals').textContent = `Обработано ${processed} из ${batch.length} · Успешно ${processed-failed-unchanged} · Ошибок ${failed}`
      + (unchanged ? ' · Без изменений '+unchanged : '');
  }
  function log(time, message) {
    const follow = events.scrollHeight - events.clientHeight - events.scrollTop < 4;
    const li = document.createElement('li');
    li.textContent = time+'  '+message;
    events.append(li);
    if (follow && el('journal').open) events.scrollTop = events.scrollHeight;
  }
  function onEvent(event) {
    if (event.kind === 'current') {
      el('phase').textContent = 'Переносим '+event.number+'…';
    } else if (event.kind === 'result') {
      processed++;
      if (event.error) {
        failed++;
        el('last-error').textContent = 'Последняя ошибка: '+event.number+' — '+event.error;
        el('last-error').hidden = false;
      } else {
        if (event.unchanged) unchanged++;
        byNumber.get(event.number).projects = [payload.project];
        selected.delete(event.number);
      }
      log(event.time,event.number+' — '+(event.error || (event.unchanged ? 'проект уже установлен' : 'перенесена')));
      totals();
    } else if (event.kind === 'end') {
      ended = true;
      el('phase').textContent = event.error ? 'Перенос прерван' : failed ? 'Завершено с ошибками' : 'Перенос завершён';
      el('outcome').textContent = event.error || event.warning || '';
      log(event.time,el('phase').textContent+' '+el('outcome').textContent);
    }
  }
  totals();
  try {
    const response = await fetch(location.pathname+'?progress=1',{
      method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(payload)
    });
    if (!response.ok) throw new Error('HTTP '+response.status);
    const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
    let buffer = '';
    while (!ended) {
      const {value,done} = await reader.read();
      if (done) throw new Error('Поток журнала прерван');
      const lines = (buffer+value).split('\n');
      buffer = lines.pop();
      for (const line of lines) onEvent(JSON.parse(line));
    }
  } catch(error) {
    el('phase').textContent = 'Итог переноса не подтверждён';
    el('outcome').textContent = error.message+'. Обновите данные из Сферы перед повтором.';
    log(new Date().toLocaleTimeString('ru-RU'),el('outcome').textContent);
  } finally { lock(false); }
};
render();
