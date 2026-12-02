'use strict';
const cameraDialog=document.createElement('dialog');cameraDialog.className='camera-dialog';cameraDialog.id='cameraDialog';
cameraDialog.setAttribute('aria-label','相机设置');
cameraDialog.innerHTML=`<div class="card-head"><span class="icon-tile glyph">&#xE713;</span><div><h2>相机设置</h2><p>在这里统一选择设备、调整分辨率与帧率。硬件参数在打开或重新打开相机后生效。</p></div><button id="cameraDialogClose">完成</button></div>
<label class="camera-target-label">设置哪一路<select id="cameraSettingsTarget"></select></label>
<div class="controls"><label>搜索编号上限（0～32，包含该编号）<input id="cameraMax" aria-label="搜索编号上限" type="number" min="0" max="32" step="1" value="9" required><span id="cameraRange">将搜索编号 0～9，共 10 个编号</span></label></div>
<div class="buttons"><button id="cameraScan" class="primary">搜索相机</button><button id="cameraCancel">取消搜索</button></div>
<p id="cameraScanState" role="status">尚未搜索，点击“搜索相机”查找已连接的设备。</p>
<div id="cameraParameterPanels"></div>
<div id="cameraPreviewSettings" class="controls"></div>
<p id="cameraSettingsActual" class="notice" role="status"></p>
<div class="buttons" id="cameraSettingsActions"><button id="cameraApply" class="primary">应用并打开相机</button><button id="cameraUnbind" hidden>解除设备绑定</button><button id="cameraStop">停止此画面</button></div>
<p id="cameraSettingsMessage" role="status"></p>
<p id="cameraSettingsError" class="notice" role="alert" hidden></p>
<section id="cameraDiscovery" aria-label="搜索结果与范围"><h3>搜索结果与范围</h3><p>检测会短暂打开相机并读取一帧；正在采集时请先停止。编号不代表固定物理身份，请通过预览核对。</p>
<div id="cameraDevices" class="cal-photos"></div>
<p>未发现时仍可手动填写编号，也可检查连接、驱动、权限或占用。搜索结果不自动启用标定参数。</p></section>`;

document.body.append(cameraDialog);
let cameraState=null, cameraPolling=false, cameraListKey='';
const cameraBindings=[['camera','单路观察'],['calCamera','内参标定'],['palmCamera','手心相机'],['elbowCamera','手肘相机']];
const resolutionModes=['640x480','800x600','1280x720','1280x960','1600x1200','1920x1080','2560x1440','3280x2464','3840x2160'];
const resolutionValue=id=>$(`${id}Resolution`)?.value||'';
window.cameraResolution=resolutionValue;
const fpsValue=id=>Number($(`${id}FPS`)?.value||0);
window.cameraFPS=fpsValue;
const fpsOptions=()=>[new Option('相机默认帧率','0'),...[15,24,25,30,50,60,120].map(fps=>new Option(`${fps} FPS`,String(fps)))];
function syncSingleCamera(index,resolution,fps=fpsValue('calCamera'),role='single') {
  $('source').value='camera';$('camera').value=String(index);$('calCamera').value=String(index);
  $('cameraLabel').hidden=false;$('detector').value='hsv';visionControls();
  $('cameraResolution').value=$('calCameraResolution').value=resolution;
  $('cameraFPS').value=$('calCameraFPS').value=String(fps);
  $('calRole').value=role;
  if(role==='single'&&(!$('calLabel').value.trim()||/^相机 \d+（请核对物理标签）$/.test($('calLabel').value)))$('calLabel').value=`相机 ${index}（请核对物理标签）`;
  renderCameraSettings();
}
window.syncSingleCamera=syncSingleCamera;
const roleName={palm:'手心相机',elbow:'手肘相机'};
let previousPreferences=null, savingPreference=false;
function fillCameraFields(id,binding) {
  $(id).value=binding?.camera??'';
  $(id+'Resolution').value=binding?.resolution||'';
  $(id+'FPS').value=String(binding?.fps||0);
  $(id+'Quick').value=$(id).value;
}
window.renderCameraPreferences=function(s) {
  const prefs=s.camera_preferences;
  if(!prefs)return;
  const role=prefs.role, binding=prefs.bindings[role], locked=Boolean(s.physical_trial||s.hand_bench?.pending);
  for(const name of dualRoles) {
    if(JSON.stringify(previousPreferences?.bindings[name])!==JSON.stringify(prefs.bindings[name])) {
      fillCameraFields(name+'Camera',prefs.bindings[name]);
      $(name+'FitConfirm').checked=false;
    }
  }
  if(role && (role!==previousPreferences?.role || JSON.stringify(binding)!==JSON.stringify(previousPreferences?.bindings[role]))) {
    fillCameraFields('camera',binding);
    $('cameraGeometryConfirmed').checked=false;
    if (!calScoped) {
      fillCameraFields('calCamera',binding);
      $('calLabel').value='';
      $('calConfirm').checked=false;
      $('calRole').value=role;
      clearCalPreview();
    }
  }
  if(!savingPreference)$('preferredCamera').value=role||'';
  $('preferredCamera').disabled=savingPreference||locked;
  $('preferredCameraOpen').disabled=locked||savingPreference||!binding;
  $('preferredCameraBind').disabled=locked||savingPreference||!role;
  const singleRole=dualRoles.includes(s.camera_role) ? s.camera_role : null;
  const singleStatus=renderCameraRoleCheck('single',s,singleRole?s:null);
  $('singleCameraRoleStatus').textContent=singleRole&&s.running
    ? `${roleName[singleRole]} · 设备 ${s.camera} · ${singleStatus}` : '';
  const dualStream=s.dual?.streams[role];
  const singleMatch=s.camera_role===role && s.source==='camera' && s.camera===binding?.camera;
  const stream=singleMatch && s.running ? s : dualStream?.source==='camera' && dualStream.camera===binding?.camera
    ? dualStream : singleMatch ? s : null;
  const status=stream?.running ? (stream.frame_fresh?'正在取景':'等待新画面')+' · '+
    (stream===s ? singleStatus : cameraRoleCheckLabel(checkedCameraViews.has(role)))
    : chineseText(stream?.error)||'已保存编号，打开后核对角色';
  $('preferredCameraStatus').textContent=prefs.error||(role ?
    (binding ? roleName[role]+' · 设备 '+binding.camera+' · '+status :
    roleName[role]+'已设为默认。请在“设置设备编号”中按预览绑定相机。'):'选择后，此电脑下次打开工作台会沿用该相机。');
  if(prefs!==previousPreferences && JSON.stringify(prefs)!==JSON.stringify(previousPreferences))renderCameraSettings();
  previousPreferences=prefs;
};
async function preferCamera(role) {
  savingPreference=true;
  $('preferredCamera').disabled=true;
  try {return await act('camera_prefer',{role});}
  finally {savingPreference=false;if(state)window.renderCameraPreferences(state);}
}
$('preferredCamera').onchange=()=>preferCamera($('preferredCamera').value);
$('preferredCameraBind').onclick=()=>showCameraDialog($('preferredCamera').value+'Camera');
$('preferredCameraOpen').onclick=async()=>{
  const role=$('preferredCamera').value,binding=state?.camera_preferences?.bindings[role];
  if(!binding)return;
  if($('camera').value!==String(binding.camera)||resolutionValue('camera')!==binding.resolution)$('cameraGeometryConfirmed').checked=false;
  fillCameraFields('camera',binding);
  if(await startObservation(role))document.querySelector('[data-page="observe"]').click();
};
function cameraSelect(index,target) {
  if(!cameraState || cameraState.running){toast('请等待检测结束后再选择',true);return false;}
  const value=String(index);
  if(target==='palmCamera'||target==='elbowCamera') {
    const role=target==='palmCamera'?'palm':'elbow',other=role==='palm'?'elbow':'palm';
    if($(`${other}Source`).value==='camera'&&$(`${other}Camera`).value===value){toast('手心和手肘不能使用同一个相机编号',true);return false;}
    $(`${role}Source`).value='camera';$(`${role}Source`).dispatchEvent(new Event('change'));
  }
  $(target).value=value;
  const select=$(`${target}Quick`);if(select)select.value=value;
  toast(`已选择相机 ${index}，打开画面后请核对实际设备`);
  if(target==='calCamera'&&$('calRole').value==='single'&&(!$('calLabel').value.trim()||/^相机 \d+（请核对物理标签）$/.test($('calLabel').value)))$('calLabel').value=`相机 ${index}（请核对物理标签）`;
  return true;
}
function cameraSummary(id) {
  const index=$(id).value.trim(),resolution=resolutionValue(id),fps=fpsValue(id);
  return `相机 ${index||'未选择'} · ${resolution?resolution.replace('x',' × '):'默认分辨率'} · ${fps?fps+' FPS':'默认帧率'}`;
}
function renderCameraSettings() {
  const target=$('cameraSettingsTarget').value||'calCamera';
  for(const [id] of cameraBindings) {
    $(`${id}Settings`).hidden=id!==target;
    $(`${id}Summary`).textContent=cameraSummary(id);
  }
  $('cameraPreviewSettings').hidden=target!=='calCamera';
  const dual=target==='palmCamera'||target==='elbowCamera';
  const role=dual?target.replace('Camera',''):null;
  const stream=dual&&!(state?.running&&state.camera_role===role)?state?.dual?.streams[role]:state;
  $('cameraSettingsActual').textContent=stream?.source==='camera' ?
    `当前相机 ${stream.camera} · 实际 ${stream.actual_camera_size?.join(' × ')||'等待画面'} 像素 · 实际收帧 ${stream.capture_fps||0} FPS · 驱动报告 ${stream.driver_fps||'未知'} FPS${stream.error?' · '+chineseText(stream.error):''}`:'该路尚未打开真实相机。';
  $('cameraApply').textContent=dual?'保存设备绑定':'应用并打开相机';
  $('cameraUnbind').hidden=!dual||!state?.camera_preferences?.bindings[role];
  $('cameraStop').disabled=!stream?.running;
  $('cameraSettingsMessage').textContent=dual?'这里只保存设备编号。打开后请按安装位置核对实时画面；编号有变化时重新绑定。':'分辨率与帧率以设备实际输出为准。改设置不会立即中断当前画面，点击“应用并打开相机”才会重开；切换分辨率需新建标定组。';
}
function showCameraDialog(target='calCamera') {
  $('cameraSettingsError').hidden=true;
  $('cameraSettingsTarget').value=target;
  renderCameraSettings();
  if(!cameraDialog.open)cameraDialog.showModal();
  pollCameras();
}
window.showCameraSettings=showCameraDialog;
for(const [id,label] of cameraBindings) {
  const input=$(id),slot=input.parentElement;
  const panel=document.createElement('div');panel.id=`${id}Settings`;panel.className='camera-settings-panel';panel.hidden=true;
  const controls=document.createElement('div');controls.className='controls';
  const deviceLabel=document.createElement('label');deviceLabel.textContent='实际设备编号';
  input.setAttribute('aria-label',`${label}实际设备编号`);
  const select=document.createElement('select');select.id=`${id}Quick`;select.setAttribute('aria-label',`${label}快速选择相机`);
  select.innerHTML='<option value="">检测后快速选择相机，也可手动填写编号</option>';
  select.onchange=()=>{if(select.value!==''&&!cameraSelect(Number(select.value),id))select.value=input.value;renderCameraSettings();};
  deviceLabel.append(select,input);
  const resolution=document.createElement('select');resolution.id=`${id}Resolution`;resolution.setAttribute('aria-label',`${label}请求分辨率`);
  resolution.replaceChildren(new Option('相机默认分辨率',''),...resolutionModes.map(mode=>new Option(mode.replace('x',' × '),mode)));
  const resolutionLabel=document.createElement('label');resolutionLabel.textContent='请求分辨率';resolutionLabel.append(resolution);
  const fps=document.createElement('select');fps.id=`${id}FPS`;fps.setAttribute('aria-label',`${label}请求帧率`);fps.replaceChildren(...fpsOptions());
  const fpsLabel=document.createElement('label');fpsLabel.textContent='相机请求帧率';fpsLabel.append(fps);
  controls.append(deviceLabel,resolutionLabel,fpsLabel);panel.append(controls);$('cameraParameterPanels').append(panel);
  const summary=document.createElement('span');summary.id=`${id}Summary`;summary.className='camera-summary';
  slot.append(summary);
  for(const field of [input,resolution,fps])field.addEventListener('input',renderCameraSettings);
  for(const field of [resolution,fps])field.addEventListener('change',renderCameraSettings);
  $('cameraSettingsTarget').append(new Option(label,id));
}
$('cameraSettingsTarget').onchange=renderCameraSettings;
$('cameraPreviewSettings').append($('calPreviewFPS').parentElement);
function calibrationSettingsTarget() {
  const role=$('calRole').value;
  return role!=='single'&&!state?.camera_preferences?.bindings[role] ? role+'Camera' : 'calCamera';
}
const previewSettingsButton=document.createElement('button');previewSettingsButton.id='calPreviewSettingsButton';previewSettingsButton.textContent='相机设置';previewSettingsButton.onclick=()=>showCameraDialog(calibrationSettingsTarget());
$('calFPSStatus').before(previewSettingsButton);
// Opening and stopping live camera sources now live in this shared settings window.
$('calOpen').hidden=true;$('calStop').hidden=true;
$('cameraSettingsActions').append($('calOpen'),$('calStop'));
const globalButton=document.createElement('button');globalButton.id='cameraSettingsGlobal';globalButton.textContent='相机设置';
globalButton.onclick=()=>showCameraDialog(!$('intrinsics').hidden?calibrationSettingsTarget():!$('dual').hidden||!$('agent').hidden?(state?.camera_preferences?.role||'palm')+'Camera':'camera');
document.querySelector('header').append(globalButton);
$('cameraApply').onclick=async()=>{
  const target=$('cameraSettingsTarget').value;
  $('cameraApply').disabled=true;
  $('cameraSettingsError').hidden=true;
  try {
    const index=Number($(target).value);
    if(!$(target).value.trim()||!Number.isInteger(index)||index<0||index>32){toast('请填写0～32的设备编号',true);return;}
    if(target==='palmCamera'||target==='elbowCamera') {
      const role=target==='palmCamera'?'palm':'elbow',other=role==='palm'?'elbow':'palm';
      if($(`${other}Source`).value==='camera'&&$(`${other}Camera`).value===String(index)){toast('手心和手肘不能使用同一个相机编号',true);return;}
      $(`${role}Source`).value='camera';$(`${role}Source`).dispatchEvent(new Event('change'));
      if(await act('camera_bind',{role,binding:{camera:index,resolution:resolutionValue(target),fps:fpsValue(target)}}))cameraDialog.close();
    } else {
      let opened=false;
      if(target==='calCamera')opened=await $('calOpen').onclick();
      else { $('source').value='camera';visionControls();opened=await $('start').onclick(); }
      await poll();
      if(opened&&state?.source==='camera'&&state.camera===index&&state.running) {
        cameraDialog.close();document.querySelector(`[data-page="${target==='calCamera'?'intrinsics':'observe'}"]`).click();
      }
    }
  } finally {
    $('cameraApply').disabled=false;renderCameraSettings();
    if(cameraDialog.open&&!$('toast').hidden&&$('toast').classList.contains('error')) {
      $('cameraSettingsError').hidden=false;$('cameraSettingsError').textContent=$('toast').textContent;
    }
  }
};
$('cameraUnbind').onclick=async()=>{
  const role=$('cameraSettingsTarget').value.replace('Camera','');
  if(await act('camera_bind',{role,binding:null}))cameraDialog.close();
  else {$('cameraSettingsError').hidden=false;$('cameraSettingsError').textContent=$('toast').textContent;}
};
$('cameraStop').onclick=async()=>{
  const target=$('cameraSettingsTarget').value;
  if((target==='palmCamera'||target==='elbowCamera')&&!(state?.running&&target===state.camera_role+'Camera'))await act('dual_stop',{role:target.replace('Camera','')});
  else await act('stop_preview');
  renderCameraSettings();
};
cameraDialog.addEventListener('close',renderCameraSettings);
renderCameraSettings();
function renderCameras() {
  if(!cameraState)return;
  const c=cameraState;
  $('cameraScan').disabled=c.running;$('cameraCancel').disabled=!c.running;
  $('cameraScanState').textContent=c.error || (c.running?`正在检测：已检查 ${c.checked}/${c.total}，发现 ${c.devices.length} 台。`:
    c.total?`${c.cancelled?'检测已取消':'检测结束'}：已检查 ${c.checked}/${c.total}，发现 ${c.devices.length} 台可读取的相机。`:'尚未搜索，点击“搜索相机”查找已连接的设备。');
  const key=JSON.stringify([c.running,c.devices]);
  if(key===cameraListKey)return;cameraListKey=key;
  for(const [id] of cameraBindings) {
    const select=$(`${id}Quick`),old=select.value;
    select.replaceChildren(new Option('请选择相机（也可手动填编号）',''),...c.devices.map(d=>new Option(`相机 ${d.index} · ${d.width}×${d.height}`,String(d.index))));
    select.value=old;select.disabled=c.running;
  }
  $('cameraDevices').replaceChildren(...c.devices.map(d=>{
    const card=document.createElement('article');card.className='cal-photo';
    const img=document.createElement('img');img.src=`data:image/jpeg;base64,${d.preview}`;img.alt=`相机 ${d.index} 检测时预览`;
    const title=document.createElement('strong');title.textContent=`相机 ${d.index} · ${d.width} × ${d.height}`;
    const note=document.createElement('p');note.textContent='检测时的单帧预览，不是实时画面。';card.append(img,title,note);
    const button=document.createElement('button');button.textContent='选择此相机';button.disabled=c.running;
    button.onclick=()=>{
      if(cameraSelect(d.index,$('cameraSettingsTarget').value)) {
        renderCameraSettings();$('cameraParameterPanels').scrollIntoView({block:'start',behavior:'smooth'});
      }
    };card.append(button);
    return card;
  }));
}
async function pollCameras() {
  if(cameraPolling)return;cameraPolling=true;
  try {const response=await fetch('/api/cameras',{signal:AbortSignal.timeout(2500)});if(!response.ok)throw Error();cameraState=await response.json();renderCameras();}
  catch(_error){$('cameraScanState').textContent='相机检测服务连接中断';$('cameraScan').disabled=true;}
  finally{cameraPolling=false;}
}
$('cameraScan').onclick=async()=>{
  $('cameraSettingsError').hidden=true;
  const max=Number($('cameraMax').value);
  if(!$('cameraMax').value.trim()||!Number.isInteger(max)||max<0||max>32) {
    $('cameraSettingsError').hidden=false;$('cameraSettingsError').textContent='搜索编号上限请填写0～32的整数。';
    $('cameraMax').focus();return;
  }
  if(!await act('cameras_scan',{max_index:max})) {
    $('cameraSettingsError').hidden=false;$('cameraSettingsError').textContent=$('toast').textContent;
  }
  await pollCameras();
};
$('cameraMax').oninput=()=>{
  const value=$('cameraMax').value,max=Number(value);
  $('cameraRange').textContent=value.trim()&&Number.isInteger(max)&&max>=0&&max<=32?`将搜索编号 0～${max}，共 ${max+1} 个编号`:'请填写0～32的整数';
};
$('cameraCancel').onclick=async()=>{await act('cameras_cancel');await pollCameras();};
$('cameraDialogClose').onclick=()=>cameraDialog.close();
setInterval(()=>{if(cameraDialog.open||cameraState?.running)pollCameras();if(cameraDialog.open)renderCameraSettings();},700);
