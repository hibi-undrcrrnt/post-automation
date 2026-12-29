const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const source = fs.readFileSync(
  path.join(__dirname, '..', 'Dispatcher.js'),
  'utf8'
);
const context = { console };
vm.createContext(context);
vm.runInContext(source, context);

function test(name, fn) {
  try {
    fn();
    process.stdout.write(`ok - ${name}\n`);
  } catch (error) {
    process.stderr.write(`not ok - ${name}\n`);
    throw error;
  }
}

const HEADER = [
  'datetime', 'text', 'image', 'video', 'status', 'post_date',
  'x_post', 'instagram_post', 'instagram_stories', 'error_log',
  'id', 'x_result', 'instagram_post_result', 'instagram_stories_result',
  'youtube_post', 'youtube_title', 'youtube_result',
];
const headers = context.dispatchHeaderMap_(HEADER);
const NOW = new Date('2026-12-04T23:00:00+09:00').getTime();
const MINUTE = 60 * 1000;

function row(overrides) {
  const values = Object.assign(
    {
      datetime: new Date(NOW - MINUTE),
      text: '本文',
      image: '',
      video: '',
      status: '',
      x_post: true,
      instagram_post: false,
      instagram_stories: false,
      id: '',
    },
    overrides
  );
  return HEADER.map(name => (name in values ? values[name] : ''));
}

function plan(rows, startedAtById) {
  // vm の中で作られた配列・オブジェクトと比べられるよう、素の値へ直す。
  return JSON.parse(JSON.stringify(
    context.planDispatch_([HEADER].concat(rows), headers, NOW, startedAtById || {})
  ));
}

test('見出しは名前で引く', () => {
  assert.equal(headers.id, 10);
  assert.equal(headers.instagram_stories_result, 13);
});

test('時刻が来た未処理の行だけ起動する', () => {
  assert.deepEqual(
    plan([
      row({}),
      row({ datetime: new Date(NOW + MINUTE) }),
      row({ status: 'posted' }),
      row({ status: 'error' }),
      row({ x_post: false }),
      row({ datetime: '' }),
    ]),
    [{ type: 'start', rowNumber: 2, id: '' }]
  );
});

test('画像や動画がある行は5分前から起動する', () => {
  const early = new Date(NOW + 4 * MINUTE);
  assert.deepEqual(
    plan([
      row({ datetime: early }),
      row({ datetime: early, video: 'https://drive.google.com/file/d/x/view' }),
      row({ datetime: early, image: 'gs://bucket/uploads/a.jpg', id: 'abc12345' }),
      row({ datetime: new Date(NOW + 6 * MINUTE), video: 'x' }),
    ]),
    [
      { type: 'start', rowNumber: 3, id: '' },
      { type: 'start', rowNumber: 4, id: 'abc12345' },
    ]
  );
});

test('YouTubeへ出す行は15分前から起動する', () => {
  const early = new Date(NOW + 14 * MINUTE);
  const target = { datetime: early, video: 'x', x_post: false };
  assert.deepEqual(
    plan([
      row(Object.assign({}, target, { youtube_post: true })),
      row(Object.assign({}, target, { x_post: true })),
      row(Object.assign({}, target, {
        youtube_post: true, datetime: new Date(NOW + 16 * MINUTE),
      })),
    ]),
    [{ type: 'start', rowNumber: 2, id: '' }]
  );
});

test('YouTubeの列がまだないシートでも、ほかの行は動く', () => {
  const old = HEADER.slice(0, 14);
  const actions = context.planDispatch_(
    [old, row({}).slice(0, 14)], context.dispatchHeaderMap_(old), NOW, {}
  );
  assert.equal(actions.length, 1);
});

test('文字列の日時とチェックボックスの文字列表記も読める', () => {
  assert.deepEqual(
    plan([row({ datetime: '2026/12/04 22:59:00', x_post: 'TRUE' })]),
    [{ type: 'start', rowNumber: 2, id: '' }]
  );
});

test('読めない日時と、24時間以上過ぎた予約は出さずに知らせる', () => {
  assert.deepEqual(
    plan([
      row({ datetime: 'あした' }),
      row({ datetime: new Date(NOW - 25 * 60 * MINUTE) }),
      row({ datetime: new Date(NOW - 23 * 60 * MINUTE) }),
    ]),
    [
      { type: 'invalid', rowNumber: 2, value: 'あした' },
      { type: 'expired', rowNumber: 3 },
      { type: 'start', rowNumber: 4, id: '' },
    ]
  );
});

test('実行中の行は起動し直さず、終わらないものだけ異常として扱う', () => {
  assert.deepEqual(
    plan(
      [
        row({ status: 'running', id: 'fresh001' }),
        row({ status: 'running', id: 'stale001' }),
        row({ status: 'running', id: 'manual01' }),
        row({ status: 'running', id: '' }),
      ],
      {
        fresh001: String(NOW - 10 * MINUTE),
        stale001: String(NOW - 61 * MINUTE),
      }
    ),
    [
      { type: 'stale', rowNumber: 3, id: 'stale001' },
      { type: 'track', rowNumber: 4, id: 'manual01' },
    ]
  );
});

test('1回に起動するのは5件まで', () => {
  const rows = [];
  for (let i = 0; i < 8; i++) rows.push(row({}));
  const starts = plan(rows).filter(action => action.type === 'start');
  assert.equal(starts.length, 5);
  assert.deepEqual(starts.map(action => action.rowNumber), [2, 3, 4, 5, 6]);
});
