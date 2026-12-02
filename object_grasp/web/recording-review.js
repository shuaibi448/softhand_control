'use strict';
(() => {
  const get = id => document.getElementById(id);
  const roles = {palm: '手心', elbow: '手肘'};
  const inspectionRoles = {...roles, single: '单路（未分角色）'};
  const sources = {camera: '相机实拍', video: '导入录像'};
  const predictionOutcomes = {
    correct: '正确匹配', false_match: '误合并（不同实物中）', false_split: '误拆分（同一实物中）',
    no_decision: '算法未判断', insufficient: '人工无法判断', unlabelled: '未核验', needs_review: '待核对',
  };
  const reviewReasons = {
    selection_changed: '比较目标已改圈，请重新核对当前两路目标',
    human_selection_missing: '缺少人工结论对应的两路选区，请圈选并核对',
    prediction_selection_missing: '预测文件缺少两路选区证据',
    prediction_selection_mismatch: '预测选区与当前选区不一致，请重新生成或载入对应预测',
  };
  const markerReasons = {
    no_selection: '未圈选目标', unclear_target: '目标归属不清', invalid_region: '选区超出原图',
    no_marker: '选区内未读到标记', multiple_markers: '有多个可能标记',
    boundary_marker: '标记压在选区边界，归属不清', duplicate_id: '画面中同一 ID 重复',
    one_marker: '选区内唯一完整标记',
  };
  const views = {};
  const roleSelect = get('reviewRole'), fieldSelect = get('reviewField');
  const identitySelect = get('reviewIdentity');
  const fixedSetup = get('reviewFixedSetup'), fixedPoint = get('reviewFixedPoint');
  const fixedInputs = ['X', 'Y', 'Z'].map(axis => get('reviewFixed' + axis));
  let current = null, inspection = null, busy = false, axisStart = null, fromTrial = false;
  let markerPick = null;
  let unmatchedPreview = null;
  const degrees = n => n == null ? '—' : `${Number(n.toFixed(3))}°`;

  function status(message, error = false) {
    get('reviewStatus').textContent = message;
    get('reviewStatus').dataset.error = String(error);
  }

  async function request(action, args = {}) {
    if (!state?.token) throw Error('工作台仍在连接，请稍后重试。');
    const response = await fetch('/api/recording-review', {
      method: 'POST',
      headers: {'Content-Type': 'application/json', 'X-Workbench-Token': state.token},
      body: JSON.stringify({action, id: current?.id, ...args}),
    });
    const body = await response.json();
    if (!response.ok || !body.ok) throw Error(body.error || '操作失败，请重试。');
    if ('review' in body) render(body.review);
    if ('result' in body) renderReport(body.result);
    return body;
  }

  function controls() {
    get('reviewPage').querySelectorAll('button, input, select').forEach(el => { el.disabled = busy; });
    get('reviewPrevious').disabled = busy || current?.index === 0;
    get('reviewNext').disabled = busy || current?.index === current?.total - 1;
    get('reviewFixedClear').disabled = busy || !current?.fixed_frame;
    get('reviewClearPredictions').disabled = busy || !current?.prediction_path;
    for (const [role, view] of Object.entries(views)) {
      view.cancelAxis.disabled = busy || current?.role !== role || !axisStart;
      view.clearAxis.disabled = busy || current?.frames[role].axis_deg == null;
    }
  }

  async function run(message, operation) {
    if (busy) return;
    busy = true;
    controls();
    status(message);
    try {
      status(await operation() || '');
    } catch (error) {
      status(error instanceof TypeError ? '无法连接本机工作台，请重试。' : error.message, true);
      get('reviewStatus').scrollIntoView({block: 'nearest'});
    } finally {
      busy = false;
      controls();
    }
  }

  function imageRect(img) {
    if (!img.complete || !img.naturalWidth) return null;
    const rect = img.getBoundingClientRect();
    const scale = Math.min(rect.width / img.naturalWidth, rect.height / img.naturalHeight);
    if (!scale) return null;
    const width = img.naturalWidth * scale, height = img.naturalHeight * scale;
    return {left: rect.left + (rect.width - width) / 2, top: rect.top + (rect.height - height) / 2, width, height};
  }

  function pointFor(frame, field) {
    return field === 'target' ? frame.target_px : frame.fingertips_px[field];
  }

  function drawMarker(role) {
    const {img, marker, stage, axisLine, aruco} = views[role];
    const rect = imageRect(img);
    const isAxis = current?.field === 'axis';
    const point = isAxis ? (current.role === role ? axisStart : null) :
      current ? pointFor(current.frames[role], current.field) : undefined;
    const endpoints = isAxis ? current.frames[role].axis_points_px : undefined;
    const showLine = rect && current?.frames[role].axis_deg != null &&
      Array.isArray(endpoints) && endpoints.length === 2 &&
      endpoints.every(point => Array.isArray(point) && point.length === 2);
    axisLine.toggleAttribute('hidden', !showLine);
    marker.hidden = !rect || markerPick?.role === role || !Array.isArray(point);
    aruco.toggleAttribute('hidden', !rect);
    if (!rect) return;
    const bounds = stage.getBoundingClientRect();
    const left = rect.left - bounds.left, top = rect.top - bounds.top;
    drawMarkerEvidence(role, aruco, img, {left, top, width: rect.width, height: rect.height});
    if (showLine) {
      Object.assign(axisLine.style, {left: `${left}px`, top: `${top}px`,
        width: `${rect.width}px`, height: `${rect.height}px`});
      axisLine.setAttribute('viewBox', `0 0 ${img.naturalWidth} ${img.naturalHeight}`);
      const line = axisLine.firstElementChild;
      for (const [index, [x, y]] of endpoints.entries()) {
        line.setAttribute(`x${index + 1}`, x + .5);
        line.setAttribute(`y${index + 1}`, y + .5);
      }
    }
    if (!marker.hidden) {
      marker.style.left = `${left + (point[0] + .5) * rect.width / img.naturalWidth}px`;
      marker.style.top = `${top + (point[1] + .5) * rect.height / img.naturalHeight}px`;
    }
  }

  function drawMarkerEvidence(role, overlay, img, {left, top, width, height}) {
    if (!current) return;
    const frame = current.frames[role];
    const evidence = displayedEvidence(frame, current.prediction_row?.evidence?.[role]);
    const region = frame.marker_selection === undefined ? evidence?.region : frame.marker_selection;
    const box = overlay.querySelector('rect');
    const polygons = overlay.querySelector('g');
    const valid = Array.isArray(region) && region.length === 4 && region.every(Number.isFinite);
    box.style.display = valid ? '' : 'none';
    if (valid) {
      const [x1, y1, x2, y2] = region;
      for (const [key, value] of Object.entries({x: x1, y: y1, width: x2 - x1, height: y2 - y1})) {
        box.setAttribute(key, value);
      }
    }
    const start = overlay.querySelector('circle');
    const point = markerPick?.role === role ? markerPick.point : null;
    start.style.display = point ? '' : 'none';
    if (point) {
      start.setAttribute('cx', point[0]);
      start.setAttribute('cy', point[1]);
    }
    polygons.replaceChildren();
    for (const item of Array.isArray(evidence?.markers) ? evidence.markers : []) {
      if (!Array.isArray(item?.corners) || !item.corners.every(point =>
        Array.isArray(point) && point.length === 2 && point.every(Number.isFinite))) continue;
      const polygon = document.createElementNS(overlay.namespaceURI, 'polygon');
      polygon.setAttribute('points', item.corners.map(point => point.join(',')).join(' '));
      polygon.dataset.relation = item.relation;
      polygons.append(polygon);
    }
    Object.assign(overlay.style, {left: `${left}px`, top: `${top}px`, width: `${width}px`, height: `${height}px`});
    overlay.setAttribute('viewBox', `0 0 ${img.naturalWidth} ${img.naturalHeight}`);
  }

  function saveMarkerTarget(role, region) {
    return run('正在保存预测目标…', async () => {
      const {index, frames} = current;
      await request('marker_target', {index, role, frame: frames[role].number, region});
      markerPick = null;
      render(current);
      return region ? '已保存目标选区。' : '已标记目标归属不清。';
    });
  }

  function chooseMarkerCorner(role, point) {
    if (!markerPick.point) {
      markerPick.point = point;
      render(current);
      return;
    }
    const [x, y] = markerPick.point, [u, v] = point;
    if (x === u || y === v) {
      status('请选择矩形的另一个斜对角。', true);
      return;
    }
    return saveMarkerTarget(role, [Math.min(x, u), Math.min(y, v), Math.max(x, u), Math.max(y, v)]);
  }

  function discardAxisStart() {
    axisStart = null;
    if (current?.field === 'axis') render(current);
  }

  function axisClick(role, point) {
    return run('', async () => {
      if (current.role !== role) await request('position', {index: current.index, role, field: 'axis'});
      if (!axisStart) {
        axisStart = point;
        render(current);
        return '';
      }
      if (axisStart[0] === point[0] && axisStart[1] === point[1]) {
        throw Error('长轴的两点重合，请选择不同的第二点。');
      }
      const axis_points_px = [axisStart, point];
      await request('label', {index: current.index, role, field: 'axis', axis_points_px});
      discardAxisStart();
      return '长轴已保存。';
    });
  }

  function label(role, point) {
    return run('正在保存标注…', async () => {
      const field = current.field;
      const fields = point === undefined ? {} : {[field === 'target' ? 'target_px' : 'point']: point};
      await request('label', {index: current.index, role, field, ...fields});
      return '标注已保存。';
    });
  }

  for (const [role, name] of Object.entries(roles)) {
    const card = document.createElement('div');
    card.className = 'review-role';
    card.tabIndex = -1;
    card.dataset.role = role;
    card.innerHTML = `<h3>${name}</h3><p class="review-frame-info"></p>
      <div class="review-stage"><img alt="${name}原图"><svg class="review-axis-line" aria-hidden="true" hidden><line></line></svg><svg class="review-aruco" aria-hidden="true" hidden><rect/><g></g><circle r="4" fill="#ffe370"/></svg><span class="review-marker" hidden></span></div>
      <div class="review-controls" data-review-point><button>明确无目标</button><button>恢复未标注</button></div>
      <div class="review-controls" data-review-axis hidden><button>取消重画</button><button>清除长轴</button></div>
      <p class="review-label-state"></p>
      <div class="review-controls"><button class="review-marker-select">圈选预测目标</button><button>目标归属不清</button></div>
      <p class="review-aruco-status" aria-live="polite"></p>`;
    get('reviewViews').append(card);
    const img = card.querySelector('img');
    const stage = card.querySelector('.review-stage');
    const [empty, clear, cancelAxis, clearAxis, pickMarker, unclearMarker] = card.querySelectorAll('button');
    views[role] = {card, img, stage, cancelAxis, clearAxis, marker: card.querySelector('.review-marker'),
      axisLine: card.querySelector('.review-axis-line'), aruco: card.querySelector('.review-aruco')};
    pickMarker.onclick = () => {
      markerPick = markerPick?.role === role ? null : {role, point: null};
      render(current);
    };
    unclearMarker.onclick = () => saveMarkerTarget(role, null);
    empty.onclick = () => label(role, null);
    clear.onclick = () => label(role);
    cancelAxis.onclick = () => {
      discardAxisStart();
      controls();
      status('已取消重画。');
    };
    clearAxis.onclick = () => run('正在清除长轴…', async () => {
      await request('label', {index: current.index, role, field: 'axis'});
      discardAxisStart();
      return '长轴已清除。';
    });
    img.onload = () => drawMarker(role);
    img.onerror = () => status(`${name}原图读取失败，请检查原录像能否打开并重新选择会话。`, true);
    new ResizeObserver(() => drawMarker(role)).observe(stage);
    img.onclick = event => {
      if (busy) return;
      const rect = imageRect(img);
      if (!rect) return;
      const x = (event.clientX - rect.left) / rect.width;
      const y = (event.clientY - rect.top) / rect.height;
      if (x < 0 || y < 0 || x >= 1 || y >= 1) return;
      const point = [Math.floor(x * img.naturalWidth), Math.floor(y * img.naturalHeight)];
      if (markerPick) {
        if (markerPick.role === role) chooseMarkerCorner(role, point);
      } else if (current.field === 'axis') axisClick(role, point);
      else label(role, point);
    };
  }

  function render(review) {
    if (current?.id !== review?.id || current?.prediction_path !== review?.prediction_path) {
      closeUnmatchedPreview();
    }
    if (!review || !current || ['id', 'index', 'role', 'field'].some(key => current[key] !== review[key])) {
      axisStart = null;
      markerPick = null;
    }
    current = review;
    get('reviewEditor').hidden = !review;
    get('reviewRecording').textContent = review ? `录像 ${review.recording}` : '';
    if (!review) return;
    renderFixedEditor(review);
    renderDynamicPose(review.dynamic_pose);
    if (!fieldSelect.options.length) {
      for (const [field, name] of Object.entries({target: '目标中心', axis: '目标长轴', ...review.fingers})) {
        fieldSelect.add(new Option(name, field));
      }
    }
    roleSelect.value = review.role;
    fieldSelect.value = review.field;
    const scene = get('reviewScene');
    if (!scene.options.length) scene.replaceChildren(new Option('未标注', ''),
      ...Object.entries(review.scenes).map(([key, title]) => new Option(title, key)));
    scene.value = review.frames[review.role].scene || '';
    if (!identitySelect.options.length) {
      identitySelect.replaceChildren(new Option('未核验', ''),
        ...Object.entries(review.target_identity_options).map(([value, title]) => new Option(title, value)));
    }
    const bothSelected = Object.values(review.frames).every(frame => Array.isArray(frame.target_px));
    for (const option of identitySelect.options) {
      option.disabled = ['same', 'different'].includes(option.value) && !bothSelected;
    }
    identitySelect.value = review.target_identity || '';
    const reason = review.identity_review_reason;
    const reviewing = reason === 'selection_changed' || reason === 'human_selection_missing';
    const history = get('reviewIdentityHistory');
    const records = [...review.identity_history];
    if (reviewing && review.target_identity) records.push({
      decision: review.target_identity, selection: review.identity_selection,
    });
    history.hidden = !records.length;
    history.querySelector('ul').replaceChildren(...records.map(item => {
      const li = document.createElement('li');
      const targets = Object.entries(roles).map(([role, title]) => {
        const box = item.selection?.[role], point = item.target_px?.[role];
        return title + (Array.isArray(box) ? `选区 (${box.join(', ')}) px`
          : box === null ? '目标归属不清' : point ? `中心 (${point.join(', ')}) px` : '无选区记录');
      });
      li.textContent = [review.target_identity_options[item.decision], ...targets].join(' · ');
      return li;
    }));
    get('reviewIdentityState').textContent = reason ? `帧对 ${review.index + 1} 待核对 · ${reviewReasons[reason]}` : '';
    get('reviewIdentityConfirm').hidden = !(reviewing && review.target_identity &&
      Object.values(review.frames).every(frame => frame.marker_selection !== undefined));
    get('reviewPredictionSource').textContent = review.prediction_source
      ? predictionSource(review.prediction_source, review.prediction_details) : '尚未生成或载入预测';
    get('reviewPredictionPath').textContent = review.prediction_path ? `预测文件 ${review.prediction_path}` : '';
    const prediction = review.prediction_row;
    const evidence = prediction?.evidence;
    const usableIds = [evidence?.palm?.marker_id, evidence?.elbow?.marker_id];
    const basis = usableIds.every(id => typeof id === 'number')
      ? ` · 手心 ID ${usableIds[0]}${prediction.decision === 'same' ? ' = ' : ' ≠ '}手肘 ID ${usableIds[1]}` : '';
    const stale = prediction && Object.entries(review.frames).some(([role, frame]) =>
      frame.marker_selection !== undefined && !displayedEvidence(frame, evidence?.[role]));
    get('reviewMarkerDecision').textContent = prediction
      ? `${stale ? '旧预测（未对应当前选区）' : '本帧对预测'} · ${review.target_identity_options[prediction.decision] || '无法判断'}${basis}` : '';
    const target = review.field === 'target';
    const axis = review.field === 'axis';
    const fieldName = target ? '目标中心' : axis ? '目标长轴' : review.fingers[review.field];
    const absent = target ? '明确无目标' : '人工确认不可见';
    get('reviewPair').textContent = `帧对 ${review.index + 1} / ${review.total}`;
    const windowText = review.window_ms == null ? '时间窗未知' : `时间窗 ${review.window_ms} ms`;
    get('reviewDelta').textContent = `收帧时间差 ${review.delta_ms} ms · ${windowText}`;
    get('reviewLabelsPath').textContent = `自动保存标注与位置 · ${review.labels_path}`;
    for (const [role, frame] of Object.entries(review.frames)) {
      const {card, img} = views[role];
      card.dataset.active = String(review.role === role);
      card.querySelector('.review-frame-info').textContent =
        `${sources[frame.source] || '来源未知'} · 原录像第 ${frame.number} 帧 · ${frame.size.join(' × ')}`;
      card.querySelector('[data-review-point]').hidden = axis;
      card.querySelector('[data-review-axis]').hidden = !axis;
      let labelState;
      if (axis) {
        const saved = frame.axis_deg == null ? '未标注' : degrees(frame.axis_deg);
        const next = axisStart && review.role === role ? '请点第二点' :
          frame.axis_deg == null ? '沿长边点两点，无法判断可跳过' : '沿长边点两点重画';
        labelState = `${saved} · ${next}`;
      } else {
        const point = pointFor(frame, review.field);
        card.querySelector('button').textContent = absent;
        labelState = point === undefined ? '未标注' : point === null ? absent : `(${point.join(', ')}) px`;
      }
      card.querySelector('.review-label-state').textContent = `${fieldName} · ${labelState}`;
      renderMarkerState(card, role, frame, displayedEvidence(frame, prediction?.evidence?.[role]));
      if (img.getAttribute('src') !== frame.image) img.src = frame.image;
      drawMarker(role);
    }
  }

  function predictionSource(source, details) {
    const {version, dictionary, opencv_version} = details || {};
    return [`预测来源 ${source}`, version && `版本 ${version}`, dictionary,
      opencv_version && `OpenCV ${opencv_version}`].filter(value => typeof value === 'string' && value).join(' · ');
  }

  function displayedEvidence(frame, evidence) {
    return frame.marker_selection === undefined ||
      JSON.stringify(frame.marker_selection) === JSON.stringify(evidence?.region) ? evidence : null;
  }

  function renderMarkerState(card, role, frame, evidence) {
    const picking = markerPick?.role === role;
    card.querySelector('.review-marker-select').textContent = picking ? '取消圈选' : '圈选预测目标';
    const selected = frame.marker_selection;
    let description = selected === null ? '目标归属不清'
      : Array.isArray(selected) ? `已圈选 (${selected.join(', ')}) px` : '未圈选目标';
    if (evidence && Object.hasOwn(markerReasons, evidence.reason)) {
      description = markerReasons[evidence.reason];
      const markers = Array.isArray(evidence.markers) ? evidence.markers : [];
      const ids = relation => markers.filter(item => item?.relation === relation).map(item => item.id).join(', ');
      if (typeof evidence.marker_id === 'number') description += ` · 采用 ID ${evidence.marker_id}`;
      for (const [relation, label] of [['inside', '框内'], ['boundary', '框边'], ['outside', '框外排除']]) {
        const found = ids(relation);
        if (found) description += ` · ${label} ID ${found}`;
      }
      if (Array.isArray(evidence.region)) description += ` · 预测选区 (${evidence.region.join(', ')}) px`;
    }
    card.querySelector('.review-aruco-status').textContent = picking
      ? (markerPick.point ? '请在本路原图点击矩形的另一角' : '请在本路原图点击矩形的第一角')
      : description;
  }

  function renderFixedEditor(review) {
    const config = review.fixed_frame;
    const setupKey = JSON.stringify([review.id, config]);
    if (fixedSetup.dataset.saved !== setupKey) {
      fixedSetup.dataset.saved = setupKey;
      get('reviewFixedName').value = config?.frame ?? '';
      get('reviewFixedPose').value = config?.pose ?? '';
      get('reviewFixedRole').value = config?.role ?? review.role;
      get('reviewFixedTolerance').value = config?.tolerance_mm ?? '';
    }
    const frame = review.frames[review.role], ref = frame.fixed_reference;
    const canEdit = config?.role === review.role;
    const pointKey = JSON.stringify([review.id, review.role, frame.number, ref]);
    if (fixedPoint.dataset.saved !== pointKey) {
      fixedPoint.dataset.saved = pointKey;
      get('reviewFixedSet').value = ref?.set ?? 'fit';
      fixedInputs.forEach((input, axis) => { input.value = ref?.point_mm?.[axis] ?? ''; });
    }
    fixedPoint.hidden = !canEdit;
    get('reviewFixedDelete').hidden = !ref;
    const switchRole = get('reviewFixedSelectRole');
    switchRole.hidden = !config || canEdit;
    switchRole.textContent = config ? `切换到${roles[config.role]}` : '';
    const location = `${roles[review.role]} · 原录像第 ${frame.number} 帧`;
    const saved = ref ? `已保存${ref.set === 'fit' ? '拟合点' : '独立检查点'}` : '未录入实测点';
    get('reviewFixedLocation').textContent = !config ? '请先保存核验设置。'
      : canEdit || ref ? `${location} · ${saved}` : `${location} · 请切换到所选观测路`;
  }

  const percentage = (n, d) => d ? `${(100 * n / d).toFixed(1)}%` : '—';
  const pixels = n => n == null ? '—' : `${Number(n.toFixed(3))} px`;
  const mmValue = n => Number(n.toPrecision(7));

  function renderFixedReport(fixed) {
    const summary = get('reviewMillimeters'), transform = get('reviewFixedTransform');
    const checks = get('reviewFixedChecks');
    transform.hidden = checks.hidden = !fixed;
    if (!fixed) {
      summary.textContent = '毫米精度待测 · 需要独立尺测真值。';
      return;
    }
    summary.textContent = `${fixed.passed ? '通过' : '超出容差'} · 最大独立误差 ${mmValue(fixed.max_check_error_mm)} mm / 容差 ${fixed.tolerance_mm} mm`;
    const rotation = fixed.rotation.map(row => row.map(value => Number(value.toFixed(6))));
    transform.textContent = `掌部标记系 → ${fixed.frame} · ${fixed.pose} · 旋转矩阵 ${JSON.stringify(rotation)} · 平移 (${fixed.translation_mm.map(mmValue).join(', ')}) mm`;
    checks.replaceChildren(...fixed.points.filter(point => point.set === 'check').map(point => {
      const item = document.createElement('li');
      const jump = document.createElement('button');
      jump.textContent = `${roles[point.role]} · 原录像第 ${point.frame} 帧 · 实测 (${point.reference.join(', ')}) mm · 误差 ${mmValue(point.error_mm)} mm${point.error_mm > fixed.tolerance_mm ? ' · 超出容差' : ''}`;
      if (point.index == null) {
        item.textContent = jump.textContent;
      } else {
        jump.onclick = async () => {
          await position(point.index, point.role, current.field, true);
          get('reviewFixed').open = true;
          get('reviewFixed').scrollIntoView({block: 'nearest'});
        };
        item.append(jump);
      }
      return item;
    }));
  }

  function showIssues(list, issues) {
    list.hidden = !issues.length;
    list.replaceChildren(...issues.map(issue => {
      const item = document.createElement('li');
      item.textContent = issue;
      return item;
    }));
  }

  function renderInspection(result, canBegin = result?.can_annotate) {
    inspection = result;
    get('reviewInspection').hidden = !result;
    if (!result) return;
    get('reviewInspectionPath').textContent = result.path;
    const trial = result.trial_result;
    get('reviewInspectionTrial').hidden = !trial;
    if (trial) {
      get('reviewInspectionTrialId').textContent = `试验 ${trial.id}${trial.test_only ? ' · TEST_ONLY' : ''}`;
      const outcome = {success: '成功', failure: '失败', unknown: '结果未知'}[trial.outcome] ?? '尚无最终判定';
      const dropped = trial.dropped === true ? '发生掉落' :
        trial.dropped === false ? '记录为未掉落' : '掉落情况未记录';
      get('reviewInspectionTrialOutcome').textContent = outcome + ' · ' + dropped;
      get('reviewInspectionTrialNotes').textContent = trial.notes ?? '';
      get('reviewInspectionTrialNotes').hidden = !trial.notes;
    }
    get('reviewReadiness').textContent = result.can_annotate ? '录像可供标注' : '请先处理下列问题，再开始标注';
    get('reviewBeginControls').hidden = !canBegin;
    const decodeStates = {ok: '可解码', failed: '无法解码', partial: '仅部分可解码', missing: '缺少视频'};
    get('reviewInspectionRoles').replaceChildren(...Object.entries(result.roles).map(([role, data]) => {
      const name = inspectionRoles[role];
      const card = document.createElement('section');
      card.className = 'review-summary';
      card.dataset.role = role;
      card.innerHTML = '<h3></h3>';
      card.firstChild.textContent = name;
      const check = data.camera_role_check;
      for (const [label, value] of [
        ['来源类型', sources[data.source] || '未知'],
        ...(role === 'single' ? [] : [['录制开始时的角色核对', check
          ? `设备 ${check.camera} · ${check.checked ? '已人工核对' : '角色待核对'}` : '无核对记录']]),
        ['实际分辨率', data.size?.join(' × ') ?? '未知'],
        ['时间索引帧数', data.index_frames ?? '未知'],
        ['录像解码', decodeStates[data.decode] + (data.decoded_frames == null ? '' : ` · ${data.decoded_frames} 帧`)],
        ['录像记录的标定组', data.calibration_group || '未知'],
        ['标定参数来源', data.has_recorded_profile ? '录像内快照（评分时核对）' :
          data.calibration_group ? '仅有组号，评分需本机审核文件' : '未绑定'],
      ]) {
        const row = document.createElement('div');
        row.className = 'kv';
        row.innerHTML = '<span></span><strong></strong>';
        row.firstChild.textContent = label;
        row.lastChild.textContent = value;
        card.append(row);
      }
      const issues = document.createElement('ul');
      showIssues(issues, data.issues);
      card.append(issues);
      if (result.evidence_id && data.decoded_frames > 0) {
        const preview = document.createElement('details');
        preview.className = 'trial-raw-preview';
        const summary = document.createElement('summary');
        summary.textContent = '浏览原录像帧';
        const controls = document.createElement('div');
        controls.className = 'review-controls';
        const selector = document.createElement('label'), slider = document.createElement('input');
        const frame = document.createElement('span');
        slider.type = 'range';
        slider.min = '0';
        slider.max = String(data.decoded_frames - 1);
        slider.value = '0';
        selector.append(frame, slider);
        controls.append(selector);
        const stage = document.createElement('div'), image = document.createElement('img');
        stage.className = 'review-stage';
        stage.append(image);
        const warning = document.createElement('p');
        warning.setAttribute('role', 'status');
        image.onerror = () => { warning.textContent = '该帧无法定位或解码，请检查原视频。'; };
        image.onload = () => { warning.textContent = ''; };
        const showFrame = () => {
          frame.textContent = `原录像第 ${slider.value} 帧`;
          image.alt = name + frame.textContent;
          image.src = '/api/recording-review/image?' + new URLSearchParams({
            mode: 'evidence', id: result.evidence_id, role, index: slider.value,
          });
        };
        slider.addEventListener('input', showFrame);
        preview.addEventListener('toggle', () => { if (preview.open && !image.hasAttribute('src')) showFrame(); });
        preview.append(summary, controls, stage, warning);
        card.append(preview);
      }
      return card;
    }));
    const timing = result.window_ms == null ? '时间窗未知' : `时间窗 ≤ ${result.window_ms} ms`;
    const covered = result.within_window == null ? '未知' : result.within_window;
    const rate = result.within_window == null || !result.pairs ? '' : ` (${percentage(covered, result.pairs)})`;
    get('reviewInspectionTiming').textContent =
      `整段时间索引 · 共 ${result.pairs} 对 · ${timing} · 窗内 ${covered} / ${result.pairs}${rate}。按每个手肘帧匹配收帧时间最近的手心帧。`;
    showIssues(get('reviewInspectionIssues'), result.issues);
  }

  function renderReport(result) {
    if (!result?.identity_predictions?.coverage) closeUnmatchedPreview();
    get('reviewReport').hidden = !result;
    if (!result) return;
    const sceneTable = document.createElement('table'), header = sceneTable.createTHead().insertRow();
    for (const title of ['角色','场景','抽样帧对数','漏检 / 可见','多候选 / 可见','误报 / 不可见','目标未标注']) {
      const cell = document.createElement('th'); cell.textContent = title; header.append(cell);
    }
    const rows = sceneTable.createTBody();
    for (const g of result.scenes) {
      const row = rows.insertRow();
      for (const value of [roles[g.role], current.scenes[g.scene] || '未标注', g.samples,
        g.misses+' / '+g.visible, g.multiple_visible+' / '+g.visible,
        g.false_positive+' / '+g.invisible, g.unlabelled]) row.insertCell().textContent = value;
    }
    get('reviewScenes').replaceChildren(sceneTable);
    renderIdentityReport(result.target_identity);
    renderPredictionReport(result.identity_predictions);
    get('reviewCoverage').textContent = `配对时间窗 ≤ ${result.window_ms} ms · ${result.within_window} / ${result.pairs} (${percentage(result.within_window, result.pairs)})`;
    get('reviewMetrics').replaceChildren(...Object.entries(roles).map(([role, name]) => {
      const m = result.metrics[role], error = m.errors.target_px, measured = error?.measured ?? 0;
      const axis = m.errors.axis_deg;
      const candidates = m.target_candidates;
      const counts = row => row.map(n => `<td>${n}</td>`).join('');
      const summary = document.createElement('div');
      summary.className = 'review-summary';
      summary.innerHTML = `<h3>${name}</h3>
        <table class="review-candidate-table" aria-label="${name}目标候选分布">
          <thead><tr><th scope="col">人工标注</th><th scope="col">0 个候选</th><th scope="col">1 个候选</th><th scope="col">多个候选</th></tr></thead>
          <tbody><tr><th scope="row">目标可见</th>${counts(candidates.visible)}</tr>
            <tr><th scope="row">目标不可见</th>${counts(candidates.invisible)}</tr></tbody>
        </table>
        <div class="kv"><span>目标未标注</span><strong>${candidates.unlabelled}</strong></div>
        <div class="kv"><span>目标已标注 / 抽样</span><strong>${m.labelled} / ${result.pairs}</strong></div>
        <div class="kv"><span>漏检 / 误报（历史口径）</span><strong>${m.misses} / ${m.false_positive}</strong></div>
        <p class="review-label-state">漏检指可见但未得到唯一中心，误报按不可见却得到唯一中心计。</p>
        <div class="kv"><span>可测 / 有目标样本</span><strong>${measured} / ${m.visible} (${percentage(measured, m.visible)})</strong></div>
        <div class="kv"><span>像素误差 · 平均 / 最大</span><strong>${pixels(error?.mean)} / ${pixels(error?.maximum)}</strong></div>
        <div class="kv"><span>长轴 · 测出 / 人工已标</span><strong>${axis?.measured ?? 0} / ${axis?.labelled ?? 0}</strong></div>
        <div class="kv"><span>角误差 · 平均 / 最大</span><strong>${degrees(axis?.mean)} / ${degrees(axis?.maximum)}</strong></div>`;
      if (m.fingertips) {
        const heading = document.createElement('h3');
        heading.textContent = '指尖 · 测出 / 人工可见 · 平均 / 最大误差';
        heading.className = 'review-fingertip-heading';
        summary.append(heading);
        const issues = new Map();
        for (const [finger, name] of Object.entries(current.fingers)) {
          const tip = m.fingertips[finger];
          const line = document.createElement('div');
          line.className = 'kv';
          line.innerHTML = '<span></span><strong></strong>';
          line.firstElementChild.textContent = name;
          line.lastElementChild.textContent = `${tip.measured} / ${tip.visible} (${percentage(tip.measured, tip.visible)}) · ${pixels(tip.mean)} / ${pixels(tip.maximum)}`;
          summary.append(line);
          if (tip.configuration_issue) {
            const names = issues.get(tip.configuration_issue) || [];
            issues.set(tip.configuration_issue, [...names, name]);
          }
        }
        for (const [issue, names] of issues) {
          const detail = document.createElement('p');
          detail.className = 'review-label-state';
          detail.textContent = `${names.join('、')} · ${issue}`;
          summary.append(detail);
        }
      }
      return summary;
    }));
    renderFixedReport(result.fixed_frame);
    const list = get('reviewFailureList');
    list.replaceChildren(...result.failures.map(item => {
      const button = document.createElement('button');
      const pair = `帧对 ${item.index + 1}`;
      const fieldName = item.finger ? ` ${current.fingers[item.finger]}` : item.field === 'axis' ? ' 长轴' : '';
      const detail = item.detail ? ` · ${item.detail}` : '';
      button.textContent = item.role
        ? `${roles[item.role]}${fieldName} ${item.reason} · ${pair} / 原录像第 ${item.frame} 帧${detail}`
        : `${item.reason} · ${pair} / ${item.delta_ms} ms`;
      button.onclick = () => position(item.index, item.role || current.role,
        item.field || item.finger || (item.role ? 'target' : current.field), true);
      return button;
    }));
    if (!list.childElementCount) list.textContent = '本次评分没有失败记录。';
    get('reviewReportPath').textContent = result.path;
  }

  function renderIdentityReport({counts, rows}) {
    const options = current.target_identity_options;
    const pending = counts.needs_review ? {needs_review: '待核对'} : {};
    get('reviewIdentityCounts').textContent = Object.entries({...options, unlabelled: '未核验', ...pending})
      .map(([key, title]) => `${title} ${counts[key]}`).join(' · ');
    renderIdentityRows('reviewIdentityRows', ['人工结论'], rows, item => [
      item.reason ? `旧结论 ${options[item.decision]} · 待核对` : options[item.decision],
    ]);
  }

  function renderPredictionReport(report) {
    get('reviewPredictionReport').hidden = !report;
    if (!report) return;
    const coverage = report.coverage;
    get('reviewPredictionCoverage').hidden = !coverage;
    if (coverage) {
      const {evaluation_pairs, prediction_rows, matched_pairs, missing_pairs,
        matched_abstentions, unmatched_predictions} = coverage;
      get('reviewPredictionCoverageCounts').textContent = [
        `待评帧对 ${evaluation_pairs}`, `预测行 ${prediction_rows}`, `命中 ${matched_pairs}`,
        `缺预测 ${missing_pairs}`, `命中中显式弃权 ${matched_abstentions}`, `未匹配预测 ${unmatched_predictions.length}`,
      ].join(' · ');
      get('reviewPredictionCoverageHint').hidden = !evaluation_pairs || !prediction_rows || matched_pairs > 0;
      const unmatched = get('reviewUnmatchedPredictions');
      unmatched.hidden = !unmatched_predictions.length;
      unmatched.replaceChildren(...unmatched_predictions.map(({palm_frame, elbow_frame}) => {
        const item = document.createElement('li');
        const button = document.createElement('button');
        button.type = 'button';
        button.textContent = `回看手心原帧 ${palm_frame} · 手肘原帧 ${elbow_frame}`;
        button.onclick = () => showUnmatchedPreview(button, {palm: palm_frame, elbow: elbow_frame});
        item.append(button);
        return item;
      }));
    }
    const options = current.target_identity_options;
    const counts = Object.entries(predictionOutcomes).filter(([key]) => report.metrics[key]).map(([key, title]) => {
      const {count, total} = report.metrics[key];
      return title + ' ' + count + ' / ' + total;
    });
    get('reviewPredictionCounts').textContent = [predictionSource(report.source, report), ...counts].join(' · ');
    renderIdentityRows('reviewPredictionRows', ['评测结果', '人工结论', '算法结论'], report.rows, item => [
      item.reason ? `待核对 · ${reviewReasons[item.reason]}` : predictionOutcomes[item.outcome],
      options[item.truth] || '未核验',
      options[item.prediction] || (item.prediction_present ? '算法未判断' : '缺预测'),
    ]);
  }

  function closeUnmatchedPreview() {
    if (!unmatchedPreview) return;
    unmatchedPreview.controller.abort();
    for (const url of unmatchedPreview.urls) URL.revokeObjectURL(url);
    unmatchedPreview = null;
    get('reviewUnmatchedImages').replaceChildren();
    get('reviewUnmatchedPreview').hidden = true;
  }

  async function loadUnmatchedImage(preview, id, role, number, image, message) {
    try {
      const query = new URLSearchParams({mode: 'original', id, role, index: number});
      const response = await fetch('/api/recording-review/image?' + query, {signal: preview.controller.signal});
      if (!response.ok) throw Error((await response.json()).error);
      const png = await response.blob();
      if (unmatchedPreview !== preview) return;
      const url = URL.createObjectURL(png);
      preview.urls.push(url);
      image.src = url;
      image.hidden = false;
      message.textContent = '';
    } catch (error) {
      if (unmatchedPreview === preview) {
        message.textContent = error instanceof TypeError ? '无法连接本机工作台，请重试。' : error.message;
      }
    }
  }

  function showUnmatchedPreview(button, frames) {
    closeUnmatchedPreview();
    const preview = {controller: new AbortController(), urls: [], button};
    unmatchedPreview = preview;
    const id = current.id;
    const cards = Object.entries(frames).map(([role, number]) => {
      const card = document.createElement('div');
      card.className = 'review-role';
      const title = document.createElement('h4');
      title.textContent = `${roles[role]}原录像第 ${number} 帧`;
      const image = document.createElement('img');
      image.alt = title.textContent;
      image.style.cssText = 'display:block;max-width:100%;max-height:44dvh;margin:auto';
      image.hidden = true;
      const message = document.createElement('p');
      message.setAttribute('role', 'status');
      message.textContent = '正在读取原帧…';
      image.onerror = () => { message.textContent = '原帧图片无法显示。'; };
      card.append(title, image, message);
      loadUnmatchedImage(preview, id, role, number, image, message);
      return card;
    });
    get('reviewUnmatchedImages').replaceChildren(...cards);
    get('reviewUnmatchedPreview').hidden = false;
    get('reviewCloseUnmatchedPreview').focus();
  }

  get('reviewCloseUnmatchedPreview').onclick = () => {
    const button = unmatchedPreview?.button;
    closeUnmatchedPreview();
    button?.focus();
  };

  function renderIdentityRows(id, titles, rows, describe) {
    const container = get(id);
    container.replaceChildren();
    if (!rows.length) return;
    const table = document.createElement('table');
    const header = table.createTHead().insertRow();
    for (const title of [...titles, '手心原录像帧号', '手肘原录像帧号', '双路回看']) {
      const cell = document.createElement('th');
      cell.scope = 'col';
      cell.textContent = title;
      header.append(cell);
    }
    const body = table.createTBody();
    for (const item of rows) {
      const row = body.insertRow();
      for (const value of [...describe(item), item.palm_frame, item.elbow_frame]) {
        row.insertCell().textContent = value;
      }
      const button = document.createElement('button');
      button.textContent = `回看帧对 ${item.index + 1}`;
      button.onclick = () => position(item.index, current.role, 'target', true);
      row.insertCell().append(button);
    }
    container.append(table);
  }

  function renderDynamicPose(data) {
    const box = get('reviewPoseResult');
    const lines = [];
    const xyz = point => point?.map(value => Number(value.toFixed(6))).join(', ');
    if (!data) {
      lines.push('尚未载入动态坐标数据。');
    } else {
      lines.push(`来源 ${data.source} · ${roles[data.role]}原录像第 ${data.frame} 帧 · 录像收帧 ${data.received_s} s`);
      lines.push(`坐标系 ${data.from_frame || '未知'} → ${data.tool_frame || '未知'} → ${data.to_frame || '未知'}`);
      if (data.query_s != null) {
        lines.push(`臂时钟 ${data.pose_clock} · 对时后 ${data.query_s} s · 偏移 ${data.offset_s} s`);
      }
      if (data.pose) {
        const delta = Number(data.delta_ms.toFixed(6));
        lines.push(`臂位姿样本 #${data.pose_index} · ${data.pose_time_s} s · 时间差（位姿减观测） ${delta} ms · 允许 ±${data.max_delta_ms} ms`);
        lines.push(`位姿旋转 ${JSON.stringify(data.pose.rotation ?? null)} · 平移 ${JSON.stringify(data.pose.translation ?? null)} ${data.pose.unit || '单位未知'}`);
      }
      if (data.reason) {
        lines.push('无法计算 · ' + data.reason);
      } else {
        lines.push(`相机观测 (${xyz(data.observation.point)}) ${data.observation.unit} · 安装平移 (${xyz(data.mount.translation)}) ${data.mount.unit}`);
        lines.push(`工具坐标 (${xyz(data.in_tool_mm)}) ${data.unit} · 基座坐标 (${xyz(data.in_base_mm)}) ${data.unit}`);
      }
    }
    box.replaceChildren(...lines.map(line => {
      const item = document.createElement('li');
      item.textContent = line;
      return item;
    }));
  }

  function position(index, role = current.role, field = current.field, jump = false) {
    return run('正在读取帧对…', async () => {
      await request('position', {index, role, field});
      if (jump) {
        views[role].card.focus({preventScroll: true});
        get('reviewEditor').scrollIntoView({block: 'start'});
      }
    });
  }

  function choose(action) {
    return run('请选择文件…', async () => {
      const picker = window.pywebview?.api?.choose_recording_review_file;
      if (!picker) throw Error('请双击「抓取工作台.bat」打开桌面窗口后选择文件。');
      const selected = await picker(action);
      if (!selected) return '';
      if (action === 'prepare') {
        return inspect(selected);
      }
      if (action === 'predictions' || action === 'dynamic_pose') {
        await request(action, {path: selected});
        return action === 'predictions' ? '已载入独立预测。' : '已载入动态坐标数据。';
      }
      status('正在载入已有标签…');
      await request('import', {path: selected});
      renderInspection(null);
      return '已载入标签副本，可以继续标注。';
    });
  }

  async function inspect(path) {
    status('正在读取整段时间索引并逐帧解码，请等待…');
    render(null);
    renderReport(null);
    renderInspection(null);
    const body = await request('inspect', {path});
    renderInspection(body.inspection);
    return '采后检查完成。';
  }

  function showPage(trial) {
    discardAxisStart();
    fromTrial = trial;
    get('reviewBack').textContent = trial ? '返回试验详情' : '返回调试中心';
    get('debugMenu').hidden = true;
    get('trialReviewPage').hidden = true;
    get('reviewPage').hidden = false;
  }

  get('reviewBack').onclick = () => {
    closeUnmatchedPreview();
    get('reviewPage').hidden = true;
    get(fromTrial ? 'trialReviewPage' : 'debugMenu').hidden = false;
  };
  window.openTrialRecording = path => {
    if (busy) return;
    showPage(true);
    get('reviewBack').scrollIntoView({block: 'nearest'});
    return run('', () => inspect(path));
  };
  get('reviewEnter').onclick = () => {
    showPage(false);
    run('正在查找上次的标注…', async () => {
      const body = await request('resume');
      renderInspection(null);
      return body.review ? '已恢复上次保存的帧对与标注。' : '';
    });
  };
  get('reviewChoose').onclick = () => choose('prepare');
  get('reviewBegin').onclick = () => {
    const count = get('reviewCount');
    if (!inspection?.can_annotate || !count.reportValidity()) return;
    return run('正在生成待标注帧对…', async () => {
      await request('prepare', {path: inspection.path, count: count.valueAsNumber});
      get('reviewBeginControls').hidden = true;
      get('reviewEditor').scrollIntoView({block: 'start'});
      return '抽样完成，可以点击任一路原图标注。';
    });
  };
  get('reviewImport').onclick = () => choose('import');
  get('reviewPredictions').onclick = () => choose('predictions');
  get('reviewClearPredictions').onclick = () => run('正在解除当前预测…', async () => {
    await request('clear_predictions');
    return '已解除当前预测，可以仅用标签评分。';
  });
  get('reviewGeneratePredictions').onclick = () => run('正在解码原帧并生成 ArUco 预测…', async () => {
    markerPick = null;
    await request('generate_predictions');
    return '已生成独立预测，可以运行评分。';
  });
  get('reviewPoseImport').onclick = () => choose('dynamic_pose');
  roleSelect.onchange = () => {
    const role = roleSelect.value;
    roleSelect.value = current.role;
    return position(current.index, role);
  };
  get('reviewScene').onchange = () => {
    const select = get('reviewScene'), scene = select.value || null;
    select.value = current.frames[current.role].scene || '';
    return run('正在保存场景…', async () => {
      await request('scene', {index: current.index, role: current.role, scene});
      return '本路画面场景已保存。';
    });
  };
  function saveIdentity(decision) {
    identitySelect.value = current.target_identity || '';
    return run('正在保存双路目标身份…', async () => {
      await request('target_identity', {index: current.index, decision});
      return decision ? '双路目标身份已保存。' : '已恢复为未核验。';
    });
  }
  identitySelect.onchange = () => saveIdentity(identitySelect.value || null);
  get('reviewIdentityConfirm').onclick = () => saveIdentity(current.target_identity);
  fieldSelect.onchange = () => {
    const field = fieldSelect.value;
    fieldSelect.value = current.field;
    return position(current.index, current.role, field);
  };
  get('reviewPrevious').onclick = () => position(current.index - 1);
  get('reviewNext').onclick = () => position(current.index + 1);
  fixedSetup.onsubmit = event => {
    event.preventDefault();
    const config = {
      frame: get('reviewFixedName').value.trim(), pose: get('reviewFixedPose').value.trim(),
      role: get('reviewFixedRole').value, tolerance_mm: get('reviewFixedTolerance').valueAsNumber,
    };
    return run('正在保存核验设置…', async () => {
      await request('fixed_frame', {config});
      if (current.role !== config.role) {
        await request('position', {index: current.index, role: config.role, field: current.field});
      }
      return '核验设置已保存。';
    });
  };
  get('reviewFixedClear').onclick = () => run('正在清除设置…', async () => {
    await request('fixed_frame', {config: null});
    return '已清除固定手姿设置。';
  });
  get('reviewFixedSelectRole').onclick = () => position(current.index, current.fixed_frame.role);
  function editFixedPoint(reference) {
    return run('正在保存本帧实测点…', async () => {
      const {index, role, frames} = current;
      await request('fixed_reference', {index, role, frame: frames[role].number, reference});
      return reference ? '本帧实测点已保存。' : '已删除本帧实测点。';
    });
  }
  fixedPoint.onsubmit = event => {
    event.preventDefault();
    return editFixedPoint({set: get('reviewFixedSet').value, point_mm: fixedInputs.map(input => input.valueAsNumber)});
  };
  get('reviewFixedDelete').onclick = () => editFixedPoint(null);
  get('reviewSave').onclick = () => run('正在确认保存…', async () => {
    await request('save');
    return '标注和当前位置已保存，可以关闭工作台。';
  });
  get('reviewScore').onclick = () => run('正在离线评分，请等待…', async () => {
    const button = get('reviewScore');
    button.textContent = '正在评分…';
    try {
      await request('score');
    } finally {
      button.textContent = '运行评分';
    }
    get('reviewReport').scrollIntoView({block: 'start'});
    return '评分完成，报告已保存。';
  });
  get('reviewOpen').onclick = () => run('正在打开结果目录…', async () => {
    await request('open');
    return '已打开结果目录。';
  });
})();
