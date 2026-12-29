// ====================
// 投稿ジョブの起動役
// ====================
// 毎分シートを見て、時刻が来た行の Cloud Run ジョブ（sns-poster）を起動する。
// 変換・アップロード・投稿・結果の書き込みは、すべてジョブ側が行う。
// ここが持つ状態は「いつ起動したか」だけ（終わらないジョブを見つけるため）。

const DISPATCH_SPREADSHEET_ID = '1tv3WyINPLComoybseAXIu-SOJ98DQ2C0NbCxieQEW3c';
const DISPATCH_SHEET_NAME = 'config';
const DISPATCH_PROJECT_ID = 'hibi-452314';
const DISPATCH_REGION = 'asia-northeast1';
const DISPATCH_JOB_NAME = 'sns-poster';

// 画像・動画がある行は、準備の時間を見込んでこの分だけ早く起動する。
// ジョブは準備を済ませたあと、予約時刻まで待ってから公開する。
const DISPATCH_LEAD_MINUTES = 5;
// YouTube は上げたあとの処理に時間がかかるので、さらに早く起動する。
const DISPATCH_YOUTUBE_LEAD_MINUTES = 15;
// 予約時刻をこれ以上過ぎた未処理の行は、古い予約の誤爆を防ぐため出さない。
const DISPATCH_MAX_LATE_HOURS = 24;
// 起動からこれだけ経っても「実行中」のままなら、異常終了として扱う。
const DISPATCH_STALE_MINUTES = 60;
const DISPATCH_MAX_STARTS_PER_RUN = 5;
const DISPATCH_STARTED_PREFIX = 'DISPATCH_STARTED:';
const DISPATCH_LAST_REFRESH_KEY = 'DISPATCH_LAST_REFRESH';

const DISPATCH_BASE_HEADERS = [
  'datetime',
  'text',
  'image',
  'video',
  'status',
  'post_date',
  'x_post',
  'instagram_post',
  'instagram_stories',
  'error_log',
];
const DISPATCH_ADDED_HEADERS = [
  'id',
  'x_result',
  'instagram_post_result',
  'instagram_stories_result',
  'youtube_post',
  'youtube_title',
  'youtube_result',
];
const DISPATCH_TARGET_HEADERS = [
  'x_post',
  'instagram_post',
  'instagram_stories',
  'youtube_post',
];
const DISPATCH_RUNNING = 'running';

function dispatchHeaderMap_(headerRow) {
  const headers = {};
  headerRow.forEach((value, index) => {
    const name = String(value || '').trim();
    if (name && !(name in headers)) headers[name] = index;
  });
  return headers;
}

function dispatchIsEnabled_(value) {
  return value === true || String(value).trim().toUpperCase() === 'TRUE';
}

// シートの中身から「どの行に何をするか」を決める。外部には触らない。
function planDispatch_(rows, headers, nowMs, startedAtById) {
  const actions = [];
  let starts = 0;
  for (let index = 1; index < rows.length; index++) {
    const row = rows[index];
    const rowNumber = index + 1;
    const datetime = row[headers.datetime];
    const status = String(row[headers.status] || '').trim();
    const id = String(row[headers.id] || '').trim();
    const hasTarget = DISPATCH_TARGET_HEADERS.some(
      name => dispatchIsEnabled_(row[headers[name]])
    );
    if (!datetime || !hasTarget) continue;

    if (status === DISPATCH_RUNNING) {
      if (!id) continue;
      const startedAt = Number(startedAtById[id]);
      if (!Number.isFinite(startedAt) || startedAt <= 0) {
        // 手元から直接起動された行。ここから見張りを始める。
        actions.push({ type: 'track', rowNumber: rowNumber, id: id });
      } else if (nowMs - startedAt > DISPATCH_STALE_MINUTES * 60 * 1000) {
        actions.push({ type: 'stale', rowNumber: rowNumber, id: id });
      }
      continue;
    }
    if (status) continue;

    const scheduledMs = new Date(datetime).getTime();
    if (!Number.isFinite(scheduledMs)) {
      actions.push({ type: 'invalid', rowNumber: rowNumber, value: datetime });
      continue;
    }
    const hasMedia =
      String(row[headers.image] || '').trim() !== '' ||
      String(row[headers.video] || '').trim() !== '';
    const leadMinutes = dispatchIsEnabled_(row[headers.youtube_post])
      ? DISPATCH_YOUTUBE_LEAD_MINUTES
      : DISPATCH_LEAD_MINUTES;
    const leadMs = hasMedia ? leadMinutes * 60 * 1000 : 0;
    if (nowMs < scheduledMs - leadMs) continue;
    if (nowMs > scheduledMs + DISPATCH_MAX_LATE_HOURS * 60 * 60 * 1000) {
      actions.push({ type: 'expired', rowNumber: rowNumber });
      continue;
    }
    if (starts >= DISPATCH_MAX_STARTS_PER_RUN) continue;
    starts += 1;
    actions.push({ type: 'start', rowNumber: rowNumber, id: id });
  }
  return actions;
}

function newDispatchId_(usedIds) {
  for (let attempt = 0; attempt < 20; attempt++) {
    const id = Utilities.getUuid().replace(/-/g, '').slice(0, 8);
    if (!usedIds[id]) {
      usedIds[id] = true;
      return id;
    }
  }
  throw new Error('行のidを採番できませんでした。');
}

function dispatchTimestamp_() {
  return Utilities.formatDate(
    new Date(),
    Session.getScriptTimeZone(),
    'yyyy-MM-dd HH:mm:ss'
  );
}

function ensureDispatchColumns_(sheet) {
  const lastColumn = Math.max(sheet.getLastColumn(), 1);
  const headerRow = sheet.getRange(1, 1, 1, lastColumn).getValues()[0];
  const headers = dispatchHeaderMap_(headerRow);
  const missingBase = DISPATCH_BASE_HEADERS.filter(name => !(name in headers));
  if (missingBase.length > 0) {
    throw new Error(
      'シートに必要な列見出しがありません: ' + missingBase.join(', ')
    );
  }
  const missingAdded = DISPATCH_ADDED_HEADERS.filter(name => !(name in headers));
  if (missingAdded.length > 0) {
    sheet
      .getRange(1, lastColumn + 1, 1, missingAdded.length)
      .setValues([missingAdded]);
    SpreadsheetApp.flush();
  }
}

function startDispatchJob_(environment) {
  const url =
    'https://run.googleapis.com/v2/projects/' +
    encodeURIComponent(DISPATCH_PROJECT_ID) + '/locations/' +
    encodeURIComponent(DISPATCH_REGION) + '/jobs/' +
    encodeURIComponent(DISPATCH_JOB_NAME) + ':run';
  const env = Object.keys(environment).map(name => ({
    name: name,
    value: String(environment[name]),
  }));
  const response = UrlFetchApp.fetch(url, {
    method: 'post',
    contentType: 'application/json',
    headers: { Authorization: 'Bearer ' + ScriptApp.getOAuthToken() },
    payload: JSON.stringify({
      overrides: {
        containerOverrides: [{ env: env }],
        taskCount: 1,
      },
    }),
    muteHttpExceptions: true,
  });
  if (response.getResponseCode() !== 200) {
    throw new Error(
      '投稿ジョブを起動できません (' + response.getResponseCode() + '): ' +
      String(response.getContentText() || '').slice(0, 500)
    );
  }
}

// Instagramの鍵は60日で切れる。投稿がない期間も切らさないよう、
// 1日1回だけ「鍵の更新確認」のためにジョブを起動する。
function dispatchDailyRefresh_(props) {
  const today = Utilities.formatDate(
    new Date(),
    Session.getScriptTimeZone(),
    'yyyy-MM-dd'
  );
  if (props.getProperty(DISPATCH_LAST_REFRESH_KEY) === today) return;
  props.setProperty(DISPATCH_LAST_REFRESH_KEY, today);
  try {
    startDispatchJob_({ REFRESH_ONLY: '1' });
  } catch (error) {
    Logger.log(
      '鍵の更新確認を起動できませんでした: ' +
      (error && error.message ? error.message : String(error))
    );
  }
}

function dispatch() {
  const lock = LockService.getScriptLock();
  if (!lock.tryLock(1000)) return;
  try {
    dispatchLocked_();
  } finally {
    lock.releaseLock();
  }
}

function dispatchLocked_() {
  const sheet = SpreadsheetApp
    .openById(DISPATCH_SPREADSHEET_ID)
    .getSheetByName(DISPATCH_SHEET_NAME);
  if (!sheet) {
    throw new Error('シート「' + DISPATCH_SHEET_NAME + '」が見つかりません。');
  }
  ensureDispatchColumns_(sheet);

  const rows = sheet.getDataRange().getValues();
  const headers = dispatchHeaderMap_(rows[0]);
  const props = PropertiesService.getScriptProperties();
  const stored = props.getProperties();
  const startedAtById = {};
  Object.keys(stored).forEach(key => {
    if (key.indexOf(DISPATCH_STARTED_PREFIX) === 0) {
      startedAtById[key.slice(DISPATCH_STARTED_PREFIX.length)] = stored[key];
    }
  });
  const usedIds = {};
  const runningIds = {};
  for (let index = 1; index < rows.length; index++) {
    const id = String(rows[index][headers.id] || '').trim();
    if (!id) continue;
    usedIds[id] = true;
    if (String(rows[index][headers.status] || '').trim() === DISPATCH_RUNNING) {
      runningIds[id] = true;
    }
  }

  const cell = (rowNumber, name) =>
    sheet.getRange(rowNumber, headers[name] + 1);
  const fail = (rowNumber, message) => {
    cell(rowNumber, 'status').setValue('error');
    cell(rowNumber, 'error_log').setValue(
      '[' + dispatchTimestamp_() + '] ' + message
    );
  };

  planDispatch_(rows, headers, Date.now(), startedAtById).forEach(action => {
    if (action.type === 'track') {
      props.setProperty(
        DISPATCH_STARTED_PREFIX + action.id,
        String(Date.now())
      );
    } else if (action.type === 'stale') {
      fail(
        action.rowNumber,
        '投稿ジョブが' + DISPATCH_STALE_MINUTES + '分たっても終わりませんでした。' +
        '結果列と投稿先を確認してください。'
      );
      props.deleteProperty(DISPATCH_STARTED_PREFIX + action.id);
      delete runningIds[action.id];
    } else if (action.type === 'invalid') {
      fail(
        action.rowNumber,
        'datetime列を日時として読めません: ' + action.value
      );
    } else if (action.type === 'expired') {
      fail(
        action.rowNumber,
        '予約時刻を' + DISPATCH_MAX_LATE_HOURS +
        '時間以上過ぎているため投稿しませんでした。' +
        '出す場合はdatetimeを直してstatusを空にしてください。'
      );
    } else if (action.type === 'start') {
      const id = action.id || newDispatchId_(usedIds);
      if (!action.id) cell(action.rowNumber, 'id').setValue(id);
      // 先に「実行中」と書いてから起動する（次の回の二重起動を防ぐ）。
      cell(action.rowNumber, 'status').setValue(DISPATCH_RUNNING);
      SpreadsheetApp.flush();
      try {
        startDispatchJob_({ ROW_ID: id });
      } catch (error) {
        // 起動できなかっただけなので未処理へ戻し、次の回にやり直す。
        cell(action.rowNumber, 'status').setValue('');
        cell(action.rowNumber, 'error_log').setValue(
          '[' + dispatchTimestamp_() + '] ' +
          (error && error.message ? error.message : String(error))
        );
        return;
      }
      props.setProperty(DISPATCH_STARTED_PREFIX + id, String(Date.now()));
      runningIds[id] = true;
    }
  });

  // 終わった行の起動記録を片づける。
  Object.keys(startedAtById).forEach(id => {
    if (!runningIds[id]) props.deleteProperty(DISPATCH_STARTED_PREFIX + id);
  });

  dispatchDailyRefresh_(props);
}

// ====================
// 切り替え
// ====================
const DISPATCH_LEGACY_HANDLERS = [
  'checkAndPost',
  'prepareStories',
  'prepareInstagramReels',
];

function deleteDispatchTriggers_(handlers) {
  ScriptApp.getProjectTriggers()
    .filter(trigger => handlers.indexOf(trigger.getHandlerFunction()) !== -1)
    .forEach(trigger => ScriptApp.deleteTrigger(trigger));
}

// 起動役を毎分動かす。旧来の定時処理のトリガーが残っていれば消す
// （その処理のコードは、もうこのプロジェクトにない）。
function switchToDispatcher() {
  deleteDispatchTriggers_(DISPATCH_LEGACY_HANDLERS.concat(['dispatch']));
  ScriptApp.newTrigger('dispatch').timeBased().everyMinutes(1).create();
  Logger.log('dispatch を毎分実行するようにしました。旧来の定時処理は止めました。');
}

// 起動役を止める（投稿は一切動かなくなる）。
function stopDispatcher() {
  deleteDispatchTriggers_(['dispatch']);
  Logger.log('dispatch を止めました。');
}
