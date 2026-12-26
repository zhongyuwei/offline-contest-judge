'use strict';
const $ = (selector) => document.querySelector(selector);
const esc = (value) => String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
let state = null, currentRun = null, editingCases = [], timer, toastTimer;
const modeLabels = {tokens:'忽略空白 · 词元比对',exact:'严格文本比对',spj:'C++ SPJ',testlib:'Hydro / testlib SPJ',hydro:'Hydro 默认',hydro_strict:'Hydro 严格'};
const labels = {RUNNING:'评测中',DONE:'评测完成',CANCELLED:'已停止',INTERRUPTED:'已中断',ERROR:'评测失败',QUEUED:'等待中'};
function toast(message, error=false) { clearTimeout(toastTimer); $('#toast').textContent=message; $('#toast').className=error?'error':''; toastTimer=setTimeout(()=>$('#toast').classList.add('hidden'),6000); }
async function api(path, body) {
  const payload=body===undefined?undefined:body instanceof Blob?body:new Blob([JSON.stringify(body)],{type:'application/json'});
  if(payload!==undefined && payload.size>512*1024**2)throw new Error('本次请求超过 512 MiB（含编码开销），请拆分导入批次');
  const response = await fetch(path, body === undefined ? {headers:{'X-Contest-ID':state?.contest?.id || ''}} : {method:'POST',headers:{'Content-Type':'application/json','X-CCR-Token':state?.token || '', 'X-Contest-ID':state?.contest?.id || ''},body:payload});
  const result = await response.json(); if (!response.ok) throw new Error(result.error || '请求失败'); return result;
}
function safe(fn) { return async (...args) => {try { await fn(...args); } catch (error) {toast(error.message,true);} }; }
function page(name) { document.querySelectorAll('.page').forEach(x=>x.classList.toggle('hidden',x.id!==`page-${name}`)); document.querySelectorAll('.nav').forEach(x=>x.classList.toggle('active',x.dataset.page===name)); if(name==='scores' && !currentRun && state?.runs.length) loadRun(state.runs[0].id).catch(e=>toast(e.message,true)); }
document.querySelectorAll('[data-page]').forEach(x=>x.onclick=()=>page(x.dataset.page));
document.querySelectorAll('[data-go]').forEach(x=>x.onclick=()=>page(x.dataset.go));
document.querySelectorAll('[data-close]').forEach(x=>x.onclick=()=>document.getElementById(x.dataset.close).close());
function badge(status) {return `<span class="badge ${['AC','DONE','OK'].includes(status)?'':'bad'}">${esc(labels[status]||status)}</span>`;}
async function refresh() {
  const previous=state?.contest?.id;
  state = await api('/api/state');
  if(previous && previous!==state.contest.id) resetContestView();
  $('#contest-select').innerHTML=state.contests.map(c=>`<option value="${esc(c.id)}">${esc(c.name)} · ${c.id.slice(0,6)}</option>`).join('');
  $('#contest-select').value=state.contest.id;
  $('#contest-name').textContent=state.contest.name;
  for(const id of ['contest-select','new-contest','rename-contest'])$('#'+id).disabled=!!state.active;
  const students = [...new Set(state.submissions.map(x=>x.student))];
  $('#memory-note').classList.toggle('hidden',state.memory_scope==='tree');
  $('#memory-note').textContent='当前环境禁止枚举子进程：内存统计降为主进程，无法覆盖子进程内存。';
  $('#stat-problems').textContent=state.problems.length; $('#stat-students').textContent=students.length;
  $('#stat-sources').textContent=state.submissions.length; $('#stat-score').textContent=state.problems.reduce((a,p)=>a+p.score,0);
  $('#compiler-status').textContent=state.compiler?'C++ 编译器已就绪':'未找到 C++ 编译器';
  $('#compiler-status').title=state.compiler || '请安装 Xcode Command Line Tools 或通过 --compiler 指定路径后重启';
  $('#start-run').disabled=!!state.active || !state.compiler || !state.problems.length || !students.length;
  $('#run-hint').textContent=state.active?'已有评测在后台运行，可在成绩页查看。':!state.compiler?'请先安装或配置 C++ 编译器。':(!state.problems.length || !students.length)?'配置题目并导入源码后即可开始。':'将评测全部学生与全部题目，缺交记为 0 分。';
  $('#load-demo').disabled=state.problems.length>0 || students.length>0;
  $('#problem-list').innerHTML=state.problems.length?state.problems.map((p,i)=>`<article class="panel problem-card"><div class="code">${esc(p.id)} / ${p.score} PTS</div><h2>${esc(p.title)}</h2><div class="problem-meta"><span>${p.time_ms} ms</span><span>${p.memory_mb} MiB</span><span>${p.case_count} 个测试点</span></div><p class="small">${p.io_mode==='file'?esc((p.input_file||p.id+'.in')+' → '+(p.output_file||p.id+'.out')):'标准输入输出'}</p><p class="small">${modeLabels[p.mode]}</p><div class="button-row"><button class="secondary" data-edit="${esc(p.id)}">编辑配置</button><button class="secondary" data-move="${i}" data-direction="-1" ${i===0?'disabled':''} aria-label="上移 ${esc(p.title)}">↑</button><button class="secondary" data-move="${i}" data-direction="1" ${i===state.problems.length-1?'disabled':''} aria-label="下移 ${esc(p.title)}">↓</button><button class="icon-button" data-delete="${esc(p.id)}" title="删除题目">×</button></div></article>`).join(''):'<div class="panel empty">还没有题目。点击「新建题目」，添加第一组测试数据。</div>';
  document.querySelectorAll('[data-move]').forEach(x=>x.onclick=safe(async()=>{const ids=state.problems.map(p=>p.id);const i=Number(x.dataset.move),j=i+Number(x.dataset.direction);if(j<0||j>=ids.length)return;document.querySelectorAll('[data-move]').forEach(b=>b.disabled=true);[ids[i],ids[j]]=[ids[j],ids[i]];try{await api('/api/problem/order',{ids});toast('题目顺序已保存');}finally{await refresh();}}));
  document.querySelectorAll('[data-edit]').forEach(x=>x.onclick=safe(async()=>{
    const contestId=state.contest.id;
    x.disabled=true;
    try {
      const problem=await api('/api/problem?id='+encodeURIComponent(x.dataset.edit));
      if(state.contest.id===contestId && !$('#problem-dialog').open) editProblem(problem);
    } finally {x.disabled=false;}
  }));
  document.querySelectorAll('[data-delete]').forEach(x=>x.onclick=safe(async()=>{if(!confirm('删除此题及对应源码？历史成绩保留。'))return; await api('/api/problem/delete',{id:x.dataset.delete});await refresh();}));
  $('#student-table').innerHTML=students.length?`<table><thead><tr><th>学生</th>${state.problems.map(p=>`<th>${esc(p.id)}</th>`).join('')}<th>操作</th></tr></thead><tbody>${students.map((name,index)=>`<tr><td>${esc(name)}</td>${state.problems.map(p=>`<td>${state.submissions.some(s=>s.student===name&&s.problem===p.id)?'<span class="badge">已导入</span>':'<span class="muted">未提交</span>'}</td>`).join('')}<td><button class="secondary" data-remove-student="${index}">移除</button></td></tr>`).join('')}</tbody></table>`:'<div class="empty">尚未导入学生源码</div>';
  document.querySelectorAll('[data-remove-student]').forEach(x=>x.onclick=safe(async()=>{const name=students[Number(x.dataset.removeStudent)];if(!confirm(`移除 ${name} 的全部源码？`))return;await api('/api/student/delete',{student:name});await refresh();}));
  const selected=currentRun?.id || state.active || state.runs[0]?.id || '';
  $('#run-select').innerHTML=state.runs.length?state.runs.map(r=>`<option value="${r.id}">${esc(new Date(r.created).toLocaleString())} · ${labels[r.status]||r.status} · ${r.id.slice(0,6)}</option>`).join(''):'<option value="">暂无记录</option>';
  $('#run-select').value=selected;
  if(state.active) schedulePoll();
}
function resetContestView(){
  clearTimeout(timer);currentRun=null;
  document.querySelectorAll('dialog[open]').forEach(d=>d.close());
  $('#scores-table').innerHTML='<div class="empty">选择评测记录查看本场比赛成绩。</div>';
  $('#run-status').textContent='';$('#progress-area').classList.add('hidden');
  for(const id of ['export-csv','export-xlsx','cancel-run'])$('#'+id).classList.add('hidden');
}
async function changeContest(action,body){
  await api('/api/contest/'+action,body);resetContestView();await refresh();page('overview');toast('当前比赛：'+state.contest.name);
}
$('#contest-select').onchange=safe(async e=>{try{await changeContest('switch',{id:e.target.value});}finally{await refresh();}});
$('#new-contest').onclick=safe(async()=>{const name=prompt('新比赛名称（将创建空白比赛）：');if(name?.trim())await changeContest('create',{name:name.trim()});});
$('#rename-contest').onclick=safe(async()=>{const name=prompt('比赛名称：',state.contest.name);if(name?.trim())await changeContest('rename',{name:name.trim()});});
// Uploaded data lives on disk. The browser keeps references and small previews.
const MAX_EDITOR_TEXT = 4096;
const MAX_FILE_BYTES = 64*1024**2;
const MAX_CASES = 500;
let problemBusy = false;

function problemStatus(message, error=false) {
  const status=$('#problem-status');
  status.textContent=message;
  status.classList.toggle('error',error);
}
async function problemTask(message, task) {
  if(problemBusy)return;
  problemBusy=true;
  const controls=[...$('#problem-form').querySelectorAll('button,input,select,textarea')];
  const enabled=controls.filter(control=>!control.disabled);
  enabled.forEach(control=>control.disabled=true);
  problemStatus(message);
  try {
    await task();
  } catch(error) {
    if($('#problem-dialog').open)problemStatus(error.message,true);
    else toast(error.message,true);
  } finally {
    enabled.forEach(control=>control.disabled=false);
    problemBusy=false;
  }
}
$('#problem-dialog').addEventListener('cancel',e=>{if(problemBusy)e.preventDefault();});
$('#problem-dialog').addEventListener('close',()=>{
  if(!$('#problem-dialog').open){
    editingCases=[];
    $('#case-editor').replaceChildren();
    problemStatus('');
  }
});

function renderCaseText(container, testCase, key, label) {
  const value=testCase[key];
  const text=typeof value==='string'?value:value.text;
  if(typeof text==='string' && text.length<=MAX_EDITOR_TEXT){
    container.innerHTML=`<label>${label}<textarea data-field="${key}" rows="3" spellcheck="false"></textarea></label>`;
    const field=container.querySelector('textarea');
    field.value=text;
    field.oninput=()=>{testCase[key]=field.value;};
    return;
  }
  container.innerHTML=`<div class="case-data-label">${label} <span class="muted">（大文件，仅显示开头）</span></div>
    <pre class="case-preview"></pre>
    <div class="button-row case-file-actions">
      <button type="button" class="secondary" data-download>下载完整文本</button>
      <button type="button" class="secondary" data-replace>替换文件</button>
      <input type="file" class="hidden" accept=".in,.out,.ans,.txt">
    </div>`;
  container.querySelector('pre').textContent=(typeof value==='string'?value.slice(0,512):value.preview)+'\n…';
  container.querySelector('[data-download]').onclick=()=>{
    const link=document.createElement('a');
    const filename=testCase.name+(key==='input'?'.in':'.out');
    if(typeof value==='string'){
      const url=URL.createObjectURL(new Blob([value],{type:'text/plain;charset=utf-8'}));
      link.href=url;
      setTimeout(()=>URL.revokeObjectURL(url),1000);
    }else{
      link.href='/api/testdata?'+new URLSearchParams({ref:value.ref,filename,contest:state.contest.id});
    }
    link.download=filename;
    link.click();
  };
  const picker=container.querySelector('input[type=file]');
  container.querySelector('[data-replace]').onclick=()=>picker.click();
  picker.onchange=()=>{
    const file=picker.files[0];
    picker.value='';
    if(!file)return;
    return problemTask('正在导入替换文件…',async()=>{
      const cases=editingCases;
      const contestId=state.contest.id;
      const replacement=await uploadTestData(file,contestId);
      if(contestId!==state.contest.id || cases!==editingCases || !$('#problem-dialog').open)return;
      testCase[key]=replacement;
      renderCaseText(container,testCase,key,label);
      problemStatus('文件已替换，保存题目后生效');
    });
  };
}
function renderCases() {
  $('#case-editor').innerHTML=editingCases.map(c=>`
    <div class="case-row">
      <div class="case-meta">
        <label>测试点名称<input data-field="name" value="${esc(c.name)}" required maxlength="100"></label>
        <label>权重<input data-field="weight" type="number" min="0" max="10000" step="1" value="${c.weight}" required></label>
        <label>时间 / ms<input data-field="time_ms" type="number" min="100" max="30000" step="1" value="${c.time_ms??''}" placeholder="沿用题目"></label>
        <label>内存 / MiB<input data-field="memory_mb" type="number" min="32" max="2048" step="1" value="${c.memory_mb??''}" placeholder="沿用题目"></label>
        <button type="button" class="icon-button" title="删除测试点">×</button>
      </div>
      <div class="case-texts"><div data-case-text="input"></div><div data-case-text="output"></div></div>
    </div>`).join('');
  $('#case-editor').querySelectorAll('.case-row').forEach((row,i)=>{
    const testCase=editingCases[i];
    const name=row.querySelector('[data-field="name"]');
    const weight=row.querySelector('[data-field="weight"]');
    name.oninput=()=>{testCase.name=name.value;};
    weight.oninput=()=>{testCase.weight=Number(weight.value);};
    for(const key of ['time_ms','memory_mb']){
      const field=row.querySelector('[data-field="'+key+'"]');
      field.oninput=()=>{testCase[key]=field.value===''?undefined:Number(field.value);};
    }
    row.querySelector('.icon-button').onclick=()=>{
      editingCases.splice(i,1);
      renderCases();
    };
    renderCaseText(row.querySelector('[data-case-text="input"]'),testCase,'input','输入');
    renderCaseText(row.querySelector('[data-case-text="output"]'),testCase,'output','标准输出');
  });
}
function editProblem(p) {
  if(problemBusy)return;
  const form=$('#problem-form'); form.reset(); form.elements.id.disabled=!!p;
  $('#editor-title').textContent=p?'编辑题目':'新建题目';
  if(p) for(const key of ['id','title','time_ms','memory_mb','score','mode','checker']) form.elements[key].value=p[key];
  form.elements.io_mode.value=p?.io_mode || (p?'stdio':'file');
  form.elements.input_file.value=p?.input_file || '';
  form.elements.output_file.value=p?.output_file || '';
  updateIOFields();
  editingCases=p?p.cases:[];
  problemStatus('');
  $('#checker-field').classList.toggle('hidden',!['spj','testlib'].includes(form.elements.mode.value));renderCases();$('#problem-dialog').showModal();
}
function updateIOFields(){const f=$('#problem-form');for(const key of ['input_file','output_file'])f.elements[key].disabled=f.elements.io_mode.value!=='file';}
$('#problem-form').elements.io_mode.onchange=updateIOFields;
$('#new-problem').onclick=()=>editProblem(null);
$('#problem-form').elements.mode.onchange=e=>$('#checker-field').classList.toggle('hidden',!['spj','testlib'].includes(e.target.value));
$('#add-case').onclick=()=>{
  if(editingCases.length>=MAX_CASES){problemStatus('每题最多 500 个测试点',true);return;}
  editingCases.push({name:String(editingCases.length+1).padStart(2,'0'),input:'',output:'',weight:1});
  renderCases();
};

$('#problem-form').onsubmit=e=>{
  e.preventDefault();
  const form=e.target;
  const cases=editingCases;
  const reference=value=>typeof value==='string'?value:{ref:value.ref};
  const p={cases:cases.map(c=>({...c,input:reference(c.input),output:reference(c.output)}))};
  for(const key of ['id','title','mode','checker','io_mode','input_file','output_file'])p[key]=form.elements[key].value;
  for(const key of ['time_ms','memory_mb','score'])p[key]=Number(form.elements[key].value);
  const contestId=state.contest.id;
  return problemTask('正在保存题目配置…',async()=>{
    if(contestId!==state.contest.id || cases!==editingCases)throw new Error('比赛或题目已切换，请重新编辑');
    await api('/api/problem',p);
    $('#problem-dialog').close();
    await refresh();
    toast('题目已保存');
  });
};
$('#import-data').onclick=()=>$('#data-input').click();
async function readFileBytes(file,max) {
  if(file.size>max)throw new Error(`${file.name} 超过 ${max/1024**2} MiB 的单文件限制`);
  return new Uint8Array(await file.arrayBuffer());
}
async function uploadTestData(file,contestId) {
  if(file.size>MAX_FILE_BYTES)throw new Error(`${file.name} 超过 64 MiB 的单文件限制`);
  if(contestId!==state.contest.id)throw new Error('比赛已切换，请重新导入测试数据');
  return uploadFile('/api/testdata',file,contestId);
}
async function uploadFile(path,file,contestId) {
  const response=await fetch(path,{method:'POST',headers:{'Content-Type':'application/octet-stream','X-CCR-Token':state.token,'X-Contest-ID':contestId},body:file});
  const result=await response.json();
  if(!response.ok)throw new Error(`${file.name}：${result.error||'导入失败'}`);
  return result;
}
async function readSourceText(file) {
  const max=1024**2;
  const bytes=await readFileBytes(file,max);
  const path=file.webkitRelativePath || file.name;
  // A BOM is an explicit encoding declaration. Otherwise prefer UTF-8,
  // with GB18030 covering the common Chinese Windows GBK/GB2312 encodings.
  let encodings=['utf-8','gb18030'];
  if(bytes[0]===0xef && bytes[1]===0xbb && bytes[2]===0xbf)encodings=['utf-8'];
  else if(bytes[0]===0xff && bytes[1]===0xfe)encodings=['utf-16le'];
  else if(bytes[0]===0xfe && bytes[1]===0xff)encodings=['utf-16be'];
  for(const encoding of encodings){
    let source;
    try{source=new TextDecoder(encoding,{fatal:true}).decode(bytes);}
    catch(error){continue;}
    if(source.includes('\0'))continue;
    if(new TextEncoder().encode(source).byteLength>max)
      throw new Error(`${path} 转换为 UTF-8 后超过 1 MiB 的源码限制`);
    return source;
  }
  throw new Error(`${path} 无法识别源码编码，请保存为 UTF-8 后导入（支持 UTF-8、GBK/GB18030 和带 BOM 的 UTF-16）`);
}
$('#data-input').onchange=e=>{
  const files=[...e.target.files];
  e.target.value='';
  if(!files.length)return;
  return problemTask('正在检查所选文件…',async()=>{
    const cases=editingCases;
    const contestId=state.contest.id;
    const pairs=new Map();
    for(const file of files){
      const match=file.name.match(/^(.*)\.(in|out|ans)$/i);
      if(!match)continue;
      const [,name,ext]=match;
      const key=ext.toLowerCase()==='in'?'input':'output';
      const pair=pairs.get(name)||{name,weight:1};
      if(pair[key]!==undefined)throw new Error(`重复文件：${name} 的 ${key}`);
      if(file.size>MAX_FILE_BYTES)throw new Error(`${file.name} 超过 64 MiB 的单文件限制`);
      pair[key]=file;
      pairs.set(name,pair);
    }
    const next=[...pairs.values()].sort((a,b)=>a.name.localeCompare(b.name,undefined,{numeric:true}));
    if(!next.length)throw new Error('请选择 .in 与 .out 或 .ans 文件');
    if(cases.length+next.length>MAX_CASES)throw new Error('每题最多 500 个测试点');
    const names=new Set(cases.map(c=>c.name.trim()));
    for(const pair of next){
      if(!pair.input||!pair.output)throw new Error(`测试点 ${pair.name} 缺少输入或答案`);
      const name=pair.name.trim();
      if(!name||name.length>100||/[\x00-\x1f]/.test(name))throw new Error('无效的测试点名称：'+pair.name);
      if(names.has(name))throw new Error(`测试点 ${pair.name} 已存在，请先删除同名点`);
      names.add(name);
    }
    for(const [i,pair] of next.entries()){
      for(const key of ['input','output']){
        problemStatus(`正在导入第 ${i+1} / ${next.length} 组：${pair[key].name}`);
        pair[key]=await uploadTestData(pair[key],contestId);
      }
    }
    if(contestId!==state.contest.id || cases!==editingCases || !$('#problem-dialog').open)return;
    // Commit the batch only after every file has been validated.
    editingCases.push(...next);
    renderCases();
    problemStatus(`已导入 ${next.length} 个测试点，保存题目后生效`);
  });
};
const hydroDialog=$('#hydro-dialog');
const hydroForm=$('#hydro-form');
const hydroSubmit=hydroForm.querySelector('button[type="submit"]');
const hydroCancel=hydroForm.querySelector('[data-close]');
let hydroSession=null;

function hydroStatus(message,error=false){
  $('#hydro-status').textContent=message;
  $('#hydro-status').classList.toggle('error',error);
}
function setHydroBusy(busy){
  hydroCancel.disabled=busy;
  hydroSubmit.disabled=busy;
  hydroForm.querySelectorAll('input').forEach(input=>input.disabled=busy);
}
function checkHydroIds(){
  const ids=new Set(state.problems.map(p=>p.id));
  let duplicate=false;
  for(const field of hydroForm.querySelectorAll('input[name="id"]')){
    const conflict=ids.has(field.value);
    field.setCustomValidity(conflict?'题目代号重复，请更换代号':'');
    duplicate=duplicate||conflict;
    ids.add(field.value);
  }
  hydroSubmit.disabled=!hydroForm.checkValidity();
  const count=hydroSession.batches.reduce((n,b)=>n+b.problems.length,0);
  if(duplicate)hydroStatus('题目代号重复，请修改标红的代号。已有题目会保留。',true);
  else if(hydroSubmit.disabled)hydroStatus('请填写题目名称和有效的代号。代号以英文字母开头，可含数字、下划线和连字符。',true);
  else hydroStatus(`共 ${count} 题。请核对代号与学生源码文件名，确认后追加到当前比赛。`);
}
function showHydroProblem(problem){
  const item=document.createElement('div');
  item.className='hydro-item';
  item.innerHTML=`<div class="fields">
    <label>题目代号<input name="id" maxlength="40" pattern="[A-Za-z][A-Za-z0-9_\\-]*" required></label>
    <label>题目名称<input name="title" maxlength="100" required></label>
  </div><p></p>`;
  for(const key of ['id','title']){
    const input=item.querySelector('input[name="'+key+'"]');
    input.value=problem[key];
    input.oninput=()=>{
      problem[key]=input.value;
      checkHydroIds();
    };
  }
  const details=[];
  if(problem.pid)details.push('Hydro '+problem.pid);
  details.push(`${problem.case_count} 个测试点`,`${problem.score} 分`,`${problem.time_ms} ms / ${problem.memory_mb} MiB`);
  if(problem.overrides)details.push(`${problem.overrides} 个点有独立时空限制`);
  details.push(problem.filename?`${problem.filename}.in → ${problem.filename}.out`:'标准输入输出',modeLabels[problem.mode]);
  if(problem.checker)details.push(problem.checker);
  item.querySelector('p').textContent=details.join(' · ');
  $('#hydro-list').append(item);
}
function discardHydro(batches){
  if(batches.length)api('/api/hydro/discard',{tokens:batches.map(b=>b.token)}).catch(()=>{});
}
hydroDialog.oncancel=e=>{if(hydroCancel.disabled)e.preventDefault();};
hydroDialog.onclose=()=>{
  if(hydroSession)discardHydro(hydroSession.batches);
  hydroSession=null;
  $('#hydro-list').replaceChildren();
};
async function previewHydro(files){
  if(!files.length || hydroSession)return;
  if(files.some(f=>!f.name.toLowerCase().endsWith('.zip')))throw new Error('请选择 Hydro ZIP 压缩包');
  const session=hydroSession={contest:state.contest.id,batches:[]};
  hydroDialog.showModal();
  setHydroBusy(true);
  try{
    for(const [index,file] of files.entries()){
      hydroStatus(`正在检查第 ${index+1} / ${files.length} 个压缩包 · ${file.name}`);
      const path='/api/hydro/preview?'+new URLSearchParams({name:file.name});
      const batch=await uploadFile(path,file,session.contest);
      if(session!==hydroSession){
        discardHydro([batch]);
        return;
      }
      session.batches.push(batch);
    }
    for(const batch of session.batches)batch.problems.forEach(showHydroProblem);
    setHydroBusy(false);
    checkHydroIds();
  }catch(error){
    if(session!==hydroSession)return;
    discardHydro(session.batches);
    session.batches=[];
    $('#hydro-list').replaceChildren();
    hydroCancel.disabled=false;
    hydroStatus(error.message,true);
  }
}
$('#import-hydro').onclick=()=>$('#hydro-input').click();
$('#hydro-input').onchange=safe(e=>{
  const files=Array.from(e.target.files);
  e.target.value='';
  return previewHydro(files);
});
$('#page-problems').ondragover=e=>{if(e.dataTransfer.types.includes('Files'))e.preventDefault();};
$('#page-problems').ondrop=safe(e=>{
  e.preventDefault();
  return previewHydro(Array.from(e.dataTransfer.files));
});
hydroForm.onsubmit=safe(async e=>{
  e.preventDefault();
  if(hydroSubmit.disabled || !hydroSession)return;
  const session=hydroSession;
  const batches=session.batches.map(({token,problems})=>({token,problems:problems.map(({id,title})=>({id,title}))}));
  setHydroBusy(true);
  hydroStatus('正在保存题目与测试数据…');
  let result;
  try{
    result=await api('/api/hydro/import',{batches});
  }catch(error){
    if(session===hydroSession){
      setHydroBusy(false);
      hydroStatus(error.message,true);
    }
    return;
  }
  session.batches=[];
  if(session===hydroSession)hydroDialog.close();
  await refresh();
  toast(`已导入 ${result.count} 道题目`);
});

$('#import-folder').onclick=()=>$('#folder-input').click();
$('#import-single').onclick=()=>$('#source-input').click();
async function importSources(files,student) {
  const contestId=state.contest.id;
  const strictUnknown=$('#strict-unknown-problem').checked;
  const problemIds=new Set(state.problems.map(p=>p.id));
  const selected=files.filter(f=>f.name.toLowerCase().endsWith('.cpp'));
  if(!selected.length)throw new Error('没有找到 .cpp 文件');
  const cpp=[];
  for(const file of selected){
    const ident=file.name.slice(0,-4);
    if(!problemIds.has(ident)){
      if(strictUnknown)throw new Error('未配置题目 '+ident+'，请先配置题目');
      continue;
    }
    cpp.push(file);
  }
  if(!cpp.length){toast('已导入 0 份源码');return;}
  if(cpp.length>2000)throw new Error('每次最多导入 2000 份源码');
  const rows=[];for(const file of cpp)rows.push({path:student?`${student}/${file.name}`:file.webkitRelativePath,source:await readSourceText(file)});
  if(contestId!==state.contest.id)throw new Error('比赛已切换，请在目标比赛重新导入源码');
  const result=await api('/api/submissions',{files:rows,layout:student?'legacy':$('#submission-layout').value,strict_unknown:strictUnknown});await refresh();toast(`已导入 ${result.count} 份源码`);
}
$('#folder-input').onchange=safe(async e=>{const files=[...e.target.files];e.target.value='';await importSources(files);});
$('#source-input').onchange=safe(async e=>{const files=[...e.target.files];e.target.value='';if(!files.length)return;const student=prompt('请输入学生姓名（相同题目的旧源码会被覆盖）：');if(!student?.trim())return;if(/[\\/]/.test(student))throw new Error('学生姓名不能包含斜杠');await importSources(files,student.trim());});
$('#load-demo').onclick=safe(async()=>{await api('/api/demo',{});await refresh();toast('示例已载入，点击「开始批量评测」体验');});
$('#start-run').onclick=safe(async()=>{$('#start-run').disabled=true;try{const run=await api('/api/run',{});currentRun=run;await refresh();page('scores');renderRun(run);schedulePoll();}finally{if(!state.active)await refresh();}});
$('#refresh').onclick=safe(async()=>{await refresh();if(currentRun)await loadRun(currentRun.id);toast('已刷新');});
$('#run-select').onchange=safe(async e=>{if(e.target.value)await loadRun(e.target.value);});
$('#cancel-run').onclick=safe(async()=>{await api('/api/cancel',{});toast('正在停止评测并清理运行进程');schedulePoll();});
let runRequest=0;
async function loadRun(id) {
  const request=++runRequest, contestId=state.contest.id;
  const run=await api('/api/run/'+id);
  if(request!==runRequest || contestId!==state.contest.id)return;
  currentRun=run;renderRun(run);if(state.active)schedulePoll();
}
function renderRun(run) {
  $('#run-select').value=run.id;$('#run-status').textContent=labels[run.status]||run.status;
  $('#cancel-run').classList.toggle('hidden',run.status!=='RUNNING'||state.active!==run.id);
  $('#progress-area').classList.remove('hidden');$('#run-progress').max=run.total;$('#run-progress').value=run.completed;
  $('#progress-text').textContent=`${run.completed} / ${run.total} 份已处理${run.current?' · '+run.current:''}${run.message?' · '+run.message:''}`;
  for(const fmt of ['csv','xlsx']){const link=$('#export-'+fmt);link.href=`/api/export?run=${run.id}&format=${fmt}&contest=${state.contest.id}`;link.classList.remove('hidden');}
  const rows=run.students.map(student=>{const results=run.results[student]||{};return {student,results,total:Math.round(Object.values(results).reduce((n,r)=>n+r.score,0)*100)/100};}).sort((a,b)=>b.total-a.total||a.student.localeCompare(b.student));
  let last=null,rank=0;
  $('#scores-table').innerHTML=`<table><thead><tr><th>排名</th><th>学生</th>${run.problems.map(p=>`<th>${esc(p.title)} <span class="muted">/ ${p.score}</span></th>`).join('')}<th>总分${run.status==='DONE'?'':'（当前）'}</th></tr></thead><tbody>${rows.map((r,i)=>{if(r.total!==last)rank=i+1;last=r.total;return `<tr><td>${String(rank).padStart(2,'0')}</td><td>${esc(r.student)}</td>${run.problems.map((p,j)=>{const result=r.results[p.id];return `<td>${result?`<button class="score ${result.status==='AC'?'':'bad'}" data-result="${i},${j}">${result.score} <small>${result.status==='AC'?'AC':result.status==='PARTIAL'?'部分/未通过':esc(result.status)}</small></button>`:'<span class="muted">等待评测</span>'}</td>`;}).join('')}<td><strong>${r.total}</strong></td></tr>`;}).join('')}</tbody></table>`;
  document.querySelectorAll('[data-result]').forEach(x=>x.onclick=safe(async()=>{
    const [i,j]=x.dataset.result.split(',').map(Number), student=rows[i].student, problem=run.problems[j];
    const contestId=state.contest.id;
    x.disabled=true;
    try {
      const result=await api('/api/run/'+run.id+'/result?'+new URLSearchParams({student,problem:problem.id}));
      if(contestId===state.contest.id && currentRun?.id===run.id && !$('#detail-dialog').open)showDetail(student,problem,result);
    } finally {x.disabled=false;}
  }));
}
function showDetail(student,problem,result) {
  $('#detail-title').textContent=`${student} · ${problem.title}`;
  const cpuTiming=result.cases.some(c=>c.time_basis==='cpu');
  $('#detail-body').innerHTML=`<p>${badge(result.status)} <strong>${result.score} / ${problem.score} 分</strong></p>${result.message?`<pre>${esc(result.message)}</pre>`:''}${result.cases.length?`<div class="table-panel"><table><thead><tr><th>测试点</th><th>状态</th><th>权重</th><th>${cpuTiming?'CPU 时间':'墙钟时间'} / ms</th>${cpuTiming?'<th>实际耗时 / ms</th>':''}<th>内存 / MiB</th></tr></thead><tbody>${result.cases.map(c=>`<tr><td>${esc(c.name)}</td><td>${badge(c.status)}</td><td>${c.weight}</td><td>${c.time_ms}</td>${cpuTiming?`<td>${c.wall_time_ms ?? '—'}</td>`:''}<td>${c.memory_mb}${c.memory_scope==='process'?'（主进程）':''}</td></tr>${c.message?`<tr><td colspan="${cpuTiming?6:5}"><pre>${esc(c.message)}</pre></td></tr>`:''}`).join('')}</tbody></table></div>`:''}`;
  const sourceNote=result.source_origin==='current'?'旧评测未保存源码快照：以下是该学生当前提交的代码，可能与当时评测的代码不同。':'本次评测使用的源码（已保存快照）';
  $('#detail-body').insertAdjacentHTML('beforeend',`<section class="source-section"><h3>对应代码 · ${esc(problem.id)}.cpp</h3>${result.source!=null?`<p class="small muted">${esc(sourceNote)}</p><pre class="source-code"><code>${esc(result.source)}</code></pre>`:`<p class="muted">${result.status==='MISSING'?'本次评测未提交源码。':'这条旧记录未保存源码，当前提交中也没有可显示的代码。'}</p>`}</section>`);
  $('#detail-dialog').showModal();
}
function schedulePoll(){
  clearTimeout(timer);
  if(!state?.active)return;
  timer=setTimeout(async()=>{
    const previous=state.active, contestId=state.contest.id;
    const selected=currentRun?.id===previous?previous:'';
    try {
      const progress=await api('/api/progress?'+new URLSearchParams({run:selected,completed:currentRun?.completed??''}));
      if(contestId!==state.contest.id || previous!==state.active)return;
      state.active=progress.active;
      if(progress.run && currentRun?.id===progress.run.id){
        currentRun=progress.run;
        renderRun(currentRun);
      }else if(progress.progress && selected && currentRun?.id===selected && currentRun.completed===progress.progress.completed){
        const changed=currentRun.status!==progress.progress.status;
        Object.assign(currentRun,progress.progress);
        if(changed)renderRun(currentRun);
        else $('#progress-text').textContent=`${currentRun.completed} / ${currentRun.total} 份已处理${currentRun.current?' · '+currentRun.current:''}`;
      }
      if(previous&&!state.active){
        await refresh();
        if(currentRun)await loadRun(currentRun.id);
        toast('评测已结束');
      }
    } catch(error){toast(error.message,true);}
    finally {if(state.active)schedulePoll();}
  },1200);
}
refresh().catch(error=>toast('无法连接本地服务：'+error.message,true));
