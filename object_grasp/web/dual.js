'use strict';
const dualRoles = ['palm','elbow'];
const checkedCameraViews = new Map();
const cameraRoleCheckLabel = checked => checked ? '本次画面角色已人工核对' : '角色待核对';
function cameraRoleViewKey(s, stream) {
  return stream?.source==='camera' && stream.frame_fresh && stream.jpeg
    ? JSON.stringify([s.token, stream.epoch, stream.camera]) : null;
}
function checkedDualCameraEpochs(s) {
  const epochs = {};
  for (const role of dualRoles) {
    const stream = s?.dual?.streams[role];
    if (cameraRoleViewKey(s, stream) === checkedCameraViews.get(role)) epochs[role] = stream.epoch;
  }
  return epochs;
}
function renderCameraRoleCheck(slot, s, stream) {
  const button = $(slot+'CheckCameraRole');
  const key = cameraRoleViewKey(s, stream);
  if(checkedCameraViews.get(slot)!==key)checkedCameraViews.delete(slot);
  const checked = key!==null && checkedCameraViews.has(slot);
  button.hidden = key===null || checked;
  button.onclick = key===null ? null : () => {
    checkedCameraViews.set(slot, key);
    render();
  };
  return cameraRoleCheckLabel(checked);
}
let capInitialized = false, capDirty = false, capRevision = -1;
for (const role of dualRoles) {
  const name = role === 'palm' ? ['手心通道','Palm channel'] : ['手肘通道','Elbow channel'];
  const card = document.createElement('article'); card.className = 'card';
  card.innerHTML = `<div class="card-head"><span class="icon-tile glyph">&#xE714;</span><div><h2 data-zh="${name[0]}" data-en="${name[1]}">${name[0]}</h2><p id="${role}Status"></p></div></div>
    <div class="video-wrap dual-preview"><img id="${role}Image" hidden alt="${name[0]} / ${name[1]}"><div id="${role}Empty" class="dual-empty"></div></div>
    <p id="${role}Warning" class="notice" hidden></p><p id="${role}Frame"></p><p id="${role}Observation"></p>
    <div class="controls"><label><span data-zh="画面来源" data-en="Source">画面来源</span><select id="${role}Source"><option value="camera" data-zh="真实相机" data-en="Camera">真实相机</option><option value="video" data-zh="本地录像回放" data-en="Local video replay">本地录像回放</option></select></label><label id="${role}CameraLabel" hidden><span data-zh="实际相机编号" data-en="Actual camera index">实际相机编号</span><input id="${role}Camera" type="number" min="0" max="32" placeholder="0–32"></label></div>
    <label id="${role}VideoLabel" hidden><span data-zh="本地视频绝对路径" data-en="Absolute local video path">本地视频绝对路径</span><input id="${role}Video" type="text" placeholder="C:\\...\\video.mp4"></label>
    <div class="controls"><label><span data-zh="检测方式" data-en="Detector">检测方式</span><select id="${role}Detector"><option value="hsv" data-zh="颜色区域 HSV" data-en="Colour regions HSV">颜色区域 HSV</option><option value="yolo" data-zh="YOLO物体类别" data-en="YOLO object classes">YOLO物体类别</option></select></label><label id="${role}ClassLabel" hidden><span data-zh="目标英文类别" data-en="Target class">目标英文类别</span><input id="${role}Class" value="bottle" maxlength="80"></label></div>
    <details><summary>已核验的角色标定（可选）</summary><label>标定采集组编号<input id="${role}Fit"></label><label>物理标签<input id="${role}Tag"></label><label>掌部及物体标记 ID（用空格分开，可留空）<input id="${role}Markers"></label><label>指尖标签（可选 JSON，如 {"index":3}）<input id="${role}Tips"></label><label>两个黑框共同实测边长 / mm<input id="${role}Side" type="number" min="0" step="any"></label><label><input id="${role}FitConfirm" type="checkbox">已核对物理标签、分辨率、焦点与标记归属</label><p id="${role}Geometry"></p></details>
    <div class="buttons"><button id="${role}CheckCameraRole" hidden>确认实时画面属于本通道</button><button id="${role}Stop" data-zh="停止本路" data-en="Stop this stream">停止本路</button></div><p id="${role}Recording"></p>`;
  $('dualStreams').append(card);
  const controls = () => {
    const source = $(`${role}Source`).value;
    $(`${role}CameraLabel`).hidden = source !== 'camera';
    $(`${role}VideoLabel`).hidden = source !== 'video';
    $(`${role}ClassLabel`).hidden = $(`${role}Detector`).value !== 'yolo';
  };
  $(`${role}Source`).onchange = controls;
  $(`${role}Detector`).onchange = controls;
  $(`${role}Stop`).onclick = () => act('dual_stop',{role});
  controls();
}

function updateCapabilityCount() {
  if(!state?.capabilities) return;
  const selected = state.capabilities.fingers.filter(f=>$(`cap-${f.id}`).checked);
  const channels = selected.flatMap(f=>f.channels);
  $('capCounts').textContent = L(`${selected.length} 根手指 · ${channels.length} 个通道${capDirty?' · 尚未保存':''}`,`${selected.length} fingers · ${channels.length} channels${capDirty?' · unsaved':''}`);
}

window.renderDual = (s) => {
  if(!s?.dual) return;
  const dual = s.dual, pair = dual.pair;
  $('dualPair').textContent = !pair.both_fresh ? L('等待两路新鲜画面；不会用另一视角替代缺失数据。','Waiting for fresh frames from both roles; missing data is not substituted.') : L(`最近收帧相差 ${pair.delta_ms.toFixed(1)} ms · ${pair.within_window?'位于':'超出'} ${dual.window_ms} ms软件时间窗；尚未空间融合。`,`Latest read times differ by ${pair.delta_ms.toFixed(1)} ms · ${pair.within_window?'inside':'outside'} ${dual.window_ms} ms software window; no spatial fusion.`);
  $('dualStop').disabled = !dual.active && !dual.recording;
  $('dualRecord').disabled = !pair.both_fresh || dual.recording;
  const recordings = dualRoles.map(role => dual.streams[role].recording);
  const trialRecording = recordings.find(rec => rec?.active && rec.trial_id);
  $('dualRecordStop').disabled = !recordings.some(rec => (rec?.active || rec?.finalize_pending) && !rec.trial_id);
  $('dualRecordPath').textContent = trialRecording ? '本场录像随试验结束保存 · '+trialRecording.trial_id : dual.recording_path || '';
  for(const role of dualRoles) {
    const stream=dual.streams[role], image=$(`${role}Image`), empty=$(`${role}Empty`);
    const geom = stream.geometry;
    $(role+'Geometry').textContent = geom ? '已加载 '+geom.profile.label+' · '+geom.profile.session+
      (geom.object_in_palm_mm ? ' · 物体标记在掌部标记系 / mm：'+geom.object_in_palm_mm.map(v=>v.toFixed(1)).join(', ') : '') : '';
    const roleCheck = renderCameraRoleCheck(role,s,stream);
    const source={camera:`设备 ${stream.camera} · ${roleCheck}`,video:L('录像回放','Video replay'),none:L('待启动','Not started')}[stream.source];
    $(`${role}Status`).textContent = chineseText(stream.error) || `${source} · ${stream.running?L('运行中','Running'):L('已停止','Stopped')}`;
    $(`${role}Stop`).disabled = !stream.running;
    $(`${role}Warning`).hidden = !stream.running || stream.frame_fresh;
    $(`${role}Warning`).textContent = L('当前未收到新鲜画面。旧图仅供查看，观测数据不可用。','No fresh frame. An old image may remain for reference; observations are invalid.');
    if(stream.jpeg) {
      const key=`${stream.epoch}:${stream.sequence}`;
      if(image.dataset.key!==key){image.dataset.key=key;image.src=`data:image/jpeg;base64,${stream.jpeg}`;}
      image.hidden=false;empty.hidden=true;
    } else {image.hidden=true;image.removeAttribute('src');image.dataset.key='';empty.hidden=false;empty.textContent=chineseText(stream.error)||L('选择本路来源，再开始双路观察。','Choose a source, then start both streams.');}
    $(`${role}Frame`).textContent = stream.running && stream.received_monotonic !== null ? `${stream.image_size.join(' × ')} px · #${stream.sequence} · ${L('距收帧','read age')} ${stream.frame_age_ms} ms\n${stream.received_wall_time}` : L('暂无有效帧','No active frames');
    if(stream.source==='camera')$(`${role}Frame`).textContent+=` · 实际收帧 ${stream.capture_fps||0} FPS · 请求 ${stream.requested_fps||'默认'} / 驱动报告 ${stream.driver_fps||'未知'} FPS`;
    const obs=stream.observation;
    $(`${role}Observation`).textContent = obs ? `${obs.label||obs.colour} · ${obs.count} ${L('个候选','candidates')} · (${obs.center.join(', ')}) px` : L('无新鲜目标观测','No fresh target observation');
    const rec=stream.recording;
    $(`${role}Recording`).textContent = rec ? chineseText(rec.error) || L(`${rec.active?'正在录制':'记录已结束'} · ${rec.frames} 帧 · ${rec.codec}无损`,`${rec.active?'Recording':'Recording finished'} · ${rec.frames} frames · lossless ${rec.codec}`) : L('未录像','Not recording');
    if (rec?.active) $(role+'Recording').textContent += rec.trial_id ? ' · 本场试验 '+rec.trial_id : ' · 采集会话';
  }
  const cap=s.capabilities;
  if(cap) {
    if(!capInitialized) {
      $('capFingers').replaceChildren(...cap.fingers.map(f=>{
        const row=document.createElement('div');row.className='row';
        const label=document.createElement('label');label.className='check';
        const check=document.createElement('input');check.type='checkbox';check.id=`cap-${f.id}`;
        const name=document.createElement('strong');name.dataset.zh=f.zh;name.dataset.en=f.en;name.textContent=L(f.zh,f.en);
        check.onchange=()=>{capDirty=true;updateCapabilityCount();};label.append(check,name);
        const channels=document.createElement('span');channels.textContent=f.channels.join(' · ');row.append(label,channels);return row;
      }));
      capInitialized=true;
    }
    if(!capDirty && capRevision!==cap.revision) {
      cap.fingers.forEach(f=>$(`cap-${f.id}`).checked=f.enabled);
      $('capNote').value=cap.note;capRevision=cap.revision;
    }
    updateCapabilityCount();
  }
};

$('dualStart').onclick=async()=>{
  const streams={};
  for(const role of dualRoles) {
    const value=$(`${role}Camera`).value.trim();
    streams[role]={source:$(`${role}Source`).value,camera:value?Number(value):null,
      detector:$(`${role}Detector`).value,resolution:window.cameraResolution?.(`${role}Camera`)||'',fps:window.cameraFPS?.(`${role}Camera`)||0,target_class:$(`${role}Class`).value.trim(),video_path:$(`${role}Video`).value.trim()};
  }
  for (const role of dualRoles) {
    const session = $(role+'Fit').value.trim();
    if (session && streams[role].source === 'camera') {
      const raw = $(role+'Markers').value.trim();
      let fingertips;
      try {fingertips=JSON.parse($(role+'Tips').value.trim()||'{}');}
      catch {toast('指尖标签请输入有效 JSON',true);return;}
      streams[role].binding = {session,fingertips, label:$(role+'Tag').value.trim(),confirmed:$(role+'FitConfirm').checked,
        marker_ids:raw ? raw.split(/\s+/).map(Number) : null, marker_mm:Number($(role+'Side').value)};
    }
  }
  await act('dual_start',{streams,window_ms:Number($('dualWindow').value)});
};
$('dualStop').onclick=()=>act('dual_stop');
$('dualRecord').onclick=()=>act('dual_record',{camera_role_epochs:checkedDualCameraEpochs(state)});
$('dualRecordStop').onclick=()=>act('dual_record_stop');
$('capNote').oninput=()=>{capDirty=true;updateCapabilityCount();};
$('capSave').onclick=async()=>{
  const fingers=state.capabilities.fingers.filter(f=>$(`cap-${f.id}`).checked).map(f=>f.id);
  if(await act('capabilities_save',{enabled_fingers:fingers,note:$('capNote').value})) {capDirty=false;capRevision=-1;window.renderDual(state);}
};
window.renderDual(state);
