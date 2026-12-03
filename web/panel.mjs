const $ = (selector) => document.querySelector(selector);
const PERSON_TYPES = {residente: 'Residente', visitante: 'Visitante'};
let user = null;
let people = [];
let cards = [];
let page = 1;
let filters = new URLSearchParams();
let writingTimer = null;

// Refresco automático del historial
const REFRESH_MS = 5000;
let historySeq = 0;       // descarta respuestas viejas si llega otra consulta después
let knownIds = null;      // marcaciones ya mostradas, para resaltar las nuevas
let shownSignature = '';  // contenido mostrado; si no cambia, la tabla no se redibuja
let lastUpdate = 0;
let lastAttempt = 0;
let refreshFailed = false;
let autoBusy = false;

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
  $('#person-rows').replaceChildren();
  $('#filters').reset();
  filters = new URLSearchParams();
  cards = [];
  page = 1;
  knownIds = null;
  shownSignature = '';
  lastUpdate = 0;
  refreshFailed = false;
  renderRefreshStatus();
  clearTimeout(writingTimer);
  $('#writing').hidden = true;
  if (user) view('history');
}

function fullName(person) {
  return [person.nombre, person.apellido].filter(Boolean).join(' ');
}

function personLabel(person) {
  const name = person.rut ? `${fullName(person)} · ${person.rut}` : fullName(person);
  return person.activa === false ? `${name} (inactiva)` : name;
}

function smallButton(text, label, handler, className = 'secondary') {
  const button = document.createElement('button');
  button.type = 'button';
  button.className = className;
  button.textContent = text;
  button.setAttribute('aria-label', label);
  button.addEventListener('click', handler);
  return button;
}

// ---------- Personas ----------

function personRow(person) {
  const row = document.createElement('tr');
  const active = person.activa !== false;
  const owned = cards.filter((card) => card.persona_id === person.id).map((card) => card.identificador_nfc);
  const values = [
    active ? fullName(person) : `${fullName(person)} (inactiva)`,
    person.rut || '—',
    person.departamento || '—',
    PERSON_TYPES[person.tipo] ?? person.tipo,
    owned.length ? owned.join(', ') : 'Sin tarjeta',
  ];
  for (const value of values) row.insertCell().textContent = value;
  const actions = document.createElement('div');
  actions.className = 'actions';
  if (active) {
    actions.append(smallButton('Grabar tarjeta', `Grabar una tarjeta para ${fullName(person)}`, action(() => startWriting(person.id))));
  } else {
    actions.append(smallButton('Reactivar', `Reactivar a ${fullName(person)}`, action(async () => {
      await api(`/personas/${person.id}`, 'PATCH', {activa: true});
      await loadPeople();
      notice('Persona reactivada. Ya puedes grabarle una tarjeta.');
    })));
  }
  actions.append(smallButton('Editar', `Editar a ${fullName(person)}`, () => {
    const editor = personEditor(person);
    row.replaceWith(editor);
    editor.querySelector('input').focus();
  }));
  actions.append(smallButton('Eliminar', `Eliminar a ${fullName(person)}`, action(async () => {
    if (!confirm(`¿Eliminar a ${fullName(person)}?\n\nSe borrarán sus datos, sus tarjetas y todas sus marcaciones del historial. Esta acción no se puede deshacer.`)) return;
    await api(`/personas/${person.id}`, 'DELETE');
    await loadPeople();
    await loadCards();
    notice(`${fullName(person)} fue eliminada junto con sus tarjetas y marcaciones.`);
  }), 'danger'));
  row.insertCell().append(actions);
  return row;
}

function personFields(form, person = {}) {
  const fields = [
    ['tipo', 'Tipo', 'select'], ['rut', 'RUT', 'text', true, 12], ['nombre', 'Nombre', 'text', true, 120],
    ['apellido', 'Apellido', 'text', false, 120], ['departamento', 'Departamento', 'text', false, 120],
  ];
  for (const [name, text, kind, required, max] of fields) {
    const label = document.createElement('label');
    let input;
    if (kind === 'select') {
      input = document.createElement('select');
      for (const [value, title] of Object.entries(PERSON_TYPES)) input.append(new Option(title, value));
      input.value = person.tipo ?? 'residente';
    } else {
      input = document.createElement('input');
      input.value = person[name] ?? '';
      input.maxLength = max;
      input.required = required;
    }
    input.name = name;
    label.append(text, input);
    form.append(label);
  }
}

function personEditor(person) {
  const row = document.createElement('tr');
  const cell = row.insertCell();
  cell.colSpan = 6;
  const form = document.createElement('form');
  form.className = 'person-grid';
  personFields(form, person);
  const buttons = document.createElement('div');
  buttons.className = 'actions';
  const save = document.createElement('button');
  save.textContent = 'Guardar';
  buttons.append(save, smallButton('Cancelar', `Cancelar la edición de ${fullName(person)}`, () => row.replaceWith(personRow(person))));
  form.append(buttons);
  submit(form, async (data) => {
    await api(`/personas/${person.id}`, 'PATCH', data);
    await loadPeople();
    await loadCards();
    notice('Datos actualizados. Si cambiaste el nombre, usa Grabar tarjeta para actualizar los datos grabados en la tarjeta.');
  });
  cell.append(form);
  return row;
}

function renderPeople() {
  $('#person-rows').replaceChildren(...people.map(personRow));
  $('#no-people').hidden = people.length > 0;
}

async function loadPeople() {
  people = await api('/personas');
  options($('#filter-person'), people.map((person) => [person.id, personLabel(person)]), 'Todas las personas');
  renderPeople();
}

function activePeople() {
  return people.filter((person) => person.activa !== false).map((person) => [person.id, personLabel(person)]);
}

// ---------- Grabación de tarjetas ----------

function stopWriting() {
  clearTimeout(writingTimer);
  writingTimer = null;
  $('#writing').hidden = true;
}

async function startWriting(personId) {
  const state = await api('/grabacion', 'POST', {persona_id: personId});
  await showWriting(state);
}

async function showWriting(state) {
  clearTimeout(writingTimer);
  if (state.estado === 'esperando' || state.estado === 'escribiendo') {
    $('#writing').hidden = false;
    $('#writing-text').textContent = state.estado === 'esperando'
      ? `Acerca la tarjeta de ${state.persona} al lector y mantenla ahí (${state.segundos_restantes} s).`
      : `Grabando los datos de ${state.persona} en la tarjeta ${state.identificador_nfc}. No la retires.`;
    writingTimer = setTimeout(() => api('/grabacion').then(showWriting).catch((error) => {
      stopWriting();
      notice(error.message, true);
    }), 1000);
    return;
  }
  stopWriting();
  if (state.estado === 'completada') {
    await loadCards();
    notice(state.mensaje);
  } else if (state.estado === 'error' || state.estado === 'expirada') {
    await loadCards();
    notice(`${state.mensaje} Puedes reintentar con Grabar tarjeta.`, true);
  }
}

// ---------- Tarjetas ----------

function shortDate(value) {
  const [year, month, day] = value.split('-');
  return `${day}-${month}-${year}`;
}

function cardStatus(card) {
  if (card.bloqueada) return `Bloqueada por inactividad desde el ${shortDate(card.bloqueo_el)}.`;
  if (card.ultimo_uso) {
    const used = new Date(card.ultimo_uso).toLocaleString('es-CL', {timeZone: 'America/Santiago', dateStyle: 'short', timeStyle: 'short'});
    return `Último uso: ${used} · se bloquea el ${shortDate(card.bloqueo_el)} si no se vuelve a usar.`;
  }
  if (card.activa && card.persona_id === null) return 'Sin asignar: elige una persona y guarda.';
  return 'Sin uso todavía: el plazo de inactividad parte con el primer uso.';
}

async function loadCards() {
  cards = await api('/tarjetas');
  const entries = activePeople();
  const list = $('#card-list');
  list.replaceChildren();
  $('#no-cards').hidden = cards.length > 0;
  for (const card of cards) {
    const form = document.createElement('form');
    form.className = 'row card-row';
    const name = document.createElement('strong');
    name.textContent = card.identificador_nfc;
    const personLabelElement = document.createElement('label');
    personLabelElement.textContent = 'Persona asignada';
    const select = document.createElement('select');
    options(select, entries, 'Sin asignar');
    select.value = card.persona_id ?? '';
    personLabelElement.append(select);
    const checkLabel = document.createElement('label');
    checkLabel.className = 'check';
    const check = document.createElement('input');
    check.type = 'checkbox';
    check.checked = card.activa;
    checkLabel.append(check, 'Activa');
    const save = document.createElement('button');
    save.textContent = 'Guardar';
    save.className = 'secondary';
    form.append(name, personLabelElement, checkLabel, save);
    if (card.activa || card.persona_id !== null) {
      form.append(smallButton('Retirar tarjeta', `Retirar tarjeta ${card.identificador_nfc}`, action(async () => {
        if (!confirm(`¿Retirar la tarjeta ${card.identificador_nfc}? Se desactivará y quedará sin asignar.`)) return;
        await api(`/tarjetas/${card.id}`, 'PATCH', {persona_id: null, activa: false});
        await loadCards();
        notice('Tarjeta retirada. Sus marcaciones anteriores siguen disponibles.');
      })));
    }
    if (card.bloqueada) {
      form.append(smallButton('Rehabilitar', `Rehabilitar tarjeta ${card.identificador_nfc}`, action(async () => {
        await api(`/tarjetas/${card.id}/rehabilitar`, 'POST');
        await loadCards();
        notice('Tarjeta rehabilitada. El plazo de inactividad vuelve a partir con el próximo uso.');
      })));
    }
    const status = document.createElement('p');
    status.className = 'card-status';
    status.textContent = cardStatus(card);
    form.append(status);
    list.append(form);
    submit(form, async () => {
      await api(`/tarjetas/${card.id}`, 'PATCH', {persona_id: Number(select.value) || null, activa: check.checked});
      await loadCards();
      notice('Tarjeta actualizada.');
    });
  }
  renderPeople();
}

// ---------- Historial ----------

function elapsed(ms) {
  const seconds = Math.round(ms / 1000);
  if (seconds < 5) return 'recién';
  if (seconds < 60) return `hace ${seconds} s`;
  if (seconds < 3600) return `hace ${Math.floor(seconds / 60)} min`;
  const time = new Date(Date.now() - ms).toLocaleTimeString('es-CL', {hour: '2-digit', minute: '2-digit'});
  return `a las ${time}`;
}

function renderRefreshStatus() {
  const status = $('#refresh-status');
  status.classList.toggle('error', refreshFailed);
  if (!lastUpdate) {
    status.textContent = refreshFailed ? 'Sin conexión con el servidor.' : '';
    return;
  }
  const ago = elapsed(Date.now() - lastUpdate);
  if (refreshFailed) status.textContent = `Sin conexión con el servidor. Última actualización ${ago}.`;
  else if (page > 1) status.textContent = `Actualizado ${ago} · automático en pausa fuera de la página 1`;
  else status.textContent = `Actualizado ${ago} · se actualiza cada 5 s`;
}

// highlight: resalta las marcaciones que no estaban en la lista anterior (misma página y filtros).
async function loadHistory(requestedPage = 1, highlight = false) {
  const seq = ++historySeq;
  const query = new URLSearchParams(filters);
  query.set('pagina', requestedPage);
  lastAttempt = Date.now();
  let result;
  try {
    result = await api(`/registros?${query}`);
  } catch (error) {
    if (seq === historySeq) {
      refreshFailed = true;
      renderRefreshStatus();
    }
    throw error;
  }
  if (seq !== historySeq) return;
  lastUpdate = Date.now();
  refreshFailed = false;
  const signature = `${filters}|${requestedPage}|${JSON.stringify(result)}`;
  if (signature === shownSignature) {
    // Sin cambios: se mantiene la tabla (y el resaltado de las filas nuevas).
    renderRefreshStatus();
    return;
  }
  shownSignature = signature;
  const previous = highlight && requestedPage === page ? knownIds : null;
  $('#export').href = `/api/reportes/registros.csv?${filters}`;
  $('#record-rows').replaceChildren(...result.registros.map((row) => {
    const tr = document.createElement('tr');
    if (previous && !previous.has(row.id)) tr.className = 'new';
    const time = row.hora_santiago.replace('T', ' ').slice(0, 19);
    const values = [row.persona, row.departamento || '—', PERSON_TYPES[row.tipo_persona] ?? row.tipo_persona,
      row.identificador_nfc, row.tipo, time, row.lector_id];
    for (const value of values) tr.insertCell().textContent = value;
    return tr;
  }));
  knownIds = new Set(result.registros.map((row) => row.id));
  page = requestedPage;
  renderRefreshStatus();
  $('#empty').hidden = result.registros.length > 0;
  $('#page').textContent = `Página ${page}`;
  $('#previous').disabled = page === 1;
  $('#next').disabled = !result.hay_mas;
}

// Cada segundo actualiza el texto "hace X s"; cada 5 s vuelve a consultar el historial
// si está a la vista, en la página 1 y con la pestaña del navegador visible.
setInterval(() => {
  if (!user) return;
  renderRefreshStatus();
  const showing = !$('#history').hidden && document.visibilityState === 'visible';
  if (!showing || page !== 1 || autoBusy || Date.now() - lastAttempt < REFRESH_MS) return;
  autoBusy = true;
  loadHistory(1, true).catch(() => {}).finally(() => { autoBusy = false; });
}, 1000);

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
$('#refresh').addEventListener('click', action(() => loadHistory(page, true)));
$('#previous').addEventListener('click', action(() => loadHistory(page - 1)));
$('#next').addEventListener('click', action(() => loadHistory(page + 1)));
submit($('#person-form'), async (data) => {
  const person = await api('/personas', 'POST', data);
  $('#person-form').reset();
  await loadPeople();
  notice(`${fullName(person)} quedó registrada.`);
  await startWriting(person.id);
});
$('#writing-cancel').addEventListener('click', action(async () => {
  await api('/grabacion', 'DELETE');
  stopWriting();
  notice('Grabación cancelada. La persona quedó registrada sin tarjeta; usa Grabar tarjeta cuando la tengas.');
}));
try {
  await start(await api('/sesion'));
} catch (error) {
  if (!user) showSession(null);
  if (error.message !== 'Inicia sesión para continuar.') notice(error.message, true);
}
