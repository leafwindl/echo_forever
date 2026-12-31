'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { createRequire } = require('node:module');
const { test } = require('node:test');

// Run with DevEco's Node. TYPESCRIPT_PATH can point to another installed compiler.
const devEco = process.env.DEVECO_STUDIO_HOME || 'D:/Devstudio/DevEco Studio';
const ts = process.env.TYPESCRIPT_PATH
  ? require(process.env.TYPESCRIPT_PATH)
  : createRequire(path.join(devEco, 'tools/hvigor/hvigor-ohos-plugin/package.json'))('typescript');
const project = path.resolve(__dirname, '..');
const ets = path.join(project, 'entry/src/main/ets');

function compile(source, imports = {}) {
  const output = ts.transpileModule(source, {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 }
  }).outputText;
  const module = { exports: {} };
  const resolve = (name) => {
    assert.ok(Object.hasOwn(imports, name), `Unexpected import: ${name}`);
    return imports[name];
  };
  new Function('require', 'module', 'exports', output)(resolve, module, module.exports);
  return module.exports;
}

const models = compile(fs.readFileSync(path.join(ets, 'model/ApiModels.ets'), 'utf8'));
const config = compile(fs.readFileSync(path.join(ets, 'common/AppConfig.ets'), 'utf8'));

function clientHarness(handler) {
  const calls = [];
  let destroyed = 0;
  let cleared = 0;
  const saved = [];
  const session = {
    accessToken: 'expired-access',
    refreshToken: 'refresh',
    tokenType: 'Bearer',
    deviceId: 'device'
  };
  const http = {
    RequestMethod: { GET: 'GET', POST: 'POST', PUT: 'PUT', PATCH: 'PATCH', DELETE: 'DELETE' },
    createHttp: () => ({
      request: async (url, options) => {
        calls.push({ url, options });
        return handler(url, options);
      },
      destroy: () => destroyed++
    })
  };
  const { ApiClient } = compile(
    fs.readFileSync(path.join(ets, 'common/ApiClient.ets'), 'utf8'),
    {
      '@ohos.net.http': { default: http },
      '@ohos.util': { default: {} },
      '@ohos.request': { default: {} },
      '@ohos.app.ability.common': { default: {} },
      './AppConfig': config,
      '../model/ApiModels': models
    }
  );
  const client = new ApiClient(
    async () => session,
    async (next) => saved.push({ ...next }),
    async () => cleared++
  );
  return { client, session, calls, saved, destroyed: () => destroyed, cleared: () => cleared };
}

function response(code, body) {
  return { responseCode: code, result: JSON.stringify(body) };
}

test('Harmony reviews server-bound confirmations with the signed-in session', async () => {
  const pending = {
    confirmation_id: 'pending/1',
    effect_type: 'schedule_create',
    status: 'pending',
    arguments: { intent: '喝水' },
  };
  const { client, calls } = clientHarness(async (url) => {
    if (url.endsWith('/chat/confirmations')) return response(200, [pending]);
    return response(200, { ...pending, status: url.endsWith('/confirm') ? 'confirmed' : 'rejected' });
  });
  const { EchoRepository } = compile(fs.readFileSync(path.join(ets, 'data/EchoRepository.ets'), 'utf8'), {
    '../common/ApiClient': {},
    '../common/AppConfig': config,
    '../model/ApiModels': models,
    '../model/AppRelease': {},
  });
  const repository = new EchoRepository(client);
  assert.deepEqual(await repository.listConfirmations(), [pending]);
  assert.equal((await repository.reviewConfirmation(pending.confirmation_id, true)).status, 'confirmed');
  assert.equal((await repository.reviewConfirmation(pending.confirmation_id, false)).status, 'rejected');
  assert.deepEqual(calls.map(({ url, options }) => [new URL(url).pathname, options.method]), [
    ['/chat/confirmations', 'GET'],
    ['/chat/confirmations/pending%2F1/confirm', 'POST'],
    ['/chat/confirmations/pending%2F1/reject', 'POST'],
  ]);
  for (const { options } of calls) {
    assert.equal(options.header.Authorization, 'Bearer expired-access');
    assert.equal(options.extraData, undefined);
  }
});

test('Harmony reads and controls long tasks through the authenticated task API', async () => {
  const task = {
    task_id: 'task/1', goal: '比较研究动机', status: 'paused',
    materials: [{ material_id: 'b', title: '论文 B', included: true }],
    progress: { completed: 1, total: 3 }, result: null, notify_on_completion: false,
    created_at: '2026-12-21T04:00:00Z', updated_at: '2026-12-21T04:01:00Z'
  };
  const { client, calls } = clientHarness(async (url, options) => {
    if (url.endsWith('/agent/tasks')) {
      return options.method === 'GET' ? response(200, { items: [task] }) : response(201, task);
    }
    return response(200, task);
  });
  const { EchoRepository } = compile(fs.readFileSync(path.join(ets, 'data/EchoRepository.ets'), 'utf8'), {
    '../common/ApiClient': {},
    '../common/AppConfig': config,
    '../model/ApiModels': models,
    '../model/AppRelease': {},
  });
  const repository = new EchoRepository(client);
  const materials = ['A', 'B', 'C'].map((label) => ({ title: `论文 ${label}`, text: `正文 ${label}` }));
  assert.deepEqual(await repository.listLongTasks(), [task]);
  assert.deepEqual(await repository.createLongTask(task.goal, materials, false), task);
  assert.deepEqual(await repository.getLongTask(task.task_id), task);
  assert.deepEqual(await repository.controlLongTask(task.task_id, 'exclude', 'b'), task);
  assert.deepEqual(await repository.controlLongTask(task.task_id, 'resume'), task);
  assert.deepEqual(calls.map(({ url, options }) => [new URL(url).pathname, options.method]), [
    ['/agent/tasks', 'GET'],
    ['/agent/tasks', 'POST'],
    ['/agent/tasks/task%2F1', 'GET'],
    ['/agent/tasks/task%2F1/control', 'POST'],
    ['/agent/tasks/task%2F1/control', 'POST'],
  ]);
  assert.deepEqual(JSON.parse(calls[1].options.extraData), { goal: task.goal, materials, notify_on_completion: false });
  assert.deepEqual(JSON.parse(calls[3].options.extraData), { action: 'exclude', material_id: 'b' });
  assert.deepEqual(JSON.parse(calls[4].options.extraData), { action: 'resume' });
  for (const { options } of calls) {
    assert.equal(options.header.Authorization, 'Bearer expired-access');
  }
});

test('an older task poll cannot replace a pause result or restore an excluded material', async () => {
  const source = fs.readFileSync(path.join(ets, 'pages/LongTasksPage.ets'), 'utf8');
  const pageLogic = source.slice(0, source.indexOf('  @Builder'))
    .replace('@Component\nexport struct', 'export class')
    .replaceAll('@State ', '') + '}';
  const { LongTasksPage } = compile(pageLogic, { '../model/ApiModels': models });
  const running = {
    task_id: 'task-1', status: 'running', materials: [
      { material_id: 'a', title: '论文 A', included: true },
      { material_id: 'b', title: '论文 B', included: true },
    ],
  };
  const paused = { ...running, status: 'paused' };
  const scoped = { ...paused, materials: [running.materials[0], { ...running.materials[1], included: false }] };
  const page = new LongTasksPage();
  let finishPoll;
  let reads = 0;
  const actions = [];
  page.repository = {
    getLongTask: async () => {
      if (reads++ === 0) return running;
      return new Promise((resolve) => { finishPoll = resolve; });
    },
    controlLongTask: async (id, action, materialId) => {
      actions.push([id, action, materialId]);
      return action === 'pause' ? paused : scoped;
    },
  };
  page.showDetail(running);
  await new Promise(setImmediate);
  const oldPoll = page.refresh();
  await page.control('pause');
  assert.equal(page.selected.status, 'paused');
  await page.control('exclude', 'b');
  finishPoll(running);
  await oldPoll;
  assert.deepEqual(page.selected, scoped);
  await page.control('exclude', 'a');
  assert.deepEqual(actions, [['task-1', 'pause', undefined], ['task-1', 'exclude', 'b']]);
});

function refreshResponse() {
  return response(200, { access_token: 'fresh-access', refresh_token: 'rotated-refresh' });
}

test('expired token refreshes and automatically retries the original history request', async () => {
  const harness = clientHarness(async (url, options) => {
    if (url.endsWith('/login/refresh')) return refreshResponse();
    return options.header.Authorization.toLowerCase() === 'bearer fresh-access'
      ? response(200, { items: [{ message_id: 42 }] })
      : response(401, {});
  });
  const result = await harness.client.get('/chat/messages', { limit: '10' });
  assert.equal(result.items[0].message_id, 42);
  assert.equal(harness.calls.length, 3);
  assert.equal(harness.calls[0].url, harness.calls[2].url);
  assert.equal(harness.saved[0].refreshToken, 'rotated-refresh');
  assert.equal(harness.destroyed(), 3);
  assert.equal(harness.cleared(), 0);
});

test('POST retry preserves payload and client message ID', async () => {
  const harness = clientHarness(async (url, options) => {
    if (url.endsWith('/login/refresh')) return refreshResponse();
    return response(options.header.Authorization.toLowerCase() === 'bearer fresh-access' ? 202 : 401, {});
  });
  const body = { client_message_id: 'same-id', message_type: 'text', text: 'hello' };
  await harness.client.post('/chat/messages', body);
  assert.equal(harness.calls[0].options.extraData, harness.calls[2].options.extraData);
  assert.equal(harness.calls[2].options.method, 'POST');
});

test('concurrent unauthorized requests share one refresh rotation', async () => {
  let refreshes = 0;
  const harness = clientHarness(async (url, options) => {
    if (url.endsWith('/login/refresh')) {
      refreshes++;
      await new Promise((resolve) => setImmediate(resolve));
      return refreshResponse();
    }
    return response(options.header.Authorization.toLowerCase() === 'bearer fresh-access' ? 200 : 401, {});
  });
  await Promise.all([harness.client.get('/persona/me'), harness.client.get('/chat/messages')]);
  assert.equal(refreshes, 1);
  assert.equal(harness.cleared(), 0);
});

test('failed refresh does not loop or report a successful login', async () => {
  const harness = clientHarness(async () => response(401, {}));
  await assert.rejects(harness.client.get('/chat/messages'), { code: 'AUTH_ACCESS_INVALID' });
  assert.equal(harness.calls.length, 2);
  assert.equal(harness.cleared(), 1);
});

test('a second 401 after rotation stops after one retry', async () => {
  const harness = clientHarness(async (url) =>
    url.endsWith('/login/refresh') ? refreshResponse() : response(401, {}));
  await assert.rejects(harness.client.get('/chat/messages'), { code: 'AUTH_ACCESS_INVALID' });
  assert.equal(harness.calls.length, 3);
  assert.equal(harness.cleared(), 1);
});

const indexSource = fs.readFileSync(path.join(ets, 'pages/Index.ets'), 'utf8');
function method(start, end) {
  const from = indexSource.indexOf(start);
  const to = indexSource.indexOf(end, from + start.length);
  assert.ok(from >= 0 && to > from, `Missing startup method: ${start}`);
  return indexSource.slice(from, to);
}

// Execute the actual non-UI page methods, without mocking their control flow.
const { StartupHarness } = compile(`
  export class StartupHarness {
    constructor(repository) {
      this.repository = repository;
      this.loggedIn = true;
      this.onboarding = false;
      this.messages = [];
      this.greetingOverride = '';
      this.chatLoadError = '';
      this.nextBeforeId = 0;
      this.hasMoreHistory = false;
      this.scrolled = 0;
      this.streams = 0;
    }
    describeError(error) { return String(error); }
    scrollChatToBottom() { this.scrolled++; }
    registerHarmonyPushToken() { return Promise.resolve(); }
    startEvents() { this.streams++; return new Promise(() => {}); }
    greetingMessage() { return { id: 0, content: 'greeting' }; }
    restartGreetingMessage() { return { id: 0, content: 'restart' }; }
    ${method('  private async restoreSession()', '  private configureRepository(')}
    ${method('  private async loadChat(', '  private async send()')}
  }
  function messageFromJson(item) { return { id: item.message_id, content: item.content }; }
`);

function repository(overrides = {}) {
  return {
    getPersonaProfile: async () => ({
      preferredName: 'Leaf',
      onboardingCompleted: true
    }),
    getChatHistory: async () => ({
      items: [{ message_id: 42, content: 'history' }],
      next_before_id: 42,
      has_more: false
    }),
    ...overrides
  };
}

test('cold start renders history without waiting for the long-lived SSE stream', { timeout: 1000 }, async () => {
  const page = new StartupHarness(repository());
  await page.restoreSession();
  assert.equal(page.messages[0].id, 42);
  assert.equal(page.messages[0].content, 'history');
  assert.equal(page.streams, 1);
  assert.equal(page.scrolled, 1);
  assert.equal(page.loading, false);
});

test('persona failure still loads chat history on startup', async () => {
  const page = new StartupHarness(repository({
    getPersonaProfile: async () => { throw new Error('profile unavailable'); }
  }));
  await page.restoreSession();
  assert.equal(page.messages[0].id, 42);
  assert.equal(page.streams, 1);
});

test('history failure preserves existing messages and exposes retry error', async () => {
  const page = new StartupHarness(repository({
    getChatHistory: async () => { throw new Error('offline'); }
  }));
  page.messages = [{ id: 10, content: 'existing' }];
  page.nextBeforeId = 10;
  page.hasMoreHistory = true;
  await page.loadChat();
  assert.equal(page.messages[0].id, 10);
  assert.equal(page.nextBeforeId, 10);
  assert.equal(page.hasMoreHistory, true);
  assert.match(page.chatLoadError, /offline/);
  assert.equal(page.loading, false);
});

test('only a successful empty history response displays the greeting', async () => {
  const page = new StartupHarness(repository({
    getChatHistory: async () => ({ items: [], has_more: false })
  }));
  await page.loadChat();
  assert.equal(page.messages[0].id, 0);
  assert.equal(page.chatLoadError, '');
});

test('new users still enter onboarding before loading chat', async () => {
  let historyRequests = 0;
  const page = new StartupHarness(repository({
    getPersonaProfile: async () => ({ preferredName: '', onboardingCompleted: false }),
    getChatHistory: async () => { historyRequests++; return { items: [] }; }
  }));
  await page.restoreSession();
  assert.equal(page.onboarding, true);
  assert.equal(historyRequests, 0);
  assert.equal(page.streams, 0);
});

test('Harmony app and ability icons use the cropped 1024px PNG', () => {
  const icon = fs.readFileSync(path.join(project, 'entry/src/main/resources/base/media/echo_launcher_icon.png'));
  const android = fs.readFileSync(path.join(project, '../app/android/echo_launcher_icon_source.png'));
  assert.notDeepEqual(icon, android);
  assert.equal(icon.subarray(0, 8).toString('hex'), '89504e470d0a1a0a');
  assert.equal(icon.readUInt32BE(16), 1024);
  assert.equal(icon.readUInt32BE(20), 1024);
  const app = JSON.parse(fs.readFileSync(path.join(project, 'AppScope/app.json5'), 'utf8'));
  const module = JSON.parse(fs.readFileSync(path.join(project, 'entry/src/main/module.json5'), 'utf8'));
  assert.equal(app.app.icon, '$media:echo_launcher_icon');
  assert.equal(module.module.abilities[0].icon, app.app.icon);
  assert.equal(module.module.abilities[0].startWindowIcon, app.app.icon);
});

function makeChatHarness() {
  const { ChatRevealQueue } = compile(fs.readFileSync(path.join(ets, 'model/ChatReveal.ets'), 'utf8'));
  const { ChatHarness } = compile(`
    export class ChatHarness {
      messages = [];
      eventGeneration = 0;
      ${method('  private chatEpoch:', '  private focusTimer:')}
      echoTyping = false;
      constructor(queue, repo) { this.revealQueue = queue; this.repository = repo; }
      scrollChatToBottom() {}
      ${method('  private refreshTyping()', '  private async loadOlder(')}
      ${method('  private async startEvents()', '  private greetingMessage()')}
      ${method('  private mergeMessages(', '  private scrollChatToBottom()')}
    }
    function messageFromJson(item) { return item; }
  `);
  let emit;
  const page = new ChatHarness(new ChatRevealQueue(), {
    subscribeChat: (_, cb) => { emit = cb; return new Promise(() => {}); }
  });
  void page.startEvents();
  return {page, emit};
}

test('typing follows both stream and pending replies; interruption flushes before send', () => {
  const {page, emit} = makeChatHarness();
  const messages = [0,1,2].map(n => ({
    id: 4+n, role: 'assistant', messageType: 'text', content: '气泡',
    createdAt: new Date().toISOString(), replyGroupId:'a', sequenceInGroup:n
  }));
  emit('chat.typing.started', {});
  emit('chat.delivery.created', {messages});
  emit('chat.sync', {messages});
  emit('chat.typing.stopped', {});
  assert.equal(page.echoTyping, true);
  assert.deepEqual(page.messages.map(m => m.id), [4]);
  page.flushReplies();
  assert.equal(page.echoTyping, false);
  assert.deepEqual(page.messages.map(m => m.id), [4,5,6]);
  emit('chat.sync', {messages});
  assert.equal(page.echoTyping, false);
  assert.equal(page.messages.length, 3);
});

test('merged messages share a poll and user-only recovery cannot stop typing', async () => {
  const {page,emit} = makeChatHarness();
  const calls = [];
  page.repository.getChatHistory = async (_,cursor) => {
    calls.push(cursor);
    return {items: [{id:36,role:'user',content:'我们玩'}]};
  };
  try {
    for (let id=35; id<45; ++id) page.acceptTurn({turn:{turn_id:'game'}},id);
    await new Promise(resolve => setTimeout(resolve,850));
    assert.deepEqual(calls,[35]);
    assert.equal(page.echoTyping,true);
    page.acceptTurn({turn:{turn_id:'new'}},45);
    emit('chat.typing.started',{turn_id:'game'});
    emit('chat.typing.stopped',{turn_id:'game'});
    emit('chat.delivery.created',{turn_id:'game', messages:[]});
    assert.equal(page.echoTyping,true);
    emit('chat.sync',{messages:[{id:46,role:'assistant',agentTurnId:'new'}]});
    assert.equal(page.echoTyping,false);
    page.acceptTurn({turn:{turn_id:'new'}},45);
    assert.equal(page.echoTyping,false);
  } finally { page.cancelRevealQueue(); }
});

test('reset invalidates an in-flight history request', async () => {
  const {page} = makeChatHarness();
  let finish;
  page.repository.getChatHistory = () => new Promise(resolve => {finish = resolve;});
  page.acceptTurn({turn:{turn_id:'old'}},1);
  const loading = page.recoverReplies();
  page.cancelRevealQueue();
  finish({items:[{id:2,role:'assistant',agentTurnId:'old'}]});
  await loading;
  assert.equal(page.messages.length,0);
  assert.equal(page.echoTyping,false);
});
