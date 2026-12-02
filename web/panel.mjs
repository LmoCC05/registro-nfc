const $ = (selector) => document.querySelector(selector);
let user = null;
let people = [];
let page = 1;
let filters = new URLSearchParams();

function notice(text = '', error = false) {
  const box = $('#message');
  box.textContent = text;
  box.hidden = !text;
  box.classList.toggle('error', error);
}

async function api(path, method = 'GET', body) {
  const response = await fetch(`/api${path}`, {
    method,
    headers: body === undefined ? {} : {'Content-Type': 'application/json'},
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (response.status === 204) return;
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    if (response.status === 401 && path !== '/sesion') showSession(null);
    throw new Error(typeof data.detail === 'string' ? data.detail : 'No se pudo completar la solicitud. Revisa los datos e inténtalo otra vez.');
  }
  return data;
}

function options(select, items, placeholder) {
  const previous = select.value;
  select.replaceChildren(new Option(placeholder, ''));
  for (const [value, label] of items) select.append(new Option(label, value));
  if ([...select.options].some((option) => option.value === previous)) select.value = previous;
}

function view(name) {
  document.querySelectorAll('.view').forEach((panel) => { panel.hidden = panel.id !== name; });
  document.querySelectorAll('[data-view]').forEach((button) => {
    if (button.dataset.view === name) button.setAttribute('aria-current', 'page');
    else button.removeAttribute('aria-current');
  });
}

function showSession(session) {
  user = session;
  $('#login').hidden = Boolean(user);
  $('#dashboard').hidden = !user;
  $('#account').hidden = !user;
  $('#profile').textContent = user ? `${user.usuario} · ${user.rol}` : '';
  document.querySelectorAll('.admin').forEach((element) => { element.hidden = user?.rol !== 'administrador'; });
  $('#record-rows').replaceChildren();
  $('#card-list').replaceChildren();
  $('#person-list').replaceChildren();
  $('#filters').reset();
  filters = new URLSearchParams();
  if (user) view('history');
}

async function loadPeople() {
  people = await api('/personas');
  const entries = people.map((person) => [person.id, person.activa === false ? `${person.nombre} (baja)` : person.nombre]);
  options($('#filter-person'), entries, 'Todas las personas');
  options($('#card-person'), activePeople(), 'Sin asignar');
  $('#person-list').replaceChildren(...people.map((person) => {
    const item = document.createElement('li');
    const name = document.createElement('span');
    const active = person.activa !== false;
    name.textContent = active ? person.nombre : `${person.nombre} (baja)`;
    const status = document.createElement('button');
    status.type = 'button';
    status.className = 'secondary';
    status.textContent = active ? 'Dar de baja' : 'Reactivar';
    status.setAttribute('aria-label', `${status.textContent} a ${person.nombre}`);
    status.addEventListener('click', action(async () => {
      if (active && !confirm(`¿Dar de baja a ${person.nombre}? Sus tarjetas se desactivarán y el historial quedará disponible.`)) return;
      await api(`/personas/${person.id}`, 'PATCH', {activa: !active});
      await loadPeople();
      await loadCards();
      notice(active ? 'Persona dada de baja y tarjetas retiradas.' : 'Persona reactivada. Ya puedes asignarle una tarjeta.');
    }));
    item.append(name, status);
    return item;
  }));
}

function activePeople() {
  return people.filter((person) => person.activa !== false).map((person) => [person.id, person.nombre]);
}

async function loadCards() {
  const cards = await api('/tarjetas');
  const entries = activePeople();
  const list = $('#card-list');
  list.replaceChildren();
  $('#no-cards').hidden = cards.length > 0;
  for (const card of cards) {
    const form = document.createElement('form');
    form.className = 'row card-row';
    const name = document.createElement('strong');
    name.textContent = card.identificador_nfc;
    const personLabel = document.createElement('label');
    personLabel.textContent = 'Persona asignada';
    const select = document.createElement('select');
    options(select, entries, 'Sin asignar');
    select.value = card.persona_id ?? '';
    personLabel.append(select);
    const checkLabel = document.createElement('label');
    checkLabel.className = 'check';
    const check = document.createElement('input');
    check.type = 'checkbox';
    check.checked = card.activa;
    checkLabel.append(check, 'Activa');
    const save = document.createElement('button');
    save.textContent = 'Guardar';
    save.className = 'secondary';
    form.append(name, personLabel, checkLabel, save);
    if (card.activa || card.persona_id !== null) {
      const retire = document.createElement('button');
      retire.type = 'button';
      retire.className = 'secondary';
      retire.textContent = 'Retirar tarjeta';
      retire.setAttribute('aria-label', `Retirar tarjeta ${card.identificador_nfc}`);
      retire.addEventListener('click', action(async () => {
        if (!confirm(`¿Retirar la tarjeta ${card.identificador_nfc}? Se desactivará y quedará sin asignar.`)) return;
        await api(`/tarjetas/${card.id}`, 'PATCH', {persona_id: null, activa: false});
        await loadCards();
        notice('Tarjeta retirada. Sus marcaciones anteriores siguen disponibles.');
      }));
      form.append(retire);
    }
    list.append(form);
    submit(form, async () => {
      await api(`/tarjetas/${card.id}`, 'PATCH', {persona_id: Number(select.value) || null, activa: check.checked});
      await loadCards();
      notice('Tarjeta actualizada.');
    });
  }
  const available = cards.filter((card) => card.activa && card.persona_id !== null);
  options($('#simulate-card'), available.map((card) => [card.identificador_nfc, card.identificador_nfc]),
    available.length ? 'Selecciona una tarjeta' : 'No hay tarjetas activas y asignadas');
  $('#simulate-form button').disabled = !available.length;
}

async function loadHistory(requestedPage = 1) {
  const query = new URLSearchParams(filters);
  query.set('pagina', requestedPage);
  const result = await api(`/registros?${query}`);
  $('#export').href = `/api/reportes/registros.csv?${filters}`;
  $('#record-rows').replaceChildren(...result.registros.map((row) => {
    const tr = document.createElement('tr');
    const time = row.hora_santiago.replace('T', ' ').slice(0, 19);
    for (const value of [row.persona, row.identificador_nfc, row.tipo, time, row.lector_id]) {
      tr.insertCell().textContent = value;
    }
    return tr;
  }));
  page = requestedPage;
  $('#empty').hidden = result.registros.length > 0;
  $('#page').textContent = `Página ${page}`;
  $('#previous').disabled = page === 1;
  $('#next').disabled = !result.hay_mas;
}

async function start(session) {
  showSession(session);
  await loadPeople();
  await loadHistory();
  if (user?.rol === 'administrador') await loadCards();
}

function action(callback) {
  return async (event) => {
    event.preventDefault();
    notice();
    const button = event.submitter || (event.currentTarget instanceof HTMLButtonElement ? event.currentTarget : null);
    if (button) button.disabled = true;
    try {
      await callback(event);
    } catch (error) {
      notice(error.message, true);
    } finally {
      if (button && !['previous', 'next'].includes(button.id)) button.disabled = false;
      if (button && ['previous', 'next'].includes(button.id) && $('#message').classList.contains('error')) button.disabled = false;
    }
  };
}

function submit(form, callback) {
  form.addEventListener('submit', action(() => callback(Object.fromEntries(new FormData(form)))));
}

for (const button of document.querySelectorAll('[data-view]')) {
  button.addEventListener('click', action(async () => {
    view(button.dataset.view);
    if (button.dataset.view === 'history') await loadHistory(page);
  }));
}

submit($('#login-form'), async (data) => {
  const session = await api('/sesion', 'POST', data);
  $('#login-form').reset();
  await start(session);
});
$('#logout').addEventListener('click', action(async () => {
  await api('/sesion', 'DELETE');
  showSession(null);
}));
submit($('#filters'), async (data) => {
  const previous = filters;
  filters = new URLSearchParams(Object.entries(data).filter(([, value]) => value));
  try { await loadHistory(); } catch (error) { filters = previous; throw error; }
});
$('#clear-filters').addEventListener('click', action(async () => {
  $('#filters').reset();
  filters = new URLSearchParams();
  await loadHistory();
}));
$('#previous').addEventListener('click', action(() => loadHistory(page - 1)));
$('#next').addEventListener('click', action(() => loadHistory(page + 1)));
submit($('#person-form'), async (data) => {
  await api('/personas', 'POST', data);
  $('#person-form').reset();
  await loadPeople();
  await loadCards();
  notice('Persona agregada.');
});
submit($('#card-form'), async (data) => {
  await api('/tarjetas', 'POST', {...data, persona_id: Number(data.persona_id) || null});
  $('#card-form').reset();
  await loadCards();
  notice('Tarjeta agregada.');
});
submit($('#simulate-form'), async (data) => {
  await api('/registros/simular', 'POST', {...data, lector_id: 'SIMULADOR', evento_id: crypto.randomUUID()});
  notice('Marcación simulada guardada en el historial.');
});

try {
  await start(await api('/sesion'));
} catch (error) {
  if (!user) showSession(null);
  if (error.message !== 'Inicia sesión para continuar.') notice(error.message, true);
}
