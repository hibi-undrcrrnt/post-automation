const assert = require('node:assert/strict');
const crypto = require('node:crypto');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const context = {
  console,
  Logger: { log() {} },
  Utilities: {
    DigestAlgorithm: { SHA_256: 'sha256' },
    Charset: { UTF_8: 'utf8' },
    computeDigest(algorithm, value) {
      return Array.from(
        crypto.createHash(algorithm).update(value, 'utf8').digest()
      );
    },
    base64EncodeWebSafe(bytes) {
      return Buffer.from(bytes).toString('base64url');
    },
  },
};
vm.createContext(context);
for (const file of ['コード.js', 'StoriesMedia.js', 'XMedia.js']) {
  vm.runInContext(
    fs.readFileSync(path.join(__dirname, '..', file), 'utf8'),
    context
  );
}

function test(name, fn) {
  try {
    fn();
    process.stdout.write(`ok - ${name}\n`);
  } catch (error) {
    process.stderr.write(`not ok - ${name}\n`);
    throw error;
  }
}

function metadata(overrides = {}) {
  return {
    fileId: 'x-source-file',
    fileName: 'unsupported-codec.mp4',
    mimeType: 'video/mp4',
    totalBytes: 5248300,
    modifiedTime: '2026-08-09T14:17:10.000Z',
    md5Checksum: '0123456789abcdef0123456789abcdef',
    width: 3840,
    height: 2160,
    durationMillis: 30000,
    ...overrides,
  };
}

function newJob() {
  return {
    rowNumber: 16,
    completedTargets: [],
    x: {
      imageMediaId: null,
      video: null,
      transform: null,
      postState: 'not_started',
    },
  };
}

const config = {
  enabled: true,
  mode: 'enforce',
  projectId: 'hibi-452314',
  region: 'asia-northeast1',
  jobName: 'x-video-transformer',
  bucket: 'hibi-452314-story-media',
  leadMinutes: 120,
  maxDelayMinutes: 30,
};

test('X変換フィンガープリントはDriveリビジョン変更を検出する', () => {
  const original = context.buildXTransformFingerprint_(metadata());
  const same = context.buildXTransformFingerprint_(metadata());
  const updated = context.buildXTransformFingerprint_(metadata({
    modifiedTime: '2026-08-09T14:18:10.000Z',
  }));

  assert.equal(original, same);
  assert.notEqual(original, updated);
});

test('未変換動画はX用Cloud Run Jobを開始してsubmittedになる', () => {
  const job = newJob();
  let saves = 0;
  let invokedState;
  context.getXTransformDriveMetadata_ = () => metadata();
  context.savePostJob_ = () => { saves += 1; };
  context.hasRequestTime_ = () => true;
  context.invokeXTransformJob_ = state => {
    invokedState = { ...state };
    return 'projects/p/locations/r/operations/op-1';
  };

  const result = context.advanceXVideoTransform_(
    job,
    'https://drive.google.com/file/d/x-source-file/view',
    new Date(Date.now() + 60 * 60 * 1000),
    Date.now() + 60000,
    config
  );

  assert.equal(result.completed, false);
  assert.equal(job.x.transform.phase, 'submitted');
  assert.equal(job.x.transform.operationName, 'projects/p/locations/r/operations/op-1');
  assert.equal(invokedState.sourceFileId, 'x-source-file');
  assert.equal(saves >= 2, true);
});

test('ready manifestを1080pの署名URLアップロード元へ変換する', () => {
  const source = metadata();
  const fingerprint = context.buildXTransformFingerprint_(source);
  const state = context.createXTransformState_(
    source,
    new Date(Date.now() + 60000),
    fingerprint
  );
  const expiresAt = new Date(Date.now() + 6 * 60 * 60 * 1000).toISOString();

  context.applyReadyXTransformManifest_(state, {
    status: 'ready',
    job_id: fingerprint,
    media_target: 'x',
    source_file_id: source.fileId,
    source_modified_time: source.modifiedTime,
    source_size: source.totalBytes,
    output_object: 'x-video/output/result.mp4',
    output_size: 9000000,
    output_url: 'https://storage.example/signed.mp4',
    output_url_expires_at: expiresAt,
    content_type: 'video/mp4',
    width: 1920,
    height: 1080,
    video_codec: 'h264',
    pixel_format: 'yuv420p',
    audio_codec: 'aac',
    duration_seconds: 30,
  });
  const result = context.getXTransformedVideoSource_(state);

  assert.equal(state.phase, 'ready');
  assert.equal(result.sourceType, 'http');
  assert.equal(result.sourceUrl, 'https://storage.example/signed.mp4');
  assert.equal(result.mimeType, 'video/mp4');
  assert.equal(result.width, 1920);
  assert.equal(result.height, 1080);
});

test('1080p上限超過やH.264以外の変換結果を拒否する', () => {
  const source = metadata();
  const fingerprint = context.buildXTransformFingerprint_(source);
  const baseManifest = {
    status: 'ready',
    job_id: fingerprint,
    media_target: 'x',
    source_file_id: source.fileId,
    source_modified_time: source.modifiedTime,
    source_size: source.totalBytes,
    output_object: 'x-video/output/result.mp4',
    output_size: 9000000,
    output_url: 'https://storage.example/signed.mp4',
    output_url_expires_at: new Date(Date.now() + 3600000).toISOString(),
    content_type: 'video/mp4',
    width: 1920,
    height: 1080,
    video_codec: 'h264',
    pixel_format: 'yuv420p',
    audio_codec: 'aac',
    duration_seconds: 30,
  };

  assert.throws(
    () => context.applyReadyXTransformManifest_(
      context.createXTransformState_(source, new Date(), fingerprint),
      { ...baseManifest, width: 2560, height: 1440 }
    ),
    /1080p/
  );
  assert.throws(
    () => context.applyReadyXTransformManifest_(
      context.createXTransformState_(source, new Date(), fingerprint),
      { ...baseManifest, video_codec: 'hevc' }
    ),
    /コーデック/
  );
});

test('X投稿は変換完了までチャンクアップロードを開始しない', () => {
  const job = newJob();
  let uploadCalled = false;
  context.getProps_ = () => ({});
  context.advanceXVideoTransform_ = () => ({
    completed: false,
    transformed: true,
    status: 'processing',
  });
  context.processXVideoUpload_ = () => {
    uploadCalled = true;
    return { completed: false };
  };

  const result = context.processXTarget_(
    job,
    'text',
    '',
    'https://drive.google.com/file/d/x-source-file/view',
    new Date(),
    Date.now() + 60000
  );

  assert.equal(result.completed, false);
  assert.equal(result.status, 'processing');
  assert.equal(uploadCalled, false);
});

test('Xチャンク送信開始後の行変更はジョブを作り直さず拒否する', () => {
  const row = [
    new Date('2026-08-12T02:00:00.000Z'),
    'changed text',
    '',
    'https://drive.google.com/file/d/x-source-file/view',
    'uploading',
    '',
    true,
  ];
  const job = newJob();
  job.sourceFingerprint = 'before-change';
  job.x.video = {
    phase: 'appending',
    mediaId: 'x-media-id',
  };
  context.loadPostJob_ = () => job;

  assert.throws(
    () => context.getOrCreateStoriesPreparationJob_(
      row,
      16,
      [{ header: 'x_post' }]
    ),
    /手動確認/
  );
});
