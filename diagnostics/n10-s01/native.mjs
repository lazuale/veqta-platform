// Browser evidence on the isolated CI application, no production or user session.
import {spawn,execFileSync} from "node:child_process";
import {mkdtemp,readFile,writeFile,rm} from "node:fs/promises";
import {tmpdir} from "node:os";
import {join} from "node:path";
import assert from "node:assert/strict";
const [base,evidence,chrome]=process.argv.slice(2);
assert(base.startsWith("http://127.0.0.1:"));
assert(chrome);
const profile=await mkdtemp(join(tmpdir(),"veqta-browser-"));
const browser=spawn(chrome,["--window-position=20,20","--window-size=1366,900","--no-sandbox","--disable-dev-shm-usage","--disable-gpu","--remote-debugging-port=0","--user-data-dir="+profile,"--no-first-run","--no-default-browser-check","about:blank"],{stdio:["ignore","ignore","pipe"]});
let stderr=""; browser.stderr.on("data",b=>stderr+=b);
const sleep=ms=>new Promise(r=>setTimeout(r,ms));
async function until(fn,label,timeout=12000){const t=Date.now(); let last;while(Date.now()-t<timeout){try{last=await fn();if(last)return last;}catch(e){last=e.message;}await sleep(100)}throw new Error(label+": "+last)}
let ws;
const layouts=[],zoom=[],failures=[],operations=[];
const record=(name,pass,details={})=>{checks.push({name,pass:!!pass,details});if(!pass)failures.push(name);};
const checks=[],screens=[],network=[];
try{
 const port=await until(async()=>Number((await readFile(join(profile,"DevToolsActivePort"),"utf8")).split("\n")[0]),"Chrome devtools",20000);
 const info=await fetch("http://127.0.0.1:"+port+"/json/version").then(r=>r.json());
 const tabs=await fetch("http://127.0.0.1:"+port+"/json/list").then(r=>r.json());
 const tab=tabs.find(x=>x.type==="page");
 ws=new WebSocket(tab.webSocketDebuggerUrl);
 await new Promise((resolve,reject)=>{ws.addEventListener("open",resolve,{once:true});ws.addEventListener("error",reject,{once:true})});
 let id=0; const pending=new Map(),events=[];
 ws.addEventListener("message",e=>{const m=JSON.parse(e.data);if(m.id){const p=pending.get(m.id);pending.delete(m.id);if(m.error)p.reject(m.error);else p.resolve(m.result)}else{if(m.method==="Network.requestWillBeSent")network.push({url:m.params.request.url,method:m.params.request.method,htmx:Object.keys(m.params.request.headers).some(k=>k.toLowerCase()==="hx-request")});}});
 const send=(method,params={})=>new Promise((resolve,reject)=>{const n=++id;pending.set(n,{resolve,reject});ws.send(JSON.stringify({id:n,method,params}))});
 await send("Page.enable"); await send("Network.enable"); await send("Runtime.enable");
 const js=async expression=>{const r=await send("Runtime.evaluate",{expression,returnByValue:true,awaitPromise:true});if(r.exceptionDetails)throw Error(r.exceptionDetails.text);return r.result.value};
 const navigate=async path=>{await send("Page.navigate",{url:base+path});await until(async()=>await js("document.readyState==='complete' && document.location.href.split('#')[0]==="+JSON.stringify(base+path)+" && !!document.querySelector('main')"),"navigation "+path)};
 const click=async selector=>{const r=await js("(()=>{const e=document.querySelector("+JSON.stringify(selector)+");if(!e)return null;e.scrollIntoView({block:'center'});let r=e.getBoundingClientRect();return{x:r.x+r.width/2,y:r.y+r.height/2}})()");assert(r,selector);for(const type of ["mousePressed","mouseReleased"])await send("Input.dispatchMouseEvent",{type,x:r.x,y:r.y,button:"left",clickCount:1})};
 const type=async (selector,value)=>{await js("document.querySelector("+JSON.stringify(selector)+").focus()");await send("Input.insertText",{text:value})};
 const tabKey=async()=>{await send("Input.dispatchKeyEvent",{type:"keyDown",key:"Tab",code:"Tab",windowsVirtualKeyCode:9});await send("Input.dispatchKeyEvent",{type:"keyUp",key:"Tab",code:"Tab",windowsVirtualKeyCode:9})};
 const x=(...args)=>execFileSync("xdotool",args,{encoding:"utf8"}).trim();
 const windowId=await until(()=>x("search","--onlyvisible","--pid",String(browser.pid)).split("\n").filter(Boolean).at(-1),"native window");
 const activate=()=>x("windowactivate","--sync",windowId);
 const key=async (...keys)=>{activate();x("key","--clearmodifiers",...keys);await sleep(250)};
 const measure=()=>js("({width:innerWidth,height:innerHeight,outerWidth,outerHeight,dpr:devicePixelRatio,visualScale:visualViewport.scale,scrollWidth:document.documentElement.scrollWidth})");
 const screenshot=async(name)=>{const shot=await send("Page.captureScreenshot",{format:"png",fromSurface:true});await writeFile(join(evidence,name),Buffer.from(shot.data,"base64"));};
 const menuShot=async(name)=>{await key("alt+f");await sleep(400);execFileSync("import",["-window","root",join(evidence,name)]);await key("Escape");};
 const setSize=async(width,height)=>{
  for(let i=0;i<5;i++){
   const m=await measure();if(m.width===width&&m.height===height)return m;
   const geometry=Object.fromEntries(x("getwindowgeometry","--shell",windowId).split("\n").map(line=>line.split("=")));
   x("windowsize","--sync",windowId,String(Number(geometry.WIDTH)+width-m.width),String(Number(geometry.HEIGHT)+height-m.height));
   await sleep(350);
  }
  const m=await measure();assert(m.width===width&&m.height===height,JSON.stringify({wanted:[width,height],actual:m}));return m;
 };
 await send("Page.bringToFront");
 await navigate("/activity/login/");
 await type("#id_username","s07-owner");await type("#id_password","synthetic-s07-password");await click("button[type=submit]");
 await until(async()=>await js("location.pathname==='/activity/' && !!document.querySelector('.sidebar')"),"native login");
 record("headful login",true);
 const fixture=JSON.parse(await readFile(join(evidence,"s07-browser-fixture.json"),"utf8"));
 for(const [width,height] of [[1024,768],[1366,768],[1440,900],[1920,1080]]){
  const suffix=width+"x"+height;
  await navigate("/activity/registry/work/?limit=1");
  await key("ctrl+0");
  await until(async()=>Math.abs((await measure()).dpr-1)<.01,"reset zoom");
  const baseline=await setSize(width,height);
  const increments=[];
  for(let n=0;n<5;n++){await key("ctrl+equal");increments.push(await measure());}
  const actual=await measure();
  const native=actual.dpr/baseline.dpr===2 && Math.abs(actual.width*2-width)<=2 && Math.abs(actual.height*2-height)<=2 && actual.visualScale===1 && actual.outerWidth===baseline.outerWidth && actual.outerHeight===baseline.outerHeight;
  zoom.push({width,height,baseline,increments,actual,native});
  record("native 200% "+suffix,native,{baseline,actual});
  await menuShot("native-menu-200-"+suffix+".png");
  for(const [name,path] of [
   ["registry","/activity/registry/work/?limit=1"],["card","/activity/card/work/"+fixture.closed_work+"/"],["history","/activity/card/work/"+fixture.closed_work+"/history/"],["search","/activity/search/work/"],["control","/activity/control/work/"],["command","/activity/command/9/"+fixture.closed_work+"/"]
  ]){
   await navigate(path);
   await until(async()=>await js("typeof htmx !== 'undefined'"),"HTMX");
   const layout=await js(`(()=>{
     const root=document.documentElement;
     const controls=[...document.querySelectorAll('main input:not([type=hidden]),main select,main textarea,main button,main a')].filter(e=>e.getClientRects().length);
     const outside=controls.filter(e=>{const r=e.getBoundingClientRect();return (r.left < -1 || r.right > innerWidth+1) && !e.closest('.table-wrap')}).map(e=>({tag:e.tagName,id:e.id,text:e.textContent.trim().slice(0,80),left:e.getBoundingClientRect().left,right:e.getBoundingClientRect().right}));
     return {width:innerWidth,height:innerHeight,dpr:devicePixelRatio,scrollWidth:root.scrollWidth,bodyScrollWidth:document.body.scrollWidth,mainWidth:document.querySelector('main').getBoundingClientRect().width,unboundedControls:outside,tableRegions:[...document.querySelectorAll('.table-wrap')].map(e=>({client:e.clientWidth,scroll:e.scrollWidth,right:e.getBoundingClientRect().right})),labels:[...document.querySelectorAll('input:not([type=hidden]),textarea,select')].every(e=>!!e.labels?.length)};
   })()`);
   const pass=layout.dpr===2 && layout.scrollWidth<=layout.width+1 && layout.bodyScrollWidth<=layout.width+1 && !layout.unboundedControls.length && layout.tableRegions.every(x=>x.right<=layout.width+1) && layout.labels;
   layouts.push({name,physical:[width,height],...layout,pass});
   record("layout "+name+" "+suffix,pass,layout);
   await screenshot("native-"+name+"-"+suffix+".png");
  }
  await navigate("/activity/registry/work/?limit=1");
  await js("document.activeElement.blur();window.scrollTo(0,0)");
  await key("Tab");
  const forward=await js("document.activeElement.getAttribute('href')==='#main' && getComputedStyle(document.activeElement).outlineStyle!=='none'");
  await key("Tab");await key("shift+Tab");
  const reverse=await js("document.activeElement.getAttribute('href')==='#main' && getComputedStyle(document.activeElement).outlineStyle!=='none'");
  await key("Return");
  const skip=await js("document.activeElement.id==='main'");
  record("native keyboard "+suffix,forward&&reverse&&skip,{forward,reverse,skip});
  // Verify native form error/retained value at each real zoom.
  await navigate("/activity/command/1/0/");
  await js("document.querySelector('#id_direction').value="+JSON.stringify(String(fixture.direction))+";document.querySelector('#id_operation').value="+JSON.stringify(String(fixture.operation))+";document.querySelector('#id_assignee').value="+JSON.stringify(String(fixture.actor))+";document.querySelector('#id_priority').value='normal';document.querySelector('#id_identifiers').value='bogus:value';document.querySelector('#id_context_note').value='native invalid "+suffix+"'");
  await js("document.querySelector('.command-panel form').requestSubmit()");
  await until(async()=>await js("!!document.querySelector('.errorlist')"),"native invalid form");
  const retained=await js("document.querySelector('#id_context_note').value==="+JSON.stringify("native invalid "+suffix));
  record("bound invalid form "+suffix,retained);
  await screenshot("native-validation-"+suffix+".png");
  await key("ctrl+0");const reset=await measure();
  record("reset 100% "+suffix,reset.dpr===baseline.dpr&&reset.width===baseline.width&&reset.height===baseline.height,reset);
 }
 // Actual OP09 and OP13 at the smallest physical viewport with native zoom.
 await navigate("/activity/registry/work/?limit=1");await setSize(1024,768);
 for(let n=0;n<5;n++)await key("ctrl+equal");
 assert.equal((await measure()).dpr,2);
 const fixturePath=join(profile,"n10-native-original.txt");
 await writeFile(fixturePath,"N10 native browser original evidence");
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
   assert.equal(await js("document.querySelector('#id_upload').files[0].name"),"n10-native-original.txt");
   await js("document.querySelector('.command-panel form').requestSubmit()");
   await until(async()=>await js("location.pathname.includes('/card/document/') && document.body.textContent.includes('n10-native-original.txt')"),"native multipart OP"+op);
   const id=await js("Number(location.pathname.split('/').filter(Boolean).at(-1))");
   assert(id>0&&id!==previous);
   operations.push({op,id,previous,work:fixture.closed_work});
   previous=id;
   record("native multipart OP"+op,true,{id});
   await screenshot("native-upload-"+op+".png");
 }
 await navigate("/activity/card/work/"+fixture.closed_work+"/history/");
 record("native history",await js("document.body.textContent.includes('FACT-04') && document.body.textContent.includes('FACT-10') && document.body.textContent.includes('actual_receipt_or_use')"));
 await screenshot("native-upload-history.png");
 await key("ctrl+0");record("final zoom reset",(await measure()).dpr===1);
}catch(e){failures.push("harness exception: "+e.message);console.error(e);process.exitCode=1}
finally{
 await writeFile(join(evidence,"native-results.json"),JSON.stringify({method:"headful native UI zoom via xdotool ctrl+equal, no emulation",layouts,zoom,checks,failures,operations,network},null,2));
 if(ws)ws.close();
 browser.kill("SIGTERM");await sleep(600);
 await writeFile(join(evidence,"native-stderr.log"),stderr);
 await rm(profile,{recursive:true,force:true});
}
if(failures.length){console.error(JSON.stringify(failures));process.exitCode=1}
