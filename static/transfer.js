'use strict';
const {rows, projects} = JSON.parse(document.getElementById('model').textContent);
const el = id => document.getElementById(id);
const projectName = id => projects[id] || id;
const sorted = values => [...new Set(values)].sort((a,b) => a.localeCompare(b,'ru'));
const selected = new Set();
let visible = [], pending = null, busy = false;

function closePickers() {
  for (const panel of document.querySelectorAll('.panel:not([hidden])')) {
    panel.hidden = true;
    panel.previousElementSibling.setAttribute('aria-expanded','false');
  }
}
function picker(id, values, title, placeholder, single=false) {
  const root = el(id), trigger = root.querySelector('.trigger'), panel = root.querySelector('.panel');
  const search = panel.querySelector('input'), list = panel.querySelector('.options');
  const choices = new Set();
  function draw() {
    list.replaceChildren();
    for (const value of values().filter(v => title(v).toLowerCase().includes(search.value.trim().toLowerCase()))) {
      const item = document.createElement('label'), box = document.createElement('input');
      box.type = single ? 'radio' : 'checkbox';
      box.name = id;
      box.checked = choices.has(value);
      item.append(box,title(value));
      list.append(item);
      box.onchange = () => {
        if (single) choices.clear();
        if (box.checked) choices.add(value); else choices.delete(value);
        const first = [...choices][0];
        const summary = choices.size ? title(first) : placeholder;
        el(id+'-value').textContent = summary + (choices.size > 1 ? '  +' + (choices.size-1) : '');
        trigger.title = [...choices].map(title).join(', ');
        if (single) { closePickers(); trigger.focus(); counts(); }
        else { selected.clear(); render(); }
      };
    }
    if (!list.childElementCount) list.textContent = 'Совпадений нет';
  }
  el(id+'-value').textContent = placeholder;
  trigger.onclick = () => {
    const opening = panel.hidden;
    closePickers();
    if (opening) {
      search.value = ''; draw(); panel.hidden = false;
      trigger.setAttribute('aria-expanded','true'); search.focus();
    }
  };
  search.oninput = draw;
  root.onkeydown = event => {
    if (event.key === 'Escape' && !panel.hidden) { closePickers(); trigger.focus(); }
  };
  root.onfocusout = event => { if (!root.contains(event.relatedTarget)) closePickers(); };
  return choices;
}
document.addEventListener('pointerdown', e => { if (!e.target.closest('.picker')) closePickers(); });
const people = picker('assignee',()=>sorted(rows.map(r=>r.assignee || '')),v=>v || 'Без исполнителя','Все исполнители');
const sources = picker('source',()=>['-', ...[...new Set(rows.flatMap(r=>r.projects))].sort((a,b)=>projectName(a).localeCompare(projectName(b),'ru'))],v=>v==='-'?'Без проекта':projectName(v),'Все проекты');
const systems = picker('systems',()=>sorted(rows.flatMap(r=>r.systems)),v=>v,'Все системы');
const target = picker('target',()=>Object.keys(projects).sort((a,b)=>projectName(a).localeCompare(projectName(b),'ru')),projectName,'Выберите проект',true);
function counts() {
  el('found').textContent = 'Найдено задач: '+visible.length;
  el('count').textContent = 'Выбрано задач: '+selected.size;
  document.querySelector('.actions').hidden = !selected.size;
  el('all').checked = visible.length > 0 && selected.size === visible.length;
  el('all').indeterminate = selected.size > 0 && selected.size < visible.length;
  el('all').disabled = busy || !visible.length;
  el('move').disabled = busy || !selected.size || !target.size;
}
function render() {
  const term = el('search').value.trim().toLowerCase();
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
    for (const value of [row.number,row.name,row.assignee,row.systems.join(', '),row.projects.map(projectName).join(', ') || 'Без проекта']) tr.insertCell().textContent=value;
  }
  el('empty').hidden=!!visible.length; counts();
}
el('search').oninput=()=>{ selected.clear(); render(); };
el('all').onchange=()=>{ selected.clear(); if (el('all').checked) visible.forEach(r=>selected.add(r.number)); render(); };
function lock(value) {
  busy=value;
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
  el('outcome').textContent='Идёт перенос…';
  try {
    const data=await post(location.pathname,payload), messages=[];
    for (const row of batch) {
      const error=data.results[row.number];
      if (error === null) { row.projects=[payload.project]; selected.delete(row.number); }
      messages.push(row.number+' — '+(error || 'перенесена'));
    }
    el('outcome').textContent=messages.concat(data.warning || []).join('\n');
  } catch(error) { el('outcome').textContent=error.message+' Загрузите актуальные данные перед повтором.'; }
  finally { lock(false); }
};
render();
