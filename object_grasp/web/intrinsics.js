'use strict';
// Reuses the workbench's paired theme tokens and local authenticated action API.
const calText = (zh,en) => `<span data-zh="${zh}" data-en="${en}">${L(zh,en)}</span>`;
$('intrinsics').innerHTML = `
  <div class="notice">${calText('这是镜头内参/畸变标定，与四点平面映射不同。每张自动保存，可退出续拍；15张是导出下限，不代表精度达标。','Lens intrinsics and distortion, separate from four-point plane mapping. Each photo is saved immediately; resume later. Fifteen views is an export floor, not an accuracy guarantee.')}</div>
  <article class="card"><div class="card-head"><span class="icon-tile glyph">&#xE713;</span><div><h2>${calText('1 · 选择相机与棋盘','1 · Camera and chessboard')}</h2><p>${calText('可用已启动的手心/手肘相机。也可在下面单独打开一台；此操作会停止原单路和双路采集。','Use an active palm/elbow stream, or open one camera below. Opening a camera stops existing single/dual streams.')}</p></div></div>
    <div class="controls"><label>${calText('实际设备编号','Actual camera index')}<input id="calCamera" type="number" min="0" max="32" placeholder="0–32"></label><button id="calOpen">${calText('单独打开此相机','Open this camera alone')}</button><button id="calStop">${calText('停止单路画面','Stop single preview')}</button></div>
    <div class="controls"><label>${calText('采集来源','Capture stream')}<select id="calRole"><option value="single">${L('单路相机','Single camera')}</option><option value="palm">${L('手心相机','Palm camera')}</option><option value="elbow">${L('手肘相机','Elbow camera')}</option></select></label><label>${calText('物理相机标签（必填）','Physical camera label (required)')}<input id="calLabel" maxlength="160" placeholder="IMX219 / ..."></label></div>
    <div class="controls"><label>棋盘快捷配置<select id="calBoard"><option value="9x7-30">照片中的棋盘（2026-11-15 标定组同款）：10 × 8 格 / 9 × 7 内角点 / 每格 30 mm</option><option value="6x5">实体棋盘板（带三角缺口那块）：6 × 5 内角点 · 方格边长不自动填</option><option value="9x6">pattern.png 图样棋盘：9 × 6 内角点 · 方格边长不自动填</option><option value="charuco">ChArUco 玻璃标定板（2026-12-01 到货）：8 × 6 格 / 35 内角点 / 每格 30 mm · marker 22.5 mm</option><option value="custom">自定义棋盘</option></select><button id="calBoardView" type="button">查看图样</button></div>
    <div class="controls"><label>${calText('横向内角点数','Inner corner columns')}<input id="calCols" type="number" min="2" max="20" placeholder="必填，如6"></label><label>${calText('纵向内角点数','Inner corner rows')}<input id="calRows" type="number" min="2" max="20" placeholder="必填，如5"></label><label>${calText('方格实测边长 / mm','Measured square side / mm')}<input id="calSquare" type="number" min="0.01" step="any" placeholder="必填，实测毫米"></label></div>
    <p>前三项快捷配置均为 2026-11-15 添加。默认按第一项预填：9 × 7 内角点、30 mm；选后两项只填内角点行列数，方格边长不会自动改，切换后务必核对并填写该板自己的实测格长。选择相机与分辨率后，点“开始标定”即可打开相机并建组；看到完整棋盘后拍照。保持板面平整，固定对焦，换分辨率需新建组。</p>
    <p id="calSourceStatus" role="status"></p><p id="calFormStatus" class="notice" role="status"></p>
    <button id="calNew" class="primary">开始标定（打开相机并建组）</button><p id="calActionError" class="notice" hidden role="alert"></p>
    <details><summary>恢复之前的采集</summary>
    <div class="controls"><label>${calText('已保存的采集','Saved collections')}<select id="calSessions"></select></label><button id="calResume">${calText('恢复这组照片','Resume collection')}</button></div>
    <label class="check"><input id="calConfirm" type="checkbox">${calText('续拍前确认：同一物理相机、相同焦距/对焦及分辨率；来源角色不变。','Before resuming: same physical camera, focus and resolution; same stream role.')}</label></details>
  </article>
  <article class="card" id="calCaptureCard"><div class="card-head"><span class="icon-tile glyph">&#xE714;</span><div><h2>${calText('2 · 取景与采集','2 · Preview and capture')}</h2><p id="calIdentity"></p></div><button id="calFocus" type="button" aria-expanded="false">专注取景</button></div>
    <div class="cal-preview"><img id="calImage" hidden alt="棋盘检测 / Chessboard detection"><div id="calEmpty">${calText('启动真实画面并新建或恢复采集。','Start a camera, then create or resume a collection.')}</div></div>
    <div class="controls cal-preview-controls"><label>取景刷新率（即时生效）<select id="calPreviewFPS"><option value="5">5 FPS</option><option value="10">10 FPS</option><option value="15" selected>15 FPS</option><option value="20">20 FPS</option><option value="30">30 FPS</option><option value="60">60 FPS</option></select></label><span id="calFPSStatus" role="status"></span></div>
    <p id="calPreviewSize"></p><p id="calLive" role="status"></p><p id="calError" class="notice" hidden></p>
    <label class="check"><input id="calShowLines" type="checkbox">显示棋盘角点与连线（检测帧，刷新较慢）</label>
    <div id="calBeginControls" class="buttons"><button id="calBegin" class="primary">开始标定</button><button id="calSetup">修改棋盘参数</button></div><p id="calBeginError" class="notice" hidden role="alert"></p>
    <div class="buttons"><button id="calCapture" class="primary">${calText('拍摄一张','Capture one photo')}</button><button id="calUndo">${calText('撤销最近一张','Exclude latest photo')}</button><button id="calSolve">${calText('重新试算','Recalculate')}</button><button id="calExport">${calText('导出待核验参数','Export candidate calibration')}</button></div>
    <p id="calCount"></p><p id="calFit"></p><p id="calSavePath"></p>
    <details class="cal-help"><summary>查看最近一次角点检测（与实时取景分开刷新）</summary><img id="calDetectionImage" hidden alt="最近一次棋盘角点检测"><p>实时取景独立刷新，角点和提示以最近一次检测为准；拍照时重新检测并保存原分辨率照片。满15张不会自动结束。</p></details>
  </article>
  <article class="card"><h2>${calText('3 · 照片审查','3 · Review photos')}</h2><p>${calText('点击剔除即可补拍，原照片保留，可恢复。每张显示采集提示分和本轮拟合误差；修改照片集合后，旧误差立即失效。','Exclude poor photos and retake; originals are retained and can be restored. Each photo shows a collection hint score and current fitting error. Changing the selection invalidates old errors.')}</p><div id="calPhotos" class="cal-photos"></div></article>
  <article class="card"><h2>${calText('怎样理解这些数值','How to interpret these values')}</h2><p>提示分由清晰度45分、棋盘占比25分、边缘余量15分、视角差异15分组成。同位置拍过后，视角差异分会下降，不代表突然失焦。本程序未设置自动对焦，是否自动对焦由设备及驱动决定；标定期间应保持焦距和对焦状态一致。没有固定的米数限制，远处格子太小或模糊可能无法识别；请靠近、改善光照并保持完整入镜，不要只追求高分。</p><p>${calText('采集提示分0–100是清晰度、棋盘占比、边缘距离和视角差异的启发式组合，不是可信概率，也不是标定精度。低分给提示，不自动删除照片。清晰度阈值受分辨率、曝光和纹理影响。','The 0–100 hint combines sharpness, board area, border clearance and view difference. It is neither confidence probability nor calibration accuracy. Low scores prompt review, not automatic deletion. Sharpness thresholds depend on resolution, exposure and texture.')}</p><p>${calText('重投影RMS以像素计，越低表示对采集角点拟合越贴合；低误差不证明真实距离准确。请覆盖中心、四周、不同距离和倾斜角度，保留独立照片和实测距离作核验。导出不会启用、覆盖旧参数或生成camera_measured.npz。','Reprojection RMS is measured in pixels: lower means a closer fit to collected corners, not proven distance accuracy. Cover the centre, edges, distances and tilt angles; use separate views and measured distances for validation. Export never activates parameters or replaces existing calibration.')}</p></article>`;
let calState = null, calPolling = false, calKey = '', calOpening = false;
let calScoped = false, calGroup = null, calDebugNavigating = false;
let calPreviewURL='',calPreviewKey='',calPreviewTimes=[],calDetectionAt=0;
function calQuery(live = false) {
  const role = $('calRole').value;
  const query = new URLSearchParams({role});
  if (live) query.set('live', '1');
  if (calScoped) query.set('scope', role);
  if (calScoped && calGroup) query.set('group', calGroup);
  return query.toString();
}
function prepareCalRole(role, group) {
  calScoped = true;
  calGroup = group;
  calState = {session:null, live:null, source_preview:null, sessions:[], selected:0, editable:false, busy:false};
  calDebugNavigating = true;
  $('calRole').value = role;
  $('calRole').disabled = true;
  fillCameraFields('calCamera', state?.camera_preferences?.bindings[role]);
  $('calLabel').value = '';
  $('calConfirm').checked = false;
  clearCalPreview();
  renderIntrinsics();
  document.querySelector('[data-page="intrinsics"]').click();
  calDebugNavigating = false;
}
function calLinesActive() {
  const live=calState?.live;
  return $('calShowLines').checked && calPreviewURL && live && !calState.error &&
    live.meta.role===$('calRole').value && calibrationStream()?.frame_fresh &&
    performance.now()-calDetectionAt<1500 && String(live.meta.epoch)===calPreviewKey.split(':')[1] &&
    calPreviewKey.startsWith($('calRole').value+':');
}
function renderCalLines() {
  if(!calPreviewURL)return;
  const src=calLinesActive()?`data:image/jpeg;base64,${calState.live.jpeg}`:calPreviewURL;
  if($('calImage').getAttribute('src')!==src)$('calImage').src=src;
}
$('calShowLines').onchange=()=>{renderCalLines();renderCalFPS();};
function clearCalPreview() {
  if(calPreviewURL)URL.revokeObjectURL(calPreviewURL);
  calPreviewURL='';calPreviewKey='';calPreviewTimes=[];
  $('calImage').hidden=true;$('calImage').removeAttribute('src');$('calEmpty').hidden=false;
}
function renderCalFPS() {
  const now=performance.now();calPreviewTimes=calPreviewTimes.filter(t=>now-t<2000);
  const n=calPreviewTimes.length,elapsed=n>1?calPreviewTimes[n-1]-calPreviewTimes[0]:0;
  const fps=elapsed>0?((n-1)*1000/elapsed).toFixed(1):'0.0',stream=calibrationStream();
  $('calFPSStatus').textContent=calLinesActive()?`实际收帧 ${stream?.capture_fps||0} FPS · 正在显示角点检测帧（与原画分开刷新）`:`实际收帧 ${stream?.capture_fps||0} FPS · 取景刷新 ${fps} FPS · 目标 ${$('calPreviewFPS').value} FPS`;
}
async function refreshCalPreview() {
  const started=performance.now(),role=$('calRole').value;
  try {
    if($('intrinsics').hidden||document.hidden){clearCalPreview();return;}
    const response=await fetch(`/api/intrinsics/frame?role=${encodeURIComponent(role)}`,{signal:AbortSignal.timeout(3000)});
    if(!response.ok)throw Error('No fresh camera frame');
    const blob=await response.blob();
    if($('calRole').value!==role||$('intrinsics').hidden)return;
    const key=`${role}:${response.headers.get('X-Frame-Epoch')}:${response.headers.get('X-Frame-Sequence')}`;
    if(key!==calPreviewKey) {
      const url=URL.createObjectURL(blob),old=calPreviewURL;calPreviewURL=url;
      if(!calLinesActive())$('calImage').src=url;
      try{await $('calImage').decode();}catch(error){URL.revokeObjectURL(url);throw error;}
      if($('calRole').value!==role||$('intrinsics').hidden){clearCalPreview();if(old)URL.revokeObjectURL(old);return;}
      if(old)URL.revokeObjectURL(old);
      calPreviewKey=key;calPreviewTimes.push(performance.now());
      $('calImage').hidden=false;$('calEmpty').hidden=true;
      $('calPreviewSize').textContent=`实际画面 ${$('calImage').naturalWidth} × ${$('calImage').naturalHeight} 像素 · 完整画面等比适应窗口 · 照片按原分辨率保存`;
    }
  } catch(_error) {clearCalPreview();}
  finally {
    renderCalLines();
    renderCalFPS();
    setTimeout(refreshCalPreview,$('intrinsics').hidden||document.hidden?250:Math.max(0,1000/Number($('calPreviewFPS').value)-(performance.now()-started)));
  }
}
const calFocusDialog=document.createElement('dialog');
calFocusDialog.id='calFocusDialog';calFocusDialog.setAttribute('aria-label','标定专注取景');
document.body.append(calFocusDialog);
const calCaptureAnchor=document.createComment('calibration capture position');
$('calCaptureCard').before(calCaptureAnchor);
$('calFocus').onclick=()=>{
  if(calFocusDialog.open){calFocusDialog.close();return;}
  calFocusDialog.append($('calCaptureCard'));
  $('calFocus').textContent='退出专注取景';$('calFocus').setAttribute('aria-expanded','true');
  calFocusDialog.showModal();
};
calFocusDialog.addEventListener('close',()=>{
  calCaptureAnchor.after($('calCaptureCard'));
  $('calFocus').textContent='专注取景';$('calFocus').setAttribute('aria-expanded','false');
  $('calFocus').focus();
});
function calibrationStream() {
  const role=$('calRole').value;
  return role==='single'||(state?.running&&state.camera_role===role) ? state : state?.dual?.streams[role];
}
function calibrationMissing() {
  const missing=[];
  if(!$('calLabel').value.trim())missing.push(['calLabel','填写相机物理标签']);
  for(const [id,name] of [['calCols','横向内角点数'],['calRows','纵向内角点数']]) {
    const n=Number($(id).value);
    if(!$(id).value.trim()||!Number.isInteger(n)||n<2||n>20)missing.push([id,`填写${name}（2～20整数）`]);
  }
  const square=Number($('calSquare').value);
  if(!$('calSquare').value.trim()||!Number.isFinite(square)||square<=0||square>1000)missing.push(['calSquare','填写方格实测边长（毫米）']);
  return missing;
}
window.renderCalReadiness=()=>{
  const stream=calibrationStream(),size=stream?.actual_camera_size||stream?.image_size;
  $('calSourceStatus').textContent=stream?.source==='camera' ?
    (stream.error?chineseText(stream.error):`相机 ${stream.camera} · 请求 ${stream.requested_resolution||'相机默认'} · 实际 ${size?.[0]?size.join(' × ')+' 像素':'等待首帧'} · 请求帧率 ${stream.requested_fps||'默认'} · 驱动报告 ${stream.driver_fps||'未知'} FPS · ${stream.frame_fresh?'画面可用':stream.running?'等待画面':'已停止'}`):'当前来源尚未打开真实相机。单路填写编号后，“新建采集”会先打开并检查画面。';
  const missing=calibrationMissing();
  $('calFormStatus').textContent=missing.length?'新建前还需：'+missing.map(item=>item[1]).join('；'):'棋盘信息已填写。新建只建立照片组，不会自动拍照；随后把棋盘放入画面，点“拍摄一张”。';
  $('calNew').disabled=calOpening||Boolean(calState?.busy);
  $('calNew').textContent=calOpening?'正在准备相机…':'开始标定（打开相机并建组）';
  $('calBeginControls').hidden=Boolean(calState?.session);
  $('calBegin').disabled=$('calNew').disabled;
  $('calBegin').textContent=calOpening?'正在准备标定…':`开始标定（${$('calCols').value} × ${$('calRows').value} 内角点 / ${$('calSquare').value} mm）`;
  $('calBeginError').hidden=$('calActionError').hidden||Boolean(calState?.session);
  $('calBeginError').textContent=$('calActionError').textContent;
};
const calMetric = q => q?.found ? L(`提示分 ${q.score}/100 · 清晰度 ${q.sharpness} · 棋盘占比 ${q.area_percent}%`,`Hint ${q.score}/100 · sharpness ${q.sharpness} · board ${q.area_percent}%`) : L('未检测到完整棋盘：请靠近让格子更大、稳住并对焦，检查棋盘是否完整入镜及有无反光','Full board not detected');
function renderIntrinsics() {
  if(!calState) return;
  const c=calState, d=c.session, live=c.live;
  const preview=live||c.source_preview;
  $('calIdentity').textContent = d ? `${d.camera_label} · ${{single:'单路',palm:'手心',elbow:'手肘'}[d.role]} · 编号 ${d.camera_id} · ${d.image_size.join(' × ')} px · ${d.cols} × ${d.rows} · ${d.square_mm} mm` : '';
  $('calCount').textContent = d ? L(`已选 ${c.selected} / 至少15张 · 共拍 ${d.samples.length} 张 · ${c.busy?'正在试算…':'进度已保存'}`,`Selected ${c.selected} / minimum 15 · ${d.samples.length} captured · ${c.busy?'Fitting…':'Progress saved'}`) : '';
  $('calLive').textContent = live ? calMetric(live.quality)+' · '+live.quality.warnings.map(chineseText).join('；') : preview?(d?'当前采集组暂不能检测或拍照，请查看来源错误提示。':'尚未开始标定：目前仅取景，尚未运行棋盘检测。点击下方“开始标定”，随后检测角点并启用拍照。'):'等待相机新鲜画面';
  $('calError').hidden = !c.error; $('calError').textContent = chineseText(c.error);
  $('calDetectionImage').hidden=!live;
  if(live)$('calDetectionImage').src=`data:image/jpeg;base64,${live.jpeg}`;
  else $('calDetectionImage').removeAttribute('src');
  renderCalFPS();
  renderCalLines();
  $('calCapture').disabled=!c.editable||!live?.quality.found||c.busy;
  $('calUndo').disabled=!c.editable||!c.selected||c.busy;
  $('calSolve').disabled=!c.editable||c.selected<5||c.busy;
  $('calResume').disabled=c.busy||calOpening||!c.sessions.length;
  window.renderCalReadiness();
  $('calExport').disabled=!c.editable||c.selected<15||!d?.result||c.busy;
  $('calFit').textContent=d?.result ? L(`本轮整体重投影 RMS：${d.result.rms_px.toFixed(4)} px（拟合误差，未独立核验）`,`Overall reprojection RMS: ${d.result.rms_px.toFixed(4)} px (fit error, not independently validated)`) : L('尚无本轮拟合误差；先采集不同位置和倾斜的视角。','No current fit; capture varied positions and tilted views.');
  const optionsKey=JSON.stringify(c.sessions);
  if($('calSessions').dataset.key!==optionsKey) {
    const selected=$('calSessions').value;
    $('calSessions').replaceChildren(...c.sessions.map(s=>{const o=document.createElement('option');o.value=s.id;o.textContent=`${s.id} · ${s.camera_label} · ${s.role} · ${s.count}`;return o;}));
    const requested = calGroup || selected;
    if(c.sessions.some(s=>s.id===requested))$('calSessions').value=requested;
    $('calSessions').dataset.key=optionsKey;
  }
  const key=`${d?.id}:${d?.revision}:${d?.result?.rms_px}:${c.busy}:${c.editable}:${lang}`;
  if(key!==calKey) {
    calKey=key;
    $('calPhotos').replaceChildren(...(d?.samples||[]).map(s=>{
      const card=document.createElement('div');card.className='cal-photo';
      const img=document.createElement('img');img.src=`data:image/jpeg;base64,${s.thumbnail}`;img.alt=`Photo ${s.id}`;
      const label=document.createElement('strong');label.textContent=`#${s.id} · ${s.included?L('已选','Selected'):L('已剔除（可恢复）','Excluded (restorable)')}`;
      const quality=document.createElement('p');quality.textContent=calMetric(s.quality);
      const hints=document.createElement('p');hints.textContent=s.quality.warnings.map(chineseText).join('；');
      const error=document.createElement('p'), rms=d.result?.per_view_rms_px[String(s.id)];
      error.textContent=rms===undefined ? L('本轮拟合误差：—','Current fit error: —') : `RMS ${rms.toFixed(4)} px`;
      const button=document.createElement('button');button.textContent=s.included?L('剔除此张','Exclude photo'):L('恢复此张','Restore photo');button.disabled=c.busy||!c.editable;
      button.onclick=()=>calAct('select',{id:s.id,included:!s.included});
      card.append(img,label,quality,hints,error,button);return card;
    }));
  }
}
async function pollIntrinsics() {
  if(calPolling||$('intrinsics').hidden)return;
  const query = calQuery(true);
  calPolling=true;
  try {
    const response=await fetch(`/api/intrinsics?${query}`,{signal:AbortSignal.timeout(10000)});
    if(!response.ok)throw Error('Calibration service failed');
    const data = await response.json();
    if (query === calQuery(true)) {
      calState=data;calDetectionAt=performance.now();renderIntrinsics();
    }
  } catch(error) {
    if(calState){calState.live=null;calState.source_preview=null;calState.error=L('标定服务连接中断，旧画面不可用于采集。','Calibration service disconnected; old preview cannot be captured.');renderIntrinsics();}
  } finally {
    calPolling=false;
    if (query !== calQuery(true)) pollIntrinsics();
  }
}
async function calAct(task,args={}) {
  const ok=await act(`intrinsics_${task}`,args);
  $('calActionError').hidden=ok;
  if(!ok)$('calActionError').textContent=$('toast').textContent;
  if(ok) {
    if (calScoped && task === 'resume') calGroup = args.id;
    if (calScoped && task === 'new') calGroup = null;
    calKey='';await pollIntrinsics();
  }
  return ok;
}
$('calOpen').onclick=async()=>{
  if(!$('calCamera').value.trim()){toast(L('请填写已核对的设备编号','Enter the verified device index'),true);return;}
  const role=$('calRole').value,index=Number($('calCamera').value);
  const resolution=window.cameraResolution?.('calCamera')||'';
  const fps=window.cameraFPS?.('calCamera')||0;
  const opened=await act('start',{source:'camera',camera:index,camera_role:role==='single'?null:role,detector:'hsv',resolution,fps});
  if(opened) {
    window.syncSingleCamera?.(index,resolution,fps,role);
    await pollIntrinsics();
  }
  return opened;
};
$('calStop').onclick=async()=>{await act('stop_preview');await pollIntrinsics();};
$('calNew').onclick=async()=>{
  if(calOpening)return;
  const role=$('calRole').value,stream=calibrationStream();
  if(!$('calLabel').value.trim()&&role==='single'&&$('calCamera').value.trim())$('calLabel').value=`相机 ${$('calCamera').value}（请核对物理标签）`;
  const missing=calibrationMissing();
  $('calActionError').hidden=true;
  if(missing.length){$('calActionError').hidden=false;$('calActionError').textContent='请先'+missing.map(item=>item[1]).join('；');$(missing[0][0]).focus();window.renderCalReadiness();return;}
  calOpening=true;window.renderCalReadiness();
  try {
    if(role==='single'||!state?.dual?.active) {
      const value=$('calCamera').value.trim(),index=value?Number(value):stream?.source==='camera'?stream.camera:null;
      if(role!=='single'&&state?.camera_preferences?.bindings[role]?.camera!==index)throw Error('请在相机设置中为所选角色绑定正确的设备编号');
      if(!Number.isInteger(index)||index<0||index>32)throw Error('请先选择相机或填写0～32的设备编号');
      const resolution=window.cameraResolution?.('calCamera')||'';
      const fps=window.cameraFPS?.('calCamera')||0;
      if(!stream?.running||stream.source!=='camera'||stream.camera!==index||(stream.requested_resolution||'')!==resolution||(stream.requested_fps||0)!==fps) {
        if(!await act('start',{source:'camera',camera:index,camera_role:role==='single'?null:role,detector:'hsv',resolution,fps}))throw Error($('toast').textContent);
        window.syncSingleCamera?.(index,resolution,fps,role);
      }
      const deadline=Date.now()+10000;
      while(Date.now()<deadline) {
        await poll();
        if(state?.source==='camera'&&state.camera===index&&state.frame_fresh)break;
        if(state?.source==='camera'&&state.error&&!state.running)throw Error(chineseText(state.error));
        await new Promise(resolve=>setTimeout(resolve,100));
      }
      if(!state?.frame_fresh||state.source!=='camera'||state.camera!==index||(role!=='single'&&state.camera_role!==role))throw Error('等待所选相机画面超时，请检查连接、权限及实际分辨率');
    } else if(!stream?.frame_fresh||stream.source!=='camera')throw Error('请先在“双相机采集”启动对应的真实手心/手肘画面，或改选单路相机');
    if(await calAct('new',{role,camera_label:$('calLabel').value.trim(),cols:Number($('calCols').value),rows:Number($('calRows').value),square_mm:Number($('calSquare').value),board_kind:$('calBoard').value==='charuco'?'charuco':'chessboard'})) {
      $('calActionError').hidden=true;$('calCaptureCard').scrollIntoView({block:'start',behavior:'smooth'});
      toast('采集组已建立。请把完整棋盘放入画面，再点击“拍摄一张”。');
    }
  } catch(error){$('calActionError').hidden=false;$('calActionError').textContent=error.message;}
  finally{calOpening=false;window.renderCalReadiness();}
};
$('calBoard').onchange=()=>{
  const value=$('calBoard').value;
  if(value==='9x7-30'){$('calCols').value='9';$('calRows').value='7';$('calSquare').value='30';}
  if(value==='6x5'||value==='9x6'){const [cols,rows]=value.split('x');$('calCols').value=cols;$('calRows').value=rows;}
  if(value==='charuco'){$('calCols').value='7';$('calRows').value='5';$('calSquare').value='30';}
  window.renderCalReadiness();
};
$('calBegin').onclick=()=>$('calNew').onclick();
$('calSetup').onclick=()=>{
  const edit=()=>{$('calBoard').scrollIntoView({block:'center'});$('calBoard').focus();};
  if(calFocusDialog.open){calFocusDialog.addEventListener('close',edit,{once:true});calFocusDialog.close();}
  else edit();
};
$('calBoard').onchange();
// Board preview dialog: renders the standard pattern, inner-corner dots and
// dimension annotations for the selected quick config (values stay the source of truth).
function calGridSVG(sx,sy,step,wideMM,highMM,notch) {
  const padL=18,padT=18,padR=132,padB=64;
  const w=sx*step,h=sy*step,W=padL+w+padR,H=padT+h+padB;
  let s='';
  for(let r=0;r<sy;r++)for(let c=0;c<sx;c++)
    s+=`<rect x="${padL+c*step}" y="${padT+r*step}" width="${step}" height="${step}" fill="${(c+r)%2?'#ffffff':'#0b0b0b'}"/>`;
  if(notch)s+=`<path d="M ${padL} ${padT+step*0.55} L ${padL+step*0.55} ${padT+step*0.55} L ${padL} ${padT+step} Z" fill="#e05252"/>`;
  for(let r=1;r<sy;r++)for(let c=1;c<sx;c++)
    s+=`<circle cx="${padL+c*step}" cy="${padT+r*step}" r="2.6" fill="#ff8c3a"/>`;
  s+=`<rect x="${padL}" y="${padT}" width="${w}" height="${h}" fill="none" stroke="currentColor" stroke-width="1"/>`;
  const y=padT+h+22;
  s+=`<line x1="${padL}" y1="${y}" x2="${padL+w}" y2="${y}" stroke="currentColor" stroke-width="1"/>`
    +`<line x1="${padL}" y1="${y-5}" x2="${padL}" y2="${y+5}" stroke="currentColor"/>`
    +`<line x1="${padL+w}" y1="${y-5}" x2="${padL+w}" y2="${y+5}" stroke="currentColor"/>`
    +`<text x="${padL+w/2}" y="${y+20}" fill="currentColor" font-size="13" text-anchor="middle">${wideMM}</text>`;
  const x=padL+w+22;
  s+=`<line x1="${x}" y1="${padT}" x2="${x}" y2="${padT+h}" stroke="currentColor" stroke-width="1"/>`
    +`<line x1="${x-5}" y1="${padT}" x2="${x+5}" y2="${padT}" stroke="currentColor"/>`
    +`<line x1="${x-5}" y1="${padT+h}" x2="${x+5}" y2="${padT+h}" stroke="currentColor"/>`
    +`<text x="${x+10}" y="${padT+h/2-4}" fill="currentColor" font-size="13">${highMM[0]}</text>`
    +`<text x="${x+10}" y="${padT+h/2+15}" fill="currentColor" font-size="13">${highMM[1]}</text>`;
  return `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 ${W} ${H}" style="width:min(560px,100%);height:auto;display:block">${s}</svg>`;
}
function calCharucoSVG(sx,sy,step,wideMM,highMM) {
  // Legacy ChArUco layout: white square at (col+row) even carries a centred marker.
  const padL=18,padT=18,padR=132,padB=64;
  const w=sx*step,h=sy*step,W=padL+w+padR,H=padT+h+padB;
  let s='';
  const m=step*0.75,o=(step-m)/2;
  for(let r=0;r<sy;r++)for(let c=0;c<sx;c++) {
    const x=padL+c*step,y=padT+r*step;
    if((c+r)%2===0)s+=`<rect x="${x}" y="${y}" width="${step}" height="${step}" fill="#ffffff"/><rect x="${x+o}" y="${y+o}" width="${m}" height="${m}" fill="#0b0b0b"/>`;
    else s+=`<rect x="${x}" y="${y}" width="${step}" height="${step}" fill="#0b0b0b"/>`;
  }
  for(let r=1;r<sy;r++)for(let c=1;c<sx;c++)
    s+=`<circle cx="${padL+c*step}" cy="${padT+r*step}" r="2.6" fill="#ff8c3a"/>`;
  s+=`<rect x="${padL}" y="${padT}" width="${w}" height="${h}" fill="none" stroke="currentColor" stroke-width="1"/>`;
  const y=padT+h+22;
  s+=`<line x1="${padL}" y1="${y}" x2="${padL+w}" y2="${y}" stroke="currentColor" stroke-width="1"/>`
    +`<line x1="${padL}" y1="${y-5}" x2="${padL}" y2="${y+5}" stroke="currentColor"/>`
    +`<line x1="${padL+w}" y1="${y-5}" x2="${padL+w}" y2="${y+5}" stroke="currentColor"/>`
    +`<text x="${padL+w/2}" y="${y+20}" fill="currentColor" font-size="13" text-anchor="middle">${wideMM}</text>`;
  const x=padL+w+22;
  s+=`<line x1="${x}" y1="${padT}" x2="${x}" y2="${padT+h}" stroke="currentColor" stroke-width="1"/>`
    +`<line x1="${x-5}" y1="${padT}" x2="${x+5}" y2="${padT}" stroke="currentColor"/>`
    +`<line x1="${x-5}" y1="${padT+h}" x2="${x+5}" y2="${padT+h}" stroke="currentColor"/>`
    +`<text x="${x+10}" y="${padT+h/2-4}" fill="currentColor" font-size="13">${highMM[0]}</text>`
    +`<text x="${x+10}" y="${padT+h/2+15}" fill="currentColor" font-size="13">${highMM[1]}</text>`;
  return `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 ${W} ${H}" style="width:min(560px,100%);height:auto;display:block">${s}</svg>`;
}
const calBoardDialog=document.createElement('dialog');
calBoardDialog.className='camera-dialog';
calBoardDialog.id='calBoardDialog';
calBoardDialog.setAttribute('aria-label','棋盘图样与尺寸');
calBoardDialog.style.width='min(680px,calc(100vw - 32px))';
document.body.append(calBoardDialog);
$('calBoardView').onclick=()=>{
  const value=$('calBoard').value;
  let title,figure,caption;
  if(value==='9x7-30') {
    title='照片中的棋盘（2026-11-15 标定组同款）';
    figure=calGridSVG(10,8,34,'宽 = 10 格 × 30 mm = 300 mm',['8 格 × 30 mm','= 240 mm']);
    caption='10 × 8 格黑白方格，橙色点为内角点，9 × 7 = 63 个。每格 30 mm；选此项已自动预填横向 9、纵向 7、格长 30。';
  } else if(value==='6x5') {
    title='实体棋盘板（带三角缺口那块）';
    figure=calGridSVG(7,6,34,'宽 = 7 格 × 每格实测边长',['6 格 × 实测边长','按实物卡尺量'],true);
    caption='7 × 6 格黑白方格，橙色点为内角点，6 × 5 = 30 个；左上角红色三角形示意缺口位置（以实物为准）。方格边长不会自动填，请按实物卡尺测量后填写。';
  } else if(value==='9x6') {
    title='pattern.png 图样棋盘';
    figure=calGridSVG(10,7,34,'宽 = 10 格 × 每格实际边长',['7 格 × 实际边长','按图样尺寸'],false);
    caption='10 × 7 格黑白方格，橙色点为内角点，9 × 6 = 54 个。方格边长不会自动填，请按图样实际尺寸填写。';
  } else if(value==='charuco') {
    title='ChArUco 玻璃标定板（2026-12-01 到货）';
    figure=calCharucoSVG(8,6,34,'图案区宽 = 8 格 × 30 mm = 240 mm',['6 格 × 30 mm','= 180 mm']);
    caption='8 × 6 格黑白方格，白格中心含 ArUco marker（DICT_4X4_50，ID 0–23，边长 22.5 mm）；橙色点为 ChArUco 内角点，7 × 5 = 35 个。整板为 360 × 240 mm 玻璃板，图案区居中（240 × 180 mm）。每个视角至少识别 6 个内角点即可拍摄，不要求 35 个全部可见。参数按 config/charuco_board.json 的实测值自动下发，不读取下方填写框。';
  } else {
    title='自定义棋盘';
    figure=calGridSVG(5,4,34,'宽 = 5 格 × 每格实测边长',['4 格 × 实测边长','按实物量'],false);
    caption='示例为 5 × 4 格、4 × 3 内角点。通用规则：内角点数 = 每方向格数 − 1（橙色点）；只填角点数与实测方格边长，不要把方格数误填成角点数。';
  }
  calBoardDialog.innerHTML=`<div class="card-head"><div><h2>${title}</h2></div></div>${figure}<p style="margin-top:10px">${caption}</p><div class="controls"><button id="calBoardClose">关闭</button></div>`;
  $('calBoardClose').onclick=()=>calBoardDialog.close();
  calBoardDialog.showModal();
};
for(const id of ['calCols','calRows','calSquare','calLabel','calCamera'])$(id).addEventListener('input',window.renderCalReadiness);
$('calRole').onchange=async()=>{
  const role=$('calRole').value;
  if(role!=='single'&&role!==state?.camera_preferences?.role) {
    if(!await preferCamera(role)){$('calRole').value=state?.camera_preferences?.role||'single';return;}
  }
  if(role!=='single')fillCameraFields('calCamera',state?.camera_preferences?.bindings[role]);
  $('calLabel').value='';$('calConfirm').checked=false;
  clearCalPreview();window.renderCalReadiness();pollIntrinsics();
};
$('calResume').onclick=()=>calAct('resume',{id:$('calSessions').value,confirmed:$('calConfirm').checked});
$('calCapture').onclick=()=>calAct('capture');
$('calUndo').onclick=()=>calAct('undo');
$('calSolve').onclick=()=>calAct('solve');
$('calExport').onclick=()=>calAct('export');
// Translation and navigation remain owned by app.js.
document.querySelector('[data-page="intrinsics"]').addEventListener('click', () => {
  if (!calDebugNavigating && calScoped) {
    calScoped = false;
    calGroup = null;
    $('calRole').disabled = false;
    const role = state?.camera_preferences?.role || 'single';
    $('calRole').value = role;
    if (role !== 'single') fillCameraFields('calCamera', state.camera_preferences.bindings[role]);
    clearCalPreview();
  }
  pollIntrinsics();
});
setInterval(pollIntrinsics,700);
refreshCalPreview();
