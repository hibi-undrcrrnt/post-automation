// ====================
// X用動画事前変換（1080p / H.264 / AAC）
// ====================
const X_TRANSFORM_VERSION = '1';
const X_TRANSFORM_RUN_ORIGIN = 'https://run.googleapis.com/v2/';
const X_TRANSFORM_GCS_ORIGIN =
  'https://storage.googleapis.com/storage/v1/';
const X_TRANSFORM_PROJECT_ID = 'hibi-452314';
const X_TRANSFORM_REGION = 'asia-northeast1';
const X_TRANSFORM_JOB_NAME = 'x-video-transformer';
const X_TRANSFORM_BUCKET = 'hibi-452314-story-media';
const X_TRANSFORM_SERVICE_ACCOUNT =
  'story-media-transformer@hibi-452314.iam.gserviceaccount.com';
const X_TRANSFORM_LEAD_MINUTES = 120;
const X_TRANSFORM_MAX_DELAY_MINUTES = 30;
const X_TRANSFORM_MIN_URL_REMAINING_MS = 2 * 60 * 60 * 1000;

function getXVideoTransformConfig_() {
  const configuredMode = String(
    PropertiesService.getScriptProperties()
      .getProperty('X_TRANSFORM_MODE') || 'enforce'
  ).trim().toLowerCase();
  if (['legacy', 'enforce', 'pause'].indexOf(configuredMode) === -1) {
    throw new Error(
      'X_TRANSFORM_MODEはlegacy、enforce、pauseのいずれかで指定してください。'
    );
  }
  return {
    enabled: configuredMode === 'enforce',
    mode: configuredMode,
    projectId: X_TRANSFORM_PROJECT_ID,
    region: X_TRANSFORM_REGION,
    jobName: X_TRANSFORM_JOB_NAME,
    bucket: X_TRANSFORM_BUCKET,
    leadMinutes: X_TRANSFORM_LEAD_MINUTES,
    maxDelayMinutes: X_TRANSFORM_MAX_DELAY_MINUTES,
  };
}

function setXVideoTransformMode(mode) {
  const normalizedMode = String(mode || '').trim().toLowerCase();
  if (['legacy', 'enforce', 'pause'].indexOf(normalizedMode) === -1) {
    throw new Error(
      'X動画変換モードはlegacy、enforce、pauseのいずれかで指定してください。'
    );
  }
  PropertiesService.getScriptProperties()
    .setProperty('X_TRANSFORM_MODE', normalizedMode);
  return { mode: normalizedMode, enabled: normalizedMode === 'enforce' };
}

function enableXVideoTransformForHibi() {
  return setXVideoTransformMode('enforce');
}

function pauseXVideoTransformForHibi() {
  return setXVideoTransformMode('pause');
}

function useLegacyXVideoTransformForHibi() {
  return setXVideoTransformMode('legacy');
}

function ensureXTransformDriveAccess_(fileId) {
  const file = DriveApp.getFileById(fileId);
  const sharedEmails = file.getViewers()
    .concat(file.getEditors())
    .map(user => String(user.getEmail() || '').toLowerCase());
  if (
    sharedEmails.indexOf(X_TRANSFORM_SERVICE_ACCOUNT.toLowerCase()) === -1
  ) {
    file.addViewer(X_TRANSFORM_SERVICE_ACCOUNT);
    Logger.log(
      'X動画変換用サービスアカウントへDrive閲覧権限を追加しました: ' +
      fileId
    );
  }
}

function getXTransformDriveMetadata_(videoUrl) {
  const fileId = extractDriveFileId_(videoUrl);
  ensureXTransformDriveAccess_(fileId);
  const fields = [
    'id',
    'name',
    'mimeType',
    'size',
    'modifiedTime',
    'md5Checksum',
    'capabilities(canDownload)',
    'videoMediaMetadata(durationMillis,width,height)',
  ].join(',');
  const url =
    DRIVE_FILES_API_URL + encodeURIComponent(fileId) +
    '?supportsAllDrives=true&fields=' + encodeURIComponent(fields);
  const response = fetchWithContext_(url, {
    method: 'get',
    headers: {
      Authorization: 'Bearer ' + ScriptApp.getOAuthToken(),
    },
    muteHttpExceptions: true,
  }, 'X transform Drive metadata', true);
  if (response.getResponseCode() !== 200) {
    throw createHttpError_('X transform Drive metadata', response);
  }

  const result = parseJsonResponse_(response, 'X transform Drive metadata');
  const videoMetadata = result.videoMediaMetadata || {};
  const metadata = {
    fileId: String(result.id || fileId),
    fileName: String(result.name || fileId),
    mimeType: String(result.mimeType || ''),
    totalBytes: Number(result.size),
    modifiedTime: String(result.modifiedTime || ''),
    md5Checksum: String(result.md5Checksum || '').toLowerCase(),
    durationMillis: videoMetadata.durationMillis != null
      ? Number(videoMetadata.durationMillis)
      : null,
    width: videoMetadata.width != null
      ? Number(videoMetadata.width)
      : null,
    height: videoMetadata.height != null
      ? Number(videoMetadata.height)
      : null,
  };
  if (result.capabilities && result.capabilities.canDownload === false) {
    throw new Error('X変換元のDrive動画はダウンロードが禁止されています。');
  }
  validateXVideoMetadata_(metadata);
  return metadata;
}

function buildXTransformFingerprint_(metadata) {
  const source = JSON.stringify({
    version: X_TRANSFORM_VERSION,
    target: 'x',
    fileId: metadata.fileId,
    modifiedTime: metadata.modifiedTime,
    totalBytes: metadata.totalBytes,
    md5Checksum: metadata.md5Checksum,
    quality: '1080p',
  });
  const digest = Utilities.computeDigest(
    Utilities.DigestAlgorithm.SHA_256,
    source,
    Utilities.Charset.UTF_8
  );
  return Utilities.base64EncodeWebSafe(digest).replace(/=+$/, '');
}

function createXTransformState_(metadata, scheduledAt, fingerprint) {
  return {
    phase: 'not_started',
    fingerprint: fingerprint,
    sourceFileId: metadata.fileId,
    sourceFileName: metadata.fileName,
    sourceModifiedTime: metadata.modifiedTime,
    sourceSize: metadata.totalBytes,
    sourceMd5Checksum: metadata.md5Checksum,
    scheduledAt: new Date(scheduledAt).toISOString(),
    operationName: '',
    resultObject: 'x-video/results/' + fingerprint + '.json',
    outputObject: '',
    outputUrl: '',
    outputUrlExpiresAt: '',
    outputSize: 0,
    outputWidth: 0,
    outputHeight: 0,
    durationMillis: metadata.durationMillis,
    attempts: 0,
    lastError: '',
  };
}

function ensureXTransformState_(job, metadata, scheduledAt) {
  if (!job.x) job.x = {};
  const fingerprint = buildXTransformFingerprint_(metadata);
  const current = job.x.transform;
  if (!current) {
    job.x.transform = createXTransformState_(
      metadata,
      scheduledAt,
      fingerprint
    );
    savePostJob_(job);
    return job.x.transform;
  }
  if (current.fingerprint === fingerprint) return current;
  if (
    job.x.video ||
    (job.x.postState && job.x.postState !== 'not_started')
  ) {
    throw new Error(
      'X動画の変換またはアップロード開始後にDrive原本が変更されました。' +
      '自動再開せず手動確認してください。'
    );
  }
  job.x.transform = createXTransformState_(
    metadata,
    scheduledAt,
    fingerprint
  );
  savePostJob_(job);
  return job.x.transform;
}

function getXTransformRunJobUrl_(config) {
  return (
    X_TRANSFORM_RUN_ORIGIN + 'projects/' +
    encodeURIComponent(config.projectId) + '/locations/' +
    encodeURIComponent(config.region) + '/jobs/' +
    encodeURIComponent(config.jobName)
  );
}

function invokeXTransformJob_(state, config) {
  const environment = {
    MEDIA_JOB_ID: state.fingerprint,
    MEDIA_TARGET: 'x',
    DRIVE_FILE_ID: state.sourceFileId,
    EXPECTED_SOURCE_MODIFIED_TIME: state.sourceModifiedTime,
    EXPECTED_SOURCE_SIZE: String(state.sourceSize),
    EXPECTED_SOURCE_MD5: state.sourceMd5Checksum,
    MEDIA_KIND: 'video',
    BACKGROUND_COLOR: '000000',
    OUTPUT_BUCKET: config.bucket,
    OUTPUT_PREFIX: 'x-video/output',
    RESULT_OBJECT: state.resultObject,
  };
  const env = Object.keys(environment).map(name => ({
    name: name,
    value: String(environment[name]),
  }));
  const response = fetchWithContext_(
    getXTransformRunJobUrl_(config) + ':run',
    {
      method: 'post',
      contentType: 'application/json',
      headers: {
        Authorization: 'Bearer ' + ScriptApp.getOAuthToken(),
      },
      payload: JSON.stringify({
        overrides: {
          containerOverrides: [{ env: env }],
          taskCount: 1,
          timeout: '1800s',
        },
      }),
      muteHttpExceptions: true,
    },
    'X transform Cloud Run Job start',
    true
  );
  if (response.getResponseCode() !== 200) {
    throw createHttpError_('X transform Cloud Run Job start', response);
  }
  const result = parseJsonResponse_(response, 'X transform Cloud Run Job start');
  if (!result.name) {
    throw new Error('X変換Cloud Run Jobs APIからoperation名を取得できません。');
  }
  return String(result.name);
}

function readXTransformManifest_(state, config) {
  const url =
    X_TRANSFORM_GCS_ORIGIN +
    'b/' + encodeURIComponent(config.bucket) +
    '/o/' + encodeURIComponent(state.resultObject) +
    '?alt=media';
  const response = fetchWithContext_(url, {
    method: 'get',
    headers: {
      Authorization: 'Bearer ' + ScriptApp.getOAuthToken(),
    },
    muteHttpExceptions: true,
  }, 'X transform manifest', true);
  const statusCode = response.getResponseCode();
  if (statusCode === 404) return null;
  if (statusCode !== 200) {
    throw createHttpError_('X transform manifest', response);
  }
  return parseJsonResponse_(response, 'X transform manifest');
}

function getXTransformOperation_(operationName) {
  if (!operationName) return null;
  const response = fetchWithContext_(
    X_TRANSFORM_RUN_ORIGIN + operationName,
    {
      method: 'get',
      headers: {
        Authorization: 'Bearer ' + ScriptApp.getOAuthToken(),
      },
      muteHttpExceptions: true,
    },
    'X transform Cloud Run operation',
    true
  );
  if (response.getResponseCode() !== 200) {
    throw createHttpError_('X transform Cloud Run operation', response);
  }
  return parseJsonResponse_(response, 'X transform Cloud Run operation');
}

function applyReadyXTransformManifest_(state, manifest) {
  if (
    manifest.job_id !== state.fingerprint ||
    String(manifest.media_target || '') !== 'x' ||
    String(manifest.source_file_id || '') !== state.sourceFileId ||
    String(manifest.source_modified_time || '') !== state.sourceModifiedTime ||
    Number(manifest.source_size) !== Number(state.sourceSize)
  ) {
    throw new Error('X変換結果が入力Driveリビジョンと一致しません。');
  }
  const width = Number(manifest.width);
  const height = Number(manifest.height);
  const landscapeValid =
    width >= height && width <= 1920 && height <= 1080;
  const portraitValid =
    height > width && width <= 1080 && height <= 1920;
  if (!landscapeValid && !portraitValid) {
    throw new Error(
      'X変換結果が1080p範囲内ではありません: ' + width + 'x' + height
    );
  }
  if (
    String(manifest.content_type || '') !== 'video/mp4' ||
    String(manifest.video_codec || '') !== 'h264' ||
    String(manifest.pixel_format || '') !== 'yuv420p' ||
    (
      manifest.audio_codec &&
      String(manifest.audio_codec) !== 'aac'
    )
  ) {
    throw new Error('X変換結果の動画・音声コーデックが不正です。');
  }
  const outputSize = Number(manifest.output_size);
  if (
    !Number.isSafeInteger(outputSize) ||
    outputSize <= 0 ||
    outputSize > X_VIDEO_MAX_BYTES
  ) {
    throw new Error('X変換結果のファイルサイズが不正です。');
  }
  const durationSeconds = Number(manifest.duration_seconds);
  if (
    !Number.isFinite(durationSeconds) ||
    durationSeconds < 0.5 ||
    durationSeconds > 140
  ) {
    throw new Error('X変換結果の動画時間が0.5〜140秒ではありません。');
  }
  const expiresAt = new Date(manifest.output_url_expires_at).getTime();
  if (!manifest.output_url || !Number.isFinite(expiresAt)) {
    throw new Error('X変換結果に有効な署名URLがありません。');
  }

  state.phase = 'ready';
  state.outputObject = String(manifest.output_object || '');
  state.outputUrl = String(manifest.output_url);
  state.outputUrlExpiresAt = new Date(expiresAt).toISOString();
  state.outputSize = outputSize;
  state.outputWidth = width;
  state.outputHeight = height;
  state.durationMillis = Math.round(durationSeconds * 1000);
  state.lastError = '';
}

function isXTransformOutputUsable_(state) {
  if (state.phase !== 'ready' || !state.outputUrl) return false;
  const expiresAt = new Date(state.outputUrlExpiresAt).getTime();
  return (
    Number.isFinite(expiresAt) &&
    expiresAt > Date.now() + X_TRANSFORM_MIN_URL_REMAINING_MS
  );
}

function getXTransformedVideoSource_(state) {
  return {
    sourceType: 'http',
    sourceUrl: state.outputUrl,
    sourceUrlExpiresAt: state.outputUrlExpiresAt,
    sourceFingerprint: state.fingerprint,
    fileName: 'x-1080p-' + state.sourceFileName.replace(/\.[^.]+$/, '') + '.mp4',
    mimeType: 'video/mp4',
    totalBytes: state.outputSize,
    modifiedTime: state.sourceModifiedTime,
    durationMillis: state.durationMillis,
    width: state.outputWidth,
    height: state.outputHeight,
  };
}

function advanceXVideoTransform_(
  job,
  videoUrl,
  scheduledAt,
  deadlineMs,
  providedConfig
) {
  const config = providedConfig || getXVideoTransformConfig_();
  if (config.mode === 'pause') {
    const error = new Error('X動画変換がpause中のため投稿を停止しました。');
    error.retryable = false;
    throw error;
  }
  if (!config.enabled) {
    return { completed: true, transformed: false, source: videoUrl };
  }

  const metadata = getXTransformDriveMetadata_(videoUrl);
  const state = ensureXTransformState_(job, metadata, scheduledAt);
  if (state.phase === 'error') {
    const error = new Error(
      'X動画変換に失敗しました: ' + (state.lastError || 'stored error')
    );
    error.retryable = false;
    throw error;
  }
  if (isXTransformOutputUsable_(state)) {
    return {
      completed: true,
      transformed: true,
      source: getXTransformedVideoSource_(state),
    };
  }
  if (state.phase === 'ready') {
    state.phase = 'not_started';
    state.operationName = '';
    state.outputUrl = '';
    state.outputUrlExpiresAt = '';
    savePostJob_(job);
  }

  if (
    (state.phase === 'submitted' || state.phase === 'processing') &&
    hasRequestTime_(deadlineMs)
  ) {
    const manifest = readXTransformManifest_(state, config);
    if (manifest && manifest.status === 'ready') {
      applyReadyXTransformManifest_(state, manifest);
      savePostJob_(job);
      return {
        completed: true,
        transformed: true,
        source: getXTransformedVideoSource_(state),
      };
    }
    let operation = null;
    if (manifest && manifest.status === 'error') {
      state.lastError = String(
        manifest.error || manifest.error_type || 'unknown error'
      );
      operation = state.operationName
        ? getXTransformOperation_(state.operationName)
        : null;
      if (!operation || operation.done !== true) {
        state.phase = 'processing';
        savePostJob_(job);
      } else {
        state.phase = 'error';
        savePostJob_(job);
        const error = new Error('X動画変換に失敗しました: ' + state.lastError);
        error.retryable = false;
        throw error;
      }
    } else if (manifest && manifest.status === 'processing') {
      state.phase = 'processing';
      savePostJob_(job);
    } else if (state.operationName) {
      operation = getXTransformOperation_(state.operationName);
      if (operation && operation.done && operation.error) {
        state.phase = 'error';
        state.lastError = String(
          operation.error.message || JSON.stringify(operation.error)
        ).slice(0, 1000);
        savePostJob_(job);
        const error = new Error('X動画変換に失敗しました: ' + state.lastError);
        error.retryable = false;
        throw error;
      }
    }
  }

  const scheduledTime = new Date(state.scheduledAt).getTime();
  if (
    Number.isFinite(scheduledTime) &&
    Date.now() > scheduledTime + config.maxDelayMinutes * 60 * 1000
  ) {
    const error = new Error(
      'X動画変換が予約時刻から' + config.maxDelayMinutes +
      '分以内に完了しませんでした。'
    );
    error.retryable = false;
    throw error;
  }
  if (state.phase === 'not_started' && hasRequestTime_(deadlineMs)) {
    state.operationName = invokeXTransformJob_(state, config);
    state.phase = 'submitted';
    state.attempts += 1;
    state.lastError = '';
    savePostJob_(job);
  }
  return {
    completed: false,
    transformed: true,
    status: POST_STATUS.PROCESSING,
  };
}

function prepareXVideosFromData_(data, deadlineMs) {
  const config = getXVideoTransformConfig_();
  if (!config.enabled) return;
  const now = Date.now();
  const horizon = now + config.leadMinutes * 60 * 1000;
  const earliest = now - config.maxDelayMinutes * 60 * 1000;
  for (let index = 1; index < data.length; index++) {
    if (!hasRequestTime_(deadlineMs)) break;
    const row = data[index];
    const status = String(row[4] || '');
    if (
      !row[0] ||
      status === POST_STATUS.POSTED ||
      status === POST_STATUS.ERROR ||
      status === POST_STATUS.UNKNOWN ||
      !isPostTargetEnabled_(row[6]) ||
      !String(row[3] || '').trim()
    ) {
      continue;
    }
    const scheduledAt = new Date(row[0]);
    const scheduledTime = scheduledAt.getTime();
    if (
      !Number.isFinite(scheduledTime) ||
      scheduledTime < earliest ||
      scheduledTime > horizon
    ) {
      continue;
    }
    try {
      const enabledTargets = getEnabledPostTargets_(row);
      const job = getOrCreateStoriesPreparationJob_(
        row,
        index + 1,
        enabledTargets
      );
      advanceXVideoTransform_(
        job,
        String(row[3]).trim(),
        scheduledAt,
        deadlineMs,
        config
      );
    } catch (error) {
      Logger.log(
        'X video preparation failed. Row ' + (index + 1) + ': ' +
        (error && error.message ? error.message : String(error))
      );
    }
  }
}
