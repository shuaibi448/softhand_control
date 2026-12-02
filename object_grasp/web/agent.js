'use strict';
let lastPing = 0;
const owner = crypto.randomUUID();
window.addEventListener('pagehide', () => {
  if (!state) return;
  fetch('/api/do', {method:'POST', keepalive:true,
    headers:{'Content-Type':'application/json','X-Workbench-Token':state.token},
    body:JSON.stringify({action:'hand_owner_left', owner})}).catch(()=>{});
});

const trialModeName = mode => ({holdout:'严格留出试验', ordinary:'普通试验'}[mode] || '旧记录 · 未标记模式');
const decisionNames = {recommended:'建议', refused:'规则拒判', capture_invalid:'采集问题', setup_invalid:'准备未完成'};

$('trialExportForm').onsubmit = async event => {
  event.preventDefault();
  const button = $('trialExportSave'), status = $('trialExportStatus');
  const bundleButton = $('trialExportBundle'), bundle = event.submitter === bundleButton;
  const save = window.pywebview?.api?.save_trial_export;
  if (!save) {
    status.textContent = L('请通过抓取工作台.bat打开桌面工作台后导出。', 'Open the desktop workbench to export.');
    return;
  }
  button.disabled = true;
  bundleButton.disabled = true;
  status.textContent = L('正在选择保存位置…', 'Choosing where to save…');
  try {
    const result = await save($('trialExportId').value.trim(), bundle);
    if (!result.ok) throw new Error(result.error);
    status.textContent = result.cancelled ? L('已取消导出。', 'Export cancelled.') :
      L('已导出：', 'Exported: ') + result.path;
  } catch (error) {
    status.textContent = error.message;
  } finally {
    button.disabled = false;
    bundleButton.disabled = false;
  }
};

async function agentPost(action, args={}, onError) {
  if (!state) {toast(L('正在连接本机服务','Connecting'),true); return null;}
  try {
    const response = await fetch('/api/do',{method:'POST',headers:{'Content-Type':'application/json','X-Workbench-Token':state.token},body:JSON.stringify({action,...args})});
    const body = await response.json();
    if (!response.ok || !body.ok) throw Error(body.error || L('操作失败','Action failed'));
    return body;
  } catch (error) {toast(error.message,true); onError?.(error.message); return null;}
}

function stopStatus(hand) {
  if (!hand.stopped) return '';
  const missing = hand.channels.filter(channel => !hand.torque_off_confirmed?.[channel.name]);
  return missing.length ? '新动作已锁定 · 关力矩未确认：' + missing.map(c => c.label).join('、') :
    '新动作已锁定 · 六路关力矩均已回读确认';
}

function displayActiveTrial(id) {
  const current = $('trialId');
  if (id && current.value !== id) {
    $('trialOutcome').value = 'unknown';
    $('trialRetries').value = '0';
    for (const field of ['trialNotes', 'trialDropped', 'trialInterventions', 'feedbackFile']) $(field).value = '';
  }
  current.value = id || '';
  for (const button of ['trialFinish', 'trialReobserve', 'attachFeedback']) $(button).disabled = !id;
}

window.renderAgent = function(s) {
  const h = s.hand_bench;
  $('handEstop').hidden = !h?.connected;
  if (h) $('handStatus').textContent = [h.connected?'已连接':'未连接',stopStatus(h),h.pending?'等待位置回读':'',h.fault,...h.poses].filter(Boolean).join(' · ');
  if (h?.pending?.owner === owner && Date.now()-lastPing > 1000) {
    lastPing = Date.now();
    agentPost('hand_owner_ping', {owner});
  }
  const trial = s.physical_trial;
  displayActiveTrial(trial?.id);
  $('liveTrial').textContent = trial ? '正在记录'+trialModeName(trial.trial_mode)+' '+trial.id+' · '+trial.template : '选择真实相机并连接 HLS 控制器后，可开始实物抓取。';
  if (window.renderHandDebug) window.renderHandDebug(s.hand_bench);
};
async function reviewHandPose(name, physical=false, trialArgs={}) {
  const preview = await agentPost(physical ? 'physical_preview' : 'hand_preview', {name,...trialArgs},
    physical ? showTrialMessage : undefined);
  if (!preview) return null;
  const reviewed = preview.plan;
  const lines = Object.entries(reviewed.channels).map(([channel,p]) =>
    channel+'：当前 '+preview.feedback[channel].absolute+' → 目标 '+p.absolute+' 步（基准 '+p.baseline+'，偏移 '+p.delta+'）');
  if (physical) {
    const obs = reviewed.observation;
    for (const [role, existing] of Object.entries(reviewed.recording.existing)) {
      const name = {single:'单路',palm:'手心',elbow:'手肘'}[role];
      const action = !existing ? '新建本场录像' : reviewed.recording.mode === 'dedicated' ?
        '结束并保留预录，新建本场录像' : '沿用外部会话，无法按本场核验原帧';
      lines.push(name+'录像：'+action);
    }
    lines.unshift('观察目标 '+obs.target_id+' · '+({palm:'手心相机',elbow:'手肘相机',single:'单路相机'}[obs.role])+' · 设备 '+obs.camera);
    lines.unshift(trialModeName(trialArgs.trial_mode)+' · '+({fixed:'固定模板',rule:'规则选指',llm:'模型辅助'}[trialArgs.policy]));
  }
  const message = ['调用「'+name+'」，速度设置 '+reviewed.speed, ...lines].join('\n');
  $('handOutput').textContent = message;
  return confirm(message+'\n已核对实物与端点，执行本次动作？') ? reviewed : null;
}

function showTrialMessage(message) { $('trialProposal').textContent = message; }
function trialInputs() {
  return {object_id:$('trialObject').value,condition:$('trialCondition').value,
    criterion:$('trialCriterion').value,template:$('handPose').value.trim(),policy:$('trialPolicy').value,
    trial_mode:$('trialMode').value,rule_decision_id:$('trialDecisionId').value.trim(),
    recording_mode:$('trialRecordingMode').value};
}
function updateTrialMode() {
  const holdout = $('trialMode').value === 'holdout';
  $('trialPolicy').querySelector('option[value="llm"]').disabled = holdout;
  if (holdout && $('trialPolicy').value === 'llm') $('trialPolicy').value = 'fixed';
  $('trialModel').disabled = holdout;
  $('trialModeNote').hidden = !holdout;
  $('trialSuggest').textContent = holdout ? '预览留出规则建议' : '按同条件试验推荐姿态';
  $('trialSuggest').disabled = holdout && $('trialPolicy').value !== 'rule';
  $('trialRuleDecision').hidden = !holdout || $('trialPolicy').value !== 'rule';
  showTrialMessage('');
}
$('trialMode').onchange = updateTrialMode;
$('trialPolicy').onchange = updateTrialMode;
for (const id of ['trialObject', 'trialCondition', 'trialCriterion', 'handPose']) {
  $(id).addEventListener('input', () => showTrialMessage(''));
}
updateTrialMode();

let decisionRequest = null, decisionPending = false, decisionSaved = false;
const decisionButton = $('trialRegisterDecision'), nextDecision = $('trialNextDecision');
const decisionStatus = $('trialDecisionStatus'), decisionId = $('trialDecisionId');
nextDecision.onclick = () => {
  decisionRequest = null;
  decisionSaved = false;
  decisionId.value = '';
  decisionStatus.textContent = '请核对物体和起始摆位，再登记本次判定。';
  decisionButton.disabled = false;
  nextDecision.disabled = true;
};
decisionButton.onclick = async () => {
  if (decisionPending || decisionSaved) return;
  const {object_id, condition, criterion, policy, trial_mode} = trialInputs();
  if (![object_id, condition, criterion].every(value => value.trim() && value.trim().length <= 240)) {
    decisionStatus.textContent = '请填写物体编号、起始条件和成功标准（每项最多 240 字）。';
    return;
  }
  const input = {object_id:object_id.trim(), condition:condition.trim(), criterion:criterion.trim(), policy, trial_mode};
  if (decisionRequest && JSON.stringify(decisionRequest.input) !== JSON.stringify(input)) {
    decisionStatus.textContent = '登记条件已改变，请恢复上一笔条件重试，或准备下一次独立重复。';
    return;
  }
  decisionRequest ??= {input, id:crypto.randomUUID().replaceAll('-', '')};
  decisionPending = decisionButton.disabled = nextDecision.disabled = true;
  decisionStatus.textContent = '正在登记…';
  const result = await agentPost('trial_register_rule_decision', {...input, request_id:decisionRequest.id},
    error => { decisionStatus.textContent = error + ' · 重试沿用同一登记编号。'; });
  decisionPending = false;
  decisionSaved = Boolean(result);
  decisionButton.disabled = decisionSaved;
  nextDecision.disabled = false;
  if (!result) return;
  const doc = result.decision;
  decisionId.value = doc.id;
  const current = trialInputs();
  if (doc.proposal?.template && Object.keys(input).every(key => current[key].trim() === input[key])) {
    $('handPose').value = doc.proposal.template;
  }
  decisionStatus.textContent = '已登记 · ' + decisionNames[doc.status] + ' · ' +
    (doc.proposal?.template || doc.reason) + ' · ' + doc.id;
};

for (const [id,action] of Object.entries({trialModel:'trial_model_plan',trialSuggest:'trial_recommend',trialStart:'physical_start',trialFinish:'trial_finish',trialReobserve:'trial_reobserve',trialReport:'trial_report'})) {
  $(id).onclick = async () => {
    const input = trialInputs();
    const activeId = $('trialId').value;
    const showResult = ['trial_recommend', 'physical_start'].includes(action);
    if (showResult) showTrialMessage('');
    const reviewed = action === 'physical_start' ? await reviewHandPose(input.template, true, input) : null;
    if (action === 'physical_start' && (!reviewed || JSON.stringify(input) !== JSON.stringify(trialInputs()))) return;
    const confirmed = Boolean(reviewed) || action === 'trial_reobserve' && confirm('已核对物体编号、相机和摆位，确认当前对象就是这次试验的原物体？');
    if (action === 'trial_reobserve' && !confirmed) return;
    const interventions = $('trialInterventions');
    if (action === 'trial_finish' && !interventions.reportValidity()) return;
    const result = await agentPost(action, {reviewed,owner,confirmed,...input,material:$('trialMaterial').value,
      ...(action === 'physical_start' ? {camera_role_epochs:checkedDualCameraEpochs(state)} : {}),
      retry_limit:Number($('trialLimit').value),outcome:$('trialOutcome').value,retries:Number($('trialRetries').value),
      operator_interventions: action === 'trial_finish' && interventions.value !== '' ? interventions.valueAsNumber : null,
      dropped:JSON.parse($('trialDropped').value || 'null'),notes:$('trialNotes').value,id:activeId}, showResult ? showTrialMessage : undefined);
    if (!result || action === 'trial_recommend' && JSON.stringify(input) !== JSON.stringify(trialInputs())) return;
    if (result.trial && action === 'trial_finish') $('trialHistoryId').value = result.trial.id;
    if (action === 'physical_start' || action === 'trial_finish') await poll();
    if (result.template) $('handPose').value = result.template;
    if (result.decision?.template) $('handPose').value = result.decision.template;
    if (action === 'trial_recommend') {
      showTrialMessage(result.template ? '建议「'+result.template+'」 · '+[result.fingers?.join('、'),result.source].filter(Boolean).join(' · ') :
        '规则拒判 · '+(result.reason || '当前没有符合条件的实测推荐姿态'));
    }
    $('trialOutput').textContent = JSON.stringify(result,null,2);
  };
}

(() => {
  const page = $('trialReviewPage'), detail = $('trialReviewDetail'), status = $('trialReviewStatus');
  const recent = $('trialReviewRecent'), lookup = $('trialReviewId');
  const holdout = $('holdoutPage');
  const states = {success:'已结束 · 成功', failure:'已结束 · 失败', unknown:'已结束 · 结果未知',
    running:'正在记录', unfinished:'未正常结束'};
  const policies = {fixed:'固定模板', rule:'规则选指', llm:'模型辅助'};
  const roleNames = {palm:'手心', elbow:'手肘', single:'单路（未分角色）'};
  const eventNames = {hand_play:'动作下发', position_confirmed:'到位回读', hand_estop:'停止请求',
    hand_disconnect:'断开控制器', operator_left:'操作者离开 · 停止请求', servo_fault:'回读异常',
    hand_error:'操作异常', operator_reobserved:'重新确认实物', recordings:'登记录像路径',
    capture_settings:'保存采集设置', recording_status:'保存录像状态', model_proposal:'模型建议',
    rule_proposal:'规则建议', external_feedback:'外部反馈', hand_connect:'连接控制器',
    hand_read:'读取手部位置', hand_capture:'采集手部模板', hand_register_endpoint:'登记端点'};
  const display = value => typeof value === 'string' && value.trim() ? value : '未记录';
  const label = (names, value, fallback) => Object.hasOwn(names, value) ? names[value] : fallback;
  const stopKinds = ['hand_estop', 'hand_disconnect', 'operator_left', 'servo_fault', 'hand_error'];
  const backLabels = {holdout:'返回留出物体选指评测', records:'返回记录与接入', debug:'返回调试中心'};
  let selection = 0, listing = 0, returnPage = 'debug', detailBack = null;

  function renderFeedback(events) {
    const rows = [];
    let skipped = 0, pageIndex = 0, sampleCount = 0;
    const usableTime = t => Number.isFinite(t) && t >= 0;
    for (const {kind, data, elapsed_s} of events) {
      if (kind === 'external_feedback') {
        if (!Array.isArray(data?.samples)) { skipped++; continue; }
        for (const sample of data.samples) {
          if (data.time_base !== 'seconds_since_trial_start' || !usableTime(sample?.elapsed_s) ||
              !Number.isFinite(sample.value) || ![data.source, sample.channel, sample.unit].every(v => typeof v === 'string' && v.trim())) {
            skipped++; continue;
          }
          rows.push([sample.elapsed_s, data.source, sample.channel, sample.value, sample.unit]);
          sampleCount++;
        }
      } else if (['hand_play','position_confirmed',...stopKinds].includes(kind) && usableTime(elapsed_s)) {
        rows.push([elapsed_s, '手部事件', eventNames[kind], '—', '—']);
      }
    }
    rows.sort((a,b) => a[0]-b[0]);
    const pageSize = 30, pages = Math.ceil(rows.length / pageSize);
    function show() {
      $('feedbackReplayStatus').textContent = '自试验开始计时 · 有效外部样本 ' + sampleCount +
        ' · 缺时间基准或字段的反馈 ' + skipped + (pages ? ' · 第 '+(pageIndex+1)+' / '+pages+' 页' : '');
      $('feedbackEarlier').disabled = pageIndex === 0;
      $('feedbackLater').disabled = pageIndex + 1 >= pages;
      const container = $('feedbackReplayRows');
      container.replaceChildren();
      if (!rows.length) return;
      const table = document.createElement('table'), header = table.createTHead().insertRow();
      for (const title of ['相对时刻 / 秒','来源','通道或事件','数值','单位']) header.append(element('th', title));
      const body = table.createTBody();
      for (const values of rows.slice(pageIndex * pageSize, (pageIndex + 1) * pageSize)) {
        const row = body.insertRow();
        for (const value of values) row.insertCell().textContent = value;
      }
      container.append(table);
    }
    $('feedbackEarlier').onclick = () => { if (pageIndex > 0) { pageIndex--; show(); } };
    $('feedbackLater').onclick = () => { if (pageIndex + 1 < pages) { pageIndex++; show(); } };
    show();
  }

  function openPage(origin = 'debug') {
    document.querySelector('[data-page="debugCenter"]').click();
    $('debugMenu').hidden = true;
    $('calReviewPage').hidden = true;
    $('reviewPage').hidden = true;
    $('graspReplayPage').hidden = true;
    holdout.hidden = true;
    returnPage = origin;
    detailBack = null;
    $('trialReviewBack').textContent = backLabels[origin];
    page.hidden = false;
  }

  async function loadRecent() {
    const requested = ++listing;
    const result = await agentPost('trial_report');
    if (!result || requested !== listing) return;
    const rows = result.recent;
    recent.replaceChildren(new Option(rows.length ? '选择一次试验' : '暂无试验记录', ''), ...rows.map(row =>
      new Option([row.test_only ? 'TEST_ONLY' : '', display(row.object_id), display(row.template),
        trialModeName(row.trial_mode), label(states, row.state, '状态未记录'), row.id].filter(Boolean).join(' · '), row.id)));
    recent.value = [...recent.options].some(option => option.value === lookup.value) ? lookup.value : '';
  }

  function renderTrial(trial, review) {
    $('trialReviewTitle').textContent = (trial.test_only === true ? 'TEST_ONLY · ' : '') + review.id;
    $('trialReviewState').textContent = label(states, review.state, '结束状态未记录');
    $('trialReviewMeta').replaceChildren(...[
      ['物体', trial.object_id], ['摆位条件', trial.condition], ['成功判据', trial.criterion],
      ['模板', trial.template], ['策略', label(policies, trial.policy, trial.policy)],
      ['试验模式', trialModeName(trial.trial_mode)], ['开始时间', trial.created],
      ['正式判定编号', trial.rule_decision_id],
    ].map(([name, value]) => {
      const item = document.createElement('div');
      const term = document.createElement('dt'), description = document.createElement('dd');
      term.textContent = name;
      description.textContent = display(value);
      item.append(term, description);
      return item;
    }));
    const rule = $('trialReviewRule'), proposal = trial.rule_recommendation;
    rule.replaceChildren();
    rule.hidden = !proposal?.template && !trial.rule_decision_id;
    if (proposal?.template) {
      rule.append(element('h3', '规则选指依据'), element('p', '采用「'+proposal.template+'」 · '+(proposal.fingers || []).join('、')+' · '+proposal.source));
      for (const [title, ids] of [['材质候选参考试验', proposal.material_reference_ids], ['模板参考试验', proposal.template_reference_ids]]) {
        appendReferences(rule, title, ids, id => openTrial(id));
      }
    }
    if (trial.rule_decision_id) {
      const decision = element('button', '查看正式判定');
      decision.onclick = () => openDecision(trial.rule_decision_id, () => openTrial(review.id), review.id);
      rule.append(decision);
    }

    const events = (Array.isArray(trial.events) ? trial.events : []).filter(event => event && typeof event.kind === 'string')
      .sort((a, b) => (Number.isFinite(a.elapsed_s) ? a.elapsed_s : Infinity) -
        (Number.isFinite(b.elapsed_s) ? b.elapsed_s : Infinity));
    const motions = events.filter(event => ['hand_play', 'position_confirmed', ...stopKinds].includes(event.kind));
    renderFeedback(events);
    const latest = motions.at(-1);
    const commands = motions.filter(event => event.kind === 'hand_play').length;
    const reached = motions.filter(event => event.kind === 'position_confirmed').length;
    $('trialReviewExecution').textContent = !latest ? '未记录动作下发或到位回读' :
      latest.kind === 'position_confirmed' ? '已到位（位置回读确认）' :
      latest.kind === 'hand_play' ? '已下发，之后未记录到位回读' :
      '最后记录为' + label(eventNames, latest.kind, latest.kind);
    const counts = [`动作下发记录 ${commands} 次`, `到位回读 ${reached} 次`];
    if (Number.isInteger(trial.retries)) counts.push(`记录重试 ${trial.retries} 次`);
    if (Number.isInteger(trial.operator_reported_retries)) counts.push(`人工填报 ${trial.operator_reported_retries} 次`);
    counts.push(Number.isInteger(trial.operator_interventions) && trial.operator_interventions >= 0
      ? '额外人工介入 ' + trial.operator_interventions + ' 次' : '额外人工介入未记录');
    $('trialReviewAttempts').textContent = counts.join(' · ');

    const outcome = label({success:'成功',failure:'失败',unknown:'结果未知'}, trial.state, '尚无最终判定');
    const drop = trial.dropped === true ? '发生掉落' : trial.dropped === false ? '记录为未掉落' : '掉落情况未记录';
    $('trialReviewOutcome').textContent = outcome + ' · ' + drop;
    $('trialReviewNotes').textContent = display(trial.notes);

    let attempt = 0;
    $('trialReviewTimelineEmpty').hidden = events.length > 0;
    $('trialReviewTimeline').replaceChildren(...events.map(({kind, elapsed_s, data}) => {
      const row = document.createElement('li'), time = document.createElement('time');
      time.textContent = Number.isFinite(elapsed_s) && elapsed_s >= 0 ? `+${elapsed_s.toFixed(3)} 秒` : '时间未记录';
      let name = label(eventNames, kind, kind);
      if (kind === 'hand_play' && ++attempt > 1) name = `重试 ${attempt - 1} · ${name}`;
      const title = document.createElement('strong');
      const context = data?.detail || data?.template || data?.response?.plan?.name || data?.name;
      title.textContent = name + (typeof context === 'string' && context ? ' · ' + context : '');
      row.append(time, title);
      if (data != null) {
        const raw = document.createElement('details'), summary = document.createElement('summary');
        const body = document.createElement('pre');
        summary.textContent = kind === 'position_confirmed' ? '查看目标位置与实际回读' : '查看原始事件';
        body.textContent = JSON.stringify(data, null, 2);
        raw.append(summary, body);
        row.append(raw);
      }
      return row;
    }));

    $('trialReviewEvidence').replaceChildren(...Object.entries(review.recordings).map(([role, files]) => {
      const row = document.createElement('li');
      row.textContent = `${roleNames[role]} · ` + ['frames.avi', 'frames.jsonl', 'recording.json']
        .map(name => (files[name] ? '有 ' : '缺 ') + name).join('、');
      row.title = files.path;
      return row;
    }));
    $('trialReviewOpenRecording').onclick = () => window.openTrialRecording(review.path);
    detail.hidden = false;
    $('trialReviewTitle').focus();
  }

  async function openTrial(ident, back = null) {
    const requested = ++selection;
    detailBack = back;
    $('trialReviewBack').textContent = back ? '返回正式判定' : backLabels[returnPage];
    lookup.value = ident;
    recent.value = [...recent.options].some(option => option.value === ident) ? ident : '';
    detail.hidden = true;
    $('trialDecisionPage').hidden = true;
    $('trialReviewSearch').hidden = false;
    status.textContent = '正在读取试验记录…';
    const result = await agentPost('trial_record', {id: ident});
    if (requested !== selection) return;
    status.textContent = result ? '' : '无法读取该试验，请核对编号和本地记录。';
    if (result) renderTrial(result.trial, result.review);
  }

  $('trialReviewEnter').onclick = () => { openPage(); loadRecent(); };
  $('trialReviewBack').onclick = () => {
    if (detailBack) { detailBack(); return; }
    page.hidden = true;
    if (returnPage === 'records') {
      $('debugMenu').hidden = false;
      document.querySelector('[data-page="records"]').click();
    } else {
      (returnPage === 'holdout' ? holdout : $('debugMenu')).hidden = false;
    }
  };
  $('trialReviewRefresh').onclick = loadRecent;
  $('trialReviewLookup').onsubmit = event => { event.preventDefault(); openTrial(lookup.value.trim()); };
  recent.onchange = () => { if (recent.value) openTrial(recent.value); };
  $('trialLookup').onclick = () => {
    const ident = $('trialHistoryId').value.trim();
    if (!ident) { $('trialHistoryId').focus(); toast('请填写历史试验编号', true); return; }
    openPage();
    openTrial(ident);
    loadRecent();
  };
  $('trialExportLookup').onclick = () => {
    const input = $('trialExportId'), ident = input.value.trim();
    if (!ident) { input.focus(); toast('请填写试验编号', true); return; }
    openPage('records');
    openTrial(ident);
    loadRecent();
  };

  const objects = $('holdoutObject'), holdoutStatus = $('holdoutStatus'), results = $('holdoutResult');
  const strategy = {fixed:'固定模板', rule:'规则选指', llm:'模型辅助'};
  let holdoutRequest = 0, entries = [];
  function element(tag, text, className) {
    const node = document.createElement(tag);
    if (text) node.textContent = text;
    if (className) node.className = className;
    return node;
  }
  function trialButton(id, origin = 'holdout') {
    const button = element('button', id);
    button.onclick = () => { openPage(origin); openTrial(id); };
    return button;
  }
  let readRequest = 0;
  async function loadReadIssues() {
    const request = ++readRequest;
    const status = $('trialReadStatus'), output = $('trialReadIssues');
    status.textContent = L('正在读取试验记录…', 'Reading trial records…');
    output.replaceChildren();
    const result = await agentPost('trial_report');
    if (request !== readRequest) return;
    if (!result) {
      status.textContent = L('读取失败，请刷新重试。', 'Could not read records. Refresh to try again.');
      return;
    }
    const issues = result.read_issues;
    status.textContent = issues.length
      ? L('发现 ' + issues.length + ' 条读取异常，请在 logs/object_grasp/physical_trials 下按目录编号查找 trial.json。',
          issues.length + ' read warnings. Find trial.json by directory ID in logs/object_grasp/physical_trials.')
      : L('未发现读取异常。', 'No read warnings.');
    if (!issues.length) return;
    const table = element('table'), head = table.createTHead().insertRow();
    head.append(element('th', L('目录编号', 'Directory ID')), element('th', L('读取异常原因', 'Read warning')));
    const body = table.createTBody();
    for (const {id, reason} of issues) {
      const row = body.insertRow();
      row.insertCell().textContent = id;
      row.insertCell().textContent = reason;
    }
    output.append(table);
  }
  $('trialReadRefresh').onclick = loadReadIssues;
  document.querySelector('[data-page="records"]').addEventListener('click', () => {
    if (state) loadReadIssues();
  });
  function appendReferences(panel, title, ids, open) {
    if (!Array.isArray(ids) || !ids.length) return;
    const links = element('div', '', 'buttons');
    links.append(element('span', title), ...ids.map(id => {
      const button = element('button', id);
      button.onclick = () => open(id);
      return button;
    }));
    panel.append(links);
  }
  async function openDecision(id, back, expectedTrial = null) {
    const requested = ++selection;
    const showAgain = () => openDecision(id, back, expectedTrial);
    const panel = $('trialDecisionDetail'), status = $('trialDecisionReviewStatus');
    $('trialReviewSearch').hidden = detail.hidden = true;
    $('trialDecisionPage').hidden = false;
    $('trialDecisionBack').onclick = () => {
      ++selection;
      $('trialDecisionPage').hidden = true;
      $('trialReviewSearch').hidden = false;
      back();
    };
    panel.replaceChildren();
    status.textContent = '正在读取正式判定…';
    const result = await agentPost('trial_review_rule_decision', {id}, error => {
      if (requested === selection) status.textContent = error;
    });
    if (!result || requested !== selection) return;
    const {decision, trial} = result, p = decision.proposal;
    status.textContent = '';
    const headings = [decision.test_only === true ? 'TEST_ONLY' : '', display(decision.id)].filter(Boolean);
    panel.append(element('h3', headings.join(' · ')),
      element('p', [decision.object_id, decision.condition, decision.criterion, display(decision.created)].join(' · ')),
      element('p', p?.template ? '建议「'+p.template+'」 · '+(p.fingers || []).join('、')+' · '+display(p.source)
        : label(decisionNames, decision.status, '状态未记录')+' · '+display(decision.reason)));
    if (expectedTrial && trial?.id !== expectedTrial) {
      panel.append(element('p', '正式判定与当前试验无法核对，请检查原试验记录。'));
    } else if (trial) {
      const jump = element('button', trial.id);
      jump.onclick = () => openTrial(trial.id, showAgain);
      panel.append(element('p', trial.has_execution ? '有执行证据 · '+label(states, trial.state, '结果未记录')
        : '已建试验 · 未记录动作下发或到位回读'), jump);
    } else if (decision.status === 'recommended') {
      panel.append(element('p', '未执行 · 抓取结果为空'),
        element('p', '未执行原因 · '+display(decision.non_execution_reason)));
    }
    appendReferences(panel, '材质候选参考试验', p?.material_reference_ids, ref => openTrial(ref, showAgain));
    appendReferences(panel, '模板参考试验', p?.template_reference_ids, ref => openTrial(ref, showAgain));
  }
  let comparisonRequest = 0;
  async function comparePolicies() {
    const request = ++comparisonRequest, scope = $('policyScope').value;
    const status = $('policyStatus'), output = $('policyRows');
    output.replaceChildren();
    status.textContent = L('正在读取试验记录…', 'Reading trials…');
    const report = await agentPost('trial_policy_comparison', {scope});
    if (request !== comparisonRequest) return;
    if (!report) { status.textContent = L('读取失败，请重试。', 'Could not load trials. Try again.'); return; }
    const prefix = scope === 'test_only' ? 'TEST_ONLY · ' : '';
    status.textContent = prefix + (report.groups.length
      ? L('策略分组数 ', 'Strategy groups: ') + report.groups.length
      : L('暂无可对照记录', 'No comparable trials')) +
      L(' · 未纳入的记录 ', ' · Excluded records: ') + report.skipped;
    if (report.exclusions.length) {
      const details = element('details');
      details.append(element('summary', L('查看排除明细', 'View exclusion details')));
      const table = element('table'), head = table.createTHead().insertRow();
      head.append(element('th', L('试验编号', 'Trial ID')), element('th', L('排除原因', 'Reason')));
      const body = table.createTBody();
      for (const {id, reasons} of report.exclusions) {
        const row = body.insertRow();
        row.insertCell().append(trialButton(id, 'records'));
        row.insertCell().textContent = reasons.join(' · ');
      }
      details.append(table);
      output.append(details);
    }
    if (!report.groups.length) return;
    const table = element('table'), head = table.createTHead().insertRow();
    for (const title of [L('物体','Object'), L('摆位','Setup'), L('成功判据','Criterion'), L('模式','Mode'),
      L('策略','Policy'), L('成功 / 总数','Success / total'), L('失败','Failed'), L('未知','Unknown'),
      L('掉落场数','Trials with drops'), L('重试总数','Total retries'), L('平均耗时 / 秒','Mean time / s'),
      L('额外人工介入（已填场数）','Interventions (reported trials)'), L('试验编号','Trial IDs')]) {
      head.append(element('th', title));
    }
    const body = table.createTBody();
    for (const group of report.groups) {
      const row = body.insertRow();
      for (const value of [group.object_id, group.condition, group.criterion, L(trialModeName(group.trial_mode), group.trial_mode || 'Unmarked'),
        L(strategy[group.policy], group.policy), group.success + ' / ' + group.total, group.failure, group.unknown])
        row.insertCell().textContent = value;
      for (const [value, recorded] of [[group.dropped, group.dropped_recorded], [group.retries, group.retries_recorded],
        [group.mean_duration_s, group.duration_recorded]]) {
        row.insertCell().textContent = recorded ? value + L('（已填 ', ' (reported ') + recorded + '/' + group.total + L(' 场）', ' trials)')
          : L('未记录','Unreported');
      }
      row.insertCell().textContent = group.interventions_recorded
        ? group.interventions + L(' 次',' times') + ' (' + group.interventions_recorded + '/' + group.total + ')'
        : L('未记录','Unreported');
      const records = element('details'), cell = row.insertCell();
      records.append(element('summary', L('查看编号','View IDs') + ' (' + group.ids.length + ')'));
      for (const id of group.ids) records.append(trialButton(id, 'records'));
      cell.append(records);
    }
    output.prepend(table);
  }
  $('policyCompare').onclick = comparePolicies;
  $('policyScope').onchange = () => { $('policyExportStatus').textContent = ''; comparePolicies(); };
  $('policyExport').onclick = async () => {
    const status = $('policyExportStatus'), scope = $('policyScope').value;
    const save = window.pywebview?.api?.save_policy_comparison;
    if (!save) { status.textContent = '请从抓取工作台.bat打开桌面工作台后导出。'; return; }
    $('policyExport').disabled = true;
    try {
      const reply = await save(scope);
      if (!reply.ok) throw Error(reply.error);
      status.textContent = reply.cancelled ? '已取消导出。' : '已导出 ' + scope + ' · ' + reply.path;
    } catch (err) { status.textContent = err.message; }
    finally { $('policyExport').disabled = false; }
  };
  const preparationForm = $('holdoutPreparationForm'), preparationStatus = $('holdoutPreparationStatus');
  const preparationResult = $('holdoutPreparationResult');
  const referenceRoles = {palm:'手心', elbow:'手肘', single:'单路（未分角色）'};
  let preparationRequest = 0;
  function referenceGroup(group, title) {
    const detail = element('details', '', 'review-summary holdout-item');
    detail.append(element('summary', title + ' · ' + referenceRoles[group.role] + ' · ' + group.detector +
      ' · ' + group.object_count + ' 个不同物体 · ' + group.trials.length + ' 条记录'));
    for (const row of group.trials) {
      const line = element('div', '', 'buttons');
      line.append(element('span', row.object_id), trialButton(row.id));
      detail.append(line);
    }
    return detail;
  }
  function renderPreparation(reply) {
    const nodes = [element('p', '到现场核对三项：当前稳定画面的相机角色、检测器、外观与轮廓宽高比；' +
      '当前控制器基准；当前模板的实测偏移。历史分组用于备采，现场规则仍会按实测条件判定。')];
    nodes.push(element('h4', '材质外观参考'));
    if (!reply.appearance.length) {
      nodes.push(element('p', '第一条参考请换用一个不同编号、材质已知的物体，按相同摆位，用计划使用的相机角色和检测器保存有效起始观测。'));
    }
    for (const group of reply.appearance) {
      nodes.push(referenceGroup(group, group.material), ...group.hints.map(hint => element('p', hint)));
    }
    nodes.push(element('h4', '模板成功参考（有实际执行证据）'));
    if (!reply.templates.length) {
      nodes.push(element('p', '请用其他已知材质物体，在相同摆位实际执行一次已核验模板，' +
        '保存控制器基准和模板偏移，并按所填成功判据记录成功。'));
    }
    for (const group of reply.templates) {
      const detail = referenceGroup(group, group.material + ' · ' + group.template);
      const channels = values => Object.entries(values).map(([channel, value]) => channel + '=' + value).join('、');
      detail.append(element('p', '记录基准 ' + channels(group.baseline) + ' · 记录偏移 ' + channels(group.offsets)));
      nodes.push(detail);
      if (group.hint) nodes.push(element('p', group.hint));
    }
    preparationResult.replaceChildren(...nodes);
    preparationResult.hidden = false;
  }
  preparationForm.oninput = () => {
    ++preparationRequest;
    preparationStatus.textContent = '';
    preparationResult.hidden = true;
  };
  preparationForm.onsubmit = async event => {
    event.preventDefault();
    const request = ++preparationRequest;
    preparationResult.hidden = true;
    preparationStatus.textContent = '正在读取其他物体的正式参考记录…';
    const inputs = Object.fromEntries(new FormData(preparationForm));
    const reply = await agentPost('trial_holdout_preparation', inputs);
    if (request !== preparationRequest) return;
    if (!reply) { preparationStatus.textContent = '查询失败，请核对物体编号、摆位和成功判据。'; return; }
    preparationStatus.textContent = '其他物体参考记录 ' + reply.reference_count + ' 条 · ' +
      reply.object_count + ' 个不同物体';
    renderPreparation(reply);
  };
  function renderReplay(rows) {
    $('holdoutReplay').replaceChildren(...rows.map(row => {
      const panel = element('section', '', 'review-summary holdout-item');
      const title = element('div', '', 'review-toolbar');
      title.append(element('h4', display(row.condition) + ' · ' + display(row.criterion)), trialButton(row.id));
      panel.append(title);
      if (row.gaps.length) {
        panel.append(element('p', '无法回放，缺少或无效：' + row.gaps.join('、')));
      } else if (!row.proposal.template) {
        panel.append(element('p', '拒判 · ' + row.reason));
      } else {
        const p = row.proposal, [success, total] = p.evidence[p.template];
        panel.append(element('p', '建议「' + p.template + '」 · ' + p.fingers.join('、')),
          element('p', label(roleNames, row.role, '角色未知') + ' · ' + p.source + ' · 材质候选「' +
            p.visual_material_candidate + '」 · 其他物体成功 ' + success + '/' + total));
      }
      const outcome = label(states, row.state, '状态未记录');
      const dropped = row.dropped === true ? ' · 掉落' : '';
      panel.append(element('p', '原记录核对 · ' + trialModeName(row.trial_mode) + ' · 人工材质 ' + display(row.material) + ' · ' +
        label(strategy, row.policy, '策略未记录') + ' · 模板 ' + display(row.template) + ' · ' + outcome + dropped,
        'muted'));
      return panel;
    }));
  }
  function renderComparison(groups, testOnly) {
    const rows = groups.map(group => {
      const panel = element('section', '', 'review-summary holdout-item');
      panel.append(element('h4', (testOnly ? 'TEST_ONLY · ' : '') + trialModeName(group.trial_mode) + ' · ' + group.condition + ' · ' + group.criterion));
      const wrap = element('div', '', 'holdout-table'), table = element('table');
      const header = table.createTHead().insertRow();
      for (const title of ['实际策略', '成功 / 总数', '未知结果', '掉落', '试验编号']) {
        const heading = element('th', title);
        heading.scope = 'col';
        header.append(heading);
      }
      const body = table.createTBody();
      for (const policy of ['fixed', 'rule']) {
        const side = group[policy], row = body.insertRow(), name = element('th', strategy[policy]);
        name.scope = 'row';
        row.append(name);
        row.insertCell().textContent = side.total ? side.success + ' / ' + side.total : '缺' + strategy[policy] + '试验';
        row.insertCell().textContent = side.total ? side.unknown : '—';
        row.insertCell().textContent = !side.total ? '—' : side.drop_unknown === side.total ? '未记录' :
          side.dropped + (side.drop_unknown ? '（未记录 ' + side.drop_unknown + '）' : '');
        const links = row.insertCell();
        links.append(...side.ids.map(id => trialButton(id)));
      }
      wrap.append(table);
      panel.append(wrap);
      return panel;
    });
    if (!groups.some(group => group.trial_mode === 'holdout')) {
      rows.unshift(element('p', '暂无有执行记录的严格留出试验。'));
    }
    $('holdoutComparison').replaceChildren(...rows);
  }
  function nonExecutionEditor(row) {
    const form = element('form', '', 'buttons');
    const caption = element('label', '未执行原因 ');
    const input = element('input');
    input.required = true;
    input.maxLength = 240;
    input.value = row.non_execution_reason ?? '';
    caption.append(input);
    const button = element('button', '保存未执行原因');
    const status = element('span', '', 'muted');
    status.setAttribute('role', 'status');
    form.append(caption, button, status);
    form.onsubmit = async event => {
      event.preventDefault();
      if (button.disabled) return;
      if (!input.value.trim()) {
        status.textContent = '请填写未执行原因。';
        return;
      }
      button.disabled = input.disabled = true;
      status.textContent = '正在保存…';
      const reply = await agentPost('trial_save_rule_non_execution',
        {rule_decision_id:row.id, non_execution_reason:input.value},
        error => { status.textContent = error; });
      if (reply) {
        input.value = reply.decision.non_execution_reason;
        status.textContent = '已保存 · ' + row.id;
      }
      button.disabled = input.disabled = false;
    };
    return form;
  }
  const decisionSearch = $('holdoutDecisionSearch');
  $('holdoutDecisionFind').onsubmit = event => {
    event.preventDefault();
    openPage('holdout');
    openDecision(decisionSearch.value.trim(), () => { page.hidden = true; holdout.hidden = false; });
  };
  function renderFieldRule(groups) {
    const rows = groups.map(group => {
      const panel = element('section', '', 'review-summary holdout-item');
      const {executed} = group;
      panel.append(element('h4', group.condition + ' · ' + group.criterion),
        element('p', '规则拒判 / 有效正式判定 · ' + (group.valid ? group.refused + ' / ' + group.valid : '暂无数据')),
        element('p', '抓取成功 / 有执行证据的试验 · ' + (executed.total ? executed.success + ' / ' + executed.total : '暂无数据')));
      if (executed.ids.length) {
        const links = element('div', '', 'buttons');
        links.append(...executed.ids.map(id => trialButton(id)));
        panel.append(links);
      }
      for (const row of group.decisions) {
        const detail = element('details');
        detail.dataset.decisionId = row.id;
        detail.append(element('summary', decisionNames[row.status] + ' · ' + row.created + ' · ' + row.id));
        const p = row.proposal;
        detail.append(element('p', p?.template ? '建议「' + p.template + '」 · ' + p.fingers.join('、') : row.reason));
        const refs = [...new Set([...(p?.material_reference_ids || []), ...(p?.template_reference_ids || [])])];
        if (refs.length) {
          const links = element('div', '', 'buttons');
          links.append(element('span', '参考试验'), ...refs.map(id => trialButton(id)));
          detail.append(links);
        }
        if (row.trial_link_conflict) {
          detail.append(element('p', '同一判定对应多个试验，请核对原始记录。'));
        } else if (row.trial_id) {
          detail.append(element('p', '关联试验 · ' + label(states, row.trial_state, '未记录动作下发或到位回读')), trialButton(row.trial_id));
        } else if (row.status === 'recommended') {
          detail.append(element('p', '未执行 · 抓取结果为空'), nonExecutionEditor(row));
        }
        panel.append(detail);
      }
      return panel;
    });
    $('holdoutFieldRule').replaceChildren(...(rows.length ? rows : [element('p', '规则拒判与抓取成功 · 暂无数据')]));
  }
  async function loadHoldoutObjects() {
    const request = ++holdoutRequest;
    const issueStatus = $('holdoutDecisionReadStatus'), issueList = $('holdoutDecisionReadIssues');
    results.hidden = true;
    objects.disabled = true;
    holdoutStatus.textContent = '正在读取历史物体…';
    issueStatus.textContent = '正在检查判定文件…';
    issueList.hidden = true;
    const reply = await agentPost('trial_evaluation_objects');
    if (request !== holdoutRequest) return;
    entries = reply?.objects || [];
    objects.replaceChildren(new Option('选择有历史记录的物体', ''), ...entries.map((row, index) =>
      new Option((row.test_only ? 'TEST_ONLY · ' : '') + row.object_id + ' · ' + row.count + ' 场试验 · ' + row.decision_count + ' 次登记', index)));
    objects.disabled = !entries.length;
    holdoutStatus.textContent = !reply ? '无法读取历史记录。' : entries.length ? '' : '暂无带物体编号的试验或判定。';
    const issues = reply?.decision_read_issues ?? [];
    issueStatus.textContent = !reply ? '无法检查判定文件。' : issues.length ?
      '发现 ' + issues.length + ' 条读取异常。可到当前记录目录下的 rule_decisions 查找原文件。' :
      '未发现判定文件读取异常。';
    issueList.querySelector('tbody').replaceChildren(...issues.map(({filename, reason}) => {
      const row = element('tr');
      row.append(element('td', filename), element('td', reason));
      return row;
    }));
    issueList.hidden = !issues.length;
  }
  $('holdoutDecisionReadRefresh').onclick = loadHoldoutObjects;
  $('holdoutEnter').onclick = () => {
    $('debugMenu').hidden = true;
    holdout.hidden = false;
    return loadHoldoutObjects();
  };
  $('holdoutBack').onclick = () => {
    ++holdoutRequest;
    holdout.hidden = true;
    $('debugMenu').hidden = false;
  };
  objects.onchange = async () => {
    const request = ++holdoutRequest;
    results.hidden = true;
    holdoutStatus.textContent = '';
    if (objects.value === '') return;
    const {object_id, test_only} = entries[Number(objects.value)];
    holdoutStatus.textContent = '正在回放保存的观测…';
    const reply = await agentPost('trial_evaluate_holdout', {object_id, test_only});
    if (request !== holdoutRequest) return;
    if (!reply) { holdoutStatus.textContent = '无法评测所选物体。'; return; }
    holdoutStatus.textContent = (reply.test_only ? 'TEST_ONLY · 隔离验收数据 · ' : '') +
      reply.object_id + ' · ' + reply.replay.length + ' 场历史试验';
    renderReplay(reply.replay);
    renderComparison(reply.comparison, reply.test_only);
    renderFieldRule(reply.field_rule);
    results.hidden = false;
  };
})();

(() => {
  const page = $('handDebugPage'), menu = $('debugMenu'), grid = $('handServoGrid'), entry = $('handDebugEntry'),
        slider = $('handDebugSlider'), message = $('handDebugMessage'), status = $('handDebugStatus'),
        badge = $('handDebugChannel'), speed = $('handDebugSpeed'), liveBox = $('handDebugLive');
  let selected = 'index', mode = 'offset', snapSel = null, historyKey = '';
  let debugConnection = null;
  const live = {timer:null, next:null, lastAt:0, lastError:'', busy:false};
  const LIVE_INTERVAL_MS = 120;

  function syncSlider() {
    const value = Number(entry.value) || 0;
    if (document.activeElement !== entry) slider.value = Math.max(-20000, Math.min(20000, value));
    slider.style.setProperty('--fill', (slider.value - slider.min) / (slider.max - slider.min) * 100 + '%');
  }

  function quietPost(action, args) {
    // Live drag: post without agentPost's per-failure toast; show each distinct
    // error once so dragging while disconnected does not flood popups.
    if (!state) return Promise.resolve(null);
    return fetch('/api/do', {method:'POST', headers:{'Content-Type':'application/json', 'X-Workbench-Token':state.token},
      body: JSON.stringify({action, ...args})}).then(r => r.json()).then(body => {
        if (!body.ok) {
          if (body.error && body.error !== live.lastError) { live.lastError = body.error; toast(body.error, true); }
          return null;
        }
        live.lastError = '';
        return body;
      }).catch(() => null);
  }

  function buildGrid(channels) {
    const frag = document.createDocumentFragment();
    for (const c of channels) {
      const card = document.createElement('div');
      card.className = 'hand-servo';
      card.dataset.channel = c.name;
      card.innerHTML = `<h4>${c.label} · ID${c.servo_id}</h4>` +
        `<div class="kv"><span>相对</span><strong data-role="pos">--</strong></div>` +
        `<div class="kv"><span>基准</span><span data-role="base">--</span></div>` +
        `<button>选中调试</button>`;
      card.querySelector('button').onclick = () => {
        if (selected !== c.name) cancelLive();
        selected = c.name;
        renderSelection();
      };
      frag.appendChild(card);
    }
    grid.replaceChildren(frag);
    renderSelection();
  }

  function renderSelection() {
    for (const card of grid.children) card.classList.toggle('selected', card.dataset.channel === selected);
    const meta = (state.hand_bench?.channels || []).find(c => c.name === selected);
    badge.textContent = meta ? `${meta.label} · ID${meta.servo_id}` : selected;
  }

  function renderHistory(history) {
    if (snapSel && !(history[snapSel.kind] || []).some(item => item.id === snapSel.snapshot_id)) {
      snapSel = null;
    }
    const key = JSON.stringify([history, snapSel]);
    if (key === historyKey) return;
    historyKey = key;
    for (const kind of ['auto', 'manual']) {
      const list = $(kind === 'auto' ? 'handSnapAuto' : 'handSnapManual');
      const items = history[kind] || [];
      list.replaceChildren(...(items.length ? items.map(item => {
        const li = document.createElement('li');
        li.textContent = `${item.time} · ${Object.values(item.positions).join(' / ')}`;
        li.classList.toggle('selected', Boolean(snapSel && snapSel.kind === kind && snapSel.snapshot_id === item.id));
        li.onclick = () => { snapSel = {kind, snapshot_id: item.id}; renderHistory(history); };
        return li;
      }) : [Object.assign(document.createElement('li'), {textContent: kind === 'auto' ? '（暂无快照；连接后保存）' : '（暂无快照；连接后保存）', className: 'muted'})]));
    }
  }

  window.renderHandDebug = function(h) {
    if (!h) return;
    if (debugConnection !== h.connection || !h.connected || h.stopped) disarmLive();
    debugConnection = h.connection;
    $('handDebugZero').disabled = !h.connected || !h.connection || h.stopped || Boolean(h.pending);
    if (!grid.childElementCount && h.channels) buildGrid(h.channels);
    renderSelection();
    status.textContent = !h.connected ? '未连接软体手；请到「实机抓取」页刷新串口并「连接并读基准」。'
      : (stopStatus(h) || '已连接 · 基准调试可用');
    const feedback = h.feedback || {}, bases = h.bases || {};
    for (const card of grid.children) {
      const name = card.dataset.channel;
      const pos = card.querySelector('[data-role="pos"]'), base = card.querySelector('[data-role="base"]');
      pos.textContent = name in feedback ? feedback[name] : '--';
      base.textContent = name in bases ? bases[name] : '--';
    }
    renderHistory(h.base_history || {});
  };

  $('handDebugEnter').onclick = () => { menu.hidden = true; page.hidden = false; };
  $('handDebugBack').onclick = () => { disarmLive(); page.hidden = true; menu.hidden = false; };
  $('handModeOffset').onclick = () => { cancelLive(); mode = 'offset'; $('handModeOffset').classList.add('primary'); $('handModeAbsolute').classList.remove('primary'); };
  $('handModeAbsolute').onclick = () => { cancelLive(); mode = 'absolute'; $('handModeAbsolute').classList.add('primary'); $('handModeOffset').classList.remove('primary'); };
  slider.addEventListener('input', () => {
    entry.value = slider.value;
    syncSlider();
    if (!liveBox.checked || !debugConnection || state?.hand_bench?.stopped) return;
    live.next = {name:selected, mode, value:slider.value, speed:speed.value, connection:debugConnection};
    scheduleLive();
  });
  entry.addEventListener('input', syncSlider);
  function cancelLive() {
    clearTimeout(live.timer);
    live.timer = null;
    live.next = null;
  }
  function disarmLive() { cancelLive(); liveBox.checked = false; }
  liveBox.onchange = () => {
    if (!liveBox.checked) cancelLive();
    else if (!debugConnection || state?.hand_bench?.stopped) {
      disarmLive();
      toast('请先连接并核对软体手状态', true);
    }
  };
  for (const nav of document.querySelectorAll('.nav')) nav.addEventListener('click', disarmLive);
  for (const id of ['handDisconnect','handEstop']) $(id).addEventListener('click', disarmLive);
  window.addEventListener('pagehide', disarmLive);
  document.addEventListener('visibilitychange', () => { if (document.hidden) disarmLive(); });
  window.handServiceUnavailable = () => {
    disarmLive();
    debugConnection = null;
    status.textContent = $('handStatus').textContent = '工作台连接中断，软体手状态待核对';
  };
  function scheduleLive() {
    if (!live.next || live.busy || live.timer !== null) return;
    const delay = Math.max(0, live.lastAt + LIVE_INTERVAL_MS - Date.now());
    live.timer = setTimeout(liveSend, delay);
  }
  async function liveSend() {
    live.timer = null;
    const command = live.next;
    live.next = null;
    if (!command || command.connection !== debugConnection || !liveBox.checked ||
        document.hidden || page.hidden || $('debugCenter').hidden) return;
    live.busy = true;
    live.lastAt = Date.now();
    try {
      await quietPost('hand_debug_move', command);
    } finally {
      live.busy = false;
      scheduleLive();
    }
  }
  async function runDebug() {
    cancelLive();
    const reply = await agentPost('hand_debug_move', {name:selected, mode, value:entry.value, speed:speed.value, connection:debugConnection});
    if (reply) message.textContent = '已发送目标。';
  }
  $('handDebugRun').onclick = runDebug;
  $('handDebugZero').onclick = async () => {
    cancelLive();
    entry.value = mode === 'offset' ? '0' : String(state.hand_bench?.bases?.[selected] ?? 0);
    syncSlider();
    const reply = await agentPost('hand_debug_reset', {name: selected, connection: debugConnection});
    if (reply) message.textContent = '已发送复位目标（回到基准）。';
  };
  for (const btn of document.querySelectorAll('[data-hstep]')) {
    btn.onclick = () => {
      entry.value = String((parseInt(entry.value, 10) || 0) + Number(btn.dataset.hstep));
      syncSlider();
      runDebug();
    };
  }
  $('handDebugRead').onclick = async () => {
    const reply = await agentPost('hand_debug_read');
    if (reply) message.textContent = '只读位置完成。';
  };
  $('handBaseHere').onclick = async () => {
    const reply = await agentPost('hand_base_here', {name: selected});
    if (reply) message.textContent = reply.message || '基准已记为当前位置。';
  };
  $('handBaseApply').onclick = async () => {
    const reply = await agentPost('hand_base_set', {name: selected, value: entry.value});
    if (reply) message.textContent = reply.message || '基准已更新。';
  };
  $('handBaseRestore').onclick = async () => {
    const reply = await agentPost('hand_base_restore', {name: selected});
    if (reply) message.textContent = reply.message || '基准已恢复为启动基准。';
  };
  $('handRebase').onclick = async () => {
    if (!confirm('把六路当前位置记为本连接新基准？已采集姿态会全部失效。')) return;
    const reply = await agentPost('hand_rebase');
    if (reply) message.textContent = reply.message || '基准已重设为当前姿态。';
  };
  for (const btn of document.querySelectorAll('[data-hsnap]')) {
    btn.onclick = async () => {
      const reply = await agentPost('hand_snapshot_save', {kind: btn.dataset.hsnap});
      if (reply) message.textContent = reply.message || '快照已保存。';
    };
  }
  $('handSnapRestore').onclick = async () => {
    if (!snapSel) { toast('请先在列表中选中一条快照', true); return; }
    const reply = await agentPost('hand_snapshot_restore', snapSel);
    if (reply) message.textContent = reply.message || '快照已恢复。';
  };
  $('handSnapDelete').onclick = async () => {
    if (!snapSel) { toast('请先在列表中选中一条快照', true); return; }
    const selection = snapSel;
    const reply = await agentPost('hand_snapshot_delete', selection);
    if (reply) {
      message.textContent = reply.message || '快照已删除。';
      if (snapSel === selection) snapSel = null;
    }
  };
})();

(() => {
  const page = $('graspReplayPage'), form = $('graspReplayForm'), input = $('graspReplayFile');
  const status = $('graspReplayStatus'), result = $('graspReplayResult');
  const previous = $('graspReplayPrevious'), next = $('graspReplayNext');
  const originals = $('graspReplayOriginals'), evidenceStatus = $('graspReplayEvidenceStatus');
  const openEvidence = $('graspReplayOpenEvidence');
  let request = 0, rows = [], index = 0, source = '', documentData, trialPath;
  let evidenceRequest = 0;
  const syncForm = $('trialSyncForm'), syncStatus = $('trialSyncStatus'), syncResult = $('trialSyncResult');
  const syncSaved = $('trialSyncSaved'), syncEvidence = $('trialSyncEvidence'), syncBatch = $('trialSyncBatch');
  const sampleButton = $('graspReplaySample'), practiceButton = $('trialSyncPractice');
  let syncTrial, syncRequest = 0;

  function clearSync() {
    ++syncRequest;
    syncTrial = null;
    syncForm.hidden = true;
    syncForm.reset();
    for (const control of syncForm.elements) control.disabled = false;
    practiceButton.hidden = true;
    syncSaved.replaceChildren();
    syncEvidence.replaceChildren();
    syncResult.textContent = '';
    syncStatus.textContent = '请选择已结束试验的 trial.json。';
  }

  function showSyncEvidence(reply) {
    const {camera, feedback} = reply;
    const title = {palm: '手心', elbow: '手肘', single: '单路'}[camera.role];
    const cameraInfo = document.createElement('p'), sampleInfo = document.createElement('p');
    const image = document.createElement('img');
    cameraInfo.textContent = title + ' · 原帧 ' + camera.frame + ' · 本机收帧 ' + camera.received_s + ' 秒';
    image.alt = title + '原帧 ' + camera.frame;
    image.style.maxWidth = '100%';
    image.src = camera.image;
    sampleInfo.textContent = '试验第 ' + feedback.event_number + ' 条事件 · 样本第 ' + feedback.sample_number +
      ' 条 · ' + feedback.source + ' / ' + feedback.clock_id + ' · 外部原始时间 ' + feedback.timestamp +
      ' ' + feedback.time_unit + ' · 试验相对时间 ' + feedback.elapsed_s + ' 秒 · ' +
      feedback.channel + ' · ' + feedback.value + ' ' + feedback.unit;
    syncEvidence.replaceChildren(cameraInfo, image, sampleInfo);
  }

  function showSyncReport(reply) {
    syncTrial = reply.trial_id;
    syncBatch.replaceChildren(...reply.batches.map(batch => {
      const option = new Option('第 ' + batch.event_number + ' 条事件 · ' + batch.source +
        ' · ' + batch.count + ' 条样本', batch.event_number);
      option.dataset.count = batch.count;
      return option;
    }));
    syncBatch.onchange();
    syncForm.hidden = reply.pairs.length === 2 || !reply.batches.length;
    syncStatus.textContent = '试验 ' + syncTrial + (reply.batches.length ? '' : ' · 没有可选的外部反馈样本');
    const intervals = reply.intervals;
    if (intervals) {
      const ms = Number(intervals.difference_ms);
      const absolute = Math.abs(ms).toLocaleString('zh-CN', {maximumFractionDigits: 6, useGrouping: false});
      const result = ms === 0 ? '两者间隔相同' : '外部' + (ms > 0 ? '多 ' : '少 ') + absolute + ' 毫秒';
      syncResult.textContent = '本机收帧经过 ' + Number(intervals.local_s).toFixed(3) +
        ' 秒 · 外部时钟经过 ' + Number(intervals.external_s).toFixed(3) +
        ' 秒 · 外部减本机 ' + (ms > 0 ? '+' : ms < 0 ? '−' : '') + absolute + ' 毫秒（' + result + '）';
    } else {
      syncResult.textContent = reply.pairs.length ? '已保存一组，还需要第二个事件。' : '';
    }
    syncSaved.replaceChildren(...reply.pairs.map((pair, index) => {
      const button = document.createElement('button');
      button.textContent = '回查「' + pair.name + '」';
      button.onclick = () => syncPost('open', {index});
      return button;
    }));
  }

  async function syncPost(operation, fields = {}) {
    const current = ++syncRequest;
    const controls = [...syncForm.elements, ...syncSaved.querySelectorAll('button')];
    controls.forEach(control => control.disabled = true);
    syncEvidence.replaceChildren();
    syncStatus.textContent = '正在读取同步事件…';
    const reply = await agentPost('trial_sync_events', {operation, trial_path: trialPath, ...fields}, message => {
      if (current === syncRequest) syncStatus.textContent = message;
    });
    if (current !== syncRequest) return;
    controls.forEach(control => control.disabled = false);
    if (!reply) return;
    if (operation === 'preview' || operation === 'open') {
      syncStatus.textContent = '试验 ' + syncTrial;
      showSyncEvidence(reply);
    } else {
      if (operation === 'save') syncForm.reset();
      showSyncReport(reply);
    }
  }

  function syncPair() {
    if (!$('trialSyncFrame').reportValidity() || !syncBatch.reportValidity() ||
        !$('trialSyncSample').reportValidity()) return null;
    return {trial_id: syncTrial, name: $('trialSyncName').value, role: $('trialSyncRole').value,
      frame: $('trialSyncFrame').valueAsNumber, event_number: Number(syncBatch.value),
      sample_number: $('trialSyncSample').valueAsNumber};
  }
  syncBatch.onchange = () => {
    const sample = $('trialSyncSample');
    sample.max = syncBatch.selectedOptions[0]?.dataset.count || '';
  };
  $('trialSyncPreview').onclick = () => {
    const pair = syncPair();
    if (pair) syncPost('preview', {pair});
  };
  syncForm.onsubmit = event => {
    event.preventDefault();
    const pair = syncPair();
    if (pair) syncPost('save', {pair});
  };

  function clearEvidence() {
    ++evidenceRequest;
    originals.replaceChildren();
    evidenceStatus.textContent = '';
    openEvidence.disabled = false;
  }

  function reset() {
    ++request;
    rows = [];
    documentData = null;
    trialPath = null;
    $('graspReplayTrialPath').textContent = '';
    clearEvidence();
    clearSync();
    result.hidden = true;
    status.textContent = '';
  }
  function render() {
    clearEvidence();
    const row = rows[index];
    status.textContent = source + ' · 第 ' + (index + 1) + ' / ' + rows.length + ' 步';
    $('graspReplayStage').textContent = row.stage;
    $('graspReplayTime').textContent = (row.event_number === null ? '缺少事件' : '第 ' + row.event_number + ' 条事件') +
      ' · ' + (row.elapsed_s === null ? '无可用事件时间' : '试验开始后 ' + row.elapsed_s + ' 秒');
    const evidence = row.evidence.length ? row.evidence.map(item => item.label + ' · ' + item.text) : ['无可用标注'];
    $('graspReplayEvidence').replaceChildren(...evidence.map(text => {
      const item = document.createElement('li');
      item.textContent = text;
      return item;
    }));
    $('graspReplayReason').textContent = row.decision + ' · ' + row.reason;
    previous.disabled = index === 0;
    next.disabled = index + 1 >= rows.length;
    openEvidence.disabled = row.event_number === null || row.elapsed_s === null;
    result.hidden = false;
  }

  async function openSample(practice) {
    reset();
    const current = request;
    syncStatus.textContent = '正在打开离线样例…';
    const reply = await agentPost('grasp_offline_sample', {practice}, error => {
      if (current === request) syncStatus.textContent = error;
    });
    if (!reply || current !== request) return;
    trialPath = reply.path;
    $('graspReplayTrialPath').textContent = (practice ? 'TEST_ONLY 练习副本 · ' : 'TEST_ONLY 离线样例 · ') + trialPath;
    showSyncReport(reply);
    practiceButton.hidden = practice;
  }
  sampleButton.onclick = () => openSample(false);
  practiceButton.onclick = () => {
    showReplay(false);
    return openSample(true);
  };

  $('graspReplayChooseTrial').onclick = async () => {
    const choose = window.pywebview?.api?.choose_recording_review_file;
    if (!choose) {
      syncStatus.textContent = '请从抓取工作台.bat 打开桌面工作台选择试验文件';
      return;
    }
    const current = request;
    try {
      const path = await choose('grasp_trial');
      if (!path || current !== request) return;
      trialPath = path;
      $('graspReplayTrialPath').textContent = path;
      if (rows.length) render();
      clearSync();
      await syncPost('load');
    } catch (error) {
      if (current === request) syncStatus.textContent = '无法选择试验文件：' + error.message;
    }
  };
  openEvidence.onclick = async () => {
    clearEvidence();
    const current = evidenceRequest, eventNumber = rows[index].event_number;
    openEvidence.disabled = true;
    evidenceStatus.textContent = '正在读取原始证据…';
    const reply = await agentPost('grasp_flow_evidence',
      {document: documentData, event_number: eventNumber, trial_path: trialPath}, error => {
        if (current === evidenceRequest) evidenceStatus.textContent = error;
      });
    if (current !== evidenceRequest) return;
    openEvidence.disabled = false;
    if (!reply) return;
    evidenceStatus.textContent = reply.reason || '试验 ' + reply.trial_id;
    if (!reply.evidence) return;
    const cameras = document.createElement('div');
    cameras.className = 'review-grid';
    originals.append(cameras);
    for (const [role, title] of Object.entries({palm:'手心', elbow:'手肘', feedback:'外部反馈'})) {
      const item = reply.evidence[role], section = document.createElement('section');
      section.dataset.role = role;
      const heading = document.createElement('h4'), detail = document.createElement('p');
      heading.textContent = title;
      section.append(heading, detail);
      if (item.reason) {
        detail.textContent = item.reason;
      } else {
        const time = ' · 试验开始后 ' + Number(item.elapsed_s.toFixed(6)) + ' 秒' +
          ' · 与标注相差 ' + Number(item.delta_s.toFixed(6)) + ' 秒';
        if (role === 'feedback') {
          detail.textContent = '试验第 ' + item.event_number + ' 条事件 · 样本第 ' + item.sample_number +
            ' 条' + time + ' · ' + item.source + ' · ' + item.channel + ' · ' + item.value + ' ' + item.unit;
        } else {
          detail.textContent = '原帧 ' + item.frame + ' · 收帧时钟 ' + item.received_s + ' 秒' +
            time + ' · 对时依据：' + item.clock_source;
          const image = document.createElement('img');
          image.alt = title + '原帧 ' + item.frame;
          image.style.maxWidth = '100%';
          image.src = item.image;
          section.append(image);
        }
      }
      (role === 'feedback' ? originals : cameras).append(section);
    }
  };

  function showReplay(quick) {
    for (const view of $('debugCenter').children) view.hidden = view !== page;
    $('quickReplayGuide').hidden = !quick;
    page.querySelector('.replay-import').hidden = quick;
    $('debugCenter').scrollTop = 0;
  }
  $('graspReplayEnter').onclick = () => showReplay(false);
  $('welcomeSample').onclick = () => {
    showReplay(true);
    document.querySelector('[data-page="debugCenter"]').click();
    $('graspReplayBack').focus();
    return openSample(false);
  };
  $('showReplayTools').onclick = () => {
    showReplay(false);
    sampleButton.focus();
  };
  $('graspReplayBack').onclick = () => { reset(); page.hidden = true; $('debugMenu').hidden = false; };
  input.onchange = reset;
  previous.onclick = () => { if (index > 0) { index--; render(); } };
  next.onclick = () => { if (index + 1 < rows.length) { index++; render(); } };
  form.onsubmit = async event => {
    event.preventDefault();
    reset();
    const current = request, file = input.files[0];
    try {
      if (!file || file.size > 14000) throw Error('请选择不超过 14000 字节的 JSON 样例');
      const doc = JSON.parse(await file.text());
      if (current !== request) return;
      const reply = await agentPost('grasp_flow_replay', {document: doc}, error => {
        if (current === request) status.textContent = error;
      });
      if (!reply || current !== request) return;
      documentData = doc;
      ({source, rows} = reply);
      index = 0;
      render();
    } catch (error) {
      if (current === request) status.textContent = '无法读取抓取流程样例：' + error.message;
    }
  };
})();

async function readFeedbackFile(input) {
  const file = input.files[0];
  if (!file || file.size > 14000) throw Error('请选择不超过 14000 字节的 JSON 样本文件');
  const document = JSON.parse(await file.text());
  const batch = document && !Array.isArray(document) && typeof document === 'object' ? document : {samples: document};
  if (Array.isArray(batch.samples)) {
    batch.samples.forEach((row, index) => {
      if (typeof row?.timestamp === 'number' && Math.abs(row.timestamp) > Number.MAX_SAFE_INTEGER) {
        throw Error('第 ' + (index + 1) + ' 条样本的 timestamp 超出可精确导入的数字范围，请改用十进制数字文本');
      }
    });
  }
  const {samples} = batch;
  return Object.hasOwn(batch, 'external_clock') ? {samples, external_clock: batch.external_clock} : {samples};
}
const feedbackForm = $('feedbackPreviewForm');
let feedbackPreviewRequest = 0;
feedbackForm.oninput = () => {
  ++feedbackPreviewRequest;
  $('feedbackPreviewStatus').textContent = '';
  $('feedbackPreviewRows').replaceChildren();
};
feedbackForm.onsubmit = async event => {
  event.preventDefault();
  const request = ++feedbackPreviewRequest, status = $('feedbackPreviewStatus');
  $('feedbackPreviewRows').replaceChildren();
  status.textContent = '正在检查样本…';
  try {
    const source = $('feedbackPreviewSource').value;
    const batch = await readFeedbackFile($('feedbackPreviewFile'));
    if (request !== feedbackPreviewRequest) return;
    const reply = await agentPost('trial_preview_feedback', {...batch, source}, message => {
      if (request === feedbackPreviewRequest) status.textContent = message;
    });
    if (!reply || request !== feedbackPreviewRequest) return;
    const rows = reply.batch.samples;
    status.textContent = reply.batch.source + ' · ' + rows.length + ' 条 · ' + rows[0].elapsed_s +
      ' 至 ' + rows.at(-1).elapsed_s + ' 秒 · 仅离线检查';
    const table = document.createElement('table'), header = table.createTHead().insertRow();
    for (const title of ['相对时刻 / 秒','通道','数值','单位']) {
      const cell = document.createElement('th'); cell.textContent = title; header.append(cell);
    }
    const body = table.createTBody();
    for (const sample of rows) {
      const row = body.insertRow();
      for (const key of ['elapsed_s','channel','value','unit']) row.insertCell().textContent = sample[key];
    }
    $('feedbackPreviewRows').append(table);
  } catch (err) { if (request === feedbackPreviewRequest) status.textContent = err.message; }
};
$('attachFeedback').onclick = async () => {
  const output = $('trialOutput');
  const id = $('trialId').value;
  try {
    const batch = await readFeedbackFile($('feedbackFile'));
    const result = await agentPost('trial_attach_feedback',
      {...batch,id,source:$('feedbackSource').value},
      message => { output.textContent = message; });
    if (result) output.textContent = JSON.stringify(result,null,2);
  } catch (err) {
    output.textContent = err.message;
    toast(err.message,true);
  }
};
$('handPorts').onclick = async () => {
  const result = await agentPost('hand_ports');
  if (!result) return;
  $('handPort').replaceChildren(...result.ports.map(port => new Option(port, port)));
  if (!result.ports.length) $('handOutput').textContent = '未发现串口。接入软体手控制板，确认驱动后再刷新。';
};
for (const [id, action] of Object.entries({handConnect:'hand_connect',handRead:'hand_read',handCapture:'hand_capture',handRegister:'hand_register_endpoint',handPlay:'hand_play',handEstop:'hand_estop',handDisconnect:'hand_disconnect'})) {
  $(id).onclick = async () => {
    const name = $('handPose').value.trim();
    let confirmed = false, reviewed;
    if (action === 'hand_play') {
      reviewed = await reviewHandPose(name);
      confirmed = Boolean(reviewed);
    }
    if (action === 'hand_register_endpoint') confirmed = confirm('已核对所选手指及本连接基准与端点实测时一致，登记「'+name+'」？');
    if (['hand_play','hand_register_endpoint'].includes(action) && !confirmed) return;
    const result = await agentPost(action, {port:$('handPort').value, name, owner, confirmed, reviewed, endpoint:$('handEndpoint').value,
      fingers:Array.from($('poseFingers').querySelectorAll('input:checked'), el=>el.value)});
    if (result) $('handOutput').textContent = JSON.stringify(result.baseline || result.plan || result.feedback || result.torque_off || result.hand, null, 2);
  };
}
