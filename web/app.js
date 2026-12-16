const $ = id => document.getElementById(id);
let unlocked = false;
let telegramApiSaved = false;
let credentialsLoaded = false;
let vkApp = {};
const loggingOut = new Set();
let savedView = null;
let connectionsView = null;
async function api(path, body) {
  const response = await fetch('/api/' + path, body === undefined ? {} : {
    method: 'POST', headers: {'Content-Type':'application/json'}, body: JSON.stringify(body)
  });
  if (!response.ok) {
    if (response.status === 401) {
      unlocked = false;
      $('account-dialog').close();
      $('unlock').hidden = false;
      $('workspace').hidden = true;
      showSection('accounts');
    }
    if ((['agents','tasks','tasks/preview'].includes(path) || path.startsWith('task-dialog/')) && [400,404,409].includes(response.status)) {
      const {error} = await response.json().catch(() => ({}));
      throw new Error(error || (path === 'agents' ? 'Проверьте настройки профиля.' : 'Проверьте настройки или обновите список задач.'));
    }
    if (path === 'agents/test' && response.status === 409)
      throw new Error('Проверка уже запущена. Дождитесь её завершения.');
    if (response.status === 409) {
      const {code} = await response.json().catch(() => ({}));
      if (code === 'browser_profile_in_use') throw new Error('Этот браузерный профиль уже подключён. Выберите «Повторный вход» у подключённого аккаунта.');
      if (code === 'confirm_browser_logout') throw new Error('Выйдите из аккаунта на vk.ru в выделенном окне и нажмите «Подтвердить выход».');
    }
    throw new Error(({401:'Проверьте пароль или откройте панель заново.',409:'Вход уже выполняется или его состояние изменилось.',429:'Слишком много попыток. Подождите минуту.',400:'Проверьте введённые данные.'})[response.status] || 'Не удалось выполнить запрос. Попробуйте снова.');
  }
  return response.json();
}
function showError(error) { $('error').textContent = error.message; }
function operationEntry(op) {
  const states = {
    succeeded: ['Успешно', 'Коннектор подтвердил выполнение.'],
    started: ['Начата', 'Итог пока не записан. Перед повторной отправкой проверьте историю нужного чата.'],
    unknown: ['Результат неизвестен', 'Ответ коннектора потерян. Перед повторной отправкой проверьте историю нужного чата.'],
    queued: ['Ожидает подтверждения', 'Запрос доступен в разделе «Подтверждения».'],
    rejected: ['Отклонено', 'Владелец отклонил запрос на отправку.'],
    stale: ['Запрос устарел', 'Запрос больше нельзя подтвердить. Проверьте выбранный аккаунт.'],
    tool_error: ['Ошибка инструмента', 'Коннектор вернул ошибку.']
  };
  const [label, explanation] = Object.hasOwn(states, op.status) ? states[op.status] : ['Статус не распознан', 'Подробности результата недоступны.'];
  const entry = document.createElement('details'); entry.className = 'event';
  const summary = document.createElement('summary');
  const context = document.createElement('span'); context.className = 'operation-context';
  context.textContent = new Date(op.time).toLocaleString('ru') + ' · ' + op.connector;
  const tool = document.createElement('strong'); tool.className = 'operation-tool';
  tool.textContent = op.tool ?? 'Инструмент не указан';
  const badge = document.createElement('span');
  badge.className = op.status === 'succeeded' ? 'badge' : op.status === 'tool_error' ? 'badge error' : 'badge warn';
  badge.textContent = label;
  summary.append(context, tool, badge);
  const note = document.createElement('p'); note.textContent = explanation;
  const id = document.createElement('code'); id.textContent = op.operation_id;
  const metadata = document.createElement('small'); metadata.append('ID операции · ', id);
  entry.append(summary, note);
  if (op.authorization === 'panel') entry.append(element('p', 'Отправку подтвердил владелец в панели.'));
  if (op.authorization === 'scheduled_auto') entry.append(element('p', 'Автоматическую отправку разрешает настройка регулярной задачи.'));
  if (op.authorization === 'autonomous') entry.append(element('p', 'Для этой отправки действовал автономный режим.'));
  entry.append(metadata);
  return entry;
}
let journalRequest = 0;
async function loadOperations() {
  const button = $('refresh-operations');
  if (!unlocked || $('operations').hidden || button.disabled) return;
  const request = ++journalRequest;
  button.disabled = true;
  $('operations-message').textContent = 'Загрузка журнала…';
  try {
    const {operations} = await api('operations');
    if (request !== journalRequest) return;
    $('operations-rows').replaceChildren(...operations.map(operationEntry));
    $('operations-message').textContent = operations.length ? '' : 'Операций пока нет.';
  } catch (error) {
    if (request !== journalRequest) return;
    $('operations-rows').replaceChildren();
    $('operations-message').textContent = 'Не удалось прочитать журнал. Попробуйте обновить его ещё раз.';
  } finally { if (request === journalRequest) button.disabled = false; }
}
const decisionLabels = {
  sent:'Отправлено.', rejected:'Отклонено.', stale:'Запрос устарел.',
  tool_error:'Инструмент вернул ошибку. Проверьте историю чата.',
  unknown:'Результат неизвестен. Перед новой отправкой проверьте историю чата.'
};
let sendsRevision = 0;
let sendsRows = new Map();
let sendsCountAt = 0;
let countRequest = 0;
const SEND_COUNT_INTERVAL = 15000;
function setSendsCount(count) {
  const badge = $('nav-sends-count');
  if (!badge) return;
  const n = Number(count) || 0;
  badge.textContent = n;
  badge.hidden = n === 0;
}
async function refreshSendsCount(force = false) {
  if (!unlocked) return;
  if (!force && !$('sends').hidden) return;
  const now = Date.now();
  if (!force && now - sendsCountAt < SEND_COUNT_INTERVAL) return;
  sendsCountAt = now;
  const request = ++countRequest;
  try {
    const {count} = await api('sends/count');
    if (unlocked && request === countRequest) setSendsCount(count);
  } catch (_) {}
}
function clearSends() {
  sendsRevision++;
  sendsRows = new Map();
  $('sends-controls').disabled = $('refresh-sends').disabled = false;
  $('send-modes').replaceChildren();
  $('task-dialog-permissions').replaceChildren();
  $('pending-sends').replaceChildren();
  $('sends-message').textContent = '';
}
function element(tag, text) {
  const node = document.createElement(tag);
  node.textContent = text;
  return node;
}
async function loadSends(path, body) {
  if (!unlocked || $('sends').hidden || $('sends-controls').disabled) return;
  const revision = ++sendsRevision;
  $('sends-controls').disabled = $('refresh-sends').disabled = true;
  $('sends-message').textContent = 'Загрузка…';
  let outcome = '';
  try {
    if (path === 'mode') {
      await api('sends/mode', body);
      outcome = 'Режим сохранён.';
    }
    if (revision !== sendsRevision) return;
    const {accounts, pending} = await api('sends/policy');
    if (revision !== sendsRevision) return;
    $('send-modes').replaceChildren(...accounts.map(accountMode));
    if (!accounts.length) $('send-modes').textContent = 'Нет аккаунтов с доступной отправкой.';
    renderPending(pending);
    countRequest++;
    setSendsCount(pending.length);
    $('sends-message').textContent = outcome;
    try {
      const {tasks} = await api('tasks');
      if (revision !== sendsRevision) return;
      const allowed = tasks.filter(task => task.dialog_config && task.send_mode !== 'none');
      const list = $('task-dialog-permissions');
      list.replaceChildren(...allowed.map(task => {
        const card = element('article', ''); card.className = 'event';
        const config = task.dialog_config;
        card.append(element('strong', task.name), element('p', afterSendLabels[config.mode] + ' · ' + taskModes[task.send_mode]),
          element('p', config.participant_grant ? 'Без поштучного подтверждения в проверенных личных чатах участников и для указанного получателя отчёта, в пределах доступа аккаунта' : 'Подтверждения по правилам аккаунта'), element('p', describeReport(config)));
        card.append(element('p', task.dialog_revoked ? 'Разрешение отозвано' : 'Разрешено настройками задачи'));
        const decision = task.dialog_revoked ? 'Разрешить' : 'Отозвать разрешение';
        card.append(actionButton(decision, async () => {
          if (!confirm(decision + ' для задачи «' + task.name + '»?')) return;
          try { await api('task-dialog/' + (task.dialog_revoked ? 'authorize' : 'revoke'), {task_id:task.id}); await loadSends(); }
          catch (error) { $('sends-message').textContent = error.message; }
        }));
        return card;
      }));
      if (!allowed.length) list.textContent = 'Задач с настроенной отправкой пока нет.';
    } catch (error) {
      if (revision === sendsRevision) $('task-dialog-permissions').textContent = error.message;
    }
  } catch (error) {
    if (revision !== sendsRevision) return;
    $('send-modes').replaceChildren();
    // Preserve visible receipts if a refresh fails.
    $('sends-message').textContent = 'Не удалось загрузить подтверждения. Обновите список.';
  } finally {
    if (revision === sendsRevision) $('sends-controls').disabled = $('refresh-sends').disabled = false;
  }
}
function sendAccountLabel(name) {
  const provider = name.split('_')[0];
  return name === provider ? serviceName(provider) : serviceName(provider) + ' · ' + name;
}
function accountMode({name, mode}) {
  const row = element('div', ''); row.className = 'row';
  const select = document.createElement('select');
  select.append(new Option('Подтверждать каждую отправку', 'confirm_each'),
                new Option('Автономная отправка', 'autonomous'));
  select.value = mode;
  select.setAttribute('aria-label', 'Режим самостоятельной отправки · ' + sendAccountLabel(name));
  const apply = element('button', 'Сохранить'); apply.disabled = true;
  select.onchange = () => { apply.disabled = select.value === mode; };
  apply.onclick = () => loadSends('mode', {account:name, mode:select.value});
  row.append(element('strong', sendAccountLabel(name)), select, apply);
  return row;
}
function pendingSend({id, account, recipient, text, tool, origin, source_text, arguments: args},
                     decide = (body, row) => decideSend(body, row)) {
  const row = document.createElement('article'); row.className = 'event';
  row.dataset.state = 'pending';
  const message = element('p', text); message.className = 'send-text';
  const buttons = document.createElement('div'); buttons.className = 'flow-actions';
  const approve = element('button', 'Подтвердить отправку'); approve.className = 'primary';
  const reject = element('button', 'Отклонить');
  const status = document.createElement('p'); status.className = 'send-status';
  status.setAttribute('role', 'status'); status.hidden = true;
  approve.onclick = () => decide({id, decision:'approve'}, row);
  reject.onclick = () => decide({id, decision:'reject'}, row);
  buttons.append(approve, reject);
  row.append(element('h3', sendAccountLabel(account)));
  if (origin === 'reaction') row.append(element('span', 'Ответ по правилу реакции'));
  if (origin === 'scheduled') row.append(element('span', 'Регулярная задача'));
  if (origin === 'outbound') row.append(element('span', 'Самостоятельная отправка'));
  row.append(element('p', 'Получатель · ' + recipient));
  if (args?.reply_to != null) row.append(element('p', 'Ответ на сообщение № ' + args.reply_to));
  if (source_text) row.append(element('strong', 'Входящее сообщение'), element('p', source_text),
                              element('strong', 'Ответ агента'));
  row.append(message);
  if (tool) row.append(element('small', 'Операция · ' + tool));
  if (args) {
    const details = document.createElement('details');
    const json = element('pre', JSON.stringify(args, null, 2)); json.className = 'send-text';
    details.append(element('summary', 'Параметры отправки'), json);
    row.append(details);
  }
  row.append(element('small', 'ID запроса · ' + id), status, buttons);
  return row;
}
function renderPending(pending) {
  const pendingIds = new Set(pending.map(item => item.id));
  const keep = new Map([...sendsRows].filter(([id, row]) => pendingIds.has(id) || row.dataset.state !== 'pending'));
  for (const item of pending) {
    const existing = sendsRows.get(item.id);
    if (existing && existing.dataset.state !== 'pending') keep.set(item.id, existing);
    else keep.set(item.id, pendingSend(item));
  }
  sendsRows = keep;
  $('pending-sends').replaceChildren(...keep.values());
  if (!keep.size) $('pending-sends').textContent = 'Ожидающих отправок нет.';
}
async function decideSend(body, row) {
  if (row.dataset.state === 'deciding' || row.dataset.state === 'done') return;
  row.dataset.state = 'deciding';
  const status = row.querySelector('.send-status');
  const actions = row.querySelector('.flow-actions');
  const buttons = [...actions.querySelectorAll('button')];
  for (const button of buttons) button.disabled = true;
  status.hidden = false;
  status.textContent = body.decision === 'approve' ? 'Отправляем…' : 'Отклоняем…';
  let label, done = true;
  try {
    const result = await api('sends/decision', body);
    if (!unlocked) return;
    label = decisionLabels[result.status] || decisionLabels.unknown;
  } catch (error) {
    if (!unlocked) return;
    if (body.decision === 'approve') {
      label = decisionLabels.unknown;
    } else {
      label = 'Не удалось выполнить запрос. Попробуйте ещё раз.';
      done = false;
    }
  }
  row.dataset.state = done ? 'done' : 'pending';
  if (done) actions.replaceChildren();
  else for (const button of buttons) button.disabled = false;
  status.textContent = label;
  refreshSendsCount(true);
}
const reactionKinds = {dm:'Личное сообщение', mention:'Упоминание или ответ агенту в группе'};
const reactionStatuses = {merged:'Объединено со следующим сообщением', queued:'В очереди', running:'Агент работает', done:'Черновик готов',
  merged:'Объединено с последующим сообщением', pending:'Ожидает подтверждения', sent:'Ответ отправлен', unknown:'Проверьте историю чата',
  rejected:'Отправка отклонена', stale:'Запрос устарел', skipped:'Агент пропустил сообщение',
  failed:'Ошибка обработки', cancelled:'Обработка отменена'};
let reactionRevision = 0, searchRevision = 0;
let reactionState;
let agentRevision = 0, agentState, editingAgent;
const reactionAccount = id => reactionState.accounts.find(a => a.account === id);
const reactionAgent = id => reactionState.agents.find(a => a.id === id);
function accountTitle(id) {
  const account = reactionAccount(id);
  return account ? sendAccountLabel(account.name) : 'Отключённый аккаунт · ' + id;
}
function agentTitle(id) {
  const agent = reactionAgent(id);
  return agent ? agent.name + ' · ' + agent.model : 'Удалённый агент · ' + id;
}
function effectiveDelivery(rule) {
  if (rule.action !== 'reply') return 'Черновик остаётся в панели';
  if (!reactionState.allow_autonomous) return 'Через подтверждения · общий переключатель выключен';
  if (rule.require_confirmation !== false) return 'Через подтверждения · настройка правила';
  return 'Ответ сразу в исходный чат';
}
function clearReactions() {
  reactionRevision++; searchRevision++;
  reactionState = null;
  $('reaction-form').reset();
  $('reaction-form').hidden = true;
  $('reaction-controls').disabled = $('refresh-reactions').disabled = false;
  for (const id of ['reaction-account','reaction-kind','reaction-runner','reaction-chat',
                    'reaction-area','reaction-area-summary','reaction-rules','reaction-drafts','task-dialog-results','expectation-list','expectation-ambiguous','reactions-message','reaction-search-state','reaction-delivery'])
    $(id).replaceChildren();
}
function actionButton(label, fn) {
  const button = element('button', label);
  button.type = 'button';
  button.onclick = fn;
  return button;
}
function renderReactionLists() {
  const state = reactionState;
  $('reaction-autonomous').checked = state.allow_autonomous;
  $('rule-new').disabled = !state.accounts.length || !state.agents.length;
  $('reaction-rules').replaceChildren(...state.rules.map(rule => {
    const row = element('article', ''); row.className = 'event';
    const where = rule.chat_label || rule.chat_id || 'Все подходящие чаты';
    const title = element('strong', where + ' · ' + accountTitle(rule.account));
    const details = element('p', reactionKinds[rule.kind] + ' → ' + agentTitle(rule.runner)); details.className = 'sub';
    const status = element('span', rule.enabled ? 'Включено' : 'Выключено'); status.className = 'badge';
    const buttons = element('div', ''); buttons.className = 'flow-actions';
    const toggle = actionButton(rule.enabled ? 'Выключить' : 'Включить',
      () => loadReactions({...rule, enabled:!rule.enabled}));
    toggle.disabled = !rule.enabled && (!reactionAccount(rule.account) || !reactionAgent(rule.runner));
    const edit = actionButton('Изменить', () => openRule(rule));
    edit.disabled = !reactionAccount(rule.account) || !state.agents.length;
    const remove = actionButton('Удалить правило', () => {
      const generalRule = rule.chat_id && state.rules.some(other =>
        other.account === rule.account && other.kind === rule.kind && other.chat_id === '' && other.enabled);
      const note = generalRule ? '\nДля этого чата начнёт действовать общее правило.' : '';
      if (confirm('Удалить правило «' + reactionKinds[rule.kind] + '»?\n' + title.textContent + note)) {
        loadReactions({op:'remove_rule', account:rule.account, kind:rule.kind, chat_id:rule.chat_id});
      }
    });
    remove.className = 'danger';
    buttons.append(edit, toggle, remove);
    const area = state.workspaces.find(w => w.id === rule.workspace_id);
    row.append(title, details, element('p',area ? area.name + ' · ' + areaSummary(area) : 'Без файлов'), element('p', effectiveDelivery(rule)), status, buttons);
    return row;
  }));
  if (!state.rules.length) $('reaction-rules').append(element('p','Правил пока нет.'));
  if (!state.agents.length) {
    const row = element('p','Для нового правила нужен профиль агента. ');
    row.append(actionButton('Добавить профиль во вкладке «Агенты»', () => showSection('agents')));
    $('reaction-rules').append(row);
  }
  $('reaction-drafts').replaceChildren(...state.drafts.map(item => {
    const row = element('article', ''); row.className = 'event';
    const rule = state.rules.find(r => r.account === item.account && r.chat_id === item.chat_id && r.kind === item.kind);
    row.append(element('strong', reactionStatuses[item.status] || item.status),
      element('p', [accountTitle(item.account), rule?.chat_label || item.chat_id, agentTitle(item.runner)].join(' · ')),
      element('small',new Date(item.created).toLocaleString('ru')));
    const message = element('p',item.draft || item.error || ''); message.className = 'send-text';
    row.append(message);
    if (item.context_status) {
      const details = item.context_status === 'available'
        ? 'Получена история · сообщений: ' + item.context_count + ', символов: ' + item.context_chars
        : item.context_status === 'requested' ? 'История запрошена' : 'История недоступна';
      row.append(element('small', details));
    }
    if (item.operation_id) row.append(element('small','ID отправки · ' + item.operation_id));
    if (item.status === 'pending') row.append(actionButton('Открыть подтверждения', () => showSection('sends')));
    return row;
  }));
  if (!state.drafts.length) $('reaction-drafts').append(element('p','Подходящих событий пока нет.'));
}
const expectationStatuses = {pending:'Ожидает отправки', open:'Ожидает ответа', matched:'Ответ получен',
  expired:'Срок истёк', stale:'Отправка отменена', rejected:'Отклонено', unknown:'Результат отправки неизвестен', failed:'Не отправлено', retired:'Закрыто'};
async function loadExpectations(choice, revision = reactionRevision) {
  const state = await api('expectations', choice);
  if (!unlocked || revision !== reactionRevision) return;
  const byId = new Map(state.expectations.map(item => [item.op_id,item]));
  const list = $('expectation-list');
  list.replaceChildren(...state.expectations.map(item => {
    const row = element('div',''); row.className = 'event';
    row.append(element('strong',item.question), element('p',(expectationStatuses[item.status] || item.status) + ' · ' + item.provider + ' · ' + item.chat_id));
    if (item.answer_text) row.append(element('p',item.answer_text));
    if (item.expires_at) row.append(element('small','Срок ответа · ' + new Date(item.expires_at).toLocaleString('ru')));
    return row;
  }));
  if (!state.expectations.length) list.append(element('p','Ожиданий пока нет.'));
  const ambiguous = $('expectation-ambiguous');
  ambiguous.replaceChildren(...state.ambiguous.map(item => {
    const row = element('div',''); row.className = 'event';
    row.append(element('p',item.text),element('small',item.provider + ' · ' + item.chat_id));
    const select = document.createElement('select');
    select.setAttribute('aria-label','Выберите вопрос для ответа');
    select.append(new Option('Выберите вопрос',''));
    for (const id of item.candidate_ids) select.append(new Option(byId.get(id)?.question || id,id));
    const button = actionButton('Связать с вопросом', async () => {
      if (!select.value) return;
      button.disabled = true;
      try {
        await loadExpectations({account:item.account,provider:item.provider,chat_id:item.chat_id,
          user_id:item.user_id,message_id:item.message_id,op_id:select.value});
      } catch (error) { $('reactions-message').textContent = error.message; button.disabled = false; }
    });
    row.append(select,button); return row;
  }));
  if (!state.ambiguous.length) ambiguous.append(element('p','Неоднозначных ответов нет.'));
}
async function loadReactions(change) {
  if (!unlocked || $('reactions').hidden || $('reaction-controls').disabled) return;
  const revision = ++reactionRevision;
  $('reaction-controls').disabled = $('refresh-reactions').disabled = true;
  $('reactions-message').textContent = 'Загрузка…';
  try {
    const data = await api('reactions',change);
    await loadExpectations(undefined, revision);
    try {
      const {runs} = await api('task-dialog/list', {});
      if (revision !== reactionRevision) return;
      $('task-dialog-results').replaceChildren(...runs.map(renderDialogRun));
      if (!runs.length) $('task-dialog-results').textContent = 'Диалогов по задачам пока нет.';
    } catch (error) {
      if (revision === reactionRevision) $('task-dialog-results').textContent = error.message;
    }
    if (revision !== reactionRevision) return;
    reactionState = data;
    renderReactionLists();
    closeReactionForms();
    const notice = change?.op === 'remove_rule' ? 'Правило удалено.' : change ? 'Настройки сохранены.' : '';
    $('reactions-message').textContent = [notice, data.online ? '' : 'Шлюз недоступен.'].filter(Boolean).join(' ');
  } catch (error) {
    if (revision === reactionRevision) {
      $('reactions-message').textContent = error.message;
      $('reaction-autonomous').checked = Boolean(reactionState?.allow_autonomous);
    }
  } finally { if (revision === reactionRevision) $('reaction-controls').disabled = $('refresh-reactions').disabled = false; }
}
function closeReactionForms() {
  searchRevision++;
  $('reaction-form').hidden = true;
}
function setReactionKinds() {
  const account = reactionAccount($('reaction-account').value);
  $('reaction-kind').replaceChildren(...(account?.kinds || []).map(k => new Option(reactionKinds[k], k)));
}
function updateDelivery() {
  const rule = {action:$('reaction-action').value, require_confirmation:$('reaction-confirm').checked,
    account:$('reaction-account').value};
  $('reaction-confirm-label').hidden = rule.action !== 'reply';
  $('reaction-delivery').textContent = effectiveDelivery(rule);
}
function clearSearch() {
  searchRevision++;
  $('reaction-query').value = $('reaction-chat-id').value = $('reaction-search-state').textContent = '';
  $('reaction-chat').replaceChildren(new Option('Выберите чат',''));
  $('reaction-search').disabled = false;
}
function chatOptions(chats) {
  return chats.map(chat => {
    const option = new Option([chat.name, chat.username && '@' + chat.username, chat.id].filter(Boolean).join(' · '), chat.id);
    option.dataset.label = chat.name;
    return option;
  });
}
async function searchReactionChats() {
  const revision = ++searchRevision;
  $('reaction-search').disabled = true;
  $('reaction-search-state').textContent = 'Ищем чаты…';
  try {
    const {chats} = await api('reactions/chats',{account:$('reaction-account').value,
      kind:$('reaction-kind').value, query:$('reaction-query').value.trim()});
    if (revision !== searchRevision) return;
    $('reaction-chat').replaceChildren(new Option('Выберите чат',''), ...chatOptions(chats));
    $('reaction-search-state').textContent = chats.length ? '' : 'Среди доступных чатов совпадений нет. Можно указать точный ID.';
  } catch (error) {
    if (revision === searchRevision) $('reaction-search-state').textContent = error.message;
  } finally { if (revision === searchRevision) $('reaction-search').disabled = false; }
}
function openRule(rule) {
  closeReactionForms();
  const form = $('reaction-form');
  form.reset();
  clearSearch();
  $('rule-heading').textContent = rule ? 'Изменить правило' : 'Новое правило';
  $('reaction-account').replaceChildren(...reactionState.accounts.map(a => new Option(accountTitle(a.account), a.account)));
  $('reaction-runner').replaceChildren(...reactionState.agents.map(a => new Option(agentTitle(a.id), a.id)));
  $('reaction-area').replaceChildren(new Option('Без файлов',''),...reactionState.workspaces.map(w=>new Option(w.name,w.id)));
  $('reaction-area').value = rule?.workspace_id || '';
  $('reaction-area').onchange();
  if (rule) $('reaction-account').value = rule.account;
  setReactionKinds();
  if (rule) {
    $('reaction-kind').value = rule.kind;
    $('reaction-scope').value = rule.chat_id ? 'one' : 'all';
    if (rule.chat_id) {
      const option = new Option(rule.chat_label || rule.chat_id, rule.chat_id,true,true);
      option.dataset.label = rule.chat_label || '';
      $('reaction-chat').append(option);
    }
    if (reactionAgent(rule.runner)) $('reaction-runner').value = rule.runner;
    $('reaction-action').value = rule.action;
    $('reaction-confirm').checked = rule.require_confirmation !== false;
  }
  for (const id of ['reaction-account','reaction-kind','reaction-scope','reaction-chat'])
    $(id).disabled = Boolean(rule);
  $('reaction-query').parentElement.hidden = $('reaction-query').labels[0].hidden = Boolean(rule);
  $('reaction-id-options').hidden = Boolean(rule);
  $('reaction-id-options').open = false;
  $('reaction-one-chat').hidden = $('reaction-scope').value === 'all';
  form.querySelector('[type=submit]').textContent = rule?.enabled ? 'Сохранить' : 'Сохранить и включить';
  updateDelivery();
  form.hidden = false;
  (rule ? $('reaction-runner') : $('reaction-account')).focus();
}
function clearAgents() {
  agentRevision++;
  agentState = editingAgent = null;
  $('reaction-agent-form').reset();
  $('reaction-agent-form').hidden = true;
  $('area-form').reset();
  $('area-form').hidden = true;
  $('area-new').disabled = true;
  for (const id of ['areas-list','area-resources','area-primary','area-usage','area-error','reaction-agents','agent-backend','agent-model','agents-message','agent-availability'])
    $(id).replaceChildren();
  $('agent-new').disabled = true;
  $('agent-controls').disabled = $('refresh-agents').disabled = false;
}
async function loadAgents(change) {
  if (!unlocked || $('agents').hidden || $('agent-controls').disabled) return;
  const revision = ++agentRevision;
  $('agent-controls').disabled = $('refresh-agents').disabled = $('agent-new').disabled = true;
  $('agents-message').textContent = 'Загрузка…';
  try {
    const data = await api('agents',change);
    if (revision !== agentRevision) return;
    agentState = data;
    renderAreas();
    $('reaction-agent-form').hidden = true;
    $('reaction-agents').replaceChildren(...data.agents.map(agent => {
      const row = element('article', ''); row.className = 'event';
      const runner = data.catalog.find(item => item.id === agent.backend);
      const rules = data.rules.filter(rule => rule.runner === agent.id);
      const enabled = rules.filter(rule => rule.enabled).length;
      const linkedTasks = (data.tasks || []).filter(t => t.runner === agent.id);
      const taskHint = linkedTasks.length ? ' Связанные задачи: ' + linkedTasks.map(t => t.name).join(', ') + '.' : '';
      const pauseHint = linkedTasks.some(t => t.enabled) ? ' Их активные расписания будут приостановлены.' : '';
      const buttons = element('div',''); buttons.className = 'flow-actions';
      const probe = actionButton('Проверить запуск', () => testAgent(agent));
      probe.disabled = !runner?.available;
      buttons.append(actionButton('Настроить', () => openAgent(agent)), probe, actionButton('Удалить', () => {
        if (window.confirm('Удалить профиль «' + agent.name + '»? Привязанных правил: ' + rules.length + '. Будет выключено: ' + enabled + '.' + taskHint + pauseHint))
          loadAgents({op:'remove_agent',id:agent.id});
      }));
      row.append(element('strong',agent.name), element('p',(runner?.label || agent.backend) + ' · ' + agent.model),
        element('p',backendStatus(runner)), element('small','Привязанных правил: ' + rules.length + ' · Включено: ' + enabled + taskHint), buttons);
      return row;
    }));
    if (!data.agents.length) $('reaction-agents').append(element('p','Профилей пока нет.'));
    $('agents-message').textContent = change ? ({remove_agent:'Профиль удалён.',save_agent:'Профиль сохранён.',remove_workspace:'Область удалена.',save_workspace:'Область сохранена.'}[change.op]) : '';
  } catch (error) {
    if (revision === agentRevision) {
      const status = change?.op === 'save_workspace' ? $('area-error') : $('agents-message');
      $('agents-message').textContent = '';
      status.textContent = error.message;
    }
  } finally {
    if (revision === agentRevision) {
      $('agent-controls').disabled = $('refresh-agents').disabled = false;
      $('agent-new').disabled = !agentState?.catalog.length;
    }
  }
}
function backendStatus(item) {
  if (!item) return 'Исполнитель отсутствует';
  return [item.installed ? 'Установлен' : 'Не установлен', item.auth].filter(Boolean).join(' · ');
}
async function testAgent(agent) {
  const revision = ++agentRevision;
  $('agent-controls').disabled = $('refresh-agents').disabled = $('agent-new').disabled = true;
  $('agents-message').textContent = 'Проверяем запуск · ' + agent.name;
  try {
    const result = await api('agents/test',{id:agent.id});
    if (revision === agentRevision)
      $('agents-message').textContent = agent.name + ' · ' + (result.ok ? result.message : 'Проверка не прошла. ' + result.message);
  } catch (error) {
    if (revision === agentRevision) $('agents-message').textContent = error.message;
  } finally {
    if (revision === agentRevision)
      $('agent-controls').disabled = $('refresh-agents').disabled = $('agent-new').disabled = false;
  }
}
const operationLabels = {list:'Просмотр списка',read:'Чтение',create:'Создание',edit:'Редактирование'};
function areaSummary(area) {
  if (!area) return 'Без файлов';
  return area.document_scopes.map(scope =>
    scope.alias + ' (' + scope.operations.map(op => operationLabels[op].toLowerCase()).join(', ') + ')').join(' · ');
}
function areaRules(id) {
  return agentState.rules.filter(rule => rule.workspace_id === id).map(rule =>
    [rule.chat_label || rule.chat_id || 'Все чаты', reactionKinds[rule.kind], agentState.agents.find(a => a.id === rule.runner)?.name || rule.runner].join(' · '));
}
function renderAreas() {
  $('area-form').hidden = true;
  $('area-new').disabled = false;
  const rows = agentState.workspaces.map(area => {
    const row = element('article',''); row.className = 'event';
    const linked = areaRules(area.id);
    const tasks = (agentState.tasks || []).filter(t => t.workspace_id === area.id);
    const buttons = element('div',''); buttons.className = 'flow-actions';
    const remove = actionButton('Удалить', () => {
      if (window.confirm('Удалить рабочую область «' + area.name + '»?')) loadAgents({op:'remove_workspace',id:area.id});
    });
    remove.disabled = Boolean(linked.length || tasks.length);
    if (remove.disabled) remove.title = 'Сначала смените область в связанных правилах и задачах.';
    buttons.append(actionButton('Настроить', () => openArea(area)),
      actionButton('Создать копию', () => openArea(area,true)), remove);
    row.append(element('strong',area.name),element('p',areaSummary(area)),element('small','Связанных правил: ' + linked.length + ' · Задач: ' + tasks.length),buttons);
    return row;
  });
  $('areas-list').replaceChildren(...rows);
  if (!rows.length) $('areas-list').append(element('p','Рабочих областей пока нет. Добавьте область, чтобы разрешить агенту работу с файлами.'));
}
function areaPrimary(preferred = $('area-primary').value) {
  const folders = Array.from($('area-resources').children)
    .filter(box => box.querySelector('[data-key=kind]').value !== 'file')
    .map(box => box.querySelector('[data-key=alias]').value.trim()).filter(Boolean);
  const choices = [...new Set(folders)].map(alias => new Option(alias,'/work/' + alias));
  const select = $('area-primary');
  select.replaceChildren(new Option('Без основной папки','/work'), ...choices);
  if (choices.some(option => option.value === preferred)) select.value = preferred;
  else if (choices.length === 1 && !select.dataset.explicit) select.value = choices[0].value;
}
function addResource(scope) {
  const box = document.createElement('fieldset');
  box.append(element('legend','Расположение'));
  function field(key,label,node) {
    const wrap = element('label',label);
    node.dataset.key = key; wrap.append(node); box.append(wrap); return node;
  }
  const kind = field('kind','Тип',document.createElement('select'));
  kind.append(new Option('Папка на компьютере хаба','directory'),new Option('Один файл','file'));
  if (scope && !scope.kind) kind.append(new Option('Подпапка каталога документов хаба','legacy'));
  kind.value = scope ? scope.kind || 'legacy' : 'directory';
  const path = field('path','Путь на компьютере хаба',document.createElement('input'));
  path.required = true; path.maxLength = 4096; path.value = scope?.path || '';
  const alias = field('alias','Название для агента',document.createElement('input'));
  alias.required = true; alias.maxLength = 128; alias.value = scope?.alias || '';
  path.onchange = () => {
    if (!alias.value.trim()) {
      alias.value = (path.value.trim().split(/[\\/]/).filter(Boolean).pop() || '').replace(/[^\p{L}\p{N}_. -]/gu,' ').replace(/^\.+/,'').slice(0,128);
      areaPrimary();
    }
  };
  alias.oninput = () => areaPrimary();
  const mode = field('mode','Доступ',document.createElement('select'));
  const advanced = document.createElement('div');
  const checks = Object.entries(operationLabels).map(([op,text]) => {
    const label = element('label',text);
    const input = document.createElement('input'); input.type = 'checkbox'; input.value = op;
    label.prepend(input); advanced.append(label); return input;
  });
  box.append(advanced);
  function presets() {
    const file = kind.value === 'file';
    return [['Просматривать и читать','list,read'],
      ...(file ? [] : [['Также создавать новые файлы','list,read,create']]),
      ['Также редактировать существующие',file ? 'list,read,edit' : 'list,read,create,edit']];
  }
  function showMode() {
    advanced.hidden = mode.value !== 'custom';
    for (const check of checks) {
      check.disabled = kind.value === 'file' && check.value === 'create';
      if (check.disabled) check.checked = false;
      else if (!advanced.hidden) continue;
      else check.checked = mode.value.split(',').includes(check.value);
    }
  }
  function setKind(ops) {
    path.placeholder = kind.value === 'legacy' ? 'team' : kind.value === 'file' ? 'D:\\Projects\\Team\\FAQ.md или /home/team/FAQ.md' : 'D:\\Projects\\Team или /home/team/project';
    const values = presets();
    mode.replaceChildren(...values.map(([label,value]) => new Option(label,value)),new Option('Выбрать действия отдельно','custom'));
    mode.value = values.find(([,value]) => value.split(',').length === ops.length && value.split(',').every(op=>ops.includes(op)))?.[1] || 'custom';
    for (const check of checks) check.checked = ops.includes(check.value);
    showMode();
  }
  kind.onchange = () => { setKind(['list','read']); areaPrimary(); };
  mode.onchange = showMode;
  setKind(scope?.operations || ['list','read']);
  box.append(actionButton('Убрать расположение', () => { box.remove(); areaPrimary(); }));
  $('area-resources').append(box); areaPrimary();
}
function openArea(area,copy=false) {
  $('reaction-agent-form').hidden = true;
  const form = $('area-form');
  form.reset();
  form.dataset.id = copy ? '' : area?.id || '';
  $('area-heading').textContent = area && !copy ? 'Настроить рабочую область' : 'Новая рабочая область';
  $('area-name').value = area ? area.name + (copy ? ' — копия' : '') : '';
  $('area-error').textContent = '';
  $('area-resources').replaceChildren();
  $('area-primary').dataset.explicit = area?.working_directory === '/work' ? '1' : '';
  if (area) area.document_scopes.forEach(addResource);
  else addResource();
  areaPrimary(area?.working_directory);
  const rules = form.dataset.id ? areaRules(form.dataset.id) : [];
  const tasks = form.dataset.id ? (agentState.tasks || []).filter(t => t.workspace_id === form.dataset.id) : [];
  $('area-usage').textContent = [rules.length ? 'Изменения затронут правила: ' + rules.join('; ') : '',
    tasks.length ? 'Связанные задачи: ' + tasks.map(t => t.name).join('; ') : ''].filter(Boolean).join('. ');
  form.hidden = false; $('area-name').focus();
}
$('area-primary').onchange = () => { $('area-primary').dataset.explicit = '1'; };
$('area-new').onclick = () => openArea(null);
$('area-cancel').onclick = () => { $('area-form').hidden = true; $('area-new').focus(); };
$('area-add-resource').onclick = () => addResource();
$('area-form').onsubmit = event => {
  event.preventDefault();
  const scopes = Array.from($('area-resources').children, box => {
    const kind = box.querySelector('[data-key=kind]').value;
    return {alias:box.querySelector('[data-key=alias]').value.trim(),path:box.querySelector('[data-key=path]').value.trim(),
      operations:Array.from(box.querySelectorAll('input[type=checkbox]:checked'),i => i.value), ...(kind === 'legacy' ? {} : {kind})};
  });
  if (!scopes.length || scopes.some(s=>!s.operations.length)) {
    $('area-error').textContent = 'Добавьте расположение и укажите хотя бы одно действие для каждого.'; return;
  }
  if (new Set(scopes.map(s=>s.alias)).size !== scopes.length) {
    $('area-error').textContent = 'Дайте каждому расположению своё название.'; return;
  }
  $('area-error').textContent = '';
  loadAgents({op:'save_workspace',id:$('area-form').dataset.id || 'area-' + crypto.randomUUID(),
    name:$('area-name').value.trim(),document_scopes:scopes,working_directory:$('area-primary').value});
};
function agentModels(saved) {
  const runner = agentState.catalog.find(item => item.id === $('agent-backend').value);
  const models = [...new Set([...(runner?.models || []), saved].filter(Boolean))];
  const select = $('agent-model');
  select.replaceChildren(...models.map(name => new Option(name,name)), new Option('Ввести идентификатор вручную…',''));
  select.value = saved || runner?.default_model || models[0] || '';
  $('agent-model-id').value = '';
  manualModel();
  $('agent-effort-field').hidden = $('agent-backend').value !== 'codex';
  $('agent-availability').textContent = backendStatus(runner);
  $('reaction-agent-form').querySelector('[type=submit]').disabled = !runner?.available;
}
function manualModel() {
  const custom = !$('agent-model').value;
  $('agent-model').required = !custom;
  $('agent-model-id').required = custom;
  $('agent-manual').hidden = !custom;
}
$('agent-backend').onchange = () => agentModels(editingAgent?.backend === $('agent-backend').value ? editingAgent.model : null);
$('agent-model').onchange = manualModel;
function openAgent(agent) {
  $('area-form').hidden = true;
  editingAgent = agent;
  const form = $('reaction-agent-form');
  form.reset();
  $('agent-heading').textContent = agent ? 'Настроить агента' : 'Новый агент';
  const runners = [...agentState.catalog];
  if (agent && !runners.some(item => item.id === agent.backend)) runners.push({id:agent.backend,label:agent.backend});
  $('agent-backend').replaceChildren(...runners.map(item => new Option(item.label,item.id)));
  $('agent-name').value = agent?.name || '';
  if (agent) $('agent-backend').value = agent.backend;
  else if (runners.some(item => item.available)) $('agent-backend').value = runners.find(item => item.available).id;
  agentModels(agent?.model);
  $('agent-effort').value = agent?.effort || 'medium';
  $('agent-prompt').required = !['codex', 'dsh'].includes(agent?.id);
  $('agent-prompt').value = agent?.owner_instructions || '';
  $('agent-boundary').value = agent?.boundary_instructions || '';
  $('agent-history').checked = agent?.allow_history === true;
  $('agent-private').value = (agent?.private_terms || []).join('\n');
  form.hidden = false;
  $('agent-name').focus();
}
$('reaction-area').onchange = () => {
  const area = reactionState.workspaces.find(w => w.id === $('reaction-area').value);
  $('reaction-area-summary').textContent = area ? areaSummary(area) : '';
};
$('reaction-autonomous').onchange = () => loadReactions({op:'settings',allow_autonomous:$('reaction-autonomous').checked});
$('rule-new').onclick = () => openRule(null);
$('agent-new').onclick = () => openAgent(null);
$('agent-cancel').onclick = () => { $('reaction-agent-form').hidden = true; $('agent-new').focus(); };
$('rule-cancel').onclick = closeReactionForms;
$('reaction-account').onchange = () => { setReactionKinds(); clearSearch(); updateDelivery(); };
$('reaction-kind').onchange = clearSearch;
$('reaction-scope').onchange = () => { clearSearch(); $('reaction-one-chat').hidden = $('reaction-scope').value === 'all'; };
$('reaction-query').oninput = () => {
  searchRevision++; $('reaction-search').disabled = false;
  $('reaction-chat-id').value = '';
  $('reaction-chat').replaceChildren(new Option('Выберите чат',''));
  $('reaction-search-state').textContent = '';
};
$('reaction-query').onkeydown = event => {
  if (event.key === 'Enter') { event.preventDefault(); searchReactionChats(); }
};
$('reaction-search').onclick = searchReactionChats;
$('reaction-chat-id').oninput = () => { $('reaction-chat').value = ''; };
$('reaction-chat').onchange = () => { $('reaction-chat-id').value = ''; };
$('reaction-action').onchange = $('reaction-confirm').onchange = updateDelivery;
$('reaction-form').onsubmit = event => {
  event.preventDefault();
  const all = $('reaction-scope').value === 'all';
  const chat = all ? '' : $('reaction-chat').value || $('reaction-chat-id').value.trim();
  if (!all && !chat) { $('reaction-search-state').textContent = 'Сначала выберите чат.'; return; }
  const label = all ? '' : $('reaction-chat').selectedOptions[0]?.dataset.label || '';
  loadReactions({account:$('reaction-account').value, kind:$('reaction-kind').value,
    runner:$('reaction-runner').value, workspace_id:$('reaction-area').value, action:$('reaction-action').value, chat_id:chat, chat_label:label,
    require_confirmation:$('reaction-confirm').checked, enabled:true});
};
$('reaction-agent-form').onsubmit = event => {
  event.preventDefault();
  loadAgents({op:'save_agent', boundary_instructions:$('agent-boundary').value.trim(), allow_history:$('agent-history').checked,
    private_terms:$('agent-private').value.split('\n').map(s=>s.trim()).filter(Boolean),
    id:editingAgent?.id || 'agent-' + crypto.randomUUID(), name:$('agent-name').value.trim(),
    ...($('agent-backend').value === 'codex' ? {effort:$('agent-effort').value} : {}),
    backend:$('agent-backend').value, model:$('agent-model').value || $('agent-model-id').value.trim(), owner_instructions:$('agent-prompt').value.trim()});
};
$('refresh-reactions').onclick = () => loadReactions();
window.addEventListener('pagehide', clearReactions);
window.addEventListener('pagehide', clearAgents);
$('refresh-agents').onclick = () => loadAgents();
const weekNames = ['Пн','Вт','Ср','Чт','Пт','Сб','Вс'];
const taskModes = {none:'Без отправок',confirm:'Отправка с подтверждением',auto:'Автоматическая отправка'};
const activeTaskRun = status => ['queued','running','dispatching','sending'].includes(status);
const taskRunStatus = {dispatching:'Подготовка отправки',sending:'Отправка',queued:'В очереди',running:'Выполняется',done:'Готово',sent:'Отправлено',
  pending:'Ожидает подтверждения',failed:'Ошибка',unknown:'Результат неизвестен',
  rejected:'Отклонено',stale:'Запрос устарел',cancelled:'Отменено',skipped:'Пропущено'};
let tasksState, tasksRevision = 0, previewRevision = 0, tasksTimer;
function taskDate(seconds, zone) {
  return seconds == null ? '—' : new Date(seconds * 1000).toLocaleString('ru', {timeZone:zone, dateStyle:'short',timeStyle:'short'});
}
function scheduleLabel(task) {
  const s = task.schedule;
  if (s.kind === 'interval') return 'С интервалом ' + s.minutes + ' мин';
  return (s.kind === 'daily' ? 'Ежедневно' : s.days.map(day => weekNames[day]).join(', ')) + ' в ' + s.time;
}
function clearTasks() {
  tasksRevision++; previewRevision++; clearTimeout(tasksTimer);
  tasksState = null;
  $('task-form').hidden = true; $('task-form').reset();
  for (const id of ['task-agent','task-area','task-area-info','task-list','task-history-filter','task-history','task-times','tasks-message','task-report-recipient','task-peer-status'])
    $(id).replaceChildren();
  $('tasks-new').disabled = true;
  $('tasks-controls').disabled = $('tasks-refresh').disabled = false;
}
const afterSendLabels = {finish:'Завершить', collect:'Собрать ответ', dialog:'Вести диалог'};
const dialogReportLabels = {none:'Без отправки отчёта', summary:'Сводный отчёт', immediate:'Сразу при добавлении записи', alerts_digest:'Отмеченные ответы сразу и общая сводка каждые 3 дня'};
function describeReport(config) {
  return [dialogReportLabels[config.report_mode], config.report_recipient ? 'Telegram · ' + config.report_recipient : ''].filter(Boolean).join(' · ');
}
function renderDialogRun(run) {
  const row = element('article', ''); row.className = 'event';
  const labels = {ready:'Подготовлен', waiting:'Ждём ответ', completed:'Завершён', expired:'Срок истёк',
    cancelled:'Остановлен', failed:'Ошибка', unknown:'Результат отправки неизвестен', sending:'Отправка',
    approval:'Ожидает подтверждения', needs_review:'Нужен разбор', unavailable:'Отправка недоступна', rejected:'Отправка отклонена', stale:'Отправка отменена'};
  row.append(element('strong', (run.preview ? 'Тест · ' : '') + (run.task_name || run.task_id)),
    element('p', (labels[run.status] || run.status) + ' · ' + run.provider + ' · ' + run.chat_id));
  for (const exchange of run.history || []) {
    row.append(element('p','Вопрос · ' + exchange.question), element('p','Ответ · ' + exchange.answer));
  }
  if (run.question && run.question !== run.history?.at(-1)?.question) row.append(element('p','Сообщение · ' + run.question));
  if (run.summary) row.append(element('p','Результат · ' + run.summary));
  const reportRows = run.report_rows || [];
  if (reportRows.length) {
    row.append(element('strong', run.preview ? 'Предпросмотр отчёта · без отправки' : 'Записи отчёта'));
    for (const entry of reportRows) {
      row.append(element('p', [entry.contact || entry.user_id,entry.answer,entry.summary].filter(Boolean).join(' · ')));
    }
  }
  if (run.config) {
    const details = document.createElement('details');
    details.append(element('summary','Настройки на момент запуска'),
      element('p',afterSendLabels[run.config.mode]), element('p',run.config.prompt),
      element('p',run.preview ? 'Получатель отчёта отключён для теста' : describeReport(run.config)));
    row.append(details);
  }
  return row;
}
function isCrmTask(task) {
  return task?.crm_branch_id != null || ['crm-first-lesson-daily','crm-first-lesson-poll'].includes(task?.id);
}
function taskAgentId(task) {
  return isCrmTask(task) && task.runner === 'crm-first-lesson' ? 'codex' : task.runner;
}
function taskCard(task) {
  const row = element('article',''); row.className = 'event';
  const actions = element('div',''); actions.className = 'flow-actions';
  const agent = tasksState.agents.find(item => item.id === taskAgentId(task));
  const area = tasksState.workspaces.find(item => item.id === task.workspace_id);
  const crm = isCrmTask(task);
  const hasCrmPreview = crm || task.id === 'crm-branch-profitability';
  const previewOnly = hasCrmPreview && !task.enabled;
  const run = actionButton(previewOnly ? 'Проверить без отправки' : 'Запустить сейчас',
    () => loadTasks({op:previewOnly ? 'preview-crm' : 'run',id:task.id}));
  run.disabled = (!agent && !crm) || tasksState.runs.some(item => item.task_id === task.id && activeTaskRun(item.status));
  actions.append(run);
  if (hasCrmPreview && task.enabled) {
    const preview = actionButton('Проверить без отправки', () => loadTasks({op:'preview-crm',id:task.id}));
    preview.disabled = run.disabled;
    actions.append(preview);
  }
  actions.append(actionButton('Настроить', () => openTask(task)),
    actionButton(task.enabled ? 'Пауза' : 'Возобновить', () => loadTasks({op:task.enabled ? 'pause' : 'resume',id:task.id})),
    actionButton('Удалить', () => {
      if (window.confirm('Удалить задачу «' + task.name + '»?')) loadTasks({op:'remove',id:task.id});
    }));
  row.append(element('strong',task.name),element('p',[agent ? agent.name + ' · ' + agent.model : 'Профиль недоступен',
    task.workspace_id ? area?.name || 'Область недоступна' : 'Без файлов',taskModes[task.send_mode]].join(' · ')),
    element('p',scheduleLabel(task) + ' · ' + task.timezone),
    element('small',task.enabled ? 'Следующий запуск · ' + taskDate(task.next_run, task.timezone) : 'На паузе'),actions);
  if (task.crm_branch_id != null) row.append(element('p','Филиал CRM · ' + task.crm_branch_name + ' · ' + task.crm_branch_id));
  if (task.dialog_config && task.send_mode !== 'none') {
    row.append(element('p','После отправки · ' + afterSendLabels[task.dialog_config.mode]));
    const test = actionButton('Проверить на моём аккаунте', () => selectTestRecipient(task,row,test));
    test.disabled = Boolean(task.dialog_revoked) || !task.dialog_config.question;
    if (!task.dialog_config.question) test.title = 'Для теста сохраните первое сообщение в настройках задачи.';
    actions.append(test);
  }
  return row;
}
async function selectTestRecipient(task, row, button) {
  button.disabled = true;
  try {
    const {expectations} = await api('expectations');
    if (!row.isConnected) return;
    const peers = new Map();
    for (const item of expectations) {
      if (item.provider === 'telegram' && item.source === 'direct' && item.status === 'matched' &&
          item.chat_id === item.user_id && item.message_id) {
        const key = item.account + '/' + item.user_id;
        if (!peers.has(key)) peers.set(key,item);
      }
    }
    const box = document.createElement('div'); box.className = 'event';
    const feedback = element('p',''); feedback.setAttribute('role','status');
    if (!peers.size) {
      feedback.textContent = 'Для теста нужен личный диалог Telegram, в котором уже получили ответ на прямое сообщение.';
      box.append(feedback);
    } else {
      const select = document.createElement('select');
      const label = element('label','Проверенный диалог Telegram');
      select.append(new Option('Выберите свой диалог',''));
      for (const item of peers.values()) select.append(new Option(
        'Telegram ' + item.user_id + ' · ' + item.question.slice(0,70) + ' · профиль ' + item.account,item.op_id));
      label.append(select);
      const runId = crypto.randomUUID().replaceAll('-','');
      const send = actionButton('Отправить тестовое сообщение', async () => {
        send.disabled = select.disabled = true;
        try {
          const result = await api('task-dialog/start',{task_id:task.id,proof_id:select.value,run_id:runId});
          if (!result.run_id) throw new Error('Проверьте журнал запуска.');
          feedback.textContent = 'Тест принят. Результат появится в разделе «Ответы на сообщения».';
          box.append(actionButton('Открыть результаты', () => showSection('reactions')));
        } catch (error) { feedback.textContent = error.message; send.disabled = false; }
      });
      send.disabled = true;
      select.onchange = () => { send.disabled = !select.value; };
      box.append(label,element('p','Сохранённая версия задачи отправит сообщения только в выбранный диалог. Отчёт останется в панели.'),send,feedback);
    }
    box.append(actionButton('Закрыть', () => {box.remove(); button.disabled = false;}));
    row.append(box);
  } catch (error) { button.disabled = false; $('tasks-message').textContent = error.message; }
}
function taskRun(run) {
  const row = element('article',''); row.className = 'event';
  const task = tasksState.tasks.find(t => t.id === run.task_id);
  row.append(element('strong',run.task_name),element('p',taskRunStatus[run.status] || run.status),
    element('small',[({manual:'Ручной запуск',preview:'Проверка без отправки'})[run.trigger] || 'По расписанию',
      taskDate(run.started_at ?? run.scheduled_at,task?.timezone),task?.timezone].filter(Boolean).join(' · ')));
  if (run.status === 'unknown') row.append(element('p','Проверьте результат перед повторным запуском.'));
  const pending = tasksState.pending.find(p => p.origin === 'scheduled' && p.id === run.operation_id);
  if (pending) {
    row.append(pendingSend(pending, decision => loadTasks(null,decision)));
  } else if (run.result) {
    const result = element('p',run.result); result.className = 'send-text'; row.append(result);
  }
  if (run.dispatch) {
    const deliveryLabels = {sent:'отправлен', pending:'ожидает подтверждения', ready:'в очереди', failed:'ошибка', unknown:'результат неизвестен', revoked:'отозван', sending:'отправляется'};
    const d = run.dispatch;
    row.append(element('p', `Участников: ${d.total} · Отправлено сейчас: ${d.delivered} · Отправлено ранее: ${d.prior_delivered} · Для ручной связи: ${d.manual} · Требуют проверки: ${d.pending} · В очереди или отправляются: ${d.in_flight}`));
    const states = [...new Set((d.report_deliveries || []).map(x => deliveryLabels[x.status] || x.status))];
    if (states.length) row.append(element('p','Отчёт оператору: ' + states.join(', ')));
  }
  if (run.status === 'pending') row.append(actionButton('Открыть подтверждения', () => showSection('sends')));
  return row;
}
function renderTaskHistory() {
  const id = $('task-history-filter').value;
  const runs = tasksState.runs.filter(run => !id || run.task_id === id);
  $('task-history').replaceChildren(...runs.map(taskRun));
  if (!runs.length) $('task-history').append(element('p','Запусков пока нет.'));
}
$('task-history-filter').onchange = renderTaskHistory;
async function loadTasks(change, decision) {
  if (!unlocked || $('tasks').hidden || $('tasks-controls').disabled) return;
  const revision = ++tasksRevision;
  clearTimeout(tasksTimer);
  $('tasks-controls').disabled = $('tasks-refresh').disabled = $('tasks-new').disabled = true;
  $('tasks-message').textContent = 'Загрузка…';
  let outcome = '';
  try {
    if (decision) {
      const result = await api('sends/decision',decision);
      outcome = decisionLabels[result.status] || decisionLabels.unknown;
    }
    if (revision !== tasksRevision) return;
    const state = await api('tasks',change || undefined);
    if (revision !== tasksRevision) return;
    tasksState = state;
    if (change) $('task-form').hidden = true;
    $('task-list').replaceChildren(...state.tasks.map(taskCard));
    if (state.can_install_crm_pilot) $('task-list').append(actionButton('Добавить опрос для основного филиала', () => loadTasks({op:'install-crm-pilot'})));
    if (!state.tasks.length) $('task-list').append(element('p','Задач пока нет.'));
    if (!state.agents.length) $('task-list').append(actionButton('Добавить профиль агента', () => showSection('agents')));
    const filter = $('task-history-filter');
    const selected = filter.value;
    const historyNames = new Map(state.runs.map(r => [r.task_id,r.task_name]));
    for (const task of state.tasks) historyNames.set(task.id,task.name);
    filter.replaceChildren(new Option('Все задачи',''), ...[...historyNames].map(([id,name]) => new Option(name,id)));
    if (historyNames.has(selected)) filter.value = selected;
    renderTaskHistory();
    const note = outcome || (['run','preview-crm'].includes(change?.op) ? 'Запуск поставлен в очередь.' : change ? 'Изменения сохранены.' : '');
    $('tasks-message').textContent = [note,state.approvals_offline ? 'Очередь подтверждений недоступна. Обновите список позже.' : ''].filter(Boolean).join(' ');
    if ($('task-form').hidden && state.runs.some(run => activeTaskRun(run.status)))
      tasksTimer = setTimeout(() => { if ($('task-form').hidden) loadTasks(); },3000);
  } catch (error) {
    if (revision === tasksRevision) $('tasks-message').textContent = decision?.decision === 'approve' ? decisionLabels.unknown : error.message;
  } finally {
    if (revision === tasksRevision) {
      $('tasks-controls').disabled = $('tasks-refresh').disabled = false;
      $('tasks-new').disabled = !tasksState?.agents.length;
    }
  }
}
function formSchedule() {
  const kind = $('task-frequency').value;
  if (kind === 'interval') return {kind,minutes:Number($('task-minutes').value)};
  if (kind === 'daily') return {kind,time:$('task-time').value};
  return {kind,time:$('task-time').value,days:[...$('task-days').querySelectorAll('input:checked')].map(e => Number(e.value))};
}
function setFrequency() {
  const kind = $('task-frequency').value;
  $('task-interval').hidden = kind !== 'interval'; $('task-minutes').required = kind === 'interval';
  $('task-at').hidden = kind === 'interval'; $('task-time').required = kind !== 'interval';
  $('task-minutes').disabled = kind !== 'interval'; $('task-time').disabled = kind === 'interval';
  $('task-days').hidden = kind !== 'weekdays';
}
function syncDialogueFields() {
  const sending = $('task-mode').value !== 'none';
  const after = $('task-after-send');
  after.disabled = !sending;
  if (!sending) after.value = 'finish';
  const responds = sending && after.value !== 'finish';
  const reports = responds && $('task-report-mode').value !== 'none';
  $('task-dialog-settings').hidden = !sending;
  $('task-answer-settings').hidden = !responds;
  const grantAvailable = responds && $('task-mode').value === 'auto';
  $('task-participant-field').hidden = !grantAvailable;
  $('task-participant-grant').disabled = !grantAvailable;
  const scoped = grantAvailable && $('task-participant-grant').checked;
  const task = tasksState.tasks.find(task => task.id === $('task-form').dataset.id);
  const crm = isCrmTask(task) && task.id !== 'crm-first-lesson-poll';
  $('task-participant-help').hidden = !scoped;
  $('task-participant-help').textContent = crm ? 'Участники выбираются из CRM по правилам этого опроса.' :
    'В поле «Что сделать при запуске» укажите каждого адресата на отдельной строке, например telegram:123456. Заполните первое сообщение для участников.';
  $('task-question').required = scoped && !crm;
  $('task-report-target').hidden = !reports;
  for (const id of ['task-reply-prompt','task-report-mode']) $(id).disabled = !responds;
  $('task-report-account').disabled = $('task-report-recipient').disabled = !reports;
  $('task-report-account').required = $('task-report-recipient').required = reports;
  $('task-reply-prompt').required = after.value === 'dialog';
}
function formDialogue() {
  const mode = $('task-after-send').value;
  const report = mode === 'finish' ? 'none' : $('task-report-mode').value;
  return {mode,participant_grant:!$('task-participant-grant').disabled && $('task-participant-grant').checked,question:$('task-question').value.trim(),prompt:$('task-reply-prompt').value.trim(),
    report_mode:report,report_account:report === 'none' ? '' : $('task-report-account').value,
    report_recipient:report === 'none' ? '' : $('task-report-recipient').value.trim()};
}
async function loadReportAccounts(form, revision, current) {
  const select = $('task-report-account');
  select.replaceChildren(new Option('Выберите профиль Telegram',''));
  if (current) { select.append(new Option(current,current)); select.value = current; }
  try {
    const {servers} = await api('connections');
    if (!unlocked || form.hidden || form.dataset.revision !== revision) return;
    const profiles = servers.filter(s => s.provider === 'telegram' && s.status === 'connected' && s.account_id);
    const chosen = select.value;
    select.replaceChildren(new Option('Выберите профиль Telegram',''));
    for (const s of profiles) select.append(new Option(
      [accountProfileText(s),s.account_id].filter(Boolean).join(' · '),s.account_id));
    if (chosen && !profiles.some(s => s.account_id === chosen)) select.append(new Option(chosen + ' · недоступен',chosen));
    select.value = chosen || (profiles.length === 1 ? profiles[0].account_id : '');
    if (select.value && !$('task-report-target').hidden) searchReportChats();
  } catch (error) {
    if (unlocked && !form.hidden && form.dataset.revision === revision) $('tasks-message').textContent = error.message;
  }
}
function openTask(task) {
  clearTimeout(tasksTimer); previewRevision++;
  const form = $('task-form');
  form.reset(); form.dataset.id = task?.id || '';
  $('task-form-title').textContent = task ? 'Настроить задачу' : 'Новая задача';
  $('task-agent').replaceChildren(...tasksState.agents.map(a => new Option(a.name + ' · ' + a.model,a.id)));
  $('task-area').replaceChildren(new Option('Без файлов',''), ...tasksState.workspaces.map(w => new Option(w.name,w.id)));
  const crm = isCrmTask(task);
  $('task-mode').querySelector('option[value="none"]').disabled = crm;
  $('task-instruction').readOnly = crm;
  if (task) {
    $('task-agent').value = taskAgentId(task);
    $('task-area').value = task.workspace_id;
    if (task.workspace_id && !$('task-area').value) {
      const missing = new Option('Область недоступна — выберите замену',task.workspace_id); missing.disabled = true;
      $('task-area').append(missing); missing.selected = true;
    }
  }
  $('task-area').onchange();
  $('task-name').value = task?.name || ''; $('task-instruction').value = task?.instruction || '';
  $('task-mode').value = task?.send_mode || 'none'; $('task-enabled').checked = task?.enabled ?? true;
  $('task-catchup').checked = Boolean(task?.catch_up);
  $('task-peer-status').textContent = '';
  const config = task?.dialog_config;
  $('task-after-send').value = config?.mode || (task?.expect_reply ? 'collect' : 'finish');
  $('task-question').value = config?.question || '';
  $('task-reply-prompt').value = config?.prompt || 'Срок ожидания: 3 дня\nМаксимум уточнений: 1';
  $('task-participant-grant').checked = config?.participant_grant === true;
  $('task-report-mode').value = config?.report_mode || 'none';
  const recipient = $('task-report-recipient');
  recipient.replaceChildren(new Option('Выберите личный чат',''));
  if (config?.report_recipient) {
    recipient.append(new Option('Telegram · ' + config.report_recipient, config.report_recipient));
    recipient.value = config.report_recipient;
  }
  form.dataset.revision = String(previewRevision);
  loadReportAccounts(form, form.dataset.revision, config?.report_account || '');
  syncDialogueFields();
  form.dataset.originalDialog = JSON.stringify(formDialogue());
  $('task-frequency').value = task?.schedule.kind || 'daily'; $('task-time').value = task?.schedule.time || '09:00';
  $('task-minutes').value = task?.schedule.minutes || 60;
  $('task-days').querySelectorAll('input').forEach((input,i) => { input.checked = (task?.schedule.days || [0,1,2,3,4]).includes(i); });
  $('task-zone').value = task?.timezone || Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC';
  setFrequency(); $('task-times').textContent = task?.upcoming?.map(t=>taskDate(t,task.timezone)).join(' · ') || '';
  form.hidden = false; $('task-name').focus();
}
$('task-area').onchange = () => {
  const area = tasksState.workspaces.find(w => w.id === $('task-area').value);
  $('task-area-info').textContent = area ? areaSummary(area) : '';
};
for (const [i,name] of weekNames.entries()) {
  const label = element('label',''); const input = document.createElement('input');
  input.type = 'checkbox'; input.value = i; label.append(input,name); $('task-days').append(label);
}
for (const zone of ['UTC',...(Intl.supportedValuesOf?.('timeZone') || [])]) $('task-zones').append(new Option(zone,zone));
for (const id of ['task-mode','task-after-send','task-report-mode','task-participant-grant']) $(id).onchange = () => {
  syncDialogueFields();
  if (!$('task-report-target').hidden && $('task-report-account').value) searchReportChats();
};
$('task-report-account').onchange = () => {
  $('task-report-recipient').replaceChildren(new Option('Выберите личный чат',''));
  $('task-peer-query').value = $('task-peer-status').textContent = '';
  if ($('task-report-account').value) searchReportChats();
};
let reportSearchRevision = 0;
async function searchReportChats() {
  const account = $('task-report-account').value;
  const revision = $('task-form').dataset.revision;
  if (!account) { $('task-peer-status').textContent = 'Сначала выберите аккаунт Telegram.'; return; }
  const search = ++reportSearchRevision;
  $('task-peer-status').textContent = 'Ищем личные чаты…';
  try {
    const {chats} = await api('reactions/chats',{account, kind:'dm', query:$('task-peer-query').value.trim()});
    if (search !== reportSearchRevision || $('task-form').hidden || $('task-form').dataset.revision !== revision || $('task-report-account').value !== account) return;
    const select = $('task-report-recipient');
    const chosen = select.selectedOptions[0];
    const options = chatOptions(chats.filter(chat => /^[1-9][0-9]{0,18}$/.test(chat.id)));
    select.replaceChildren(new Option('Выберите личный чат',''),...options);
    if (chosen?.value) {
      if (!options.some(option => option.value === chosen.value)) select.append(chosen);
      select.value = chosen.value;
    }
    $('task-peer-status').textContent = options.length ? '' : 'Среди доступных личных чатов совпадений нет.';
  } catch (error) {
    if (search === reportSearchRevision && !$('task-form').hidden && $('task-form').dataset.revision === revision) $('task-peer-status').textContent = error.message;
  }
}
$('task-peer-search').onclick = searchReportChats;
$('task-peer-query').onkeydown = event => {
  if (event.key === 'Enter') { event.preventDefault(); searchReportChats(); }
};
$('task-frequency').onchange = setFrequency;
for (const id of ['task-frequency','task-time','task-minutes','task-days','task-zone']) {
  $(id).addEventListener('input', () => { previewRevision++; $('task-times').textContent = ''; });
}
$('task-preview').onclick = async () => {
  const revision = ++previewRevision;
  $('task-times').textContent = 'Расчёт…';
  try {
    const {next} = await api('tasks/preview',{schedule:formSchedule(),timezone:$('task-zone').value.trim()});
    if (revision === previewRevision) $('task-times').textContent = next.map(t => taskDate(t,$('task-zone').value.trim())).join(' · ');
  } catch (error) { if (revision === previewRevision) $('task-times').textContent = error.message; }
};
$('task-form').onsubmit = event => {
  event.preventDefault();
  const schedule = formSchedule();
  if (schedule.kind === 'weekdays' && !schedule.days.length) {
    $('task-times').textContent = 'Отметьте хотя бы один день недели.'; return;
  }
  const form = $('task-form');
  const previous = tasksState.tasks.find(t => t.id === form.dataset.id);
  const config = formDialogue();
  const configureDialog = previous?.dialog_config || isCrmTask(previous) && $('task-mode').value === 'auto' ||
    JSON.stringify(config) !== form.dataset.originalDialog ||
    (!previous && $('task-mode').value !== 'none');
  loadTasks({op:'save',id:form.dataset.id || 'task-' + crypto.randomUUID(),
    name:$('task-name').value.trim(),runner:$('task-agent').value,workspace_id:$('task-area').value,
    instruction:$('task-instruction').value.trim(),schedule,timezone:$('task-zone').value.trim(),
    send_mode:$('task-mode').value,enabled:$('task-enabled').checked,catch_up:$('task-catchup').checked,...(configureDialog ? {dialog_config:config} : {})});
};
$('task-cancel').onclick = () => { previewRevision++; $('task-form').hidden = true; $('tasks-new').focus(); };
$('tasks-new').onclick = () => openTask(null);
$('tasks-refresh').onclick = () => loadTasks();
window.addEventListener('pagehide',clearTasks);
const sections = ['accounts','operations','sends','reactions','agents','tasks'];
const mobileNavigation = window.matchMedia('(max-width: 640px)');
function setMoreOpen(open) {
  $('nav-more').setAttribute('aria-expanded', String(open));
  $('nav-extra').hidden = mobileNavigation.matches && !open;
}
$('nav-more').onclick = () => {
  const open = $('nav-extra').hidden;
  setMoreOpen(open);
  if (open) $('nav-extra').querySelector('button').focus();
};
$('nav-extra').addEventListener('keydown', event => {
  if (event.key === 'Escape' && mobileNavigation.matches) {
    setMoreOpen(false);
    $('nav-more').focus();
  }
});
mobileNavigation.addEventListener('change', () => setMoreOpen(false));
setMoreOpen(false);
function showSection(name) {
  if ($('nav-extra').contains(document.activeElement) && mobileNavigation.matches) $('nav-more').focus();
  setMoreOpen(false);
  $('accounts-view').hidden = name !== 'accounts';
  $('operations').hidden = name !== 'operations';
  $('sends').hidden = name !== 'sends';
  $('reactions').hidden = name !== 'reactions';
  $('agents').hidden = name !== 'agents';
  $('tasks').hidden = name !== 'tasks';
  for (const section of sections) {
    const button = $('nav-' + section);
    if (name === section) button.setAttribute('aria-current', 'page');
    else button.removeAttribute('aria-current');
  }
  if (name === 'operations') loadOperations();
  else {
    journalRequest++;
    $('refresh-operations').disabled = false;
    $('operations-rows').replaceChildren();
    $('operations-message').textContent = '';
  }
  if (name === 'sends') loadSends();
  else clearSends();
  if (name === 'reactions') loadReactions();
  else clearReactions();
  if (name === 'agents') loadAgents();
  else clearAgents();
  if (name === 'tasks') loadTasks();
  else clearTasks();
}
for (const name of sections) $('nav-' + name).onclick = () => showSection(name);
$('refresh-sends').onclick = () => loadSends();
$('refresh-operations').onclick = loadOperations;
window.addEventListener('pagehide', clearSends);
let activeLogin = false;
let showLoginResult = false;
let canRestartLogin = false;
let previousPhase = null;
let returnToAccount = null;
const serviceName = provider => ({max:'MAX', telegram:'Telegram', whatsapp:'WhatsApp', vk:'ВКонтакте'})[provider] || provider;

function accountError(error) {
  if ($('account-dialog').open) $('account-error').textContent = error.message;
  else showError(error);
}

function showAccountForm(server) {
  returnToAccount = server?.name || null;
  showLoginResult = false;
  previousPhase = null;
  $('target').value = server?.name || '';
  $('provider').value = server?.provider || 'telegram';
  $('provider').disabled = Boolean(server);
  $('vk-method').value = server?.provider === 'vk' ? (server.auth_method || 'oauth') : 'browser';
  $('vk-method').disabled = server?.provider === 'vk';
  $('vk-client-id').value = vkApp.client_id || '';
  $('vk-redirect').value = vkApp.redirect_uri || 'https://localhost/vk/callback';
  $('account-title').textContent = server ? 'Повторный вход · ' + server.name : 'Добавить аккаунт';
  $('account-error').textContent = '';
  $('flow').hidden = true;
  $('start-form').hidden = false;
  $('close-account-dialog').disabled = false;
  $('account-dialog').showModal();
  $('provider').onchange();
  (server ? $('start') : $('provider')).focus();
}

$('add-account').onclick = () => showAccountForm();
$('close-account-dialog').onclick = () => { if (!activeLogin) $('account-dialog').close(); };
$('account-dialog').oncancel = event => { if (activeLogin) event.preventDefault(); };
$('account-dialog').onclose = () => {
  showLoginResult = canRestartLogin = false;
  previousPhase = null;
  credentialsLoaded = false;
  $('api-id').value = $('api-hash').value = $('twofa').value = '';
  $('api-hash').type = 'password';
  $('show-api-hash').textContent = 'Показать';
  $('show-api-hash').setAttribute('aria-pressed', 'false');
  $('qr').removeAttribute('src');
  $('vk-callback-url').value = '';
  $('vk-authorize').removeAttribute('href');
  if (unlocked) {
    const opener = returnToAccount && document.querySelector('[data-login-for="' + CSS.escape(returnToAccount) + '"]');
    if (opener && !opener.disabled) {
      accountSettingsOpen = returnToAccount;
      syncAccountSettings();
      opener.focus();
    } else $('add-account').focus();
  }
  returnToAccount = null;
};

function render(data) {
  if (!unlocked) return;
  telegramApiSaved = Boolean(data.telegram_api_saved);
  vkApp = data.vk_app || {};
  $('telegram-saved').hidden = !telegramApiSaved;
  const job = data.login;
  const nextActive = Boolean(job && ['connecting','qr','password','authorize','browser'].includes(job.phase));
  if (activeLogin !== nextActive) {
    for (const button of $('connections').querySelectorAll('button')) {
      button.disabled = nextActive || button.dataset.unavailable === 'true';
    }
    activeLogin = nextActive;
  }
  $('add-account').disabled = activeLogin;
  if (activeLogin && !$('account-dialog').open) {
    $('account-title').textContent = 'Подключение · ' + serviceName(job.provider);
    $('account-error').textContent = '';
    $('account-dialog').showModal();
  }
  if (activeLogin) showLoginResult = true;
  if ((activeLogin || showLoginResult) && job && $('account-dialog').open) {
    $('start-form').hidden = !canRestartLogin || !['error','cancelled'].includes(job.phase);
    $('close-account-dialog').disabled = activeLogin;
    $('flow').hidden = false;
    $('phase').textContent = ({connecting:'Подключаемся',qr:'Отсканируйте QR',password:'Двухфакторная защита',authorize:'Вход через VK ID',browser:'Вход в окне VK',connected:'Аккаунт подключён',saved:'Сессия сохранена',error:'Не удалось войти',cancelled:'Вход отменён'})[job.phase];
    $('message').textContent = job.message;
    $('remaining').textContent = activeLogin && !job.attaching ? 'До завершения попытки: ' + job.seconds_left + ' с' : '';
    $('qr').hidden = !job.qr; $('qr-help').hidden = !job.qr;
    if (job.qr) $('qr').src = job.qr; else $('qr').removeAttribute('src');
    $('qr-help').textContent = job.provider === 'whatsapp'
      ? 'В WhatsApp на телефоне откройте «Связанные устройства» → «Привязка устройства».'
      : 'На телефоне откройте настройки мессенджера → устройства → подключить устройство.';
    $('vk-callback-form').hidden = job.phase !== 'authorize';
    if (job.phase === 'authorize' && job.authorization_url?.startsWith('https://id.vk.ru/authorize?')) {
      $('vk-authorize').href = job.authorization_url;
    } else {
      $('vk-authorize').removeAttribute('href');
      $('vk-callback-url').value = '';
    }
    $('password-form').hidden = job.phase !== 'password';
    $('cancel').hidden = !activeLogin || job.attaching;
    $('retry').hidden = job.phase !== 'saved';
    if (job.phase !== previousPhase) {
      if (job.phase === 'password') $('twofa').focus();
      if (job.phase === 'qr') $('cancel').focus();
      if (job.phase === 'authorize') $('vk-authorize').focus();
      if (!activeLogin) {
        ($('retry').hidden ? $('close-account-dialog') : $('retry')).focus();
        if (!$('start-form').hidden) $('provider').onchange();
      }
    }
    previousPhase = job.phase;
  }
  $('saved-section').hidden = !data.saved.length;
  const nextSaved = JSON.stringify([data.saved, activeLogin]);
  if (savedView === nextSaved) return;
  savedView = nextSaved;
  $('saved').replaceChildren(...data.saved.map(item => {
    const li = document.createElement('li');
    li.textContent = serviceName(item.provider) + ' · ' + (item.target || item.id) + ' · ' + new Date(item.created_at * 1000).toLocaleString('ru');
    const button = document.createElement('button'); button.textContent = 'Подключить'; button.disabled = activeLogin;
    button.onclick = async () => {
      button.disabled = true;
      try {
        await api('retry', {id:item.id});
        if (!unlocked) return;
        canRestartLogin = false;
        showLoginResult = true;
        $('account-title').textContent = 'Подключение · ' + (item.target || item.id);
        $('account-error').textContent = '';
        if (!$('account-dialog').open) $('account-dialog').showModal();
        render(await api('status'));
      } catch(e) { accountError(e); }
      finally { button.disabled = activeLogin; }
    };
    li.append(' ', button);
    return li;
  }));
}
async function poll() {
  if (unlocked) { try { render(await api('status')); await connections(); refreshSendsCount(); } catch (e) { showError(e); } }
  setTimeout(poll, 1500);
}
let accountSettingsOpen = null;
function accountStatusText(server) {
  if (server.auth_method === 'browser' && server.signin_required) return 'Требуется вход в VK';
  return ({connected:'Подключён',connecting:'Подключается',disconnected:'Нет соединения',logout_pending:'Выход не подтверждён'})[server.status] || server.status;
}
function accountProfileText(server) {
  if (server.provider !== 'vk') return server.name;
  return server.name + ' · ' + (server.auth_method === 'browser' ? 'Профиль Edge' : 'VK ID');
}
function accountSettingsButton(server) {
  const settings = document.createElement('button');
  settings.textContent = 'Настроить';
  settings.dataset.settingsFor = server.name;
  settings.setAttribute('aria-controls', 'account-settings-' + server.name);
  settings.setAttribute('aria-expanded', String(accountSettingsOpen === server.name));
  settings.disabled = activeLogin;
  settings.onclick = () => {
    accountSettingsOpen = accountSettingsOpen === server.name ? null : server.name;
    syncAccountSettings();
  };
  return settings;
}
function accountSettingsPanel(server) {
  const browserLogin = server.auth_method === 'browser';
  const panel = document.createElement('div');
  panel.className = 'account-settings';
  panel.id = 'account-settings-' + server.name;
  panel.dataset.settingsDetail = server.name;
  panel.setAttribute('role', 'region');
  panel.setAttribute('aria-label', 'Настройки · ' + server.name);
  panel.hidden = accountSettingsOpen !== server.name;
  const status = document.createElement('span');
  status.className = server.status === 'connected' ? 'badge' : 'badge warn';
  status.textContent = accountStatusText(server);
  const summary = document.createElement('p');
  summary.append('Профиль: ' + accountProfileText(server), document.createElement('br'), 'Состояние: ', status);
  const actions = document.createElement('div'); actions.className = 'actions';
  const login = document.createElement('button'); login.textContent = 'Повторный вход';
  login.setAttribute('aria-label', 'Повторный вход · ' + server.name);
  login.dataset.loginFor = server.name;
  login.dataset.unavailable = String(loggingOut.has(server.name) || server.status === 'logout_pending');
  login.disabled = activeLogin || login.dataset.unavailable === 'true';
  login.onclick = () => showAccountForm(server);
  const logout = document.createElement('button'); logout.className = 'danger';
  const label = browserLogin ? 'Подтвердить выход' : server.status === 'logout_pending' ? 'Повторить выход' : 'Выйти из аккаунта';
  logout.textContent = loggingOut.has(server.name) ? 'Завершаем сессию…' : label;
  logout.setAttribute('aria-label', label + ' · ' + server.name);
  logout.dataset.unavailable = String(loggingOut.has(server.name));
  logout.disabled = activeLogin || loggingOut.has(server.name);
  logout.onclick = async () => {
    const prompt = browserLogin
      ? 'Проверить выход из VK в выделенном профиле Edge? Если вы уже вышли, хаб отключит аккаунт.'
      : 'Выйти из аккаунта ' + server.name + ' (' + serviceName(server.provider) + ')? Сессия завершится. Для подключения потребуется новый вход.';
    if (!confirm(prompt)) return;
    loggingOut.add(server.name); login.disabled = logout.disabled = true; logout.textContent = 'Завершаем сессию…';
    try {
      await api('accounts/logout', {name:server.name});
      $('error').textContent = ''; render(await api('status'));
    } catch (e) { showError(e); }
    finally {
      loggingOut.delete(server.name);
      connectionsView = null;
      await connections().catch(showError);
      if (document.activeElement === document.body) $('add-account').focus();
    }
  };
  if (browserLogin) {
    const toggle = document.createElement('button');
    toggle.textContent = server.manual_window ? 'Вернуть в фон' : 'Открыть окно VK';
    toggle.disabled = activeLogin;
    toggle.onclick = async () => {
      toggle.disabled = true;
      try {
        await api('accounts/browser', {name:server.name, visible:!server.manual_window});
        await connections();
      } catch (e) { showError(e); }
      finally { toggle.disabled = activeLogin; }
    };
    actions.append(toggle);
  }
  actions.append(login,logout);
  panel.append(element('b', serviceName(server.provider) + ' · настройки'), summary, actions);
  return panel;
}
function syncAccountSettings() {
  for (const button of $('connections').querySelectorAll('[data-settings-for]')) {
    const open = button.dataset.settingsFor === accountSettingsOpen;
    button.setAttribute('aria-expanded', String(open));
    const panel = $('account-settings-' + button.dataset.settingsFor);
    if (panel) panel.hidden = !open;
  }
}
async function connections() {
  const data = await api('connections');
  if (!unlocked) return;
  const nextConnections = JSON.stringify([data.online, data.servers, [...loggingOut]]);
  if (connectionsView === nextConnections) return;
  connectionsView = nextConnections;
  if (!data.servers.some(item => item.name === accountSettingsOpen)) accountSettingsOpen = null;
  $('connections').replaceChildren(...data.servers.flatMap(server => {
    const card = document.createElement('div'); card.className = 'row';
    const mark = document.createElement('span'); mark.className = 'mark' + (server.provider === 'max' ? ' max' : '');
    mark.textContent = server.provider === 'telegram' ? 'TG' : serviceName(server.provider).slice(0,1);
    mark.setAttribute('aria-hidden', 'true');
    const info = document.createElement('div'); info.className = 'identity';
    const title = document.createElement('h3'); title.textContent = serviceName(server.provider);
    const profile = document.createElement('div'); profile.className = 'sub';
    profile.textContent = accountProfileText(server) + ' · ' + accountStatusText(server);
    info.append(title, profile);
    card.append(mark, info, accountSettingsButton(server));
    const settings = accountSettingsPanel(server);
    if (server.status === 'disconnected' || server.signin_required) {
      const login = settings.querySelector('[data-login-for]');
      login.textContent = 'Войти снова';
      card.append(login);
    }
    return [card, settings];
  }));
  if (!data.online) $('connections').textContent = 'Шлюз недоступен';
  else if (!data.servers.length) $('connections').textContent = 'Пока нет подключённых аккаунтов.';
}
$('unlock-form').onsubmit = async event => {
  event.preventDefault(); const password = $('admin-password').value; $('admin-password').value = '';
  try { await api('unlock',{password}); unlocked = true; $('unlock').hidden = true; $('workspace').hidden = false; $('error').textContent = ''; render(await api('status')); await connections(); refreshSendsCount(true); } catch(e) { showError(e); }
};
$('provider').onchange = async () => {
  const tg = $('provider').value === 'telegram';
  const vk = $('provider').value === 'vk';
  const oauth = vk && $('vk-method').value === 'oauth';
  $('vk-method-fields').hidden = !vk;
  $('vk-browser-help').hidden = oauth;
  $('vk-fields').hidden = !oauth;
  $('vk-client-id').required = $('vk-redirect').required = oauth;
  $('start').textContent = !vk ? 'Получить QR для входа' : oauth ? 'Начать вход через VK ID' : 'Подключить профиль VK';
  $('telegram-fields').hidden = !tg;
  $('api-id').required = tg; $('api-hash').required = tg;
  if (!tg || !unlocked || credentialsLoaded) return;
  credentialsLoaded = true;
  try {
    const saved = await api('telegram-api');
    if (!unlocked || !$('account-dialog').open) return;
    if (!$('api-id').value) $('api-id').value = saved.api_id || '';
    if (!$('api-hash').value) $('api-hash').value = saved.api_hash || '';
  } catch (error) { credentialsLoaded = false; accountError(error); }
};
$('vk-method').onchange = () => $('provider').onchange();
$('show-api-hash').onclick = () => {
  const show = $('api-hash').type === 'password';
  $('api-hash').type = show ? 'text' : 'password';
  $('show-api-hash').textContent = show ? 'Скрыть' : 'Показать';
  $('show-api-hash').setAttribute('aria-pressed', String(show));
};
$('start-form').onsubmit = async event => {
  event.preventDefault(); $('start').disabled = true; $('account-error').textContent = '';
  const provider = $('provider').value;
  const data = {provider};
  if (provider === 'telegram') Object.assign(data, {api_id:$('api-id').value,api_hash:$('api-hash').value});
  if (provider === 'vk') data.auth_method = $('vk-method').value;
  if (data.auth_method === 'oauth') Object.assign(data, {client_id:$('vk-client-id').value.trim(),redirect_uri:$('vk-redirect').value.trim()});
  if ($('target').value) data.target = $('target').value;
  try {
    await api('start',data);
    if (!unlocked) return;
    canRestartLogin = showLoginResult = true;
    render(await api('status'));
  } catch(e) { accountError(e); } finally { $('start').disabled = false; }
};
$('password-form').onsubmit = async event => {
  event.preventDefault(); const password = $('twofa').value; $('twofa').value = '';
  try { await api('password',{password}); render(await api('status')); } catch(e) { accountError(e); }
};
$('vk-callback-form').onsubmit = async event => {
  event.preventDefault();
  const callback_url = $('vk-callback-url').value.trim();
  $('vk-callback-url').value = '';
  try { await api('vk/callback',{callback_url}); render(await api('status')); } catch(e) { accountError(e); }
};
$('cancel').onclick = async () => {
  try { await api('cancel',{}); render(await api('status')); $('account-dialog').close(); }
  catch(e) { accountError(e); }
};
$('refresh').onclick = () => connections().catch(showError);
(async () => { try { const data = await api('status'); unlocked = true; $('unlock').hidden = true; $('workspace').hidden = false; render(data); await connections(); refreshSendsCount(true); } catch (_) {} poll(); })();

$('retry').onclick = async () => {
  try { await api('retry', {}); render(await api('status')); } catch(e) { accountError(e); }
};

$('logout').onclick = async () => {
  try {
    await api('logout', {});
    unlocked = false;
    showSection('accounts');
    savedView = connectionsView = null;
    document.querySelectorAll('form').forEach(form => form.reset());
    $('qr').removeAttribute('src');
    $('connections').replaceChildren(); $('saved').replaceChildren();
    $('workspace').hidden = true; $('unlock').hidden = false;
    $('error').textContent = '';
    location.reload();
  } catch (error) { showError(error); }
};
