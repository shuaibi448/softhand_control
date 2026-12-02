'use strict';
(() => {
  const roleLabels = {palm: '手心', elbow: '手肘', single: '单路'};
  const zoneLabels = {center: '中心', edge: '边缘'};
  const groups = {}, summaries = {};
  const selected = {palm: null, elbow: null, single: null};
  let focusedRole = null, overviewEpoch = 0, ledgerEpoch = 0, ledgerKey = '', detail = null, saving = false;
  const digits = number => Number(number.toFixed(6));
  const mm = value => `${Array.isArray(value) ? `(${value.map(digits).join(', ')})` : digits(value)} mm`;
  const size = dimensions => dimensions?.[0] ? `${dimensions.join(' × ')} px` : '待采集';
  const planIssueText = issues => '当前轮次无法确认 · ' +
    issues.map(issue => `无法读取 ${issue.file}（${issue.reason}）`).join('、');

  async function reviewData(role, group) {
    const query = group ? `?${new URLSearchParams({role, group})}` : '';
    const response = await fetch(`/api/calibration-review${query}`);
    const data = await response.json();
    if (!response.ok) throw Error(data.error || '无法读取相机标定记录');
    return data;
  }

  function option(label, value) {return new Option(label, value);}
  function button(label, click) {
    const node = document.createElement('button');
    node.type = 'button'; node.textContent = label; node.onclick = click;
    return node;
  }

  const back = button('返回相机标定与核验', () => {
    checkpointRole = null;
    document.querySelector('[data-page="debugCenter"]').click();
    summaries[focusedRole]?.card.focus({preventScroll: true});
  });
  back.id = 'calReviewReturn'; back.hidden = true;
  $('intrinsics').prepend(back);
  const dualBack = button('返回相机标定与核验', () => back.onclick());
  dualBack.id = 'calReviewDualReturn'; dualBack.hidden = true;
  $('dual').prepend(dualBack);
  const checkpointNav = document.createElement('div');
  checkpointNav.className = 'review-controls';
  checkpointNav.hidden = true;
  const checkpointLabel = document.createElement('p');
  checkpointNav.append(checkpointLabel, button('设置本路相机', () => showCameraSettings(`${checkpointRole}Camera`)),
    button('返回相机标定与核验', () => back.onclick()));
  $('validationState').closest('article').prepend(checkpointNav);
  document.querySelector('[data-page="observe"]').addEventListener('click', () => {
    checkpointNav.hidden = true;
    checkpointRole = null;
    render();
  });

  function enter(role, destination) {
    focusedRole = role;
    renderFocus();
    if (destination === 'dual') {
      document.querySelector('[data-page="dual"]').click();
      dualBack.hidden = false;
      const card = $(`${role}Status`).closest('article');
      card.tabIndex = -1;
      card.focus({preventScroll: true});
      card.scrollIntoView({block: 'start'});
      return;
    }
    if (destination === 'checkpoints') {
      document.querySelector('[data-page="observe"]').click();
      checkpointRole = role;
      fillCameraFields('camera', state?.camera_preferences?.bindings[role]);
      cancelPick();
      checkpointNav.hidden = false;
      checkpointLabel.textContent = `${roleLabels[role]} · 标定组 ${selected[role] || '缺少'}`;
      $('validationState').closest('article').scrollIntoView({block: 'start'});
      render();
      return;
    }
    ledgerKey = '';
    ledgerEpoch++;
    detail = null;
    $('workplaneLedger').hidden = role === 'single';
    $('workplaneStatus').textContent = '正在读取本组记录…';
    $('workplaneForm').hidden = true;
    $('workplaneHistory').hidden = true;
    $('workplaneActive').textContent = '';
    if (calFocusDialog.open) calFocusDialog.close();
    prepareCalRole(role, selected[role]);
    applyValidation({photo: null, history: []});
    back.hidden = false;
    if (destination === 'validation') {
      $('validationHistory').closest('details').open = role === 'single';
      validationCard.scrollIntoView({block: 'start'});
    }
    else $('intrinsics').scrollTop = 0;
  }

  for (const role of ['palm', 'elbow']) {
    const card = document.createElement('div');
    card.className = 'review-role'; card.dataset.role = role; card.tabIndex = -1;
    card.innerHTML = `<h3>${roleLabels[role]}相机</h3>
      <p class="camera-binding"></p><p class="camera-size"></p>
      <label>标定组<select aria-label="${roleLabels[role]}标定组"></select></label>
      <p class="camera-fit"></p><p class="camera-check"></p>`;
    $('calReviewRoles').append(card);
    const select = card.querySelector('select');
    const fit = card.querySelector('.camera-fit'), check = card.querySelector('.camera-check');
    const nav = document.createElement('div'); nav.className = 'review-controls';
    nav.append(button('双相机采集', () => enter(role, 'dual')),
      button('相机内参标定', () => enter(role, 'intrinsics')),
      button('独立尺测核验', () => enter(role, 'validation')),
      button('独立测点核验（坐标）', () => enter(role, 'checkpoints')));
    card.append(nav);
    summaries[role] = {card, select, fit, check};
    select.onchange = () => {selected[role] = select.value; focusedRole = role; renderFocus(); updateSummary(role);};
  }

  function renderFocus() {
    for (const [role, {card}] of Object.entries(summaries)) card.dataset.active = String(focusedRole === role);
  }

  async function updateSummary(role) {
    const group = groups[role]?.find(row => row.id === selected[role]);
    const {fit, check} = summaries[role];
    fit.textContent = `内参拟合 RMS · ${group?.rms_px == null ? '待拟合' : `${group.rms_px.toFixed(4)} px`}${group ? ` · 标定实收 ${size(group.size)}` : ''}`;
    check.textContent = '独立尺测 · 待测';
    if (!group) return;
    const epoch = overviewEpoch;
    try {
      const data = await reviewData(role, group.id);
      if (epoch !== overviewEpoch || selected[role] !== group.id) return;
      check.textContent = `独立尺测 · ${data.status}`;
      if (data.plan_issues.length) {
        check.textContent += ` · ${planIssueText(data.plan_issues)}`;
        return;
      }
      const issues = data.active?.check_issues || [];
      if (issues.length) check.textContent += ` · 当前轮 ${data.active.id} · 无法读取 ${issues.map(issue => issue.file).join('、')}`;
      if (data.max_error_mm != null) check.textContent += ` · ${issues.length ? '可读测点' : ''}最大误差 ${mm(data.max_error_mm)}`;
      if (data.active) check.textContent += ` · 容差 ${mm(data.active.tolerance_mm)}`;
      if (data.missing.length && data.active && !issues.length) check.textContent += ` · ${data.missing.map(z => zoneLabels[z]).join('、')}待测`;
      if (!data.active && data.photos.length) check.textContent += ` · 有既往照片尺测，待补中心与边缘记录`;
    } catch (error) {
      if (epoch === overviewEpoch && selected[role] === group.id) check.textContent = error.message;
    }
  }

  async function loadOverview() {
    const epoch = ++overviewEpoch;
    $('calReviewStatus').textContent = '正在读取标定组…';
    try {
      const data = await reviewData();
      if (epoch !== overviewEpoch) return;
      Object.assign(groups, data.groups);
      $('calReviewStatus').textContent = data.binding_error || '';
      for (const [role, {card, select}] of Object.entries(summaries)) {
        const binding = data.bindings[role];
        const stream = state?.running && state.camera_role === role ? state : state?.dual?.streams[role];
        const actual = stream?.source === 'camera' && stream.frame_fresh ? stream.actual_camera_size : null;
        card.querySelector('.camera-binding').textContent = `相机绑定 · ${binding ? `设备 ${binding.camera}` : '未绑定'}`;
        card.querySelector('.camera-size').textContent = `采集分辨率 · 请求 ${binding ? (binding.resolution || '相机默认').replace('x', ' × ') : '未设置'} · 当前实收 ${size(actual)}`;
        const available = groups[role];
        if (!available.some(g => g.id === selected[role])) selected[role] = available[0]?.id ?? null;
        select.replaceChildren(...(available.length ? available.map(g => option(
          `${g.test_only ? '【测试数据】' : ''}${g.id} · ${g.label} · ${size(g.size)}`, g.id)) : [option('缺少本角色标定组', '')]));
        select.disabled = !available.length;
        select.value = selected[role] ?? '';
        updateSummary(role);
      }
      const legacy = $('calReviewLegacy'); legacy.hidden = !groups.single.length;
      $('calReviewLegacyList').replaceChildren(...groups.single.map(group => {
        const line = document.createElement('div'); line.className = 'row';
        const info = document.createElement('span');
        info.textContent = `${group.id} · ${group.label} · ${size(group.size)} · 内参拟合 RMS ${group.rms_px == null ? '待拟合' : `${group.rms_px.toFixed(4)} px`}`;
        line.append(info, button('查看单路历史', () => {selected.single = group.id; enter('single', 'validation');}));
        return line;
      }));
      renderFocus();
    } catch (error) {
      if (epoch === overviewEpoch) $('calReviewStatus').textContent = error.message;
    }
  }

  function menu() {
    $('calReviewPage').hidden = true; $('reviewPage').hidden = true; $('debugMenu').hidden = false;
  }
  $('calReviewBack').onclick = menu;
  $('calReviewEnter').onclick = () => {
    $('debugMenu').hidden = true; $('calReviewPage').hidden = false; loadOverview();
  };
  document.querySelector('[data-page="debugCenter"]').addEventListener('click', () => {
    if (!$('calReviewPage').hidden) loadOverview();
  });

  const ledger = document.createElement('section');
  ledger.id = 'workplaneLedger'; ledger.className = 'workplane-ledger'; ledger.hidden = true;
  ledger.innerHTML = `<div class="review-toolbar"><h3>工作平面独立尺测</h3></div>
    <p id="workplaneGroup"></p><p id="workplaneStatus" role="status"></p>
    <div id="workplaneForm" hidden>
      <form id="workplanePlan" class="controls">
        <label>本次实验容差 / mm<input name="tolerance" type="number" min="0" max="100000" step="any" required></label>
        <button type="submit">保存容差并开始新一轮核验</button>
      </form>
      <p id="workplaneActive"></p>
      <form id="workplaneCheck" hidden>
        <div class="controls"><label>测点位置<select name="zone"><option value="center">中心</option><option value="edge">边缘</option></select></label>
        <label>工作台测量值来源<select name="source" id="workplaneSource"></select></label></div>
        <div id="workplaneValues" class="controls">
          <label>独立尺测参考值 / mm<input name="reference" type="number" min="0" max="100000" step="any" required></label>
          <label>工作台测量值 / mm<input name="measurement" type="number" min="0" max="100000" step="any" required></label>
        </div>
        <div id="workplanePoints" class="controls" hidden>
          <label>参考 X / mm<input name="referenceX" type="number" step="any" required disabled></label>
          <label>参考 Y / mm<input name="referenceY" type="number" step="any" required disabled></label>
          <label>工作台 X / mm<input name="measurementX" type="number" step="any" required disabled></label>
          <label>工作台 Y / mm<input name="measurementY" type="number" step="any" required disabled></label>
        </div><button class="primary" type="submit">保存测点结果</button>
      </form>
    </div>
    <details id="workplaneHistory" open hidden><summary>本组核验历史</summary><div id="workplaneRuns"></div></details>`;
  $('validationFit').before(ledger);
  const planForm = $('workplanePlan'), checkForm = $('workplaneCheck'), source = $('workplaneSource');

  source.onchange = () => {
    $('workplaneValues').hidden = Boolean(source.value);
    $('workplanePoints').hidden = source.value !== 'point';
    for (const id of ['workplaneValues', 'workplanePoints']) {
      $(id).querySelectorAll('input').forEach(input => {input.disabled = $(id).hidden;});
    }
  };

  function renderLedger(data) {
    detail = data;
    const planIssues = data?.plan_issues || [];
    $('workplaneForm').hidden = !data?.ready && !planIssues.length;
    planForm.hidden = !data?.ready || planIssues.length > 0;
    $('workplaneHistory').hidden = !data?.history.length;
    $('workplaneCheck').hidden = !data?.active;
    $('workplaneStatus').textContent = !data ? '待测 · 请先选择本角色的标定组。' :
      !data.ready && !planIssues.length ? '待测 · 请先完成本组内参拟合。' : '';
    const run = data?.active;
    const issues = run?.check_issues || [];
    $('workplaneActive').textContent = run ? `当前轮 ${run.id} · 容差 ${mm(run.tolerance_mm)} · ${data.status}${issues.length ? ` · 无法读取 ${issues.map(issue => issue.file).join('、')}` : data.missing.length ? ` · ${data.missing.map(z => zoneLabels[z]).join('、')}待测` : ''}` : '待测 · 请在采集独立尺测前保存任务容差。';
    if (planIssues.length) $('workplaneActive').textContent = `${data.status} · ${planIssueText(planIssues)}`;
    const previous = source.value;
    source.replaceChildren(option('手动录入尺段长度', ''), option('手动录入 X/Y 测点', 'point'), ...(data?.eligible || []).filter(row =>
      !run?.checks.some(check => check.source_id === row.id)).map(row => option(
      `照片尺测 · ${row.measured_at} · ${mm(row.known_mm)} → ${mm(row.measured_mm)}`, row.id)));
    source.value = [...source.options].some(o => o.value === previous) ? previous : '';
    source.onchange();
    $('workplaneRuns').replaceChildren(...(data?.history || []).map(record => {
      const block = document.createElement('div'); block.className = 'workplane-run';
      const incomplete = record.check_issues.length > 0;
      const title = document.createElement('strong');
      title.textContent = `${record.test_only ? '【测试数据】 ' : ''}${record.created_at} · 容差 ${mm(record.tolerance_mm)} · ${record.id === run?.id ? '本轮' : record.current_fit ? '既往轮次' : '历史拟合'}${incomplete ? ' · 记录不完整' : ''}`;
      block.append(title);
      for (const issue of record.check_issues) {
        const item = document.createElement('p');
        item.textContent = `${record.id}/${issue.file} · ${issue.reason}`;
        block.append(item);
      }
      for (const zone of Object.keys(zoneLabels)) {
        const rows = record.checks.filter(row => row.zone === zone);
        for (const row of rows.length ? rows : [null]) {
          const item = document.createElement('p');
          item.textContent = row ? `${zoneLabels[zone]} · 参考 ${mm(row.known_mm)} · 工作台 ${mm(row.measured_mm)} · 绝对误差 ${mm(row.absolute_error_mm)} · ${row.within_tolerance ? '通过' : '超差'} · ${row.source_id ? '照片尺测' : '手动录入'}` : `${zoneLabels[zone]} · ${incomplete ? '暂无可读测点' : '待测'}`;
          block.append(item);
        }
      }
      return block;
    }));
  }

  async function loadLedger() {
    const epoch = ++ledgerEpoch;
    const doc = calState?.session;
    const role = $('calRole').value;
    $('workplaneGroup').textContent = `${roleLabels[role]} · ${doc?.id || '缺少标定组'}${doc?.test_only ? ' · 【测试数据】' : ''}`;
    if (!doc || doc.role !== role) {renderLedger(null); return;}
    selected[role] = doc.id;
    try {
      const data = await reviewData(role, doc.id);
      if (epoch === ledgerEpoch) renderLedger(data);
    } catch (error) {
      if (epoch === ledgerEpoch) $('workplaneStatus').textContent = error.message;
    }
  }

  async function saveLedger(action, args, form) {
    if (saving || !detail) return;
    saving = true;
    const epoch = ledgerEpoch;
    const submit = form.querySelector('button[type="submit"]');
    submit.disabled = true;
    $('workplaneStatus').textContent = '正在保存…';
    try {
      const response = await fetch('/api/do', {method: 'POST', headers: {'Content-Type': 'application/json',
        'X-Workbench-Token': state.token}, body: JSON.stringify({action, role: detail.role, group: detail.group, ...args})});
      const body = await response.json();
      if (!response.ok || !body.ok) throw Error(body.error || '保存失败，请重试');
      if (epoch !== ledgerEpoch) return;
      form.reset();
      renderLedger(body.review);
      $('workplaneStatus').textContent = '已保存。';
    } catch (error) {
      if (epoch === ledgerEpoch) $('workplaneStatus').textContent = error.message;
    } finally {submit.disabled = false; saving = false;}
  }

  planForm.onsubmit = event => {
    event.preventDefault();
    saveLedger('calibration_review_plan', {tolerance_mm: planForm.elements.tolerance.valueAsNumber}, planForm);
  };
  checkForm.onsubmit = event => {
    event.preventDefault();
    const number = name => checkForm.elements[name].valueAsNumber;
    const point = source.value === 'point';
    saveLedger('calibration_review_check', {plan: detail.active.id, zone: checkForm.elements.zone.value,
      kind: point ? 'point' : 'length', source_id: point ? '' : source.value,
      known_mm: point ? [number('referenceX'), number('referenceY')] : number('reference'),
      measured_mm: point ? [number('measurementX'), number('measurementY')] : number('measurement')}, checkForm);
  };

  validationCard.addEventListener('validation-measured', () => {if (!ledger.hidden) loadLedger();});
  setInterval(() => {
    if ($('intrinsics').hidden) return;
    const role = $('calRole').value;
    back.hidden = !calScoped;
    ledger.hidden = !calScoped || role === 'single';
    if (ledger.hidden) return;
    const key = calQuery() + ':' + validationCurrentKey();
    if (key !== ledgerKey) {
      ledgerKey = key;
      planForm.reset(); checkForm.reset(); loadLedger();
    }
  }, 250);
})();
