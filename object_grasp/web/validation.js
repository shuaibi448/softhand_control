'use strict';
const validationCard=document.createElement('article');validationCard.className='card';validationCard.id='intrinsicsValidationCard';
validationCard.innerHTML=`<div class="card-head"><span class="icon-tile glyph">&#xE9D9;</span><div><h2>4 · 独立尺寸核验</h2><p>用新照片中的棋盘确定平面，测量旁边独立尺子的长度。建议在中心、四周和不同距离各核验一次。</p></div></div>
<p id="validationFit" role="status"></p>
<label class="check"><input id="validationConfirm" type="checkbox">确认：这是未加入拟合的新照片；尺子刻度面与棋盘共面；同一物理相机、分辨率和对焦状态。</label>
<div class="buttons"><button id="validationCapture" class="primary">拍摄核验照片</button></div>
<p id="validationError" class="notice" role="alert" hidden></p>
<div id="validationFrozen" hidden>
  <p id="validationPhotoInfo"></p>
  <p>照片已冻结。依次点击尺子两端；可放大后精确选点。棋盘格长只用于确定平面尺度，尺子实测长度不会参与计算。</p>
  <div class="controls"><label>照片放大<select id="validationZoom"><option value="100">适应宽度</option><option value="150">150%</option><option value="200">200%</option><option value="300">300%</option></select></label><label>尺子这段的实测长度 / mm<input id="validationKnown" type="number" min="0.001" max="100000" step="any" placeholder="例如100，按实物填写"></label></div>
  <div class="validation-photo-wrap"><svg id="validationPhoto" xmlns="http://www.w3.org/2000/svg" role="img" aria-label="冻结核验照片，点击选择尺子的两个端点"><image id="validationPhotoImage"/><g id="validationMarks"/></svg></div>
  <p id="validationPoints" role="status"></p>
  <div class="buttons"><button id="validationUndo">撤销一个点</button><button id="validationMeasure" class="primary">计算并保存核验</button></div>
</div>
<p id="validationResult" class="notice" role="status" hidden></p><p id="validationPath"></p>
<p>这里只报告测量偏差，不自动判定合格，也不启用相机参数。平面不共面、纸面弯曲或选点不准都会影响结果；照片和核验记录单独保存，不加入原拟合。</p>
<details><summary>已保存的核验记录（最近20次）</summary><div id="validationHistory"></div></details>`;
$('intrinsics').append(validationCard);
const approvePanel = document.createElement('div');
approvePanel.className = 'controls';
approvePanel.innerHTML = '<label>任务允许的最大误差 / mm<input id="fitTolerance" type="number" step="any" min="0"></label><button id="approveRoleFit">审核为本角色运行参数</button>';
validationCard.append(approvePanel);
$('approveRoleFit').onclick = async () => {
  if (!confirm('确认已检查当前拟合的独立测点、实际工作距离和物理标签？')) return;
  if (await act('intrinsics_approve',{confirmed:true,tolerance_mm:Number($('fitTolerance').value)}))
    toast('已审核，请在双路观察中填写本采集组编号');
};
const validationEntry=document.createElement('button');validationEntry.id='calValidate';validationEntry.textContent='独立核验';
$('calExport').after(validationEntry);
validationEntry.onclick=()=>{
  const show=()=>validationCard.scrollIntoView({block:'start',behavior:'smooth'});
  if(calFocusDialog.open){calFocusDialog.addEventListener('close',show,{once:true});calFocusDialog.close();}else show();
};
let validationData={photo:null,history:[]},validationPoints=[],validationBusy=false,validationSessionKey='';
function validationCurrentKey(){const d=calState?.session;return d?`${d.id}:${d.revision}:${JSON.stringify(d.result?.camera_matrix)}:${JSON.stringify(d.result?.dist_coeffs)}`:'';}
function validationReady(){const d=calState?.session;return Boolean(calState?.editable&&d?.result&&d.result.revision===d.revision&&calState.selected>=15&&!calState.busy);}
function renderValidation(){
  const d=calState?.session,photo=validationData.photo,ready=validationReady();
  $('validationFit').textContent=d?.result ? `${ready?'当前参数':'历史参数'}：${d.camera_label} · ${d.image_size.join(' × ')} px · 标定组 ${d.id} · ${d.cols} × ${d.rows} / ${d.square_mm} mm${calState.editable?'':' · 要拍摄新照片，请先确认并恢复此组。'}`:'请先新建或恢复标定组，完成至少15张照片及当前试算。';
  $('validationCapture').disabled=validationBusy||!ready||!$('validationConfirm').checked;
  validationEntry.disabled=!ready&&!calScoped;
  $('approveRoleFit').disabled=calScoped&&!ready;
  $('validationFrozen').hidden=!photo;
  $('validationMeasure').disabled=validationBusy||!ready||!photo||validationPoints.length!==2||!$('validationConfirm').checked;
  $('validationUndo').disabled=validationBusy||!validationPoints.length;
  $('validationPoints').textContent=validationPoints.length?validationPoints.map((p,i)=>`端点${i+1}：(${p[0].toFixed(1)}, ${p[1].toFixed(1)}) px`).join(' · '):'尚未选点，请点击尺子第一端。';
  const marks=$('validationMarks');marks.replaceChildren();
  const make=(tag,attrs)=>{const node=document.createElementNS('http://www.w3.org/2000/svg',tag);for(const [k,v] of Object.entries(attrs))node.setAttribute(k,String(v));return node;};
  const scale=photo?photo.image_size[0]/700:1;
  if(validationPoints.length===2)marks.append(make('line',{x1:validationPoints[0][0],y1:validationPoints[0][1],x2:validationPoints[1][0],y2:validationPoints[1][1],stroke:'var(--accent)','stroke-width':2*scale}));
  for(const [i,p] of validationPoints.entries()){
    marks.append(make('circle',{cx:p[0],cy:p[1],r:6*scale,fill:'none',stroke:'var(--accent)','stroke-width':2*scale}));
    const text=make('text',{x:p[0]+9*scale,y:p[1]-9*scale,fill:'var(--text)','font-size':16*scale});text.textContent=String(i+1);marks.append(text);
  }
}
function applyValidation(data){
  const changed=data.photo?.id!==validationData.photo?.id;validationData=data;
  if(changed){validationPoints=[];$('validationResult').hidden=true;$('validationKnown').value='';$('validationZoom').value='100';$('validationPhoto').style.width='100%';}
  const photo=data.photo;
  if(photo){
    const [w,h]=photo.image_size;$('validationPhoto').setAttribute('viewBox',`0 0 ${w} ${h}`);$('validationPhoto').setAttribute('width',w);$('validationPhoto').setAttribute('height',h);
    $('validationPhotoImage').setAttribute('width',w);$('validationPhotoImage').setAttribute('height',h);$('validationPhotoImage').setAttribute('href',`data:image/jpeg;base64,${photo.jpeg}`);
    $('validationPhotoInfo').textContent=`冻结照片 ${photo.image_size.join(' × ')} px · 拍摄于 ${photo.captured_at} · 棋盘姿态拟合 RMS ${photo.pose_rms_px.toFixed(3)} px（不是尺子误差）`;
  }else $('validationPhotoImage').removeAttribute('href');
  $('validationHistory').replaceChildren(...data.history.map(item=>{
    const row=document.createElement('p');row.textContent=`${item.measured_at} · 实测 ${item.known_mm.toFixed(3)} mm → 测得 ${item.measured_mm.toFixed(3)} mm · 偏差 ${item.signed_error_mm.toFixed(3)} mm · ${item.relative_error_percent.toFixed(2)}%${item.current_fit?'':' · 历史参数'}\n${item.path}`;return row;
  }));
  renderValidation();
}
async function refreshValidation(){
  const query=calQuery(), key=validationCurrentKey();
  try{const response=await fetch(`/api/intrinsics/validation?${query}`);if(!response.ok)throw Error('读取核验记录失败');const data=await response.json();if(query===calQuery()&&key===validationCurrentKey())applyValidation(data);}
  catch(error){$('validationError').hidden=false;$('validationError').textContent=error.message;}
}
async function validationAction(task,args){
  if(validationBusy)return;validationBusy=true;$('validationError').hidden=true;renderValidation();
  try{
    const response=await fetch('/api/do',{method:'POST',headers:{'Content-Type':'application/json','X-Workbench-Token':state.token},body:JSON.stringify({action:`intrinsics_validation_${task}`,...args})});
    const body=await response.json();if(!response.ok||!body.ok)throw Error(chineseText(body.error||'核验失败'));
    applyValidation(body.validation);$('validationPath').textContent=body.path;
    if(body.measurement){const m=body.measurement;$('validationResult').hidden=false;$('validationResult').textContent=`实测 ${m.known_mm.toFixed(3)} mm · 测得 ${m.measured_mm.toFixed(3)} mm · 偏差 ${m.signed_error_mm>=0?'+':''}${m.signed_error_mm.toFixed(3)} mm · 绝对误差 ${m.absolute_error_mm.toFixed(3)} mm（${m.relative_error_percent.toFixed(2)}%）`;validationCard.dispatchEvent(new Event('validation-measured'));}
  }catch(error){$('validationError').hidden=false;$('validationError').textContent=error.message;}
  finally{validationBusy=false;renderValidation();}
}
$('validationCapture').onclick=()=>validationAction('capture',{confirmed:$('validationConfirm').checked});
$('validationMeasure').onclick=()=>validationAction('measure',{capture_id:validationData.photo?.id,points:validationPoints,known_mm:Number($('validationKnown').value),confirmed:$('validationConfirm').checked});
$('validationConfirm').onchange=renderValidation;
$('validationUndo').onclick=()=>{validationPoints.pop();$('validationResult').hidden=true;renderValidation();};
$('validationZoom').onchange=()=>{$('validationPhoto').style.width=$('validationZoom').value+'%';};
$('validationPhoto').onclick=event=>{
  if(validationBusy||!validationData.photo||validationPoints.length>=2)return;
  const svg=$('validationPhoto'),matrix=svg.getScreenCTM();if(!matrix)return;
  const p=new DOMPoint(event.clientX,event.clientY).matrixTransform(matrix.inverse()),[w,h]=validationData.photo.image_size;
  if(p.x<0||p.y<0||p.x>w-1||p.y>h-1)return;
  validationPoints.push([p.x,p.y]);$('validationResult').hidden=true;renderValidation();
};
setInterval(()=>{
  if($('intrinsics').hidden)return;
  const key=calQuery()+':'+validationCurrentKey()+':'+calState?.editable;
  if(key!==validationSessionKey){validationSessionKey=key;$('validationConfirm').checked=false;$('validationPath').textContent='';$('validationError').hidden=true;applyValidation({photo:null,history:[]});refreshValidation();}
  renderValidation();
},700);
renderValidation();
