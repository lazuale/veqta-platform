// Browser evidence on the isolated CI application, no production or user session.
import {spawn} from "node:child_process";
import {mkdtemp,readFile,writeFile,rm} from "node:fs/promises";
import {tmpdir} from "node:os";
import {join} from "node:path";
import assert from "node:assert/strict";
const [base,evidence,chrome]=process.argv.slice(2);
assert(base.startsWith("http://127.0.0.1:"));
assert(chrome);
const profile=await mkdtemp(join(tmpdir(),"veqta-browser-"));
const browser=spawn(chrome,["--headless=new","--no-sandbox","--disable-dev-shm-usage","--disable-gpu","--remote-debugging-port=0","--user-data-dir="+profile,"--no-first-run","--no-default-browser-check","about:blank"],{stdio:["ignore","ignore","pipe"]});
let stderr=""; browser.stderr.on("data",b=>stderr+=b);
const sleep=ms=>new Promise(r=>setTimeout(r,ms));
async function until(fn,label,timeout=12000){const t=Date.now(); let last;while(Date.now()-t<timeout){try{last=await fn();if(last)return last;}catch(e){last=e.message;}await sleep(100)}throw new Error(label+": "+last)}
let ws;
const checks=[],screens=[],network=[];
try{
 const port=await until(async()=>Number((await readFile(join(profile,"DevToolsActivePort"),"utf8")).split("\n")[0]),"Chrome devtools",20000);
 const info=await fetch("http://127.0.0.1:"+port+"/json/version").then(r=>r.json());
 const tabs=await fetch("http://127.0.0.1:"+port+"/json/list").then(r=>r.json());
 const tab=tabs.find(x=>x.type==="page");
 ws=new WebSocket(tab.webSocketDebuggerUrl);
 await new Promise((resolve,reject)=>{ws.addEventListener("open",resolve,{once:true});ws.addEventListener("error",reject,{once:true})});
 let id=0; const pending=new Map(),events=[];
 ws.addEventListener("message",e=>{const m=JSON.parse(e.data);if(m.id){const p=pending.get(m.id);pending.delete(m.id);if(m.error)p.reject(m.error);else p.resolve(m.result)}else{events.push(m);if(m.method==="Network.requestWillBeSent")network.push({url:m.params.request.url,method:m.params.request.method,htmx:Object.keys(m.params.request.headers).some(k=>k.toLowerCase()==="hx-request")});}});
 const send=(method,params={})=>new Promise((resolve,reject)=>{const n=++id;pending.set(n,{resolve,reject});ws.send(JSON.stringify({id:n,method,params}))});
 await send("Page.enable"); await send("Network.enable"); await send("Runtime.enable");
 const js=async expression=>{const r=await send("Runtime.evaluate",{expression,returnByValue:true,awaitPromise:true});if(r.exceptionDetails)throw Error(r.exceptionDetails.text);return r.result.value};
 const navigate=async path=>{await send("Page.navigate",{url:base+path});await until(async()=>await js("document.readyState==='complete' && document.location.href.split('#')[0]==="+JSON.stringify(base+path)+" && !!document.querySelector('main')"),"navigation "+path)};
 const click=async selector=>{const r=await js("(()=>{const e=document.querySelector("+JSON.stringify(selector)+");if(!e)return null;e.scrollIntoView({block:'center'});let r=e.getBoundingClientRect();return{x:r.x+r.width/2,y:r.y+r.height/2}})()");assert(r,selector);for(const type of ["mousePressed","mouseReleased"])await send("Input.dispatchMouseEvent",{type,x:r.x,y:r.y,button:"left",clickCount:1})};
 const type=async (selector,value)=>{await js("document.querySelector("+JSON.stringify(selector)+").focus()");await send("Input.insertText",{text:value})};
 const tabKey=async()=>{await send("Input.dispatchKeyEvent",{type:"keyDown",key:"Tab",code:"Tab",windowsVirtualKeyCode:9});await send("Input.dispatchKeyEvent",{type:"keyUp",key:"Tab",code:"Tab",windowsVirtualKeyCode:9})};
 await send("Emulation.setDeviceMetricsOverride",{width:1366,height:768,deviceScaleFactor:1,mobile:false});
 await navigate("/activity/login/");
 await type("#id_username","s07-owner");await type("#id_password","synthetic-s07-password");await click("button[type=submit]");
 await until(async()=>await js("location.pathname==='/activity/' && !!document.querySelector('.sidebar')"),"native login");
 checks.push("native browser login");
 const paths=[["registry","/activity/registry/work/?limit=1"],["search","/activity/search/work/"],["control","/activity/control/work/"],["command","/activity/command/1/0/"]];
 for(const [width,height] of [[1024,768],[1366,768],[1440,900],[1920,1080]]){
  await send("Emulation.setDeviceMetricsOverride",{width,height,deviceScaleFactor:1,mobile:false});
  for(const [name,path] of paths){
   await navigate(path);
   await until(async()=>await js("typeof htmx !== 'undefined'"),"local HTMX loaded");
   const layout=await js("(()=>({width:innerWidth,height:innerHeight,scrollWidth:document.documentElement.scrollWidth,mainWidth:document.querySelector('main').getBoundingClientRect().width,sidebarWidth:document.querySelector('.sidebar').getBoundingClientRect().width,forms:[...document.querySelectorAll('input:not([type=hidden]),textarea,select')].every(e=>!!e.labels?.length),styles:[...document.styleSheets].filter(x=>x.href).map(x=>x.href)}))()");
   assert.equal(layout.width,width);assert.equal(layout.height,height);assert(layout.scrollWidth<=width+1,JSON.stringify(layout));assert(layout.mainWidth>600);assert(layout.sidebarWidth>180);assert(layout.forms);
   assert(layout.styles.some(x=>x.includes("bootstrap.min.css")));
   const file=name+"-"+width+"x"+height+".png";
   const shot=await send("Page.captureScreenshot",{format:"png",fromSurface:true});await writeFile(join(evidence,file),Buffer.from(shot.data,"base64"));
   screens.push({name,width,height,file,layout});
  }
 }
 await send("Emulation.setDeviceMetricsOverride",{width:1024,height:768,deviceScaleFactor:1,mobile:false});
 await navigate("/activity/registry/work/?limit=1");
 // Keyboard traversal from the document start: first focus is skip link.
 await js("document.activeElement.blur();window.scrollTo(0,0)");
 await tabKey();
 assert.equal(await js("document.activeElement.getAttribute('href')"),"#main");
 assert(await js("getComputedStyle(document.activeElement).outlineStyle !== 'none'"));
 await send("Input.dispatchKeyEvent",{type:"keyDown",key:"Enter",code:"Enter",windowsVirtualKeyCode:13});
 await send("Input.dispatchKeyEvent",{type:"keyUp",key:"Enter",code:"Enter",windowsVirtualKeyCode:13});
 await until(async()=>await js("document.activeElement.id==='main'"),"skip focus");
 checks.push("keyboard skip to content and visible focus");
 const first=await js("document.querySelector('#results tbody tr td').textContent.trim()");
 await click("#results a[hx-get]");
 await until(async()=>await js("document.querySelector('#results tbody tr td')?.textContent.trim()!=="+JSON.stringify(first)+" && !!document.querySelector('.sidebar')"),"HTMX next page");
 assert(network.some(e=>e.htmx && e.url.includes("cursor=")),JSON.stringify(network.slice(-5)));
 checks.push("actual HTMX request and partial page replacement");
 // Card route via actual table link, then return to a native form.
 await click("#results tbody tr td:last-child a");
 await until(async()=>await js("location.pathname.includes('/card/work/') && !!document.querySelector('.facts')"),"card link");
 const shot=await send("Page.captureScreenshot",{format:"png"});await writeFile(join(evidence,"card-1024x768.png"),Buffer.from(shot.data,"base64"));
 checks.push("card navigation and context");
 await navigate("/activity/command/1/0/");
 // Native submit with explicit valid HTML values and a server-invalid identifier.
 const fixture=JSON.parse(await readFile(join(evidence,"s07-browser-fixture.json"),"utf8"));
 const submit=async()=>{
  const validation=await js("(()=>{const f=document.querySelector('.command-panel form');return {valid:f.checkValidity(),invalid:[...f.elements].filter(e=>e.validity&&!e.validity.valid).map(e=>({name:e.name,message:e.validationMessage})),submitter:!!f.querySelector('button[type=submit]')}})()");
  assert(validation.valid&&validation.submitter,JSON.stringify(validation));
  await js("(()=>{const f=document.querySelector('.command-panel form');f.requestSubmit(f.querySelector('button[type=submit]'));return true})()");
 };
 await js("document.querySelector('#id_direction').value="+JSON.stringify(String(fixture.direction))+";document.querySelector('#id_operation').value="+JSON.stringify(String(fixture.operation))+";document.querySelector('#id_assignee').value="+JSON.stringify(String(fixture.actor))+";document.querySelector('#id_priority').value='normal';document.querySelector('#id_identifiers').value='bogus:value';document.querySelector('#id_context_note').value='browser invalid retained'");
 await submit();
 await until(async()=>await js("!!document.querySelector('.errorlist')"),"bound invalid form");
 assert(await js("document.querySelector('#id_context_note').value==='browser invalid retained'"));
 checks.push("native invalid POST preserves bound field");
 await js("document.querySelector('#id_identifiers').value='';document.querySelector('#id_context_note').value='Browser confirmed S07';document.querySelector('#id_description').value='Browser confirmed S07'");
 await submit();
 await until(async()=>await js("location.pathname.includes('/card/work/') && document.body.textContent.includes('Browser confirmed S07')"),"native valid POST PRG");
 checks.push("native confirmed browser POST and PRG");
 // Reverse native traversal; verify previous focus and visible outline.
 await navigate("/activity/registry/work/?limit=1");
 await js("document.activeElement.blur();window.scrollTo(0,0)");
 await tabKey();
 assert.equal(await js("document.activeElement.getAttribute('href')"),"#main");
 await tabKey();
 await send("Input.dispatchKeyEvent",{type:"keyDown",key:"Tab",code:"Tab",windowsVirtualKeyCode:9,modifiers:8});
 await send("Input.dispatchKeyEvent",{type:"keyUp",key:"Tab",code:"Tab",windowsVirtualKeyCode:9,modifiers:8});
 assert.equal(await js("document.activeElement.getAttribute('href')"),"#main");
 assert(await js("getComputedStyle(document.activeElement).outlineStyle !== 'none'"));
 checks.push("native reverse Tab returns to visible skip link");
 // Real file picker DOM protocol, native multipart submission through both operations.
 const fixturePath=join(profile,"s08c-original.txt");
 await writeFile(fixturePath,"S08C browser historical upload");
 await send("DOM.enable");
 let previous=null;
 for(const op of [9,13]){
   await navigate("/activity/command/"+op+"/"+fixture.closed_work+"/");
   await js("document.querySelector('#id_direction').value="+JSON.stringify(String(fixture.direction))+";document.querySelector('#id_document_kind').value="+JSON.stringify(String(fixture.document_kind))+";document.querySelector('#id_purpose').value='material'");
   if(previous!==null)await js("document.querySelector('#id_previous_document_id').value="+JSON.stringify(String(previous)));
   const dom=await send("DOM.getDocument");
   const field=await send("DOM.querySelector",{nodeId:dom.root.nodeId,selector:"#id_upload"});
   assert(field.nodeId);
   await send("DOM.setFileInputFiles",{nodeId:field.nodeId,files:[fixturePath]});
   assert.equal(await js("document.querySelector('#id_upload').files[0].name"),"s08c-original.txt");
   await submit();
   await until(async()=>await js("location.pathname.includes('/card/document/') && document.body.textContent.includes('s08c-original.txt')"),"native multipart OP"+op);
   const id=await js("Number(location.pathname.split('/').filter(Boolean).at(-1))");
   assert(id>0&&id!==previous);
   previous=id;
   checks.push("real browser multipart OP"+op+" historical material confirmed PRG");
 }
 await navigate("/activity/card/work/"+fixture.closed_work+"/history/");
 assert(await js("document.body.textContent.includes('FACT-04') && document.body.textContent.includes('FACT-10') && document.body.textContent.includes('actual_receipt_or_use')"));
 checks.push("history reads prior completion and new receipt in browser");
 // 200% desktop zoom-equivalent CSS viewport, not a claim about browser zoom setting.
 const reflow=[];
 for(const [width,height] of [[960,540],[683,384],[720,450],[512,384]]){
   await send("Emulation.setDeviceMetricsOverride",{width,height,deviceScaleFactor:2,mobile:false});
   await navigate("/activity/command/9/"+fixture.closed_work+"/");
   const layout=await js("(()=>({width:innerWidth,height:innerHeight,scrollWidth:document.documentElement.scrollWidth,formWidth:document.querySelector('.command-panel form').getBoundingClientRect().width,inputs:[...document.querySelectorAll('input:not([type=hidden]),textarea,select')].every(e=>!!e.labels?.length)}))()");
   reflow.push(layout);
   const shot=await send("Page.captureScreenshot",{format:"png",fromSurface:true});await writeFile(join(evidence,"s08c-reflow-"+width+"x"+height+".png"),Buffer.from(shot.data,"base64"));
 }
 await writeFile(join(evidence,"s08c-browser-reflow.json"),JSON.stringify({method:"200% CSS viewport equivalent (not browser zoom)",layouts:reflow},null,2));
 await writeFile(join(evidence,"s07-browser.json"),JSON.stringify({browser:info.Browser,checks,screens,network:network.filter(x=>x.htmx),count:checks.length,viewports:4},null,2));
}finally{
 if(ws)ws.close();
 browser.kill("SIGTERM");
 await sleep(350);
 await writeFile(join(evidence,"s07-browser-stderr.log"),stderr);
 await rm(profile,{recursive:true,force:true});
}
