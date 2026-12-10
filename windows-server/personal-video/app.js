'use strict';
const $ = id => document.getElementById(id);
let token = new URLSearchParams(location.hash.slice(1)).get('access') || '';
let current = null, uploading = false, polling = false, loadingModels = false, modelLoadAttempted = false;
let activeRoiModal = null;
let activeCuesModal = null;
let activeTab = 'translate';
let cachedMovies = [];

function notice(message) {
  $('notice').textContent = message || '';
  $('notice').hidden = !message;
}

async function api(path, options = {}) {
  const response = await fetch(path, {
    ...options,
    credentials: 'same-origin',
    headers: {
      ...(token ? { Authorization: 'Bearer ' + token } : {}),
      'Content-Type': 'application/json',
      ...options.headers,
    },
  });
  let data;
  try {
    data = await response.json();
  } catch {
    throw Error('Chưa đọc được phản hồi từ app.');
  }
  if (!response.ok) throw Error(data.error || data.detail || 'Thao tác chưa hoàn tất.');
  return data;
}

function element(tag, text, cls) {
  const n = document.createElement(tag);
  if (text !== undefined) n.textContent = text;
  if (cls) n.className = cls;
  return n;
}

const stages = {
  imported: 'Thiết lập vùng chữ Trung',
  queued: 'Đang chuẩn bị',
  extracting: 'Đang quét OCR',
  translating: 'Đang dịch phụ đề',
  exporting: 'Đang xuất tệp',
  ready: 'Kiểm tra & lưu Kho phim',
  completed: 'Hoàn tất · Sẵn sàng lưu Kho phim / SRT',
  failed: 'Tạm dừng do lỗi · Có thể tiếp tục',
  interrupted: 'Đã lưu tiến độ',
  cancelled: 'Đã tạm dừng',
  paused: 'Đã tạm dừng',
  waiting_live: 'Đang chờ tài nguyên',
};

const selectedFiles = [];
let playbackGeneration = 0, captionRequest = 0, subtitleTrack, playingId, loadedCount, loadedCues = [];
let activePlaybackMeta = null;
let fallbackState = null, fallbackAbort = null, fallbackScrubTimer = null;

function parseTimestampMs(raw) {
  const value = String(raw ?? '').trim();
  if (!value) return null;
  if (/^\d+(?:\.\d+)?$/.test(value)) {
    const sec = Number(value);
    return Number.isFinite(sec) && sec >= 0 ? Math.round(sec * 1000) : null;
  }
  const parts = value.split(':');
  if (parts.length < 2 || parts.length > 3) return null;
  const nums = parts.map(Number);
  if (nums.some(n => !Number.isFinite(n) || n < 0)) return null;
  if (parts.length === 2) {
    const [m, s] = nums;
    if (s >= 60) return null;
    return Math.round((m * 60 + s) * 1000);
  }
  const [h, m, s] = nums;
  if (m >= 60 || s >= 60) return null;
  return Math.round((h * 3600 + m * 60 + s) * 1000);
}

function formatTimestamp(ms) {
  const safe = Math.max(0, Math.round(Number(ms) || 0));
  const totalSec = Math.floor(safe / 1000);
  const frac = safe % 1000;
  const h = Math.floor(totalSec / 3600);
  const m = Math.floor((totalSec % 3600) / 60);
  const s = totalSec % 60;
  const base = h > 0
    ? `${h}:${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}`
    : `${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}`;
  if (!frac) return base;
  const tenths = String(frac).padStart(3, '0').replace(/0+$/, '');
  return `${base}.${tenths}`;
}

function formatFullClock(ms) {
  const safe = Math.max(0, Math.round(Number(ms) || 0));
  const totalSec = Math.floor(safe / 1000);
  const frac = safe % 1000;
  const h = Math.floor(totalSec / 3600);
  const m = Math.floor((totalSec % 3600) / 60);
  const s = totalSec % 60;
  return `${String(h).padStart(2, '0')}:${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}.${String(frac).padStart(3, '0')}`;
}

function computeContentRect(boxW, boxH, mediaW, mediaH) {
  if (!(boxW > 0 && boxH > 0 && mediaW > 0 && mediaH > 0)) {
    return { x: 0, y: 0, width: Math.max(0, boxW || 0), height: Math.max(0, boxH || 0) };
  }
  const boxRatio = boxW / boxH;
  const mediaRatio = mediaW / mediaH;
  if (mediaRatio > boxRatio) {
    const width = boxW;
    const height = boxW / mediaRatio;
    return { x: 0, y: (boxH - height) / 2, width, height };
  }
  const height = boxH;
  const width = boxH * mediaRatio;
  return { x: (boxW - width) / 2, y: 0, width, height };
}

function clampRoi(roi) {
  let [l, t, r, b] = roi.map(v => Number.isFinite(Number(v)) ? Number(v) : 0);
  l = Math.max(0, Math.min(0.98, l));
  t = Math.max(0, Math.min(0.98, t));
  r = Math.max(l + 0.02, Math.min(1, r));
  b = Math.max(t + 0.02, Math.min(1, b));
  return [l, t, r, b].map(v => Number(v.toFixed(4)));
}

async function loadCaptions(job, generation) {
  const request = ++captionRequest;
  const cues = await api('/api/films/' + encodeURIComponent(job.id) + '/captions');
  if (generation !== playbackGeneration || request !== captionRequest) return;
  loadedCues = cues;
  const track = subtitleTrack;
  if (track) {
    while (track.cues?.length) track.removeCue(track.cues[0]);
    track.mode = 'hidden';
  }
  loadedCount = cues.length;
}

function applySubtitleOverlayStyle(el, style) {
  const st = style || { yellowText: true, outline: true, background: false, position: 0.86, sizeFraction: 0.045 };
  el.style.color = st.yellowText ? '#ffe84d' : '#ffffff';
  el.style.background = st.background ? 'rgba(0,0,0,0.72)' : 'transparent';
  el.style.textShadow = st.outline ? '0 0 4px #000, 1px 1px 2px #000, -1px -1px 2px #000' : 'none';
  el.style.fontSize = Math.max(14, Math.min(34, Math.round((st.sizeFraction || 0.045) * 420))) + 'px';
  const pos = Number(st.position ?? 0.86);
  el.style.top = (pos * 100).toFixed(1) + '%';
  el.style.transform = 'translate(-50%, -50%)';
}

function updateStyledCaptionAt(ms) {
  const overlay = $('styled-sub-overlay');
  if (!overlay) return;
  const cue = loadedCues.find(c => ms >= c.start && ms <= c.end);
  if (cue) {
    overlay.textContent = cue.text;
    overlay.hidden = false;
  } else {
    overlay.hidden = true;
  }
}

async function fetchFallbackFrame(frameUrlBase, durationMs, ms) {
  const clamped = Math.max(0, Math.min(Math.max(0, durationMs - 1), Math.round(ms || 0)));
  if (fallbackAbort) fallbackAbort.abort();
  fallbackAbort = new AbortController();
  $('fallback-time').textContent = `${formatTimestamp(clamped)} / ${formatTimestamp(durationMs)}`;
  const activeCue = loadedCues.find(c => clamped >= c.start && clamped <= c.end);
  if (activeCue) {
    $('fallback-sub').textContent = activeCue.text;
    $('fallback-sub').hidden = false;
  } else {
    $('fallback-sub').hidden = true;
  }
  try {
    const resp = await fetch(`${frameUrlBase}?timestamp_ms=${clamped}`, {
      credentials: 'same-origin',
      headers: token ? { Authorization: 'Bearer ' + token } : {},
      signal: fallbackAbort.signal,
    });
    if (!resp.ok) return;
    const blob = await resp.blob();
    if (!fallbackState || fallbackState.frameUrlBase !== frameUrlBase) return;
    if (fallbackState.url) URL.revokeObjectURL(fallbackState.url);
    fallbackState.url = URL.createObjectURL(blob);
    $('fallback-frame').src = fallbackState.url;
  } catch (e) {
    if (e.name !== 'AbortError') $('play-status').textContent = 'Không tải được khung hình tại mốc này.';
  }
}

function activateFallbackPlayer(frameUrlBase, durationMs, startMs, style, reason) {
  $('player-stage').hidden = true;
  $('fallback-player').hidden = false;
  $('play-status').textContent = reason;
  fallbackState = { frameUrlBase, durationMs, ms: startMs || 0, url: null };
  applySubtitleOverlayStyle($('fallback-sub'), style);
  $('fallback-sub').style.top = '';
  $('fallback-sub').style.transform = 'translateX(-50%)';
  const slider = $('fallback-scrubber');
  slider.min = '0';
  slider.max = String(Math.max(1, durationMs - 1));
  slider.step = '250';
  slider.value = String(fallbackState.ms);
  setSliderFill(slider);
  fetchFallbackFrame(frameUrlBase, durationMs, fallbackState.ms);
}

async function openMediaPlayer({ title, metaText, mediaUrl, frameUrlBase, captionsUrl, durationMs, startMs = 0, style, jobId = null, movieId = null, episodeId = null }) {
  const generation = ++playbackGeneration, player = $('player');
  $('player-box').hidden = false;
  $('playing').textContent = title;
  $('playing-meta').textContent = metaText || '';
  $('play-status').textContent = 'Đang tải video…';
  $('player-stage').hidden = false;
  $('fallback-player').hidden = true;
  if (fallbackState?.url) URL.revokeObjectURL(fallbackState.url);
  fallbackState = null;

  activePlaybackMeta = { movieId, episodeId, durationMs, lastSavedMs: startMs, lastSaveAt: Date.now() };
  applySubtitleOverlayStyle($('styled-sub-overlay'), style);
  $('styled-sub-overlay').hidden = true;

  player.src = mediaUrl;
  subtitleTrack ??= player.addTextTrack('subtitles', 'Tiếng Việt', 'vi');
  subtitleTrack.mode = 'hidden';
  playingId = jobId;
  loadedCount = -1;
  loadedCues = [];
  $('player-box').scrollIntoView({ behavior: 'smooth', block: 'nearest' });

  player.onerror = () => {
    if (generation !== playbackGeneration) return;
    activateFallbackPlayer(frameUrlBase, durationMs, startMs, style, 'Định dạng video này (ví dụ HEVC/MKV) không phát trực tiếp trong WebView2 — đang dùng trình xem khung hình FFmpeg.');
  };
  player.onloadedmetadata = () => {
    if (generation !== playbackGeneration) return;
    if (player.videoWidth === 0) {
      activateFallbackPlayer(frameUrlBase, durationMs, startMs, style, 'Codec hình ảnh không hỗ trợ phát trực tiếp — đang dùng trình xem khung hình FFmpeg.');
    } else {
      $('play-status').textContent = '';
      if (startMs > 1000 && startMs < durationMs - 1000) player.currentTime = startMs / 1000;
    }
  };
  player.ontimeupdate = () => {
    if (generation !== playbackGeneration) return;
    const ms = Math.round((player.currentTime || 0) * 1000);
    updateStyledCaptionAt(ms);
    if (activePlaybackMeta?.movieId && Date.now() - activePlaybackMeta.lastSaveAt > 5000 && Math.abs(ms - activePlaybackMeta.lastSavedMs) > 2000) {
      activePlaybackMeta.lastSaveAt = Date.now();
      activePlaybackMeta.lastSavedMs = ms;
      api(`/api/movies/${encodeURIComponent(activePlaybackMeta.movieId)}/progress`, {
        method: 'POST',
        body: JSON.stringify({ episode_id: activePlaybackMeta.episodeId, position_ms: ms }),
      }).catch(() => {});
    }
  };
  player.onpause = () => {
    if (generation !== playbackGeneration || !activePlaybackMeta?.movieId) return;
    const ms = Math.round((player.currentTime || 0) * 1000);
    activePlaybackMeta.lastSavedMs = ms;
    api(`/api/movies/${encodeURIComponent(activePlaybackMeta.movieId)}/progress`, {
      method: 'POST',
      body: JSON.stringify({ episode_id: activePlaybackMeta.episodeId, position_ms: ms }),
    }).catch(() => {});
  };

  if (captionsUrl) {
    try {
      const cues = await api(captionsUrl);
      if (generation === playbackGeneration) {
        loadedCues = cues;
        loadedCount = cues.length;
      }
    } catch {}
  }
  if (generation !== playbackGeneration) return;
  player.play().catch(() => {
    if (generation === playbackGeneration && !$('player-stage').hidden) {
      $('play-status').textContent = 'Nhấn nút Phát trên trình phát để xem video kèm phụ đề Việt.';
    }
  });
}

async function play(job) {
  return openMediaPlayer({
    title: job.name,
    metaText: 'Dự án đang dịch',
    mediaUrl: job.preview_url,
    frameUrlBase: `/api/films/${encodeURIComponent(job.id)}/frame`,
    captionsUrl: `/api/films/${encodeURIComponent(job.id)}/captions`,
    durationMs: job.metadata?.duration_ms || 0,
    style: job.subtitle_style,
    jobId: job.id,
  });
}

const ocrReviews=new Map();
function ocrControls(job) {
  const fmtTs = typeof formatTimestamp === 'function' ? formatTimestamp : (ms => (ms / 1000).toFixed(3) + ' giây');
  const fmtClock = typeof formatFullClock === 'function' ? formatFullClock : fmtTs;
  const durationMs = job.metadata?.duration_ms || 0;
  const defaultMs = job.ocr_preview_at != null ? job.ocr_preview_at : 0;
  const config = ocrReviews.get(job.id) ?? {
    roi: job.options.roi.slice(),
    time: typeof formatTimestamp === 'function' ? formatTimestamp(defaultMs) : defaultMs / 1000,
    timeMs: defaultMs,
    preview: job.ocr_preview_id,
    message: '',
    advancedOpen: false,
    frameSeq: 0,
  };
  ocrReviews.set(job.id, config);

  const box = element('fieldset');
  box.className = 'ocr-preview';
  box.append(element('legend', 'Chọn vùng chữ Trung'));

  function invalidate() {
    config.confirmBlank = false;
    config.dirty = true;
    config.version = (config.version || 0) + 1;
    const start = box.parentElement?.querySelector('.ocr-start');
    if (start) start.disabled = true;
  }

  function resolveTimestampMs() {
    if (typeof parseTimestampMs === 'function') {
      const parsed = parseTimestampMs(time.value);
      if (parsed !== null) return parsed;
    }
    if (time.value === '') return null;
    const n = Number(time.value);
    return Number.isFinite(n) ? Math.round(n * 1000) : null;
  }

  // Keep input[0] = timestamp and input[1..4] = ROI for tests/long_ocr_preview_ui.cjs
  const timeLabel = element('label', 'Mốc thử (phút:giây hoặc giây)');
  const time = element('input');
  time.type = 'text';
  time.value = config.time;
  time.oninput = () => {
    config.time = time.value;
    const ms = resolveTimestampMs();
    if (ms !== null) config.timeMs = ms;
    invalidate();
  };
  timeLabel.append(time);

  const options = element('div', undefined, 'options');
  for (const [i, name] of ['Trái', 'Trên', 'Phải', 'Dưới'].entries()) {
    const label = element('label', name + ' (0–1)'), input = element('input');
    input.type = 'number';
    input.min = 0;
    input.max = 1;
    input.step = .01;
    input.value = config.roi[i];
    input.oninput = () => {
      config.roi[i] = input.value;
      invalidate();
      syncThumbOverlay();
    };
    label.append(input);
    options.append(label);
  }

  const head = element('div', undefined, 'apk-roi-head');
  const openModalBtn = element('button', 'Khoanh vùng chữ Trung', 'pill-outline');
  openModalBtn.type = 'button';
  openModalBtn.disabled = current.busy;
  openModalBtn.onclick = () => {
    if (typeof openRoiModal === 'function') openRoiModal(job, config);
  };
  const pct = config.roi.map(v => `${Math.round(Number(v) * 100)}%`).join(' · ');
  const summary = element('div', `Vùng OCR đã lưu: ${pct}`, 'apk-roi-summary');
  head.append(openModalBtn, summary);
  box.append(head);

  const thumbStage = element('div', undefined, 'apk-thumb-stage');
  const thumbImg = element('img', undefined, 'apk-thumb-img');
  thumbImg.alt = 'Ảnh xem trước video cùng khung vùng chữ Trung';
  const expandBtn = element('button', '⛶', 'apk-expand-btn');
  expandBtn.type = 'button';
  expandBtn.setAttribute('aria-label', 'Mở toàn màn hình chọn vùng chữ Trung');
  const thumbOverlay = element('div', undefined, 'roi-overlay');
  const thumbBox = element('div', undefined, 'roi-box');
  thumbOverlay.append(thumbBox);
  thumbStage.append(thumbImg, expandBtn, thumbOverlay);

  const mediaW = job.metadata?.width || 16;
  const mediaH = job.metadata?.height || 9;

  function syncThumbOverlay() {
    if (!thumbStage.getBoundingClientRect || !thumbOverlay.style || !thumbBox.style) return;
    const rect = thumbStage.getBoundingClientRect();
    const natW = thumbImg.naturalWidth || mediaW;
    const natH = thumbImg.naturalHeight || mediaH;
    const content = computeContentRect(rect.width, rect.height, natW, natH);
    thumbOverlay.style.left = content.x + 'px';
    thumbOverlay.style.top = content.y + 'px';
    thumbOverlay.style.width = content.width + 'px';
    thumbOverlay.style.height = content.height + 'px';
    const [l, t, r, b] = clampRoi(config.roi);
    thumbBox.style.left = (l * 100) + '%';
    thumbBox.style.top = (t * 100) + '%';
    thumbBox.style.width = ((r - l) * 100) + '%';
    thumbBox.style.height = ((b - t) * 100) + '%';
    summary.textContent = `Vùng OCR đã lưu: ${Math.round(l * 100)}% · ${Math.round(t * 100)}% · ${Math.round(r * 100)}% · ${Math.round(b * 100)}%`;
  }

  if (thumbStage.addEventListener) {
    thumbStage.onclick = () => {
      if (!current.busy && typeof openRoiModal === 'function') openRoiModal(job, config);
    };
    thumbImg.addEventListener('load', syncThumbOverlay);
    if (config.frameUrl) {
      thumbImg.src = config.frameUrl;
    } else if (typeof fetch === 'function' && typeof URL !== 'undefined' && URL.createObjectURL) {
      const seq = ++config.frameSeq;
      const targetMs = Math.max(0, Math.min(Math.max(0, durationMs - 1), config.timeMs || 0));
      fetch(`/api/films/${encodeURIComponent(job.id)}/frame?timestamp_ms=${targetMs}`, {
        credentials: 'same-origin',
        headers: token ? { Authorization: 'Bearer ' + token } : {},
      }).then(resp => resp.ok ? resp.blob() : null).then(blob => {
        if (!blob || seq !== config.frameSeq) return;
        if (config.frameUrl && URL.revokeObjectURL) URL.revokeObjectURL(config.frameUrl);
        config.frameUrl = URL.createObjectURL(blob);
        thumbImg.src = config.frameUrl;
      }).catch(() => {});
    }
    if (typeof ResizeObserver === 'function') new ResizeObserver(syncThumbOverlay).observe(thumbStage);
    if (typeof requestAnimationFrame === 'function') requestAnimationFrame(syncThumbOverlay);
  }

  box.append(thumbStage);
  box.append(element('div', `${fmtClock(config.timeMs || 0)} / ${fmtClock(durationMs)}`, 'apk-thumb-meta'));
  box.append(element('p', 'Chọn "Khoanh vùng chữ Trung" hoặc bấm vào khung hình để tua tới cảnh có chữ và kéo khung quanh phụ đề Trung.', 'apk-thumb-hint'));

  const result = element('div', config.message || '', 'ocr-result-box');
  result.setAttribute('role', 'status');
  result.hidden = !config.message;
  if (config.preview && !config.dirty) {
    result.className = 'ocr-result-box ' + (config.empty ? 'empty' : 'ok');
  }
  const image = element('img');
  image.alt = 'Vùng ảnh dùng để thử OCR';
  image.className = 'ocr-crop';
  if (config.jpeg) image.src = 'data:image/jpeg;base64,' + config.jpeg;
  else image.hidden = true;

  const test = element('button', 'Thử OCR', 'pill-outline small');
  test.type = 'button';
  test.disabled = current.busy || Boolean(config.testing);
  test.onclick = async () => {
    invalidate();
    const version = config.version;
    const ms = resolveTimestampMs();
    test.disabled = true;
    config.testing = true;
    result.hidden = false;
    config.message = result.textContent = 'Đang đọc khung hình…';
    try {
      const data = await api('/api/films/' + job.id + '/ocr-preview', {
        method: 'POST',
        body: JSON.stringify({
          timestamp_ms: ms,
          roi: config.roi.map(v => v === '' ? null : Number(v)),
        }),
      });
      if (config.version !== version) {
        config.message = 'Vùng hoặc mốc đã đổi. Hãy thử OCR lại.';
        return;
      }
      if (data.text && data.text.trim()) {
        const conf = typeof data.confidence === 'number' ? ` · ${Math.round(data.confidence * 100)}%` : '';
        config.message = result.textContent = `Đọc được tại ${fmtTs(data.timestamp_ms)}${conf}:\n${data.text}`;
      } else {
        config.message = result.textContent = 'Chưa đọc được chữ Trung tại mốc này. Hãy mở "Khoanh vùng chữ Trung" để tua đến cảnh có phụ đề.';
      }
      config.jpeg = data.jpeg;
      config.preview = data.preview_id;
      config.empty = !data.text.trim();
      config.dirty = false;
      config.testing = false;
      await refresh();
    } catch (e) {
      config.message = result.textContent = e.message;
    } finally {
      test.disabled = false;
      config.testing = false;
    }
  };

  box.append(result, image);
  if (config.empty && !config.dirty) {
    const confirm = element('button', 'Xác nhận dùng vùng chưa đọc được chữ', 'pill-outline small');
    confirm.type = 'button';
    confirm.onclick = () => { config.confirmBlank = true; refresh(); };
    box.append(confirm);
  }

  const adv = element('details', undefined, 'roi-advanced');
  adv.open = Boolean(config.advancedOpen);
  adv.ontoggle = () => { config.advancedOpen = adv.open; };
  const advActions = element('div', undefined, 'job-actions-row');
  advActions.append(test);
  if (playingId === job.id) {
    const useTime = element('button', 'Dùng mốc đang xem', 'pill-outline small');
    useTime.type = 'button';
    useTime.onclick = () => {
      const ms = Math.round(($('player').currentTime || 0) * 1000);
      config.timeMs = ms;
      time.value = fmtTs(ms);
      config.time = time.value;
      invalidate();
    };
    advActions.append(useTime);
  }
  adv.append(element('summary', 'Tọa độ & thử OCR thủ công (nâng cao)'), timeLabel, options, advActions);
  box.append(adv);
  return box;
}

function reviewList(job) {
  const details = element('details');
  details.append(element('summary', `Câu OCR cần rà soát (${job.progress.ocr_review})`));
  const list = element('ol'), more = element('button', 'Xem thêm', 'pill-outline small');
  more.type = 'button';
  let offset = 0;
  more.onclick = async () => {
    more.disabled = true;
    try {
      const data = await api(`/api/films/${job.id}/ocr-review?offset=${offset}`);
      for (const row of data.rows) {
        list.append(element('li', `${formatTimestamp(row.timestamp_ms)} · ${row.text}`));
      }
      offset += data.rows.length;
      more.hidden = offset >= data.total;
    } catch (e) {
      notice(e.message);
    } finally {
      more.disabled = false;
    }
  };
  details.ontoggle = () => { if (details.open && !offset && !more.disabled) more.click(); };
  details.className = 'ocr-review-list';
  details.append(list, more);
  return details;
}

function styleEditorPanel(job) {
  const st = Object.assign({
    position: 0.86,
    sizeFraction: 0.045,
    background: false,
    outline: true,
    blurOriginal: true,
    yellowText: true,
  }, job.subtitle_style || {});

  const details = element('details', undefined, 'style-editor');
  details.dataset.jobStyle = job.id;
  details.append(element('summary', 'Chỉnh khung & kiểu phụ đề sau dịch (như bản APK)'));

  const previewWrap = element('div', undefined, 'style-editor-preview');
  const previewPill = element('span', 'Mẫu phụ đề tiếng Việt sau khi dịch', 'style-preview-pill');
  previewWrap.append(previewPill);

  function renderPreview() {
    previewPill.style.color = st.yellowText ? '#ffe84d' : '#ffffff';
    previewPill.style.background = st.background ? 'rgba(0,0,0,0.75)' : 'transparent';
    previewPill.style.textShadow = st.outline ? '0 0 4px #000, 1px 1px 2px #000' : 'none';
    previewPill.style.fontSize = Math.round(st.sizeFraction * 360) + 'px';
  }
  renderPreview();

  const row1 = element('div', undefined, 'grid-2');
  const sizeLabel = element('label', `Cỡ chữ (${Math.round(st.sizeFraction * 1000) / 10}%)`);
  const sizeRange = element('input');
  sizeRange.type = 'range';
  sizeRange.min = '0.025';
  sizeRange.max = '0.08';
  sizeRange.step = '0.005';
  sizeRange.value = String(st.sizeFraction);
  sizeRange.oninput = () => {
    st.sizeFraction = Number(sizeRange.value);
    sizeLabel.firstChild.textContent = `Cỡ chữ (${Math.round(st.sizeFraction * 1000) / 10}%)`;
    renderPreview();
  };
  sizeLabel.append(sizeRange);

  const posLabel = element('label', 'Vị trí khung phụ đề');
  const posSel = element('select');
  for (const [val, txt] of [['0.86', 'Phía dưới (86%)'], ['0.78', 'Trên phụ đề gốc (78%)'], ['0.5', 'Giữa màn hình (50%)'], ['0.14', 'Phía trên (14%)']]) {
    const opt = element('option', txt);
    opt.value = val;
    posSel.append(opt);
  }
  posSel.value = st.position < 0.35 ? '0.14' : st.position < 0.65 ? '0.5' : st.position < 0.82 ? '0.78' : '0.86';
  posSel.onchange = () => { st.position = Number(posSel.value); };
  posLabel.append(posSel);
  row1.append(sizeLabel, posLabel);

  const checks = element('div', undefined, 'grid-2');
  for (const [key, label] of [
    ['yellowText', 'Chữ màu vàng (tắt = trắng)'],
    ['blurOriginal', 'Che/mờ vùng chữ gốc khi xuất MP4'],
    ['background', 'Nền đen bán trong suốt'],
    ['outline', 'Viền đen đậm dễ đọc'],
  ]) {
    const lbl = element('label', undefined, 'checkbox-row');
    const cb = element('input');
    cb.type = 'checkbox';
    cb.checked = Boolean(st[key]);
    cb.onchange = () => { st[key] = cb.checked; renderPreview(); };
    lbl.append(cb, label);
    checks.append(lbl);
  }

  const saveBtn = element('button', 'Lưu kiểu phụ đề', 'pill-outline small');
  saveBtn.type = 'button';
  saveBtn.onclick = async () => {
    saveBtn.disabled = true;
    try {
      await api(`/api/films/${encodeURIComponent(job.id)}/style`, {
        method: 'POST',
        body: JSON.stringify(st),
      });
      notice('Đã lưu kiểu phụ đề sau dịch (áp dụng cho xem phim, Kho phim và xuất MP4).');
      await refresh();
    } catch (e) {
      notice(e.message);
    } finally {
      saveBtn.disabled = false;
    }
  };

  details.append(previewWrap, row1, checks, saveBtn);
  return details;
}

/* ================= MODAL 1: APK CHỌN VÙNG CHỮ TRUNG ================= */
let modalAbort = null, modalScrubTimer = null, modalResizeObs = null;

function setSliderFill(slider) {
  const min = Number(slider.min) || 0;
  const max = Number(slider.max) || 1;
  const val = Number(slider.value) || 0;
  const pct = max > min ? ((val - min) / (max - min)) * 100 : 0;
  slider.style.setProperty('--pct', pct.toFixed(2) + '%');
}

function syncModalOverlay() {
  if (!activeRoiModal) return;
  const stage = $('modal-stage'), img = $('modal-frame'), overlay = $('modal-overlay'), box = $('modal-box');
  const rect = stage.getBoundingClientRect();
  const natW = img.naturalWidth || activeRoiModal.mediaW;
  const natH = img.naturalHeight || activeRoiModal.mediaH;
  const content = computeContentRect(rect.width, rect.height, natW, natH);
  overlay.style.left = content.x + 'px';
  overlay.style.top = content.y + 'px';
  overlay.style.width = content.width + 'px';
  overlay.style.height = content.height + 'px';
  const [l, t, r, b] = clampRoi(activeRoiModal.draftRoi);
  box.style.left = (l * 100) + '%';
  box.style.top = (t * 100) + '%';
  box.style.width = ((r - l) * 100) + '%';
  box.style.height = ((b - t) * 100) + '%';
}

function updateModalHeaderState() {
  if (!activeRoiModal) return;
  const pct = activeRoiModal.draftRoi.map(v => `${Math.round(v * 100)}%`).join(' · ');
  const status = activeRoiModal.dirty ? 'Chưa lưu thay đổi.' : 'Đã thử OCR cho vùng này.';
  $('roi-modal-sub').textContent = `Kéo trong khung để di chuyển; kéo cạnh hoặc góc để đổi kích thước; kéo ngoài khung để khoanh mới. (${pct}) · ${status}`;
}

async function fetchModalFrame(ms) {
  if (!activeRoiModal) return;
  const m = activeRoiModal;
  const clamped = Math.max(0, Math.min(Math.max(0, m.durationMs - 1), Math.round(ms || 0)));
  if (modalAbort) modalAbort.abort();
  modalAbort = new AbortController();
  const seq = ++m.frameSeq;
  if (!$('modal-frame').src) {
    $('modal-placeholder').textContent = `Đang tải khung hình tại ${formatTimestamp(clamped)}…`;
    $('modal-placeholder').hidden = false;
  }
  try {
    const resp = await fetch(`/api/films/${encodeURIComponent(m.job.id)}/frame?timestamp_ms=${clamped}`, {
      credentials: 'same-origin',
      headers: token ? { Authorization: 'Bearer ' + token } : {},
      signal: modalAbort.signal,
    });
    if (!resp.ok) throw Error('Không tải được khung hình.');
    const blob = await resp.blob();
    if (!activeRoiModal || seq !== m.frameSeq) return;
    if (m.frameUrl) URL.revokeObjectURL(m.frameUrl);
    m.frameUrl = URL.createObjectURL(blob);
    $('modal-frame').src = m.frameUrl;
    $('modal-frame').hidden = false;
    $('modal-placeholder').hidden = true;
  } catch (e) {
    if (e.name === 'AbortError') return;
    if (activeRoiModal && seq === m.frameSeq) {
      $('modal-placeholder').textContent = 'Không tải được khung hình tại mốc này. Hãy thử mốc khác.';
      $('modal-placeholder').hidden = false;
    }
  }
}

function setModalTime(ms, immediateFetch = true) {
  if (!activeRoiModal) return;
  const m = activeRoiModal;
  const clamped = Math.max(0, Math.min(Math.max(0, m.durationMs - 1), Math.round(ms || 0)));
  m.draftTimeMs = clamped;
  m.dirty = true;
  m.testedPreviewId = null;
  m.confirmBlank = false;
  $('modal-confirm-blank').hidden = true;
  $('modal-scrubber').value = String(clamped);
  setSliderFill($('modal-scrubber'));
  $('modal-scrub-label').textContent = `${formatTimestamp(clamped)} / ${formatTimestamp(m.durationMs)} · Tua đến cảnh có phụ đề để chọn vùng chữ`;
  $('modal-time-input').value = formatTimestamp(clamped);
  updateModalHeaderState();
  if (modalScrubTimer) clearTimeout(modalScrubTimer);
  if (immediateFetch) fetchModalFrame(clamped);
  else modalScrubTimer = setTimeout(() => fetchModalFrame(clamped), 140);
}

async function runModalOcrTest() {
  if (!activeRoiModal || activeRoiModal.testing) return null;
  const m = activeRoiModal;
  const roi = clampRoi(m.draftRoi);
  const ms = m.draftTimeMs;
  const version = ++m.ocrVersion;
  m.testing = true;
  $('modal-test-ocr').disabled = true;
  $('modal-confirm').disabled = true;
  $('modal-ocr-strip').hidden = false;
  $('modal-ocr-crop').hidden = true;
  $('modal-confirm-blank').hidden = true;
  $('modal-ocr-text').textContent = `Đang thử OCR tại ${formatTimestamp(ms)}…`;
  try {
    const data = await api(`/api/films/${encodeURIComponent(m.job.id)}/ocr-preview`, {
      method: 'POST',
      body: JSON.stringify({ timestamp_ms: ms, roi }),
    });
    if (!activeRoiModal || m.ocrVersion !== version) return null;
    m.testedPreviewId = data.preview_id;
    m.testedData = data;
    m.dirty = false;
    if (data.jpeg) {
      $('modal-ocr-crop').src = 'data:image/jpeg;base64,' + data.jpeg;
      $('modal-ocr-crop').hidden = false;
    }
    if (data.text && data.text.trim()) {
      const conf = typeof data.confidence === 'number' ? ` · độ tin cậy ${Math.round(data.confidence * 100)}%` : '';
      $('modal-ocr-text').textContent = `Nhận được tại ${formatTimestamp(data.timestamp_ms)}${conf}:\n${data.text}`;
      $('modal-confirm-blank').hidden = true;
    } else {
      $('modal-ocr-text').textContent = data.uncertain
        ? 'Có nét mờ nhưng chưa nhận được chữ Trung rõ. Hãy chỉnh khung sát dòng chữ hoặc tua tới cảnh rõ phụ đề.'
        : 'Chưa đọc được chữ Trung tại mốc này. Hãy tua tới cảnh có phụ đề để kiểm tra, hoặc bấm "Vẫn dùng vùng chưa đọc được chữ".';
      $('modal-confirm-blank').hidden = false;
    }
    updateModalHeaderState();
    return data;
  } catch (e) {
    if (activeRoiModal && m.ocrVersion === version) $('modal-ocr-text').textContent = e.message;
    return null;
  } finally {
    if (activeRoiModal && m.ocrVersion === version) {
      m.testing = false;
      $('modal-test-ocr').disabled = false;
      $('modal-confirm').disabled = false;
    }
  }
}

function closeRoiModal(discard = true) {
  if (!activeRoiModal) return;
  if (modalAbort) modalAbort.abort();
  if (modalScrubTimer) clearTimeout(modalScrubTimer);
  if (discard && activeRoiModal.frameUrl) URL.revokeObjectURL(activeRoiModal.frameUrl);
  activeRoiModal = null;
  $('roi-modal').hidden = true;
  refresh();
}

function commitModalToConfig(data, confirmBlank) {
  const m = activeRoiModal, cfg = m.config, roi = clampRoi(m.draftRoi);
  cfg.roi = roi.slice();
  cfg.timeMs = m.draftTimeMs;
  cfg.time = formatTimestamp(m.draftTimeMs);
  cfg.version = (cfg.version || 0) + 1;
  cfg.preview = data.preview_id;
  cfg.jpeg = data.jpeg;
  cfg.empty = !data.text.trim();
  cfg.dirty = false;
  cfg.testing = false;
  cfg.confirmBlank = Boolean(confirmBlank);
  if (data.text && data.text.trim()) {
    const conf = typeof data.confidence === 'number' ? ` · ${Math.round(data.confidence * 100)}%` : '';
    cfg.message = `Đọc được tại ${formatTimestamp(data.timestamp_ms)}${conf}:\n${data.text}`;
  } else {
    cfg.message = confirmBlank ? 'Đã xác nhận dùng vùng này (mốc thử hiện chưa đọc được chữ).' : 'Chưa đọc được chữ Trung tại mốc này.';
  }
  if (m.frameUrl) {
    if (cfg.frameUrl && URL.revokeObjectURL) URL.revokeObjectURL(cfg.frameUrl);
    cfg.frameUrl = m.frameUrl;
    m.frameUrl = null;
  }
  closeRoiModal(false);
}

function openRoiModal(job, config) {
  const durationMs = job.metadata?.duration_ms || 0;
  const initialMs = config.timeMs != null ? config.timeMs : 0;
  activeRoiModal = {
    job, config, durationMs,
    mediaW: job.metadata?.width || 16,
    mediaH: job.metadata?.height || 9,
    draftRoi: clampRoi(config.roi),
    draftTimeMs: Math.max(0, Math.min(Math.max(0, durationMs - 1), initialMs)),
    dirty: Boolean(config.dirty || !config.preview),
    testedPreviewId: !config.dirty ? config.preview : null,
    testedData: !config.dirty && config.preview ? { preview_id: config.preview, text: config.empty ? '' : 'ok', jpeg: config.jpeg, timestamp_ms: initialMs } : null,
    confirmBlank: Boolean(config.confirmBlank),
    testing: false, frameSeq: 0, ocrVersion: 0, frameUrl: null,
  };
  const scrubber = $('modal-scrubber');
  scrubber.min = '0';
  scrubber.max = String(Math.max(1, durationMs - 1));
  scrubber.step = '100';
  scrubber.value = String(activeRoiModal.draftTimeMs);
  setSliderFill(scrubber);
  $('modal-scrub-label').textContent = `${formatTimestamp(activeRoiModal.draftTimeMs)} / ${formatTimestamp(durationMs)} · Tua đến cảnh có phụ đề để chọn vùng chữ`;
  $('modal-time-input').value = formatTimestamp(activeRoiModal.draftTimeMs);
  $('modal-ocr-strip').hidden = true;
  $('modal-confirm-blank').hidden = true;
  $('modal-frame').removeAttribute('src');
  $('modal-frame').hidden = true;
  $('modal-placeholder').textContent = 'Đang tải khung hình video…';
  $('modal-placeholder').hidden = false;
  $('roi-modal').hidden = false;
  updateModalHeaderState();
  requestAnimationFrame(syncModalOverlay);
  fetchModalFrame(activeRoiModal.draftTimeMs);
}

/* ================= MODAL 2: KIỂM TRA & SỬA PHỤ ĐỀ ================= */
async function loadCuesPage(offset) {
  if (!activeCuesModal) return;
  const m = activeCuesModal;
  m.offset = Math.max(0, offset);
  const data = await api(`/api/films/${encodeURIComponent(m.job.id)}/segments?offset=${m.offset}&limit=50`);
  m.total = data.total_segments || 0;
  const list = $('cues-list');
  list.replaceChildren();
  for (const row of data.segments || []) {
    const item = element('div', undefined, 'cue-item');
    const head = element('div', undefined, 'cue-item-head');
    head.append(element('span', `${formatTimestamp(row.start_ms)} → ${formatTimestamp(row.end_ms)} · ${row.id}`));
    head.append(element('span', row.quality === 'user_approved' ? '✓ Đã sửa tay' : (row.review_required ? '⚠ Cần rà soát' : 'Bản nháp')));
    item.append(head);
    item.append(element('div', row.text, 'cue-source'));
    const input = element('input');
    input.type = 'text';
    input.value = m.edits.has(row.id) ? m.edits.get(row.id) : (row.translation || '');
    input.oninput = () => { m.edits.set(row.id, input.value); };
    item.append(input);
    list.append(item);
  }
  const end = Math.min(m.total, m.offset + 50);
  $('cues-page-info').textContent = `Hiển thị ${m.total ? m.offset + 1 : 0}–${end} / ${m.total} câu`;
  $('cues-prev').disabled = m.offset <= 0;
  $('cues-next').disabled = end >= m.total;
}

async function openCuesModal(job) {
  activeCuesModal = { job, offset: 0, total: 0, edits: new Map() };
  $('cues-modal-title').textContent = `Kiểm tra & sửa phụ đề · ${job.name}`;
  $('cues-modal').hidden = false;
  try { await loadCuesPage(0); } catch (e) { notice(e.message); }
}

function closeCuesModal() {
  activeCuesModal = null;
  $('cues-modal').hidden = true;
}

/* ================= KHO PHIM (GEMINI CINEMA) ================= */
function switchTab(tab) {
  activeTab = tab;
  $('view-translate').hidden = tab !== 'translate';
  $('view-library').hidden = tab !== 'library';
  $('tab-translate').classList.toggle('active', tab === 'translate');
  $('tab-library').classList.toggle('active', tab === 'library');
  if (tab === 'library') loadMovies();
}

async function loadMovies() {
  try {
    const q = encodeURIComponent($('movie-search')?.value || '');
    const sort = encodeURIComponent($('movie-sort')?.value || 'recent');
    const data = await api(`/api/movies?query=${q}&sort=${sort}`);
    cachedMovies = data.movies || [];
    renderMovies(cachedMovies);
    if ($('library-count')) $('library-count').textContent = String(cachedMovies.length);
  } catch (e) {
    notice(e.message);
  }
}

function renderMovies(movies) {
  const box = $('movie-list');
  if (!box) return;
  box.replaceChildren();
  if (!movies.length) {
    box.append(element('p', 'Kho phim đang trống. Hãy dịch một phim rồi bấm "Lưu vào Kho phim", hoặc kết nối Google Drive và bấm "Đồng bộ danh mục" để lấy phim từ bản APK.', 'empty card'));
    return;
  }
  const driveConnected = Boolean(current?.drive?.connected);
  for (const movie of movies) {
    const card = element('article', undefined, 'movie-card');
    const cover = element('div', undefined, 'movie-cover');
    if (movie.coverUrl) {
      const img = element('img');
      img.src = movie.coverUrl;
      img.alt = movie.title;
      cover.append(img);
    } else {
      cover.append(element('span', '🎬', 'movie-cover-placeholder'));
    }
    const syncLabel = movie.syncState === 'SYNCED' ? '☁️ Đã đồng bộ Drive'
      : movie.syncState === 'CLOUD' ? '☁️ Trên Google Drive'
      : movie.syncState === 'UPLOADING' ? '⏳ Đang tải lên Drive'
      : movie.syncState === 'FAILED' ? '⚠ Lỗi đồng bộ'
      : '💾 Lưu trên máy';
    const syncCls = movie.syncState === 'SYNCED' ? 'badge ok'
      : movie.syncState === 'FAILED' ? 'badge err'
      : 'badge';
    cover.append(element('span', syncLabel, syncCls));
    card.append(cover);

    const body = element('div', undefined, 'movie-body');
    body.append(element('h3', movie.title));
    const firstEp = movie.episodes?.[0];
    const metaParts = [`${movie.episodes.length} tập`];
    if (firstEp?.durationMs) metaParts.push(formatTimestamp(firstEp.durationMs));
    if (firstEp?.cueCount) metaParts.push(`${firstEp.cueCount} câu phụ đề`);
    if (firstEp?.positionMs > 0) metaParts.push(`Đang xem ở ${formatTimestamp(firstEp.positionMs)}`);
    body.append(element('div', metaParts.join(' · '), 'movie-meta'));
    if (movie.message) body.append(element('div', movie.message, 'movie-meta'));

    const actions = element('div', undefined, 'movie-actions');
    if (firstEp?.availableOffline) {
      const watchBtn = element('button', firstEp.positionMs > 0 ? '▶ Xem tiếp' : '▶ Xem phim', 'pill-primary small');
      watchBtn.type = 'button';
      watchBtn.onclick = () => openMediaPlayer({
        title: movie.title,
        metaText: `Kho phim · ${firstEp.cueCount ? firstEp.cueCount + ' câu phụ đề Việt' : 'Video gốc'}`,
        mediaUrl: firstEp.mediaUrl,
        frameUrlBase: `/api/movies/${encodeURIComponent(movie.id)}/episodes/${encodeURIComponent(firstEp.id)}/frame`,
        captionsUrl: firstEp.captionsUrl,
        durationMs: firstEp.durationMs,
        startMs: firstEp.positionMs || 0,
        style: firstEp.style,
        movieId: movie.id,
        episodeId: firstEp.id,
      });
      actions.append(watchBtn);
    } else if (movie.cloudId) {
      const dlBtn = element('button', '⬇ Tải ngoại tuyến', 'pill-primary small');
      dlBtn.type = 'button';
      dlBtn.disabled = !driveConnected;
      dlBtn.onclick = async () => {
        dlBtn.disabled = true;
        notice(`Đang tải ${movie.title} từ Google Drive về máy…`);
        try {
          await api(`/api/movies/${encodeURIComponent(movie.id)}/download`, { method: 'POST' });
          notice(`Đã tải xong ${movie.title}. Bấm Xem phim để xem ngoại tuyến.`);
          await loadMovies();
        } catch (e) { notice(e.message); dlBtn.disabled = false; }
      };
      actions.append(dlBtn);
    }

    if (movie.availableOffline && movie.syncState !== 'SYNCED') {
      const upBtn = element('button', '☁️ Tải lên Drive', 'pill-outline small');
      upBtn.type = 'button';
      upBtn.disabled = !driveConnected;
      upBtn.title = driveConnected ? 'Đồng bộ lên Google Drive để bản APK thấy phim này' : 'Kết nối Google Drive trước';
      upBtn.onclick = async () => {
        upBtn.disabled = true;
        notice(`Đang tải ${movie.title} lên Google Drive…`);
        try {
          await api(`/api/movies/${encodeURIComponent(movie.id)}/upload`, { method: 'POST' });
          notice(`Đã đồng bộ ${movie.title} lên Google Drive. Bản APK có thể thấy ngay khi bấm Đồng bộ danh mục.`);
          await loadMovies();
        } catch (e) { notice(e.message); upBtn.disabled = false; }
      };
      actions.append(upBtn);
    }

    if (firstEp?.hasSubtitles) {
      const srtLink = element('a', 'SRT', 'pill-outline small');
      srtLink.href = `/api/movies/${encodeURIComponent(movie.id)}/episodes/${encodeURIComponent(firstEp.id)}/srt`;
      srtLink.download = '';
      actions.append(srtLink);
    }

    const delBtn = element('button', 'Xóa', 'pill-danger small');
    delBtn.type = 'button';
    delBtn.onclick = async () => {
      if (!confirm(`Xóa "${movie.title}" khỏi Kho phim trên máy? (Bản trên Google Drive nếu có vẫn được giữ.)`)) return;
      try {
        await api(`/api/movies/${encodeURIComponent(movie.id)}`, { method: 'DELETE' });
        await loadMovies();
        await refresh();
      } catch (e) { notice(e.message); }
    };
    actions.append(delBtn);

    body.append(actions);
    card.append(body);
    box.append(card);
  }
}

/* ================= BIND MODAL & TOOLBAR EVENTS ================= */
(function bindEvents() {
  if ($('tab-translate')) $('tab-translate').onclick = () => switchTab('translate');
  if ($('tab-library')) $('tab-library').onclick = () => switchTab('library');
  if ($('drive-pill')) $('drive-pill').onclick = () => switchTab('library');
  if ($('library-new-translate')) $('library-new-translate').onclick = () => switchTab('translate');

  if ($('movie-search')) $('movie-search').oninput = () => loadMovies();
  if ($('movie-sort')) $('movie-sort').onchange = () => loadMovies();

  function openGoogleSignInUrl(url) {
    const target = window.open(url, 'google-drive-sign-in');
    if (target) {
      notice('Đang mở trang đăng nhập Google trong trình duyệt… Hãy chọn tài khoản Google của bạn.');
    } else {
      const a = element('a', 'Bấm vào đây để đăng nhập Google');
      a.href = url; a.target = '_blank'; a.rel = 'noopener noreferrer';
      notice('Trình duyệt chưa tự mở: ');
      $('notice').append(a);
    }
  }
  if ($('oauth-modal-close')) $('oauth-modal-close').onclick = () => { $('oauth-modal').hidden = true; };
  if ($('oauth-quick-file')) {
    $('oauth-quick-file').onchange = async e => {
      const file = e.target.files?.[0];
      if (!file) return;
      try {
        const raw = await file.text();
        const res = await api('/api/drive/oauth-config', {
          method: 'POST',
          body: JSON.stringify({ raw_json: raw, auto_connect: true }),
        });
        $('oauth-modal').hidden = true;
        await refresh();
        if (res.url) openGoogleSignInUrl(res.url);
      } catch (err) {
        notice(err.message);
      } finally {
        e.target.value = '';
      }
    };
  }
  if ($('drive-connect-btn')) {
    $('drive-connect-btn').onclick = async () => {
      if (!current?.drive?.oauth_configured) {
        $('oauth-modal').hidden = false;
        return;
      }
      const target = window.open('about:blank', 'google-drive-sign-in');
      try {
        const data = await api('/api/drive/connect', { method: 'POST' });
        notice('Đang mở trang đăng nhập Google trong trình duyệt… Hãy chọn tài khoản Google của bạn.');
        if (target) target.location.href = data.url;
        else openGoogleSignInUrl(data.url);
      } catch (e) {
        if (target) target.close();
        if (e.message.includes('OAuth')) $('oauth-modal').hidden = false;
        else notice(e.message);
      }
    };
  }
  if ($('drive-sync-btn')) {
    $('drive-sync-btn').onclick = async () => {
      $('drive-sync-btn').disabled = true;
      notice('Đang đồng bộ Kho phim và khóa Gemini với Google Drive…');
      try {
        const res = await api('/api/drive/sync', { method: 'POST' });
        notice(`Đã đồng bộ xong (${res.movies.length} phim).${res.vault_restored ? ' Đã khôi phục khóa Gemini từ Drive.' : ''}`);
        await refresh();
        await loadMovies();
      } catch (e) { notice(e.message); }
      finally { $('drive-sync-btn').disabled = false; }
    };
  }
  if ($('drive-disconnect-btn')) {
    $('drive-disconnect-btn').onclick = async () => {
      try {
        await api('/api/drive/disconnect', { method: 'POST' });
        notice('Đã ngắt kết nối Google Drive trên máy này.');
        await refresh();
        await loadMovies();
      } catch (e) { notice(e.message); }
    };
  }
  if ($('movie-import-file')) {
    $('movie-import-file').onchange = async e => {
      const file = e.target.files?.[0];
      if (!file) return;
      notice(`Đang nhập "${file.name}" vào Kho phim…`);
      try {
        const resp = await fetch('/api/movies/import', {
          method: 'POST',
          credentials: 'same-origin',
          headers: {
            ...(token ? { Authorization: 'Bearer ' + token } : {}),
            'X-Video-Name': encodeURIComponent(file.name),
            'Content-Type': 'application/octet-stream',
          },
          body: file,
        });
        const data = await resp.json();
        if (!resp.ok) throw Error(data.error || 'Chưa nhập được phim.');
        notice(`Đã nhập "${data.title}" vào Kho phim.`);
        await loadMovies();
        await refresh();
      } catch (err) { notice(err.message); }
      finally { e.target.value = ''; }
    };
  }

  // Cue editor modal events
  if ($('cues-close-btn')) $('cues-close-btn').onclick = closeCuesModal;
  if ($('cues-prev')) $('cues-prev').onclick = () => activeCuesModal && loadCuesPage(activeCuesModal.offset - 50);
  if ($('cues-next')) $('cues-next').onclick = () => activeCuesModal && loadCuesPage(activeCuesModal.offset + 50);
  if ($('cues-save-btn')) {
    $('cues-save-btn').onclick = async () => {
      if (!activeCuesModal || !activeCuesModal.edits.size) { closeCuesModal(); return; }
      const changes = [...activeCuesModal.edits.entries()].map(([id, translation]) => ({ id, translation, quality: 'user_approved' }));
      $('cues-save-btn').disabled = true;
      try {
        await api(`/api/films/${encodeURIComponent(activeCuesModal.job.id)}/segments`, {
          method: 'POST',
          body: JSON.stringify({ changes }),
        });
        notice(`Đã lưu ${changes.length} câu phụ đề đã chỉnh sửa.`);
        closeCuesModal();
        await refresh();
      } catch (e) { notice(e.message); }
      finally { $('cues-save-btn').disabled = false; }
    };
  }

  // ROI modal events
  const stage = $('modal-stage'), frame = $('modal-frame'), overlay = $('modal-overlay'), box = $('modal-box');
  if (!stage) return;
  frame.addEventListener('load', syncModalOverlay);
  if (typeof ResizeObserver === 'function') {
    modalResizeObs = new ResizeObserver(syncModalOverlay);
    modalResizeObs.observe(stage);
  }
  let drag = null;
  const toNorm = (clientX, clientY, oRect) => [
    Math.max(0, Math.min(1, (clientX - oRect.left) / oRect.width)),
    Math.max(0, Math.min(1, (clientY - oRect.top) / oRect.height)),
  ];
  stage.addEventListener('pointerdown', e => {
    if (!activeRoiModal || e.button !== 0) return;
    const oRect = overlay.getBoundingClientRect();
    if (!(oRect.width > 0 && oRect.height > 0)) return;
    e.preventDefault();
    const dir = e.target?.dataset?.dir;
    if (e.target === box || dir) {
      drag = { mode: dir || 'move', startX: e.clientX, startY: e.clientY, oRect, startRoi: clampRoi(activeRoiModal.draftRoi) };
    } else {
      const [nx, ny] = toNorm(e.clientX, e.clientY, oRect);
      drag = { mode: 'draw', anchorX: nx, anchorY: ny, oRect };
    }
    stage.setPointerCapture(e.pointerId);
  });
  stage.addEventListener('pointermove', e => {
    if (!drag || !activeRoiModal) return;
    if (drag.mode === 'draw') {
      const [cx, cy] = toNorm(e.clientX, e.clientY, drag.oRect);
      const l = Math.min(drag.anchorX, cx), r = Math.max(drag.anchorX, cx);
      const t = Math.min(drag.anchorY, cy), b = Math.max(drag.anchorY, cy);
      if (r - l >= 0.02 && b - t >= 0.02) {
        activeRoiModal.draftRoi = clampRoi([l, t, r, b]);
        activeRoiModal.dirty = true;
        activeRoiModal.testedPreviewId = null;
        activeRoiModal.ocrVersion++;
        syncModalOverlay();
        updateModalHeaderState();
      }
      return;
    }
    const dx = (e.clientX - drag.startX) / drag.oRect.width;
    const dy = (e.clientY - drag.startY) / drag.oRect.height;
    let [l, t, r, b] = drag.startRoi;
    const minSize = 0.02;
    if (drag.mode === 'move') {
      const w = r - l, h = b - t;
      l = Math.max(0, Math.min(1 - w, l + dx));
      t = Math.max(0, Math.min(1 - h, t + dy));
      r = l + w; b = t + h;
    } else {
      if (drag.mode.includes('w')) l = Math.max(0, Math.min(r - minSize, l + dx));
      if (drag.mode.includes('e')) r = Math.min(1, Math.max(l + minSize, r + dx));
      if (drag.mode.includes('n')) t = Math.max(0, Math.min(b - minSize, t + dy));
      if (drag.mode.includes('s')) b = Math.min(1, Math.max(t + minSize, b + dy));
    }
    activeRoiModal.draftRoi = clampRoi([l, t, r, b]);
    activeRoiModal.dirty = true;
    activeRoiModal.testedPreviewId = null;
    activeRoiModal.ocrVersion++;
    syncModalOverlay();
    updateModalHeaderState();
  });
  const endDrag = () => { drag = null; };
  stage.addEventListener('pointerup', endDrag);
  stage.addEventListener('pointercancel', endDrag);

  $('modal-scrubber').addEventListener('input', e => setModalTime(Number(e.target.value), false));
  $('modal-scrubber').addEventListener('change', e => setModalTime(Number(e.target.value), true));
  $('modal-time-input').addEventListener('change', e => {
    const ms = parseTimestampMs(e.target.value);
    if (ms !== null) setModalTime(ms, true);
  });
  for (const btn of document.querySelectorAll('.modal-nudge')) {
    btn.onclick = () => activeRoiModal && setModalTime(activeRoiModal.draftTimeMs + Number(btn.dataset.delta), true);
  }
  $('modal-close-x').onclick = () => closeRoiModal(true);
  $('modal-cancel').onclick = () => closeRoiModal(true);
  $('modal-reset').onclick = () => {
    if (!activeRoiModal) return;
    activeRoiModal.draftRoi = [0.06, 0.72, 0.94, 0.96];
    activeRoiModal.dirty = true;
    activeRoiModal.testedPreviewId = null;
    activeRoiModal.ocrVersion++;
    syncModalOverlay();
    updateModalHeaderState();
  };
  $('modal-test-ocr').onclick = () => runModalOcrTest();
  $('modal-confirm-blank').onclick = () => activeRoiModal?.testedData && commitModalToConfig(activeRoiModal.testedData, true);
  $('modal-confirm').onclick = async () => {
    if (!activeRoiModal || activeRoiModal.testing) return;
    const m = activeRoiModal;
    const data = !m.dirty && m.testedData ? m.testedData : await runModalOcrTest();
    if (!data || !activeRoiModal) return;
    if (data.text && data.text.trim()) commitModalToConfig(data, false);
  };
  window.addEventListener('keydown', e => {
    if (activeCuesModal && e.key === 'Escape') { closeCuesModal(); return; }
    if (!activeRoiModal || (e.target && e.target.tagName === 'INPUT')) return;
    if (e.key === 'Escape') closeRoiModal(true);
    else if (e.key === 'ArrowLeft') setModalTime(activeRoiModal.draftTimeMs - 1000, true);
    else if (e.key === 'ArrowRight') setModalTime(activeRoiModal.draftTimeMs + 1000, true);
  });
})();

function updateStepper(jobs) {
  const stepEl = $('stepper');
  if (!stepEl) return;
  let activeStep = 1;
  const latest = jobs?.[0];
  if (latest) {
    if (latest.status === 'completed') activeStep = 5;
    else if (latest.status === 'ready') activeStep = 4;
    else if (['queued', 'extracting', 'translating', 'exporting', 'waiting_live', 'paused', 'cancelled', 'interrupted', 'failed'].includes(latest.status)) activeStep = 3;
    else if (latest.status === 'imported') activeStep = 2;
  }
  for (const li of stepEl.querySelectorAll('li')) {
    const step = Number(li.dataset.step);
    const num = li.querySelector('span');
    const done = step < activeStep;
    li.classList.toggle('done', done);
    li.classList.toggle('active', step === activeStep);
    if (num) num.textContent = done ? '✓' : String(step);
  }
}

function renderJobs(jobs) {
  updateStepper(jobs);
  if (activeRoiModal || activeCuesModal) return;
  const openReviews = new Map([...$('jobs').querySelectorAll('.ocr-review-list[open]')].map(el => [el.dataset.job, el]));
  const openStyles = new Set([...$('jobs').querySelectorAll('.style-editor[open]')].map(el => el.dataset.jobStyle));
  if (document.activeElement?.closest('.ocr-preview,.style-editor')?.matches(':focus-within') &&
      document.activeElement.matches('input,select')) return;
  $('jobs').replaceChildren();
  if (!jobs.length) {
    $('jobs').append(element('p', 'Chọn một video ở bên trái để khoanh vùng chữ Trung và bắt đầu dịch.', 'empty card'));
    return;
  }
  const waits = Object.entries(current.waits || {})
    .map(([name, until]) => [name, Math.ceil(until - Date.now() / 1000)])
    .filter(([, seconds]) => seconds > 0);

  for (const job of jobs) {
    const card = element('article', undefined, 'job');
    const head = element('div', undefined, 'job-header');
    head.append(element('h3', job.name));
    const statusCls = job.status === 'completed' ? 'badge ok'
      : job.status === 'failed' ? 'badge err'
      : ['interrupted', 'cancelled', 'paused', 'waiting_live'].includes(job.status) ? 'badge warn'
      : 'badge';
    head.append(element('span', stages[job.status] || 'Đang xử lý', statusCls));
    card.append(head);

    const p = job.progress || {};
    const meta = element('div', undefined, 'job-meta');
    if (job.active_provider) meta.append(element('span', job.active_provider === 'chatgpt' ? 'AI: ChatGPT' : `AI: Gemini (${job.gemini_model || 'chưa chọn'})`));
    if (p.segments) meta.append(element('span', `Đã dịch ${p.translated || 0}/${p.segments} câu`));
    if (p.ocr_review) meta.append(element('span', `Cần rà soát: ${p.ocr_review} câu`));
    const providerWait = waits.find(([name]) => name === job.active_provider);
    if (providerWait) meta.append(element('span', `Đang đợi hạn mức ${providerWait[0]}: còn ${providerWait[1]} giây`, 'badge warn'));
    if (meta.childNodes.length) card.append(meta);

    if (job.status !== 'imported') {
      const progress = element('progress');
      progress.max = 100;
      const scanning = job.long_ocr && !job.extraction_complete;
      progress.value = Number(scanning ? p.ocr_percent : p.percent) || 0;
      progress.setAttribute('aria-label', scanning ? 'Tiến độ OCR' : 'Tiến độ công đoạn');
      if (scanning) card.append(element('span', `Tiến độ OCR: ${progress.value}%`));
      card.append(progress);
    }

    if (job.long_ocr && job.status === 'imported') card.append(ocrControls(job));
    if (['imported', 'ready', 'completed'].includes(job.status)) {
      const stylePanel = styleEditorPanel(job);
      if (openStyles.has(job.id)) stylePanel.open = true;
      card.append(stylePanel);
    }
    if (p.ocr_review) {
      const review = openReviews.get(job.id) || reviewList(job);
      review.dataset.job = job.id;
      card.append(review);
    }
    if (job.early_drafts && !job.extraction_complete && p.translated) {
      card.append(element('p', 'Phụ đề nháp đang tự động cập nhật trong lúc quét phim.'));
    }
    if (job.progress?.waiting_reason && active) {
      card.append(element('p', `⏳ ${job.progress.waiting_reason}`, 'meta'));
    }
    if (job.error) card.append(element('p', job.error, 'error'));

    const actions = element('div', undefined, 'job-actions');
    const secRow = element('div', undefined, 'job-actions-row');
    if (p.segments && !current.busy) {
      const editBtn = element('button', '✏️ Kiểm tra & sửa phụ đề', 'pill-outline small');
      editBtn.type = 'button';
      editBtn.onclick = () => openCuesModal(job);
      secRow.append(editBtn);
    }
    if (['ready', 'completed'].includes(job.status) && p.segments && p.translated === p.segments) {
      const saveLibBtn = element('button', '💾 Lưu vào Kho phim', 'pill-primary small');
      saveLibBtn.type = 'button';
      saveLibBtn.disabled = current.busy;
      saveLibBtn.onclick = async () => {
        saveLibBtn.disabled = true;
        try {
          const upload = Boolean(current.drive?.connected);
          notice(upload ? 'Đang lưu vào Kho phim và đồng bộ Google Drive…' : 'Đang lưu vào Kho phim trên máy…');
          const m = await api(`/api/movies/from-job/${encodeURIComponent(job.id)}`, {
            method: 'POST',
            body: JSON.stringify({ upload }),
          });
          notice(`Đã lưu "${m.title}" vào Kho phim.${m.syncState === 'SYNCED' ? ' Đã đồng bộ Google Drive (bản APK có thể thấy ngay).' : ''}`);
          await refresh();
          switchTab('library');
        } catch (e) { notice(e.message); saveLibBtn.disabled = false; }
      };
      secRow.append(saveLibBtn);
    }
    for (const output of job.outputs || []) {
      if (!['mp4', 'srt'].includes(output.format)) continue;
      const a = element('a', output.format === 'mp4' ? 'Tải video MP4' : 'Tải phụ đề SRT', 'button small');
      a.href = output.url;
      a.download = '';
      secRow.append(a);
    }
    if (job.preview_url) {
      const watch = element('button', 'Xem phim', 'pill-outline small');
      watch.type = 'button';
      watch.onclick = () => play(job).catch(e => notice(e.message));
      secRow.append(watch);
    }
    if (job.outputs.some(o => o.format === 'srt') && !job.outputs.some(o => o.format === 'mp4')) {
      const render = element('button', 'Xuất MP4', 'pill-outline small');
      render.type = 'button';
      render.disabled = current.busy;
      render.onclick = async () => {
        try { await api('/api/films/' + job.id + '/mp4', { method: 'POST' }); await refresh(); }
        catch (e) { notice(e.message); }
      };
      secRow.append(render);
    }
    const active = current.busy && current.active_id === job.id;
    if (!active) {
      const delBtn = element('button', '🗑️ Xóa dự án', 'pill-danger small');
      delBtn.type = 'button';
      delBtn.disabled = uploading;
      delBtn.onclick = async () => {
        if (!confirm(`Xóa dự án "${job.name}"? (Tệp video gốc ngoài máy tính và phim đã lưu trong Kho phim vẫn được giữ nguyên.)`)) return;
        delBtn.disabled = true;
        try {
          if (playingId === job.id) {
            const pEl = $('player');
            pEl.pause();
            pEl.removeAttribute('src');
            pEl.load();
            $('player-box').hidden = true;
            playingId = null;
          }
          const rev = ocrReviews.get(job.id);
          if (rev?.frameUrl && URL.revokeObjectURL) URL.revokeObjectURL(rev.frameUrl);
          ocrReviews.delete(job.id);
          await api(`/api/films/${encodeURIComponent(job.id)}`, { method: 'DELETE' });
          notice(`Đã xóa dự án "${job.name}".`);
          await refresh();
        } catch (e) {
          notice(e.message);
          delBtn.disabled = false;
        }
      };
      secRow.append(delBtn);
    }
    if (secRow.childNodes.length) actions.append(secRow);

    if (active || ['ready', 'imported', 'failed', 'interrupted', 'cancelled'].includes(job.status)) {
      const action = active ? 'pause' : 'resume';
      const label = active ? 'Tạm dừng' : job.long_ocr && job.status === 'imported' ? 'Bắt đầu dịch' : 'Tiếp tục';
      const button = element('button', label, active ? 'pill-outline full-width' : 'pill-primary full-width');
      button.type = 'button';
      if (!active && job.long_ocr && job.status === 'imported') button.classList.add('ocr-start');
      const review = ocrReviews.get(job.id);
      const preparing = job.long_ocr && job.status === 'imported';
      let disabledReason = '';
      if (uploading) disabledReason = 'Đang đưa phim vào dự án…';
      else if (preparing && review?.testing) disabledReason = 'Đang kiểm tra OCR vùng đã chọn…';
      else if (preparing && (!review?.preview || review.preview !== job.ocr_preview_id || review.dirty)) {
        disabledReason = 'Bấm "Khoanh vùng chữ Trung" → tua tới cảnh có chữ → "Xác nhận vùng" để mở khóa nút Bắt đầu dịch.';
      } else if (preparing && !job.ocr_preview_checked && !review.confirmBlank) {
        disabledReason = 'Chưa đọc được chữ — hãy khoanh lại vùng/mốc hoặc bấm xác nhận dùng vùng chưa đọc được chữ.';
      } else if (!active && current.busy) {
        disabledReason = 'Đang có phim khác chạy. Tạm dừng phim đó trước.';
      } else if (!active && job.active_provider === 'gemini' && !current.gemini_ready) {
        disabledReason = 'Cần nhập khóa Gemini để tiếp tục dịch.';
      } else if (!active && job.active_provider !== 'gemini' && !current.account.plan_enabled) {
        disabledReason = 'Cần kết nối và cấp quyền gói ChatGPT để tiếp tục.';
      }
      button.disabled = Boolean(disabledReason);
      button.onclick = async () => {
        button.disabled = true;
        try {
          const query = preparing
            ? '?' + new URLSearchParams({ preview_id: review.preview, confirm_blank: String(!!review.confirmBlank) })
            : '';
          await api(`/api/films/${encodeURIComponent(job.id)}/${action}` + query, { method: 'POST' });
          notice('');
          await refresh();
        } catch (e) {
          notice(e.message);
          button.disabled = false;
        }
      };
      if (disabledReason) actions.append(element('span', disabledReason, 'hint-reason'));
      actions.append(button);
    }
    card.append(actions);
    $('jobs').append(card);
  }
}

function updateCloseHint() {
  const hint = $('close-hint');
  if (!hint) return;
  const desktop = window.__GEMINI_ORC_DESKTOP__;
  if (desktop && desktop.ownsServer) {
    hint.textContent = 'Đóng cửa sổ này sẽ lưu tiến độ hiện tại và dừng bộ xử lý nền. Khi mở lại Gemini ORC, tiến độ và khóa Gemini (DPAPI) vẫn được giữ.';
  } else if (desktop && !desktop.ownsServer) {
    hint.textContent = 'Cửa sổ này đang kết nối vào bộ xử lý chạy sẵn từ phiên khác. Đóng cửa sổ sẽ không dừng bộ xử lý đó.';
  } else {
    hint.textContent = 'Đóng tab trình duyệt không dừng bộ xử lý nền; bấm "Thoát app và lưu tiến độ" để dừng hẳn.';
  }
}

function renderVaultAndDrive() {
  if (!current) return;
  const v = current.gemini_vault;
  const d = current.drive || {};

  if ($('library-count')) $('library-count').textContent = String(current.movie_count || 0);
  if ($('drive-pill')) {
    $('drive-pill').textContent = d.connected ? `☁️ ${d.account_email}` : '☁️ Drive: Chưa kết nối';
    $('drive-pill').classList.toggle('connected', Boolean(d.connected));
  }
  if ($('drive-account-title')) {
    $('drive-account-title').textContent = d.connected ? `✓ ${d.account_email}` : 'Đăng nhập Google để đồng bộ Kho phim';
  }
  if ($('drive-account-status')) {
    $('drive-account-status').textContent = d.connected
      ? (d.status || 'Đã đồng bộ 2 chiều với bản APK và tự nhớ khóa Gemini API.')
      : 'Tự động đồng bộ phim đã dịch với bản APK và ghi nhớ khóa Gemini API.';
  }
  if ($('drive-sync-btn')) $('drive-sync-btn').hidden = !d.connected;
  if ($('drive-disconnect-btn')) $('drive-disconnect-btn').hidden = !d.connected;
  if ($('drive-connect-btn')) $('drive-connect-btn').textContent = d.connected ? 'Đổi tài khoản' : 'Đăng nhập Google';

  if (v) {
    if ($('gemini-model') && document.activeElement !== $('gemini-model') && v.model && !$('gemini-model').dataset.touched) {
      $('gemini-model').value = v.model;
    }
    if ($('gemini-key-mode') && document.activeElement !== $('gemini-key-mode')) $('gemini-key-mode').value = v.mode || 'PRIMARY_ONLY';
    if ($('gemini-sync-drive')) $('gemini-sync-drive').checked = Boolean(v.sync_drive);
    if ($('clear-keys')) $('clear-keys').hidden = !v.configured;

    const slotBox = $('slot-status-list');
    if (slotBox) {
      slotBox.replaceChildren();
      for (const s of v.slots || []) {
        const row = element('div', undefined, 'slot-row');
        const info = s.configured
          ? `Khóa ${s.slot}: ${s.masked} · ${s.verified ? '✓ Đã xác thực Google' : 'Đã nhớ (chưa thử)'}${s.cooldown_seconds ? ` · chờ ${s.cooldown_seconds}s` : ''}`
          : `Khóa ${s.slot}: Chưa nhập`;
        row.append(element('span', info));
        if (s.configured) {
          const testBtn = element('button', 'Thử', 'pill-outline small');
          testBtn.type = 'button';
          testBtn.onclick = async () => {
            testBtn.disabled = true;
            try {
              const res = await api('/api/gemini/verify', {
                method: 'POST',
                body: JSON.stringify({ slot: s.slot, model: $('gemini-model').value.trim() }),
              });
              notice(`Khóa ${s.slot}: ${res.message}`);
              await refresh();
            } catch (e) { notice(e.message); }
            finally { testBtn.disabled = false; }
          };
          row.append(testBtn);
        }
        slotBox.append(row);
      }
    }
  }
}

async function refresh() {
  if (polling) return;
  polling = true;
  try {
    current = await api('/api/state');
    const a = current.account;
    $('account-name').textContent = a.connected ? (a.email || 'Tài khoản ChatGPT đã kết nối') : 'Kết nối ChatGPT để bắt đầu';
    $('account-status').textContent = a.error || (a.retry_seconds
      ? `Đang chờ ChatGPT ${a.retry_seconds} giây trước khi gửi lại.`
      : a.plan_enabled ? 'Đang dùng gói ChatGPT đã cấp quyền cho app.'
      : a.connected ? 'Đã đăng nhập; chưa được cấp quyền sử dụng gói.'
      : 'Đăng nhập lần đầu và cho phép app sử dụng gói ChatGPT của bạn.');
    $('login').textContent = a.connected ? 'Kết nối lại ChatGPT' : 'Continue with ChatGPT';
    $('login').disabled = current.busy || uploading;
    const waits = Object.entries(current.waits || {})
      .map(([name, until]) => [name, Math.ceil(until - Date.now() / 1000)])
      .filter(([, seconds]) => seconds > 0);
    if (waits.length) {
      $('account-status').textContent += ' ' + waits.map(([name, seconds]) => `${name}: chờ ${seconds} giây.`).join(' ');
    }
    $('grant').hidden = !a.connected || a.plan_enabled;
    $('grant').disabled = current.busy || uploading;
    $('logout').hidden = !a.connected;
    $('logout').disabled = current.busy || uploading;
    const options = a.models || [];
    const signature = JSON.stringify(options);
    if ($('model').dataset.options !== signature) {
      $('model').replaceChildren(...options.map(m => {
        const o = element('option', m.name); o.value = m.id; return o;
      }));
      $('model').dataset.options = signature;
    }
    $('model').value = a.model;
    $('model').disabled = current.busy || uploading || !options.length;
    $('source').disabled = current.busy || uploading;

    renderVaultAndDrive();
    updateControls();
    updateCloseHint();
    $('data-location').textContent = 'Thư mục dữ liệu: ' + current.data_location;
    renderJobs(current.jobs || []);
    const playing = current.jobs?.find(job => job.id === playingId);
    if (playing?.early_drafts && loadedCount >= 0 && playing.progress.translated !== loadedCount) {
      await loadCaptions(playing, playbackGeneration);
    }
    if (!current.media_ready) notice('Chưa tìm thấy bộ xử lý video (FFmpeg/ffprobe) trên máy.');
    if (a.plan_enabled && !options.length && !loadingModels && !modelLoadAttempted && !current.busy) {
      loadingModels = true;
      modelLoadAttempted = true;
      try { await api('/api/account/models', { method: 'POST' }); }
      catch (e) { notice(e.message); }
      finally { loadingModels = false; }
    }
  } catch (e) {
    notice(e.message);
  } finally {
    polling = false;
  }
}

async function login(plan) {
  const target = window.open('about:blank', 'chatgpt-personal-sign-in');
  try {
    const data = await api('/api/account/login?plan=' + plan, { method: 'POST' });
    modelLoadAttempted = false;
    notice('');
    if (target) target.location.href = data.url;
    else {
      const a = element('a', 'Mở trang đăng nhập ChatGPT');
      a.href = data.url; a.target = '_blank'; a.rel = 'noopener noreferrer';
      notice('Trình duyệt chưa mở trang đăng nhập. ');
      $('notice').append(a);
    }
  } catch (e) { if (target) target.close(); notice(e.message); }
}

$('login').onclick = () => login(true);
$('grant').onclick = () => login(true);
$('logout').onclick = async () => {
  try {
    const result = await api('/api/account/logout', { method: 'POST' });
    notice(result.revoked ? 'Đã ngắt kết nối.' : 'Đã ngắt trên máy; chưa xác nhận thu hồi phiên từ xa.');
    modelLoadAttempted = false;
    await refresh();
  } catch (e) { notice(e.message); }
};
$('model').onchange = async () => {
  try {
    await api('/api/account/model', { method: 'POST', body: JSON.stringify({ model: $('model').value }) });
    await refresh();
  } catch (e) { notice(e.message); }
};
if ($('close-player')) {
  $('close-player').onclick = () => {
    $('player').pause();
    if (fallbackAbort) fallbackAbort.abort();
    if (fallbackState?.url) URL.revokeObjectURL(fallbackState.url);
    fallbackState = null;
    activePlaybackMeta = null;
    $('player-box').hidden = true;
    playingId = null;
  };
}
if ($('fallback-scrubber')) {
  $('fallback-scrubber').addEventListener('input', e => {
    if (!fallbackState) return;
    fallbackState.ms = Number(e.target.value);
    setSliderFill(e.target);
    if (fallbackScrubTimer) clearTimeout(fallbackScrubTimer);
    fallbackScrubTimer = setTimeout(() => fetchFallbackFrame(fallbackState.frameUrlBase, fallbackState.durationMs, fallbackState.ms), 150);
  });
  $('fallback-scrubber').addEventListener('change', e => {
    if (!fallbackState) return;
    if (fallbackScrubTimer) clearTimeout(fallbackScrubTimer);
    fallbackState.ms = Number(e.target.value);
    setSliderFill(e.target);
    fetchFallbackFrame(fallbackState.frameUrlBase, fallbackState.durationMs, fallbackState.ms);
  });
  for (const btn of document.querySelectorAll('.fallback-nudge')) {
    btn.onclick = () => {
      if (!fallbackState) return;
      const next = Math.max(0, Math.min(Math.max(0, fallbackState.durationMs - 1), fallbackState.ms + Number(btn.dataset.delta)));
      fallbackState.ms = next;
      $('fallback-scrubber').value = String(next);
      setSliderFill($('fallback-scrubber'));
      fetchFallbackFrame(fallbackState.frameUrlBase, fallbackState.durationMs, next);
    };
  }
}

function updateControls() {
  if (!current) return;
  const provider = $('provider').value;
  const longOcr = provider === 'long-ocr';
  const gemini = longOcr || provider === 'gemini';
  const locked = current.busy || uploading;

  $('gemini-options').hidden = !gemini;
  $('fallback-option').hidden = !gemini || longOcr;
  const showChatGpt = provider === 'chatgpt' || (provider === 'gemini' && $('fallback').checked);
  if ($('chatgpt-account')) $('chatgpt-account').hidden = !showChatGpt;
  if ($('chatgpt-model-label')) $('chatgpt-model-label').hidden = !showChatGpt;

  const keyStatus = $('gemini-key-status');
  const v = current.gemini_vault;
  const configuredCount = (v?.slots || []).filter(s => s.configured).length;
  if (keyStatus) {
    if (!current.gemini_ready) {
      keyStatus.textContent = 'Chưa nhập khóa Gemini.';
      keyStatus.className = 'key-status warn';
    } else if (current.gemini_verified) {
      const driveSuffix = current.drive?.connected && v?.sync_drive ? ` · Đã nhớ trên Drive (${current.drive.account_email})` : ' · Đã nhớ cục bộ (DPAPI)';
      keyStatus.textContent = `✓ Đã xác thực Google (${configuredCount} khóa)${driveSuffix}`;
      keyStatus.className = 'key-status ok';
    } else {
      keyStatus.textContent = `Đã lưu ${configuredCount} khóa (DPAPI) · Chưa xác thực trực tuyến với Google.`;
      keyStatus.className = 'key-status ok';
    }
  }

  for (const id of ['provider', 'gemini-model', 'gemini-key', 'set-key', 'fallback', 'glossary', 'scene-notes']) {
    $(id).disabled = locked;
  }

  const modelValue = $('gemini-model').value.trim();
  const modelValid = /^gemini-[a-z0-9.-]{1,90}$/.test(modelValue);
  let reason = '';
  if (locked) reason = uploading ? 'Đang đưa phim vào dự án…' : 'Đang có phim đang xử lý.';
  else if (!current.media_ready) reason = 'Chưa tìm thấy FFmpeg/ffprobe trên máy.';
  else if (gemini && !current.gemini_ready) reason = 'Dán khóa Gemini ở trên rồi bấm "Lưu & thử".';
  else if (gemini && !modelValue) reason = 'Nhập mã model Gemini (ví dụ: gemini-3.5-flash-lite).';
  else if (gemini && !modelValid) reason = 'Mã model Gemini cần bắt đầu bằng "gemini-".';
  else if (provider === 'gemini' && $('fallback').checked && !current.account.plan_enabled) reason = 'Bật tự chuyển ChatGPT cần đăng nhập và cấp quyền gói ChatGPT.';
  else if (!gemini && (!current.account.plan_enabled || !current.account.model)) reason = 'Cần kết nối ChatGPT và chọn model.';
  else if (!selectedFiles.length) reason = 'Chọn một tệp video ở khung phía trên để tiếp tục.';
  else if (longOcr && selectedFiles.length !== 1) reason = 'Chế độ Video dài OCR chỉ nhận 1 phim mỗi lần.';
  else if (longOcr && $('source').value !== 'zh') reason = 'Chế độ Video dài OCR hiện chỉ hỗ trợ ngôn ngữ nguồn Tiếng Trung.';

  $('file').disabled = locked || !current.media_ready;
  $('translate').disabled = Boolean(reason);
  $('translate').textContent = longOcr ? 'Đưa video vào để chọn vùng chữ' : 'Dịch video';
  if ($('translate-reason')) $('translate-reason').textContent = reason;
  $('drop').classList.toggle('disabled', $('file').disabled);
  $('scene-notes').disabled = locked || selectedFiles.length > 1;
}

function showSelection() {
  const box = $('selection');
  box.replaceChildren();
  if (selectedFiles.length === 1) box.append(element('p', 'Đã chọn: ' + selectedFiles[0].name));
  if (selectedFiles.length > 1) {
    box.append(element('strong', 'Thứ tự tập'));
    const list = element('ol');
    selectedFiles.forEach((file, i) => {
      const li = element('li', file.name);
      for (const [label, delta] of [['Lên', -1], ['Xuống', 1]]) {
        const button = element('button', label, 'pill-outline small');
        button.type = 'button';
        button.disabled = uploading || i + delta < 0 || i + delta >= selectedFiles.length;
        button.onclick = () => {
          [selectedFiles[i], selectedFiles[i + delta]] = [selectedFiles[i + delta], selectedFiles[i]];
          showSelection();
        };
        li.append(button);
      }
      list.append(li);
    });
    box.append(list);
  }
  updateControls();
}

function selectFiles(files) {
  if ($('file').disabled) return;
  selectedFiles.splice(0, selectedFiles.length, ...files);
  showSelection();
}

async function sendFile(file, query, multiple) {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open('POST', '/api/films?' + query);
    if (token) xhr.setRequestHeader('Authorization', 'Bearer ' + token);
    xhr.setRequestHeader('X-Video-Name', encodeURIComponent(file.name));
    xhr.setRequestHeader('X-Film-Glossary', encodeURIComponent($('glossary').value));
    if (!multiple) xhr.setRequestHeader('X-Scene-Notes', encodeURIComponent($('scene-notes').value));
    xhr.setRequestHeader('Content-Type', 'application/octet-stream');
    xhr.responseType = 'json';
    xhr.upload.onprogress = e => {
      if (e.lengthComputable) $('upload-progress').value = e.loaded / e.total * 100;
    };
    xhr.onload = () => xhr.status >= 200 && xhr.status < 300
      ? resolve(xhr.response)
      : reject(Error(xhr.response?.error || 'Chưa nhận được phim.'));
    xhr.onerror = () => reject(Error('Mất kết nối khi nhận phim. Các tập đã nhận có trong danh sách.'));
    xhr.send(file);
  });
}

$('translate').onclick = async () => {
  if ($('translate').disabled) return;
  const files = selectedFiles.slice(), multiple = files.length > 1, series = multiple ? crypto.randomUUID() : '';
  const longOcr = $('provider').value === 'long-ocr';
  const query = new URLSearchParams({
    source: $('source').value,
    provider: longOcr ? 'gemini' : $('provider').value,
    long_ocr: String(longOcr),
    auto_switch: String($('provider').value === 'gemini' && $('fallback').checked),
    gemini_model: $('gemini-model').value.trim(),
    enqueue: String(multiple),
    series,
  });
  uploading = true;
  showSelection();
  notice('');
  $('upload-status').hidden = false;
  try {
    let first;
    for (const file of files) {
      const jobs = await sendFile(file, query, multiple);
      if (multiple && !first) first = jobs.find(j => j.series === series)?.id;
      selectedFiles.shift();
    }
    if (multiple) await api('/api/films/' + first + '/resume', { method: 'POST' });
  } catch (e) {
    notice(e.message);
  } finally {
    uploading = false;
    $('file').value = '';
    $('upload-status').hidden = true;
    showSelection();
    await refresh();
  }
};

$('source').onchange = updateControls;
$('provider').onchange = updateControls;
$('fallback').onchange = updateControls;
$('gemini-model').oninput = () => { $('gemini-model').dataset.touched = '1'; updateControls(); };

$('set-key').onclick = async () => {
  const btn = $('set-key');
  const keyStatus = $('gemini-key-status');
  btn.disabled = true;
  if (keyStatus) {
    keyStatus.textContent = 'Đang lưu và kiểm thử khóa Gemini với Google…';
    keyStatus.className = 'key-status';
  }
  try {
    const res = await api('/api/gemini', {
      method: 'POST',
      body: JSON.stringify({
        key: $('gemini-key').value,
        slot: 1,
        model: $('gemini-model').value.trim(),
        mode: $('gemini-key-mode')?.value || 'PRIMARY_ONLY',
        sync_drive: Boolean($('gemini-sync-drive')?.checked),
        verify: true,
      }),
    });
    $('gemini-key').value = '';
    await refresh();
    notice(res.message || (res.verified ? 'Kiểm thử thành công!' : 'Đã lưu khóa Gemini.'));
  } catch (e) {
    notice(e.message);
  } finally {
    btn.disabled = false;
  }
};

if ($('save-multi-keys')) {
  $('save-multi-keys').onclick = async () => {
    const slots = {};
    const k2 = $('gemini-key-2').value.trim();
    const k3 = $('gemini-key-3').value.trim();
    if (k2) slots['2'] = k2;
    if (k3) slots['3'] = k3;
    try {
      const res = await api('/api/gemini', {
        method: 'POST',
        body: JSON.stringify({
          ...(Object.keys(slots).length ? { slots } : {}),
          mode: $('gemini-key-mode').value,
          model: $('gemini-model').value.trim(),
          sync_drive: Boolean($('gemini-sync-drive').checked),
          verify: true,
        }),
      });
      $('gemini-key-2').value = '';
      $('gemini-key-3').value = '';
      await refresh();
      notice(res.message || 'Đã lưu cấu hình đa khóa Gemini.');
    } catch (e) { notice(e.message); }
  };
}
if ($('clear-keys')) {
  $('clear-keys').onclick = async () => {
    if (!confirm('Xóa toàn bộ khóa Gemini đã lưu cục bộ trên máy này?')) return;
    try {
      await api('/api/gemini/clear', { method: 'POST' });
      notice('Đã xóa khóa Gemini đã lưu cục bộ.');
      await refresh();
    } catch (e) { notice(e.message); }
  };
}

$('file').onchange = e => selectFiles(e.target.files);
$('close-app').onclick = async () => {
  try {
    await api('/api/close', { method: 'POST' });
    notice('Đã yêu cầu thoát app và lưu tiến độ. Bạn có thể đóng cửa sổ này.');
    clearInterval(pollTimer);
    $('file').disabled = true;
    $('login').disabled = true;
  } catch (e) { notice(e.message); }
};

for (const event of ['dragover', 'dragleave', 'drop']) {
  $('drop').addEventListener(event, e => {
    e.preventDefault();
    $('drop').classList.toggle('drag', event === 'dragover');
    if (event === 'drop') selectFiles(e.dataTransfer.files);
  });
}

let pollTimer;
async function initialize() {
  try {
    updateCloseHint();
    if (token) {
      await api('/api/session', { method: 'POST' });
      token = '';
      history.replaceState(null, '', location.pathname);
    }
    await refresh();
    pollTimer = setInterval(refresh, 2200);
  } catch (e) {
    notice(e.message);
  }
}
initialize();
