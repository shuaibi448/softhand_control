'use strict';
const $ = id => document.getElementById(id);
const lang = 'zh';
let state = null, frozen = null, points = [], image = new Image(), frameSequence = -1, fetching = false, timer = null, initialized = false;
let checkpointRole = null;
const ctx = $('view').getContext('2d');
const L = (zh, en) => lang === 'zh' ? zh : en;
const chineseText = value => String(value ?? '').split(' / ')[0];
function visionControls() {
  $('yoloOptions').hidden = $('detector').value !== 'yolo';
  $('colour').disabled = $('detector').value === 'yolo';
}
function translate() {
  document.documentElement.lang = lang === 'zh' ? 'zh-CN' : 'en';
  document.querySelectorAll('[data-zh]').forEach(el => {el.textContent = el.dataset[lang];});
  document.title = L('物体抓取工作台','Object grasp workbench');
  render();
}
function toast(text, error=false) {
  $('toast').textContent = chineseText(text); $('toast').className = error ? 'error' : ''; $('toast').hidden = false;
  clearTimeout(timer); timer = setTimeout(() => {$('toast').hidden = true;}, 5000);
}
async function act(action, args={}) {
  if (!state) {toast(L('正在连接本机服务','Connecting to local service'),true); return false;}
  try {
    const response = await fetch('/api/do',{method:'POST',headers:{'Content-Type':'application/json','X-Workbench-Token':state.token},body:JSON.stringify({action,...args})});
    const body = await response.json();
    if (!response.ok || !body.ok) throw Error(body.error || L('操作失败','Action failed'));
    clearTimeout(timer); $('toast').hidden = true;
    if (body.path) {
      const target=action.startsWith('intrinsics_')?'calSavePath':action==='capabilities_save'?'capSavePath':action==='dual_record'?'dualRecordPath':'savePath';
      $(target).textContent=body.path;toast(L('已保存','Saved'));
    }
    await poll(); return true;
  } catch (error) {toast(error.message,true); return false;}
}
function cancelPick() {
  frozen = null; points = []; frameSequence = -1; $('cancelPick').hidden = true;
  $('view').closest('.video-wrap').classList.remove('picking'); render();
}
function beginPick(mode) {
  if (!state?.frame_fresh || !state.jpeg) return;
  frozen = {mode, epoch:state.epoch, size:state.image_size.slice(), revision:state.calibration?.revision};
  points = []; image.onload = draw; image.src = `data:image/jpeg;base64,${state.jpeg}`;
  $('cancelPick').hidden = false; $('view').closest('.video-wrap').classList.add('picking'); render();
  $('view').scrollIntoView({block:'center'});
}
function draw() {
  const canvas = $('view');
  if (!image.naturalWidth) return;
  canvas.width = image.naturalWidth; canvas.height = image.naturalHeight;
  ctx.drawImage(image,0,0);
  ctx.strokeStyle = '#7C9CFF'; ctx.fillStyle = '#7C9CFF'; ctx.lineWidth = Math.max(2,canvas.width/400);
  const scale = Math.max(1,canvas.width/800); ctx.font = `${18*scale}px sans-serif`;
  points.forEach(([x,y],i) => {ctx.beginPath(); ctx.arc(x,y,5*scale,0,Math.PI*2); ctx.fill(); ctx.fillText(String(i+1),x+8*scale,y-8*scale);});
  if (points.length > 1) {ctx.beginPath(); points.forEach(([x,y],i) => i ? ctx.lineTo(x,y) : ctx.moveTo(x,y)); if(points.length===4)ctx.closePath(); ctx.stroke();}
}
function render() {
  const count = frozen?.mode === 'check' ? 1 : 4;
  $('pointCount').textContent = frozen ? L(`已选 ${points.length}/${count} 点（画面已冻结）`,`${points.length}/${count} points (frozen image)`) : '';
  $('applyCalibration').disabled = !state?.frame_fresh || frozen?.mode !== 'corners' || points.length !== 4;
  $('applyCheck').disabled = !state?.frame_fresh || frozen?.mode !== 'check' || points.length !== 1;
  if (!state) return;
  $('welcomeSample').disabled = !state.token;
  const s = state, obs = s.observation, location = s.location;
  if(window.renderDual)window.renderDual(s);
  if(window.renderAgent)window.renderAgent(s);
  if(window.renderCalReadiness)window.renderCalReadiness();
  if (!initialized) {
    $('source').value = 'camera';
    $('camera').value = s.camera ?? 0;
    $('cameraLabel').hidden = false;
    $('detector').value = s.detector;
    $('targetClass').value = s.target_class;
    $('cameraCalibration').value = s.camera_calibration;
    $('markerSize').value = s.marker_size_mm ?? '';
    visionControls();
    initialized = true;
  }
  window.renderCameraPreferences?.(s);
  $('colour').value = s.colour;
  $('activeDetector').textContent = s.detector === 'yolo' ? `YOLO · ${s.target_class}` : 'HSV';
  $('detectorDescription').textContent = s.detector === 'yolo' ? L('按模型类别识别物体；显示类别、框中心与置信度。','Detect objects by model class; show label, box centre and confidence.') : L('识别红、绿、蓝色区域；不进行通用物体类别识别。','Detect red, green or blue regions; not general semantic object recognition.');
  $('detectorState').textContent = s.detector === 'yolo' ? !s.model_classes.length && s.running ? L('正在加载YOLO模型…','Loading YOLO model…') : L('YOLO物体框中心用于初步定位，不是已求出的抓取接触点。','YOLO box centres are preliminary observations, not solved grasp contact points.') : L('当前为颜色区域检测。','Using colour region detection.');
  const classKey = s.model_classes.join(',');
  if ($('modelClasses').dataset.key !== classKey) {
    $('modelClasses').dataset.key = classKey;
    $('modelClasses').replaceChildren(...s.model_classes.map(name=>{const option=document.createElement('option');option.value=name;return option;}));
  }
  const markerRows = s.markers.map(marker=>{
    const row=document.createElement('div');row.className='kv';
    const key=document.createElement('span'),value=document.createElement('span');
    key.textContent=`ID ${marker.id}`; value.textContent=`XYZ ${marker.camera_xyz_mm.join(', ')} mm`;
    row.append(key,value);return row;
  });
  $('markerResults').replaceChildren(...markerRows);
  if (!markerRows.length) $('markerResults').textContent = !s.camera_calibration ? L('未启用测距：等待新实测标定。','Ranging disabled: awaiting new measured calibration.') : L('暂无新鲜有效标记。','No fresh valid markers.');
  $('sourceBadge').textContent = s.source === 'camera' ? L('相机画面','Live camera') : L('尚未开始','Not started');
  if(s.dual?.active)$('sourceBadge').textContent=L('双路观察','Dual capture');
  $('empty').hidden = Boolean(s.jpeg || frozen);
  $('frameInfo').textContent = s.running && s.jpeg ? `${s.image_size[0]} × ${s.image_size[1]} px` : L('画面未运行','Source inactive');
  if (s.frame_age_ms !== null) $('frameInfo').textContent += L(` · 距收帧 ${s.frame_age_ms} ms`,` · received ${s.frame_age_ms} ms ago`);
  if(s.source==='camera')$('frameInfo').textContent+=` · 实际收帧 ${s.capture_fps||0} FPS · 请求 ${s.requested_fps||'默认'} / 驱动报告 ${s.driver_fps||'未知'} FPS`;
  $('frameWarning').hidden = !s.running || s.frame_fresh;
  $('frameWarning').textContent = s.jpeg ? L('画面更新已超时。当前显示旧帧，定位与标定已暂停。','Frame update timed out. This is an old frame; positioning and calibration are paused.') : L('正在等待第一帧画面…','Waiting for the first frame…');
  $('pixel').textContent = obs ? `${obs.center[0].toFixed(1)}, ${obs.center[1].toFixed(1)}` : '—';
  $('position').textContent = location ? `${location.x_mm.toFixed(1)}, ${location.y_mm.toFixed(1)}` : '—';
  $('targetState').textContent = !obs ? L('未检测到有效目标','No fresh target') : obs.count > 1 ? L(`发现 ${obs.count} 个候选目标，请保留一个`,`Found ${obs.count} candidate targets; keep one`) : `${obs.label ? `${obs.label} · ${(obs.confidence*100).toFixed(1)}% · ` : ''}${L(`唯一目标 · 稳定 ${s.stable_seconds.toFixed(1)} 秒`,`One target · stable ${s.stable_seconds.toFixed(1)} s`)}`;
  $('locationReason').textContent = chineseText(s.location_reason);
  $('calibrationState').textContent = !s.calibration ? L('尚未标定 · 不输出毫米值','Uncalibrated · no millimetre output') : L('四点映射已应用 · 精度待验证','Mapping applied · accuracy unverified');
  const active = Boolean(s.hand_bench?.pending);
  const wrongRole = checkpointRole && (s.source !== 'camera' || s.camera_role !== checkpointRole);
  $('pick').disabled = !s.frame_fresh || active || Boolean(wrongRole);
  $('pickCheck').disabled = !s.calibration || !s.frame_fresh || active || Boolean(wrongRole);
  const validation = wrongRole ? null : s.calibration?.validation;
  $('clearChecks').disabled = !validation?.count || !s.frame_fresh || active;
  $('validationState').textContent = wrongRole ? '请先手动开启本角色相机，再应用四点映射。' : !validation ? L('先应用四点映射','Apply a plane mapping first') : !validation.count ? L('尚无独立测点','No independent checks yet') : L(`${validation.count} 个实测点 · 精度尚未验收`,`${validation.count} measured points · accuracy not certified`);
  const lastCheck = validation?.points.at(-1);
  const checkRows = lastCheck ? [
    [L('最近测点投影','Last projection'),`${lastCheck.projected_mm.join(', ')} mm`],
    [L('最近实测坐标','Last measured point'),`${lastCheck.measured_mm.join(', ')} mm`],
    [L('最近测点误差','Last point error'),`${lastCheck.error_mm.toFixed(3)} mm`],
    [L('最大误差','Maximum error'),`${validation.max_error_mm.toFixed(3)} mm`],
    ['RMSE',`${validation.rmse_mm.toFixed(3)} mm`]] : [];
  $('checkResults').replaceChildren(...checkRows.map(([label,value])=>{const row=document.createElement('div');row.className='kv';const key=document.createElement('span'),text=document.createElement('span');key.textContent=label;text.textContent=value;row.append(key,text);return row;}));
  $('clearCalibration').disabled = !s.calibration;
  const last = $('events').dataset.last;
  if (last !== String(s.events.at(-1)?.seq || 0)) {
    $('events').dataset.last = String(s.events.at(-1)?.seq || 0);
    $('events').replaceChildren(...s.events.slice().reverse().map(event=>{const row=document.createElement('div');row.className='event';const time=document.createElement('time');time.textContent=event.time;const text=document.createElement('span');text.textContent=chineseText(event.text);row.append(time,text);return row;}));
  }
  if (s.error && $('empty').hidden === false) $('empty').textContent = chineseText(s.error);
  if (frozen && (!s.running || active || frozen.epoch !== s.epoch || frozen.size.join() !== s.image_size.join() || (frozen.mode === 'check' && frozen.revision !== s.calibration?.revision))) cancelPick();
  if (!frozen && s.jpeg && s.sequence !== frameSequence) {
    frameSequence = s.sequence; image.onload = draw; image.src = `data:image/jpeg;base64,${s.jpeg}`;
  }
}
async function poll() {
  if (fetching) return;
  fetching = true;
  try {const response=await fetch('/api/state',{signal:AbortSignal.timeout(2500)}); if(!response.ok)throw Error('Service error');state=await response.json();render();}
  catch(_error){
    window.handServiceUnavailable?.();
    if(state)state={...state,frame_fresh:false,observation:null,location:null,stable_seconds:0};
    if(state?.dual) {
      state.dual={...state.dual,pair:{...state.dual.pair,both_fresh:false,within_window:false,delta_ms:null},
        streams:Object.fromEntries(Object.entries(state.dual.streams).map(([role,s])=>[role,{...s,frame_fresh:false,observation:null,markers:[]}]))};
      if(window.renderDual)window.renderDual(state);
      $('dualRecord').disabled=true;
    }
    if(state)window.renderCameraPreferences?.(state);
    $('sourceBadge').textContent=L('连接中断','Disconnected');
    $('pixel').textContent=$('position').textContent='—';
    $('markerResults').textContent=L('连接中断，标记坐标已过期。','Disconnected; marker coordinates are stale.');
    $('targetState').textContent=L('服务连接中断，数据已过期','Service disconnected; data is stale');
    $('frameWarning').hidden=false;$('frameWarning').textContent=L('连接中断，当前显示旧帧。','Disconnected; displaying an old frame.');
    ['pick','pickCheck','applyCalibration','applyCheck','clearChecks'].forEach(id=>$(id).disabled=true);
  }
  finally{fetching=false;}
}
document.querySelectorAll('.nav').forEach(button => button.onclick=()=>{
  document.querySelectorAll('.page').forEach(page=>{page.hidden=page.id!==button.dataset.page;});
  document.querySelectorAll('.nav').forEach(nav=>{
    nav.classList.toggle('active',nav===button);
    if(nav===button) nav.setAttribute('aria-current','page');
    else nav.removeAttribute('aria-current');
  });
});
$('welcomeCameras').onclick = () => {
  const nav = document.querySelector('[data-page="dual"]');
  nav.click();
  nav.focus();
};
$('theme').onclick=()=>{const theme=document.documentElement.dataset.theme==='dark'?'light':'dark';document.documentElement.dataset.theme=theme;localStorage.setItem('graspTheme',theme);};
$('source').onchange=()=>{$('cameraLabel').hidden=$('source').value!=='camera';visionControls();};
$('detector').onchange=visionControls;
async function startObservation(role=null) {
  if(!$('camera').value.trim()){toast('请先选择并绑定相机设备编号',true);return false;}
  cancelPick();$('empty').textContent=L('正在连接画面…','Connecting source…');
  return await act('start',{source:$('source').value,camera_role:role,camera:Number($('camera').value),detector:$('detector').value,target_class:$('targetClass').value.trim(),camera_calibration:$('detector').value==='yolo'?$('cameraCalibration').value:'',marker_size_mm:$('markerSize').value.trim()?Number($('markerSize').value):null,calibration_confirmed:$('cameraGeometryConfirmed').checked,resolution:window.cameraResolution?.('camera')||'',fps:window.cameraFPS?.('camera')||0});
}
$('start').onclick=()=>{
  const role = $('observe').hidden ? null : checkpointRole;
  if (role) {
    const binding = state?.camera_preferences?.bindings[role];
    if (!binding) {toast('请先在相机设置中绑定本角色设备', true); return;}
    fillCameraFields('camera', binding);
  }
  return startObservation(role);
};
$('stopSource').onclick=async()=>{cancelPick();await act('stop_preview');};
$('colour').onchange=()=>act('colour',{colour:$('colour').value});
$('pick').onclick=()=>beginPick('corners');
$('pickCheck').onclick=()=>beginPick('check');
$('cancelPick').onclick=cancelPick;
$('view').onclick=event=>{if(!frozen||points.length>=(frozen.mode==='check'?1:4))return;const rect=$('view').getBoundingClientRect();points.push([(event.clientX-rect.left)*frozen.size[0]/rect.width,(event.clientY-rect.top)*frozen.size[1]/rect.height]);draw();render();};
$('applyCheck').onclick=async()=>{
  if(frozen?.mode!=='check'||points.length!==1)return;
  if(!$('checkX').value.trim()||!$('checkY').value.trim()){toast(L('请填写两个实测坐标，零值请填0。','Enter both measured coordinates; enter 0 explicitly for zero.'),true);return;}
  const ok=await act('check_point',{epoch:frozen.epoch,image_size:frozen.size,revision:frozen.revision,pixel:points[0],measured_mm:[Number($('checkX').value),Number($('checkY').value)]});
  if(ok){cancelPick();$('checkX').value=$('checkY').value='';$('validationCard').scrollIntoView({block:'center'});}
};
$('clearChecks').onclick=()=>act('clear_checks',{epoch:state.epoch,image_size:state.image_size,revision:state.calibration?.revision});
$('applyCalibration').onclick=async()=>{if(!frozen)return;const ok=await act('calibrate',{epoch:frozen.epoch,image_size:frozen.size,points,width_mm:Number($('width').value),height_mm:Number($('height').value),plane_confirmed:$('planeConfirmed').checked});if(ok){cancelPick();toast(L('映射已应用，请用独立测点检查误差。','Mapping applied; check independent point errors.'));}};
$('clearCalibration').onclick=()=>act('clear_calibration');
$('save').onclick=()=>act('save_record');
document.documentElement.dataset.theme=localStorage.getItem('graspTheme')==='light'?'light':'dark';
translate();poll();setInterval(poll,200);
