'use strict';
const el = id => document.getElementById(id);
function icon(name, size=17) {
  const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  const use = document.createElementNS(svg.namespaceURI, 'use');
  svg.classList.add('icon');
  svg.setAttribute('width', size);
  svg.setAttribute('height', size);
  svg.setAttribute('aria-hidden', 'true');
  use.setAttribute('href', '/static/icons.svg#'+name);
  svg.append(use);
  return svg;
}

const root = document.documentElement;
const narrow = matchMedia('(max-width: 820px)');
const shade = document.querySelector('.shade');
function syncSide() {
  const open = narrow.matches ? root.classList.contains('drawer') : !root.classList.contains('closed');
  shade.hidden = !narrow.matches || !open;
  el('side').setAttribute('aria-expanded', open);
  el('side').title = open ? 'Закрыть панель' : 'Открыть панель';
  el('side').setAttribute('aria-label', el('side').title);
}
el('side').onclick = () => {
  if (narrow.matches) root.classList.toggle('drawer');
  else {
    root.classList.toggle('closed');
    try { localStorage.setItem('sidebar', root.classList.contains('closed') ? 'closed' : 'open'); } catch {}
  }
  syncSide();
  if (!shade.hidden) el('sidebar').querySelector('a').focus();
};
shade.onclick = () => { root.classList.remove('drawer'); syncSide(); el('side').focus(); };
document.addEventListener('keydown', e => { if (e.key === 'Escape' && !shade.hidden) shade.click(); });
narrow.addEventListener('change', () => { root.classList.remove('drawer'); syncSide(); });
syncSide();
el('theme').value = root.dataset.theme || 'compact';
el('theme').onchange = e => {
  root.dataset.theme = e.target.value;
  try { localStorage.setItem('kanbanTheme', root.dataset.theme); } catch {}
};

document.querySelectorAll('[data-close]').forEach(btn => btn.onclick = () => btn.closest('dialog').close());
if (el('exportForm')) {
  el('exportBtn').onclick = () => el('export').showModal();
  const form = el('exportForm');
  form.onsubmit = e => {
    const keys = [...form.querySelectorAll('input:checked')].map(box => box.value);
    if (!keys.length) { e.preventDefault(); alert('Выберите хотя бы одно поле'); return; }
    form.elements.fields.value = keys.join(',');
    el('export').close();
  };
}

function closePickers() {
  for (const panel of document.querySelectorAll('.picker .panel:not([hidden])')) {
    panel.hidden = true;
    panel.previousElementSibling.setAttribute('aria-expanded','false');
  }
}
document.addEventListener('pointerdown', e => { if (!e.target.closest('.picker')) closePickers(); });

function picker(id, values, title, placeholder, onChange, single=false) {
  const field = el(id), trigger = field.querySelector('.trigger'), panel = field.querySelector('.panel');
  const search = panel.querySelector('input'), list = panel.querySelector('.options');
  const choices = new Set();
  function summary() {
    const labels = [...choices].map(title);
    el(id+'-value').textContent = labels[0] || placeholder;
    const extra = el(id+'-extra');
    extra.hidden = choices.size < 2;
    extra.textContent = extra.hidden ? '' : '+' + (choices.size-1);
    trigger.title = labels.join(', ');
    trigger.classList.toggle('chosen', !!choices.size && !single);
  }
  function draw() {
    list.replaceChildren();
    const term = search.value.trim().toLowerCase();
    for (const value of values().filter(v => title(v).toLowerCase().includes(term))) {
      const item = document.createElement('label'), box = document.createElement('input');
      box.type = single ? 'radio' : 'checkbox';
      box.name = id;
      box.checked = choices.has(value);
      item.append(box,title(value));
      list.append(item);
      box.onchange = () => {
        if (single) choices.clear();
        if (box.checked) choices.add(value); else choices.delete(value);
        summary();
        if (single) done();
        onChange();
      };
    }
    if (!list.childElementCount) list.textContent = 'Совпадений нет';
  }
  function done() { closePickers(); trigger.focus(); }
  if (!single) {
    field.querySelector('.done').onclick = done;
    field.querySelector('.clear').onclick = () => { choices.clear(); draw(); summary(); onChange(); };
  }
  trigger.onclick = () => {
    const opening = panel.hidden;
    closePickers();
    if (opening) {
      search.value = ''; draw(); panel.hidden = false;
      trigger.setAttribute('aria-expanded','true'); search.focus({preventScroll:true});
      panel.scrollIntoView({block:'nearest'});
    }
  };
  search.oninput = draw;
  field.onkeydown = event => { if (event.key === 'Escape' && !panel.hidden) done(); };
  field.onfocusout = event => { if (!field.contains(event.relatedTarget)) closePickers(); };
  summary();
  return {choices, summary, draw, panel};
}
