'use strict';
const $=id=>document.getElementById(id);
let token=new URLSearchParams(location.hash.slice(1)).get('access')||'';
let current=null,uploading=false,polling=false,loadingModels=false,modelLoadAttempted=false;
function notice(message){$('notice').textContent=message||'';$('notice').hidden=!message;}
async function api(path,options={}){
 const response=await fetch(path,{...options,credentials:'same-origin',headers:{...(token?{Authorization:'Bearer '+token}:{}),'Content-Type':'application/json',...options.headers}});
 let data;try{data=await response.json();}catch{throw Error('Chưa đọc được phản hồi từ app.');}
 if(!response.ok)throw Error(data.error||data.detail||'Thao tác chưa hoàn tất.');return data;
}
function element(tag,text,cls){const n=document.createElement(tag);if(text!==undefined)n.textContent=text;if(cls)n.className=cls;return n;}
const stages={imported:'Đã nhận phim',queued:'Đang chuẩn bị',extracting:'Đang lấy phụ đề',translating:'Đang dịch',exporting:'Đang tạo video',ready:'Đang chuẩn bị kết quả',completed:'Đã có kết quả',failed:'Cần tiếp tục',interrupted:'Đã lưu tiến độ',cancelled:'Đã tạm dừng',paused:'Đã tạm dừng',waiting_live:'Đang chờ tài nguyên'};
const selectedFiles = [];
let playbackGeneration=0,captionRequest=0,subtitleTrack,playingId,loadedCount;
async function loadCaptions(job, generation){
 const request=++captionRequest;
 const cues=await api('/api/films/'+encodeURIComponent(job.id)+'/captions');
 if(generation!==playbackGeneration || request!==captionRequest)return;
 const track=subtitleTrack;
 while(track.cues?.length)track.removeCue(track.cues[0]);
 for(const cue of cues)track.addCue(new VTTCue(cue.start/1000,cue.end/1000,cue.text.replaceAll('&','&amp;').replaceAll('<','&lt;')));
 loadedCount=cues.length;
 track.mode='showing';
}
async function play(job) {
 const generation=++playbackGeneration, player=$('player');
 $('player-box').hidden=false; $('playing').textContent=job.name;
 $('play-status').textContent=''; player.src=job.preview_url;
 const track=subtitleTrack??=player.addTextTrack('subtitles','Tiếng Việt','vi');
 track.mode='hidden';
 while(track.cues?.length)track.removeCue(track.cues[0]);
 playingId=job.id;
 loadedCount=-1;
 await loadCaptions(job,generation);
 if(generation!==playbackGeneration)return;
 player.play().catch(()=>{if(generation===playbackGeneration)$('play-status').textContent='Nhấn phát. Nếu trình duyệt không đọc được định dạng này, hãy tải SRT hoặc chọn xuất MP4.';});
}
const ocrReviews=new Map();
function ocrControls(job){
 const config=ocrReviews.get(job.id)??{roi:job.options.roi.slice(), time:(job.ocr_preview_at||0)/1000, preview:job.ocr_preview_id, message:''};
 ocrReviews.set(job.id,config);
 const box=element('fieldset');box.className='ocr-preview';
 box.append(element('legend','Thử OCR tại cảnh có chữ'));
 function invalidate(){
  config.confirmBlank=false;config.dirty=true;config.version=(config.version||0)+1;
  const start=box.parentElement?.querySelector('.ocr-start');if(start)start.disabled=true;
 }
 const timeLabel=element('label','Mốc thử (giây)');
 const time=element('input');time.type='number';time.min=0;time.step=.001;
 time.value=config.time;time.oninput=()=>{config.time=time.value;invalidate();};timeLabel.append(time);box.append(timeLabel);
 if(playingId===job.id){
  const useTime=element('button','Dùng mốc đang xem','secondary');
  useTime.onclick=()=>{time.value=$('player').currentTime.toFixed(3);config.time=time.value;invalidate();};box.append(useTime);
 }
 const options=element('div',undefined,'options');
 for(const [i,name] of ['Trái','Trên','Phải','Dưới'].entries()){
  const label=element('label',name+' (0–1)'),input=element('input');
  input.type='number';input.min=0;input.max=1;input.step=.01;input.value=config.roi[i];
  input.oninput=()=>{config.roi[i]=input.value;invalidate();};label.append(input);options.append(label);
 }
 box.append(options);
 const result=element('p',config.message);result.setAttribute('role','status');
 const image=element('img');image.alt='Vùng ảnh dùng để thử OCR';image.className='ocr-crop';
 if(config.jpeg)image.src='data:image/jpeg;base64,'+config.jpeg;else image.hidden=true;
 const test=element('button','Thử OCR','secondary');test.disabled=current.busy||Boolean(config.testing);
 test.onclick=async()=>{
  invalidate();const version=config.version;test.disabled=true;config.testing=true;
  config.message=result.textContent='Đang đọc khung hình…';
  try{
   const data=await api('/api/films/'+job.id+'/ocr-preview',{method:'POST',
    body:JSON.stringify({timestamp_ms:time.value===''?null:Math.round(Number(time.value)*1000),
     roi:config.roi.map(v=>v===''?null:Number(v))})});
   if(config.version!==version){config.message='Vùng hoặc mốc đã đổi. Hãy thử OCR lại.';return;}
   config.message=result.textContent=data.text?data.text+' · '+(data.timestamp_ms/1000).toFixed(3)+' giây':
    'Chưa đọc được chữ. Kiểm tra vùng và mốc đang chọn.';
   config.jpeg=data.jpeg;config.preview=data.preview_id;config.empty=!data.text.trim();config.dirty=false;config.testing=false;await refresh();
  }catch(e){config.message=result.textContent=e.message;}
  finally{test.disabled=false;config.testing=false;}
 };
 box.append(test,result,image);
 if(config.empty&&!config.dirty){
  const confirm=element('button','Xác nhận dùng vùng chưa đọc được chữ','secondary');
  confirm.onclick=()=>{config.confirmBlank=true;refresh();};box.append(confirm);
 }
 return box;
}
function reviewList(job){
 const details=element('details');
 details.append(element('summary',`Câu OCR cần rà soát (${job.progress.ocr_review})`));
 const list=element('ol'), more=element('button','Xem thêm','secondary');
 let offset=0;
 more.onclick=async()=>{
  more.disabled=true;
  try{
   const data=await api(`/api/films/${job.id}/ocr-review?offset=${offset}`);
   for(const row of data.rows)list.append(element('li',`${(row.timestamp_ms/1000).toFixed(3)} giây · ${row.text}`));
   offset+=data.rows.length;more.hidden=offset>=data.total;
  }catch(e){notice(e.message);}finally{more.disabled=false;}
 };
 details.ontoggle=()=>{if(details.open&&!offset&&!more.disabled)more.click();};
 details.className='ocr-review-list';
 details.append(list,more);return details;
}
function renderJobs(jobs){
 const openReviews=new Map([...$('jobs').querySelectorAll('.ocr-review-list[open]')].map(el=>[el.dataset.job,el]));
 if(document.activeElement?.closest('.ocr-preview')?.matches(':focus-within') &&
    document.activeElement.matches('input'))return;
 $('jobs').replaceChildren();if(!jobs.length){$('jobs').append(element('p','Phim và kết quả sẽ xuất hiện ở đây.','empty'));return;}
 for(const job of jobs){
  const card=element('article',undefined,'job');card.append(element('h3',job.name));
  card.append(element('p',stages[job.status]||'Đang xử lý'));
  const p=job.progress||{};if(p.segments)card.append(element('p',`Đã dịch ${p.translated||0}/${p.segments} câu`));
  const progress=element('progress');progress.max=100;
  const scanning=job.long_ocr&&!job.extraction_complete;
  progress.value=Number(scanning?p.ocr_percent:p.percent)||0;
  progress.setAttribute('aria-label',scanning?'Tiến độ OCR':'Tiến độ công đoạn');
  if(scanning)card.append(element('span',`OCR ${progress.value}%`));
  card.append(progress);
  if(job.long_ocr&&job.status==='imported')card.append(ocrControls(job));
  if(p.ocr_review){
   const review=openReviews.get(job.id)||reviewList(job);review.dataset.job=job.id;card.append(review);
  }
  if(job.early_drafts && !job.extraction_complete && p.translated)
   card.append(element('p','Phụ đề nháp đang cập nhật khi quét phim.'));
  if(job.error)card.append(element('p',job.error,'error'));
  const actions=element('div',undefined,'job-actions');
  for(const output of job.outputs||[]){if(!['mp4','srt'].includes(output.format))continue;const a=element('a',output.format==='mp4'?'Tải video':'Tải phụ đề SRT','button');a.href=output.url;a.download='';actions.append(a);}
  if(job.active_provider)card.append(element('p',job.active_provider==='chatgpt'?'Nhà cung cấp: ChatGPT':'Nhà cung cấp: Gemini'));
  if(job.preview_url){
   const watch=element('button','Xem phim','secondary');watch.onclick=()=>play(job).catch(e=>notice(e.message));actions.append(watch);
  }
  if(job.outputs.some(o=>o.format==='srt')&&!job.outputs.some(o=>o.format==='mp4')){
   const render=element('button','Xuất MP4','secondary');render.disabled=current.busy;
   render.onclick=async()=>{try{await api('/api/films/'+job.id+'/mp4',{method:'POST'});await refresh();}catch(e){notice(e.message);}};actions.append(render);
  }
  const active=current.busy&&current.active_id===job.id;
  if(active||['ready','imported','failed','interrupted','cancelled'].includes(job.status)){
   const action=active?'pause':'resume',button=element('button',active?'Tạm dừng':job.long_ocr&&job.status==='imported'?'Bắt đầu quét':'Tiếp tục','secondary');
   if(!active&&job.long_ocr&&job.status==='imported')button.classList.add('ocr-start');
   const review=ocrReviews.get(job.id);
   const preparing=job.long_ocr&&job.status==='imported';
   button.disabled=uploading||(preparing&&(!review?.preview||review.preview!==job.ocr_preview_id||
    review.dirty||review.testing||(!job.ocr_preview_checked&&!review.confirmBlank)))||(!active&&(current.busy||(job.active_provider==='gemini'?!current.gemini_ready:!current.account.plan_enabled)));
   button.onclick=async()=>{button.disabled=true;try{const query=preparing?'?'+new URLSearchParams({preview_id:review.preview,confirm_blank:String(!!review.confirmBlank)}):'';await api(`/api/films/${encodeURIComponent(job.id)}/${action}`+query,{method:'POST'});notice('');await refresh();}catch(e){notice(e.message);button.disabled=false;}};actions.append(button);
  }
  card.append(actions);$('jobs').append(card);
 }
}
async function refresh(){
 if(polling)return;polling=true;
 try{
  current=await api('/api/state');const a=current.account;
  $('account-name').textContent=a.connected?(a.email||'Tài khoản ChatGPT đã kết nối'):'Kết nối ChatGPT để bắt đầu';
  $('account-status').textContent=a.error||(a.retry_seconds?`Đang chờ ChatGPT ${a.retry_seconds} giây trước khi gửi lại.`:a.plan_enabled?'Đang dùng gói ChatGPT đã cấp quyền cho app.':a.connected?'Đã đăng nhập; chưa được cấp quyền sử dụng gói.':'Đăng nhập lần đầu và cho phép app sử dụng gói ChatGPT của bạn.');
  $('login').textContent=a.connected?'Kết nối lại ChatGPT':'Continue with ChatGPT';$('login').disabled=current.busy||uploading;
  const waits=Object.entries(current.waits||{}).map(([name,until])=>[name,Math.ceil(until-Date.now()/1000)]).filter(([,seconds])=>seconds>0);
  if(waits.length)$('account-status').textContent+=' '+waits.map(([name,seconds])=>name+': chờ '+seconds+' giây.').join(' ');
  $('grant').hidden=!a.connected||a.plan_enabled;$('grant').disabled=current.busy||uploading;
  $('logout').hidden=!a.connected;$('logout').disabled=current.busy||uploading;
  const options=a.models||[];const signature=JSON.stringify(options);
  if($('model').dataset.options!==signature){$('model').replaceChildren(...options.map(m=>{const o=element('option',m.name);o.value=m.id;return o;}));$('model').dataset.options=signature;}
  $('model').value=a.model;$('model').disabled=current.busy||uploading||!options.length;
  $('source').disabled=current.busy||uploading;
  updateControls();
  $('data-location').textContent='Nơi lưu phim và tiến độ: '+current.data_location;
  renderJobs(current.jobs||[]);
  const playing=current.jobs?.find(job=>job.id===playingId);
  if(playing?.early_drafts && loadedCount>=0 && playing.progress.translated!==loadedCount)
   await loadCaptions(playing,playbackGeneration);
  if(!current.media_ready)notice('Chưa tìm thấy bộ xử lý video trên máy.');
  if(a.plan_enabled&&!options.length&&!loadingModels&&!modelLoadAttempted&&!current.busy){
   loadingModels=true;modelLoadAttempted=true;
   try{await api('/api/account/models',{method:'POST'});}catch(e){notice(e.message);}finally{loadingModels=false;}
  }
 }catch(e){notice(e.message);}finally{polling=false;}
}
async function login(plan){
 const target=window.open('about:blank','chatgpt-personal-sign-in');
 try{const data=await api('/api/account/login?plan='+plan,{method:'POST'});modelLoadAttempted=false;notice('');if(target)target.location.href=data.url;else{const a=element('a','Mở trang đăng nhập ChatGPT');a.href=data.url;a.target='_blank';a.rel='noopener noreferrer';notice('Trình duyệt chưa mở trang đăng nhập. ');$('notice').append(a);}}
 catch(e){if(target)target.close();notice(e.message);}
};
$('login').onclick=()=>login(true);
$('grant').onclick=()=>login(true);
$('logout').onclick=async()=>{try{const result=await api('/api/account/logout',{method:'POST'});notice(result.revoked?'Đã ngắt kết nối.':'Đã ngắt trên máy; chưa xác nhận thu hồi phiên từ xa. Bạn có thể ngắt app trong phần cài đặt ChatGPT.');modelLoadAttempted=false;await refresh();}catch(e){notice(e.message);}};
$('model').onchange=async()=>{try{await api('/api/account/model',{method:'POST',body:JSON.stringify({model:$('model').value})});await refresh();}catch(e){notice(e.message);}};
function updateControls(){
 if(!current)return;
 const longOcr=$('provider').value==='long-ocr', gemini=longOcr||$('provider').value==='gemini', locked=current.busy||uploading;
 $('gemini-options').hidden=!gemini;
 $('fallback-option').hidden=longOcr;
 for(const id of ['provider','gemini-model','gemini-key','set-key','fallback','glossary','scene-notes'])$(id).disabled=locked;
 const enabled=gemini?current.gemini_ready&&$('gemini-model').value.trim()&&(longOcr||!$('fallback').checked||current.account.plan_enabled):current.account.plan_enabled&&current.account.model;
 $('file').disabled=locked||!current.media_ready;
 $('translate').disabled=$('file').disabled||!enabled||!selectedFiles.length||
  (longOcr&&(selectedFiles.length!==1||$('source').value!=='zh'));
 $('translate').textContent=longOcr?'Đưa phim vào để thử OCR':'Dịch video';
 $('drop').classList.toggle('disabled',$('file').disabled);
 $('scene-notes').disabled=locked||selectedFiles.length>1;
}
function showSelection(){
 const box=$('selection');box.replaceChildren();
 if(selectedFiles.length===1)box.append(element('p',selectedFiles[0].name));
 if(selectedFiles.length>1){
  box.append(element('strong','Thứ tự tập'));const list=element('ol');
  selectedFiles.forEach((file,i)=>{const li=element('li',file.name);
   for(const [label,delta] of [['Lên',-1],['Xuống',1]]){const button=element('button',label,'secondary');
    button.disabled=uploading||i+delta<0||i+delta>=selectedFiles.length;
    button.onclick=()=>{[selectedFiles[i],selectedFiles[i+delta]]=[selectedFiles[i+delta],selectedFiles[i]];showSelection();};li.append(button);}
   list.append(li);});box.append(list);
 }
 updateControls();
}
function selectFiles(files){
 if($('file').disabled)return;selectedFiles.splice(0,selectedFiles.length,...files);showSelection();
}
async function sendFile(file,query,multiple){
 return new Promise((resolve,reject)=>{
  const xhr=new XMLHttpRequest();xhr.open('POST','/api/films?'+query);
  if(token)xhr.setRequestHeader('Authorization','Bearer '+token);
  xhr.setRequestHeader('X-Video-Name',encodeURIComponent(file.name));
  xhr.setRequestHeader('X-Film-Glossary',encodeURIComponent($('glossary').value));
  if(!multiple)xhr.setRequestHeader('X-Scene-Notes',encodeURIComponent($('scene-notes').value));
  xhr.setRequestHeader('Content-Type','application/octet-stream');xhr.responseType='json';
  xhr.upload.onprogress=e=>{if(e.lengthComputable)$('upload-progress').value=e.loaded/e.total*100;};
  xhr.onload=()=>xhr.status>=200&&xhr.status<300?resolve(xhr.response):reject(Error(xhr.response?.error||'Chưa nhận được phim.'));
  xhr.onerror=()=>reject(Error('Mất kết nối khi nhận phim. Các tập đã nhận có trong danh sách.'));xhr.send(file);
 });
}
$('translate').onclick=async()=>{
 if($('translate').disabled)return;
 const files=selectedFiles.slice(), multiple=files.length>1, series=multiple?crypto.randomUUID():'';
 const longOcr=$('provider').value==='long-ocr';
 const query=new URLSearchParams({source:$('source').value,provider:longOcr?'gemini':$('provider').value,long_ocr:String(longOcr),
  auto_switch:String($('provider').value==='gemini'&&$('fallback').checked),gemini_model:$('gemini-model').value.trim(),enqueue:String(multiple),series});
 uploading=true;showSelection();notice('');$('upload-status').hidden=false;
 try{
  let first;
  for(const file of files){
   const jobs=await sendFile(file,query,multiple);
   if(multiple&&!first)first=jobs.find(j=>j.series===series)?.id;
   selectedFiles.shift();
  }
  if(multiple)await api('/api/films/'+first+'/resume',{method:'POST'});
 }catch(e){notice(e.message);}finally{uploading=false;$('file').value='';$('upload-status').hidden=true;showSelection();await refresh();}
};
$('source').onchange=updateControls;$('provider').onchange=updateControls;$('fallback').onchange=updateControls;$('gemini-model').oninput=updateControls;
$('set-key').onclick=async()=>{try{await api('/api/gemini',{method:'POST',body:JSON.stringify({key:$('gemini-key').value})});
 $('gemini-key').value='';await refresh();notice('Đã nhận khóa Gemini cho phiên này.');}catch(e){notice(e.message);}};
$('file').onchange=e=>selectFiles(e.target.files);
$('close-app').onclick=async()=>{try{await api('/api/close',{method:'POST'});notice('Đã yêu cầu thoát app và lưu tiến độ. Bạn có thể đóng cửa sổ này.');clearInterval(pollTimer);$('file').disabled=true;$('login').disabled=true;}catch(e){notice(e.message);}};
for(const event of ['dragover','dragleave','drop'])$('drop').addEventListener(event,e=>{e.preventDefault();$('drop').classList.toggle('drag',event==='dragover');if(event==='drop')selectFiles(e.dataTransfer.files);});
let pollTimer;
async function initialize(){
 try{if(token){await api('/api/session',{method:'POST'});token='';history.replaceState(null,'',location.pathname);}await refresh();pollTimer=setInterval(refresh,1800);}
 catch(e){notice(e.message);}
}
initialize();
